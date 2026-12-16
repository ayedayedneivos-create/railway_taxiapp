"""Tests complets pour « Planifier un taxi » (18 scénarios métier, sécurité, concurrence & non-régression).

Base mongomock avec vues DRF réelles via APIRequestFactory / force_authenticate.
Couvre création, validation dates/GPS, doublons, vagues d'attribution, confidentialité pré-acceptation,
concurrence multi-thread, conflits horaires ±60 min, annulations P/C, fin de trajet, repli/affectation admin,
cycle automatique d'expiration et rappels T-30 min dédupliqués, permissions et coexistence courses immédiates.
"""
from datetime import datetime, timedelta, timezone
import threading
from unittest import mock

import mongomock
from bson import ObjectId
from django.test import SimpleTestCase
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.admin_api import permissions as admin_permissions
from apps.admin_api.views import AdminScheduledRideAssignView, AdminScheduledRidesView
from apps.rides import serializers, views_offers, views_rides, views_scheduled
from domain.exceptions import DriverScheduleConflict, OfferExpired
from domain.services import dispatch_service, idempotency, ride_service, scheduled_ride_service
from persistence import mongodb
from persistence.repositories import (
    accounts_repo,
    admin_repo,
    notifications_repo,
    offers_repo,
    rides_repo,
    scheduled_rides_repo,
    supervision_repo,
)

MONASTIR = {"lat": 35.7643, "lon": 10.8261, "label": "Monastir Centre"}
SOUSSE = {"lat": 35.8256, "lon": 10.6369, "label": "Sousse Ville"}
NEAR_PICKUP_COORDS = [10.827, 35.765]   # ~100 m
FAR_PICKUP_COORDS = [10.640, 35.820]    # ~20 km


class _Actor:
    is_authenticated = True

    def __init__(self, uid, role):
        self.id = str(uid)
        self.role = role


