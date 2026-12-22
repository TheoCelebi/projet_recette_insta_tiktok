"""Table de composition nutritionnelle Ciqual 2025 (Anses) : valeurs pour 100 g d'aliment.

Source : Anses, table Ciqual 2025, https://ciqual.anses.fr — données ouvertes, réutilisables en
citant la source et la version. `ciqual_2025.json` en est un extrait (aliments et nutriments
utilisés par l'appli), produit à partir du fichier Excel officiel par :

    python -m backend.ciqual Table_Ciqual_2025_FR_2025_11_03.xlsx     (nécessite openpyxl)
"""

from __future__ import annotations

import json
import os
import sys
from functools import lru_cache

SOURCE = "Ciqual 2025 (Anses)"
PATH = os.path.join(os.path.dirname(__file__), "ciqual_2025.json")

# Nutriment de l'appli → début de l'intitulé de colonne (sans espaces) dans le fichier de l'Anses.
# Protéines : N x 6,25, la même convention que les étiquettes européennes.
COLUMNS = {
    "kcal": "Energie,RèglementUEN°11692011(kcal", "protein_g": "Protéines,Nx6.25",
    "carbs_g": "Glucides(g", "sugars_g": "Sucres(g", "fat_g": "Lipides(g",
    "saturated_fat_g": "AGsaturés(g", "fiber_g": "Fibresalimentaires(g", "salt_g": "Selchlorure",
    "potassium_mg": "Potassium(mg", "magnesium_mg": "Magnésium(mg", "calcium_mg": "Calcium(mg",
    "iron_mg": "Fer(mg", "zinc_mg": "Zinc(mg", "vitamin_c_mg": "VitamineC(mg",
    "vitamin_d_ug": "VitamineD(µg", "vitamin_b12_ug": "VitamineB12(µg",
}


def _number(cell) -> float | None:
    """« traces » → 0 ; « < 0,5 » → la moitié du seuil ; « - » ou vide → None (valeur inconnue)."""
    s = str(cell if cell is not None else "").strip().replace(",", ".").replace("\xa0", "")
    if s in ("", "-"):
        return None
    if s.lower() == "traces":
        return 0.0
    if s.startswith("<"):
        return float(s[1:].strip()) / 2
    return float(s)


def build(xlsx: str) -> list[dict]:
    import openpyxl

    rows = openpyxl.load_workbook(xlsx, read_only=True, data_only=True).worksheets[0].iter_rows(values_only=True)
    heads = ["".join(str(h).split()) for h in next(rows)]
    at = {}
    for key, start in COLUMNS.items():
        found = [i for i, h in enumerate(heads) if h.startswith(start)]
        if len(found) != 1:
            raise SystemExit(f"Colonne introuvable ou ambiguë pour {key} : {found}")
        at[key] = found[0]
    code, name, group = heads.index("alim_code"), heads.index("alim_nom_fr"), heads.index("alim_grp_nom_fr")
    return [{"code": str(r[code]), "name": " ".join(str(r[name]).split()), "group": r[group] or "",
             "per_100g": {k: _number(r[i]) for k, i in at.items()}}
            for r in rows if r[code] and r[name]]


@lru_cache(maxsize=1)
def foods() -> dict[str, dict]:
    with open(PATH, encoding="utf-8") as f:
        return {x["code"]: x for x in json.load(f)}


@lru_cache(maxsize=1)
def catalog() -> str:
    """Liste « code nom » donnée à Claude pour choisir l'aliment (sans les aliments pour bébés)."""
    return "\n".join(f"{c} {x['name']}" for c, x in foods().items() if "infantile" not in x["group"])


if __name__ == "__main__":
    data = build(sys.argv[1])
    with open(PATH, "w", encoding="utf-8") as f:
        f.write("[\n" + ",\n".join(json.dumps(x, ensure_ascii=False, separators=(",", ":")) for x in data) + "\n]\n")
    print(f"{len(data)} aliments → {PATH}")
