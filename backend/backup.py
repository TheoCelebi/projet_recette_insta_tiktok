"""Sauvegarde quotidienne du carnet (base SQLite + photos) dans iCloud Drive.

Une archive zip par jour, les 30 dernières sont gardées. La copie de la base passe par l'API
de sauvegarde de SQLite : elle est cohérente même si le serveur écrit pendant ce temps.
Lancée par le serveur (au démarrage puis toutes les heures, une fois par jour au plus) ;
à la main : `.venv/bin/python -m backend.backup`.
"""

from __future__ import annotations

import datetime as dt
import glob
import os
import sqlite3
import tempfile
import zipfile

from .db import DB_PATH

ICLOUD = os.path.expanduser("~/Library/Mobile Documents/com~apple~CloudDocs")
BACKUP_DIR = os.environ.get("BACKUP_DIR") or (
    os.path.join(ICLOUD, "Carnet de cuisine - sauvegardes") if os.path.isdir(ICLOUD)
    else os.path.expanduser("~/Documents/Carnet de cuisine - sauvegardes"))
KEEP = 30
MAX_AGE_H = 20  # une sauvegarde plus récente que ça suffit


def _archives() -> list[str]:
    return sorted(glob.glob(os.path.join(BACKUP_DIR, "carnet-*.zip")))


def latest_age_hours() -> float | None:
    a = _archives()
    return (dt.datetime.now().timestamp() - os.path.getmtime(a[-1])) / 3600 if a else None


def run(thumbs_dir: str) -> str:
    """Crée l'archive du moment et supprime les plus anciennes ; renvoie son chemin."""
    os.makedirs(BACKUP_DIR, exist_ok=True)
    path = os.path.join(BACKUP_DIR, f"carnet-{dt.datetime.now():%Y-%m-%d_%H%M}.zip")
    with tempfile.TemporaryDirectory() as tmp:
        copy = os.path.join(tmp, "recipes.db")
        src, dst = sqlite3.connect(DB_PATH), sqlite3.connect(copy)
        with dst:
            src.backup(dst)
        src.close(), dst.close()
        partial = path + ".part"  # écrit à côté puis renommé : jamais d'archive à moitié écrite
        with zipfile.ZipFile(partial, "w", zipfile.ZIP_DEFLATED) as z:
            z.write(copy, "recipes.db")
            for f in sorted(glob.glob(os.path.join(thumbs_dir, "*"))):
                z.write(f, os.path.join("thumbs", os.path.basename(f)))
        os.replace(partial, path)
    for old in _archives()[:-KEEP]:
        os.remove(old)
    return path


def run_if_due(thumbs_dir: str) -> str | None:
    age = latest_age_hours()
    return run(thumbs_dir) if age is None or age >= MAX_AGE_H else None


if __name__ == "__main__":
    thumbs = os.environ.get("THUMBS_DIR", os.path.join(os.path.dirname(__file__), "..", "thumbs"))
    print("Sauvegarde :", run(thumbs))
