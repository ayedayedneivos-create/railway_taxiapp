"""
Demande de course → offre au chauffeur → acceptation / refus → suivi GPS (mission « réservation, attribution, suivi »).

Tests d'API et d'intégration sur base mongomock : les vues sont appelées avec de vrais objets DRF. Ils ne remplacent
PAS un essai réel à deux téléphones (réseau, GPS, application mobile).
"""
from datetime import datetime, timedelta, timezone
from unittest import mock

import mongomock
from bson import ObjectId
from django.test import SimpleTestCase
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.rides import serializers, views_offers, views_rides
from domain.services import dispatch_service, idempotency, offer_service, ride_service
from persistence.repositories import accounts_repo, offers_repo, rides_repo

ORIGIN = [10.826, 35.778]   # Monastir (lon, lat)
NEAR = [10.8265, 35.7785]   # ~70 m
MID = [10.835, 35.7785]     # ~1 km
FAR = [10.90, 35.80]        # > 3 km du départ


class _Actor:
    is_authenticated = True

    def __init__(self, uid, role):
        self.id = str(uid)
        self.role = role


class _Base(SimpleTestCase):
    def setUp(self):
        self.db = mongomock.MongoClient().taxim_matching_test
        for module in (dispatch_service, offers_repo, rides_repo, idempotency, accounts_repo,
                       serializers, ride_service, offer_service, views_offers):
            patcher = mock.patch.object(module, "get_db", return_value=self.db)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.factory = APIRequestFactory()

    # ── fabrique ─────────────────────────────────────────────────────────────
    def add_passenger(self, name="Amira Ben Salah", picture="https://example.test/p.jpg"):
        uid = ObjectId()
        self.db.users.insert_one({"_id": uid, "role": "passenger", "display_name": name, "phone": "+21698000001",
                                  "picture_url": picture})
        return uid

    def add_driver(self, coords=NEAR, *, captured_ago_s=5, availability="DISPONIBLE", enabled=True,
                   application_status=None, name="Karim Trabelsi", vehicle=True):
        uid = ObjectId()
        self.db.users.insert_one({"_id": uid, "role": "driver", "phone": "+21699000002", "picture_url": "https://example.test/d.jpg"})
        profile = {
            "user_id": uid, "availability": availability, "enabled": enabled, "display_name": name,
            "last_location": {"type": "Point", "coordinates": coords, "precision_m": 8,
                              "captured_at": datetime.now(timezone.utc) - timedelta(seconds=captured_ago_s)},
        }
        if vehicle:
            profile.update({"vehicle_plate": "123 TUN 4567", "vehicle_model": "Peugeot 301",
                            "vehicle_info": {"brand": "Peugeot", "model": "301", "color": "Blanc", "plate": "123 TUN 4567"}})
        if application_status:
            profile["application_status"] = application_status
        self.db.driver_profiles.insert_one(profile)
        return uid

    def new_ride(self, passenger=None, **kw):
        passenger = passenger or self.add_passenger()
        ride = ride_service.create_and_dispatch_ride(
            str(passenger), {"coordinates": ORIGIN, "label": "Départ", "source": "gps", "accuracy_m": 10},
            {"coordinates": FAR, "label": "Arrivée"}, 5000, **kw)
        return ride

    # ── appels de vues ───────────────────────────────────────────────────────
    def call(self, view, uid, role, method="get", data=None, **url_kwargs):
        req = getattr(self.factory, method)("/x", data or {}, format="json")
        force_authenticate(req, user=_Actor(uid, role))
        return view.as_view()(req, **url_kwargs)

    def accept(self, driver, offer_id, command_id=None):
        data = {"command_id": command_id} if command_id else {}
        return self.call(views_offers.OfferAcceptView, driver, "driver", "post", data, offer_id=str(offer_id))

    def pending_offer(self, ride):
        return self.db.offers.find_one({"ride_id": ride["_id"], "status": "EN_ATTENTE"})

    def fix(self, coords=NEAR, *, precision=10, age_s=2, sequence=1):
        return {"lon": coords[0], "lat": coords[1], "precision_m": precision, "sequence": sequence,
                "captured_at": (datetime.now(timezone.utc) - timedelta(seconds=age_s)).isoformat()}


