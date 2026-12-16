"""Connexion du back-office : 2FA exigée par défaut ; désactivable par ADMIN_2FA_ENABLED=False (tests locaux). Base simulée (mongomock)."""
from unittest import mock

import mongomock
from django.test import Client, SimpleTestCase, override_settings

from persistence.repositories import admin_repo

EMAIL, PASSWORD = "chef@taxi.test", "motdepasse-test-123"


class AdminLogin(SimpleTestCase):
    def setUp(self):
        p = mock.patch("persistence.mongodb._db", mongomock.MongoClient().taxim_admin_login_test)
        p.start()
        self.addCleanup(p.stop)
        self.secret = admin_repo.create_admin(EMAIL, PASSWORD, "Chef", "Complet")
        self.c = Client()

    def _login(self, password=PASSWORD):
        return self.c.post("/backoffice/login/", {"action": "login", "email": EMAIL, "password": password})

    @override_settings(ADMIN_2FA_ENABLED=True)
    def test_default_asks_for_the_2fa_code(self):
        r = self._login()
        self.assertEqual((r.status_code, r["Location"]), (302, "/backoffice/login/?step=2"))
        self.assertNotIn(EMAIL, r["Location"])
        self.assertNotIn("admin_token", r.cookies)                      # pas de session sans code
        bad = self.c.post("/backoffice/login/", {"action": "verify-2fa", "email": EMAIL, "otp": "000000"})
        self.assertEqual(bad.status_code, 200)
        self.assertIn("Code 2FA incorrect", bad.content.decode())
        ok = self.c.post("/backoffice/login/", {"action": "verify-2fa", "email": EMAIL, "otp": admin_repo.totp_code(self.secret)})
        self.assertEqual((ok.status_code, ok["Location"]), (302, "/backoffice/"))
        self.assertIn("admin_token", ok.cookies)

    @override_settings(ADMIN_2FA_ENABLED=False)
    def test_without_2fa_the_password_alone_opens_the_session(self):
        r = self._login()
        self.assertEqual((r.status_code, r["Location"]), (302, "/backoffice/"))
        self.assertIn("admin_token", r.cookies)
        self.assertEqual(self.c.get("/backoffice/alerts/").status_code, 200)
        self.assertTrue(admin_repo.get_audit_events(10))
        self.assertTrue(self.c.get("/backoffice/login/").content.decode().count("Se connecter"))

    @override_settings(ADMIN_2FA_ENABLED=False)
    def test_a_wrong_password_is_refused_even_without_2fa(self):
        r = self._login("mauvais-mot-de-passe")
        self.assertEqual(r.status_code, 200)
        self.assertIn("Identifiants incorrects", r.content.decode())
        self.assertNotIn("admin_token", r.cookies)
        self.assertEqual(Client().get("/backoffice/alerts/").status_code, 302)       # toujours protégé sans session

    def test_login_page_has_no_prefilled_demo_credentials(self):
        html = Client().get("/backoffice/login/").content.decode()
        self.assertNotIn("DemoTaxi!2026", html)
        self.assertNotIn("admin@taxi.test", html)
        step2 = Client().get("/backoffice/login/?step=2").content.decode()
        self.assertNotIn("123456</strong>", step2)
