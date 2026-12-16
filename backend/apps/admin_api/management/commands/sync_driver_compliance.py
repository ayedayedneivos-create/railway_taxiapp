"""Commande Django explicite de synchronisation des pièces chauffeur expirées (ARC-12)."""
from django.core.management.base import BaseCommand

from domain.services.admin_service import sync_expired_driver_documents


class Command(BaseCommand):
    help = "Contrôle les dates d'expiration des pièces chauffeur et désactive les profils non conformes."

    def handle(self, *args, **options):
        stats = sync_expired_driver_documents()
        self.stdout.write(
            self.style.SUCCESS(
                f"Synchronisation terminée : checked={stats['checked']}, "
                f"expired_docs={stats['expired_docs']}, disabled_drivers={stats['disabled_drivers']}."
            )
        )
