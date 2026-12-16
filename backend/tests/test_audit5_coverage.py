"""
Tests de couverture métier, RBAC exhaustif et concurrence — Audit 5 (TST-05 à TST-09).

- Tests unitaires/API : exécutés sur `mongomock` en mémoire.
- `MongoReplicaSetConcurrencyTests` (T-06) : exécuté sur un vrai replica set MongoDB quand
  `MONGO_INTEGRATION_URI` est défini (job CI dédié), ignoré proprement en local sans replica set.
"""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import os
import unittest
from unittest import mock
import uuid

import mongomock
from bson import ObjectId
from django.test import Client, SimpleTestCase, override_settings
from rest_framework.test import APIClient

from apps.accounts import views_auth, views_me
from apps.admin_api import views as admin_api_views
from apps.drivers import views as driver_views
from apps.rides import serializers as ride_serializers
from apps.rides import views_offers, views_rides
from backoffice import views as bo_views
from domain.exceptions import InvalidRideTransition, OfferExpired
from domain.invariants import (
    DRIVER_STATUS_DISPONIBLE,
    DRIVER_STATUS_EN_COURSE,
    DRIVER_STATUS_HORS_LIGNE,
    DRIVER_STATUS_SOLLICITE,
    OFFER_STATUS_ACCEPTEE,
    OFFER_STATUS_EN_ATTENTE,
    OFFER_STATUS_EXPIREE,
    OFFER_STATUS_REFUSEE,
    OFFER_STATUS_RETIREE,
    RIDE_STATUS_ANNULEE,
    RIDE_STATUS_ATTRIBUEE,
    RIDE_STATUS_EN_COURS,
    RIDE_STATUS_EXPIREE,
    RIDE_STATUS_RECHERCHE,
    RIDE_STATUS_SUR_PLACE,
    RIDE_STATUS_TERMINEE,
)
from domain.services import (
    admin_service,
    availability_service,
    dispatch_service,
    fcm_service,
    idempotency,
    offer_service,
    ride_service,
)
from domain.states import (
    DRIVER_AVAILABILITY_TRANSITIONS,
    OFFER_TRANSITIONS,
    RIDE_TRANSITIONS,
    is_driver_availability_transition_allowed,
    is_offer_transition_allowed,
    is_ride_transition_allowed,
)
from persistence.migrations.create_indexes import create_indexes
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