# ─────────────────────────────────────────────────────────────────────────────
class RideCreationTests(_Base):
    def test_request_creates_searching_ride_with_real_ids_and_coordinates(self):
        passenger = self.add_passenger()
        resp = self.call(views_rides.RideListCreateView, passenger, "passenger", "post", {
            "command_id": "cmd-1",
            "origin": {"label": "Rue A", "lon": ORIGIN[0], "lat": ORIGIN[1], "source": "gps", "accuracy_m": 9},
            "destination": {"label": "Gare", "lon": FAR[0], "lat": FAR[1]},
            "proposed_amount_millimes": 6500, "route_distance_m": 7400, "route_duration_s": 780,
        })
        self.assertEqual(resp.status_code, 201)
        self.assertEqual(resp.data["status"], "RECHERCHE")
        self.assertEqual(resp.data["passenger_id"], str(passenger))
        self.assertEqual(resp.data["origin"]["coordinates"], ORIGIN)
        self.assertEqual(resp.data["route_distance_m"], 7400)
        self.assertEqual(resp.data["route_duration_s"], 780)
        stored = self.db.rides.find_one({"_id": ObjectId(resp.data["id"])})
        self.assertIsNotNone(stored["created_at"])

    def test_invalid_route_metrics_are_dropped_not_invented(self):
        ride = self.new_ride(route_distance_m="abc", route_duration_s=-5)
        self.assertIsNone(ride["route_distance_m"])
        self.assertIsNone(ride["route_duration_s"])
        ride2 = rides_repo.create_ride(str(self.add_passenger()), {"coordinates": ORIGIN}, {"coordinates": FAR}, 5000,
                                       route_distance_m=True, route_duration_s=10**9)
        self.assertIsNone(ride2["route_distance_m"])
        self.assertIsNone(ride2["route_duration_s"])

    def test_missing_coordinates_are_refused(self):
        passenger = self.add_passenger()
        resp = self.call(views_rides.RideListCreateView, passenger, "passenger", "post", {
            "command_id": "cmd-2", "origin": {"label": "?"}, "destination": {"label": "Gare", "lon": FAR[0], "lat": FAR[1]}})
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(self.db.rides.count_documents({}), 0)

    def test_double_tap_with_two_command_ids_creates_one_ride(self):
        passenger = self.add_passenger()
        body = {"origin": {"label": "A", "lon": ORIGIN[0], "lat": ORIGIN[1]}, "destination": {"label": "B", "lon": FAR[0], "lat": FAR[1]}}
        first = self.call(views_rides.RideListCreateView, passenger, "passenger", "post", {**body, "command_id": "tap-1"})
        second = self.call(views_rides.RideListCreateView, passenger, "passenger", "post", {**body, "command_id": "tap-2"})
        self.assertEqual(first.status_code, 201)
        self.assertEqual(second.status_code, 409)
        self.assertEqual(self.db.rides.count_documents({}), 1)

    def test_network_retry_with_same_command_id_returns_same_ride(self):
        passenger = self.add_passenger()
        body = {"command_id": "retry-1", "origin": {"label": "A", "lon": ORIGIN[0], "lat": ORIGIN[1]},
                "destination": {"label": "B", "lon": FAR[0], "lat": FAR[1]}}
        first = self.call(views_rides.RideListCreateView, passenger, "passenger", "post", body)
        again = self.call(views_rides.RideListCreateView, passenger, "passenger", "post", body)
        self.assertEqual(first.data["id"], again.data["id"])
        self.assertEqual(self.db.rides.count_documents({}), 1)

    def test_driver_cannot_create_a_ride(self):
        driver = self.add_driver()
        resp = self.call(views_rides.RideListCreateView, driver, "driver", "post", {
            "origin": {"lon": ORIGIN[0], "lat": ORIGIN[1]}, "destination": {"lon": FAR[0], "lat": FAR[1]}})
        self.assertEqual(resp.status_code, 403)


