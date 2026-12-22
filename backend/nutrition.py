"""Valeurs nutritionnelles d'une recette et rangement automatique dans les dossiers.

Claude estime le poids de chaque ingrédient et l'associe à un aliment de la table Ciqual (Anses) :
les nutriments viennent de la table. Son estimation des nutriments ne sert que pour un aliment ou
une valeur absents de la table. Les totaux, les valeurs par portion / pour 100 g, la répartition
des macros et les repères sportifs sont calculés ici, de façon déterministe.
"""

from __future__ import annotations

import json
import re
import time
import traceback
from typing import Literal

from pydantic import BaseModel, Field

from . import ciqual
from .ai import structured

# À incrémenter quand la méthode de calcul change : les recettes sont alors recalculées
# (2 : estimation de Claude seule ; 3 : table Ciqual)
VERSION = 3

# Clés des nutriments, dans l'ordre d'affichage
NUTRIENTS = [
    "kcal", "protein_g", "carbs_g", "sugars_g", "fat_g", "saturated_fat_g", "fiber_g", "salt_g",
    "potassium_mg", "magnesium_mg", "calcium_mg", "iron_mg", "zinc_mg",
    "vitamin_c_mg", "vitamin_d_ug", "vitamin_b12_ug",
]

# Apports de référence d'un adulte (règlement UE 1169/2011 ; fibres : recommandation ANSES)
REFERENCE_INTAKES = {
    "kcal": 2000, "protein_g": 50, "carbs_g": 260, "sugars_g": 90, "fat_g": 70,
    "saturated_fat_g": 20, "fiber_g": 30, "salt_g": 6,
    "potassium_mg": 2000, "magnesium_mg": 375, "calcium_mg": 800, "iron_mg": 14, "zinc_mg": 10,
    "vitamin_c_mg": 80, "vitamin_d_ug": 5, "vitamin_b12_ug": 2.5,
}

SYSTEM = """Tu es diététicien du sport. On te donne une recette au format JSON. Estime ses \
valeurs nutritionnelles le plus justement possible, ingrédient par ingrédient.

Méthode :
- Pour chaque ingrédient, détermine le poids réellement consommé en grammes. Convertis les \
unités : 1 c. à soupe d'huile ≈ 13 g, 1 c. à café ≈ 5 g, 1 œuf moyen ≈ 50 g sans coquille, \
1 jaune ≈ 18 g, 1 gousse d'ail ≈ 5 g, 1 oignon moyen ≈ 100 g, etc.
- Pâtes, riz, céréales, légumineuses : si la recette donne un poids sans préciser, c'est le \
poids cru/sec ; utilise alors les valeurs du produit sec.
- Quantité non précisée : prends une quantité typique pour ce plat et ce nombre de portions, \
et mets quantity_estimated à true.
- Ce qui n'est pas mangé ne compte pas : eau de cuisson jetée, marinade jetée, bouquet garni. \
Friture : seulement l'huile absorbée. Sel de l'eau de cuisson : seulement la petite part absorbée.
- Ingrédient au choix (« pennes ou spaghettis ») : prends le premier.
- Ingrédient ou préparation présenté comme facultatif / optionnel (y compris une section entière, \
ex. « Sauce (optionnel) ») : compte-le quand même avec une quantité réaliste, comme dans la vidéo, \
et mets optional à true. Seuls le sel, le poivre et les épices « au goût » peuvent être négligeables.
- Donne les valeurs pour la quantité de l'ingrédient (pas pour 100 g), d'après les tables de \
composition de référence (Ciqual de l'ANSES, USDA).
- Vérifie la cohérence : kcal ≈ 4 × protéines + 4 × glucides + 9 × lipides + 2 × fibres.
- Les micronutriments sont des estimations : mets 0 seulement si l'ingrédient n'en contient pas.
- servings : le nombre de portions de la recette s'il est donné, sinon ton estimation.
- cooked_weight_g : poids total du plat fini (après cuisson, égouttage, évaporation).

Dossiers : si une liste de dossiers est fournie, mets dans folder_ids ceux où la recette a \
clairement sa place d'après leur nom et leur description, y compris les critères chiffrés \
(à évaluer par portion). Sois exigeant : en cas de doute, ne range pas. Sans liste, renvoie []."""

CLASSIFY_SYSTEM = """Tu ranges les recettes d'un carnet de cuisine dans des dossiers. On te \
donne un dossier (nom et description éventuelle) et les recettes du carnet, avec leurs \
valeurs nutritionnelles par portion quand elles sont connues. Renvoie les ids des recettes \
qui ont clairement leur place dans ce dossier. Respecte strictement les critères chiffrés \
éventuels (calories, protéines… par portion). En cas de doute, ne range pas."""


