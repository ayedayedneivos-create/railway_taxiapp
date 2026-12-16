"""
Tests de non-régression pour les remédiations de l'Audit 3 (Architecture : ARC-01..ARC-17).

Exécuté sur base mongomock en mémoire (aucun accès MongoDB réel).
"""
from datetime import datetime, timedelta, timezone
import io
import os
import shutil
import tempfile
from unittest import mock

import mongomock
from bson import ObjectId
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import Client, SimpleTestCase, override_settings
from PIL import Image
from pymongo.errors import OperationFailure
from rest_framework.test import APIClient

from apps.geo.services import fare
from apps.rides import serializers as ride_serializers
from apps.rides import views_offers, views_rides
from backoffice import views as bo_views
from domain import invariants
from domain.exceptions import InvalidRideTransition
from domain.services import (
    admin_service,
    availability_service,
    dispatch_service,
    fcm_service,
    idempotency,
    offer_service,
    ride_service,
)
from persistence import mongodb
from persistence.migrations import create_indexes as idx_migration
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
    support_repo,
)

MONASTIR = {"label": "Monastir Centre", "coordinates": [10.8261, 35.7643]}
NEAR_MONASTIR = [10.8265, 35.7646]
SOUSSE_ORIGIN = {"label": "Sousse Boujaafar", "coordinates": [10.6346, 35.8256]}
SOUSSE_DRIVER = [10.6500, 35.8300]  # ~1.5 km de Sousse Boujaafar


def _png_bytes(size=(80, 80)) -> bytes:
    buf = io.BytesIO()
    Image.frombytes("RGB", size, os.urandom(size[0] * size[1] * 3)).save(buf, "PNG")
    return buf.getvalue()


