"""
Tests de non-régression pour les remédiations de l'Audit 2 (Sécurité : SEC-01..SEC-22).

Exécuté sur base mongomock en mémoire (aucun accès MongoDB réel ni réseau externe).
"""
import io
import os
import shutil
import sys
import tempfile
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import mongomock
from bson import ObjectId
from django.conf import settings
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, SimpleTestCase, override_settings
from PIL import Image
from pymongo.errors import ServerSelectionTimeoutError
from rest_framework.test import APIClient

from apps.accounts import views_auth
from domain.exceptions import FirebaseTokenInvalid
from apps.drivers import views as driver_views
from apps.reports import views as reports_views
from apps.rides import serializers as ride_serializers
from apps.rides import views_rides, views_scheduled
from backoffice import views as bo_views
from domain.services import (
    availability_service,
    dispatch_service,
    fcm_service,
    idempotency,
    ride_service,
    scheduled_ride_service,
)
from persistence import mongodb
from persistence.repositories import (
    accounts_repo,
    admin_repo,
    compliance_repo,
    driver_application_repo,
    notifications_repo,
    offers_repo,
    rides_repo,
    scheduled_rides_repo,
    supervision_repo,
    support_repo,
)

MONASTIR = {"label": "Monastir Centre", "coordinates": [10.8261, 35.7643]}
SOUSSE = {"label": "Sousse Médina", "coordinates": [10.6346, 35.8256]}


def _png_bytes(size=(80, 80)) -> bytes:
    buf = io.BytesIO()
    Image.frombytes("RGB", size, os.urandom(size[0] * size[1] * 3)).save(buf, "PNG")
    return buf.getvalue()