class IngredientNutrition(BaseModel):
    ingredient: str = Field(description="Nom de l'ingrédient, tel que dans la recette")
    grams: float = Field(description="Poids réellement consommé, en grammes")
    quantity_estimated: bool = Field(description="true si la quantité n'était pas donnée")
    optional: bool = Field(description="true si l'ingrédient est présenté comme facultatif")
    kcal: float
    protein_g: float
    carbs_g: float
    sugars_g: float
    fat_g: float
    saturated_fat_g: float
    fiber_g: float
    salt_g: float
    potassium_mg: float
    magnesium_mg: float
    calcium_mg: float
    iron_mg: float
    zinc_mg: float
    vitamin_c_mg: float
    vitamin_d_ug: float
    vitamin_b12_ug: float


class Computed(IngredientNutrition):
    """Ingrédient avec l'origine de ses valeurs (champs jamais demandés à Claude)."""
    ciqual: dict | None = None    # aliment de la table : {code, name, missing}
    estimate: dict | None = None  # nutriments estimés par Claude, avant la table
    product: dict | None = None   # produit scanné
    ai: dict | None = None        # macronutriments avant l'étiquette du produit


class FoodChoice(BaseModel):
    index: int = Field(description="Numéro de l'ingrédient")
    code: str = Field(description="Code Ciqual de l'aliment, chaîne vide si aucun ne convient")


class FoodChoices(BaseModel):
    choices: list[FoodChoice]


class NutritionAnalysis(BaseModel):
    servings: int = Field(description="Nombre de portions")
    cooked_weight_g: float = Field(description="Poids total estimé du plat fini, en grammes")
    ingredients: list[IngredientNutrition]
    confidence: Literal["haute", "moyenne", "basse"] = Field(
        description="Fiabilité de l'estimation (basse si beaucoup de quantités manquent)")
    notes: str = Field(description="1-2 phrases : hypothèses importantes (quantités estimées, "
                                   "ingrédients non comptés)")
    folder_ids: list[str] = Field(description="Ids des dossiers où ranger la recette, [] si aucun")


class FolderMatch(BaseModel):
    recipe_ids: list[str] = Field(description="Ids des recettes qui ont leur place dans le dossier")


MATCH_SYSTEM = """Tu associes chaque ingrédient d'une recette à un aliment de la table de \
composition Ciqual (Anses), dont on te donne la liste « code nom ». Les nutriments seront calculés \
avec le poids indiqué (grams) × les valeurs de l'aliment choisi.

Règles :
- Choisis l'aliment dont l'état correspond au poids indiqué : en général cru / sec, car la recette \
donne le poids avant cuisson. Prends « cuit » ou « en conserve, égoutté » seulement si l'ingrédient \
est pesé ainsi.
- Respecte ce qui change les macros : % de matière grasse, avec ou sans peau, allégé, sucré ou non, \
au naturel ou à l'huile. kcal_100g_estimé aide à repérer une erreur, sans être une référence.
- Produit allégé, pauvre en glucides, protéiné ou à la grecque : seulement un aliment de la table \
qui a la même particularité. La version ordinaire ne convient pas : code vide.
- Viande hachée « maigre » ou « extra-maigre » : 5 % de matière grasse.
- Mélange en une seule ligne (« sel et poivre », « sel, poivre et huile ») : code vide, sinon une \
partie du mélange, comme le sel, disparaît du calcul.
- Un vinaigre n'est pas une crème de vinaigre, une charcuterie grasse n'est pas une charcuterie maigre.
- Sans précision, prends la version la plus courante, de préférence « (aliment moyen) » si elle existe.
- Même aliment sous un autre nom : oui. Aliment seulement ressemblant dont les macros diffèrent \
nettement, ou préparation absente de la table : code vide, l'estimation sera gardée. Ne force jamais.
- Réponds pour chaque ingrédient, une seule fois."""


def _r(x: float, nd: int = 1) -> float:
    return round(x, nd)


