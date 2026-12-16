"""Répartition géographique, réservation atomique, idempotence, dérive d'horloge (NVplan A9)."""
from datetime import datetime, timedelta, timezone
from unittest import mock

import mongomock
from bson import ObjectId
from django.test import SimpleTestCase
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.rides.views_offers import OfferAcceptView
from domain.exceptions import CommandConflict, StaleLocationFix
from domain.services import dispatch_service, idempotency, offer_service, ride_service
from domain.services.location_service import parse_driver_fix
from persistence.repositories import accounts_repo, offers_repo, rides_repo

NOW = datetime.now(timezone.utc).replace(microsecond=0)
ORIGIN = [10.826, 35.778]          # Monastir (lon, lat)
NEAR = [10.8265, 35.7785]          # ~70 m
MID = [10.835, 35.7785]            # ~1 km
FAR = [10.90, 35.80]               # > 3 km


class _DbPatched(SimpleTestCase):
    """Remplace get_db dans tous les modules concernés par une base mongomock commune."""

    def setUp(self):
        self.db = mongomock.MongoClient().taxim_dispatch_test
        from apps.rides import serializers, views_offers
        for module in (dispatch_service, offers_repo, rides_repo, idempotency, accounts_repo, views_offers, serializers, ride_service, offer_service):
            patcher = mock.patch.object(module, "get_db", return_value=self.db)
            patcher.start()
            self.addCleanup(patcher.stop)

    def add_driver(self, coords, *, captured_ago_s=5, availability="DISPONIBLE", enabled=True):
        uid = ObjectId()
        self.db.users.insert_one({"_id": uid, "role": "driver", "phone": f"+216{uid}", "status": "active"})
        self.db.driver_profiles.insert_one({
            "user_id": uid,
            "availability": availability,
            "enabled": enabled,
            "last_location": {
                "type": "Point", "coordinates": coords,
                "captured_at": datetime.now(timezone.utc) - timedelta(seconds=captured_ago_s),
            },
        })
        return uid

    def create_ride(self):
        passenger = ObjectId()
        ride = ride_service.create_and_dispatch_ride(
            str(passenger),
            {"coordinates": ORIGIN, "label": "Départ", "source": "gps", "accuracy_m": 12},
            {"coordinates": FAR, "label": "Arrivée"},
        )
        return ride


class DispatchTests(_DbPatched):
    def test_offer_goes_to_nearest_eligible_driver_only(self):
        far = self.add_driver(FAR)
        near = self.add_driver(NEAR)
        self.add_driver(MID)
        ride = self.create_ride()
        offers = list(self.db.offers.find({"ride_id": ride["_id"]}))
        self.assertEqual(len(offers), 1)
        self.assertEqual(offers[0]["driver_id"], near)
        self.assertNotEqual(offers[0]["driver_id"], far)

    def test_unavailable_disabled_and_stale_drivers_are_skipped(self):
        self.add_driver(NEAR, availability="HORS_LIGNE")
        self.add_driver(NEAR, enabled=False)
        self.add_driver(NEAR, captured_ago_s=300)
        ride = self.create_ride()
        self.assertEqual(self.db.offers.count_documents({"ride_id": ride["_id"]}), 0)

    def test_no_driver_means_no_offer_and_no_error(self):
        ride = self.create_ride()
        self.assertEqual(self.db.offers.count_documents({"ride_id": ride["_id"]}), 0)

    def test_expired_offer_passes_to_next_driver(self):
        first = self.add_driver(NEAR)
        second = self.add_driver(MID)
        ride = self.create_ride()
        offer = self.db.offers.find_one({"ride_id": ride["_id"]})
        self.assertEqual(offer["driver_id"], first)
        later = offer["expires_at"].replace(tzinfo=timezone.utc) + timedelta(seconds=1)
        dispatch_service.expire_due_offers(later)
        second_offer = self.db.offers.find_one({"ride_id": ride["_id"], "status": "EN_ATTENTE"})
        self.assertIsNotNone(second_offer)
        self.assertEqual(second_offer["driver_id"], second)

    def test_expired_search_is_closed_by_scheduler(self):
        self.create_ride()
        later = NOW + timedelta(seconds=10_000)
        counters = dispatch_service.run_cycle(later)
        self.assertEqual(counters["searches_expired"], 1)
        self.assertEqual(self.db.rides.find_one({})["status"], "EXPIREE")


