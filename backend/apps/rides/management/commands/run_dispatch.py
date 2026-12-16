"""Commande Django du planificateur de répartition : python manage.py run_dispatch [--once] [--interval 5]."""
import time

from django.core.management.base import BaseCommand

from domain.invariants import SELECTION_INTERVAL_SECONDS
from domain.services.dispatch_service import run_cycle


class Command(BaseCommand):
    help = "Expire offres et recherches, répartit aux chauffeurs suivants, met hors ligne les chauffeurs silencieux."

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true", help="Un seul passage puis arrêt.")
        parser.add_argument(
            "--interval",
            type=float,
            default=float(SELECTION_INTERVAL_SECONDS),
            help="Secondes entre deux passages.",
        )

    def handle(self, *args, **options):
        while True:
            counters = run_cycle(use_lock=True)
            self.stdout.write(str(counters))
            if options["once"]:
                return
            time.sleep(options["interval"])
