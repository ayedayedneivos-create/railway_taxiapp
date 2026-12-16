"""Traitement asynchrone de l'outbox FCM (PERF-13). Usage : python manage.py process_outbox [--once] [--interval 2]"""
import time

from django.core.management.base import BaseCommand

from domain.services.fcm_service import process_pending_outbox


class Command(BaseCommand):
    help = "Envoie les notifications push en attente dans l'outbox MongoDB avec reprise sur échec."

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true", help="Traite un lot puis s'arrête.")
        parser.add_argument("--interval", type=float, default=2.0, help="Secondes entre deux lots.")
        parser.add_argument("--limit", type=int, default=50, help="Nombre maximal de messages par lot.")

    def handle(self, *args, **options):
        limit = max(1, int(options["limit"]))
        while True:
            counters = process_pending_outbox(limit=limit)
            self.stdout.write(str(counters))
            if options["once"]:
                return
            time.sleep(options["interval"])