class AcceptAndIdempotencyTests(_DbPatched):
    def _accept(self, driver_id, offer_id, command_id=None):
        req = APIRequestFactory().post(f"/api/v1/offers/{offer_id}/accept",
                                       {"command_id": command_id} if command_id else {}, format="json")

        class _U:
            is_authenticated = True
            role = "driver"
            id = str(driver_id)
        force_authenticate(req, user=_U())
        return OfferAcceptView.as_view()(req, offer_id=str(offer_id))

    def test_only_one_of_two_accepts_succeeds(self):
        d1 = self.add_driver(NEAR)
        d2 = self.add_driver(NEAR)
        ride = rides_repo.create_ride(str(ObjectId()), {"coordinates": ORIGIN}, {"coordinates": FAR})
        o1 = offers_repo.create_offer(str(ride["_id"]), str(d1), 1)
        o2 = offers_repo.create_offer(str(ride["_id"]), str(d2), 1)
        r1 = self._accept(d1, o1["_id"])
        r2 = self._accept(d2, o2["_id"])
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r2.status_code, 409)
        stored = self.db.rides.find_one({"_id": ride["_id"]})
        self.assertEqual(stored["driver_id"], d1)
        self.assertEqual(stored["status"], "ATTRIBUEE")

    def test_replayed_accept_returns_stored_result_without_second_effect(self):
        d1 = self.add_driver(NEAR)
        ride = rides_repo.create_ride(str(ObjectId()), {"coordinates": ORIGIN}, {"coordinates": FAR})
        o1 = offers_repo.create_offer(str(ride["_id"]), str(d1), 1)
        first = self._accept(d1, o1["_id"], command_id="cmd-accept-1")
        replay = self._accept(d1, o1["_id"], command_id="cmd-accept-1")
        self.assertEqual(first.status_code, 200)
        self.assertEqual(replay.status_code, 200)
        self.assertEqual(self.db.commands.count_documents({"command_id": "cmd-accept-1"}), 1)

    def test_same_command_id_for_another_action_is_a_conflict(self):
        actor = ObjectId()
        idempotency.run_idempotent(str(actor), "cmd-x", "ride.create", lambda: ({"ok": 1}, 201))
        with self.assertRaises(CommandConflict):
            idempotency.run_idempotent(str(actor), "cmd-x", "offer.accept", lambda: ({"ok": 2}, 200))

    def test_idempotent_action_runs_only_once(self):
        calls = []
        actor = str(ObjectId())

        def effect():
            calls.append(1)
            return {"done": True}, 200

        idempotency.run_idempotent(actor, "cmd-once", "ride.start", effect)
        idempotency.run_idempotent(actor, "cmd-once", "ride.start", effect)
        self.assertEqual(len(calls), 1)


class OffersActiveNoLazyCreationTests(_DbPatched):
    def test_active_offers_endpoint_never_creates_offers(self):
        driver = self.add_driver(NEAR)
        ride = rides_repo.create_ride(str(ObjectId()), {"coordinates": ORIGIN}, {"coordinates": FAR})
        self.db.offers.delete_many({})  # aucune offre existante
        from apps.rides.views_offers import OffersActiveView
        req = APIRequestFactory().get("/api/v1/offers/active")

        class _U:
            is_authenticated = True
            role = "driver"
            id = str(driver)
        force_authenticate(req, user=_U())
        resp = OffersActiveView.as_view()(req)
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(self.db.offers.count_documents({"ride_id": ride["_id"]}), 0)


class ClockSkewTests(SimpleTestCase):
    def test_device_clock_behind_is_corrected_with_client_sent_at(self):
        server_now = datetime(2026, 11, 18, 12, 0, 0, tzinfo=timezone.utc)
        device_now = server_now - timedelta(seconds=90)  # téléphone en retard de 90 s
        data = {
            "lon": 10.826, "lat": 35.778, "precision_m": 12,
            "captured_at": (device_now - timedelta(seconds=3)).isoformat(),
            "client_sent_at": device_now.isoformat(),
        }
        fix = parse_driver_fix(data, now=server_now)
        self.assertAlmostEqual(fix["clock_offset_s"], 90, delta=0.5)
        self.assertEqual(fix["captured_at"].replace(tzinfo=timezone.utc), server_now - timedelta(seconds=3))

    def test_correction_is_bounded(self):
        server_now = datetime(2026, 11, 18, 12, 0, 0, tzinfo=timezone.utc)
        device_now = server_now - timedelta(hours=3)
        data = {"lon": 10.826, "lat": 35.778, "precision_m": 12,
                "captured_at": device_now.isoformat(), "client_sent_at": device_now.isoformat()}
        with self.assertRaises(StaleLocationFix):
            parse_driver_fix(data, now=server_now)  # la correction est plafonnée à 10 min : reste obsolète
