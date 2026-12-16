"""Profil d'un compte Google : la réponse de connexion et /me exposent display_name, e-mail et photo (mongomock, signature simulée)."""
import json
from unittest import mock

import mongomock
from django.test import Client, SimpleTestCase, override_settings

from persistence.repositories import accounts_repo

CLIENT_ID = "123456789-test.apps.googleusercontent.com"
CLAIMS = {"sub": "g-9", "email": "sami@example.com", "email_verified": True, "aud": CLIENT_ID, "iss": "https://accounts.google.com",
          "name": "Sami Ben Ali", "given_name": "Sami", "family_name": "Ben Ali", "picture": "https://lh3.example/p.jpg"}


@override_settings(GOOGLE_OAUTH_CLIENT_IDS=[CLIENT_ID], DEV_OTP_ENABLED=True, DEBUG=True)
class GoogleProfileDisplay(SimpleTestCase):
    def setUp(self):
        p = mock.patch("persistence.mongodb._db", mongomock.MongoClient().taxim_profile_test)
        p.start()
        self.addCleanup(p.stop)
        accounts_repo._auth_indexes_ready = False
        self.client = Client()

    def _login(self, role):
        with mock.patch("apps.accounts.google_auth._verify_signature", return_value=CLAIMS):
            r = self.client.post("/api/v1/auth/google", json.dumps({"id_token": "x" * 40, "role": role}), content_type="application/json")
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()

    def _me(self, body):
        return self.client.get("/api/v1/me", HTTP_AUTHORIZATION=f"Bearer {body['token']}").json()

    def test_passenger_session_and_me(self):
        body = self._login("passenger")
        self.assertEqual(body["user"]["role"], "passenger")
        self.assertEqual(body["user"]["display_name"], "Sami Ben Ali")
        self.assertEqual(body["user"]["email"], "sami@example.com")
        self.assertEqual(body["user"]["picture_url"], "https://lh3.example/p.jpg")
        me = self._me(body)
        self.assertEqual((me["display_name"], me["email"], me["picture_url"]), ("Sami Ben Ali", "sami@example.com", "https://lh3.example/p.jpg"))

    def test_driver_session_and_me(self):
        body = self._login("driver")
        self.assertEqual(body["user"]["role"], "driver")
        self.assertEqual(body["user"]["display_name"], "Sami Ben Ali")
        me = self._me(body)
        self.assertEqual((me["display_name"], me["email"]), ("Sami Ben Ali", "sami@example.com"))

    def test_phone_account_unchanged(self):
        r = self.client.post("/api/v1/auth/session", json.dumps({"dev_phone": "+21698765432", "role": "passenger"}), content_type="application/json")
        self.assertEqual(r.status_code, 200, r.content)
        u = r.json()["user"]
        self.assertEqual(u["phone"], "+21698765432")
        self.assertEqual(u["role"], "passenger")
