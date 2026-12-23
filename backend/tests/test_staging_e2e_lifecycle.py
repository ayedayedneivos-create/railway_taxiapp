"""Test de cycle de vie STAGING complet sur une base MongoDB `koursa_staging` vierge.

Couvre les 4 scénarios de mise en service :
1. Initialisation idempotente `init_staging` (index + admin bootstrap).
2. Inscription Passager & Chauffeur par Firebase Phone Auth vérifié (`role="driver"` reste DRAFT/disabled).
3. Connexion Admin Web (`/backoffice/login/`) + validation du dossier Chauffeur.
4. Cycle complet de course : Passager crée la course → Chauffeur en ligne + GPS → offre → acceptation →
   sur place → démarrage → fin de course → suivi Passager cohérent.
"""
from __future__ import annotations

import os
from datetime import datetime, timezone
from io import StringIO
from unittest import mock

import mongomock
from django.core.management import call_command
from django.test import SimpleTestCase, override_settings

from apps.accounts import views_auth
from persistence import mongodb
from persistence.repositories import (
    accounts_repo,
    admin_repo,
    cities_repo,
    compliance_repo,
    driver_application_repo,
    notifications_repo,
    offers_repo,
    rides_repo,
    scheduled_rides_repo,
    supervision_repo,
)