class _Audit5Base(SimpleTestCase):
    def setUp(self):
        self.db = mongomock.MongoClient().taxim_audit5_cov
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
            ride_serializers,
            bo_views,
            admin_api_views,
            views_offers,
            views_rides,
            driver_views,
            views_auth,
            views_me,
        ):
            if hasattr(mod, "get_db"):
                p = mock.patch.object(mod, "get_db", return_value=self.db)
                p.start()
                self.addCleanup(p.stop)

        if hasattr(dispatch_service, "_orig_get_db"):
            p_orig = mock.patch.object(dispatch_service, "_orig_get_db", return_value=self.db)
            p_orig.start()
            self.addCleanup(p_orig.stop)

        self.api = APIClient()
        self.web = Client()

    def _add_passenger(self, phone="+21698550001"):
        uid = ObjectId()
        self.db.users.insert_one({
            "_id": uid,
            "role": "passenger",
            "phone": phone,
            "status": "active",
            "first_name": "Amira",
            "last_name": "Cov",
            "created_at": datetime.now(timezone.utc),
        })
        tok = accounts_repo.create_session(str(uid), f"p-{uid}", "android")
        return uid, tok

    def _add_driver(self, *, phone="+21699550001", coords=NEAR_MONASTIR, availability="DISPONIBLE", enabled=True):
        uid = ObjectId()
        self.db.users.insert_one({
            "_id": uid,
            "role": "driver",
            "phone": phone,
            "status": "active",
            "display_name": "Karim Cov",
            "created_at": datetime.now(timezone.utc),
        })
        prof = {
            "user_id": uid,
            "display_name": "Karim Cov",
            "city_id": "monastir",
            "availability": availability,
            "enabled": enabled,
            "application_status": "APPROVED",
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
        return uid, tok

    def _make_admin(self, profile: str, email: str):
        secret = admin_repo.create_admin(email, "MotDePasse-Cov-2026!", f"Admin {profile}", profile)
        sess, err = admin_repo.verify_admin_2fa(email, admin_repo.totp_code(secret))
        self.assertIsNone(err)
        return sess["token"]


# ── TST-07 : Matrice complète des tables de transitions (domain/states.py) ────
class StateMachineTransitionTests(_Audit5Base):
    def test_ride_transition_table_exhaustive(self):
        all_states = (
            RIDE_STATUS_RECHERCHE,
            RIDE_STATUS_ATTRIBUEE,
            RIDE_STATUS_SUR_PLACE,
            RIDE_STATUS_EN_COURS,
            RIDE_STATUS_TERMINEE,
            RIDE_STATUS_EXPIREE,
            RIDE_STATUS_ANNULEE,
        )
        all_actors = ("passenger", "driver", "system", "admin", "unknown")

        for src in all_states:
            for dst in all_states:
                for actor in all_actors:
                    expected = dst in RIDE_TRANSITIONS.get(src, {}).get(actor, [])
                    self.assertEqual(
                        is_ride_transition_allowed(src, dst, actor),
                        expected,
                        f"Transition inattendue ({src} -> {dst}, actor={actor})",
                    )

        # Sauts d'état critiques explicitement interdits
        self.assertFalse(is_ride_transition_allowed(RIDE_STATUS_ATTRIBUEE, RIDE_STATUS_EN_COURS, "driver"))
        self.assertFalse(is_ride_transition_allowed(RIDE_STATUS_SUR_PLACE, RIDE_STATUS_TERMINEE, "driver"))
        self.assertFalse(is_ride_transition_allowed(RIDE_STATUS_EN_COURS, RIDE_STATUS_ANNULEE, "passenger"))
        self.assertFalse(is_ride_transition_allowed(RIDE_STATUS_EN_COURS, RIDE_STATUS_ANNULEE, "driver"))
        for terminal in (RIDE_STATUS_TERMINEE, RIDE_STATUS_EXPIREE, RIDE_STATUS_ANNULEE):
            for dst in all_states:
                for actor in all_actors:
                    self.assertFalse(is_ride_transition_allowed(terminal, dst, actor))

    def test_transition_ride_enforces_table_and_blocks_forbidden_jumps(self):
        p_id, _ = self._add_passenger()
        ride = rides_repo.create_ride(str(p_id), MONASTIR, DEST_MONASTIR, 5000)
        rid = str(ride["_id"])
        with self.assertRaises(InvalidRideTransition):
            ride_service.transition_ride(rid, RIDE_STATUS_RECHERCHE, RIDE_STATUS_TERMINEE, "driver")
        self.assertTrue(ride_service.transition_ride(rid, RIDE_STATUS_RECHERCHE, RIDE_STATUS_ATTRIBUEE, "system"))
        with self.assertRaises(InvalidRideTransition):
            ride_service.transition_ride(rid, RIDE_STATUS_ATTRIBUEE, RIDE_STATUS_EN_COURS, "driver")

    def test_offer_and_driver_availability_transition_tables_exhaustive(self):
        offer_states = (
            OFFER_STATUS_EN_ATTENTE,
            OFFER_STATUS_ACCEPTEE,
            OFFER_STATUS_REFUSEE,
            OFFER_STATUS_EXPIREE,
            OFFER_STATUS_RETIREE,
        )
        offer_actors = ("driver", "system", "admin", "passenger")
        for src in offer_states:
            for dst in offer_states:
                for actor in offer_actors:
                    expected = dst in OFFER_TRANSITIONS.get(src, {}).get(actor, [])
                    self.assertEqual(is_offer_transition_allowed(src, dst, actor), expected)

        avail_states = (
            DRIVER_STATUS_HORS_LIGNE,
            DRIVER_STATUS_DISPONIBLE,
            DRIVER_STATUS_SOLLICITE,
            DRIVER_STATUS_EN_COURSE,
        )
        avail_actors = ("driver", "system", "admin")
        for src in avail_states:
            for dst in avail_states:
                for actor in avail_actors:
                    expected = dst in DRIVER_AVAILABILITY_TRANSITIONS.get(src, {}).get(actor, [])
                    self.assertEqual(is_driver_availability_transition_allowed(src, dst, actor), expected)


# ── TST-08 : Matrice RBAC Back-office & Admin API par profil réel ─────────────
@override_settings(ADMIN_2FA_ENABLED=True)
class RbacMatrixTests(_Audit5Base):
    def setUp(self):
        super().setUp()
        self.p_id, _ = self._add_passenger()
        self.d_id, _ = self._add_driver()
        driver_application_repo.init_driver_dossier(str(self.d_id), "Karim Cov", "k@cov.test")
        ride = rides_repo.create_ride(str(self.p_id), MONASTIR, DEST_MONASTIR, 5500)
        self.ride_id = str(ride["_id"])
        ticket = support_repo.create_ticket("Amira", "Passager", "Problème tarif", ride=self.ride_id, user_id=str(self.p_id))
        self.ticket_id = ticket["id"]
        inc = supervision_repo.create_incident("Latence API", "API et réservations", "Normale", "Test RBAC")
        self.incident_id = inc["id"]

        self.tokens = {
            "Complet": self._make_admin("Complet", "complet@cov.test"),
            "Support": self._make_admin("Support", "support@cov.test"),
            "Exploitation": self._make_admin("Exploitation", "expl@cov.test"),
        }

    def test_backoffice_get_routes_rbac_matrix_all_profiles(self):
        matrix = {
            "/backoffice/": {"Complet": 200, "Support": 200, "Exploitation": 200},
            "/backoffice/queue/": {"Complet": 200, "Support": 403, "Exploitation": 403},
            "/backoffice/drivers/": {"Complet": 200, "Support": 403, "Exploitation": 403},
            f"/backoffice/drivers/{self.d_id}/": {"Complet": 200, "Support": 403, "Exploitation": 403},
            "/backoffice/documents/": {"Complet": 200, "Support": 403, "Exploitation": 403},
            "/backoffice/passengers/": {"Complet": 200, "Support": 403, "Exploitation": 403},
            f"/backoffice/passengers/{self.p_id}/": {"Complet": 200, "Support": 403, "Exploitation": 403},
            "/backoffice/rides/": {"Complet": 200, "Support": 200, "Exploitation": 200},
            f"/backoffice/rides/{self.ride_id}/": {"Complet": 200, "Support": 200, "Exploitation": 200},
            "/backoffice/export/rides.csv": {"Complet": 200, "Support": 403, "Exploitation": 403},
            "/backoffice/tickets/": {"Complet": 200, "Support": 200, "Exploitation": 403},
            f"/backoffice/tickets/{self.ticket_id}/": {"Complet": 200, "Support": 200, "Exploitation": 403},
            "/backoffice/supervision/": {"Complet": 200, "Support": 403, "Exploitation": 200},
            "/backoffice/alerts/": {"Complet": 200, "Support": 403, "Exploitation": 200},
            "/backoffice/settings/": {"Complet": 200, "Support": 403, "Exploitation": 403},
        }
        for url, expectations in matrix.items():
            for profile, expected_status in expectations.items():
                c = Client()
                c.cookies["admin_token"] = self.tokens[profile]
                resp = c.get(url)
                self.assertEqual(resp.status_code, expected_status, f"Web {profile} GET {url}")

    def test_admin_api_routes_rbac_matrix_all_profiles(self):
        matrix = {
            "/api/v1/admin/dashboard": {"Complet": 200, "Support": 200, "Exploitation": 200},
            "/api/v1/admin/drivers": {"Complet": 200, "Support": 403, "Exploitation": 403},
            f"/api/v1/admin/drivers/{self.d_id}": {"Complet": 200, "Support": 403, "Exploitation": 403},
            "/api/v1/admin/complaints": {"Complet": 200, "Support": 200, "Exploitation": 403},
            f"/api/v1/admin/complaints/{self.ticket_id}": {"Complet": 200, "Support": 200, "Exploitation": 403},
            "/api/v1/admin/incidents": {"Complet": 200, "Support": 403, "Exploitation": 200},
            "/api/v1/admin/alerts": {"Complet": 200, "Support": 403, "Exploitation": 200},
            "/api/v1/admin/scheduled-rides": {"Complet": 200, "Support": 403, "Exploitation": 200},
            "/api/v1/admin/audit": {"Complet": 200, "Support": 403, "Exploitation": 403},
        }
        for url, expectations in matrix.items():
            for profile, expected_status in expectations.items():
                resp = self.api.get(url, HTTP_X_ADMIN_TOKEN=self.tokens[profile])
                self.assertEqual(resp.status_code, expected_status, f"API {profile} GET {url}")


# ── TST-06 & TST-09 : Parcours métier précédemment sans couverture ────────────
class MissingFlowsCoverageTests(_Audit5Base):
    def test_tst06_suspend_driver_withdraws_pending_offer_and_blocks_dispatch(self):
        p1, _ = self._add_passenger(phone="+21698550101")
        d_id, d_tok = self._add_driver(phone="+21699550101", coords=NEAR_MONASTIR)
        driver_application_repo.init_driver_dossier(str(d_id), "Karim Susp", "susp@cov.test")

        ride1 = ride_service.create_and_dispatch_ride(str(p1), MONASTIR, DEST_MONASTIR, 5000)
        offer1 = self.db.offers.find_one({"ride_id": ride1["_id"], "driver_id": d_id})
        self.assertIsNotNone(offer1)
        self.assertEqual(offer1["status"], "EN_ATTENTE")

        ok, _ = compliance_repo.set_driver_account_status(str(d_id), "SUSPENDU", reason="Plainte grave", reviewer="Chef")
        self.assertTrue(ok)
        self.assertEqual(self.db.offers.find_one({"_id": offer1["_id"]})["status"], "RETIREE")

        # Nouvelle course à proximité : le chauffeur suspendu ne reçoit aucune offre
        p2, _ = self._add_passenger(phone="+21698550102")
        ride2 = ride_service.create_and_dispatch_ride(str(p2), MONASTIR, DEST_MONASTIR, 5000)
        self.assertEqual(self.db.offers.count_documents({"ride_id": ride2["_id"], "driver_id": d_id}), 0)

        # Session révoquée par la suspension -> 401 sur /driver/status
        self.api.credentials(HTTP_AUTHORIZATION=f"Bearer {d_tok}")
        self.assertEqual(self.api.post("/api/v1/driver/status", {"available": True}, format="json").status_code, 401)

    def test_tst09_no_show_validation_permissions_and_release(self):
        p_id, _ = self._add_passenger(phone="+21698550201")
        d1_id, d1_tok = self._add_driver(phone="+21699550201", coords=NEAR_MONASTIR)
        _, d2_tok = self._add_driver(phone="+21699550202", coords=[10.95, 35.85])

        ride = ride_service.create_and_dispatch_ride(str(p_id), MONASTIR, DEST_MONASTIR, 5000)
        offer = self.db.offers.find_one({"ride_id": ride["_id"], "driver_id": d1_id})
        offer_service.accept_offer(str(offer["_id"]), str(d1_id), db=self.db)
        rid = str(ride["_id"])

        # Refusé avant SUR_PLACE (encore en ATTRIBUEE)
        self.api.credentials(HTTP_AUTHORIZATION=f"Bearer {d1_tok}")
        self.assertEqual(self.api.post(f"/api/v1/rides/{rid}/no-show", {"command_id": "ns-1"}, format="json").status_code, 409)

        # Arrivée sur place -> autre chauffeur refusé (403)
        self.assertEqual(self.api.post(f"/api/v1/rides/{rid}/arrive", {"command_id": "arr-1"}, format="json").status_code, 200)
        self.api.credentials(HTTP_AUTHORIZATION=f"Bearer {d2_tok}")
        self.assertEqual(self.api.post(f"/api/v1/rides/{rid}/no-show", {"command_id": "ns-2"}, format="json").status_code, 403)

        # Chauffeur affecté en SUR_PLACE -> ANNULEE (ABSENT) et chauffeur libéré
        self.api.credentials(HTTP_AUTHORIZATION=f"Bearer {d1_tok}")
        res_ns = self.api.post(f"/api/v1/rides/{rid}/no-show", {"command_id": "ns-3"}, format="json")
        self.assertEqual(res_ns.status_code, 200)
        stored = self.db.rides.find_one({"_id": ride["_id"]})
        self.assertEqual(stored["status"], "ANNULEE")
        self.assertEqual(stored["cancellation_reason"], "ABSENT")
        self.assertEqual(self.db.driver_profiles.find_one({"user_id": d1_id})["availability"], "DISPONIBLE")

    def test_tst09_tickets_complaints_and_incidents_lifecycle(self):
        tok_adm = self._make_admin("Complet", "ops-flows@cov.test")
        self.web.cookies["admin_token"] = tok_adm

        # Ticket : création, réponse publique, note interne masquée au mobile, clôture
        t = support_repo.create_ticket("Amira", "Passager", "Oubli d'objet", user_id="U-99")
        tid = t["id"]
        self.assertEqual(self.web.post(f"/backoffice/tickets/{tid}/reply/", {"text": "Nous vérifions", "internal": "0"}).status_code, 302)
        self.assertEqual(self.web.post(f"/backoffice/tickets/{tid}/reply/", {"text": "Note interne admin", "internal": "1"}).status_code, 302)
        self.assertEqual(support_repo.get_ticket_by_id(tid)["status"], "En cours")

        user_view = support_repo.get_user_tickets(user_id="U-99")[0]
        self.assertFalse(any("Note interne admin" in m["text"] for m in user_view["messages"]))
        self.assertTrue(any("Nous vérifions" in m["text"] for m in user_view["messages"]))

        self.assertEqual(
            self.web.post(f"/backoffice/tickets/{tid}/update/", {"status": "Clôturée", "priority": "Élevée", "owner": "Admin"}).status_code,
            302,
        )
        ok_after_close, _ = support_repo.add_ticket_message(tid, "Admin", "Trop tard")
        self.assertFalse(ok_after_close)

        # Incident : création back-office, progression, résolution + API admin
        self.assertEqual(
            self.web.post("/backoffice/supervision/incidents/create/", {
                "name": "Pic latence OSRM", "service": "Cartographie", "severity": "Élevée", "detail": "Timeout 5s",
            }).status_code,
            302,
        )
        incidents = supervision_repo.get_incidents()
        self.assertEqual(len(incidents), 1)
        inc_id = incidents[0]["id"]
        self.assertEqual(self.web.post(f"/backoffice/supervision/incidents/{inc_id}/progress/").status_code, 302)
        self.assertEqual(supervision_repo.get_incident_by_id(inc_id)["status"], "En cours")
        res_tr = self.api.post(
            f"/api/v1/admin/incidents/{inc_id}/transitions",
            {"status": "Résolu"},
            format="json",
            HTTP_X_ADMIN_TOKEN=tok_adm,
        )
        self.assertEqual(res_tr.status_code, 200)
        self.assertEqual(supervision_repo.get_incident_by_id(inc_id)["status"], "Résolu")

    def test_tst09_mobile_session_logout_revocation_and_expiry(self):
        p_id, p_tok = self._add_passenger(phone="+21698550301")
        self.api.credentials(HTTP_AUTHORIZATION=f"Bearer {p_tok}")
        self.assertEqual(self.api.get("/api/v1/me").status_code, 200)
        self.assertEqual(self.api.post("/api/v1/auth/logout").status_code, 200)
        self.assertEqual(self.api.get("/api/v1/me").status_code, 401)

        # Session expirée refusée en 401
        tok2 = accounts_repo.create_session(str(p_id), "dev-exp", "android")
        self.db.sessions.update_one(
            {"device_id": "dev-exp"},
            {"$set": {"expires_at": datetime.now(timezone.utc) - timedelta(seconds=5)}},
        )
        self.api.credentials(HTTP_AUTHORIZATION=f"Bearer {tok2}")
        self.assertEqual(self.api.get("/api/v1/me").status_code, 401)


# ── TST-05 : Concurrence multi-threads (locale mongomock + réel replica set) ─
class OfferAcceptConcurrencyTests(_Audit5Base):
    def test_tst05_multithreaded_concurrent_accept_assigns_once_only(self):
        p_id, _ = self._add_passenger(phone="+21698550401")
        d_id, _ = self._add_driver(phone="+21699550401", coords=NEAR_MONASTIR)
        ride = rides_repo.create_ride(str(p_id), MONASTIR, DEST_MONASTIR, 5000)
        offer = offers_repo.create_offer(str(ride["_id"]), str(d_id), 1, duration_seconds=60)
        oid_s = str(offer["_id"])
        did_s = str(d_id)

        def _worker(idx: int):
            try:
                body, status = idempotency.run_idempotent(
                    did_s,
                    f"conc-cmd-{idx}",
                    "offer.accept",
                    lambda: (offer_service.accept_offer(oid_s, did_s, db=self.db), 200),
                )
                return status
            except OfferExpired:
                return 409

        with ThreadPoolExecutor(max_workers=16) as pool:
            statuses = list(pool.map(_worker, range(20)))

        self.assertEqual(statuses.count(200), 1)
        self.assertEqual(statuses.count(409), 19)
        stored = self.db.rides.find_one({"_id": ride["_id"]})
        self.assertEqual(stored["status"], "ATTRIBUEE")
        self.assertEqual(stored["driver_id"], d_id)


@unittest.skipUnless(
    os.environ.get("MONGO_INTEGRATION_URI"),
    "Définir MONGO_INTEGRATION_URI (replica set MongoDB réel) pour la concurrence T-06.",
)
class MongoReplicaSetConcurrencyTests(SimpleTestCase):
    """Test d'intégration réel sur MongoDB replica set (50 acceptations simultanées — T-06 / TST-05)."""

    def setUp(self):
        from pymongo import MongoClient
        uri = os.environ["MONGO_INTEGRATION_URI"]
        self.client = MongoClient(uri, serverSelectionTimeoutMS=5000)
        self.db_name = f"taxim_ci_t06_{uuid.uuid4().hex[:10]}"
        self.db = self.client[self.db_name]
        create_indexes(self.db, dry_run=False, strict=True)

        self.patches = [mock.patch("persistence.mongodb._db", self.db)]
        for mod in (
            accounts_repo, cities_repo, offers_repo, rides_repo, notifications_repo,
            availability_service, dispatch_service, fcm_service, idempotency, offer_service,
            ride_service, ride_serializers,
        ):
            if hasattr(mod, "get_db"):
                self.patches.append(mock.patch.object(mod, "get_db", return_value=self.db))
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        try:
            self.client.drop_database(self.db_name)
        finally:
            self.client.close()

    def test_t06_50_concurrent_accepts_single_winner_with_real_transactions(self):
        now = datetime.now(timezone.utc)
        p_id = ObjectId()
        d_id = ObjectId()
        self.db.users.insert_many([
            {"_id": p_id, "role": "passenger", "phone": "+21698990001", "status": "active", "first_name": "P"},
            {"_id": d_id, "role": "driver", "phone": "+21699990001", "status": "active", "display_name": "D"},
        ])
        self.db.driver_profiles.insert_one({
            "user_id": d_id,
            "display_name": "D",
            "city_id": "monastir",
            "availability": "DISPONIBLE",
            "enabled": True,
            "application_status": "APPROVED",
            "last_location": {"type": "Point", "coordinates": NEAR_MONASTIR, "precision_m": 8.0, "captured_at": now},
        })
        ride = rides_repo.create_ride(str(p_id), MONASTIR, DEST_MONASTIR, 5000)
        offer = offers_repo.create_offer(str(ride["_id"]), str(d_id), 1, duration_seconds=60)
        oid_s, did_s = str(offer["_id"]), str(d_id)

        def _attempt(i: int):
            try:
                _, code = idempotency.run_idempotent(
                    did_s,
                    f"t06-cmd-{i}",
                    "offer.accept",
                    lambda: (offer_service.accept_offer(oid_s, did_s, db=self.db), 200),
                )
                return code
            except Exception:
                return 409

        with ThreadPoolExecutor(max_workers=25) as pool:
            results = list(pool.map(_attempt, range(50)))

        self.assertEqual(results.count(200), 1)
        self.assertEqual(results.count(409), 49)
        stored = self.db.rides.find_one({"_id": ride["_id"]})
        self.assertEqual(stored["status"], "ATTRIBUEE")
        self.assertEqual(stored["driver_id"], d_id)
        self.assertEqual(self.db.offers.find_one({"_id": offer["_id"]})["status"], "ACCEPTEE")