def _block(ings: list[Computed], servings: int, cooked_weight_g: float) -> dict:
    """Totaux, valeurs par portion et pour 100 g, macros et repères sportifs d'un ensemble d'ingrédients."""
    total = {k: sum(getattr(i, k) for i in ings) for k in NUTRIENTS}

    # Garde-fou : l'énergie estimée doit correspondre aux macronutriments (facteurs d'Atwater).
    # Les valeurs de la table sont mesurées (elles comptent aussi l'alcool) : on n'y touche pas.
    guessed = [i for i in ings if not i.ciqual]
    atwater = sum(_atwater(i.model_dump()) for i in guessed)
    kcal = sum(i.kcal for i in guessed)
    kcal_adjusted = atwater > 0 and abs(kcal - atwater) / atwater > 0.15
    if kcal_adjusted:
        total["kcal"] += atwater - kcal

    portion = {k: v / servings for k, v in total.items()}
    per_100g = {k: v * 100 / cooked_weight_g for k, v in total.items()} if cooked_weight_g > 0 else None

    e_p, e_c, e_f = 4 * total["protein_g"], 4 * total["carbs_g"], 9 * total["fat_g"]
    e_tot = (e_p + e_c + e_f) or 1
    split = {"protein": e_p / e_tot * 100, "carbs": e_c / e_tot * 100, "fat": e_f / e_tot * 100}

    kcal_p = portion["kcal"] or 1
    fiber_per_100kcal = portion["fiber_g"] * 100 / kcal_p
    badges = []
    # Seuils des allégations nutritionnelles européennes (règlement CE 1924/2006)
    if split["protein"] >= 20:
        badges.append("Riche en protéines")
    elif split["protein"] >= 12:
        badges.append("Source de protéines")
    if (per_100g and per_100g["fiber_g"] >= 6) or fiber_per_100kcal >= 3:
        badges.append("Riche en fibres")
    elif (per_100g and per_100g["fiber_g"] >= 3) or fiber_per_100kcal >= 1.5:
        badges.append("Source de fibres")
    if per_100g and per_100g["sugars_g"] <= 5:
        badges.append("Pauvre en sucres")
    # Repères sport (indicatifs) : récupération = protéines + glucides sans excès de gras ;
    # avant l'effort = surtout des glucides, peu de graisses et de fibres (digestion facile)
    if portion["protein_g"] >= 20 and portion["carbs_g"] >= 40 and split["fat"] <= 35:
        badges.append("Idéal après l'effort")
    if split["carbs"] >= 50 and split["fat"] <= 25 and portion["fiber_g"] <= 6:
        badges.append("Avant l'effort")

    rounded = lambda d: {k: _r(v, 0 if k == "kcal" else 1) for k, v in d.items()} if d else None  # noqa: E731
    return {
        "cooked_weight_g": _r(cooked_weight_g, 0),
        "portion_weight_g": _r(cooked_weight_g / servings, 0) if cooked_weight_g else None,
        "total": rounded(total),
        "per_portion": rounded(portion),
        "per_100g": rounded(per_100g),
        "energy_split": {k: _r(v, 0) for k, v in split.items()},
        "protein_per_100kcal": _r(portion["protein_g"] * 100 / kcal_p),
        "carb_protein_ratio": _r(portion["carbs_g"] / portion["protein_g"]) if portion["protein_g"] else None,
        "badges": badges,
        "kcal_adjusted": kcal_adjusted,
    }


def _atwater(v: dict) -> float:
    return 4 * v["protein_g"] + 4 * v["carbs_g"] + 9 * v["fat_g"] + 2 * v["fiber_g"]


def _with_ciqual(ing: dict, code: str) -> dict:
    """Ingrédient avec les valeurs de l'aliment `code` pour son poids. Une valeur inconnue de la
    table garde l'estimation de Claude et est notée dans `missing`."""
    estimate = ing.get("estimate") or {k: ing[k] for k in NUTRIENTS}
    out = {**ing, **estimate}
    out.pop("ciqual", None)
    out.pop("estimate", None)
    food = ciqual.foods().get(code)
    if not food:
        return out
    missing = [k for k in NUTRIENTS if food["per_100g"].get(k) is None]
    for k in NUTRIENTS:
        if k not in missing:
            out[k] = food["per_100g"][k] * ing["grams"] / 100
    if "kcal" in missing:
        out["kcal"] = _atwater(out)
    out["sugars_g"] = min(out["sugars_g"], out["carbs_g"])
    out["saturated_fat_g"] = min(out["saturated_fat_g"], out["fat_g"])
    return {**out, "estimate": estimate, "ciqual": {"code": code, "name": food["name"], "missing": missing}}