# ─────────────────────────────────────────────────────────────────────────────
class DispatchEligibilityTests(_Base):
    def test_unapproved_driver_gets_no_offer(self):
        self.add_driver(NEAR, application_status="PENDING_REVIEW")
        ride = self.new_ride()
        self.assertEqual(self.db.offers.count_documents({"ride_id": ride["_id"]}), 0)

    def test_unapproved_driver_cannot_read_offers(self):
        driver = self.add_driver(NEAR, application_status="REJECTED")
        resp = self.call(views_offers.OffersActiveView, driver, "driver")
        self.assertEqual(resp.status_code, 403)

    def test_driver_beyond_radius_gets_no_offer(self):
        self.add_driver(FAR)
        ride = self.new_ride()
        self.assertEqual(self.db.offers.count_documents({"ride_id": ride["_id"]}), 0)

    def test_driver_already_on_a_ride_gets_no_second_offer(self):
        busy = self.add_driver(NEAR)
        first_ride = self.new_ride()
        offer = self.pending_offer(first_ride)
        self.assertEqual(self.accept(busy, offer["_id"]).status_code, 200)
        second = self.new_ride()
        self.assertEqual(self.db.offers.count_documents({"ride_id": second["_id"]}), 0)

    def test_dispatch_twice_never_duplicates_the_pending_offer(self):
        self.add_driver(NEAR)
        self.add_driver(MID)
        ride = self.new_ride()
        self.assertIsNone(dispatch_service.dispatch_next(str(ride["_id"])))
        self.assertEqual(self.db.offers.count_documents({"ride_id": ride["_id"], "status": "EN_ATTENTE"}), 1)

    def test_refusal_goes_to_next_driver_and_never_back_to_the_refuser(self):
        first = self.add_driver(NEAR)
        second = self.add_driver(MID)
        ride = self.new_ride()
        offer = self.pending_offer(ride)
        self.assertEqual(offer["driver_id"], first)
        resp = self.call(views_offers.OfferRefuseView, first, "driver", "post", {}, offer_id=str(offer["_id"]))
        self.assertEqual(resp.status_code, 200)
        nxt = self.pending_offer(ride)
        self.assertEqual(nxt["driver_id"], second)
        # La course reste en recherche pour le passager.
        self.assertEqual(self.db.rides.find_one({"_id": ride["_id"]})["status"], "RECHERCHE")
        self.call(views_offers.OfferRefuseView, second, "driver", "post", {}, offer_id=str(nxt["_id"]))
        self.assertIsNone(self.pending_offer(ride))  # plus personne : pas de retour vers le premier refuseur
        self.assertEqual(self.db.offers.count_documents({"ride_id": ride["_id"], "driver_id": first}), 1)

    def test_unavailable_stale_and_disabled_drivers_are_skipped(self):
        self.add_driver(NEAR, availability="HORS_LIGNE")
        self.add_driver(NEAR, enabled=False)
        self.add_driver(NEAR, captured_ago_s=300)
        ride = self.new_ride()
        self.assertEqual(self.db.offers.count_documents({"ride_id": ride["_id"]}), 0)

    def test_search_ends_expired_and_offer_is_withdrawn(self):
        driver = self.add_driver(NEAR)
        ride = self.new_ride()
        later = datetime.now(timezone.utc) + timedelta(seconds=10_000)
        dispatch_service.expire_due_searches(later)
        self.assertEqual(self.db.rides.find_one({"_id": ride["_id"]})["status"], "EXPIREE")
        self.assertEqual(self.db.offers.find_one({"ride_id": ride["_id"]})["status"], "RETIREE")
        resp = self.call(views_offers.OffersActiveView, driver, "driver")
        self.assertEqual(resp.status_code, 404)

    def test_opportunistic_cycle_is_throttled_and_moves_to_next_driver(self):
        first = self.add_driver(NEAR)
        second = self.add_driver(MID)
        ride = self.new_ride()
        offer = self.pending_offer(ride)
        self.assertEqual(offer["driver_id"], first)
        self.db.offers.update_one({"_id": offer["_id"]}, {"$set": {"expires_at": datetime.now(timezone.utc) - timedelta(seconds=1)}})
        self.assertIsNotNone(dispatch_service.run_cycle_if_due(min_interval_s=0))
        self.assertEqual(self.pending_offer(ride)["driver_id"], second)
        # deuxième passage immédiat avec le délai normal : ignoré
        dispatch_service._last_cycle_monotonic = 10 ** 12
        self.assertIsNone(dispatch_service.run_cycle_if_due())
        dispatch_service._last_cycle_monotonic = 0.0


