"""Commande Django explicite pour charger le jeu de données de démonstration (ARC-10)."""
from django.core.management.base import BaseCommand

from persistence.repositories.cities_repo import DEFAULT_CITY_CODE, upsert_city_config
from persistence.repositories.compliance_repo import get_or_create_driver_documents
from persistence.repositories.supervision_repo import init_supervision_defaults
from persistence.repositories.support_repo import init_support_defaults


class Command(BaseCommand):
    help = "Initialise explicitement la ville pilote et les données de démonstration (jamais exécuté en production)."

    def handle(self, *args, **options):
        upsert_city_config(DEFAULT_CITY_CODE)
        d1 = get_or_create_driver_documents("DRV-001", "Hatem B.", "+216 55 987 654", "123 TU 4567")
        d2 = get_or_create_driver_documents("DRV-002", "Sami K.", "+216 22 000 002", "À vérifier")
        d3 = get_or_create_driver_documents("DRV-003", "Nadia M.", "+216 22 000 003", "456 TU 8901")
        init_support_defaults()
        init_supervision_defaults()
        self.stdout.write(
            self.style.SUCCESS(
                f"Jeu de démonstration prêt : ville='{DEFAULT_CITY_CODE}', dossiers={[d1['driver_id'], d2['driver_id'], d3['driver_id']]}."
            )
        )
