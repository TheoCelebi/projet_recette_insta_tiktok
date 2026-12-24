"""Planning, courses, Santé, journal, sauvegarde, options de Claude."""

import datetime as dt
import io
import json
import os
import sqlite3
import zipfile

import pytest

from backend import ai, app as appli, backup, db, health

from .conftest import ingredient

A, B = "a" * 10, "b" * 10
JOUR = dt.date.today().isoformat()


# ---------- Import ----------

def test_import_lit_le_lien_dans_un_texte_et_evite_les_doublons(client):
    r = client.post("/api/recipes", json={"url": "Regarde ça ! https://exemple.test/v/1 #miam"}).json()
    assert r["url"] == "https://exemple.test/v/1" and r["status"] == "queued" and r["queue_pos"] == 1
    assert client.post("/api/recipes", json={"url": "https://exemple.test/v/1"}).json()["id"] == r["id"]
    assert client.post("/api/recipes", json={"url": "pas de lien"}).status_code == 400
    assert client.get("/share", params={"text": "https://exemple.test/v/1"}, follow_redirects=False).headers["location"] == f"/#/r/{r['id']}"


def test_import_rate_affiche_l_erreur(monkeypatch, client):
    rid = db.create("https://exemple.test/v")["id"]
    monkeypatch.setattr(appli, "fetch", lambda url: (_ for _ in ()).throw(RuntimeError("vidéo privée")))
    appli.process(rid, "https://exemple.test/v")
    r = client.get(f"/api/recipes/{rid}").json()
    assert (r["status"], r["error"]) == ("error", "vidéo privée")
    assert client.post(f"/api/recipes/{rid}/retry").json()["status"] == "queued"


# ---------- Planning → courses ----------

def quantites():
    return {i["name"]: round(sum(j["quantity"] * j["ratio"] for j in db.list_shopping() if j["name"] == i["name"]), 2)
            for i in db.list_shopping()}


def planifier(client, mid, rid, portions, **k):
    r = client.put(f"/api/plan/{mid}", json={"date": JOUR, "slot": 1, "recipe_id": rid, "portions": portions, **k})
    assert r.status_code == 200, r.text


def envoyer(client, **k):
    r = client.post("/api/plan/shopping", json={"start": JOUR, "end": JOUR, **k}).json()
    return r["meals"], r["added"]


def test_planning_envoie_les_portions_une_seule_fois(client, recette):
    rid = recette(ingredient("riz", 200), ingredient("poulet", 300), servings=2)
    planifier(client, A, rid, 1)
    assert envoyer(client) == (1, 2) and quantites() == {"riz": 100, "poulet": 150}
    assert envoyer(client) == (0, 0) and quantites() == {"riz": 100, "poulet": 150}
    # deux portions de plus : ce qui est déjà acheté n'est pas racheté, seul le supplément s'ajoute
    riz = next(i for i in db.list_shopping() if i["name"] == "riz")
    client.patch(f"/api/shopping/{riz['id']}", json={"checked": True})
    planifier(client, A, rid, 3)
    envoyer(client)
    assert quantites() == {"riz": 300, "poulet": 450}
    assert envoyer(client, force=True)[0] == 1


def test_repas_mange_ou_retire(client, recette):
    rid = recette("riz")
    planifier(client, A, rid, 1, eaten=B)
    assert envoyer(client) == (0, 0)
    planifier(client, A, rid, 1)
    envoyer(client)
    assert client.delete(f"/api/plan/{A}").json() == {"ok": True} and db.list_shopping() == []


def test_recette_ajoutee_deux_fois_sans_doublon(client, recette):
    rid = recette("riz", "poulet", servings=2)
    client.post("/api/shopping/from-recipe", json={"recipe_id": rid})
    client.post("/api/shopping/from-recipe", json={"recipe_id": rid, "servings": 4})
    assert quantites() == {"riz": 200, "poulet": 200}


def test_article_hors_ligne_renvoye_deux_fois(client):
    for _ in range(2):
        client.post("/api/shopping", json={"name": "lait", "id": A})
    assert [i["name"] for i in db.list_shopping()] == ["lait"]


# ---------- Santé ----------

@pytest.mark.parametrize("valeur, attendu", [("512 kcal", 512), ("78,4", 78.4), ("1 234 kcal", 1234), ("1\u202f234", 1234),
                                             ("1\xa0234,5", 1234.5), (9800, 9800), (["12", "30"], 42), ("", None), (None, None), (True, None)])
def test_nombres_du_raccourci(valeur, attendu):
    assert health.num(valeur) == attendu


@pytest.mark.parametrize("texte, minutes", [("52 min", 52), ("1 h 05", 65), ("01:05:00", 65), ("3120 s", 52), ("1,5 h", 90), ("rien", None)])
def test_durees(texte, minutes):
    assert health._minutes(texte) == minutes


