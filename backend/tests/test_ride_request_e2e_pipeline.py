"""
Tests automatisés du pipeline complet de demande de course (Passager -> Backend -> MongoDB -> Chauffeur -> FCM).

Utilise mongomock (base en mémoire) et mocks HTTP FCM : prouve la logique backend,
sans se substituer aux tests d'intégration MongoDB réel ni au test physique à deux téléphones.
"""
from datetime import datetime, timedelta, timezone
from unittest import mock

import mongomock
from bson import ObjectId
from django.test import SimpleTestCase, override_settings
from pymongo.errors import PyMongoError
from rest_framework.test import APIClient

from apps.rides import serializers, views_offers
from domain.exceptions import TaxiMException
from domain.services import dispatch_service, fcm_service, idempotency, ride_service
from persistence.repositories import accounts_repo, notifications_repo, offers_repo, rides_repo

EL_JEM_ORIGIN = [10.7066133, 35.2308634]
CAFE_YOUSSEF_DEST = [10.7090264, 35.2935906]
NEAR_EL_JEM = [10.7080, 35.2320]
FAR_MONASTIR = [10.8260, 35.7780]


class _FakeCreds:
    valid = True
    token = "fake-oauth-access-token"

    def refresh(self, _req):
        self.valid = True
        self.token = "fake-oauth-access-token"


class _FakeResponse:
    def __init__(self, status_code: int, payload: dict):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        return self._payload