# ─────────────────────────────────────────────────────────────────────────────
class OfferContentAndPrivacyTests(_Base):
    def test_offer_shows_request_details_without_passenger_phone(self):
        driver = self.add_driver(NEAR)
        passenger = self.add_passenger("Amira Ben Salah")
        ride = self.new_ride(passenger, route_distance_m=7400, route_duration_s=780)
        resp = self.call(views_offers.OffersActiveView, driver, "driver")
        self.assertEqual(resp.status_code, 200)
        data = resp.data
        self.assertEqual(data["ride_id"], str(ride["_id"]))
        self.assertEqual(data["passenger"], {"display_name": "Amira", "photo_url": "https://example.test/p.jpg"})
        self.assertNotIn("phone", data["ride"]["passenger"])
        self.assertNotIn("+216", str(data))
        self.assertEqual(data["origin"]["label"], "Départ")
        self.assertEqual(data["destination"]["label"], "Arrivée")
        self.assertEqual(data["amount_millimes"], 5000)
        self.assertEqual(data["ride_distance_m"], 7400)
        self.assertTrue(data["distance_is_approximate"])
        self.assertTrue(40 <= data["distance_to_pickup_m"] <= 120)
        self.assertTrue(0 < data["seconds_remaining"] <= 15)
        self.assertIsNotNone(data["requested_at"])

    def test_ride_distance_absent_when_passenger_app_did_not_send_it(self):
        driver = self.add_driver(NEAR)
        self.new_ride()
        data = self.call(views_offers.OffersActiveView, driver, "driver").data
        self.assertIsNone(data["ride_distance_m"])
        self.assertIsNone(data["ride_duration_s"])

    def test_offer_of_another_driver_is_not_visible_or_acceptable(self):
        first = self.add_driver(NEAR)
        other = self.add_driver(MID)
        ride = self.new_ride()
        offer = self.pending_offer(ride)
        self.assertEqual(offer["driver_id"], first)
        self.assertEqual(self.call(views_offers.OffersActiveView, other, "driver").status_code, 404)
        self.assertEqual(self.accept(other, offer["_id"]).status_code, 403)

    def test_no_invented_identity_when_profile_is_empty(self):
        passenger = ObjectId()
        self.db.users.insert_one({"_id": passenger, "role": "passenger"})
        driver = ObjectId()
        self.db.users.insert_one({"_id": driver, "role": "driver"})
        self.db.driver_profiles.insert_one({"user_id": driver, "availability": "DISPONIBLE", "enabled": True})
        ride_id = self.db.rides.insert_one({"passenger_id": passenger, "driver_id": driver, "status": "ATTRIBUEE",
                                            "origin": {"coordinates": ORIGIN, "label": "A"},
                                            "destination": {"coordinates": FAR, "label": "B"}}).inserted_id
        data = serializers.serialize_ride(self.db.rides.find_one({"_id": ride_id}))
        self.assertIsNone(data["passenger"]["display_name"])
        self.assertIsNone(data["passenger"]["phone"])
        self.assertIsNone(data["driver"]["display_name"])
        self.assertIsNone(data["driver"]["vehicle_plate"])
        self.assertIsNone(data["driver"]["vehicle_model"])
        self.assertIsNone(data["driver"]["rating_avg"])
        self.assertIsNone(data["driver"]["current_location"])
        text = str(data)
        for fake in ("Hatem", "Inès", "123 TU 4567", "Peugeot 301 Jaune", "+216 98 123 456", "+216 99 000 001"):
            self.assertNotIn(fake, text)

    def test_contact_and_vehicle_are_shared_only_after_acceptance(self):
        driver = self.add_driver(NEAR)
        passenger = self.add_passenger()
        ride = self.new_ride(passenger)
        searching = self.call(views_rides.RideDetailView, passenger, "passenger", ride_id=str(ride["_id"])).data
        self.assertIsNone(searching["driver"])
        self.assertIsNone(searching["passenger"]["phone"])  # aucun téléphone n'est échangé avant l'acceptation
        offer = self.pending_offer(ride)
        resp = self.accept(driver, offer["_id"])
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data["ride"]["status"], "ATTRIBUEE")
        data = self.call(views_rides.RideDetailView, passenger, "passenger", ride_id=str(ride["_id"])).data
        self.assertEqual(data["driver"]["display_name"], "Karim Trabelsi")
        self.assertEqual(data["driver"]["vehicle_brand"], "Peugeot")
        self.assertEqual(data["driver"]["vehicle_color"], "Blanc")
        self.assertEqual(data["driver"]["vehicle_plate"], "123 TUN 4567")
        self.assertEqual(data["driver"]["phone"], "+21699000002")
        self.assertEqual(data["driver"]["photo_url"], "https://example.test/d.jpg")

    def test_a_third_party_cannot_read_the_ride(self):
        driver = self.add_driver(NEAR)
        ride = self.new_ride()
        self.accept(driver, self.pending_offer(ride)["_id"])
        stranger = self.add_passenger("Autre")
        self.assertEqual(self.call(views_rides.RideDetailView, stranger, "passenger", ride_id=str(ride["_id"])).status_code, 403)
        outsider = self.add_driver(MID)
        self.assertEqual(self.call(views_rides.RideDetailView, outsider, "driver", ride_id=str(ride["_id"])).status_code, 403)

    def test_driver_rating_is_the_real_average(self):
        driver = self.add_driver(NEAR)
        for rating in (5, 4):
            self.db.rides.insert_one({"driver_id": driver, "passenger_id": ObjectId(), "status": "TERMINEE", "rating": rating})
        ride_id = self.db.rides.insert_one({"passenger_id": ObjectId(), "driver_id": driver, "status": "ATTRIBUEE",
                                            "origin": {"coordinates": ORIGIN}, "destination": {"coordinates": FAR}}).inserted_id
        data = serializers.serialize_ride(self.db.rides.find_one({"_id": ride_id}))
        self.assertEqual(data["driver"]["rating_avg"], 4.5)
        self.assertEqual(data["driver"]["rating_count"], 2)