def test_envoi_sante(client):
    envoi = {"date": f"{JOUR}T21:00:00+01:00", "active_kcal": "512 kcal", "steps": 9800, "weight_kg": "78,42",
             "workouts": "Musculation 52 min 310 kcal\nCourse 1 h 05 600 kcal"}
    r = client.post("/api/health", json=envoi).json()
    assert (r["date"], r["active_kcal"], r["weight_kg"], r["workout_minutes"]) == (JOUR, 512, 78.4, 117)
    assert [w["label"] for w in r["workouts"]] == ["Musculation", "Course"]
    assert client.get("/api/health/today").json()["today"]["steps"] == 9800
    # secours : formulaire ; envoi illisible refusé sans effacer le jour
    assert client.post("/api/health", content=b"steps=10000&active_kcal=600").json()["steps"] == 10000
    assert client.post("/api/health", json=[1, 2]).status_code == 400
    assert client.get("/api/health/today").json()["today"]["steps"] == 10000


# ---------- Journal ----------

def test_journal_et_pesees(client):
    entree = {"id": A, "date": JOUR, "name": "Skyr", "kcal": 120, "protein_g": 20}
    for _ in range(2):  # renvoyée après une coupure de réseau
        assert client.post("/api/journal/entries", json=entree).status_code == 200
    client.post("/api/health", json={"date": JOUR, "weight_kg": 80})
    client.put("/api/journal/weights", json={"date": JOUR, "kg": 79.5})
    j = client.get("/api/journal").json()
    assert len(j["entries"]) == 1 and j["weights"] == [{"date": JOUR, "kg": 79.5, "source": "appli"}]
    client.put("/api/journal/weights", json={"date": JOUR, "kg": None})
    assert client.get("/api/journal").json()["weights"][0]["source"] == "sante"
    assert client.post("/api/journal/entries", json={**entree, "id": "../x"}).status_code == 422


# ---------- Sauvegarde ----------

def test_sauvegarde_complete_et_rotation(monkeypatch, tmp_path, recette):
    rid = recette("riz")
    photo = os.path.join(appli.THUMBS, f"{rid}.jpg")
    with open(photo, "wb") as f:
        f.write(b"photo")
    monkeypatch.setattr(backup, "BACKUP_DIR", str(tmp_path)), monkeypatch.setattr(backup, "KEEP", 2)
    for jour in ("01", "02", "03"):
        (tmp_path / f"carnet-2020-01-{jour}_0000.zip").write_bytes(b"")
    chemin = backup.run(appli.THUMBS)
    os.remove(photo)
    assert sorted(os.listdir(tmp_path)) == ["carnet-2020-01-03_0000.zip", os.path.basename(chemin)]
    with zipfile.ZipFile(chemin) as z:
        assert z.testzip() is None and z.read(f"thumbs/{rid}.jpg") == b"photo"
        z.extract("recipes.db", tmp_path / "x")
    c = sqlite3.connect(tmp_path / "x" / "recipes.db")
    assert c.execute("SELECT id FROM recipes").fetchall() == [(rid,)]
    c.close()


# ---------- Claude ----------

class FauxClaude:
    """Remplace le programme `claude` : garde la commande, renvoie un résultat."""

    def __init__(self, resultat):
        self.resultat = resultat

    def __call__(self, cmd, **k):
        self.cmd, self.env = cmd, k["env"]
        self.stdin, self.stdout = io.StringIO(), io.StringIO(json.dumps({"type": "result", **self.resultat}, separators=(",", ":")) + "\n")
        return self

    def poll(self): return 0
    def wait(self): return 0
    def kill(self): pass


class Reponse(ai.BaseModel):
    ok: bool


def test_claude_sans_outil_ni_reglage_personnel(monkeypatch, tmp_path):
    (tmp_path / "claude").write_text("")
    monkeypatch.setattr(ai.shutil, "which", lambda n: str(tmp_path / "claude"))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "")
    faux = FauxClaude({"structured_output": {"ok": True}})
    monkeypatch.setattr(ai.subprocess, "Popen", faux)
    assert ai.structured("s", "texte", Reponse).ok
    assert faux.cmd[faux.cmd.index("--tools") + 1] == "" and {"--safe-mode", "--strict-mcp-config"} <= set(faux.cmd)
    assert "ANTHROPIC_API_KEY" not in faux.env
    monkeypatch.setattr(ai.subprocess, "Popen", FauxClaude({"is_error": True, "result": "Please login"}))
    with pytest.raises(RuntimeError, match="n'est pas connecté"):
        ai.structured("s", "texte", Reponse)
