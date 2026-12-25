"""
Tests complets du mode DÉMONSTRATION STAGING Koursa (Section 10 : TEST A → TEST F) :
- TEST A : OTP fixe exclusivement (+21628254235 / 123456), refus de tout autre numéro ou code.
- TEST B : Dossier Chauffeur prérempli 4 étapes + données provisoires + persistance + accès espace Chauffeur
  + disponibilité/GPS en staging uniquement, sans valider les pièces provisoires (approved_count == 0).
- TEST C : Reconnexion sans doublon, récupération du compte et du dossier persisté.
- TEST D : Google Sign-In sans régression.
- TEST E : Consultation dans Admin Web avec badges de démonstration et pièces provisoires.
- TEST F : Sécurité stricte (refus hors staging, refus token démo en prod, refus compte réel,
  refus 409 ROLE_CONFLICT sans bascule automatique de rôle, vrai chauffeur non validé toujours bloqué 403).
"""
from datetime import datetime, timezone
from unittest.mock import patch

import mongomock
from django.test import SimpleTestCase, override_settings
from rest_framework.test import APIClient

from apps.accounts.staging_auth import (
    is_phone_allowed_for_staging,
    is_valid_staging_otp_code,
)
from persistence import mongodb
from persistence.repositories import (
    accounts_repo,
    admin_repo,
    cities_repo,
    compliance_repo,
    driver_application_repo,
    notifications_repo,
)
from persistence.repositories.driver_application_repo import admin_dossier


GOOGLE_CLIENT_ID = "331971810822-ps0316k1jt4579cmdn8e68fm6ohj8a12.apps.googleusercontent.com"
DEMO_PHONE = "+21628254235"
DEMO_OTP = "123456"