class RideRequestPipelineTests(SimpleTestCase):
    def setUp(self):
        self.db = mongomock.MongoClient().taxim_pipeline_test
        for mod in (
            accounts_repo,
            rides_repo,
            offers_repo,
            dispatch_service,
            ride_service,
            idempotency,
            serializers,
            views_offers,
            notifications_repo,
        ):
            p = mock.patch.object(mod, "get_db", return_value=self.db)
            p.start()
            self.addCleanup(p.stop)
        self.client = APIClient()

    def _create_user_and_session(
        self,
        *,
        role: str = "passenger",
        phone: str = "+21698111001",
        device_id: str = "android",
        fcm_token: str | None = None,
        display_name: str = "Test User",
        coords=None,
        captured_ago_s: int | None = 5,
        availability: str = "DISPONIBLE",
        enabled: bool = True,
        application_status: str | None = "APPROVED",
        legacy_location_without_captured_at: bool = False,
    ) -> tuple[ObjectId, str]:
        uid = ObjectId()
        user_doc = {
            "_id": uid,
            "role": role,
            "phone": phone,
            "first_name": display_name,
            "status": "active",
            "created_at": datetime.now(timezone.utc),
            "updated_at": datetime.now(timezone.utc),
        }
        self.db.users.insert_one(user_doc)
        if role == "driver":
            prof: dict = {
                "user_id": uid,
                "display_name": display_name,
                "availability": availability,
                "enabled": enabled,
                "vehicle_plate": "123 TUN 4567",
                "vehicle_model": "Peugeot 301",
                "updated_at": datetime.now(timezone.utc),
            }
            if application_status is not None:
                prof["application_status"] = application_status
            if legacy_location_without_captured_at:
                prof["last_location"] = {"type": "Point", "coordinates": coords or FAR_MONASTIR}
                prof["last_location_at"] = datetime.now(timezone.utc) - timedelta(days=2)
            elif coords is not None:
                loc = {"type": "Point", "coordinates": coords, "precision_m": 8}
                if captured_ago_s is not None:
                    loc["captured_at"] = datetime.now(timezone.utc) - timedelta(seconds=captured_ago_s)
                prof["last_location"] = loc
            else:
                prof["last_location"] = None
            self.db.driver_profiles.insert_one(prof)

        raw_token = accounts_repo.create_session(str(uid), device_id, "android")
        if fcm_token:
            accounts_repo.register_fcm_token(str(uid), device_id, fcm_token, raw_token=raw_token, db=self.db)
        return uid, raw_token

    def _auth(self, token: str):
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")

    def _ride_payload(self, **overrides):
        body = {
            "command_id": "cmd-ride-1",
            "origin": {
                "label": "P1, El Jem",
                "lon": EL_JEM_ORIGIN[0],
                "lat": EL_JEM_ORIGIN[1],
                "source": "gps",
                "accuracy_m": 6.3,
            },
            "destination": {
                "label": "Café Youssef",
                "lon": CAFE_YOUSSEF_DEST[0],
                "lat": CAFE_YOUSSEF_DEST[1],
            },
            "proposed_amount_millimes": 8000,
            "route_distance_m": 7414,
            "route_duration_s": 437,
        }
        body.update(overrides)
        return body

    # ── 1-6. Auth, validation, persistance, échec DB, doublons ───────────────
    def test_valid_passenger_creates_persisted_ride_and_invalid_auth_rejected(self):
        self.client.credentials()
        unauth = self.client.post("/api/v1/rides/", self._ride_payload(), format="json")
        self.assertEqual(unauth.status_code, 401)
        self.assertEqual(self.db.rides.count_documents({}), 0)

        p_id, p_tok = self._create_user_and_session(role="passenger", display_name="Amira Ben")
        self._auth(p_tok)
        resp = self.client.post("/api/v1/rides/", self._ride_payload(), format="json")
        self.assertEqual(resp.status_code, 201)
        self.assertEqual(resp.json()["status"], "RECHERCHE")
        stored = self.db.rides.find_one({"_id": ObjectId(resp.json()["id"])})
        self.assertIsNotNone(stored)
        self.assertEqual(stored["passenger_id"], p_id)
        self.assertEqual(stored["amount_millimes"], 8000)

    def test_invalid_payloads_rejected_and_not_persisted(self):
        _, p_tok = self._create_user_and_session(role="passenger")
        self._auth(p_tok)

        bad_cases = [
            ({"destination": {"label": "B", "lon": CAFE_YOUSSEF_DEST[0], "lat": CAFE_YOUSSEF_DEST[1]}}, 400),
            ({"origin": "not-a-dict", "destination": {"label": "B", "lon": 10.71, "lat": 35.29}}, 400),
            ({"origin": {"label": "A", "lon": 10.706, "lat": 35.230}, "destination": {"label": "B", "lon": 10.7061, "lat": 35.2301}}, 422),
            (self._ride_payload(proposed_amount_millimes=-500), 422),
            (self._ride_payload(proposed_amount_millimes=True), 422),
            (self._ride_payload(proposed_amount_millimes=None, proposed_price_tnd=-2), 422),
        ]
        for payload, expected_status in bad_cases:
            r = self.client.post("/api/v1/rides/", payload, format="json")
            self.assertEqual(r.status_code, expected_status, f"payload={payload} body={r.content}")
        self.assertEqual(self.db.rides.count_documents({}), 0)

    def test_db_failure_does_not_report_false_success_or_send_notifications(self):
        _, p_tok = self._create_user_and_session(role="passenger")
        self._auth(p_tok)

        class _BrokenRides:
            def find_one(self, *args, **kwargs):
                return None

            def insert_one(self, *args, **kwargs):
                raise PyMongoError("write failure simulated")

        class _BrokenDb:
            def __getattr__(self, name):
                if name == "rides":
                    return _BrokenRides()
                return getattr(self.real_db, name)

            def __init__(self, real_db):
                self.real_db = real_db

        with mock.patch.object(rides_repo, "get_db", return_value=_BrokenDb(self.db)), \
             mock.patch("domain.services.fcm_service.send_fcm_to_user") as fcm_spy:
            resp = self.client.post("/api/v1/rides/", self._ride_payload(command_id="fail-1"), format="json")
        self.assertEqual(resp.status_code, 503)
        self.assertEqual(resp.json()["error"], "STORAGE_UNAVAILABLE")
        self.assertEqual(self.db.rides.count_documents({}), 0)
        self.assertEqual(self.db.offers.count_documents({}), 0)
        self.assertEqual(self.db.user_notifications.count_documents({}), 0)
        fcm_spy.assert_not_called()

    def test_duplicate_submissions_and_idempotency(self):
        _, p_tok = self._create_user_and_session(role="passenger")
        self._auth(p_tok)
        first = self.client.post("/api/v1/rides/", self._ride_payload(command_id="dup-1"), format="json")
        replay = self.client.post("/api/v1/rides/", self._ride_payload(command_id="dup-1"), format="json")
        double_tap = self.client.post("/api/v1/rides/", self._ride_payload(command_id="dup-2"), format="json")
        self.assertEqual(first.status_code, 201)
        self.assertEqual(replay.status_code, 201)
        self.assertEqual(first.json()["id"], replay.json()["id"])
        self.assertEqual(double_tap.status_code, 409)
        self.assertEqual(self.db.rides.count_documents({}), 1)

    # ── 7. Régression exacte terrain : last_location sans captured_at ──────────
    def test_legacy_driver_profile_without_captured_at_accepts_gps_and_receives_offer(self):
        d_id, d_tok = self._create_user_and_session(
            role="driver",
            phone="+21699000001",
            display_name="Chauffeur El Jem",
            coords=FAR_MONASTIR,
            legacy_location_without_captured_at=True,
        )
        _, p_tok = self._create_user_and_session(role="passenger", phone="+21698000001", display_name="Amira")

        # Chauffeur envoie sa vraie position GPS à El Jem : ne doit PLUS répondre 202 en boucle.
        self._auth(d_tok)
        loc_resp = self.client.post(
            "/api/v1/driver/location",
            {
                "lon": NEAR_EL_JEM[0],
                "lat": NEAR_EL_JEM[1],
                "precision_m": 8.0,
                "captured_at": (datetime.now(timezone.utc) - timedelta(seconds=2)).isoformat(),
                "sequence": 1,
            },
            format="json",
        )
        self.assertEqual(loc_resp.status_code, 200)
        self.assertEqual(self.db.driver_locations.count_documents({"driver_id": d_id}), 1)
        prof = self.db.driver_profiles.find_one({"user_id": d_id})
        self.assertIsNotNone(prof["last_location"].get("captured_at"))

        # Une mesure plus ancienne reste ignorée (202).
        stale_seq = self.client.post(
            "/api/v1/driver/location",
            {
                "lon": FAR_MONASTIR[0],
                "lat": FAR_MONASTIR[1],
                "precision_m": 8.0,
                "captured_at": (datetime.now(timezone.utc) - timedelta(seconds=20)).isoformat(),
                "sequence": 0,
            },
            format="json",
        )
        self.assertEqual(stale_seq.status_code, 202)

        # Le passager demande la course : l'offre est immédiatement créée pour ce chauffeur.
        self._auth(p_tok)
        ride_resp = self.client.post("/api/v1/rides/", self._ride_payload(command_id="eljem-1"), format="json")
        self.assertEqual(ride_resp.status_code, 201)

        self._auth(d_tok)
        offer_resp = self.client.get("/api/v1/offers/active")
        self.assertEqual(offer_resp.status_code, 200)
        self.assertEqual(offer_resp.json()["ride_id"], ride_resp.json()["id"])

    @override_settings(DEV_OTP_ENABLED=True)
    def test_dev_driver_session_creates_profile_with_null_last_location(self):
        resp = self.client.post(
            "/api/v1/auth/session",
            {"phone": "+21699123456", "role": "driver", "device_id": "android"},
            HTTP_X_DEV_PHONE="+21699123456",
            HTTP_X_DEV_ROLE="driver",
            format="json",
        )
        self.assertEqual(resp.status_code, 200)
        uid = ObjectId(resp.json()["user"]["id"])
        prof = self.db.driver_profiles.find_one({"user_id": uid})
        self.assertIsNone(prof["last_location"])
        self.assertNotIn("last_location_at", prof)

    # ── 8. Éligibilité et rédispatch à l'arrivée d'un GPS frais ───────────────
    def test_eligibility_filtering_and_grace_window_before_marking_offline(self):
        # Chauffeur non validé (DRAFT), hors ligne, GPS périmé, trop loin, et chauffeur sans GPS encore dans la grâce
        self._create_user_and_session(role="driver", phone="+21699000010", application_status="DRAFT", coords=NEAR_EL_JEM)
        self._create_user_and_session(role="driver", phone="+21699000011", availability="HORS_LIGNE", coords=NEAR_EL_JEM)
        self._create_user_and_session(role="driver", phone="+21699000012", coords=NEAR_EL_JEM, captured_ago_s=120)
        self._create_user_and_session(role="driver", phone="+21699000013", coords=FAR_MONASTIR, captured_ago_s=3)
        fresh_online, _ = self._create_user_and_session(role="driver", phone="+21699000014", coords=None)

        # Aucun de ces chauffeurs ne doit être sollicité pour une course à El Jem.
        _, p_tok = self._create_user_and_session(role="passenger", phone="+21698000010")
        self._auth(p_tok)
        ride_resp = self.client.post("/api/v1/rides/", self._ride_payload(command_id="elig-1"), format="json")
        self.assertEqual(ride_resp.status_code, 201)
        self.assertEqual(self.db.offers.count_documents({"ride_id": ObjectId(ride_resp.json()["id"])}), 0)

        # Le chauffeur qui vient de passer EN LIGNE sans premier fix ne doit PAS être coupé dès 20 s.
        later_20s = datetime.now(timezone.utc) + timedelta(seconds=20)
        self.assertEqual(dispatch_service.mark_silent_drivers_offline(later_20s), 0)
        self.assertEqual(self.db.driver_profiles.find_one({"user_id": fresh_online})["availability"], "DISPONIBLE")

        # Après 6 minutes sans signal frais, les 4 chauffeurs DISPONIBLE silencieux (y compris celui sans GPS) passent HORS_LIGNE.
        later_6m = datetime.now(timezone.utc) + timedelta(minutes=6)
        self.assertEqual(dispatch_service.mark_silent_drivers_offline(later_6m), 4)
        self.assertEqual(self.db.driver_profiles.find_one({"user_id": fresh_online})["availability"], "HORS_LIGNE")

    def test_late_driver_location_triggers_redispatch_for_waiting_ride(self):
        _, p_tok = self._create_user_and_session(role="passenger", phone="+21698000020")
        d_id, d_tok = self._create_user_and_session(role="driver", phone="+21699000020", coords=None)

        self._auth(p_tok)
        ride_resp = self.client.post("/api/v1/rides/", self._ride_payload(command_id="late-gps"), format="json")
        self.assertEqual(ride_resp.status_code, 201)
        self.assertEqual(self.db.offers.count_documents({}), 0)

        # Le chauffeur obtient enfin son GPS et l'envoie : la course en RECHERCHE lui est immédiatement proposée.
        self._auth(d_tok)
        loc_resp = self.client.post(
            "/api/v1/driver/location",
            {
                "lon": NEAR_EL_JEM[0],
                "lat": NEAR_EL_JEM[1],
                "precision_m": 9.0,
                "captured_at": datetime.now(timezone.utc).isoformat(),
                "sequence": 1,
            },
            format="json",
        )
        self.assertEqual(loc_resp.status_code, 200)
        offer_resp = self.client.get("/api/v1/offers/active")
        self.assertEqual(offer_resp.status_code, 200)
        self.assertEqual(offer_resp.json()["driver_id"], str(d_id))

    # ── 9. Course gratuite (montant 0) vs règle MIN_AMOUNT_MILLIMES à la fin ──
    def test_zero_amount_ride_creation_preserved_and_dispatched_while_finish_keeps_min_rule(self):
        self._create_user_and_session(role="driver", phone="+21699000030", coords=NEAR_EL_JEM)
        _, p_tok = self._create_user_and_session(role="passenger", phone="+21698000030")
        self._auth(p_tok)

        resp = self.client.post(
            "/api/v1/rides/",
            self._ride_payload(command_id="free-ride-0", proposed_amount_millimes=0),
            format="json",
        )
        self.assertEqual(resp.status_code, 201)
        self.assertEqual(resp.json()["amount_millimes"], 0)
        stored = self.db.rides.find_one({"_id": ObjectId(resp.json()["id"])})
        self.assertEqual(stored["amount_millimes"], 0)
        self.assertEqual(self.db.offers.count_documents({"ride_id": stored["_id"], "status": "EN_ATTENTE"}), 1)

        with self.assertRaises(TaxiMException):
            ride_service.finish_ride(str(stored["_id"]), str(ObjectId()), 0)

    # ── 10-11. Notification, FCM HTTP v1 (mocké), invalidation token & /devices ─
    def test_fcm_dispatch_records_outbox_respects_privacy_and_clears_invalid_tokens(self):
        fcm_service._clear_credential_cache()
        d1_id, _ = self._create_user_and_session(
            role="driver", phone="+21699000040", coords=NEAR_EL_JEM,
            device_id="android", fcm_token="fcm-valid-driver-token",
        )
        _, p_tok = self._create_user_and_session(
            role="passenger", phone="+21698000040", display_name="Amira Ben Salah",
        )
        self._auth(p_tok)

        captured_payloads = []

        def _fake_post(url, headers=None, json=None, timeout=None):
            captured_payloads.append((url, json))
            return _FakeResponse(200, {"name": "projects/koursa-test/messages/msg-1"})

        with override_settings(FIREBASE_CREDENTIALS_PATH=__file__), \
             mock.patch("domain.services.fcm_service._load_fcm_credentials", return_value=(_FakeCreds(), "koursa-test")), \
             mock.patch("domain.services.fcm_service.requests.post", side_effect=_fake_post):
            ride_resp = self.client.post("/api/v1/rides/", self._ride_payload(command_id="fcm-ok"), format="json")

        self.assertEqual(ride_resp.status_code, 201)
        self.assertEqual(len(captured_payloads), 1)
        sent_msg = captured_payloads[0][1]["message"]
        self.assertEqual(sent_msg["token"], "fcm-valid-driver-token")
        # Confidentialité écran verrouillé : aucun numéro ni nom complet du passager.
        self.assertNotIn("+21698000040", str(sent_msg))
        self.assertNotIn("Ben Salah", str(sent_msg))
        self.assertEqual(self.db.user_notifications.count_documents({"user_id": d1_id, "kind": "ride_offer"}), 1)
        outbox_doc = self.db.outbox.find_one({"target_user_id": d1_id, "event_type": "offer.created"})
        self.assertIsNotNone(outbox_doc["sent_at"])
        self.assertEqual(outbox_doc["delivery_status"], "sent")

        # Token expiré / UNREGISTERED -> effacé proprement de sessions sans bloquer le dispatch.
        with override_settings(FIREBASE_CREDENTIALS_PATH=__file__), \
             mock.patch("domain.services.fcm_service._load_fcm_credentials", return_value=(_FakeCreds(), "koursa-test")), \
             mock.patch(
                 "domain.services.fcm_service.requests.post",
                 return_value=_FakeResponse(404, {"error": {"status": "NOT_FOUND", "details": [{"errorCode": "UNREGISTERED"}]}}),
             ):
            res = fcm_service.send_fcm_to_user(str(d1_id), title="Test", body="Body", data={"ride_id": "r1"}, correlation_id="r1", db=self.db)
        self.assertEqual(res["invalidated"], 1)
        self.assertEqual(accounts_repo.get_active_fcm_tokens(str(d1_id), db=self.db), [])

    def test_devices_endpoint_binds_google_session_and_dedups_across_users(self):
        d1_id, d1_tok = self._create_user_and_session(role="driver", phone="+21699000050", device_id="android")
        d2_id, d2_tok = self._create_user_and_session(role="driver", phone="+21699000051", device_id="android")

        self._auth(d1_tok)
        self.assertEqual(self.client.post("/api/v1/devices", {"fcm_token": "bad token"}, format="json").status_code, 422)
        r1 = self.client.post("/api/v1/devices", {"fcm_token": "device-fcm-123"}, format="json")
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(accounts_repo.get_active_fcm_tokens(str(d1_id), db=self.db), ["device-fcm-123"])

        # Même téléphone reconnecté sur un autre compte : l'ancien compte perd ce token FCM.
        self._auth(d2_tok)
        r2 = self.client.post("/api/v1/devices", {"fcm_token": "device-fcm-123"}, format="json")
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(accounts_repo.get_active_fcm_tokens(str(d1_id), db=self.db), [])
        self.assertEqual(accounts_repo.get_active_fcm_tokens(str(d2_id), db=self.db), ["device-fcm-123"])

    # ── 12-14. Acceptation, refus -> suivant, statut côté passager ───────────
    def test_driver_accept_and_refuse_update_ride_and_notify_passenger(self):
        d1_id, d1_tok = self._create_user_and_session(role="driver", phone="+21699000061", coords=NEAR_EL_JEM, display_name="Chauffeur 1")
        d2_id, d2_tok = self._create_user_and_session(
            role="driver", phone="+21699000062", coords=[10.715, 35.235], display_name="Chauffeur 2",
        )
        p_id, p_tok = self._create_user_and_session(role="passenger", phone="+21698000060")

        self._auth(p_tok)
        ride_resp = self.client.post("/api/v1/rides/", self._ride_payload(command_id="acc-ref-1"), format="json")
        ride_id = ride_resp.json()["id"]

        # Chauffeur 1 refuse -> Chauffeur 2 reçoit l'offre génération 2.
        self._auth(d1_tok)
        o1 = self.client.get("/api/v1/offers/active").json()
        self.assertEqual(self.client.post(f"/api/v1/offers/{o1['id']}/refuse", {"command_id": "ref-1"}, format="json").status_code, 200)

        self._auth(d2_tok)
        o2 = self.client.get("/api/v1/offers/active")
        self.assertEqual(o2.status_code, 200)
        self.assertEqual(o2.json()["generation"], 2)
        acc = self.client.post(f"/api/v1/offers/{o2.json()['id']}/accept", {"command_id": "acc-2"}, format="json")
        self.assertEqual(acc.status_code, 200)
        self.assertEqual(acc.json()["ride"]["status"], "ATTRIBUEE")

        # Le passager voit la course ATTRIBUEE avec le vrai chauffeur + une notification in-app.
        self._auth(p_tok)
        p_ride = self.client.get(f"/api/v1/rides/{ride_id}")
        self.assertEqual(p_ride.status_code, 200)
        self.assertEqual(p_ride.json()["status"], "ATTRIBUEE")
        self.assertEqual(p_ride.json()["driver"]["id"], str(d2_id))
        self.assertEqual(self.db.user_notifications.count_documents({"user_id": p_id, "kind": "ride_accepted"}), 1)