# ─────────────────────────────────────────────────────────────────────────────
class AcceptanceTests(_Base):
    def test_accept_assigns_driver_atomically_and_returns_the_ride(self):
        driver = self.add_driver(NEAR)
        ride = self.new_ride()
        offer = self.pending_offer(ride)
        resp = self.accept(driver, offer["_id"])
        self.assertEqual(resp.status_code, 200)
        stored = self.db.rides.find_one({"_id": ride["_id"]})
        self.assertEqual(stored["status"], "ATTRIBUEE")
        self.assertEqual(stored["driver_id"], driver)
        self.assertIsNotNone(stored["assigned_at"])
        self.assertEqual(self.db.offers.find_one({"_id": offer["_id"]})["status"], "ACCEPTEE")
        self.assertEqual(resp.data["ride_id"], str(ride["_id"]))

    def test_simultaneous_accepts_only_the_first_wins(self):
        d1, d2 = self.add_driver(NEAR), self.add_driver(NEAR)
        ride = self.new_ride()
        # Cas limite forcé : deux offres EN_ATTENTE sur la même course (le moteur n'en crée normalement qu'une).
        self.db.offers.delete_many({})
        o1 = offers_repo.create_offer(str(ride["_id"]), str(d1), 1)
        o2 = offers_repo.create_offer(str(ride["_id"]), str(d2), 1)
        r1, r2 = self.accept(d1, o1["_id"]), self.accept(d2, o2["_id"])
        self.assertEqual((r1.status_code, r2.status_code), (200, 409))
        self.assertEqual(r2.data["error"], "OFFER_EXPIRED")
        self.assertEqual(self.db.rides.find_one({"_id": ride["_id"]})["driver_id"], d1)

    def test_accept_after_offer_expiry_is_refused(self):
        driver = self.add_driver(NEAR)
        ride = self.new_ride()
        offer = self.pending_offer(ride)
        self.db.offers.update_one({"_id": offer["_id"]}, {"$set": {"expires_at": datetime.now(timezone.utc) - timedelta(seconds=3)}})
        resp = self.accept(driver, offer["_id"])
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(self.db.rides.find_one({"_id": ride["_id"]})["status"], "RECHERCHE")

    def test_accept_after_passenger_cancelled_is_refused(self):
        driver = self.add_driver(NEAR)
        passenger = self.add_passenger()
        ride = self.new_ride(passenger)
        offer = self.pending_offer(ride)
        cancel = self.call(views_rides.RideCancelView, passenger, "passenger", "post", {}, ride_id=str(ride["_id"]))
        self.assertEqual(cancel.status_code, 200)
        self.assertEqual(self.accept(driver, offer["_id"]).status_code, 409)
        self.assertIsNone(self.db.rides.find_one({"_id": ride["_id"]})["driver_id"])

    def test_driver_gone_offline_cannot_accept(self):
        driver = self.add_driver(NEAR)
        ride = self.new_ride()
        offer = self.pending_offer(ride)
        self.db.driver_profiles.update_one({"user_id": driver}, {"$set": {"availability": "HORS_LIGNE"}})
        resp = self.accept(driver, offer["_id"])
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(resp.data["error"], "DRIVER_NOT_AVAILABLE")
        self.assertEqual(self.db.rides.find_one({"_id": ride["_id"]})["status"], "RECHERCHE")

    def test_replayed_accept_is_idempotent(self):
        driver = self.add_driver(NEAR)
        ride = self.new_ride()
        offer = self.pending_offer(ride)
        first = self.accept(driver, offer["_id"], "acc-1")
        replay = self.accept(driver, offer["_id"], "acc-1")
        self.assertEqual((first.status_code, replay.status_code), (200, 200))
        self.assertEqual(self.db.commands.count_documents({"command_id": "acc-1"}), 1)

    def test_offer_withdrawn_when_ride_no_longer_searching(self):
        driver = self.add_driver(NEAR)
        ride = self.new_ride()
        self.db.rides.update_one({"_id": ride["_id"]}, {"$set": {"status": "ANNULEE"}})
        self.assertEqual(self.call(views_offers.OffersActiveView, driver, "driver").status_code, 404)
        self.assertEqual(self.db.offers.find_one({"ride_id": ride["_id"]})["status"], "RETIREE")