@override_settings(
    APP_ENV="staging",
    STAGING_OTP_ENABLED=True,
    STAGING_PROVISIONAL_DOSSIER_ENABLED=True,
    STAGING_DEMO_PHONE=DEMO_PHONE,
    STAGING_DEMO_OTP=DEMO_OTP,
    DEV_OTP_ENABLED=False,
    GOOGLE_OAUTH_CLIENT_IDS=[GOOGLE_CLIENT_ID],
    ADMIN_2FA_ENABLED=False,
)
class StagingModeCompleteTests(SimpleTestCase):
    def setUp(self):
        self.db = mongomock.MongoClient()["koursa_staging"]
        p_db = patch.object(mongodb, "_db", self.db)
        p_db.start()
        self.addCleanup(p_db.stop)
        for mod in (mongodb, accounts_repo, admin_repo, cities_repo, compliance_repo, driver_application_repo, notifications_repo):
            if hasattr(mod, "get_db"):
                p = patch.object(mod, "get_db", return_value=self.db)
                p.start()
                self.addCleanup(p.stop)
        self.client = APIClient()

    # ── Helpers purs : uniquement +21628254235 et 123456 ──────────────────────
    def test_fixed_demo_phone_and_otp_rules(self):
        self.assertTrue(is_valid_staging_otp_code("123456"))
        for bad_code in ("000000", "654321", "111111", "12345", "1234567", "12a456", "", None, True):
            self.assertFalse(is_valid_staging_otp_code(bad_code))

        for ok_phone in ("+21628254235", "+216 28 254 235", "28254235", "0021628254235"):
            self.assertTrue(is_phone_allowed_for_staging(ok_phone))
        for bad_phone in ("+21699123456", "+21655000001", "+21622111222", "+21628254236", "", None):
            self.assertFalse(is_phone_allowed_for_staging(bad_phone))

    def test_service_status_advertises_staging_capabilities_from_server(self):
        resp = self.client.get("/api/v1/service/status")
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["app_env"], "staging")
        self.assertTrue(body["auth"]["staging_otp_enabled"])
        self.assertTrue(body["auth"]["staging_provisional_dossier_enabled"])

        with override_settings(APP_ENV="production", STAGING_OTP_ENABLED=False, STAGING_PROVISIONAL_DOSSIER_ENABLED=False):
            prod_resp = self.client.get("/api/v1/service/status")
            self.assertEqual(prod_resp.status_code, 200)
            self.assertEqual(prod_resp.json()["app_env"], "production")
            self.assertFalse(prod_resp.json()["auth"]["staging_otp_enabled"])
            self.assertFalse(prod_resp.json()["auth"]["staging_provisional_dossier_enabled"])

    # ── TEST A — OTP FIXE (+21628254235 / 123456) + REFUS AUTRES VALEURS ──────
    def test_A_fixed_otp_passenger_success_and_rejects_other_phone_or_code(self):
        # 1. Autre numéro refusé (403)
        r_bad_phone = self.client.post(
            "/api/v1/auth/session",
            {"auth_mode": "staging_otp", "phone": "+21699111222", "otp_code": DEMO_OTP, "role": "passenger"},
            format="json",
        )
        self.assertEqual(r_bad_phone.status_code, 403)
        self.assertEqual(r_bad_phone.json()["error"], "STAGING_PHONE_NOT_ALLOWED")

        # 2. Autre code refusé (401)
        r_bad_code = self.client.post(
            "/api/v1/auth/session",
            {"auth_mode": "staging_otp", "phone": DEMO_PHONE, "otp_code": "000000", "role": "passenger"},
            format="json",
        )
        self.assertEqual(r_bad_code.status_code, 401)
        self.assertEqual(r_bad_code.json()["error"], "INVALID_OTP_CODE")

        # 3. Numéro et code fixes acceptés sans firebase_token
        resp = self.client.post(
            "/api/v1/auth/session",
            {
                "auth_mode": "staging_otp",
                "phone": "28254235",
                "otp_code": DEMO_OTP,
                "role": "passenger",
                "device_id": "android-demo",
                "platform": "android",
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertTrue(data["created"])
        self.assertEqual(data["auth_mode"], "staging_otp")
        self.assertTrue(data["is_staging_demo"])
        self.assertEqual(data["user"]["role"], "passenger")
        self.assertEqual(data["user"]["phone"], DEMO_PHONE)

        # Accès protégé /api/v1/me OK
        me_resp = self.client.get("/api/v1/me", HTTP_AUTHORIZATION=f"Bearer {data['token']}")
        self.assertEqual(me_resp.status_code, 200)
        self.assertEqual(me_resp.json()["id"], data["user"]["id"])

    # ── TEST B, C & E — DOSSIER CHAUFFEUR PRÉREMPLI, ACCÈS, RECONNEXION, ADMIN ─
    def test_B_C_E_driver_demo_dossier_access_reconnect_and_admin_web(self):
        # 1. Authentification Chauffeur OTP fixe (+21628254235 / 123456)
        resp = self.client.post(
            "/api/v1/auth/session",
            {"auth_mode": "staging_otp", "phone": DEMO_PHONE, "otp_code": DEMO_OTP, "role": "driver"},
            format="json",
        )
        self.assertEqual(resp.status_code, 200)
        auth_data = resp.json()
        token = auth_data["token"]
        driver_id = auth_data["user"]["id"]
        self.assertEqual(auth_data["user"]["role"], "driver")
        self.assertEqual(auth_data["user"]["application_status"], "DRAFT")
        self.assertFalse(auth_data["user"]["staging_demo_access"])

        # Avant "Terminer", le chauffeur ne peut pas encore se mettre en ligne
        r_before = self.client.post(
            "/api/v1/driver/status",
            {"availability": "DISPONIBLE"},
            format="json",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )
        self.assertEqual(r_before.status_code, 403)

        # 2. Enregistrement des 4 étapes préremplies (Infos, Documents provisoires, Véhicule, Photo démo)
        save_resp = self.client.post(
            "/api/v1/driver/application",
            {
                "personal": {
                    "first_name": "Chauffeur",
                    "last_name": "Démonstration",
                    "phone": DEMO_PHONE,
                    "address": "Monastir, Tunisie",
                    "birth_date": "1990-01-15",
                    "id_number": "DEMO-CIN-001",
                },
                "vehicle": {
                    "brand": "Toyota",
                    "model": "Yaris",
                    "year": 2022,
                    "color": "Blanc",
                    "plate": "TEST-KOURSA-001",
                    "vehicle_type": "standard",
                    "seats": 4,
                },
                "email": "chauffeur.demo@koursa.staging.test",
                "provisional": {
                    "staging_test": True,
                    "documents": [0, 1, 2, 8, 9],
                    "profile_photo": True,
                },
            },
            format="json",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )
        self.assertEqual(save_resp.status_code, 200)
        self.assertEqual(save_resp.json()["errors"], {})

        # 3. Bouton "Terminer" -> finalisation + accès démo staging (pièces JAMAIS APPROUVE)
        submit_resp = self.client.post(
            "/api/v1/driver/application/submit",
            {"provisional_staging": True},
            format="json",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )
        self.assertEqual(submit_resp.status_code, 200)
        submitted = submit_resp.json()["application"]
        self.assertEqual(submitted["status"], "PENDING_REVIEW")
        self.assertTrue(submitted["is_staging_demo"])
        self.assertTrue(submitted["provisional_dossier"])
        self.assertTrue(submitted["staging_demo_access"])

        # Aucune pièce provisoire ne doit être marquée APPROUVE
        for d in submitted["documents"]:
            self.assertNotEqual(d["status"], "APPROUVE")

        # Le compte démo peut maintenant accéder à l'espace Chauffeur et passer DISPONIBLE + GPS en staging
        r_online = self.client.post(
            "/api/v1/driver/status",
            {"availability": "DISPONIBLE"},
            format="json",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )
        self.assertEqual(r_online.status_code, 200)
        self.assertEqual(r_online.json()["availability"], "DISPONIBLE")

        r_loc = self.client.post(
            "/api/v1/driver/location",
            {
                "lon": 10.8262,
                "lat": 35.7643,
                "precision_m": 10,
                "captured_at": datetime.now(timezone.utc).isoformat(),
                "sequence": 1,
                "device_session_id": "demo-sess",
            },
            format="json",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )
        self.assertEqual(r_loc.status_code, 200)

        # 4. TEST C — Reconnexion sans doublon : compte & dossier conservés
        reconnect = self.client.post(
            "/api/v1/auth/session",
            {"auth_mode": "staging_otp", "phone": DEMO_PHONE, "otp_code": DEMO_OTP, "role": "driver"},
            format="json",
        )
        self.assertEqual(reconnect.status_code, 200)
        self.assertFalse(reconnect.json()["created"])
        self.assertEqual(reconnect.json()["user"]["id"], driver_id)
        self.assertTrue(reconnect.json()["user"]["staging_demo_access"])
        self.assertEqual(self.db.users.count_documents({"phone": DEMO_PHONE}), 1)

        # 5. TEST E — Consultation dans Admin Web (dossier provisoire clairement identifié, 0 approuvés)
        dossier_view = admin_dossier(driver_id)
        self.assertIsNotNone(dossier_view)
        self.assertTrue(dossier_view["is_staging_demo"])
        self.assertTrue(dossier_view["provisional_dossier"])
        self.assertEqual(dossier_view["approved_count"], 0)
        self.assertEqual(dossier_view["vehicle"]["plate"], "TEST-KOURSA-001")

        admin_repo.create_admin("admin.staging@koursa.tn", "AdminTest#2026!", name="Admin Staging", profile="Complet")
        login_resp = self.client.post(
            "/backoffice/login/",
            {"action": "login", "email": "admin.staging@koursa.tn", "password": "AdminTest#2026!"},
        )
        self.assertEqual(login_resp.status_code, 302)

        detail_resp = self.client.get(f"/backoffice/drivers/{driver_id}/")
        self.assertEqual(detail_resp.status_code, 200)
        html = detail_resp.content.decode("utf-8")
        self.assertIn("Chauffeur Démonstration", html)
        self.assertIn("TEST-KOURSA-001", html)
        self.assertIn("Compte de démonstration STAGING", html)
        self.assertIn("Provisoire (test)", html)

    # ── TEST D — GOOGLE SIGN-IN PRÉSERVÉ ──────────────────────────────────────
    def test_D_google_sign_in_works_without_regression(self):
        fake_claims = {
            "sub": "google-sub-demo-001",
            "email": "passager.google@example.com",
            "given_name": "Sami",
            "family_name": "Trabelsi",
            "name": "Sami Trabelsi",
            "picture": "https://example.com/p.jpg",
        }
        with patch("apps.accounts.google_auth.verify_google_id_token", return_value=fake_claims):
            resp = self.client.post(
                "/api/v1/auth/google",
                {"id_token": "verified-google-jwt", "role": "passenger"},
                format="json",
            )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["user"]["role"], "passenger")
        self.assertEqual(resp.json()["user"]["auth_provider"], "google")
        self.assertFalse(resp.json()["user"]["is_staging_demo"])

    # ── TEST F — PROTECTION STRICTE (HORS STAGING, COMPTE RÉEL, CONFLIT RÔLE) ─
    def test_F_security_refuses_staging_in_prod_real_accounts_and_role_conflicts(self):
        # 1. Hors staging (production) : auth_mode=staging_otp refusé (403) + firebase_token toujours requis (400)
        with override_settings(APP_ENV="production", STAGING_OTP_ENABLED=False, STAGING_PROVISIONAL_DOSSIER_ENABLED=False):
            resp = self.client.post(
                "/api/v1/auth/session",
                {"auth_mode": "staging_otp", "phone": DEMO_PHONE, "otp_code": DEMO_OTP, "role": "passenger"},
                format="json",
            )
            self.assertEqual(resp.status_code, 403)
            self.assertEqual(resp.json()["error"], "STAGING_AUTH_DISABLED")

            resp_prod = self.client.post(
                "/api/v1/auth/session",
                {"phone": DEMO_PHONE, "role": "passenger"},
                format="json",
            )
            self.assertEqual(resp_prod.status_code, 400)
            self.assertEqual(resp_prod.json()["error"], "MISSING_TOKEN")

        # 2. Compte de démonstration créé en staging : son jeton est REFUSÉ en production (401)
        stg_resp = self.client.post(
            "/api/v1/auth/session",
            {"auth_mode": "staging_otp", "phone": DEMO_PHONE, "otp_code": DEMO_OTP, "role": "passenger"},
            format="json",
        )
        self.assertEqual(stg_resp.status_code, 200)
        demo_token = stg_resp.json()["token"]

        with override_settings(APP_ENV="production", STAGING_OTP_ENABLED=False, STAGING_PROVISIONAL_DOSSIER_ENABLED=False):
            r_me_prod = self.client.get("/api/v1/me", HTTP_AUTHORIZATION=f"Bearer {demo_token}")
            self.assertEqual(r_me_prod.status_code, 401)

        # 3. Même numéro (+21628254235) et même code (123456) autorisés séparément pour Passager ET Chauffeur
        # (deux comptes distincts avec rôles verrouillés, sans jamais modifier le rôle du compte Passager).
        passenger_id = stg_resp.json()["user"]["id"]
        r_driver = self.client.post(
            "/api/v1/auth/session",
            {"auth_mode": "staging_otp", "phone": DEMO_PHONE, "otp_code": DEMO_OTP, "role": "driver"},
            format="json",
        )
        self.assertEqual(r_driver.status_code, 200)
        driver_data = r_driver.json()
        self.assertEqual(driver_data["user"]["role"], "driver")
        self.assertNotEqual(driver_data["user"]["id"], passenger_id)
        self.assertEqual(self.db.users.count_documents({"phone": DEMO_PHONE}), 2)
        self.assertEqual(
            self.db.users.find_one({"phone": DEMO_PHONE, "role": "passenger"})["role"],
            "passenger",
        )
        self.assertEqual(
            self.db.users.find_one({"phone": DEMO_PHONE, "role": "driver"})["role"],
            "driver",
        )
        # Reconnexion Passager retrouve le même compte Passager sans doublon
        r_pass_again = self.client.post(
            "/api/v1/auth/session",
            {"auth_mode": "staging_otp", "phone": DEMO_PHONE, "otp_code": DEMO_OTP, "role": "passenger"},
            format="json",
        )
        self.assertEqual(r_pass_again.status_code, 200)
        self.assertFalse(r_pass_again.json()["created"])
        self.assertEqual(r_pass_again.json()["user"]["id"], passenger_id)

        # 4. Compte RÉEL préexistant (is_staging_test=False) : contournement REFUSÉ (403)
        self.db.users.delete_many({"phone": DEMO_PHONE})
        self.db.users.insert_one({
            "phone": DEMO_PHONE,
            "role": "passenger",
            "auth_provider": "firebase_phone",
            "first_name": "VraiClient",
            "status": "active",
            "role_locked": True,
            "is_staging_test": False,
        })
        resp_real = self.client.post(
            "/api/v1/auth/session",
            {"auth_mode": "staging_otp", "phone": DEMO_PHONE, "otp_code": DEMO_OTP, "role": "passenger"},
            format="json",
        )
        self.assertEqual(resp_real.status_code, 403)
        self.assertEqual(resp_real.json()["error"], "STAGING_REAL_ACCOUNT_FORBIDDEN")

        # 5. Un vrai chauffeur non validé reste strictement bloqué même en staging
        real_drv, _ = accounts_repo.create_phone_driver(phone="+21622000999", first_name="VraiChauffeur")
        real_drv_tok = accounts_repo.create_session(str(real_drv["_id"]), "dev", "android")
        r_real_drv = self.client.post(
            "/api/v1/driver/status",
            {"availability": "DISPONIBLE"},
            format="json",
            HTTP_AUTHORIZATION=f"Bearer {real_drv_tok}",
        )
        self.assertEqual(r_real_drv.status_code, 403)
