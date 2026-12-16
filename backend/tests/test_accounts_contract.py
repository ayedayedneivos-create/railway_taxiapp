"""Contrats client/serveur des comptes (NVplan A5 / C-10) : expires_at, alias display_name, dev_phone refusé hors pilote."""
from unittest import mock

import mongomock
from bson import ObjectId
from django.test import SimpleTestCase, override_settings
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.accounts.views_me import MeView
from persistence.repositories import accounts_repo


class AccountsContractTests(SimpleTestCase):
    def setUp(self):
        self.db = mongomock.MongoClient().taxim_accounts_test
        patcher = mock.patch.object(accounts_repo, "get_db", return_value=self.db)
        patcher.start()
        self.addCleanup(patcher.stop)

    @override_settings(DEV_OTP_ENABLED=True)
    def test_session_response_contains_expires_at(self):
        resp = self.client.post("/api/v1/auth/session", {"dev_phone": "+21655111222"},
                                content_type="application/json")
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertIn("token", body)
        self.assertIn("expires_at", body)
        self.assertTrue(body["expires_at"].startswith("20"))

    @override_settings(DEV_OTP_ENABLED=False)
    def test_dev_phone_login_refused_outside_pilot_mode(self):
        resp = self.client.post("/api/v1/auth/session", {"dev_phone": "+21655111222"},
                                content_type="application/json")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.json()["error"], "MISSING_TOKEN")

    def test_patch_me_accepts_display_name_alias(self):
        user_id = ObjectId()
        self.db.users.insert_one({"_id": user_id, "phone": "+21655000001", "role": "passenger",
                                  "first_name": "Ancien", "status": "active"})

        class _User:
            is_authenticated = True
            role = "passenger"
            id = str(user_id)

        req = APIRequestFactory().patch("/api/v1/me", {"display_name": "Nouveau"}, format="json")
        force_authenticate(req, user=_User())
        resp = MeView.as_view()(req)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self.db.users.find_one({"_id": user_id})["first_name"], "Nouveau")
