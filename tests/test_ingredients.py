"""Étiquettes scannées et liste de courses quand on modifie une recette."""

import os

from backend import app as appli, db, nutrition
from backend.extractor import Recipe

from .conftest import contenu, ingredient


def produit(code, nom):
    db.upsert_product({"code": code, "name": nom, "per_100g": {"kcal": 100}})


def liens(rid):
    return {k: p["code"] for k, p in db.ingredient_products(rid).items()}


def test_etiquette_suit_son_ingredient(client, recette):
    rid = recette("poulet", "riz", "skyr")
    produit("111111", "Riz"), produit("222222", "Skyr")
    db.set_ingredient_product(rid, 1, "111111"), db.set_ingredient_product(rid, 2, "222222")
    # le poulet est retiré et l'ordre changé
    assert client.put(f"/api/recipes/{rid}", json={"data": contenu("skyr", "riz")}).status_code == 200
    assert liens(rid) == {0: "222222", 1: "111111"}


def test_etiquette_oubliee_si_ingredient_retire_ou_remplace(client, recette):
    rid = recette("beurre", "farine")
    produit("111111", "Beurre")
    db.set_ingredient_product(rid, 0, "111111")
    client.put(f"/api/recipes/{rid}", json={"data": contenu("huile d'olive", "farine")})
    assert liens(rid) == {}


def test_quantite_ou_casse_modifiee_garde_l_etiquette(client, recette):
    rid = recette("Farine T55", "sucre")
    produit("111111", "Farine")
    db.set_ingredient_product(rid, 0, "111111")
    client.put(f"/api/recipes/{rid}", json={"data": contenu("sel", ingredient("farine  t55", 250), "sucre")})
    assert liens(rid) == {1: "111111"}


def test_meme_nom_dans_deux_groupes():
    old = [ingredient("sucre", section="Pâte"), ingredient("sucre", section="Crème")]
    new = [ingredient("sucre", section="Crème"), ingredient("sel"), ingredient("sucre", section="Pâte")]
    assert db._moved_ingredients(old, new) == {0: 2, 1: 0}
    assert db._moved_ingredients(old, [ingredient("sucre")]) == {0: 0}  # jamais deux étiquettes au même endroit


def test_liste_de_courses_suit_la_recette(client, recette):
    rid = recette("poulet", "riz")
    client.post("/api/shopping/from-recipe", json={"recipe_id": rid})
    client.put(f"/api/recipes/{rid}", json={"data": contenu("riz", "citron")})
    articles = {i["name"]: i for i in db.list_shopping()}
    assert articles["riz"]["ingredient_index"] == 0
    assert articles["poulet"]["ingredient_index"] is None
    # scanner le riz en magasin relie bien le riz, pas le citron
    produit("111111", "Riz")
    assert client.post(f"/api/shopping/{articles['riz']['id']}/product", json={"code": "111111"}).status_code == 200
    assert liens(rid) == {0: "111111"}
    # un article sorti de la recette peut toujours être scanné, sans toucher à la recette
    assert client.post(f"/api/shopping/{articles['poulet']['id']}/product", json={"code": "111111"}).status_code == 200
    assert liens(rid) == {0: "111111"}


def test_nouvel_import_garde_les_etiquettes(monkeypatch, carnet, recette):
    rid = recette("poulet", "riz")
    produit("111111", "Riz")
    db.set_ingredient_product(rid, 1, "111111")
    media = type("M", (), {"frames": [], "author": "a", "platform": "p", "thumbnail": "", "url": "https://exemple.test/v"})
    monkeypatch.setattr(appli, "fetch", lambda url: media)
    monkeypatch.setattr(appli, "extract_recipe", lambda m: Recipe(**contenu("riz", "poulet")))
    appli.process(rid, media.url)
    assert db.get(rid)["status"] == "done" and liens(rid) == {0: "111111"}
    assert carnet == [("compute_nutrition", rid, True)]


def test_suppression_pendant_l_import_ne_laisse_rien(monkeypatch, recette):
    rid = recette("poulet")
    media = type("M", (), {"frames": ["AAAA"], "author": "", "platform": "", "thumbnail": "", "url": "u"})
    monkeypatch.setattr(appli, "fetch", lambda url: media)
    monkeypatch.setattr(appli, "extract_recipe", lambda m: (db.delete(rid), Recipe(**contenu("riz")))[1])
    appli.process(rid, "u")
    assert db.get(rid) is None and not os.path.exists(os.path.join(appli.THUMBS, f"{rid}.jpg"))


def test_suppression_complete(client, recette):
    rid, autre = recette("poulet"), recette("riz", url="https://exemple.test/2")
    produit("111111", "Poulet")
    for r in (rid, autre):
        db.set_ingredient_product(r, 0, "111111")
        assert client.post(f"/api/recipes/{r}/image", content=b"x", headers={"content-type": "image/png"}).status_code == 200
    assert client.delete(f"/api/recipes/{rid}").json() == {"ok": True}
    assert os.listdir(appli.THUMBS) == [f"{autre}.png"]
    assert liens(rid) == {} and liens(autre) == {0: "111111"}
    # identifiant inconnu ou bizarre : rien ne casse, aucun fichier touché
    assert client.delete("/api/recipes/inconnu").json() == {"ok": True}
    assert os.listdir(appli.THUMBS) == [f"{autre}.png"]


def test_calcul_perime_ignore(monkeypatch, recette):
    """La recette change pendant que Claude calcule : l'ancien résultat ne remplace pas le nouveau."""
    rid = recette("poulet")

    def analyse(data, folders):
        db.replace_data(rid, contenu("tofu"))
        return {"servings": 2, "per_portion": {}}, []

    monkeypatch.setattr(nutrition, "analyze", analyse)
    appli.compute_nutrition(rid)
    assert db.get(rid)["nutrition"] is None


def test_calcul_normal_enregistre(monkeypatch, recette):
    rid = recette("poulet", servings=None)
    monkeypatch.setattr(nutrition, "analyze", lambda d, f: ({"servings": 3, "per_portion": {}}, []))
    appli.compute_nutrition(rid)
    r = db.get(rid)
    assert r["nutrition_status"] == "done" and r["data"]["servings"] == 3 and r["data"]["servings_estimated"]