# ─────────────────────────────────────────────────────────────────────────────
class LifecycleAndCancellationTests(_Base):
    def _accepted_ride(self):
        driver = self.add_driver(NEAR)
        passenger = self.add_passenger()
        ride = self.new_ride(passenger)
        self.accept(driver, self.pending_offer(ride)["_id"])
        return driver, passenger, str(ride["_id"])

    def test_full_lifecycle_driven_only_by_the_authorised_role(self):
        driver, passenger, rid = self._accepted_ride()
        # le passager ne peut pas déclarer l'arrivée du chauffeur
        self.assertEqual(self.call(views_rides.RideArriveView, passenger, "passenger", "post", {}, ride_id=rid).status_code, 403)
        self.assertEqual(self.call(views_rides.RideArriveView, driver, "driver", "post", {}, ride_id=rid).data["status"], "SUR_PLACE")
        # démarrage impossible depuis ATTRIBUEE directement vers TERMINEE
        self.assertEqual(self.call(views_rides.RideStartView, driver, "driver", "post", {}, ride_id=rid).data["status"], "EN_COURS")
        fin = self.call(views_rides.RideFinishView, driver, "driver", "post", {"amount_millimes": 5000}, ride_id=rid)
        self.assertEqual(fin.data["status"], "TERMINEE")

    def test_other_driver_cannot_act_on_the_ride(self):
        _, _, rid = self._accepted_ride()
        intruder = self.add_driver(MID)
        for view in (views_rides.RideArriveView, views_rides.RideStartView):
            self.assertEqual(self.call(view, intruder, "driver", "post", {}, ride_id=rid).status_code, 403)

    def test_passenger_cancel_before_acceptance_closes_the_search(self):
        driver = self.add_driver(NEAR)
        passenger = self.add_passenger()
        ride = self.new_ride(passenger)
        resp = self.call(views_rides.RideCancelView, passenger, "passenger", "post", {"reason": "changé d'avis"}, ride_id=str(ride["_id"]))
        self.assertEqual(resp.data["status"], "ANNULEE")
        self.assertEqual(self.db.offers.find_one({"ride_id": ride["_id"]})["status"], "RETIREE")
        self.assertEqual(self.call(views_offers.OffersActiveView, driver, "driver").status_code, 404)

    def test_driver_cancel_after_acceptance_is_visible_to_passenger(self):
        driver, passenger, rid = self._accepted_ride()
        self.assertEqual(self.call(views_rides.RideCancelView, driver, "driver", "post", {"reason": "panne"}, ride_id=rid).status_code, 200)
        data = self.call(views_rides.RideDetailView, passenger, "passenger", ride_id=rid).data
        self.assertEqual((data["status"], data["cancelled_by"]), ("ANNULEE", "driver"))
        # une fois terminée, la position du chauffeur n'est plus communiquée
        self.assertIsNone(data["driver"]["current_location"])

    def test_cannot_cancel_a_ride_in_progress(self):
        driver, passenger, rid = self._accepted_ride()
        self.call(views_rides.RideArriveView, driver, "driver", "post", {}, ride_id=rid)
        self.call(views_rides.RideStartView, driver, "driver", "post", {}, ride_id=rid)
        self.assertEqual(self.call(views_rides.RideCancelView, passenger, "passenger", "post", {}, ride_id=rid).status_code, 409)

    def test_active_ride_is_restored_from_backend_for_both_roles(self):
        driver, passenger, rid = self._accepted_ride()
        self.assertEqual(self.call(views_rides.RideActiveView, passenger, "passenger").data["id"], rid)
        self.assertEqual(self.call(views_rides.RideActiveView, driver, "driver").data["id"], rid)


