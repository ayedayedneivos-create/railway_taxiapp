"""Initialisation idempotente et non destructive d'une base MongoDB staging (ex. `koursa_staging`).

Opérations effectuées :
1. Vérifie la connexion MongoDB et installe les index requis (dont l'index géospatial `2dsphere`
   indispensable au dispatch `$near` sur une base vierge).
2. Si `ADMIN_BOOTSTRAP_EMAIL` et `ADMIN_BOOTSTRAP_PASSWORD` (>= 12 caractères) sont définis dans
   l'environnement et que cet administrateur n'existe pas encore, crée le compte administrateur
   initial (profil `Complet` par défaut) sans jamais écraser ni supprimer de données existantes.
"""
from __future__ import annotations

import os
from django.core.management.base import BaseCommand

from persistence.migrations.create_indexes import create_indexes
from persistence.mongodb import get_db
from persistence.repositories.admin_repo import ADMIN_PROFILES, create_admin


class Command(BaseCommand):
    help = "Initialise de manière idempotente les index MongoDB et un éventuel admin bootstrap staging."

    def add_arguments(self, parser):
        parser.add_argument(
            "--allow-partial",
            action="store_true",
            help="Consigne les erreurs transitoires sans bloquer le démarrage du serveur web.",
        )

    def handle(self, *args, **options):
        allow_partial = bool(options.get("allow_partial"))
        try:
            db = get_db()
            db_name = getattr(db, "name", "unknown")
            results = create_indexes(db, dry_run=False, strict=False)
            self.stdout.write(f"[init_staging] Base MongoDB active : {db_name} ({len(results)} index vérifiés).")

            email = os.environ.get("ADMIN_BOOTSTRAP_EMAIL", "").strip().lower()
            password = os.environ.get("ADMIN_BOOTSTRAP_PASSWORD", "")
            name = os.environ.get("ADMIN_BOOTSTRAP_NAME", "Admin Koursa Staging").strip() or "Admin Koursa Staging"
            profile = os.environ.get("ADMIN_BOOTSTRAP_PROFILE", "Complet").strip()
            if profile not in ADMIN_PROFILES:
                profile = "Complet"

            if email and password:
                existing = db["admin_users"].find_one({"email": email})
                if existing:
                    self.stdout.write(f"[init_staging] Compte admin déjà présent ({email}) — aucune modification.")
                elif len(password) < 12:
                    self.stderr.write("[init_staging] ADMIN_BOOTSTRAP_PASSWORD ignoré (< 12 caractères).")
                else:
                    create_admin(email, password, name, profile)
                    self.stdout.write(f"[init_staging] Compte admin staging créé ({email}, profil={profile}).")
        except Exception as exc:
            if allow_partial:
                self.stderr.write(f"[init_staging] Avertissement non bloquant au démarrage : {type(exc).__name__}: {exc}")
                return
            raise