# Produit à teneur modifiée : l'aliment ordinaire de la table donnerait trop de calories
LIGHT = re.compile(r"all[ée]g|light|basses? calories|(pauvre|r[ée]duit|faible)s? en|low.?carb|prot[ée]in[ée]", re.I)
LIGHT_FOOD = re.compile(r"all[ée]g|l[ée]g[èe]r|r[ée]duit|light|[ée]cr[ée]m|pauvre|prot[ée]in|\b0 ?%|<", re.I)


def _plausible(ing: dict, code: str) -> bool:
    """Écarte un aliment sûrement différent de l'ingrédient : protéines sans rapport avec
    l'estimation (guanciale / pancetta), produit allégé associé à sa version ordinaire, ou assaisonnement salé associé à des épices sans sel."""
    food = ciqual.foods().get(code)
    if not food or not ing["grams"]:
        return bool(food)
    if LIGHT.search(ing["ingredient"]) and not LIGHT_FOOD.search(food["name"]):
        return False
    est = {k: ing[k] * 100 / ing["grams"] for k in ("protein_g", "salt_g")}
    protein, salt = food["per_100g"]["protein_g"], food["per_100g"]["salt_g"]
    if protein is not None:
        low, high = sorted((protein, est["protein_g"]))
        if high - low > 10 and high > 2 * low:
            return False
    return not (est["salt_g"] > 5 and salt is not None and salt < est["salt_g"] / 2)


def match_foods(ings: list[dict], recipe: dict) -> list[dict]:
    """Associe les ingrédients à la table Ciqual et remplace leurs nutriments estimés."""
    if not ings:
        return []
    payload = {
        "recette": recipe.get("title"),
        "ingrédients_de_la_recette": [{k: i.get(k) for k in ("name", "quantity", "unit", "note") if i.get(k)}
                                      for i in recipe.get("ingredients", [])],
        "à_associer": [{"index": k, "ingrédient": i["ingredient"], "grams": i["grams"],
                        "kcal_100g_estimé": round(i["kcal"] * 100 / i["grams"]) if i["grams"] else None}
                       for k, i in enumerate(ings)],
    }
    content = [{"type": "text", "text": "Table Ciqual :\n" + ciqual.catalog()},
               {"type": "text", "text": json.dumps(payload, ensure_ascii=False)}]
    m = structured(MATCH_SYSTEM, content, FoodChoices, effort="medium", model="sonnet")
    codes = {c.index: c.code.strip() for c in m.choices}
    return [_with_ciqual(i, code if _plausible(i, code := codes.get(k, "")) else "") for k, i in enumerate(ings)]


def upgrade(summary: dict, recipe: dict) -> dict:
    """Passe à la table Ciqual un calcul fait avec l'estimation seule : les poids, portions et notes
    sont gardés. Les étiquettes de produits sont à réappliquer ensuite (apply_products)."""
    ings = []
    for i in summary["ingredients"]:
        i = {**i, **(i.get("ai") or {})}
        i.pop("ai", None)
        i.pop("product", None)
        ings.append(i)
    return summarize({**summary, "ingredients": match_foods(ings, recipe)}, recipe.get("servings"))


def summarize(a: dict, recipe_servings: int | None, version: int = VERSION) -> dict:
    """Résumé complet (avec les éléments facultatifs) et variante sans eux s'il y en a."""
    ings = [Computed(**i) for i in a["ingredients"]]
    cooked = a["cooked_weight_g"] or 0
    servings = max(1, recipe_servings or a["servings"] or 1)
    summary = _block(ings, servings, cooked)
    core = [i for i in ings if not i.optional]
    without = None
    if len(core) < len(ings) and core:
        # Poids du plat sans les options : au prorata des poids crus
        all_g = sum(i.grams for i in ings) or 1
        without = _block(core, servings, cooked * sum(i.grams for i in core) / all_g)
    return {
        **summary,
        "version": version,
        "servings": servings,
        "without_optional": without,
        "ingredients": [i.model_dump(exclude_none=True) for i in ings],
        "ciqual_count": sum(1 for i in ings if i.ciqual),
        "source": ciqual.SOURCE,
        "confidence": a["confidence"],
        "notes": a["notes"],
        "reference_intakes": REFERENCE_INTAKES,
        "computed_at": time.time(),
    }