class AuditSecurityRemediationTests(SimpleTestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)

        self.db = mongomock.MongoClient().taxim_audit_sec_fixes
        p_db = mock.patch("persistence.mongodb._db", self.db)
        p_db.start()
        self.addCleanup(p_db.stop)

        for mod in (
            accounts_repo,
            admin_repo,
            compliance_repo,
            driver_application_repo,
            notifications_repo,
            offers_repo,
            rides_repo,
            scheduled_rides_repo,
            supervision_repo,
            support_repo,
            availability_service,
            dispatch_service,
            fcm_service,
            idempotency,
            ride_service,
            scheduled_ride_service,
            ride_serializers,
            bo_views,
            views_rides,
            views_scheduled,
            reports_views,
            driver_views,
        ):
            if hasattr(mod, "get_db"):
                patcher = mock.patch.object(mod, "get_db", return_value=self.db)
                patcher.start()
                self.addCleanup(patcher.stop)

        if hasattr(dispatch_service, "_orig_get_db"):
            p_orig = mock.patch.object(dispatch_service, "_orig_get_db", return_value=self.db)
            p_orig.start()
            self.addCleanup(p_orig.stop)

        accounts_repo._auth_indexes_ready = False
        self.tmp_docs = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp_docs, True)
        docs_ctx = override_settings(DRIVER_DOCS_DIR=self.tmp_docs)
        docs_ctx.enable()
        self.addCleanup(docs_ctx.disable)

        self.api = APIClient()
        self.web = Client()

    # ── Helpers ───────────────────────────────────────────────────────────────
    def _add_passenger(self, phone="+21698000101", name="Amira Ben Ali"):
        uid = ObjectId()
        self.db.users.insert_one({
            "_id": uid,
            "role": "passenger",
            "phone": phone,
            "status": "active",
            "display_name": name,
            "first_name": name.split()[0],
            "last_name": name.split()[-1],
        })
        tok = accounts_repo.create_session(str(uid), f"dev-p-{uid}", "android")
        return uid, tok

    def _add_driver(
        self,
        *,
        phone="+21699000101",
        name="Karim Chauffeur",
        coords=None,
        application_status="APPROVED",
        user_status="active",
        enabled=True,
    ):
        uid = ObjectId()
        user_doc = {
            "_id": uid,
            "role": "driver",
            "status": user_status,
            "display_name": name,
            "first_name": name.split()[0],
            "last_name": name.split()[-1],
            "email": f"drv-{uid}@koursa.test",
            "email_normalized": f"drv-{uid}@koursa.test",
            "google_sub": f"gsub-{uid}",
        }
        if phone is not None:
            user_doc["phone"] = phone
        self.db.users.insert_one(user_doc)
        prof = {
            "user_id": uid,
            "display_name": name,
            "availability": "DISPONIBLE",
            "enabled": enabled,
            "application_status": application_status,
            "vehicle_model": "Peugeot 301",
            "vehicle_plate": "123 TUN 4567",
            "rating_avg": 4.9,
        }
        if coords is not None:
            prof["last_location"] = {
                "type": "Point",
                "coordinates": coords,
                "precision_m": 8,
                "captured_at": datetime.now(timezone.utc),
            }
        self.db.driver_profiles.insert_one(prof)
        tok = accounts_repo.create_session(str(uid), f"dev-d-{uid}", "android")
        return uid, tok

    def _create_admin_with_session(self, *, email="sec@koursa.test", profile="Complet"):
        secret = admin_repo.create_admin(email, "MotDePasse-Fort-2026!", f"Admin {profile}", profile)
        session, err = admin_repo.verify_admin_2fa(email, admin_repo.totp_code(secret))
        self.assertIsNone(err)
        return session["token"], secret

    # ── SEC-01 ────────────────────────────────────────────────────────────────
    def test_sec01_dev_otp_disabled_by_default_and_dev_header_rejected(self):
        self.assertFalse(settings.DEV_OTP_ENABLED)
        self._add_passenger(phone="+21698111222")
        with override_settings(DEBUG=True, DEV_OTP_ENABLED=True):
            res = self.api.get("/api/v1/rides", HTTP_X_DEV_PHONE="+21698111222")
        self.assertEqual(res.status_code, 401)

    # ── SEC-05 ────────────────────────────────────────────────────────────────
    def test_sec05_backoffice_rbac_enforced_across_views(self):
        _, _ = self._add_driver()
        tok_sup, _ = self._create_admin_with_session(email="sup-bo@koursa.test", profile="Support")
        self.web.cookies["admin_token"] = tok_sup

        drv = self.db.users.find_one({"role": "driver"})
        self.assertEqual(self.web.get(f"/backoffice/drivers/{drv['_id']}/").status_code, 403)
        self.assertEqual(self.web.get("/backoffice/export/rides.csv").status_code, 403)
        self.assertEqual(self.web.get("/backoffice/settings/").status_code, 403)

        tok_exp, _ = self._create_admin_with_session(email="exp-bo@koursa.test", profile="Exploitation")
        self.web.cookies["admin_token"] = tok_exp
        self.assertEqual(self.web.get("/backoffice/supervision/").status_code, 200)
        self.assertEqual(self.web.get("/backoffice/drivers/").status_code, 403)

    # ── SEC-06 ────────────────────────────────────────────────────────────────
    def test_sec06_admin_api_rbac_enforced(self):
        tok_sup, _ = self._create_admin_with_session(email="sup-api@koursa.test", profile="Support")
        headers = {"HTTP_X_ADMIN_TOKEN": tok_sup}

        self.assertEqual(self.api.get("/api/v1/admin/drivers", **headers).status_code, 403)
        self.assertEqual(self.api.get("/api/v1/admin/incidents", **headers).status_code, 403)
        self.assertEqual(self.api.get("/api/v1/admin/scheduled-rides", **headers).status_code, 403)
        self.assertEqual(self.api.get("/api/v1/admin/audit", **headers).status_code, 403)
        self.assertEqual(self.api.get("/api/v1/admin/complaints", **headers).status_code, 200)

    # ── SEC-08 ────────────────────────────────────────────────────────────────
    def test_sec08_public_register_route_removed(self):
        res = self.api.post(
            "/api/v1/me/register",
            {"phone": "+21698000999", "consents": {"terms": True}},
            format="json",
        )
        self.assertEqual(res.status_code, 404)

    # ── SEC-09 ────────────────────────────────────────────────────────────────
    def test_sec09_admin_suspension_and_logout_invalidate_active_sessions(self):
        tok, _ = self._create_admin_with_session(email="suspend-me@koursa.test", profile="Complet")
        self.assertIsNotNone(admin_repo.get_admin_session(tok))

        self.db.admin_users.update_one({"email": "suspend-me@koursa.test"}, {"$set": {"status": "SUSPENDU"}})
        self.assertIsNone(admin_repo.get_admin_session(tok))
        self.assertEqual(self.api.get("/api/v1/admin/dashboard", HTTP_X_ADMIN_TOKEN=tok).status_code, 401)
        self.web.cookies["admin_token"] = tok
        bo_res = self.web.get("/backoffice/")
        self.assertEqual(bo_res.status_code, 302)
        self.assertIn("/backoffice/login/", bo_res["Location"])

        # Logout révoque aussi le jeton en base : la réutilisation du cookie est refusée.
        tok2, _ = self._create_admin_with_session(email="logout-me@koursa.test", profile="Complet")
        self.web.cookies["admin_token"] = tok2
        self.assertEqual(self.web.post("/backoffice/logout/").status_code, 302)
        self.assertIsNone(admin_repo.get_admin_session(tok2))
        self.web.cookies["admin_token"] = tok2
        reused = self.web.get("/backoffice/")
        self.assertEqual(reused.status_code, 302)
        self.assertIn("/backoffice/login/", reused["Location"])

    # ── SEC-10 ────────────────────────────────────────────────────────────────
    @override_settings(AUTH_RATE_LIMIT_ENABLED=True, GOOGLE_OAUTH_CLIENT_IDS=["test-client-id"])
    def test_sec10_rate_limits_and_failed_admin_audit_logs(self):
        secret = admin_repo.create_admin("rl-adm@koursa.test", "Strong-Admin-Pass-2026!", "RL Admin", "Complet")

        # 1) Limite par IP sur POST /api/v1/admin/auth/login (10 essais, 11e = 429) + audit
        for i in range(10):
            res = self.api.post(
                "/api/v1/admin/auth/login",
                {"email": f"other{i}@koursa.test", "password": "wrong"},
                format="json",
                REMOTE_ADDR="10.0.0.10",
            )
            self.assertEqual(res.status_code, 401)
        res_ip_blocked = self.api.post(
            "/api/v1/admin/auth/login",
            {"email": "other11@koursa.test", "password": "wrong"},
            format="json",
            REMOTE_ADDR="10.0.0.10",
        )
        self.assertEqual(res_ip_blocked.status_code, 429)
        self.assertGreaterEqual(self.db.audit_events.count_documents({"action": "Échec connexion Admin"}), 10)

        # 2) Limite par email sur IPs variées (5 essais, 6e = 429)
        for i in range(5):
            res = self.api.post(
                "/api/v1/admin/auth/login",
                {"email": "rl-adm@koursa.test", "password": "wrong"},
                format="json",
                REMOTE_ADDR=f"10.0.1.{i + 1}",
            )
            self.assertEqual(res.status_code, 401)
        res_email_blocked = self.api.post(
            "/api/v1/admin/auth/login",
            {"email": "rl-adm@koursa.test", "password": "wrong"},
            format="json",
            REMOTE_ADDR="10.0.1.99",
        )
        self.assertEqual(res_email_blocked.status_code, 429)

        # 3) Limite sur verify-2fa (10 essais IP, 11e = 429) + audit
        pre = admin_repo.create_admin_preauth("rl-adm@koursa.test")
        for _ in range(10):
            res = self.api.post(
                "/api/v1/admin/auth/verify-2fa",
                {"email": "rl-adm@koursa.test", "otp": "000000" if admin_repo.totp_code(secret) != "000000" else "111111", "pre_auth_token": pre},
                format="json",
                REMOTE_ADDR="10.0.2.10",
            )
            self.assertEqual(res.status_code, 401)
        res_2fa_blocked = self.api.post(
            "/api/v1/admin/auth/verify-2fa",
            {"email": "rl-adm@koursa.test", "otp": "000000", "pre_auth_token": pre},
            format="json",
            REMOTE_ADDR="10.0.2.10",
        )
        self.assertEqual(res_2fa_blocked.status_code, 429)
        self.assertGreaterEqual(self.db.audit_events.count_documents({"action": "Échec 2FA Admin"}), 1)

        # 4) Limite sur POST /api/v1/auth/google (20 requêtes IP -> 21e = 429)
        for _ in range(20):
            res = self.api.post(
                "/api/v1/auth/google",
                {"role": "invalid"},
                format="json",
                REMOTE_ADDR="10.0.3.10",
            )
            self.assertEqual(res.status_code, 400)
        res_google_blocked = self.api.post(
            "/api/v1/auth/google",
            {"role": "invalid"},
            format="json",
            REMOTE_ADDR="10.0.3.10",
        )
        self.assertEqual(res_google_blocked.status_code, 429)

        # 5) Limite sur POST /backoffice/login/ (10 essais -> 11e = 429)
        for i in range(10):
            r = self.web.post(
                "/backoffice/login/",
                {"action": "login", "email": f"bo-rl-{i}@koursa.test", "password": "bad"},
                REMOTE_ADDR="10.0.4.10",
            )
            self.assertEqual(r.status_code, 200)
        r_bo_blocked = self.web.post(
            "/backoffice/login/",
            {"action": "login", "email": "bo-rl-11@koursa.test", "password": "bad"},
            REMOTE_ADDR="10.0.4.10",
        )
        self.assertEqual(r_bo_blocked.status_code, 429)

    # ── SEC-11 ────────────────────────────────────────────────────────────────
    def test_sec11_totp_encrypted_at_rest_and_replay_rejected(self):
        secret = admin_repo.create_admin("totp@koursa.test", "MotDePasse-Sec11-2026!", "TOTP Admin", "Complet")
        doc = self.db.admin_users.find_one({"email": "totp@koursa.test"})
        stored_secret = doc["totp_secret"]
        self.assertTrue(stored_secret.startswith("enc:v1:"))
        self.assertNotIn(secret, stored_secret)

        code = admin_repo.totp_code(secret)
        session1, err1 = admin_repo.verify_admin_2fa("totp@koursa.test", code)
        self.assertIsNone(err1)
        self.assertIsNotNone(session1)

        # Le même code TOTP sur la même fenêtre temporelle ne peut pas être rejoué.
        session2, err2 = admin_repo.verify_admin_2fa("totp@koursa.test", code)
        self.assertIsNone(session2)
        self.assertIsNotNone(err2)

    # ── SEC-12 ────────────────────────────────────────────────────────────────
    def test_sec12_scheduled_ride_masks_phones_for_non_assigned_offer_driver(self):
        now = datetime.now(timezone.utc)
        p_id, _ = self._add_passenger(phone="+21698222333", name="Nadia Passager")
        d_win_id, d_win_tok = self._add_driver(phone="+21699111222", name="Ali Gagnant")
        d_other_id, d_other_tok = self._add_driver(phone="+21699333444", name="Sami Offert")

        ride_id = ObjectId()
        self.db.scheduled_rides.insert_one({
            "_id": ride_id,
            "passenger_id": p_id,
            "driver_id": d_win_id,
            "assignment_source": "driver_accept",
            "status": "confirmed",
            "origin": {"type": "Point", "coordinates": [10.8261, 35.7643], "label": "Monastir"},
            "destination": {"type": "Point", "coordinates": [10.6346, 35.8256], "label": "Sousse"},
            "scheduled_at": now + timedelta(hours=3),
            "passengers_count": 1,
            "has_luggage": False,
            "notes": "",
            "expires_at": now + timedelta(hours=2, minutes=50),
            "created_at": now,
            "updated_at": now,
            "version": 2,
        })
        self.db.scheduled_ride_offers.insert_one({
            "_id": ObjectId(),
            "scheduled_ride_id": ride_id,
            "driver_id": d_other_id,
            "status": "rejected",
            "created_at": now - timedelta(minutes=5),
            "expires_at": now - timedelta(minutes=2),
        })

        self.api.credentials(HTTP_AUTHORIZATION=f"Bearer {d_other_tok}")
        res_other = self.api.get(f"/api/v1/scheduled-rides/{ride_id}")
        self.assertEqual(res_other.status_code, 200)
        body_other = res_other.json()
        self.assertIsNone(body_other["passenger"]["phone"])
        self.assertIsNone(body_other["driver"]["phone"])

        self.api.credentials(HTTP_AUTHORIZATION=f"Bearer {d_win_tok}")
        res_win = self.api.get(f"/api/v1/scheduled-rides/{ride_id}")
        self.assertEqual(res_win.status_code, 200)
        self.assertEqual(res_win.json()["passenger"]["phone"], "+21698222333")

    # ── SEC-13 ────────────────────────────────────────────────────────────────
    def test_sec13_driver_application_submit_never_sets_unverified_user_phone(self):
        d_id, d_tok = self._add_driver(phone=None, application_status="DRAFT", enabled=False)
        driver_application_repo.init_driver_dossier(str(d_id), "Karim Chauffeur", f"drv-{d_id}@koursa.test")

        self.api.credentials(HTTP_AUTHORIZATION=f"Bearer {d_tok}")
        personal = {
            "first_name": "Karim",
            "last_name": "Ben Salah",
            "phone": "+21655123456",
            "address": "12 Avenue Habib Bourguiba, Monastir",
            "birth_date": "1989-05-10",
            "id_number": "08991122",
        }
        vehicle = {
            "brand": "Peugeot",
            "model": "301",
            "year": "2022",
            "color": "Jaune",
            "plate": "123 TUN 4567",
        }
        save_res = self.api.post("/api/v1/driver/application", {"personal": personal, "vehicle": vehicle}, format="json")
        self.assertEqual(save_res.status_code, 200)

        app_state = self.api.get("/api/v1/driver/application").json()
        exp_date = (datetime.now(timezone.utc) + timedelta(days=365)).strftime("%Y-%m-%d")
        png = _png_bytes()
        for doc in app_state["documents"]:
            payload = {"doc_id": doc["id"], "file": SimpleUploadedFile("piece.png", png, content_type="image/png")}
            if doc.get("dated"):
                payload["expires"] = exp_date
            up_res = self.api.post("/api/v1/driver/application/documents", payload)
            self.assertEqual(up_res.status_code, 201, up_res.content)

        sub_res = self.api.post("/api/v1/driver/application/submit", {}, format="json")
        self.assertEqual(sub_res.status_code, 200, sub_res.content)
        user_after = self.db.users.find_one({"_id": d_id})
        self.assertIsNone(user_after.get("phone"))

    # ── SEC-16 ────────────────────────────────────────────────────────────────
    def test_sec16_mongodb_masks_uri_and_refuses_implicit_mongomock_fallback(self):
        masked = mongodb._safe_mongo_target("mongodb+srv://koursa_admin:TopSecret123@cluster0.example.net/koursa?retryWrites=true")
        self.assertNotIn("TopSecret123", masked)
        self.assertNotIn("koursa_admin", masked)
        self.assertIn("cluster0.example.net", masked)

        with override_settings(DEBUG=True, ALLOW_MONGOMOCK_FALLBACK=False):
            with mock.patch("persistence.mongodb._client", None), \
                 mock.patch("persistence.mongodb._db", None), \
                 mock.patch("persistence.mongodb.MongoClient", side_effect=ServerSelectionTimeoutError("unreachable")):
                with self.assertRaises(ServerSelectionTimeoutError):
                    mongodb.get_db()

    # ── SEC-19 ────────────────────────────────────────────────────────────────
    def test_sec19_firebase_verification_checks_revoked_and_hides_raw_error(self):
        fake_fb = types.ModuleType("firebase_admin")
        fake_fb._apps = {"default": object()}
        fake_auth = types.ModuleType("firebase_admin.auth")
        verify_mock = mock.Mock(side_effect=RuntimeError("secret-internal-trace-999"))
        fake_auth.verify_id_token = verify_mock
        fake_cred = types.ModuleType("firebase_admin.credentials")

        with mock.patch.dict(sys.modules, {
            "firebase_admin": fake_fb,
            "firebase_admin.auth": fake_auth,
            "firebase_admin.credentials": fake_cred,
        }):
            with self.assertRaises(FirebaseTokenInvalid) as ctx:
                views_auth._verify_firebase_token("dummy-firebase-jwt")

        verify_mock.assert_called_once_with("dummy-firebase-jwt", check_revoked=True)
        self.assertNotIn("secret-internal-trace-999", str(ctx.exception))

    # ── SEC-20 ────────────────────────────────────────────────────────────────
    @override_settings(ADMIN_2FA_ENABLED=True)
    def test_sec20_backoffice_step2_redirect_omits_email_and_env_example_safe(self):
        secret = admin_repo.create_admin("step2@koursa.test", "MotDePasse-Step2-2026!", "Step Two", "Complet")
        r1 = self.web.post(
            "/backoffice/login/",
            {"action": "login", "email": "step2@koursa.test", "password": "MotDePasse-Step2-2026!"},
        )
        self.assertEqual(r1.status_code, 302)
        self.assertEqual(r1["Location"], "/backoffice/login/?step=2")
        self.assertNotIn("email=", r1["Location"])
        self.assertIn("admin_preauth", r1.cookies)

        r2 = self.web.post(
            "/backoffice/login/?step=2",
            {"action": "verify-2fa", "otp": admin_repo.totp_code(secret)},
        )
        self.assertEqual(r2.status_code, 302)
        self.assertIn("admin_token", r2.cookies)

        env_example = (Path(settings.BASE_DIR) / ".env.example").read_text(encoding="utf-8")
        self.assertIn("GEO_DIAGNOSTIC_LOGS=False", env_example)

    # ── SEC-21 ────────────────────────────────────────────────────────────────
    def test_sec21_public_local_file_routes_removed(self):
        for route in ("/download/app.apk", "/download/app.ipa", "/logo.png", "/ios/"):
            self.assertEqual(self.web.get(route).status_code, 404, route)

    # ── SEC-22 ────────────────────────────────────────────────────────────────
    @override_settings(AUTH_RATE_LIMIT_ENABLED=True)
    def test_sec22_input_bounds_and_driver_doc_upload_rate_limit(self):
        p_id, p_tok = self._add_passenger(phone="+21698444555")
        d_id, d_tok = self._add_driver(phone="+21699444555", coords=[10.8261, 35.7643], application_status="DRAFT", enabled=False)

        # 1) Troncature labels <= 200 caractères et plafond montant proposé > 500 000 millimes
        self.api.credentials(HTTP_AUTHORIZATION=f"Bearer {p_tok}")
        self.assertEqual(
            self.api.post(
                "/api/v1/rides",
                {"origin": MONASTIR, "destination": SOUSSE, "proposed_amount_millimes": 500_001},
                format="json",
            ).status_code,
            422,
        )
        self.assertEqual(
            self.api.post(
                "/api/v1/rides",
                {"origin": MONASTIR, "destination": SOUSSE, "proposed_price_tnd": 501},
                format="json",
            ).status_code,
            422,
        )
        ok_ride = self.api.post(
            "/api/v1/rides",
            {
                "origin": {"label": "D" * 250, "coordinates": [10.8261, 35.7643]},
                "destination": {"label": "A" * 240, "coordinates": [10.6346, 35.8256]},
                "proposed_amount_millimes": 8500,
                "command_id": "cmd-sec22-bounds",
            },
            format="json",
        )
        self.assertEqual(ok_ride.status_code, 201, ok_ride.content)
        ride_id = ok_ride.json()["id"]
        persisted = self.db.rides.find_one({"_id": ObjectId(ride_id)})
        self.assertEqual(len(persisted["origin"]["label"]), 200)
        self.assertEqual(len(persisted["destination"]["label"]), 200)

        # 2) Motif annulation > 300 caractères refusé (422)
        self.assertEqual(
            self.api.post(f"/api/v1/rides/{ride_id}/cancel", {"reason": "r" * 301}, format="json").status_code,
            422,
        )

        # 3) Montant final > 500 000 millimes refusé (422)
        d_app_id, d_app_tok = self._add_driver(phone="+21699444556", coords=[10.8261, 35.7643], application_status="APPROVED", enabled=True)
        en_cours_id = ObjectId()
        self.db.rides.insert_one({
            "_id": en_cours_id,
            "passenger_id": p_id,
            "driver_id": d_app_id,
            "status": "EN_COURS",
            "origin": MONASTIR,
            "destination": SOUSSE,
            "created_at": datetime.now(timezone.utc),
            "version": 1,
        })
        self.api.credentials(HTTP_AUTHORIZATION=f"Bearer {d_app_tok}")
        self.assertEqual(
            self.api.post(
                f"/api/v1/rides/{en_cours_id}/finish",
                {"amount_millimes": 500_001, "command_id": "cmd-sec22-finish"},
                format="json",
            ).status_code,
            422,
        )

        # 4) Réclamations : bornes description (<=2000), category (<=80) -> 422, vide -> 400
        self.api.credentials(HTTP_AUTHORIZATION=f"Bearer {p_tok}")
        self.assertEqual(
            self.api.post("/api/v1/reports/complaints", {"description": ""}, format="json").status_code,
            400,
        )
        self.assertEqual(
            self.api.post("/api/v1/reports/complaints", {"description": "d" * 2001}, format="json").status_code,
            422,
        )
        self.assertEqual(
            self.api.post(
                "/api/v1/reports/complaints",
                {"description": "Problème valide", "category": "c" * 81},
                format="json",
            ).status_code,
            422,
        )

        # 5) Rate limit upload pièces chauffeur (> 30 envois -> 429)
        driver_application_repo.init_driver_dossier(str(d_id), "Karim Chauffeur", f"drv-{d_id}@koursa.test")
        self.api.credentials(HTTP_AUTHORIZATION=f"Bearer {d_tok}")
        png = _png_bytes()
        exp_date = (datetime.now(timezone.utc) + timedelta(days=365)).strftime("%Y-%m-%d")
        for _ in range(30):
            r_up = self.api.post(
                "/api/v1/driver/application/documents",
                {"doc_id": "2", "expires": exp_date, "file": SimpleUploadedFile("p.png", png, content_type="image/png")},
                REMOTE_ADDR="10.0.5.10",
            )
            self.assertEqual(r_up.status_code, 201, r_up.content)
        r_up_limited = self.api.post(
            "/api/v1/driver/application/documents",
            {"doc_id": "2", "expires": exp_date, "file": SimpleUploadedFile("p.png", png, content_type="image/png")},
            REMOTE_ADDR="10.0.5.10",
        )
        self.assertEqual(r_up_limited.status_code, 429)