# ─────────────────────────────────────────────────────────────────────────────
class GpsTrackingTests(_Base):
    def _accepted_ride(self):
        driver = self.add_driver(NEAR)
        passenger = self.add_passenger()
        ride = self.new_ride(passenger)
        self.accept(driver, self.pending_offer(ride)["_id"])
        return driver, passenger, str(ride["_id"])

    def _share(self, passenger, rid, **kw):
        return self.call(views_rides.RidePassengerLocationView, passenger, "passenger", "post", self.fix(**kw), ride_id=rid)

    def test_passenger_position_reaches_the_driver_with_its_age(self):
        driver, passenger, rid = self._accepted_ride()
        self.assertEqual(self._share(passenger, rid, coords=MID, age_s=4).status_code, 200)
        seen = self.call(views_rides.RideDetailView, driver, "driver", ride_id=rid).data["passenger"]
        self.assertEqual(seen["current_location"], MID)
        self.assertTrue(3 <= seen["location_age_s"] <= 12)

    def test_driver_position_reaches_the_passenger_with_its_age(self):
        driver, passenger, rid = self._accepted_ride()
        self.db.driver_profiles.update_one({"user_id": driver}, {"$set": {"last_location": {
            "type": "Point", "coordinates": MID, "precision_m": 7, "captured_at": datetime.now(timezone.utc) - timedelta(seconds=20)}}})
        seen = self.call(views_rides.RideDetailView, passenger, "passenger", ride_id=rid).data["driver"]
        self.assertEqual(seen["current_location"], MID)
        self.assertTrue(18 <= seen["location_age_s"] <= 30)

    def test_old_driver_position_is_reported_as_old_not_hidden_or_refreshed(self):
        driver, passenger, rid = self._accepted_ride()
        self.db.driver_profiles.update_one({"user_id": driver}, {"$set": {"last_location.captured_at": datetime.now(timezone.utc) - timedelta(minutes=10)}})
        seen = self.call(views_rides.RideDetailView, passenger, "passenger", ride_id=rid).data["driver"]
        self.assertGreaterEqual(seen["location_age_s"], 590)

    def test_passenger_cannot_share_before_a_driver_is_assigned(self):
        passenger = self.add_passenger()
        ride = self.new_ride(passenger)
        resp = self._share(passenger, str(ride["_id"]))
        self.assertEqual((resp.status_code, resp.data["error"]), (409, "RIDE_NOT_TRACKABLE"))

    def test_passenger_cannot_share_once_the_ride_is_in_progress(self):
        driver, passenger, rid = self._accepted_ride()
        self.call(views_rides.RideArriveView, driver, "driver", "post", {}, ride_id=rid)
        self.call(views_rides.RideStartView, driver, "driver", "post", {}, ride_id=rid)
        self.assertEqual(self._share(passenger, rid).status_code, 409)
        seen = self.call(views_rides.RideDetailView, driver, "driver", ride_id=rid).data["passenger"]
        self.assertNotIn("current_location", seen)

    def test_only_the_ride_passenger_can_share(self):
        driver, passenger, rid = self._accepted_ride()
        stranger = self.add_passenger("Autre")
        self.assertEqual(self._share(stranger, rid).status_code, 403)
        driver_try = self.call(views_rides.RidePassengerLocationView, driver, "driver", "post", self.fix(), ride_id=rid)
        self.assertEqual(driver_try.status_code, 403)

    def test_invalid_positions_are_refused(self):
        _, passenger, rid = self._accepted_ride()
        self.assertEqual(self._share(passenger, rid, precision=500).status_code, 422)   # trop imprécise
        self.assertEqual(self._share(passenger, rid, age_s=300).status_code, 422)       # trop ancienne
        bad = self.call(views_rides.RidePassengerLocationView, passenger, "passenger", "post",
                        {"lon": 0, "lat": 0, "precision_m": 5, "captured_at": datetime.now(timezone.utc).isoformat()}, ride_id=rid)
        self.assertEqual(bad.status_code, 422)                                          # coordonnées nulles
        self.assertIsNone(self.db.rides.find_one({"_id": ObjectId(rid)})["passenger_location"])

    def test_out_of_order_position_is_ignored(self):
        _, passenger, rid = self._accepted_ride()
        self.assertEqual(self._share(passenger, rid, coords=MID, age_s=1).status_code, 200)
        late = self._share(passenger, rid, coords=NEAR, age_s=10)
        self.assertEqual(late.status_code, 202)
        stored = self.db.rides.find_one({"_id": ObjectId(rid)})["passenger_location"]
        self.assertEqual(stored["coordinates"], MID)

    def test_sharing_a_position_does_not_touch_status_or_version(self):
        _, passenger, rid = self._accepted_ride()
        before = self.db.rides.find_one({"_id": ObjectId(rid)})
        self._share(passenger, rid)
        after = self.db.rides.find_one({"_id": ObjectId(rid)})
        self.assertEqual((before["status"], before["version"]), (after["status"], after["version"]))