class AuditArchitectureRemediationTests(SimpleTestCase):
    def setUp(self):
        self.db = mongomock.MongoClient().taxim_audit_arc_fixes
        p_db = mock.patch("persistence.mongodb._db", self.db)
        p_db.start()
        self.addCleanup(p_db.stop)

        for mod in (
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
            support_repo,
            admin_service,
            dispatch_service,
            fcm_service,
            idempotency,
            offer_service,
            ride_service,
            ride_serializers,
            bo_views,
            views_offers,
            views_rides,
        ):
            if hasattr(mod, "get_db"):
                p = mock.patch.object(mod, "get_db", return_value=self.db)
                p.start()
                self.addCleanup(p.stop)

        if hasattr(dispatch_service, "_orig_get_db"):
            p_orig = mock.patch.object(dispatch_service, "_orig_get_db", return_value=self.db)
            p_orig.start()
            self.addCleanup(p_orig.stop)

        self.tmp_docs = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp_docs, True)
        docs_ctx = override_settings(DRIVER_DOCS_DIR=self.tmp_docs)
        docs_ctx.enable()
        self.addCleanup(docs_ctx.disable)

        self.api = APIClient()
        self.web = Client()

    def _add_passenger(self, phone="+21698700001"):
        uid = ObjectId()
        self.db.users.insert_one({
            "_id": uid,
            "role": "passenger",
            "phone": phone,
            "status": "active",
            "first_name": "Amira",
            "last_name": "Test",
        })
        tok = accounts_repo.create_session(str(uid), f"p-{uid}", "android")
        return uid, tok

    def _add_driver(
        self,
        *,
        phone="+21699700001",
        coords=NEAR_MONASTIR,
        city_id=None,
        availability="DISPONIBLE",
        enabled=True,
        application_status="APPROVED",
    ):
        uid = ObjectId()
        self.db.users.insert_one({
            "_id": uid,
            "role": "driver",
            "phone": phone,
            "status": "active",
            "display_name": "Karim Driver",
        })
        prof = {
            "user_id": uid,
            "display_name": "Karim Driver",
            "availability": availability,
            "enabled": enabled,
            "application_status": application_status,
            "vehicle_model": "Peugeot 301",
            "vehicle_plate": "123 TUN 4567",
            "rating_avg": 4.9,
        }
        if city_id is not None:
            prof["city_id"] = city_id
        if coords is not None:
            prof["last_location"] = {
                "type": "Point",
                "coordinates": coords,
                "precision_m": 8,
                "captured_at": datetime.now(timezone.utc),
            }
        self.db.driver_profiles.insert_one(prof)
        tok = accounts_repo.create_session(str(uid), f"d-{uid}", "android")
        return uid, tok

    def _make_admin(self, email="arc-adm@koursa.test", profile="Complet"):
        secret = admin_repo.create_admin(email, "MotDePasse-Arc-2026!", "Chef Arc", profile)
        sess, err = admin_repo.verify_admin_2fa(email, admin_repo.totp_code(secret))
        self.assertIsNone(err)
        return sess["token"]

    # ── ARC-01 & ARC-14 : Index explicites, version MongoDB, zéro index HTTP ─
    def test_arc01_arc14_db_indexes_strict_command_and_no_request_time_index_mutation(self):
        out = io.StringIO()
        call_command("db_indexes", stdout=out)
        self.assertIn("cities_code_unique", self.db.cities.index_information())
        self.assertIn("scheduler_locks_ttl", self.db.scheduler_locks.index_information())
        self.assertIn("driver_compliance_driver_unique", self.db.driver_compliance.index_information())

        with mock.patch.object(self.db["users"], "create_index", side_effect=OperationFailure("index failed")):
            with self.assertRaises(CommandError):
                call_command("db_indexes")

        fake_client = mock.Mock()
        fake_client.admin.command.return_value = {"versionArray": [5, 0, 14]}
        fake_db = mock.Mock()
        fake_db.client = fake_client
        with self.assertRaises(RuntimeError):
            idx_migration.check_mongo_version(fake_db, strict=True)

        with mock.patch.object(accounts_repo, "ensure_auth_indexes") as spy_idx:
            user, created = accounts_repo.create_google_user(
                role="driver",
                email="noreqidx@koursa.test",
                google_sub="sub-noreq",
                first_name="Ali",
            )
            self.assertTrue(created)
            self.assertEqual(
                self.db.driver_profiles.find_one({"user_id": user["_id"]}).get("city_id"),
                "monastir",
            )
        spy_idx.assert_not_called()

    # ── ARC-02 : Point de transition unique ───────────────────────────────────
    def test_arc02_transition_ride_enforces_rules_and_version(self):
        p_id, _ = self._add_passenger()
        ride = rides_repo.create_ride(str(p_id), MONASTIR, SOUSSE_ORIGIN)
        rid = str(ride["_id"])

        with self.assertRaises(InvalidRideTransition):
            ride_service.transition_ride(rid, "RECHERCHE", "EN_COURS", "driver")

        self.assertTrue(ride_service.transition_ride(rid, "RECHERCHE", "ATTRIBUEE", "system", expected_version=1))
        self.assertEqual(self.db.rides.find_one({"_id": ride["_id"]})["version"], 2)
        self.assertFalse(ride_service.transition_ride(rid, "ATTRIBUEE", "SUR_PLACE", "driver", expected_version=1))
        self.assertTrue(ride_service.transition_ride(rid, "ATTRIBUEE", "SUR_PLACE", "driver", expected_version=2))
        self.assertEqual(self.db.rides.find_one({"_id": ride["_id"]})["version"], 3)

    # ── ARC-03 : Disponibilité SOLLICITE, 3 expirations -> HORS_LIGNE, réattribution
    def test_arc03_driver_availability_machine_and_single_reassignment(self):
        p_id, _ = self._add_passenger()
        d1_id, _ = self._add_driver(phone="+21699700010", coords=NEAR_MONASTIR)

        ride1 = ride_service.create_and_dispatch_ride(str(p_id), MONASTIR, SOUSSE_ORIGIN)
        self.assertEqual(self.db.driver_profiles.find_one({"user_id": d1_id})["availability"], "SOLLICITE")

        off1 = self.db.offers.find_one({"ride_id": ride1["_id"], "status": "EN_ATTENTE"})
        offer_service.refuse_offer(str(off1["_id"]), str(d1_id), db=self.db)
        self.assertEqual(self.db.driver_profiles.find_one({"user_id": d1_id})["availability"], "DISPONIBLE")

        # 3 expirations consécutives -> HORS_LIGNE (DEC-003)
        ride_service.cancel_ride(str(ride1["_id"]), "passenger", "reset")
        for idx in range(3):
            r = ride_service.create_and_dispatch_ride(str(p_id), MONASTIR, SOUSSE_ORIGIN)
            self.assertEqual(self.db.driver_profiles.find_one({"user_id": d1_id})["availability"], "SOLLICITE")
            past = datetime.now(timezone.utc) + timedelta(seconds=30 + idx)
            self.db.offers.update_many(
                {"ride_id": r["_id"], "status": "EN_ATTENTE"},
                {"$set": {"expires_at": past - timedelta(seconds=5)}},
            )
            dispatch_service.expire_due_offers(now=past)
            if idx < 2:
                self.assertEqual(self.db.driver_profiles.find_one({"user_id": d1_id})["availability"], "DISPONIBLE")
            else:
                self.assertEqual(self.db.driver_profiles.find_one({"user_id": d1_id})["availability"], "HORS_LIGNE")
            ride_service.cancel_ride(str(r["_id"]), "passenger", "cleanup")

        # Réattribution unique sur annulation chauffeur si option activée
        availability_service.set_driver_available(str(d1_id))
        self.assertEqual(self.db.driver_profiles.find_one({"user_id": d1_id}).get("consecutive_offer_expirations"), 0)

        d2_id, _ = self._add_driver(phone="+21699700011", coords=[10.8270, 35.7650])
        with override_settings(ALLOW_SINGLE_REASSIGNMENT_ON_DRIVER_CANCEL=True):
            r_re = ride_service.create_and_dispatch_ride(str(p_id), MONASTIR, SOUSSE_ORIGIN)
            first_offer = self.db.offers.find_one({"ride_id": r_re["_id"], "status": "EN_ATTENTE"})
            offer_service.accept_offer(str(first_offer["_id"]), str(d1_id), db=self.db)
            cancel_res = ride_service.cancel_ride(str(r_re["_id"]), "driver", "crevaison")
            self.assertEqual(cancel_res["status"], "RECHERCHE")
            self.assertTrue(cancel_res.get("reassigned"))
            stored_after = self.db.rides.find_one({"_id": r_re["_id"]})
            self.assertEqual(stored_after["reassignment_count"], 1)
            self.assertIsNone(stored_after["driver_id"])
            self.assertEqual(self.db.driver_profiles.find_one({"user_id": d1_id})["availability"], "DISPONIBLE")

            # Deuxième annulation après acceptation -> ANNULEE (une seule réattribution)
            second_offer = self.db.offers.find_one({"ride_id": r_re["_id"], "status": "EN_ATTENTE"})
            self.assertIsNotNone(second_offer)
            self.assertEqual(second_offer["driver_id"], d2_id)
            offer_service.accept_offer(str(second_offer["_id"]), str(d2_id), db=self.db)
            second_cancel = ride_service.cancel_ride(str(r_re["_id"]), "driver", "panne")
            self.assertEqual(second_cancel["status"], "ANNULEE")

    # ── ARC-04 : Transaction replica set ──────────────────────────────────────
    def test_arc04_run_in_transaction_uses_session_on_replica_set(self):
        fake_session = mock.MagicMock()
        fake_session.with_transaction.side_effect = lambda cb: cb("tx-session-token")
        fake_client = mock.MagicMock()
        fake_client.__class__.__module__ = "pymongo.mongo_client"
        fake_client.admin.command.return_value = {"ok": 1.0}
        fake_client.start_session.return_value.__enter__.return_value = fake_session
        fake_db = mock.Mock(client=fake_client)

        seen = []
        res = mongodb.run_in_transaction(lambda db, sess: (seen.append(sess), "ok")[1], db=fake_db)
        self.assertEqual(res, "ok")
        self.assertEqual(seen, ["tx-session-token"])
        fake_session.with_transaction.assert_called_once()

        # Repli mongomock : session=None
        seen_mock = []
        mongodb.run_in_transaction(lambda db, sess: seen_mock.append(sess), db=self.db)
        self.assertEqual(seen_mock, [None])

    # ── ARC-05 : Multi-villes `cities` & isolation `city_id` ─────────────────
    def test_arc05_city_config_drives_dispatch_isolation_and_ttls(self):
        cities_repo.upsert_city_config(
            "sousse",
            {
                "name": "Sousse Ville",
                "max_driver_radius_meters": 5000,
                "offer_duration_seconds": 30,
                "ride_search_duration_seconds": 120,
                "pricing_base_fare_millimes": 2000,
                "pricing_km_fare_millimes": 1000,
            },
            db=self.db,
        )
        p_id, _ = self._add_passenger()
        # Chauffeur à Sousse, mais rattaché à Monastir -> exclu d'une course Sousse
        d_mon_id, _ = self._add_driver(phone="+21699700020", coords=SOUSSE_DRIVER, city_id="monastir")
        d_sou_id, _ = self._add_driver(phone="+21699700021", coords=SOUSSE_DRIVER, city_id="sousse")

        ride = ride_service.create_and_dispatch_ride(
            str(p_id),
            SOUSSE_ORIGIN,
            {"label": "Sahloul", "coordinates": [10.6000, 35.8400]},
            city_id="sousse",
        )
        self.assertEqual(ride["city_id"], "sousse")
        ttl_ride = (ride["search_expires_at"] - ride["created_at"]).total_seconds()
        self.assertAlmostEqual(ttl_ride, 120, delta=2)

        offer = self.db.offers.find_one({"ride_id": ride["_id"], "status": "EN_ATTENTE"})
        self.assertIsNotNone(offer)
        self.assertEqual(offer["driver_id"], d_sou_id)
        self.assertNotEqual(offer["driver_id"], d_mon_id)
        ttl_offer = (offer["expires_at"] - offer["created_at"]).total_seconds()
        self.assertAlmostEqual(ttl_offer, 30, delta=2)

    # ── ARC-06 : Verrou distribué et flag requêtes GET ────────────────────────
    def test_arc06_distributed_scheduler_lock_and_opportunistic_flag(self):
        now = datetime.now(timezone.utc)
        self.db.scheduler_locks.insert_one({
            "_id": "dispatch_cycle",
            "owner_id": "other-worker",
            "acquired_at": now,
            "expires_at": now + timedelta(seconds=30),
        })
        res = dispatch_service.run_cycle(now=now, use_lock=True)
        self.assertEqual(res, {"skipped_locked": True})

        # Verrou expiré -> récupérable
        self.db.scheduler_locks.update_one(
            {"_id": "dispatch_cycle"},
            {"$set": {"expires_at": now - timedelta(seconds=1)}},
        )
        res2 = dispatch_service.run_cycle(now=now, use_lock=True)
        self.assertIn("searches_expired", res2)
        self.assertIsNone(self.db.scheduler_locks.find_one({"_id": "dispatch_cycle"}))

        with override_settings(DISPATCH_OPPORTUNISTIC_IN_REQUESTS=False):
            self.assertIsNone(dispatch_service.run_cycle_if_due(now=now, min_interval_s=0.0))

    # ── ARC-07 & ARC-08 : API Admin unifiée avec Back-Office ─────────────────
    def test_arc07_arc08_admin_api_approve_enables_driver_and_shares_dashboard_kpis(self):
        tok_adm = self._make_admin()
        d_id, _ = self._add_driver(phone="+21699700030", application_status="PENDING_REVIEW", enabled=False)
        driver_application_repo.init_driver_dossier(str(d_id), "Karim Driver", "drv@koursa.test")
        # Valider toutes les pièces côté conformité
        now_s = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        fut_s = (datetime.now(timezone.utc) + timedelta(days=200)).strftime("%Y-%m-%d")
        self.db.driver_compliance.update_one(
            {"driver_id": str(d_id)},
            {"$set": {
                f"docs.{i}.{k}": v
                for i in range(10)
                for k, v in (("submitted", True), ("status", "APPROUVE"), ("date", now_s), ("expires", fut_s if i in (2, 3, 4, 5, 6, 7) else None))
            }},
        )

        res = self.api.post(f"/api/v1/admin/drivers/{d_id}/approve", {}, format="json", HTTP_X_ADMIN_TOKEN=tok_adm)
        self.assertEqual(res.status_code, 200, res.content)
        prof = self.db.driver_profiles.find_one({"user_id": d_id})
        self.assertTrue(prof["enabled"])
        self.assertEqual(prof["application_status"], "APPROVED")
        self.assertTrue(prof["docs_valid"])

        dash_res = self.api.get("/api/v1/admin/dashboard", HTTP_X_ADMIN_TOKEN=tok_adm)
        self.assertEqual(dash_res.status_code, 200)
        shared = admin_service.get_dashboard_metrics()
        self.assertEqual(dash_res.json()["drivers_eligible"], shared["drivers_eligible"])
        self.assertEqual(dash_res.json()["drivers_total"], shared["drivers_total"])

    # ── ARC-09 : Mises à jour ciblées sans écrasement mutuel ──────────────────
    def test_arc09_concurrent_doc_upload_and_admin_review_do_not_clobber(self):
        d_id, _ = self._add_driver(phone="+21699700040", application_status="DRAFT", enabled=False)
        driver_application_repo.init_driver_dossier(str(d_id), "Samir Doc", "doc@koursa.test")
        png = _png_bytes()
        fut = (datetime.now(timezone.utc) + timedelta(days=365)).strftime("%Y-%m-%d")

        # Le chauffeur envoie d'abord la pièce 2, puis l'admin l'approuve pendant que le chauffeur envoie la pièce 3
        driver_application_repo.store_document(str(d_id), 2, png, expires=fut)
        ok_rev, _ = compliance_repo.review_driver_document(str(d_id), 2, "APPROUVE", reviewer="Chef")
        self.assertTrue(ok_rev)
        driver_application_repo.store_document(str(d_id), 3, png, expires=fut)

        stored = self.db.driver_compliance.find_one({"driver_id": str(d_id)})
        doc2 = next(d for d in stored["docs"] if d["id"] == 2)
        doc3 = next(d for d in stored["docs"] if d["id"] == 3)
        self.assertEqual(doc2["status"], "APPROUVE")
        self.assertTrue(doc3["submitted"])
        self.assertEqual(doc3["status"], "EN_EXAMEN")

    # ── ARC-10 : Zéro donnée fictive + seed_demo_data explicite ───────────────
    def test_arc10_empty_db_returns_clean_empty_and_404_without_fake_data(self):
        self.assertEqual(compliance_repo.get_all_drivers_compliance(), [])
        self.assertEqual(support_repo.get_all_tickets(), [])
        self.assertEqual(supervision_repo.get_incidents(), [])
        self.assertEqual(supervision_repo.get_alerts(), [])
        self.assertEqual(self.db.driver_compliance.count_documents({}), 0)

        tok_adm = self._make_admin(email="empty-adm@koursa.test")
        self.web.cookies["admin_token"] = tok_adm
        for url in ("/backoffice/passengers/", "/backoffice/rides/", "/backoffice/documents/", "/backoffice/tickets/"):
            resp = self.web.get(url)
            self.assertEqual(resp.status_code, 200, url)
            html = resp.content.decode("utf-8")
            for fake in ("DRV-001", "P-001", "TM-001", "REC-001", "INC-001"):
                self.assertNotIn(fake, html, f"donnée fictive {fake} présente sur {url}")

        self.assertEqual(self.web.get("/backoffice/drivers/UNKNOWN-999/").status_code, 404)
        self.assertEqual(
            self.api.get("/api/v1/admin/drivers/UNKNOWN-999", HTTP_X_ADMIN_TOKEN=tok_adm).status_code,
            404,
        )

        # seed_demo_data injecte explicitement uniquement sur commande
        out = io.StringIO()
        call_command("seed_demo_data", stdout=out)
        self.assertGreaterEqual(self.db.driver_compliance.count_documents({}), 3)
        self.assertGreaterEqual(self.db.complaints.count_documents({}), 2)
        self.assertGreaterEqual(self.db.technical_incidents.count_documents({}), 2)

    # ── ARC-11 : Séparation repo ↔ service ───────────────────────────────────
    def test_arc11_rides_repo_does_not_dispatch_while_ride_service_does(self):
        p_id, _ = self._add_passenger()
        self._add_driver(phone="+21699700050", coords=NEAR_MONASTIR)
        ride_only = rides_repo.create_ride(str(p_id), MONASTIR, SOUSSE_ORIGIN)
        self.assertEqual(self.db.offers.count_documents({"ride_id": ride_only["_id"]}), 0)
        ride_service.cancel_ride(str(ride_only["_id"]), "passenger", "test")

        dispatched = ride_service.create_and_dispatch_ride(str(p_id), MONASTIR, SOUSSE_ORIGIN)
        self.assertEqual(self.db.offers.count_documents({"ride_id": dispatched["_id"], "status": "EN_ATTENTE"}), 1)

    # ── ARC-12 : Expiration pièces désactive profil et bloque dispatch ─────────
    def test_arc12_expired_documents_sync_disables_driver_from_dispatch(self):
        p_id, _ = self._add_passenger()
        d_id, _ = self._add_driver(phone="+21699700060", coords=NEAR_MONASTIR, application_status="APPROVED", enabled=True)
        dossier = driver_application_repo.init_driver_dossier(str(d_id), "Karim Exp", "exp@koursa.test")
        yesterday = (datetime.now(timezone.utc) - timedelta(days=2)).strftime("%Y-%m-%d")
        fut = (datetime.now(timezone.utc) + timedelta(days=100)).strftime("%Y-%m-%d")
        self.db.driver_compliance.update_one(
            {"driver_id": str(d_id)},
            {"$set": {
                "application": "APPROUVE",
                "docs.2.submitted": True,
                "docs.2.dated": True,
                "docs.2.status": "APPROUVE",
                "docs.2.expires": yesterday,
                "docs.3.submitted": True,
                "docs.3.dated": True,
                "docs.3.status": "APPROUVE",
                "docs.3.expires": fut,
            }},
        )

        out = io.StringIO()
        call_command("sync_driver_compliance", stdout=out)
        prof = self.db.driver_profiles.find_one({"user_id": d_id})
        self.assertFalse(prof["enabled"])
        self.assertFalse(prof["docs_valid"])
        self.assertEqual(prof["availability"], "HORS_LIGNE")

        ride = ride_service.create_and_dispatch_ride(str(p_id), MONASTIR, SOUSSE_ORIGIN)
        self.assertEqual(self.db.offers.count_documents({"ride_id": ride["_id"]}), 0)

    # ── ARC-15 & ARC-17 : Constantes partagées & tarification en millimes ────
    def test_arc15_arc17_shared_constants_and_integer_millimes_pricing(self):
        self.assertEqual(tuple(ride_serializers.PASSENGER_LOCATION_STATUSES), tuple(invariants.PASSENGER_LOCATION_STATUSES))

        fares_m = fare.compute_fares_millimes(3172)
        self.assertEqual(fares_m["standard"], 4500)
        self.assertIsInstance(fares_m["standard"], int)

        cities_repo.upsert_city_config(
            "sfax",
            {"name": "Sfax", "pricing_base_fare_millimes": 2000, "pricing_km_fare_millimes": 1000},
            db=self.db,
        )
        res = self.api.get("/api/v1/service/status?city_id=sfax")
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertEqual(body["city_id"], "sfax")
        self.assertEqual(body["base_fare_millimes"], 2000)
        self.assertEqual(body["km_fare_millimes"], 1000)
        self.assertEqual(body["base_fare_dt"], 2.0)
