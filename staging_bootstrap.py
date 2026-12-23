#!/usr/bin/env python3
"""
Point d'entrée Pre-deploy Railway (`python staging_bootstrap.py`).

Exécute de façon idempotente et non destructive `backend/manage.py init_staging --allow-partial` :
- Vérifie la connexion MongoDB sur la base configurée (`MONGO_DB`, ex. `koursa_staging`).
- Installe/vérifie les index MongoDB (sans jamais supprimer ni réinitialiser aucune base/volume).
- Crée le compte admin bootstrap uniquement si ADMIN_BOOTSTRAP_EMAIL et ADMIN_BOOTSTRAP_PASSWORD sont définis.
- N'affiche jamais aucun secret ni chaîne de connexion.
"""
import os
import subprocess
import sys
from pathlib import Path


def main() -> int:
    root = Path(__file__).resolve().parent
    manage_py = root / "backend" / "manage.py"
    if not manage_py.is_file():
        print("[staging_bootstrap] backend/manage.py introuvable.", file=sys.stderr)
        return 1

    env = os.environ.copy()
    app_env = (env.get("APP_ENV") or "production").strip().lower()
    mongo_db = (env.get("MONGO_DB") or "taxim").strip()
    print(f"[staging_bootstrap] APP_ENV={app_env} MONGO_DB={mongo_db}")

    proc = subprocess.run(
        [sys.executable, str(manage_py), "init_staging", "--allow-partial"],
        cwd=str(root / "backend"),
        env=env,
    )
    return int(proc.returncode)


if __name__ == "__main__":
    raise SystemExit(main())
