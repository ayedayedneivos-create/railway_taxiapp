"""
Tests de non-régression et performance pour l'Audit 4 (Performance : PERF-02..PERF-15 & Index MongoDB).

Exécuté localement sur base mongomock en mémoire (aucun accès MongoDB réel ni réseau externe).
"""
from datetime import datetime, timedelta, timezone
import io
import os
from pathlib import Path
import shutil
import tempfile
import time
from types import SimpleNamespace
from unittest import mock

import mongomock
from bson import ObjectId
from django.core.management import call_command
from django.test import Client, SimpleTestCase, override_settings
from PIL import Image
from rest_framework.test import APIClient

from apps.drivers import views as driver_views
from apps.geo.engine import config as geo_config
from apps.geo.engine import models as geo_models
from apps.geo.engine import search as geo_search
from apps.rides import serializers as ride_serializers
from apps.rides import views_offers, views_rides
from backoffice import views as bo_views
from domain.services import (
    admin_service,
    availability_service,
    dispatch_service,
    fcm_service,
    idempotency,
    offer_service,
    ride_service,
    scheduled_ride_service,
)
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
DEST_MONASTIR = {"label": "Sousse Boujaafar", "coordinates": [10.6346, 35.8256]}


def _png_bytes(seed: int = 1) -> bytes:
    buf = io.BytesIO()
    raw = os.urandom(80 * 80 * 3)
    Image.frombytes("RGB", (80, 80), raw).save(buf, "PNG")
    return buf.getvalue()


