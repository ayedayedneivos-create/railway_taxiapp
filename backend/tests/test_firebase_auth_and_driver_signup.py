"""Tests unitaires : FIREBASE_CREDENTIALS_JSON (Railway), vérification stricte Firebase Auth et rôle driver."""
from __future__ import annotations

import base64
import json
import os
import sys
import tempfile
import types
from unittest import mock

import mongomock
from django.test import SimpleTestCase, override_settings

from apps.accounts import firebase_credentials, views_auth
from domain.exceptions import FirebaseTokenInvalid
from domain.services import fcm_service
from persistence.repositories import accounts_repo, driver_application_repo

SAMPLE_SA = {
    "type": "service_account",
    "project_id": "koursa-test-331971810822",
    "private_key_id": "test-key-id",
    "private_key": "-----BEGIN PRIVATE KEY-----\\nTEST_ONLY_NOT_A_REAL_KEY\\n-----END PRIVATE KEY-----\\n",
    "client_email": "firebase-adminsdk@koursa-test.iam.gserviceaccount.com",
    "client_id": "1234567890",
}


class FirebaseCredentialsLoaderTests(SimpleTestCase):
    def test_loads_raw_json_and_normalizes_escaped_newlines(self):
        raw = json.dumps(SAMPLE_SA)
        with override_settings(FIREBASE_CREDENTIALS_JSON=raw, FIREBASE_CREDENTIALS_PATH=""):
            self.assertTrue(firebase_credentials.has_firebase_credentials())
            info = firebase_credentials.load_firebase_service_account_info()
            self.assertEqual(info["project_id"], "koursa-test-331971810822")
            self.assertEqual(info["client_email"], SAMPLE_SA["client_email"])
            self.assertIn("\n", info["private_key"])
            self.assertNotIn("\\n", info["private_key"])

    def test_loads_base64_encoded_json(self):
        b64 = base64.b64encode(json.dumps(SAMPLE_SA).encode("utf-8")).decode("ascii")
        with override_settings(FIREBASE_CREDENTIALS_JSON=b64, FIREBASE_CREDENTIALS_PATH=""):
            info = firebase_credentials.load_firebase_service_account_info()
            self.assertEqual(info["project_id"], "koursa-test-331971810822")

    def test_rejects_malformed_json_or_wrong_type(self):
        with override_settings(FIREBASE_CREDENTIALS_JSON="not-json-not-base64", FIREBASE_CREDENTIALS_PATH=""):
            with self.assertRaises(ValueError):
                firebase_credentials.load_firebase_service_account_info()

        bad = dict(SAMPLE_SA, type="authorized_user")
        with override_settings(FIREBASE_CREDENTIALS_JSON=json.dumps(bad), FIREBASE_CREDENTIALS_PATH=""):
            with self.assertRaises(ValueError):
                firebase_credentials.load_firebase_service_account_info()

    def test_loads_from_path_when_json_empty(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as fh:
            json.dump(SAMPLE_SA, fh)
            tmp_path = fh.name
        try:
            with override_settings(FIREBASE_CREDENTIALS_JSON="", FIREBASE_CREDENTIALS_PATH=tmp_path):
                self.assertTrue(firebase_credentials.has_firebase_credentials())
                info = firebase_credentials.load_firebase_service_account_info()
                self.assertEqual(info["project_id"], "koursa-test-331971810822")
        finally:
            os.unlink(tmp_path)

    def test_returns_none_when_no_source_configured(self):
        with override_settings(FIREBASE_CREDENTIALS_JSON="", FIREBASE_CREDENTIALS_PATH=""):
            self.assertFalse(firebase_credentials.has_firebase_credentials())
            self.assertIsNone(firebase_credentials.load_firebase_service_account_info())

    def test_fcm_service_uses_firebase_credentials_json(self):
        fcm_service._clear_credential_cache()
        fake_creds = mock.Mock(valid=True, token="fake-access-token")
        with override_settings(FIREBASE_CREDENTIALS_JSON=json.dumps(SAMPLE_SA), FIREBASE_CREDENTIALS_PATH=""), \
             mock.patch.object(
                 fcm_service.service_account.Credentials,
                 "from_service_account_info",
                 return_value=fake_creds,
             ) as from_info:
            creds, project_id = fcm_service._load_fcm_credentials()
            self.assertIs(creds, fake_creds)
            self.assertEqual(project_id, "koursa-test-331971810822")
            from_info.assert_called_once()
        fcm_service._clear_credential_cache()


class FirebasePhoneSessionAndDriverRoleTests(SimpleTestCase):
    def setUp(self):
        self.db = mongomock.MongoClient().taxim_firebase_phone_test
        for target in (accounts_repo, driver_application_repo):
            patcher = mock.patch.object(target, "get_db", return_value=self.db)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_verify_firebase_token_initializes_from_json_and_checks_revoked(self):
        fake_fb = types.ModuleType("firebase_admin")
        fake_fb._apps = {}
        init_mock = mock.Mock(side_effect=lambda c: fake_fb._apps.setdefault("default", c))
        fake_fb.initialize_app = init_mock

        fake_auth = types.ModuleType("firebase_admin.auth")
        verify_mock = mock.Mock(return_value={"uid": "fb-uid-1", "phone_number": "+21655123456"})
        fake_auth.verify_id_token = verify_mock

        fake_cred = types.ModuleType("firebase_admin.credentials")
        cert_mock = mock.Mock(return_value="cert-obj")
        fake_cred.Certificate = cert_mock

        with override_settings(FIREBASE_CREDENTIALS_JSON=json.dumps(SAMPLE_SA), FIREBASE_CREDENTIALS_PATH=""), \
             mock.patch.dict(sys.modules, {
                 "firebase_admin": fake_fb,
                 "firebase_admin.auth": fake_auth,
                 "firebase_admin.credentials": fake_cred,
             }):
            verified = views_auth._verify_firebase_token("real-looking-jwt-token")

        self.assertEqual(verified, {"phone": "+21655123456", "uid": "fb-uid-1"})
        cert_mock.assert_called_once()
        passed_info = cert_mock.call_args[0][0]
        self.assertIsInstance(passed_info, dict)
        self.assertEqual(passed_info["project_id"], "koursa-test-331971810822")
        init_mock.assert_called_once_with("cert-obj")
        verify_mock.assert_called_once_with("real-looking-jwt-token", check_revoked=True)

    def test_verify_firebase_token_fails_without_credentials(self):
        fake_fb = types.ModuleType("firebase_admin")
        fake_fb._apps = {}
        fake_auth = types.ModuleType("firebase_admin.auth")
        fake_cred = types.ModuleType("firebase_admin.credentials")

        with override_settings(FIREBASE_CREDENTIALS_JSON="", FIREBASE_CREDENTIALS_PATH=""), \
             mock.patch.dict(sys.modules, {
                 "firebase_admin": fake_fb,
                 "firebase_admin.auth": fake_auth,
                 "firebase_admin.credentials": fake_cred,
             }):
            with self.assertRaises(FirebaseTokenInvalid):
                views_auth._verify_firebase_token("some-token")

    @override_settings(DEV_OTP_ENABLED=False)
    def test_production_firebase_driver_signup_creates_draft_locked_driver_and_dossier(self):
        with mock.patch.object(
            views_auth,
            "_verify_firebase_token",
            return_value={"phone": "+21622334455", "uid": "uid-driver-1"},
        ) as verify_mock:
            resp = self.client.post(
                "/api/v1/auth/session",
                {"firebase_token": "valid-firebase-id-token", "role": "driver", "platform": "android"},
                content_type="application/json",
            )

        self.assertEqual(resp.status_code, 200)
        verify_mock.assert_called_once_with("valid-firebase-id-token")
        body = resp.json()
        self.assertEqual(body["user"]["role"], "driver")
        self.assertEqual(body["user"]["phone"], "+21622334455")

        user_doc = self.db.users.find_one({"phone": "+21622334455"})
        self.assertIsNotNone(user_doc)
        self.assertEqual(user_doc["role"], "driver")
        self.assertTrue(user_doc["role_locked"])

        prof = self.db.driver_profiles.find_one({"user_id": user_doc["_id"]})
        self.assertIsNotNone(prof)
        self.assertEqual(prof["application_status"], "DRAFT")
        self.assertFalse(prof["enabled"])
        self.assertEqual(prof["availability"], "HORS_LIGNE")
        self.assertEqual(prof["personal"]["phone"], "+21622334455")

        dossier = self.db.driver_compliance.find_one({"driver_id": str(user_doc["_id"])})
        self.assertIsNotNone(dossier)
        self.assertEqual(dossier["phone"], "+21622334455")

    @override_settings(DEV_OTP_ENABLED=False)
    def test_production_firebase_passenger_signup_and_existing_role_preserved(self):
        with mock.patch.object(
            views_auth,
            "_verify_firebase_token",
            return_value={"phone": "+21655667788", "uid": "uid-pass-1"},
        ):
            r1 = self.client.post(
                "/api/v1/auth/session",
                {"firebase_token": "valid-firebase-id-token", "role": "passenger"},
                content_type="application/json",
            )
            self.assertEqual(r1.status_code, 200)
            self.assertEqual(r1.json()["user"]["role"], "passenger")

            # Reconnexion du même numéro en demandant "driver" -> le rôle existant est STRICTEMENT conservé.
            r2 = self.client.post(
                "/api/v1/auth/session",
                {"firebase_token": "valid-firebase-id-token", "role": "driver"},
                content_type="application/json",
            )
            self.assertEqual(r2.status_code, 200)
            self.assertEqual(r2.json()["user"]["role"], "passenger")

    def test_healthcheck_returns_200_ok(self):
        resp = self.client.get("/health")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), {"status": "ok"})
