"""Site d'administration : toutes les pages s'ouvrent, parlent clairement (aucun code « ADM-0xx », aucun code technique brut)
et la page de connexion n'affiche pas le menu. Base simulée (mongomock)."""
import re
from datetime import datetime, timezone
from unittest import mock

import mongomock
from bson import ObjectId
from django.test import Client, SimpleTestCase, override_settings

from persistence.repositories import admin_repo

STATIC_PAGES = [
    "/backoffice/", "/backoffice/queue/", "/backoffice/drivers/", "/backoffice/documents/", "/backoffice/passengers/",
    "/backoffice/rides/", "/backoffice/tickets/", "/backoffice/supervision/", "/backoffice/alerts/", "/backoffice/settings/",
]
RAW_CODES = ("PENDING_REVIEW", "MORE_INFORMATION_REQUIRED", "APPROUVE", "MANQUANT", "EN_EXAMEN", "TERMINEE", "SUSPENDU")


@override_settings(ADMIN_2FA_ENABLED=True)
class AdminSitePages(SimpleTestCase):
    def setUp(self):
        p = mock.patch("persistence.mongodb._db", mongomock.MongoClient().taxim_admin_pages_test)
        p.start()
        self.addCleanup(p.stop)
        from persistence.mongodb import get_db
        self.db = get_db()
        self.uid = ObjectId()
        self.passenger_id = ObjectId()
        self.ride_id = ObjectId()
        now = datetime.now(timezone.utc)
        self.db.users.insert_one({"_id": self.uid, "role": "driver", "first_name": "Karim", "last_name": "Trabelsi", "email": "k@example.com", "status": "active", "created_at": now})
        self.db.users.insert_one({"_id": self.passenger_id, "role": "passenger", "first_name": "Sami", "email": "s@example.com", "status": "active", "created_at": now})
        self.db.driver_profiles.insert_one({"user_id": self.uid, "display_name": "Karim Trabelsi", "application_status": "PENDING_REVIEW", "enabled": False,
                                            "personal": {"first_name": "Karim"}, "vehicle_info": {}})
        from persistence.repositories.driver_application_repo import init_driver_dossier
        from persistence.repositories import support_repo
        init_driver_dossier(str(self.uid), "Karim Trabelsi", "k@example.com")      # dossier créé par le vrai parcours d'inscription
        self.db.rides.insert_one({"_id": self.ride_id, "status": "TERMINEE", "passenger_id": self.passenger_id, "driver_id": self.uid,
                                  "origin": {"label": "Gare"}, "destination": {"label": "Marina"}, "amount_millimes": 8500, "created_at": now})
        ticket = support_repo.create_ticket("Sami", "Passager", "Montant à vérifier", category="Montant déclaré", ride=str(self.ride_id), user_id=str(self.passenger_id))
        self.ticket_id = ticket["id"]
        secret = admin_repo.create_admin("chef@taxi.test", "motdepasse-test-123", "Chef Équipe", "Complet")
        session, err = admin_repo.verify_admin_2fa("chef@taxi.test", admin_repo.totp_code(secret))
        self.assertIsNone(err)
        self.c = Client()
        self.c.cookies["admin_token"] = session["token"]

    def _detail_pages(self):
        return [
            f"/backoffice/drivers/{self.uid}/",
            f"/backoffice/passengers/{self.passenger_id}/",
            f"/backoffice/rides/{self.ride_id}/",
            f"/backoffice/tickets/{self.ticket_id}/",
        ]

    def test_every_page_opens(self):
        for url in STATIC_PAGES + self._detail_pages():
            r = self.c.get(url)
            self.assertEqual(r.status_code, 200, url)
        csv_resp = self.c.get("/backoffice/export/rides.csv")
        self.assertEqual(csv_resp.status_code, 200)
        self.assertEqual(Client().get("/backoffice/login/").status_code, 200)

    def test_all_named_get_routes_in_backoffice_urls_are_accounted_for(self):
        from backoffice import urls as bo_urls
        expected_get_routes = {
            "login", "logout", "dashboard", "drivers", "driver_detail", "driver_document_file",
            "documents", "queue", "passengers", "passenger_detail", "rides", "ride_detail",
            "export_rides_csv", "tickets", "ticket_detail", "supervision", "alerts", "settings",
        }
        post_only_routes = {
            "driver_action", "document_review", "passenger_action", "scheduled_ride_assign",
            "ticket_reply", "ticket_update", "incident_create", "incident_action",
            "alert_read", "alerts_read_all",
        }
        actual_names = {p.name for p in bo_urls.urlpatterns if getattr(p, "name", None)}
        self.assertEqual(actual_names, expected_get_routes | post_only_routes)

    def test_no_technical_page_codes_anywhere(self):
        for url in STATIC_PAGES + self._detail_pages():
            html = self.c.get(url).content.decode()
            self.assertIsNone(re.search(r"ADM-\d{3}", html), f"code ADM-xxx visible sur {url}")

    def test_menu_is_grouped_and_in_plain_french(self):
        html = self.c.get("/backoffice/").content.decode()
        for label in ("Tableau de bord", "À traiter", "Dossiers à valider", "Alertes", "Réclamations", "Gestion", "Chauffeurs", "Passagers", "Courses",
                      "Contrôle", "Vérification des documents", "État du service", "Paramètres et journal", "Se déconnecter", "Chef Équipe"):
            self.assertIn(label, html, label)
        for jargon in ("KYC", "RBAC", "Back-Office Admin", "Simulation active"):
            self.assertNotIn(jargon, html)

    def test_each_page_explains_what_it_is_for(self):
        for url in STATIC_PAGES:
            self.assertIn("À quoi sert cette page", self.c.get(url).content.decode(), url)

    def test_statuses_are_shown_as_words_not_codes(self):
        for url in ("/backoffice/queue/", "/backoffice/drivers/", f"/backoffice/drivers/{self.uid}/"):
            html = self.c.get(url).content.decode()
            for code in RAW_CODES:
                self.assertNotIn(code, html, f"{code} brut sur {url}")
        # Courses : le code figure seulement dans l'adresse des boutons de filtre, jamais comme texte affiché.
        rides = self.c.get("/backoffice/rides/").content.decode()
        self.assertNotRegex(rides, r">\s*TERMINEE\s*<")
        self.assertIn("En attente de validation", self.c.get("/backoffice/queue/").content.decode())
        self.assertIn("Terminée", self.c.get("/backoffice/rides/").content.decode())

    def test_dashboard_counts_pending_dossiers_and_pending_badge_in_menu(self):
        html = self.c.get("/backoffice/").content.decode()
        self.assertIn("Dossiers de chauffeurs à valider", html)
        self.assertRegex(html, r'nav-count">1<')

    def test_rides_show_real_names_of_passenger_and_driver(self):
        html = self.c.get("/backoffice/rides/").content.decode()
        self.assertIn("Sami", html)
        self.assertIn("Karim Trabelsi", html)

    def test_login_page_has_no_menu_and_no_sidebar(self):
        html = Client().get("/backoffice/login/").content.decode()
        self.assertIn("Espace d'administration", html)
        self.assertNotIn('class="sidebar"', html)
        self.assertNotIn("Tableau de bord", html)

    def test_unauthenticated_pages_are_still_protected(self):
        for url in STATIC_PAGES:
            self.assertEqual(Client().get(url).status_code, 302, url)

    def test_dark_mode_and_mobile_menu_hooks_exist(self):
        html = self.c.get("/backoffice/").content.decode()
        self.assertIn("toggleTheme", html)
        self.assertIn("menu-toggle", html)
        self.assertIn("@media (max-width: 980px)", html)
