"""Stockage SQLite : recettes (JSON), valeurs nutritionnelles et dossiers."""

from __future__ import annotations

import json
import os
import sqlite3
import time
import uuid

DB_PATH = os.environ.get("RECIPES_DB", os.path.join(os.path.dirname(__file__), "..", "recipes.db"))


def _conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init() -> None:
    with _conn() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS recipes (
            id TEXT PRIMARY KEY,
            url TEXT NOT NULL,
            status TEXT NOT NULL,          -- queued (en file) | pending (en cours) | done | error
            error TEXT,
            author TEXT, platform TEXT, thumbnail TEXT,
            data TEXT,                     -- Recipe JSON
            created_at REAL NOT NULL
        )""")
        # Migration : colonnes ajoutées après la première version
        cols = {r["name"] for r in c.execute("PRAGMA table_info(recipes)")}
        if "nutrition" not in cols:
            c.execute("ALTER TABLE recipes ADD COLUMN nutrition TEXT")         # résumé JSON
        if "stage" not in cols:
            c.execute("ALTER TABLE recipes ADD COLUMN stage TEXT")             # étape de l'import en cours
        if "nutrition_status" not in cols:
            # pending | done | error (le message d'erreur va alors dans la colonne error)
            c.execute("ALTER TABLE recipes ADD COLUMN nutrition_status TEXT")
        c.execute("""CREATE TABLE IF NOT EXISTS folders (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            description TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'idle',   -- idle | sorting (rangement auto en cours)
            error TEXT,                            -- dernier échec du rangement auto
            created_at REAL NOT NULL
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS products (
            code TEXT PRIMARY KEY,             -- code-barres
            data TEXT NOT NULL,                -- produit normalisé (JSON)
            saved INTEGER NOT NULL DEFAULT 0,  -- dans « Mes produits »
            fetched_at REAL NOT NULL,
            saved_at REAL
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS health_days (
            date TEXT PRIMARY KEY,             -- AAAA-MM-JJ
            data TEXT NOT NULL,                -- résumé du jour (JSON)
            raw TEXT NOT NULL,                 -- dernier envoi brut du Raccourci (pour vérifier)
            updated_at REAL NOT NULL
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS shopping_items (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            quantity REAL,                     -- quantité de base de la recette (ou saisie)
            unit TEXT NOT NULL DEFAULT '',
            note TEXT NOT NULL DEFAULT '',
            ratio REAL NOT NULL DEFAULT 1,     -- portions voulues / portions de la recette
            recipe_id TEXT, recipe_title TEXT, ingredient_index INTEGER,
            checked INTEGER NOT NULL DEFAULT 0,
            product_code TEXT,                 -- produit scanné en magasin pour cet article
            created_at REAL NOT NULL
        )""")
        if "plan_id" not in {r["name"] for r in c.execute("PRAGMA table_info(shopping_items)")}:
            c.execute("ALTER TABLE shopping_items ADD COLUMN plan_id TEXT")   # repas du planning d'où vient l'article
        c.execute("""CREATE TABLE IF NOT EXISTS meal_plan (
            id TEXT PRIMARY KEY,               -- choisi par l'appli (ajout possible hors ligne)
            date TEXT NOT NULL,                -- AAAA-MM-JJ
            slot INTEGER NOT NULL,             -- 0 petit-déjeuner, 1 déjeuner, 2 collation, 3 dîner
            recipe_id TEXT NOT NULL,
            portions REAL NOT NULL DEFAULT 1,
            eaten TEXT,                        -- entrée du journal créée par « Mangé »
            shopped REAL NOT NULL DEFAULT 0,   -- portions déjà envoyées dans la liste de courses
            created_at REAL NOT NULL
        )""")
        c.execute("CREATE INDEX IF NOT EXISTS plan_date ON meal_plan (date)")
        c.execute("""CREATE TABLE IF NOT EXISTS ingredient_products (
            recipe_id TEXT NOT NULL,
            ingredient_index INTEGER NOT NULL,
            product_code TEXT NOT NULL,
            PRIMARY KEY (recipe_id, ingredient_index)
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS journal_entries (
            id TEXT PRIMARY KEY,               -- choisi par l'appli (ajout possible hors ligne)
            date TEXT NOT NULL,                -- AAAA-MM-JJ
            data TEXT NOT NULL,                -- aliment, portions, kcal et macros figés au moment de l'ajout
            created_at REAL NOT NULL
        )""")
        c.execute("CREATE INDEX IF NOT EXISTS journal_date ON journal_entries (date)")
        c.execute("""CREATE TABLE IF NOT EXISTS weights (
            date TEXT PRIMARY KEY,             -- pesée saisie dans l'appli (Santé : voir health_days)
            kg REAL NOT NULL,
            updated_at REAL NOT NULL
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL                -- JSON
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS prices (
            line TEXT PRIMARY KEY,             -- article tel qu'affiché : « 1,6 kg poulet »
            eur REAL NOT NULL,                 -- prix estimé de ce qu'on achète
            pack TEXT NOT NULL DEFAULT '',     -- conditionnement acheté
            created_at REAL NOT NULL
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS recipe_folders (
            recipe_id TEXT NOT NULL,
            folder_id TEXT NOT NULL,
            PRIMARY KEY (recipe_id, folder_id)
        )""")


# ---------- Recettes ----------

def _folder_map(c: sqlite3.Connection) -> dict[str, list[str]]:
    m: dict[str, list[str]] = {}
    for r in c.execute("SELECT recipe_id, folder_id FROM recipe_folders"):
        m.setdefault(r["recipe_id"], []).append(r["folder_id"])
    return m


def _queue_positions(c: sqlite3.Connection) -> dict[str, int]:
    """Place de chaque import en attente (1 = le prochain à être traité)."""
    rows = c.execute("SELECT id FROM recipes WHERE status = 'queued' ORDER BY created_at").fetchall()
    return {r["id"]: i + 1 for i, r in enumerate(rows)}


def _row(r: sqlite3.Row, folders: dict[str, list[str]], positions: dict[str, int] | None = None) -> dict:
    d = dict(r)
    d["queue_pos"] = (positions or {}).get(d["id"])
    d["data"] = json.loads(d["data"]) if d["data"] else None
    d["nutrition"] = json.loads(d["nutrition"]) if d["nutrition"] else None
    d["folders"] = folders.get(d["id"], [])
    return d


def create(url: str) -> dict:
    rid = uuid.uuid4().hex[:12]
    with _conn() as c:
        c.execute("INSERT INTO recipes (id, url, status, created_at) VALUES (?, ?, 'queued', ?)",
                  (rid, url, time.time()))
    return get(rid)


def find_by_url(url: str) -> dict | None:
    with _conn() as c:
        r = c.execute("SELECT * FROM recipes WHERE url = ? AND status != 'error'", (url,)).fetchone()
        return _row(r, _folder_map(c), _queue_positions(c)) if r else None


def update(rid: str, **fields) -> None:
    for key in ("data", "nutrition"):
        if fields.get(key) is not None:
            fields[key] = json.dumps(fields[key], ensure_ascii=False)
    cols = ", ".join(f"{k} = ?" for k in fields)
    with _conn() as c:
        c.execute(f"UPDATE recipes SET {cols} WHERE id = ?", (*fields.values(), rid))


def replace_data(rid: str, data: dict) -> None:
    """Nouveau contenu de la recette. Les étiquettes scannées et la liste de courses désignent un
    ingrédient par sa position : on les fait suivre quand la liste d'ingrédients change."""
    with _conn() as c:
        r = c.execute("SELECT data FROM recipes WHERE id = ?", (rid,)).fetchone()
        if not r:
            return
        old = (json.loads(r["data"]) if r["data"] else {}).get("ingredients") or []
        c.execute("UPDATE recipes SET data = ? WHERE id = ?", (json.dumps(data, ensure_ascii=False), rid))
        moved = _moved_ingredients(old, data.get("ingredients") or [])
        links = c.execute("SELECT ingredient_index, product_code FROM ingredient_products WHERE recipe_id = ?", (rid,)).fetchall()
        c.execute("DELETE FROM ingredient_products WHERE recipe_id = ?", (rid,))
        c.executemany("INSERT INTO ingredient_products (recipe_id, ingredient_index, product_code) VALUES (?, ?, ?)",
                      [(rid, moved[k], code) for k, code in links if k in moved])
        items = c.execute("SELECT id, ingredient_index FROM shopping_items WHERE recipe_id = ? AND ingredient_index IS NOT NULL",
                          (rid,)).fetchall()
        c.executemany("UPDATE shopping_items SET ingredient_index = ? WHERE id = ?", [(moved.get(k), sid) for sid, k in items])


def _moved_ingredients(old: list[dict], new: list[dict]) -> dict[int, int]:
    """{ancienne position: nouvelle position} des ingrédients de même nom (le même groupe d'abord,
    puis le plus proche). Un ingrédient retiré ou renommé n'y est pas : son étiquette est oubliée,
    une estimation vaut mieux que les valeurs d'un autre produit."""
    def name(i: dict) -> str:
        return " ".join((i.get("name") or "").casefold().split())

    out: dict[int, int] = {}
    free = set(range(len(new)))
    for same_section in (True, False):
        for k, o in enumerate(old):
            if k in out or not name(o):
                continue
            found = [j for j in free if name(new[j]) == name(o)
                     and (not same_section or (new[j].get("section") or "") == (o.get("section") or ""))]
            if found:
                out[k] = min(found, key=lambda j: (abs(j - k), j))
                free.remove(out[k])
    return out


def get(rid: str) -> dict | None:
    with _conn() as c:
        r = c.execute("SELECT * FROM recipes WHERE id = ?", (rid,)).fetchone()
        return _row(r, _folder_map(c), _queue_positions(c)) if r else None


def list_all() -> list[dict]:
    with _conn() as c:
        rows = c.execute("SELECT * FROM recipes ORDER BY created_at DESC").fetchall()
        folders, positions = _folder_map(c), _queue_positions(c)
    return [_row(r, folders, positions) for r in rows]


def next_queued() -> dict | None:
    """Prochain import à traiter (le plus ancien en file)."""
    with _conn() as c:
        r = c.execute("SELECT id FROM recipes WHERE status = 'queued' ORDER BY created_at LIMIT 1").fetchone()
    return get(r["id"]) if r else None


def delete(rid: str) -> None:
    with _conn() as c:
        c.execute("DELETE FROM recipes WHERE id = ?", (rid,))
        c.execute("DELETE FROM recipe_folders WHERE recipe_id = ?", (rid,))
        c.execute("DELETE FROM ingredient_products WHERE recipe_id = ?", (rid,))
        c.execute("DELETE FROM meal_plan WHERE recipe_id = ?", (rid,))  # le journal garde ce qui a été mangé


# ---------- Dossiers ----------

def create_folder(name: str, description: str = "") -> dict:
    fid = uuid.uuid4().hex[:10]
    with _conn() as c:
        c.execute("INSERT INTO folders (id, name, description, created_at) VALUES (?, ?, ?, ?)",
                  (fid, name.strip(), description.strip(), time.time()))
    return get_folder(fid)


def get_folder(fid: str) -> dict | None:
    return next((f for f in list_folders() if f["id"] == fid), None)


def list_folders() -> list[dict]:
    """Dossiers avec leur nombre de recettes et jusqu'à 4 photos de couverture."""
    with _conn() as c:
        folders = [dict(r) for r in c.execute("SELECT * FROM folders ORDER BY created_at")]
        links = c.execute("""SELECT rf.folder_id, r.thumbnail FROM recipe_folders rf
                             JOIN recipes r ON r.id = rf.recipe_id
                             ORDER BY r.created_at DESC""").fetchall()
    for f in folders:
        mine = [link for link in links if link["folder_id"] == f["id"]]
        f["count"] = len(mine)
        f["covers"] = [link["thumbnail"] for link in mine if link["thumbnail"]][:4]
    return folders


def update_folder(fid: str, **fields) -> None:
    cols = ", ".join(f"{k} = ?" for k in fields)
    with _conn() as c:
        c.execute(f"UPDATE folders SET {cols} WHERE id = ?", (*fields.values(), fid))


def delete_folder(fid: str) -> None:
    """Supprime le dossier ; les recettes restent dans le carnet."""
    with _conn() as c:
        c.execute("DELETE FROM folders WHERE id = ?", (fid,))
        c.execute("DELETE FROM recipe_folders WHERE folder_id = ?", (fid,))


def add_to_folders(rid: str, folder_ids: list[str]) -> None:
    with _conn() as c:
        c.executemany("INSERT OR IGNORE INTO recipe_folders (recipe_id, folder_id) VALUES (?, ?)",
                      [(rid, fid) for fid in folder_ids])


def add_recipes_to_folder(fid: str, recipe_ids: list[str]) -> None:
    with _conn() as c:
        c.executemany("INSERT OR IGNORE INTO recipe_folders (recipe_id, folder_id) VALUES (?, ?)",
                      [(rid, fid) for rid in recipe_ids])


def set_recipe_folders(rid: str, folder_ids: list[str]) -> None:
    with _conn() as c:
        c.execute("DELETE FROM recipe_folders WHERE recipe_id = ?", (rid,))
        c.executemany("INSERT OR IGNORE INTO recipe_folders (recipe_id, folder_id) VALUES (?, ?)",
                      [(rid, fid) for fid in folder_ids])


# ---------- Produits (Open Food Facts) ----------

def _product(r: sqlite3.Row) -> dict:
    return {**json.loads(r["data"]), "saved": bool(r["saved"]), "fetched_at": r["fetched_at"]}


def get_product(code: str) -> dict | None:
    with _conn() as c:
        r = c.execute("SELECT * FROM products WHERE code = ?", (code,)).fetchone()
    return _product(r) if r else None


def upsert_product(data: dict) -> dict:
    with _conn() as c:
        c.execute("""INSERT INTO products (code, data, fetched_at) VALUES (?, ?, ?)
                     ON CONFLICT(code) DO UPDATE SET data = excluded.data, fetched_at = excluded.fetched_at""",
                  (data["code"], json.dumps(data, ensure_ascii=False), time.time()))
    return get_product(data["code"])


def set_product_saved(code: str, saved: bool) -> None:
    with _conn() as c:
        c.execute("UPDATE products SET saved = ?, saved_at = ? WHERE code = ?",
                  (int(saved), time.time() if saved else None, code))


def list_saved_products() -> list[dict]:
    with _conn() as c:
        rows = c.execute("SELECT * FROM products WHERE saved = 1 ORDER BY saved_at DESC").fetchall()
    return [_product(r) for r in rows]


# ---------- Santé (envoyé par le Raccourci iOS) ----------

def save_health_day(day: str, data: dict, raw: dict) -> None:
    with _conn() as c:
        c.execute("""INSERT INTO health_days (date, data, raw, updated_at) VALUES (?, ?, ?, ?)
                     ON CONFLICT(date) DO UPDATE SET data = excluded.data, raw = excluded.raw,
                     updated_at = excluded.updated_at""",
                  (day, json.dumps(data, ensure_ascii=False), json.dumps(raw, ensure_ascii=False), time.time()))


def get_health_day(day: str) -> dict | None:
    with _conn() as c:
        r = c.execute("SELECT * FROM health_days WHERE date = ?", (day,)).fetchone()
    return {"date": r["date"], **json.loads(r["data"]), "raw": json.loads(r["raw"]), "updated_at": r["updated_at"]} if r else None


def latest_health_day() -> dict | None:
    with _conn() as c:
        r = c.execute("SELECT date FROM health_days ORDER BY updated_at DESC LIMIT 1").fetchone()
    return get_health_day(r["date"]) if r else None


# ---------- Liste de courses ----------

def list_shopping() -> list[dict]:
    with _conn() as c:
        return [dict(r) | {"checked": bool(r["checked"])} for r in
                c.execute("SELECT * FROM shopping_items ORDER BY checked, created_at")]


def get_shopping_item(sid: str) -> dict | None:
    with _conn() as c:
        r = c.execute("SELECT * FROM shopping_items WHERE id = ?", (sid,)).fetchone()
    return dict(r) | {"checked": bool(r["checked"])} if r else None


def add_shopping_items(items: list[dict]) -> None:
    now = time.time()
    with _conn() as c:
        # OR IGNORE : un ajout fait hors ligne peut être renvoyé deux fois (réseau coupé pendant l'envoi)
        c.executemany("""INSERT OR IGNORE INTO shopping_items (id, name, quantity, unit, note, ratio, recipe_id,
                         recipe_title, ingredient_index, plan_id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                      [(i.get("id") or uuid.uuid4().hex[:10], i["name"], i.get("quantity"), i.get("unit") or "", i.get("note") or "",
                        i.get("ratio", 1), i.get("recipe_id"), i.get("recipe_title"), i.get("ingredient_index"), i.get("plan_id"),
                        now + k / 1000) for k, i in enumerate(items)])


def update_shopping_item(sid: str, **fields) -> None:
    cols = ", ".join(f"{k} = ?" for k in fields)
    with _conn() as c:
        c.execute(f"UPDATE shopping_items SET {cols} WHERE id = ?", (*fields.values(), sid))


def delete_shopping(sid: str | None = None, checked_only: bool = False, recipe_id: str | None = None) -> None:
    with _conn() as c:
        if sid:
            c.execute("DELETE FROM shopping_items WHERE id = ?", (sid,))
        elif recipe_id:  # articles pas encore achetés d'une recette (ajoutée à nouveau)
            c.execute("DELETE FROM shopping_items WHERE recipe_id = ? AND checked = 0 AND plan_id IS NULL", (recipe_id,))
        elif checked_only:
            c.execute("DELETE FROM shopping_items WHERE checked = 1")
        else:
            c.execute("DELETE FROM shopping_items")


# ---------- Produits reliés aux ingrédients des recettes ----------

def set_ingredient_product(rid: str, idx: int, code: str | None) -> None:
    with _conn() as c:
        if code:
            c.execute("""INSERT INTO ingredient_products (recipe_id, ingredient_index, product_code) VALUES (?, ?, ?)
                         ON CONFLICT(recipe_id, ingredient_index) DO UPDATE SET product_code = excluded.product_code""",
                      (rid, idx, code))
        else:
            c.execute("DELETE FROM ingredient_products WHERE recipe_id = ? AND ingredient_index = ?", (rid, idx))


def ingredient_products(rid: str) -> dict[int, dict]:
    """Produits reliés aux ingrédients d'une recette : {index de l'ingrédient: produit}."""
    with _conn() as c:
        rows = c.execute("SELECT ingredient_index, product_code FROM ingredient_products WHERE recipe_id = ?",
                         (rid,)).fetchall()
    out = {}
    for r in rows:
        if p := get_product(r["product_code"]):
            out[r["ingredient_index"]] = p
    return out


# ---------- Prix estimés (liste de courses) ----------

PRICE_MAX_AGE = 60 * 86400  # les prix changent : on réestime au bout de 2 mois


def get_prices(lines: list[str]) -> dict[str, dict]:
    if not lines:
        return {}
    with _conn() as c:
        rows = c.execute(f"SELECT * FROM prices WHERE created_at > ? AND line IN ({','.join('?' * len(lines))})",
                         (time.time() - PRICE_MAX_AGE, *lines)).fetchall()
    return {r["line"]: {"eur": r["eur"], "pack": r["pack"]} for r in rows}


def save_prices(prices: dict[str, dict]) -> None:
    with _conn() as c:
        c.executemany("INSERT OR REPLACE INTO prices (line, eur, pack, created_at) VALUES (?, ?, ?, ?)",
                      [(line, p["eur"], p["pack"], time.time()) for line, p in prices.items()])


# ---------- Planning des repas ----------

def plan_since(day: str) -> list[dict]:
    with _conn() as c:
        return [dict(r) for r in c.execute("SELECT * FROM meal_plan WHERE date >= ? ORDER BY date, slot, created_at", (day,))]


def put_plan_meal(meal: dict) -> None:
    """Ajoute ou modifie un repas prévu ; « shopped » n'est géré que par le serveur."""
    with _conn() as c:
        c.execute("""INSERT INTO meal_plan (id, date, slot, recipe_id, portions, eaten, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)
                     ON CONFLICT(id) DO UPDATE SET date = excluded.date, slot = excluded.slot,
                     portions = excluded.portions, eaten = excluded.eaten""",
                  (meal["id"], meal["date"], meal["slot"], meal["recipe_id"], meal["portions"], meal.get("eaten"), time.time()))


def delete_plan_meal(mid: str) -> None:
    with _conn() as c:  # ses articles pas encore achetés quittent aussi la liste de courses
        c.execute("DELETE FROM shopping_items WHERE plan_id = ? AND checked = 0", (mid,))
        c.execute("DELETE FROM meal_plan WHERE id = ?", (mid,))


def plan_to_shopping(start: str, end: str, force: bool = False) -> tuple[int, int]:
    """Envoie dans la liste les ingrédients des repas prévus et pas encore mangés. Un repas déjà
    envoyé n'est pas renvoyé (articles achetés ou retirés exprès), sauf si ses portions ont changé :
    ses articles restants sont ajustés et seul le supplément est ajouté pour les autres.
    force : tout remettre. Renvoie (repas envoyés, ingrédients ajoutés ou ajustés)."""
    meals = added = 0
    now = time.time()
    with _conn() as c:
        rows = c.execute("""SELECT p.*, r.data FROM meal_plan p JOIN recipes r ON r.id = p.recipe_id
                            WHERE p.date BETWEEN ? AND ? AND p.eaten IS NULL AND r.status = 'done' AND r.data IS NOT NULL
                            ORDER BY p.date, p.slot, p.created_at""", (start, end)).fetchall()
        for m in rows:
            if not force and m["shopped"] == m["portions"]:
                continue
            d = json.loads(m["data"])
            base = d.get("servings") or 1
            if force:
                c.execute("DELETE FROM shopping_items WHERE plan_id = ? AND checked = 0", (m["id"],))
            left = {r["ingredient_index"]: r["id"] for r in c.execute(
                "SELECT id, ingredient_index FROM shopping_items WHERE plan_id = ? AND checked = 0", (m["id"],))}
            extra = m["portions"] if force else m["portions"] - m["shopped"]
            for k, i in enumerate(d.get("ingredients") or []):
                if not i.get("name"):
                    continue
                if k in left:
                    c.execute("UPDATE shopping_items SET ratio = ? WHERE id = ?", (m["portions"] / base, left[k]))
                elif extra > 0:
                    c.execute("""INSERT INTO shopping_items (id, name, quantity, unit, note, ratio, recipe_id, recipe_title,
                                 ingredient_index, plan_id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                              (uuid.uuid4().hex[:10], i["name"], i.get("quantity"), i.get("unit") or "", i.get("note") or "",
                               extra / base, m["recipe_id"], d["title"], k, m["id"], now + added / 1000))
                else:
                    continue
                added += 1
            c.execute("UPDATE meal_plan SET shopped = portions WHERE id = ?", (m["id"],))
            meals += 1
    return meals, added


# ---------- Journal alimentaire, pesées, profil ----------

def get_setting(key: str, default=None):
    with _conn() as c:
        r = c.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return json.loads(r["value"]) if r else default


def set_setting(key: str, value) -> None:
    with _conn() as c:
        c.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (key, json.dumps(value, ensure_ascii=False)))


def journal_since(day: str) -> list[dict]:
    with _conn() as c:
        rows = c.execute("SELECT * FROM journal_entries WHERE date >= ? ORDER BY date, created_at", (day,)).fetchall()
    return [{**json.loads(r["data"]), "id": r["id"], "date": r["date"], "created_at": r["created_at"]} for r in rows]


def add_journal_entry(entry: dict) -> None:
    data = {k: v for k, v in entry.items() if k not in ("id", "date", "created_at")}
    with _conn() as c:  # OR IGNORE : un ajout fait hors ligne peut être renvoyé deux fois
        c.execute("INSERT OR IGNORE INTO journal_entries (id, date, data, created_at) VALUES (?, ?, ?, ?)",
                  (entry["id"], entry["date"], json.dumps(data, ensure_ascii=False), entry.get("created_at") or time.time()))


def delete_journal_entry(eid: str) -> None:
    with _conn() as c:
        c.execute("DELETE FROM journal_entries WHERE id = ?", (eid,))


def weights_since(day: str) -> list[dict]:
    """Pesées de l'appli et de l'app Santé, une par jour (celle de l'appli l'emporte)."""
    out: dict[str, dict] = {}
    with _conn() as c:
        for r in c.execute("SELECT date, data FROM health_days WHERE date >= ?", (day,)):
            if (kg := json.loads(r["data"]).get("weight_kg")):
                out[r["date"]] = {"date": r["date"], "kg": kg, "source": "sante"}
        for r in c.execute("SELECT date, kg FROM weights WHERE date >= ?", (day,)):
            out[r["date"]] = {"date": r["date"], "kg": r["kg"], "source": "appli"}
    return sorted(out.values(), key=lambda w: w["date"])


def set_weight(day: str, kg: float | None) -> None:
    with _conn() as c:
        if kg is None:
            c.execute("DELETE FROM weights WHERE date = ?", (day,))
        else:
            c.execute("INSERT OR REPLACE INTO weights (date, kg, updated_at) VALUES (?, ?, ?)", (day, kg, time.time()))


def health_since(day: str) -> list[dict]:
    with _conn() as c:
        rows = c.execute("SELECT date, data FROM health_days WHERE date >= ? ORDER BY date", (day,)).fetchall()
    return [{"date": r["date"], **{k: v for k, v in json.loads(r["data"]).items()
                                   if k in ("active_kcal", "steps", "exercise_minutes", "workout_minutes")}} for r in rows]