def analyze(recipe: dict, folders: list[dict]) -> tuple[dict, list[str]]:
    """Renvoie (résumé nutritionnel, ids des dossiers où ranger la recette)."""
    payload = {
        "recette": {k: recipe.get(k) for k in ("title", "servings", "ingredients", "steps")},
        "dossiers": [{"id": f["id"], "nom": f["name"], "description": f.get("description") or ""}
                     for f in folders],
    }
    a = structured(SYSTEM, json.dumps(payload, ensure_ascii=False), NutritionAnalysis, effort="high")
    valid = {f["id"] for f in folders}
    data, version = a.model_dump(), VERSION
    try:
        data["ingredients"] = match_foods(data["ingredients"], recipe)
    except Exception:  # noqa: BLE001 - on garde l'estimation ; version 2 = nouvel essai au prochain démarrage
        traceback.print_exc()
        version = 2
    return summarize(data, recipe.get("servings"), version), [fid for fid in a.folder_ids if fid in valid]


def _brief(r: dict) -> dict:
    d, n = r["data"], r.get("nutrition") or {}
    brief = {
        "id": r["id"], "titre": d["title"], "tags": d.get("tags", []), "résumé": d.get("summary", ""),
        "ingrédients": [i["name"] for i in d.get("ingredients", [])],
        "temps_total_min": (d.get("prep_minutes") or 0) + (d.get("cook_minutes") or 0) or None,
    }
    if p := n.get("per_portion"):
        brief["par_portion"] = {k: p[k] for k in ("kcal", "protein_g", "carbs_g", "fat_g", "fiber_g", "sugars_g")}
    return brief


def classify(folder: dict, recipes: list[dict]) -> list[str]:
    """Ids des recettes existantes qui ont leur place dans `folder`."""
    if not recipes:
        return []
    payload = {
        "dossier": {"nom": folder["name"], "description": folder.get("description") or ""},
        "recettes": [_brief(r) for r in recipes],
    }
    m = structured(CLASSIFY_SYSTEM, json.dumps(payload, ensure_ascii=False), FolderMatch,
                   effort="medium", model="sonnet")  # tâche simple : Sonnet suffit et ménage le quota
    valid = {r["id"] for r in recipes}
    return [rid for rid in m.recipe_ids if rid in valid]


# ---------- Produits scannés : valeurs de l'étiquette à la place de l'estimation ----------

LABEL_KEYS = ["kcal", "protein_g", "carbs_g", "sugars_g", "fat_g", "saturated_fat_g", "fiber_g", "salt_g"]


def _words(name: str) -> set[str]:
    import unicodedata
    n = unicodedata.normalize("NFKD", name.lower()).encode("ascii", "ignore").decode()
    return {w.rstrip("s") for w in re.findall(r"[a-z]{3,}", n)}


def _match_index(recipe_ing: dict, analysis: list[dict]) -> int | None:
    """Ingrédient de l'analyse nutritionnelle qui correspond à un ingrédient de la recette."""
    target = _words(recipe_ing.get("name", ""))
    best, score = None, 0.0
    for k, a in enumerate(analysis):
        w = _words(a.get("ingredient", ""))
        if target and w and (s := len(target & w) / len(target | w)) > score:
            best, score = k, s
    return best if score >= 0.3 else None


def apply_products(summary: dict, recipe: dict, links: dict[int, dict]) -> dict:
    """Recalcule le résumé en remplaçant, pour les ingrédients reliés à un produit scanné, les
    macronutriments par ceux de l'étiquette (pour le même poids). Les micronutriments, absents
    des étiquettes, restent ceux de la table ou de l'estimation. Sans appel à l'IA."""
    ings = [dict(i) for i in summary["ingredients"]]
    for i in ings:  # on repart des valeurs d'avant l'étiquette (un produit a pu être changé ou retiré)
        if "ai" in i:
            i.update(i.pop("ai"))
        i.pop("product", None)
    recipe_ings = recipe.get("ingredients", [])
    for idx, product in links.items():
        if idx >= len(recipe_ings) or not (per100 := product.get("per_100g")):
            continue
        k = idx if len(recipe_ings) == len(ings) else _match_index(recipe_ings[idx], ings)
        if k is None or k >= len(ings) or not ings[k].get("grams"):
            continue
        ing = ings[k]
        ing["ai"] = {key: ing[key] for key in LABEL_KEYS}
        for key in LABEL_KEYS:
            if per100.get(key) is not None:
                ing[key] = per100[key] * ing["grams"] / 100
        ing["product"] = {"code": product["code"], "name": product["name"], "brand": product.get("brand", "")}
    new = summarize({**summary, "ingredients": ings}, recipe.get("servings"), summary.get("version", 1))
    new["products_applied"] = sum(1 for i in ings if "product" in i)
    new["computed_at"] = summary.get("computed_at", new["computed_at"])
    return new