class Audit4PerformanceTests(SimpleTestCase):
    def setUp(self):
        self.db = mongomock.MongoClient().taxim_audit4_perf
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
            availability_service,
            dispatch_service,
            fcm_service,
            idempotency,
            offer_service,
            ride_service,
            scheduled_ride_service,
            ride_serializers,
            bo_views,
            views_offers,
            views_rides,
            driver_views,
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

    def _add_passenger(self, phone="+21698710001", first_name="Amira"):
        uid = ObjectId()
        self.db.users.insert_one({
            "_id": uid,
            "role": "passenger",
            "phone": phone,
            "status": "active",
            "first_name": first_name,
            "last_name": "Perf",
            "created_at": datetime.now(timezone.utc),
        })
        tok = accounts_repo.create_session(str(uid), f"p-{uid}", "android")
        return uid, tok

    def _add_driver(
        self,
        *,
        phone="+21699710001",
        coords=NEAR_MONASTIR,
        availability="DISPONIBLE",
        enabled=True,
        application_status="APPROVED",
        fcm_token=None,
    ):
        uid = ObjectId()
        self.db.users.insert_one({
            "_id": uid,
            "role": "driver",
            "phone": phone,
            "status": "active",
            "display_name": "Karim Perf",
            "created_at": datetime.now(timezone.utc),
        })
        prof = {
            "user_id": uid,
            "display_name": "Karim Perf",
            "city_id": "monastir",
            "availability": availability,
            "enabled": enabled,
            "application_status": application_status,
            "vehicle_model": "Peugeot 301",
            "vehicle_plate": "123 TUN 4567",
        }
        if coords is not None:
            prof["last_location"] = {
                "type": "Point",
                "coordinates": coords,
                "precision_m": 8.0,
                "captured_at": datetime.now(timezone.utc),
            }
        self.db.driver_profiles.insert_one(prof)
        tok = accounts_repo.create_session(str(uid), f"d-{uid}", "android")
        if fcm_token:
            accounts_repo.register_fcm_token(str(uid), f"d-{uid}", fcm_token, raw_token=tok, db=self.db)
        return uid, tok

    def _make_admin(self, email="perf-adm@koursa.test"):
        secret = admin_repo.create_admin(email, "MotDePasse-Perf-2026!", "Admin Perf", "Complet")
        sess, err = admin_repo.verify_admin_2fa(email, admin_repo.totp_code(secret))
        self.assertIsNone(err)
        return sess["token"]

    # ── 1. Index MongoDB ───────────────────────────────────────────────────────
    def test_indexes_include_new_and_drop_unused(self):
        res = idx_migration.create_indexes(None, dry_run=True)
        for expected in (
            "[DRY-RUN] rides: rides_created_at_desc",
            "[DRY-RUN] rides: rides_status_created_at",
            "[DRY-RUN] users: users_role_created_at",
            "[DRY-RUN] user_notifications: user_notifications_user_created",
            "[DRY-RUN] complaints: complaints_id_unique",
            "[DRY-RUN] outbox: outbox_status_next_retry",
            "[DRY-RUN] driver_profiles: driver_profiles_location_2dsphere",
        ):
            self.assertIn(expected, res)
        for removed in (
            "[DRY-RUN] driver_profiles: driver_profiles_docs_expiry",
            "[DRY-RUN] rides: rides_origin_2dsphere",
            "[DRY-RUN] rides: rides_destination_2dsphere",
        ):
            self.assertNotIn(removed, res)

    # ── 2. PERF-02 : GPS /driver/location isolé du dispatch ────────────────────
    def test_perf02_location_isolated_from_dispatch_and_throttled(self):
        p_id, _ = self._add_passenger()
        ride = ride_service.create_and_dispatch_ride(str(p_id), MONASTIR, DEST_MONASTIR, 5000)
        self.assertEqual(self.db.offers.count_documents({"ride_id": ride["_id"]}), 0)

        d_id, d_tok = self._add_driver(coords=None)
        self.api.credentials(HTTP_AUTHORIZATION=f"Bearer {d_tok}")
        with override_settings(DISPATCH_OPPORTUNISTIC_IN_REQUESTS=False):
            resp = self.api.post(
                "/api/v1/driver/location",
                {
                    "lon": NEAR_MONASTIR[0],
                    "lat": NEAR_MONASTIR[1],
                    "precision_m": 10.0,
                    "captured_at": datetime.now(timezone.utc).isoformat(),
                    "sequence": 1,
                },
                format="json",
            )
        self.assertEqual(resp.status_code, 200)
        self.assertIsNotNone(self.db.driver_profiles.find_one({"user_id": d_id})["last_location"])
        self.assertEqual(self.db.offers.count_documents({"ride_id": ride["_id"]}), 0)

        # Throttling quand opportuniste actif avec intervalle
        dispatch_service._last_location_redispatch_monotonic = 0.0
        with override_settings(DISPATCH_OPPORTUNISTIC_IN_REQUESTS=True):
            first = dispatch_service.maybe_redispatch_on_driver_event(min_interval_s=60.0)
            self.assertEqual(first, 1)
            second_p_id, _ = self._add_passenger(phone="+21698710002")
            self._add_driver(phone="+21699710002", coords=NEAR_MONASTIR)
            rides_repo.create_ride(str(second_p_id), MONASTIR, DEST_MONASTIR)
            second = dispatch_service.maybe_redispatch_on_driver_event(min_interval_s=60.0)
            self.assertEqual(second, 0)

    # ── 3. PERF-03 : Requête $near réelle + batch users ────────────────────────
    def test_perf03_nearest_driver_uses_geonear_and_batches_users(self):
        d_suspended = ObjectId()
        d_active = ObjectId()
        d_excl = ObjectId()
        captured_queries = []
        users_find_calls = []

        class _FakeCursor:
            def __init__(self, docs):
                self._docs = list(docs)
                self._limit = None

            def limit(self, n):
                self._limit = n
                return self

            def __iter__(self):
                return iter(self._docs[: self._limit] if self._limit is not None else self._docs)

        class _SpyProfiles:
            def find(self, query, projection=None):
                captured_queries.append((query, projection))
                return _FakeCursor([
                    {
                        "user_id": d_suspended,
                        "city_id": "monastir",
                        "last_location": {"coordinates": [10.8262, 35.7643]},
                    },
                    {
                        "user_id": d_active,
                        "city_id": "monastir",
                        "last_location": {"coordinates": [10.8270, 35.7646]},
                    },
                ])

        class _SpyUsers:
            def find(self, query, projection=None):
                users_find_calls.append((query, projection))
                return [{"_id": d_suspended, "status": "suspended"}, {"_id": d_active, "status": "active"}]

        spy_db = SimpleNamespace(driver_profiles=_SpyProfiles(), users=_SpyUsers())
        with mock.patch.object(dispatch_service, "get_db", return_value=spy_db):
            res = dispatch_service.nearest_eligible_driver(
                10.8261,
                35.7643,
                {str(d_excl)},
                datetime.now(timezone.utc),
            )
        self.assertIsNotNone(res)
        self.assertEqual(res[1], d_active)
        self.assertEqual(len(captured_queries), 1)
        q, proj = captured_queries[0]
        self.assertIn("$near", q["last_location"])
        self.assertEqual(q["last_location"]["$near"]["$maxDistance"], 3000)
        self.assertEqual(q["user_id"], {"$nin": [d_excl]})
        self.assertIn("user_id", proj)
        self.assertEqual(len(users_find_calls), 1)
        self.assertEqual(set(users_find_calls[0][0]["_id"]["$in"]), {d_suspended, d_active})

    # ── 4. PERF-04 : Filtrage des dates en MongoDB dans scheduled_ride_service ─
    def test_perf04_scheduled_cycle_queries_filter_dates_in_db(self):
        now = datetime.now(timezone.utc)
        queries_offers = []
        queries_rides = []
        orig_offers_find = self.db.scheduled_ride_offers.find
        orig_rides_find = self.db.scheduled_rides.find

        def _spy_offers(q=None, *a, **kw):
            queries_offers.append(q or {})
            return orig_offers_find(q, *a, **kw)

        def _spy_rides(q=None, *a, **kw):
            queries_rides.append(q or {})
            return orig_rides_find(q, *a, **kw)

        with mock.patch.object(self.db.scheduled_ride_offers, "find", side_effect=_spy_offers), \
             mock.patch.object(self.db.scheduled_rides, "find", side_effect=_spy_rides):
            scheduled_ride_service.process_scheduled_rides_cycle(now, db=self.db)

        self.assertTrue(any("expires_at" in q for q in queries_offers))
        self.assertTrue(any("scheduled_at" in q or "$or" in q for q in queries_rides))
        self.assertTrue(any("reminder_sent_at" in q and "scheduled_at" in q for q in queries_rides))

    # ── 5 & 6. PERF-05 & PERF-06 : /driver/state & /offers/active read-only ────
    def test_perf05_driver_state_and_perf06_offers_active_read_only(self):
        p_id, _ = self._add_passenger()
        d_id, d_tok = self._add_driver(coords=NEAR_MONASTIR)
        ride = rides_repo.create_ride(str(p_id), MONASTIR, DEST_MONASTIR, 6000)

        # Offre expirée en base + chauffeur SOLLICITE
        now = datetime.now(timezone.utc)
        expired_offer = {
            "ride_id": ride["_id"],
            "driver_id": d_id,
            "generation": 1,
            "status": "EN_ATTENTE",
            "expires_at": now - timedelta(seconds=10),
            "created_at": now - timedelta(seconds=25),
        }
        ins = self.db.offers.insert_one(expired_offer)
        self.db.driver_profiles.update_one({"user_id": d_id}, {"$set": {"availability": "SOLLICITE"}})

        self.api.credentials(HTTP_AUTHORIZATION=f"Bearer {d_tok}")
        res_off = self.api.get("/api/v1/offers/active")
        self.assertEqual(res_off.status_code, 404)
        # PERF-06 : aucune écriture effectuée par le GET
        self.assertEqual(self.db.offers.find_one({"_id": ins.inserted_id})["status"], "EN_ATTENTE")
        self.assertEqual(self.db.driver_profiles.find_one({"user_id": d_id})["availability"], "SOLLICITE")

        # PERF-05 : /driver/state combine disponibilité + offre valide + course active
        self.db.offers.update_one({"_id": ins.inserted_id}, {"$set": {"expires_at": now + timedelta(seconds=15)}})
        res_state = self.api.get("/api/v1/driver/state")
        self.assertEqual(res_state.status_code, 200)
        body = res_state.json()
        self.assertEqual(body["availability"], "SOLLICITE")
        self.assertTrue(body["enabled"])
        self.assertEqual(body["offer"]["id"], str(ins.inserted_id))
        self.assertIsNone(body["active_ride"])

    # ── 7. PERF-07 : Compteurs dénormalisés rating_sum / rating_count en O(1) ──
    def test_perf07_rating_counters_maintained_and_read_without_ride_scan(self):
        p_id, _ = self._add_passenger()
        d_id, _ = self._add_driver()
        r1_id = self.db.rides.insert_one({
            "passenger_id": p_id, "driver_id": d_id, "status": "TERMINEE",
            "origin": MONASTIR, "destination": DEST_MONASTIR, "amount_millimes": 4000,
            "created_at": datetime.now(timezone.utc), "updated_at": datetime.now(timezone.utc),
        }).inserted_id
        r2_id = self.db.rides.insert_one({
            "passenger_id": p_id, "driver_id": d_id, "status": "TERMINEE",
            "origin": MONASTIR, "destination": DEST_MONASTIR, "amount_millimes": 5000,
            "created_at": datetime.now(timezone.utc), "updated_at": datetime.now(timezone.utc),
        }).inserted_id

        self.assertTrue(rides_repo.add_rating(str(r1_id), 4, "Bien"))
        self.assertTrue(rides_repo.add_rating(str(r2_id), 5, "Top"))
        prof = self.db.driver_profiles.find_one({"user_id": d_id})
        self.assertEqual(prof["rating_count"], 2)
        self.assertEqual(prof["rating_sum"], 9.0)

        # Modification dans la fenêtre 24h : compte inchangé, somme ajustée
        self.assertTrue(rides_repo.add_rating(str(r1_id), 2, "Corrigé"))
        prof = self.db.driver_profiles.find_one({"user_id": d_id})
        self.assertEqual(prof["rating_count"], 2)
        self.assertEqual(prof["rating_sum"], 7.0)

        ride_doc = self.db.rides.find_one({"_id": r1_id})
        with mock.patch.object(self.db.rides, "find", side_effect=AssertionError("Scan rides interdit")):
            ser = ride_serializers.serialize_ride(ride_doc)
        self.assertEqual(ser["driver"]["rating_avg"], 3.5)
        self.assertEqual(ser["driver"]["rating_count"], 2)

    # ── 8. PERF-08 : Historique groupé ($in) & pagination curseur before_id ────
    def test_perf08_ride_history_batched_serialization_and_cursor(self):
        p_id, p_tok = self._add_passenger()
        d_id, _ = self._add_driver()
        base = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
        ride_ids = []
        for i in range(5):
            rid = self.db.rides.insert_one({
                "passenger_id": p_id, "driver_id": d_id, "status": "TERMINEE",
                "origin": MONASTIR, "destination": DEST_MONASTIR, "amount_millimes": 3000 + i * 500,
                "created_at": base + timedelta(minutes=i), "updated_at": base + timedelta(minutes=i),
            }).inserted_id
            ride_ids.append(str(rid))

        self.api.credentials(HTTP_AUTHORIZATION=f"Bearer {p_tok}")
        self.assertEqual(self.api.get("/api/v1/rides/?before_id=bad").status_code, 422)

        user_calls = 0
        prof_calls = 0
        orig_u_find = self.db.users.find
        orig_p_find = self.db.driver_profiles.find

        def _count_u(*a, **kw):
            nonlocal user_calls
            user_calls += 1
            return orig_u_find(*a, **kw)

        def _count_p(*a, **kw):
            nonlocal prof_calls
            prof_calls += 1
            return orig_p_find(*a, **kw)

        with mock.patch.object(self.db.users, "find", side_effect=_count_u), \
             mock.patch.object(self.db.driver_profiles, "find", side_effect=_count_p):
            page1 = self.api.get("/api/v1/rides/?limit=2")

        self.assertEqual(page1.status_code, 200)
        self.assertEqual([r["id"] for r in page1.json()], [ride_ids[4], ride_ids[3]])
        self.assertEqual(page1["X-Next-Cursor"], ride_ids[3])
        self.assertLessEqual(user_calls, 2)  # 1 auth (find_one) + 1 batch find
        self.assertEqual(prof_calls, 1)

        page2 = self.api.get(f"/api/v1/rides/?limit=2&before_id={page1['X-Next-Cursor']}")
        self.assertEqual(page2.status_code, 200)
        self.assertEqual([r["id"] for r in page2.json()], [ride_ids[2], ride_ids[1]])

    # ── 9 & 10. PERF-09 & PERF-10 : Back-office paginé + agrégations ───────────
    def test_perf09_perf10_backoffice_pagination_and_passenger_aggregations(self):
        tok_adm = self._make_admin()
        self.web.cookies["admin_token"] = tok_adm
        base = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)

        for i in range(30):
            p_uid = ObjectId()
            self.db.users.insert_one({
                "_id": p_uid, "role": "passenger", "phone": f"+21650000{i:03d}",
                "first_name": f"Pass{i}", "status": "active", "created_at": base + timedelta(minutes=i),
            })
            if i == 29:  # le plus récent -> page 1
                self.db.rides.insert_many([
                    {"passenger_id": p_uid, "status": "TERMINEE", "created_at": base},
                    {"passenger_id": p_uid, "status": "ANNULEE", "created_at": base},
                ])
                self.db.reports.insert_one({"reporter_id": p_uid})

            d_uid = str(ObjectId())
            is_pr = (i == 0)  # dossier plus ancien mais PENDING_REVIEW -> doit être sur page 1 de queue
            self.db.driver_profiles.insert_one({
                "user_id": ObjectId(d_uid),
                "application_status": "PENDING_REVIEW" if is_pr else "DRAFT",
            })
            self.db.driver_compliance.insert_one({
                "driver_id": d_uid,
                "name": f"Driver_{i:02d}",
                "phone": f"+21699000{i:03d}",
                "taxi": f"TAXI-{i:02d}",
                "account": "ACTIF",
                "application": "EN_EXAMEN" if is_pr else "EN_ATTENTE",
                "docs": compliance_repo._default_docs(approved=False),
                "updated_at": base + timedelta(minutes=i),
            })

        # Passagers paginés sans N+1 count_documents
        with mock.patch.object(self.db.rides, "count_documents", side_effect=AssertionError("count_documents par ligne interdit")), \
             mock.patch.object(self.db.reports, "count_documents", side_effect=AssertionError("count_documents par ligne interdit")):
            p1 = self.web.get("/backoffice/passengers/?page=1")
            p2 = self.web.get("/backoffice/passengers/?page=2")
        self.assertEqual(p1.status_code, 200)
        self.assertEqual(p2.status_code, 200)
        self.assertEqual(len(p1.context["passengers"]), 25)
        self.assertEqual(len(p2.context["passengers"]), 5)
        self.assertEqual(p1.context["total_passengers"], 30)
        self.assertEqual(p1.context["passengers"][0]["rides_count"], 2)
        self.assertEqual(p1.context["passengers"][0]["reports_count"], 1)

        d_p2 = self.web.get("/backoffice/drivers/?page=2")
        self.assertEqual(d_p2.status_code, 200)
        self.assertEqual(len(d_p2.context["drivers"]), 5)
        self.assertEqual(d_p2.context["total_drivers"], 30)

        q1 = self.web.get("/backoffice/queue/?page=1")
        self.assertEqual(q1.status_code, 200)
        self.assertEqual(q1.context["pending_dossiers"][0]["name"], "Driver_00")

    # ── 11 & 12. PERF-11 & PERF-12 : CSV Streaming & KPIs > 50 courses ────────
    def test_perf11_streaming_csv_and_perf12_dashboard_over_50_rides(self):
        tok_adm = self._make_admin("perf-csv@koursa.test")
        self.web.cookies["admin_token"] = tok_adm
        now = datetime.now(timezone.utc)
        for _ in range(60):
            self.db.rides.insert_one({
                "status": "TERMINEE",
                "amount_millimes": 1000,
                "origin": {"label": "A"},
                "destination": {"label": "B"},
                "created_at": now - timedelta(hours=1),
            })
        self.db.rides.insert_one({
            "status": "ANNULEE",
            "amount_millimes": 9999,
            "origin": {"label": "C"},
            "destination": {"label": "D"},
            "created_at": now - timedelta(hours=1),
        })
        old_dt = now - timedelta(days=60)
        self.db.rides.insert_one({
            "status": "TERMINEE",
            "amount_millimes": 7777,
            "origin": {"label": "AncienDepart"},
            "destination": {"label": "AncienArrivee"},
            "created_at": old_dt,
        })

        # PERF-12 : compteurs exacts au-delà de 50 courses
        metrics = admin_service.get_dashboard_metrics(recent_rides_limit=5)
        self.assertEqual(metrics["rides_total"], 62)
        self.assertEqual(metrics["rides_completed"], 61)
        self.assertEqual(metrics["total_amount_millimes"], 67777)
        self.assertEqual(len(metrics["recent_rides"]), 5)

        # PERF-11 : streaming CSV + fenêtre par défaut (30j) + validation plage > 90j
        res_csv = self.web.get("/backoffice/export/rides.csv")
        self.assertEqual(res_csv.status_code, 200)
        self.assertTrue(getattr(res_csv, "streaming", False))
        csv_default = res_csv.getvalue().decode("utf-8")
        self.assertNotIn("AncienDepart", csv_default)

        d_str = old_dt.strftime("%Y-%m-%d")
        res_old = self.web.get(f"/backoffice/export/rides.csv?date_from={d_str}&date_to={d_str}")
        self.assertEqual(res_old.status_code, 200)
        self.assertIn("AncienDepart", res_old.getvalue().decode("utf-8"))

        res_bad = self.web.get("/backoffice/export/rides.csv?date_from=2026-01-01&date_to=2026-06-01")
        self.assertEqual(res_bad.status_code, 400)

    # ── 13. PERF-13 : Outbox asynchrone & reprise exponentielle ────────────────
    def test_perf13_async_outbox_queue_and_retry_worker(self):
        fcm_service._clear_credential_cache()
        d_id, _ = self._add_driver(coords=NEAR_MONASTIR, fcm_token="driver-fcm-tok-perf13")
        p_id, _ = self._add_passenger()
        ride = rides_repo.create_ride(str(p_id), MONASTIR, DEST_MONASTIR, 5000)

        with override_settings(FCM_ASYNC_VIA_OUTBOX=True, FIREBASE_CREDENTIALS_PATH=__file__), \
             mock.patch("domain.services.fcm_service.requests.post", side_effect=AssertionError("Aucun HTTP synchrone autorisé")):
            offer = dispatch_service.dispatch_next(str(ride["_id"]))
        self.assertIsNotNone(offer)
        item = self.db.outbox.find_one({"offer_id": offer["_id"]})
        self.assertEqual(item["status"], "pending")
        self.assertEqual(item["attempts"], 0)
        self.assertIn("payload", item)

        fake_creds = SimpleNamespace(valid=True, token="oauth-token")
        fail_resp = SimpleNamespace(status_code=503, json=lambda: {"error": {"status": "UNAVAILABLE"}})
        ok_resp = SimpleNamespace(status_code=200, json=lambda: {"name": "projects/t/messages/1"})

        # Tentative 1 : erreur 503 -> replanifiée (+10s)
        with override_settings(FIREBASE_CREDENTIALS_PATH=__file__), \
             mock.patch("domain.services.fcm_service.get_db", return_value=self.db), \
             mock.patch("persistence.mongodb.get_db", return_value=self.db), \
             mock.patch("domain.services.fcm_service._load_fcm_credentials", return_value=(fake_creds, "koursa-test")), \
             mock.patch("domain.services.fcm_service.requests.post", return_value=fail_resp):
            call_command("process_outbox", "--once")

        retried = self.db.outbox.find_one({"_id": item["_id"]})
        self.assertEqual(retried["status"], "pending")
        self.assertEqual(retried["attempts"], 1)

        # Tentative 2 : après échéance backoff -> envoyée
        later = retried["next_retry_at"] + timedelta(seconds=1)
        with override_settings(FIREBASE_CREDENTIALS_PATH=__file__), \
             mock.patch("domain.services.fcm_service._load_fcm_credentials", return_value=(fake_creds, "koursa-test")), \
             mock.patch("domain.services.fcm_service.requests.post", return_value=ok_resp):
            stats = fcm_service.process_pending_outbox(now=later, db=self.db)
        self.assertEqual(stats["sent"], 1)
        sent_doc = self.db.outbox.find_one({"_id": item["_id"]})
        self.assertEqual(sent_doc["status"], "sent")
        self.assertIsNotNone(sent_doc["sent_at"])

    # ── 14. PERF-14 : Budget de délai global unique sur Maps Engine ───────────
    def test_perf14_maps_engine_respects_single_global_deadline(self):
        class _SlowProvider:
            def __init__(self, name, sleep_s):
                self.name = name
                self.cacheable = False
                self._sleep_s = sleep_s

            def enabled(self):
                return True, ""

            def search(self, q):
                time.sleep(self._sleep_s)
                return [
                    geo_models.Candidate(
                        provider=self.name,
                        source_id=f"{self.name}-1",
                        name="Lieu Lointain Autre",
                        lat=33.8,
                        lon=10.1,
                    )
                ]

        t0 = time.monotonic()
        with override_settings(MAPS_ENGINE_OVERRIDES={
            "deadline_s": 0.45,
            "timeouts": {"google": 4.0, "tomtom": 4.0, "osm": 3.5, "overture": 1.2, "internal": 1.0},
            "persist_results": False,
            "persist_usage": False,
        }):
            res = geo_search.search(
                "بياط",
                lat=35.7643,
                lon=10.8261,
                providers=[_SlowProvider("google", 0.30), _SlowProvider("tomtom", 0.30)],
            )
        elapsed = time.monotonic() - t0
        self.assertIsInstance(res, dict)
        self.assertLess(elapsed, 0.95)
        self.assertGreaterEqual(geo_config.DEFAULTS["deadline_s"], 5.0)
        self.assertLessEqual(geo_config.DEFAULTS["deadline_s"], 10.0)

    # ── 15. PERF-15 : Purge ancien fichier + ETag / 304 Not Modified ──────────
    def test_perf15_document_purge_and_etag_304(self):
        d_id, _ = self._add_driver(application_status="DRAFT", enabled=False)
        driver_application_repo.init_driver_dossier(str(d_id), "Karim Perf", "doc@koursa.test")
        driver_application_repo.store_document(str(d_id), 0, _png_bytes(1))
        folder = Path(self.tmp_docs) / str(d_id)
        first_files = list(folder.iterdir())
        self.assertEqual(len(first_files), 1)

        driver_application_repo.store_document(str(d_id), 0, _png_bytes(2))
        second_files = list(folder.iterdir())
        self.assertEqual(len(second_files), 1)
        self.assertNotEqual(first_files[0].name, second_files[0].name)

        tok_adm = self._make_admin("perf-doc@koursa.test")
        self.web.cookies["admin_token"] = tok_adm
        r1 = self.web.get(f"/backoffice/drivers/{d_id}/documents/0/file/")
        self.assertEqual(r1.status_code, 200)
        self.assertIn("ETag", r1.headers)
        self.assertEqual(r1.headers["Cache-Control"], "private, no-cache")

        r2 = self.web.get(
            f"/backoffice/drivers/{d_id}/documents/0/file/",
            HTTP_IF_NONE_MATCH=r1.headers["ETag"],
        )
        self.assertEqual(r2.status_code, 304)