class ScheduledRidesTestSuite(SimpleTestCase):
    def setUp(self):
        self.db = mongomock.MongoClient().taxim_scheduled_tests
        for module in (
            mongodb,
            dispatch_service,
            offers_repo,
            rides_repo,
            idempotency,
            accounts_repo,
            serializers,
            ride_service,
            views_offers,
            scheduled_rides_repo,
            scheduled_ride_service,
            notifications_repo,
            supervision_repo,
            admin_repo,
        ):
            patcher = mock.patch.object(module, "get_db", return_value=self.db)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.factory = APIRequestFactory()

    # ── Helpers ──────────────────────────────────────────────────────────────
    def _add_passenger(self, name="Amira Ben Salah", phone="+21698000001"):
        uid = ObjectId()
        self.db.users.insert_one({
            "_id": uid,
            "role": "passenger",
            "display_name": name,
            "phone": phone,
            "picture_url": "https://example.test/p.jpg",
        })
        return uid

    def _add_driver(
        self,
        *,
        name="Karim Trabelsi",
        phone="+21699000002",
        coords=NEAR_PICKUP_COORDS,
        availability="DISPONIBLE",
        enabled=True,
        application_status="APPROVED",
        user_status="active",
    ):
        uid = ObjectId()
        self.db.users.insert_one({
            "_id": uid,
            "role": "driver",
            "phone": phone,
            "status": user_status,
            "picture_url": "https://example.test/d.jpg",
        })
        prof = {
            "user_id": uid,
            "display_name": name,
            "availability": availability,
            "enabled": enabled,
            "vehicle_model": "Peugeot 301",
            "vehicle_plate": "123 TUN 4567",
            "rating_avg": 4.9,
        }
        if application_status is not None:
            prof["application_status"] = application_status
        if coords is not None:
            prof["last_location"] = {
                "type": "Point",
                "coordinates": coords,
                "precision_m": 8,
                "captured_at": datetime.now(timezone.utc),
            }
        self.db.driver_profiles.insert_one(prof)
        return uid

    def _post(self, view_cls, path, user, data=None, **kwargs):
        req = self.factory.post(path, data or {}, format="json")
        if user is not None:
            force_authenticate(req, user=user)
        return view_cls.as_view()(req, **kwargs)

    def _get(self, view_cls, path, user, query="", **kwargs):
        req = self.factory.get(f"{path}{query}")
        if user is not None:
            force_authenticate(req, user=user)
        return view_cls.as_view()(req, **kwargs)

    def _future_iso(self, hours=3, suffix_z=False):
        dt = datetime.now(timezone.utc) + timedelta(hours=hours)
        s = dt.isoformat()
        if suffix_z and s.endswith("+00:00"):
            s = s[:-6] + "Z"
        return s

    # ── 18 scénarios obligatoires ────────────────────────────────────────────

    def test_01_nominal_creation_returns_pending_never_fake_confirmed(self):
        p_id = self._add_passenger()
        d_id = self._add_driver()
        res = self._post(
            views_scheduled.ScheduledRideListCreateView,
            "/api/v1/scheduled-rides",
            _Actor(p_id, "passenger"),
            {
                "origin": MONASTIR,
                "destination": SOUSSE,
                "scheduled_at": self._future_iso(hours=4, suffix_z=True),
                "passengers_count": 3,
                "has_luggage": True,
                "notes": "Deux valises",
                "route_distance_m": 22500,
                "route_duration_s": 1600,
                "command_id": "cmd-nom-1",
            },
        )
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(res.data["status"], "pending")
        self.assertIsNone(res.data["driver_id"])
        self.assertEqual(res.data["passengers_count"], 3)
        self.assertTrue(res.data["has_luggage"])
        self.assertEqual(res.data["notes"], "Deux valises")
        self.assertGreater(res.data["estimated_amount_millimes"], 0)
        self.assertEqual(self.db.scheduled_ride_offers.count_documents({"driver_id": d_id}), 1)

    def test_02_datetime_validation_rejects_past_too_soon_too_far_and_invalid(self):
        p = _Actor(self._add_passenger(), "passenger")
        past = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
        soon = (datetime.now(timezone.utc) + timedelta(minutes=15)).isoformat()
        far = (datetime.now(timezone.utc) + timedelta(days=31)).isoformat()

        for bad_dt, expected_err in [
            (past, "SCHEDULED_TIME_TOO_SOON"),
            (soon, "SCHEDULED_TIME_TOO_SOON"),
            (far, "SCHEDULED_TIME_TOO_FAR"),
            ("not-a-date", "INVALID_SCHEDULED_TIME"),
        ]:
            res = self._post(
                views_scheduled.ScheduledRideListCreateView,
                "/api/v1/scheduled-rides",
                p,
                {"origin": MONASTIR, "destination": SOUSSE, "scheduled_at": bad_dt},
            )
            self.assertEqual(res.status_code, 422, f"{bad_dt} -> {res.data}")
            self.assertEqual(res.data["error"], expected_err)

    def test_03_gps_outside_tunisia_and_same_origin_destination_rejected(self):
        p = _Actor(self._add_passenger(), "passenger")
        paris = {"lat": 48.8566, "lon": 2.3522, "label": "Paris"}
        res_out = self._post(
            views_scheduled.ScheduledRideListCreateView,
            "/api/v1/scheduled-rides",
            p,
            {"origin": paris, "destination": SOUSSE, "scheduled_at": self._future_iso(4)},
        )
        self.assertEqual(res_out.status_code, 400)
        self.assertEqual(res_out.data["error"], "INVALID_RIDE_LOCATION")

        close_dest = {"lat": 35.7644, "lon": 10.8262, "label": "Juste à côté"}
        res_close = self._post(
            views_scheduled.ScheduledRideListCreateView,
            "/api/v1/scheduled-rides",
            p,
            {"origin": MONASTIR, "destination": close_dest, "scheduled_at": self._future_iso(4)},
        )
        self.assertEqual(res_close.status_code, 422)
        self.assertEqual(res_close.data["error"], "DEPARTURE_TOO_CLOSE_TO_DESTINATION")

    def test_04_duplicate_passenger_window_rejected_and_command_idempotent(self):
        p = _Actor(self._add_passenger(), "passenger")
        self._add_driver()
        sched = self._future_iso(hours=5)
        body1 = {"origin": MONASTIR, "destination": SOUSSE, "scheduled_at": sched, "command_id": "idem-1"}
        r1 = self._post(views_scheduled.ScheduledRideListCreateView, "/api/v1/scheduled-rides", p, body1)
        self.assertEqual(r1.status_code, 201)

        # Même command_id -> idempotent (201 avec le même id)
        r_idem = self._post(views_scheduled.ScheduledRideListCreateView, "/api/v1/scheduled-rides", p, body1)
        self.assertEqual(r_idem.status_code, 201)
        self.assertEqual(r_idem.data["id"], r1.data["id"])

        # Nouveau command_id dans les ±15 min -> 409 DUPLICATE_SCHEDULED_RIDE
        r_dup = self._post(
            views_scheduled.ScheduledRideListCreateView,
            "/api/v1/scheduled-rides",
            p,
            {"origin": MONASTIR, "destination": SOUSSE, "scheduled_at": sched, "command_id": "idem-2"},
        )
        self.assertEqual(r_dup.status_code, 409)
        self.assertEqual(r_dup.data["error"], "DUPLICATE_SCHEDULED_RIDE")

    def test_05_wave_dispatch_prefers_nearest_eligible_drivers_with_privacy_before_accept(self):
        p_id = self._add_passenger(name="Amira Ben Salah", phone="+21698111222")
        near_d = self._add_driver(name="Proche", coords=NEAR_PICKUP_COORDS)
        far_d = self._add_driver(name="Loin", coords=FAR_PICKUP_COORDS, phone="+21699000003")
        offline_d = self._add_driver(name="HorsLigne", availability="HORS_SERVICE", phone="+21699000004")
        unapproved_d = self._add_driver(name="NonValide", application_status="PENDING_REVIEW", phone="+21699000005")
        suspended_d = self._add_driver(name="Suspendu", user_status="suspended", phone="+21699000006")
        deleted_d = self._add_driver(name="Supprime", user_status="deleted", phone="+21699000007")

        res = self._post(
            views_scheduled.ScheduledRideListCreateView,
            "/api/v1/scheduled-rides",
            _Actor(p_id, "passenger"),
            {"origin": MONASTIR, "destination": SOUSSE, "scheduled_at": self._future_iso(6)},
        )
        self.assertEqual(res.status_code, 201)
        rid = ObjectId(res.data["id"])

        offered_driver_ids = {o["driver_id"] for o in self.db.scheduled_ride_offers.find({"scheduled_ride_id": rid})}
        self.assertIn(near_d, offered_driver_ids)
        self.assertIn(far_d, offered_driver_ids)
        self.assertNotIn(offline_d, offered_driver_ids)
        self.assertNotIn(unapproved_d, offered_driver_ids)
        self.assertNotIn(suspended_d, offered_driver_ids)
        self.assertNotIn(deleted_d, offered_driver_ids)

        # Confidentialité pré-acceptation pour le chauffeur proche
        req_drv = self._get(views_scheduled.DriverScheduledRequestsView, "/api/v1/scheduled-rides/driver/requests", _Actor(near_d, "driver"))
        self.assertEqual(req_drv.status_code, 200)
        offer_ride = req_drv.data["offers"][0]["ride"]
        self.assertIsNone(offer_ride["passenger"]["phone"])
        self.assertEqual(offer_ride["passenger"]["display_name"], "Amira")  # prénom seul avant acceptation

    def test_06_driver_accept_confirms_withdraws_competing_and_notifies(self):
        p_id = self._add_passenger(name="Amira Ben Salah", phone="+21698111222")
        d1 = self._add_driver(name="Chauffeur 1", phone="+21699000011")
        d2 = self._add_driver(name="Chauffeur 2", phone="+21699000012", coords=FAR_PICKUP_COORDS)

        r = self._post(
            views_scheduled.ScheduledRideListCreateView,
            "/api/v1/scheduled-rides",
            _Actor(p_id, "passenger"),
            {"origin": MONASTIR, "destination": SOUSSE, "scheduled_at": self._future_iso(6)},
        )
        rid = ObjectId(r.data["id"])
        off1 = self.db.scheduled_ride_offers.find_one({"scheduled_ride_id": rid, "driver_id": d1})
        off2 = self.db.scheduled_ride_offers.find_one({"scheduled_ride_id": rid, "driver_id": d2})

        acc = self._post(
            views_scheduled.ScheduledOfferAcceptView,
            f"/api/v1/scheduled-rides/offers/{off1['_id']}/accept",
            _Actor(d1, "driver"),
            offer_id=str(off1["_id"]),
        )
        self.assertEqual(acc.status_code, 200, acc.data)
        self.assertEqual(acc.data["status"], "confirmed")
        self.assertEqual(acc.data["assignment_source"], "driver")
        self.assertEqual(acc.data["passenger"]["phone"], "+21698111222")  # contact révélé après confirmation

        off2_after = self.db.scheduled_ride_offers.find_one({"_id": off2["_id"]})
        self.assertEqual(off2_after["status"], "withdrawn")
        self.assertTrue(
            self.db.user_notifications.find_one({"user_id": p_id, "kind": "scheduled_ride_confirmed"})
        )

    def test_07_refuse_all_wave1_triggers_wave2_then_escalates_to_admin(self):
        p_id = self._add_passenger()
        # 6 chauffeurs éligibles -> WAVE_SIZE=5 en vague 1, 1 restant en vague 2
        d_ids = [
            self._add_driver(name=f"D{i}", phone=f"+2169910000{i}", coords=[10.826 + i * 0.002, 35.764])
            for i in range(6)
        ]
        r = self._post(
            views_scheduled.ScheduledRideListCreateView,
            "/api/v1/scheduled-rides",
            _Actor(p_id, "passenger"),
            {"origin": MONASTIR, "destination": SOUSSE, "scheduled_at": self._future_iso(5)},
        )
        rid = ObjectId(r.data["id"])
        wave1_offers = list(self.db.scheduled_ride_offers.find({"scheduled_ride_id": rid, "wave": 1}))
        self.assertEqual(len(wave1_offers), 5)

        for off in wave1_offers:
            ref = self._post(
                views_scheduled.ScheduledOfferRefuseView,
                f"/api/v1/scheduled-rides/offers/{off['_id']}/refuse",
                _Actor(off["driver_id"], "driver"),
                {"reason": "Indisponible"},
                offer_id=str(off["_id"]),
            )
            self.assertEqual(ref.status_code, 200)

        wave2_offers = list(self.db.scheduled_ride_offers.find({"scheduled_ride_id": rid, "wave": 2}))
        self.assertEqual(len(wave2_offers), 1)
        self.assertEqual(wave2_offers[0]["driver_id"], d_ids[5])

        # Refuser la vague 2 -> escalade admin
        ref2 = self._post(
            views_scheduled.ScheduledOfferRefuseView,
            f"/api/v1/scheduled-rides/offers/{wave2_offers[0]['_id']}/refuse",
            _Actor(wave2_offers[0]["driver_id"], "driver"),
            {},
            offer_id=str(wave2_offers[0]["_id"]),
        )
        self.assertEqual(ref2.status_code, 200)
        ride_after = self.db.scheduled_rides.find_one({"_id": rid})
        self.assertTrue(ride_after["needs_admin_intervention"])
        self.assertEqual(ride_after["status"], "pending")
        self.assertTrue(self.db.system_alerts.find_one({"kind": "scheduled_ride_unassigned"}))

    def test_08_concurrent_accept_race_only_one_winner(self):
        p_id = self._add_passenger()
        d1 = self._add_driver(name="D1", phone="+21699111111")
        d2 = self._add_driver(name="D2", phone="+21699111112")
        r = self._post(
            views_scheduled.ScheduledRideListCreateView,
            "/api/v1/scheduled-rides",
            _Actor(p_id, "passenger"),
            {"origin": MONASTIR, "destination": SOUSSE, "scheduled_at": self._future_iso(5)},
        )
        rid = ObjectId(r.data["id"])
        off1 = str(self.db.scheduled_ride_offers.find_one({"scheduled_ride_id": rid, "driver_id": d1})["_id"])
        off2 = str(self.db.scheduled_ride_offers.find_one({"scheduled_ride_id": rid, "driver_id": d2})["_id"])

        barrier = threading.Barrier(2)
        results = []
        errors = []
        lock = threading.Lock()

        def worker(oid, did):
            barrier.wait()
            try:
                claimed = scheduled_ride_service.accept_scheduled_offer(oid, str(did))
                with lock:
                    results.append(claimed)
            except OfferExpired as exc:
                with lock:
                    errors.append(exc)

        t1 = threading.Thread(target=worker, args=(off1, d1))
        t2 = threading.Thread(target=worker, args=(off2, d2))
        t1.start()
        t2.start()
        t1.join(timeout=5)
        t2.join(timeout=5)

        self.assertEqual(len(results), 1)
        self.assertEqual(len(errors), 1)
        saved = self.db.scheduled_rides.find_one({"_id": rid})
        self.assertEqual(saved["status"], "confirmed")
        self.assertIn(saved["driver_id"], (d1, d2))

    def test_09_driver_schedule_conflict_window_enforced(self):
        p1 = self._add_passenger(phone="+21698111101")
        p2 = self._add_passenger(phone="+21698111102")
        p3 = self._add_passenger(phone="+21698111103")
        d_id = self._add_driver()

        t_base = datetime.now(timezone.utc) + timedelta(hours=5)
        r1 = scheduled_ride_service.create_and_dispatch_scheduled_ride(str(p1), MONASTIR, SOUSSE, t_base)
        r2 = scheduled_ride_service.create_and_dispatch_scheduled_ride(
            str(p2), MONASTIR, SOUSSE, t_base + timedelta(minutes=30)
        )
        r3 = scheduled_ride_service.create_and_dispatch_scheduled_ride(
            str(p3), MONASTIR, SOUSSE, t_base + timedelta(minutes=90)
        )
        o1 = self.db.scheduled_ride_offers.find_one({"scheduled_ride_id": r1["_id"], "driver_id": d_id})
        o2 = self.db.scheduled_ride_offers.find_one({"scheduled_ride_id": r2["_id"], "driver_id": d_id})
        o3 = self.db.scheduled_ride_offers.find_one({"scheduled_ride_id": r3["_id"], "driver_id": d_id})

        scheduled_ride_service.accept_scheduled_offer(str(o1["_id"]), str(d_id))

        # +30 min -> conflit horaire
        with self.assertRaises(DriverScheduleConflict):
            scheduled_ride_service.accept_scheduled_offer(str(o2["_id"]), str(d_id))

        # +90 min -> hors fenêtre 60 min -> acceptation autorisée
        confirmed_r3 = scheduled_ride_service.accept_scheduled_offer(str(o3["_id"]), str(d_id))
        self.assertEqual(confirmed_r3["status"], "confirmed")

        # Et le dispatch futur exclut désormais d_id autour de t_base
        p4 = self._add_passenger(phone="+21698111104")
        r4 = scheduled_ride_service.create_and_dispatch_scheduled_ride(
            str(p4), MONASTIR, SOUSSE, t_base + timedelta(minutes=10)
        )
        self.assertIsNone(self.db.scheduled_ride_offers.find_one({"scheduled_ride_id": r4["_id"], "driver_id": d_id}))

    def test_10_passenger_cancel_withdraws_offers_and_notifies_driver(self):
        p_id = self._add_passenger()
        d_id = self._add_driver()
        r = self._post(
            views_scheduled.ScheduledRideListCreateView,
            "/api/v1/scheduled-rides",
            _Actor(p_id, "passenger"),
            {"origin": MONASTIR, "destination": SOUSSE, "scheduled_at": self._future_iso(4)},
        )
        rid = r.data["id"]
        off = self.db.scheduled_ride_offers.find_one({"scheduled_ride_id": ObjectId(rid)})
        self._post(
            views_scheduled.ScheduledOfferAcceptView,
            f"/api/v1/scheduled-rides/offers/{off['_id']}/accept",
            _Actor(d_id, "driver"),
            offer_id=str(off["_id"]),
        )
        canc = self._post(
            views_scheduled.ScheduledRideCancelView,
            f"/api/v1/scheduled-rides/{rid}/cancel",
            _Actor(p_id, "passenger"),
            {"reason": "Changement de programme"},
            ride_id=rid,
        )
        self.assertEqual(canc.status_code, 200)
        self.assertEqual(canc.data["status"], "cancelled")
        self.assertEqual(canc.data["cancelled_by"], "passenger")
        self.assertTrue(
            self.db.user_notifications.find_one({"user_id": d_id, "kind": "scheduled_ride_cancelled"})
        )

    def test_11_driver_cancel_notifies_passenger_and_admin(self):
        p_id = self._add_passenger()
        d_id = self._add_driver()
        r = scheduled_ride_service.create_and_dispatch_scheduled_ride(
            str(p_id), MONASTIR, SOUSSE, datetime.now(timezone.utc) + timedelta(hours=4)
        )
        off = self.db.scheduled_ride_offers.find_one({"scheduled_ride_id": r["_id"]})
        scheduled_ride_service.accept_scheduled_offer(str(off["_id"]), str(d_id))

        canc = self._post(
            views_scheduled.ScheduledRideCancelView,
            f"/api/v1/scheduled-rides/{r['_id']}/cancel",
            _Actor(d_id, "driver"),
            {"reason": "Panne véhicule"},
            ride_id=str(r["_id"]),
        )
        self.assertEqual(canc.status_code, 200)
        self.assertEqual(canc.data["status"], "cancelled")
        self.assertTrue(self.db.user_notifications.find_one({"user_id": p_id, "kind": "scheduled_ride_cancelled"}))
        self.assertTrue(self.db.system_alerts.find_one({"kind": "scheduled_ride_driver_cancelled"}))

    def test_12_driver_completes_confirmed_ride_and_rejects_invalid_transition(self):
        p_id = self._add_passenger()
        d_id = self._add_driver()
        r = scheduled_ride_service.create_and_dispatch_scheduled_ride(
            str(p_id), MONASTIR, SOUSSE, datetime.now(timezone.utc) + timedelta(hours=3)
        )
        # Encore pending -> complete impossible (409)
        self.db.scheduled_rides.update_one({"_id": r["_id"]}, {"$set": {"driver_id": d_id}})
        bad = self._post(
            views_scheduled.ScheduledRideCompleteView,
            f"/api/v1/scheduled-rides/{r['_id']}/complete",
            _Actor(d_id, "driver"),
            ride_id=str(r["_id"]),
        )
        self.assertEqual(bad.status_code, 409)

        # Confirmation puis clôture réussie
        self.db.scheduled_rides.update_one({"_id": r["_id"]}, {"$set": {"driver_id": None}})
        off = self.db.scheduled_ride_offers.find_one({"scheduled_ride_id": r["_id"]})
        scheduled_ride_service.accept_scheduled_offer(str(off["_id"]), str(d_id))
        done = self._post(
            views_scheduled.ScheduledRideCompleteView,
            f"/api/v1/scheduled-rides/{r['_id']}/complete",
            _Actor(d_id, "driver"),
            ride_id=str(r["_id"]),
        )
        self.assertEqual(done.status_code, 200)
        self.assertEqual(done.data["status"], "completed")
        self.assertTrue(self.db.user_notifications.find_one({"user_id": p_id, "kind": "scheduled_ride_completed"}))

    def test_13_no_driver_escalates_and_admin_assigns_explicitly(self):
        p_id = self._add_passenger()
        r = scheduled_ride_service.create_and_dispatch_scheduled_ride(
            str(p_id), MONASTIR, SOUSSE, datetime.now(timezone.utc) + timedelta(hours=4)
        )
        self.assertEqual(r["status"], "pending")
        self.assertTrue(r["needs_admin_intervention"])
        self.assertTrue(self.db.system_alerts.find_one({"kind": "scheduled_ride_unassigned"}))
        self.assertTrue(self.db.user_notifications.find_one({"user_id": p_id, "kind": "scheduled_ride_no_driver"}))

        # Plus tard un chauffeur habilité devient éligible et l'admin l'affecte via l'API admin
        d_id = self._add_driver(availability="HORS_SERVICE")
        with mock.patch.object(admin_permissions, "get_admin_session", return_value={"email": "admin@koursa.tn", "profile": "Complet"}):
            req_list = self.factory.get("/api/v1/admin/scheduled-rides?needs_admin=true", HTTP_X_ADMIN_TOKEN="adm-tok")
            res_list = AdminScheduledRidesView.as_view()(req_list)
            self.assertEqual(res_list.status_code, 200)
            self.assertEqual(len(res_list.data["scheduled_rides"]), 1)

            req_assign = self.factory.post(
                f"/api/v1/admin/scheduled-rides/{r['_id']}/assign",
                {"driver_id": str(d_id)},
                format="json",
                HTTP_X_ADMIN_TOKEN="adm-tok",
            )
            res_assign = AdminScheduledRideAssignView.as_view()(req_assign, ride_id=str(r["_id"]))
            self.assertEqual(res_assign.status_code, 200, res_assign.data)
            self.assertEqual(res_assign.data["status"], "assigned")
            self.assertEqual(res_assign.data["assignment_source"], "admin")
            self.assertTrue(self.db.user_notifications.find_one({"user_id": d_id, "kind": "scheduled_ride_assigned"}))

    def test_14_dispatch_cycle_expires_stale_offers_and_pending_rides(self):
        p_id = self._add_passenger()
        # 6 chauffeurs pour vague 1 (5) + vague 2 (1)
        for i in range(6):
            self._add_driver(phone=f"+2169920000{i}", coords=[10.826 + i * 0.002, 35.764])

        t0 = datetime.now(timezone.utc)
        sched_dt = t0 + timedelta(hours=3)
        r = scheduled_ride_service.create_and_dispatch_scheduled_ride(str(p_id), MONASTIR, SOUSSE, sched_dt, now=t0)
        # Simuler des chauffeurs toujours actifs en ligne à T+19 min (avant expiration vague 1 à +20 min)
        self.db.driver_profiles.update_many(
            {},
            {"$set": {"last_location.captured_at": t0 + timedelta(minutes=19)}},
        )
        # Avancer de 20 min -> les offres vague 1 (TTL 15 min) expirent et la vague 2 est envoyée
        stats1 = dispatch_service.run_cycle(now=t0 + timedelta(minutes=20))
        self.assertEqual(stats1["scheduled_offers_expired"], 5)
        self.assertEqual(self.db.scheduled_ride_offers.count_documents({"scheduled_ride_id": r["_id"], "wave": 2}), 1)

        # Avancer au-delà de expires_at -> la réservation passe en expired
        stats2 = dispatch_service.run_cycle(now=t0 + timedelta(hours=3, minutes=5))
        self.assertEqual(stats2["scheduled_rides_expired"], 1)
        expired_doc = self.db.scheduled_rides.find_one({"_id": r["_id"]})
        self.assertEqual(expired_doc["status"], "expired")
        self.assertTrue(self.db.user_notifications.find_one({"user_id": p_id, "kind": "scheduled_ride_expired"}))

    def test_15_reminder_30_minutes_before_ride_is_deduplicated(self):
        p_id = self._add_passenger()
        d_id = self._add_driver()
        t0 = datetime.now(timezone.utc)
        sched_dt = t0 + timedelta(hours=2)
        r = scheduled_ride_service.create_and_dispatch_scheduled_ride(str(p_id), MONASTIR, SOUSSE, sched_dt, now=t0)
        off = self.db.scheduled_ride_offers.find_one({"scheduled_ride_id": r["_id"]})
        scheduled_ride_service.accept_scheduled_offer(str(off["_id"]), str(d_id), now=t0 + timedelta(minutes=2))

        # Cycle à T-20 min -> envoie 1 rappel passager + 1 rappel chauffeur
        st1 = dispatch_service.run_cycle(now=sched_dt - timedelta(minutes=20))
        self.assertEqual(st1["scheduled_reminders_sent"], 1)
        # Relancer le cycle à T-10 min -> 0 doublon envoyé
        st2 = dispatch_service.run_cycle(now=sched_dt - timedelta(minutes=10))
        self.assertEqual(st2["scheduled_reminders_sent"], 0)
        self.assertEqual(
            self.db.user_notifications.count_documents({"user_id": p_id, "kind": "scheduled_ride_reminder"}), 1
        )
        self.assertEqual(
            self.db.user_notifications.count_documents({"user_id": d_id, "kind": "scheduled_ride_reminder"}), 1
        )

    def test_16_strict_permissions_across_roles_and_owners(self):
        p1 = self._add_passenger(phone="+21698300001")
        p2 = self._add_passenger(phone="+21698300002")
        d1 = self._add_driver(phone="+21699300001")
        d_unapproved = self._add_driver(phone="+21699300002", application_status="PENDING_REVIEW")

        # Anonyme -> 401/403
        res_anon = self._get(views_scheduled.ScheduledRideListCreateView, "/api/v1/scheduled-rides", None)
        self.assertIn(res_anon.status_code, (401, 403))

        r = scheduled_ride_service.create_and_dispatch_scheduled_ride(
            str(p1), MONASTIR, SOUSSE, datetime.now(timezone.utc) + timedelta(hours=4)
        )
        rid = str(r["_id"])

        # p2 ne peut ni lire ni annuler la réservation de p1
        self.assertEqual(
            self._get(views_scheduled.ScheduledRideDetailView, f"/api/v1/scheduled-rides/{rid}", _Actor(p2, "passenger"), ride_id=rid).status_code,
            403,
        )
        self.assertEqual(
            self._post(views_scheduled.ScheduledRideCancelView, f"/api/v1/scheduled-rides/{rid}/cancel", _Actor(p2, "passenger"), ride_id=rid).status_code,
            403,
        )
        # Chauffeur non validé refusé par IsApprovedDriver
        self.assertEqual(
            self._get(views_scheduled.DriverScheduledRequestsView, "/api/v1/scheduled-rides/driver/requests", _Actor(d_unapproved, "driver")).status_code,
            403,
        )
        # Passager ne peut pas consulter l'endpoint chauffeur
        self.assertEqual(
            self._get(views_scheduled.DriverScheduledRequestsView, "/api/v1/scheduled-rides/driver/requests", _Actor(p1, "passenger")).status_code,
            403,
        )
        # Chauffeur sans offre ne peut pas lire la réservation d'autrui
        d_other = self._add_driver(phone="+21699300009")
        self.assertEqual(
            self._get(views_scheduled.ScheduledRideDetailView, f"/api/v1/scheduled-rides/{rid}", _Actor(d_other, "driver"), ride_id=rid).status_code,
            403,
        )
        # Chauffeur d1 qui a reçu l'offre peut la lire
        self.assertEqual(
            self._get(views_scheduled.ScheduledRideDetailView, f"/api/v1/scheduled-rides/{rid}", _Actor(d1, "driver"), ride_id=rid).status_code,
            200,
        )

    def test_17_passenger_history_filters_and_driver_bundle(self):
        p_id = self._add_passenger()
        d_id = self._add_driver()
        t_base = datetime.now(timezone.utc) + timedelta(hours=4)

        r_pend = scheduled_ride_service.create_and_dispatch_scheduled_ride(str(p_id), MONASTIR, SOUSSE, t_base)
        r_conf = scheduled_ride_service.create_and_dispatch_scheduled_ride(str(p_id), MONASTIR, SOUSSE, t_base + timedelta(hours=2))
        off_conf = self.db.scheduled_ride_offers.find_one({"scheduled_ride_id": r_conf["_id"], "driver_id": d_id})
        scheduled_ride_service.accept_scheduled_offer(str(off_conf["_id"]), str(d_id))

        p_actor = _Actor(p_id, "passenger")
        res_all = self._get(views_scheduled.ScheduledRideListCreateView, "/api/v1/scheduled-rides", p_actor)
        res_conf = self._get(views_scheduled.ScheduledRideListCreateView, "/api/v1/scheduled-rides", p_actor, "?status=confirmed")
        res_pend = self._get(views_scheduled.ScheduledRideListCreateView, "/api/v1/scheduled-rides", p_actor, "?status=pending")
        self.assertEqual(len(res_all.data), 2)
        self.assertEqual([x["id"] for x in res_conf.data], [str(r_conf["_id"])])
        self.assertEqual([x["id"] for x in res_pend.data], [str(r_pend["_id"])])

        drv_bundle = self._get(views_scheduled.DriverScheduledRequestsView, "/api/v1/scheduled-rides/driver/requests", _Actor(d_id, "driver"))
        self.assertEqual(drv_bundle.status_code, 200)
        self.assertEqual(len(drv_bundle.data["offers"]), 1)
        self.assertEqual(len(drv_bundle.data["upcoming"]), 1)
        self.assertEqual(drv_bundle.data["history"], [])

    def test_18_full_coexistence_with_immediate_rides(self):
        p_id = self._add_passenger()
        d_id = self._add_driver()
        # 1. Créer et confirmer une réservation programmée
        sr = scheduled_ride_service.create_and_dispatch_scheduled_ride(
            str(p_id), MONASTIR, SOUSSE, datetime.now(timezone.utc) + timedelta(hours=5)
        )
        off = self.db.scheduled_ride_offers.find_one({"scheduled_ride_id": sr["_id"], "driver_id": d_id})
        scheduled_ride_service.accept_scheduled_offer(str(off["_id"]), str(d_id))

        # 2. Le même passager peut immédiatement commander une course immédiate
        imm = self._post(
            views_rides.RideListCreateView,
            "/api/v1/rides",
            _Actor(p_id, "passenger"),
            {"origin": MONASTIR, "destination": SOUSSE, "command_id": "imm-coexist-1"},
        )
        self.assertEqual(imm.status_code, 201, imm.data)
        self.assertIn(imm.data["status"], ("DEMANDEE", "RECHERCHE"))

        # 3. Et le même chauffeur reçoit & accepte la course immédiate sans interférence
        dispatch_service.run_cycle()
        imm_offer = self.db.offers.find_one({"ride_id": ObjectId(imm.data["id"]), "driver_id": d_id})
        self.assertIsNotNone(imm_offer)
        acc_imm = self._post(
            views_offers.OfferAcceptView,
            f"/api/v1/offers/{imm_offer['_id']}/accept",
            _Actor(d_id, "driver"),
            {"command_id": "imm-acc-1"},
            offer_id=str(imm_offer["_id"]),
        )
        self.assertEqual(acc_imm.status_code, 200, acc_imm.data)
        self.assertEqual(acc_imm.data["ride"]["status"], "ATTRIBUEE")
        # La réservation programmée reste intacte
        self.assertEqual(self.db.scheduled_rides.find_one({"_id": sr["_id"]})["status"], "confirmed")

    def test_19_multiday_ride_does_not_expire_after_2h_and_recovers_late_driver(self):
        p_id = self._add_passenger()
        t0 = datetime.now(timezone.utc)
        sched_dt = t0 + timedelta(hours=24)

        r = scheduled_ride_service.create_and_dispatch_scheduled_ride(
            str(p_id), MONASTIR, SOUSSE, sched_dt, now=t0
        )
        self.assertEqual(r["status"], "pending")
        self.assertTrue(r["needs_admin_intervention"])

        # Après 3h, la course multi-jours ne doit PAS expirer (expires_at = J+24h - 10 min)
        st_3h = dispatch_service.run_cycle(now=t0 + timedelta(hours=3))
        self.assertEqual(st_3h["scheduled_rides_expired"], 0)
        self.assertEqual(self.db.scheduled_rides.find_one({"_id": r["_id"]})["status"], "pending")

        # Un chauffeur devient éligible & disponible plus tard → rattrapage automatique par le cycle
        late_drv = self._add_driver(name="Chauffeur Tardif", phone="+21699888777")
        self.db.driver_profiles.update_one(
            {"user_id": late_drv},
            {"$set": {"last_location.captured_at": t0 + timedelta(hours=3, minutes=1)}},
        )
        st_rec = dispatch_service.run_cycle(now=t0 + timedelta(hours=3, minutes=2))
        self.assertEqual(st_rec["scheduled_recovery_offers"], 1)
        self.assertEqual(
            self.db.scheduled_ride_offers.count_documents({"scheduled_ride_id": r["_id"], "driver_id": late_drv}),
            1,
        )

    def test_20_invalid_passengers_and_bad_limit_handled_cleanly(self):
        p = _Actor(self._add_passenger(), "passenger")
        for bad_pax in (0, 5, "abc"):
            res = self._post(
                views_scheduled.ScheduledRideListCreateView,
                "/api/v1/scheduled-rides",
                p,
                {
                    "origin": MONASTIR,
                    "destination": SOUSSE,
                    "scheduled_at": self._future_iso(4),
                    "passengers_count": bad_pax,
                },
            )
            self.assertEqual(res.status_code, 422, res.data)
            self.assertEqual(res.data["error"], "INVALID_SCHEDULED_PAYLOAD")

        res_list = self._get(
            views_scheduled.ScheduledRideListCreateView,
            "/api/v1/scheduled-rides",
            p,
            "?limit=notanint",
        )
        self.assertEqual(res_list.status_code, 200)
