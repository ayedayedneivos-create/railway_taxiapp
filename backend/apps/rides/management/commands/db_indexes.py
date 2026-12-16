"""Commande Django explicite pour installer et vérifier les index MongoDB (ARC-01 / ARC-14)."""
from django.core.management.base import BaseCommand, CommandError
from pymongo.errors import OperationFailure

from persistence.migrations.create_indexes import create_indexes
from persistence.mongodb import get_db


class Command(BaseCommand):
    help = "Installe et vérifie les index MongoDB requis (échoue franchement en cas d'erreur)."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="Affiche les index sans modifier la base.")
        parser.add_argument("--no-strict", action="store_true", help="Consigne les erreurs sans interrompre.")

    def handle(self, *args, **options):
        dry_run = bool(options.get("dry_run"))
        strict = not bool(options.get("no_strict"))
        try:
            results = create_indexes(get_db(), dry_run=dry_run, strict=strict)
        except (OperationFailure, RuntimeError) as exc:
            raise CommandError(f"Échec création des index MongoDB : {exc}") from exc
        for line in results:
            self.stdout.write(line)
        self.stdout.write(self.style.SUCCESS(f"{len(results)} opération(s) d'index traitée(s)."))