class StagingEmptyDbLifecycleTests(SimpleTestCase):
    def setUp(self):
        self.db = mongomock.MongoClient()["koursa_staging"]
        p_db = mock.patch.object(mongodb, "_db", self.db)
        p_db.start()
        self.addCleanup(p_db.stop)
        p_get = mock.patch.object(mongodb, "get_db", return_value=self.db)
        p_get.start()
        self.addCleanup(p_get.stop)

    @override_settings(
        DEV_OTP_ENABLED=False,
        ADMIN_2FA_ENABLED=False,
        DISPATCH_OPPORTUNISTIC_IN_REQUESTS=True,
        FCM_ASYNC_VIA_OUTBOX=False,
    )
    def test_full_staging_lifecycle_from_empty_koursa_staging_db(self):
        # ── 1. Bootstrap staging idempotent sur base vierge koursa_staging ───
        out = StringIO()
        with mock.patch.dict(
            os.environ,
            {
                "ADMIN_BOOTSTRAP_EMAIL": "admin-staging@koursa.tn",
                "ADMIN_BOOTSTRAP_PASSWORD": "StagingAdminPassword2026!",
                "ADMIN_BOOTSTRAP_NAME": "Admin Staging",
                "ADMIN_BOOTSTRAP_PROFILE": "Complet",
            },
        ):
            call_command("init_staging", stdout=out)
            # Idempotence : second appel sans erreur ni doublon
            call_command("init_staging", stdout=out)

        self.assertIn("koursa_staging", out.getvalue())
        self.assertEqual(self.db["admin_users"].count_documents({"email": "admin-staging@koursa.tn"}), 1)
        self.assertIn("driver_profiles_location_2dsphere", self.db.driver_profiles.index_information())

        # ── 2. Inscription Passager et Chauffeur par Firebase vérifié ────────
        with mock.patch.object(
            views_auth,
            "_verify_firebase_token",
            return_value={"phone": "+21620111222", "uid": "fb-pass-staging"},
        ):
            r_pass = self.client.post(
                "/api/v1/auth/session",
                {"firebase_token": "jwt-pass-staging", "role": "passenger", "platform": "android"},
                content_type="application/json",
            )
        self.assertEqual(r_pass.status_code, 200)
        pass_token = r_pass.json()["token"]
        self.assertEqual(r_pass.json()["user"]["role"], "passenger")

        with mock.patch.object(
            views_auth,
            "_verify_firebase_token",
            return_value={"phone": "+21622333444", "uid": "fb-drv-staging"},
        ):
            r_drv = self.client.post(
                "/api/v1/auth/session",
                {"firebase_token": "jwt-drv-staging", "role": "driver", "platform": "android"},
                content_type="application/json",
            )
        self.assertEqual(r_drv.status_code, 200)
        drv_token = r_drv.json()["token"]
        drv_id = r_drv.json()["user"]["id"]
        self.assertEqual(r_drv.json()["user"]["role"], "driver")

        # Chauffeur nouvellement inscrit bloqué avant validation admin (DRAFT, enabled=False)
        r_blocked = self.client.post(
            "/api/v1/driver/status",
            {"available": True, "command_id": "cmd-drv-blocked"},
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {drv_token}",
        )
        self.assertEqual(r_blocked.status_code, 403)

        # ── 3. Connexion Admin Web + validation du Chauffeur ─────────────────
        r_adm = self.client.post(
            "/backoffice/login/",
            {
                "action": "login",
                "email": "admin-staging@koursa.tn",
                "password": "StagingAdminPassword2026!",
            },
        )
        self.assertEqual(r_adm.status_code, 302)
        self.assertEqual(r_adm["Location"], "/backoffice/")

        r_dash = self.client.get("/backoffice/")
        self.assertEqual(r_dash.status_code, 200)

        # Soumission dossier chauffeur + approbation des pièces par l'admin + validation finale
        r_submit = self.client.post(
            "/api/v1/driver/application/submit",
            {},
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {drv_token}",
        )
        self.assertEqual(r_submit.status_code, 200)

        dossier = compliance_repo.get_driver_documents(drv_id)
        for doc_entry in dossier.get("docs", []):
            ok_sub, _ = compliance_repo.submit_driver_document(
                drv_id,
                doc_entry["id"],
                file_name=f"doc_{doc_entry['id']}.jpg",
                expires_at="2028-12-31" if doc_entry.get("dated") else None,
            )
            self.assertTrue(ok_sub)
            ok_doc, _ = compliance_repo.review_driver_document(
                drv_id, doc_entry["id"], "APPROUVE", reviewer="admin-staging@koursa.tn"
            )
            self.assertTrue(ok_doc)
        ok_app, msg_app = driver_application_repo.decide_application(
            drv_id, "approve", "", reviewer="admin-staging@koursa.tn"
        )
        self.assertTrue(ok_app, msg=msg_app)

        # ── 4. Course complète Passager → Dispatch → Chauffeur → Fin ─────────
        r_online = self.client.post(
            "/api/v1/driver/status",
            {"available": True, "command_id": "cmd-drv-online"},
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {drv_token}",
        )
        self.assertEqual(r_online.status_code, 200)

        now_iso = datetime.now(timezone.utc).isoformat()
        r_loc = self.client.post(
            "/api/v1/driver/location",
            {
                "lon": 10.8097,
                "lat": 35.7673,
                "precision_m": 8.0,
                "captured_at": now_iso,
                "sequence": 1,
                "device_session_id": "chauffeur-staging-1",
            },
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {drv_token}",
        )
        self.assertEqual(r_loc.status_code, 200)

        r_ride = self.client.post(
            "/api/v1/rides/",
            {
                "command_id": "cmd-staging-ride-1",
                "origin": {"lon": 10.8100, "lat": 35.7675, "label": "Marina Monastir"},
                "destination": {"lon": 10.8260, "lat": 35.7770, "label": "Ribat de Monastir"},
                "estimated_amount_millimes": 4500,
            },
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {pass_token}",
        )
        self.assertIn(r_ride.status_code, (200, 201))
        ride_id = r_ride.json()["id"]

        # Chauffeur reçoit l'offre via /api/v1/driver/state
        r_state = self.client.get(
            "/api/v1/driver/state",
            HTTP_AUTHORIZATION=f"Bearer {drv_token}",
        )
        self.assertEqual(r_state.status_code, 200)
        offer = r_state.json().get("offer")
        self.assertIsNotNone(offer)
        offer_id = offer["id"]

        # Chauffeur accepte -> arrive -> démarre -> termine
        r_acc = self.client.post(
            f"/api/v1/offers/{offer_id}/accept",
            {"command_id": "cmd-acc-1"},
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {drv_token}",
        )
        self.assertEqual(r_acc.status_code, 200)

        r_pass_active = self.client.get(
            "/api/v1/rides/active",
            HTTP_AUTHORIZATION=f"Bearer {pass_token}",
        )
        self.assertEqual(r_pass_active.status_code, 200)
        self.assertEqual(r_pass_active.json()["status"], "ATTRIBUEE")

        for ep, payload, expected in [
            (f"/api/v1/rides/{ride_id}/arrive", {"command_id": "cmd-arr-1"}, "SUR_PLACE"),
            (f"/api/v1/rides/{ride_id}/start", {"command_id": "cmd-start-1"}, "EN_COURS"),
            (f"/api/v1/rides/{ride_id}/finish", {"command_id": "cmd-fin-1", "amount_millimes": 4500}, "TERMINEE"),
        ]:
            resp = self.client.post(
                ep,
                payload,
                content_type="application/json",
                HTTP_AUTHORIZATION=f"Bearer {drv_token}",
            )
            self.assertEqual(resp.status_code, 200, msg=f"{ep} failed: {resp.content}")
            self.assertEqual(resp.json()["status"], expected)

        # Persistance vérifiée en base koursa_staging
        saved = self.db.rides.find_one({"status": "TERMINEE"})
        self.assertIsNotNone(saved)
        self.assertEqual(saved.get("amount_millimes", saved.get("final_amount_millimes")), 4500)