# ─────────────────────────────────────────────────────────────────────────────
class EndToEndApiScenarioTests(_Base):
    """
    Scénario complet par les VRAIES URLs de l'API (routage, vues, états), deux acteurs, base mongomock :
    demande → offre → acceptation → position du chauffeur → position du passager → arrivée → départ → fin → note.
    Ce n'est PAS un essai sur deux téléphones : réseau, GPS et applications mobiles ne sont pas testés ici.
    """

    def setUp(self):
        super().setUp()
        from rest_framework.test import APIClient
        self.api = APIClient()

    def as_user(self, uid, role):
        self.api.force_authenticate(user=_Actor(uid, role))
        return self.api

    def test_twenty_step_scenario(self):
        passenger = self.add_passenger("Amira Ben Salah")
        driver = self.add_driver(NEAR, name="Karim Trabelsi")
        far_driver = self.add_driver(FAR, name="Trop loin")

        # 1-3. Le passager demande une course : elle est créée en recherche, avec un identifiant unique.
        created = self.as_user(passenger, "passenger").post("/api/v1/rides/", {
            "command_id": "e2e-create",
            "origin": {"label": "Avenue Habib Bourguiba", "lon": ORIGIN[0], "lat": ORIGIN[1], "source": "gps", "accuracy_m": 8},
            "destination": {"label": "Aéroport de Monastir", "lon": 10.754, "lat": 35.758},
            "proposed_amount_millimes": 6500, "route_distance_m": 7400, "route_duration_s": 780,
        }, format="json")
        self.assertEqual(created.status_code, 201, created.data)
        ride_id = created.data["id"]
        self.assertEqual(created.data["status"], "RECHERCHE")

        # 4. Le chauffeur éloigné ne reçoit rien ; le chauffeur proche reçoit l'offre avec tous les détails.
        self.assertEqual(self.as_user(far_driver, "driver").get("/api/v1/offers/active").status_code, 404)
        offer = self.as_user(driver, "driver").get("/api/v1/offers/active")
        self.assertEqual(offer.status_code, 200)
        self.assertEqual(offer.data["ride_id"], ride_id)
        self.assertEqual(offer.data["passenger"]["display_name"], "Amira")
        self.assertEqual(offer.data["destination"]["label"], "Aéroport de Monastir")

        # 5. Le passager voit toujours « recherche » et aucun chauffeur.
        searching = self.as_user(passenger, "passenger").get(f"/api/v1/rides/{ride_id}")
        self.assertEqual((searching.data["status"], searching.data["driver"]), ("RECHERCHE", None))

        # 6. Le chauffeur accepte (une seule fois, même en cas de rejeu) ; le passager voit le chauffeur et son véhicule.
        accepted = self.as_user(driver, "driver").post(f"/api/v1/offers/{offer.data['id']}/accept", {"command_id": "e2e-accept"}, format="json")
        self.assertEqual(accepted.status_code, 200, accepted.data)
        again = self.as_user(driver, "driver").post(f"/api/v1/offers/{offer.data['id']}/accept", {"command_id": "e2e-accept"}, format="json")
        self.assertEqual(again.status_code, 200)
        seen = self.as_user(passenger, "passenger").get("/api/v1/rides/active")
        self.assertEqual(seen.data["status"], "ATTRIBUEE")
        self.assertEqual(seen.data["driver"]["display_name"], "Karim Trabelsi")
        self.assertEqual(seen.data["driver"]["vehicle_plate"], "123 TUN 4567")
        self.assertEqual(seen.data["driver"]["phone"], "+21699000002")

        # 7. Le chauffeur envoie sa vraie position : le passager la reçoit avec son âge.
        pos = {"lon": NEAR[0], "lat": NEAR[1], "precision_m": 6, "sequence": 5,
               "captured_at": (datetime.now(timezone.utc) - timedelta(seconds=2)).isoformat()}
        self.assertEqual(self.as_user(driver, "driver").post("/api/v1/driver/location", pos, format="json").status_code, 200)
        driver_seen = self.as_user(passenger, "passenger").get(f"/api/v1/rides/{ride_id}").data["driver"]
        self.assertEqual(driver_seen["current_location"], NEAR)
        self.assertLessEqual(driver_seen["location_age_s"], 10)

        # 8. Le passager envoie sa position : le chauffeur la reçoit.
        mine = {"lon": MID[0], "lat": MID[1], "precision_m": 9, "sequence": 1,
                "captured_at": (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()}
        self.assertEqual(self.as_user(passenger, "passenger").post(f"/api/v1/rides/{ride_id}/passenger-location", mine, format="json").status_code, 200)
        self.assertEqual(self.as_user(passenger, "passenger").post(f"/api/v1/rides/{ride_id}/passenger-location/", {**mine, "sequence": 2,
                         "captured_at": datetime.now(timezone.utc).isoformat()}, format="json").status_code, 200)
        passenger_seen = self.as_user(driver, "driver").get("/api/v1/rides/active").data["passenger"]
        self.assertEqual(passenger_seen["current_location"], MID)
        self.assertEqual(passenger_seen["phone"], "+21698000001")

        # 9. Arrivée, départ, fin (montant), note : seul le chauffeur avance l'état, le serveur le persiste.
        self.assertEqual(self.as_user(driver, "driver").post(f"/api/v1/rides/{ride_id}/arrive", {"command_id": "e2e-arrive"}, format="json").data["status"], "SUR_PLACE")
        self.assertEqual(self.as_user(passenger, "passenger").get(f"/api/v1/rides/{ride_id}").data["status"], "SUR_PLACE")
        self.assertEqual(self.as_user(driver, "driver").post(f"/api/v1/rides/{ride_id}/start", {"command_id": "e2e-start"}, format="json").data["status"], "EN_COURS")
        self.assertEqual(self.as_user(passenger, "passenger").post(f"/api/v1/rides/{ride_id}/passenger-location", mine, format="json").status_code, 409)
        done = self.as_user(driver, "driver").post(f"/api/v1/rides/{ride_id}/finish", {"amount_millimes": 6500}, format="json")
        self.assertEqual((done.status_code, done.data["status"]), (200, "TERMINEE"))
        rated = self.as_user(passenger, "passenger").post(f"/api/v1/rides/{ride_id}/rating", {"rating": 5}, format="json")
        self.assertEqual(rated.status_code, 200)

        # 10. Course terminée : plus de course active, la position du chauffeur n'est plus communiquée.
        self.assertEqual(self.as_user(passenger, "passenger").get("/api/v1/rides/active").status_code, 404)
        final = self.as_user(passenger, "passenger").get(f"/api/v1/rides/{ride_id}").data
        self.assertIsNone(final["driver"]["current_location"])
        self.assertEqual(final["driver"]["rating_avg"], 5.0)
