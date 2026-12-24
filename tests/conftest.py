"""Chaque test part d'un carnet vide dans un dossier temporaire : jamais la vraie base, ni Claude, ni Internet."""

import os
import tempfile

_tmp = tempfile.mkdtemp(prefix="carnet-tests-")
os.environ.update(RECIPES_DB=os.path.join(_tmp, "recipes.db"), THUMBS_DIR=os.path.join(_tmp, "thumbs"),
                  BACKUP_DIR=os.path.join(_tmp, "sauvegardes"), BACKUP="0", RESUME_WORK="0")

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from backend import app as appli, db  # noqa: E402


@pytest.fixture(autouse=True)
def carnet(monkeypatch):
    with db._conn() as c:
        for (table,) in c.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall():
            c.execute(f"DELETE FROM {table}")
    calculs = []
    # Les calculs de Claude sont notés au lieu d'être lancés
    monkeypatch.setattr(appli.pool, "submit", lambda f, *a: calculs.append((f.__name__, *a)))
    monkeypatch.setattr(appli.import_wakeup, "set", lambda: None)
    monkeypatch.setattr(db, "next_queued", lambda: None)
    return calculs


@pytest.fixture
def client():
    return TestClient(appli.app)


def ingredient(name, quantity=100, unit="g", section=""):
    return {"name": name, "quantity": quantity, "unit": unit, "note": "", "section": section}


def contenu(*noms, servings=2):
    return {"is_recipe": True, "title": "Essai", "summary": "", "servings": servings, "servings_estimated": False,
            "prep_minutes": None, "cook_minutes": None, "difficulty": "facile",
            "ingredients": [n if isinstance(n, dict) else ingredient(n) for n in noms],
            "steps": [], "tips": [], "tags": []}


@pytest.fixture
def recette():
    def creer(*noms, servings=2, url="https://exemple.test/v"):
        rid = db.create(url)["id"]
        db.update(rid, status="done", data=contenu(*noms, servings=servings))
        return rid
    return creer
