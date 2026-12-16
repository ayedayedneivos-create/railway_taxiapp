"""Commande de création d'un administrateur Koursa (le secret TOTP n'est affiché qu'une fois)."""
import getpass
from django.core.management.base import BaseCommand, CommandError

from persistence.repositories.admin_repo import ADMIN_PROFILES, create_admin


class Command(BaseCommand):
    help = "Crée un administrateur avec un profil RBAC et un secret TOTP."

    def add_arguments(self, parser):
        parser.add_argument("--email", required=True)
        parser.add_argument("--name", required=True)
        parser.add_argument("--profile", required=True, choices=sorted(ADMIN_PROFILES))

    def handle(self, *args, **options):
        password = getpass.getpass("Mot de passe : ")
        if len(password) < 12:
            raise CommandError("Mot de passe : au moins 12 caractères.")
        try:
            secret = create_admin(options["email"], password, options["name"], options["profile"])
        except ValueError as exc:
            raise CommandError(str(exc))
        self.stdout.write("Administrateur créé.")
        self.stdout.write("Secret TOTP (à enregistrer MAINTENANT, affiché une seule fois) : " + secret)
