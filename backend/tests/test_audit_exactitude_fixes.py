"""
Tests de non-régression des corrections d'audit (EX-01, EX-03..EX-16 & durcissement Back-Office).

Utilise mongomock (base en mémoire) pour valider les invariants sans toucher MongoDB réel.
"""
from datetime import datetime, timedelta, timezone
from unittest import mock

import mongomock
from bson import ObjectId
from django.contrib.auth.hashers import make_password
from django.test import SimpleTestCase, override_settings
from pymongo import ASCENDING
from pymongo.errors import DuplicateKeyError
from rest_framework.test import APIClient

from apps.reports import views as reports_views
from apps.rides import views_commands, views_offers
from backoffice import views as bo_views
from domain.exceptions import (
    CommandConflict,
    DriverNotEnabled,
    InvalidRideTransition,
    RideCancellationNotAllowed,
    TaxiMException,
)
from domain.services import (
    availability_service,
    dispatch_service,
    fcm_service,
    idempotency,
    ride_service,
    scheduled_ride_service,
)
from persistence import mongodb as persistence_mongodb
from persistence.migrations.create_indexes import create_indexes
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


class AuditExactitudeAndSecurityTests(SimpleTestCase):
    def setUp(self):
        self.db = mongomock.MongoClient().taxim_audit_fixes
        targets = (
            persistence_mongodb,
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
            dispatch_service,
            fcm_service,
            idempotency,
            ride_service,
            scheduled_ride_service,
            bo_views,
            views_commands,
            views_offers,
            reports_views,
        )
        for mod in targets:
            p = mock.patch.object(mod, "get_db", return_value=self.db)
            p.start()
            self.addCleanup(p.stop)
        self.api = APIClient()

    def _add_passenger(self, phone="+21698000001"):
        uid = ObjectId()
        self.db.users.insert_one({
            "_id": uid,
            "role": "passenger",
            "phone": phone,
            "status": "active",
            "display_name": "Passager Test",
        })
        tok = accounts_repo.create_session(str(uid), "dev-p", "android")
        return uid, tok

    def _add_driver(
        self,
        *,
        phone="+21699000001",
        coords=None,
        availability="DISPONIBLE",
        enabled=True,
        application_status="APPROVED",
        user_status="active",
        name="Chauffeur Test",
    ):
        uid = ObjectId()
        self.db.users.insert_one({
            "_id": uid,
            "role": "driver",
            "phone": phone,
            "status": user_status,
            "first_name": name,
            "last_name": "Koursa",
            "display_name": name,
            "email": f"{phone.replace('+', '')}@koursa.test",
            "email_normalized": f"{phone.replace('+', '')}@koursa.test",
            "google_sub": f"gsub-{uid}",
            "picture_url": "https://example.test/avatar.jpg",
        })
        prof = {
            "user_id": uid,
            "display_name": name,
            "availability": availability,
            "enabled": enabled,
            "application_status": application_status,
            "vehicle_model": "Peugeot 301",
            "vehicle_plate": "123 TUN 4567",
            "rating_avg": 4.8,
        }
        if coords is not None:
            prof["last_location"] = {
                "type": "Point",
                "coordinates": coords,
                "precision_m": 8,
                "captured_at": datetime.now(timezone.utc),
            }
        self.db.driver_profiles.insert_one(prof)
        tok = accounts_repo.create_session(str(uid), f"dev-{uid}", "android")
        return uid, tok

    def _make_admin_session(self, profile="Complet", email="chef@koursa.test", totp_secret="JBSWY3DPEHPK3PXP"):
        self.db.admin_users.update_one(
            {"email": email},
            {
                "$set": {
                    "email": email,
                    "name": f"Admin {profile}",
                    "profile": profile,
                    "status": "ACTIF",
                    "password_hash": make_password("StrongPass123!"),
                    "totp_secret": totp_secret,
                }
            },
            upsert=True,
        )
        sess = admin_repo.create_admin_session({"email": email, "name": f"Admin {profile}", "profile": profile})
        return sess["token"], totp_secret

    def test_ex01_unique_active_indexes_drop_legacy_and_reject_multi_status_rides(self):
        self.db.rides.create_index(
            [("passenger_id", ASCENDING), ("status", ASCENDING)],
            name="rides_one_active_per_passenger",
            unique=True,
            partialFilterExpression={"status": {"$in": ["RECHERCHE", "ATTRIBUEE", "SUR_PLACE", "EN_COURS"]}},
        )
        self.db.rides.create_index(
            [("driver_id", ASCENDING), ("status", ASCENDING)],
            name="rides_one_active_per_driver",
            unique=True,
            partialFilterExpression={"status": {"$in": ["ATTRIBUEE", "SUR_PLACE", "EN_COURS"]}},
        )

        create_indexes(self.db)
        idx_info = self.db.rides.index_information()
        self.assertEqual(idx_info["rides_one_active_per_passenger"]["key"], [("passenger_id", 1)])
        self.assertEqual(idx_info["rides_one_active_per_driver"]["key"], [("driver_id", 1)])
        self.assertIn("admin_preauth_token_unique", self.db.admin_preauth.index_information())
        self.assertIn("admin_sessions_token_unique", self.db.admin_sessions.index_information())

        p_id = ObjectId()
        d_id = ObjectId()
        self.db.rides.insert_one({"passenger_id": p_id, "driver_id": d_id, "status": "ATTRIBUEE"})
        with self.assertRaises(DuplicateKeyError):
            self.db.rides.insert_one({"passenger_id": ObjectId(), "driver_id": d_id, "status": "EN_COURS"})
        with self.assertRaises(DuplicateKeyError):
            self.db.rides.insert_one({"passenger_id": p_id, "driver_id": ObjectId(), "status": "RECHERCHE"})

        self.db.rides.insert_one({"passenger_id": ObjectId(), "driver_id": d_id, "status": "TERMINEE"})

    def test_ex03_update_ride_status_enforces_expected_status_and_version(self):
        p_id, _ = self._add_passenger()
        d_id, _ = self._add_driver(coords=[10.8265, 35.7645])
        ride = rides_repo.create_ride(str(p_id), MONASTIR, SOUSSE, proposed_amount_millimes=5000)
        rid = str(ride["_id"])
        self.assertEqual(ride["version"], 1)

        ok_assign = rides_repo.update_ride_status(
            rid, "ATTRIBUEE", {"driver_id": d_id, "assigned_at": datetime.now(timezone.utc)}
        )
        self.assertTrue(ok_assign)

        # Statut attendu erroné ou version obsolète -> refus
        self.assertFalse(rides_repo.update_ride_status(rid, "SUR_PLACE", expected_status="RECHERCHE"))
        self.assertFalse(rides_repo.update_ride_status(rid, "SUR_PLACE", expected_status="ATTRIBUEE", expected_version=99))

        ride_service.declare_arrival(rid, str(d_id))
        ride_service.start_ride(rid, str(d_id))
        self.assertEqual(rides_repo.find_ride_by_id(rid)["status"], "EN_COURS")

        # L'annulation passager concurrente validée pour SUR_PLACE ne peut pas écraser EN_COURS
        with self.assertRaises(RideCancellationNotAllowed):
            ride_service.cancel_ride(rid, str(p_id), "passenger")
        with self.assertRaises(InvalidRideTransition):
            ride_service.declare_arrival(rid, str(d_id))
        self.assertFalse(
            rides_repo.update_ride_status(rid, "ANNULEE", expected_status="SUR_PLACE", expected_version=2)
        )
        self.assertEqual(rides_repo.find_ride_by_id(rid)["status"], "EN_COURS")

    def test_ex04_refused_offer_cannot_be_accepted_and_driver_released_on_terminal(self):
        p_id, p_tok = self._add_passenger()
        d1_id, d1_tok = self._add_driver(phone="+21699000011", coords=[10.8261, 35.7643], name="D1")
        d2_id, d2_tok = self._add_driver(phone="+21699000012", coords=[10.8300, 35.7670], name="D2")

        self.api.credentials(HTTP_AUTHORIZATION=f"Bearer {p_tok}")
        create_res = self.api.post(
            "/api/v1/rides",
            {"origin": MONASTIR, "destination": SOUSSE, "command_id": "cmd-ex04"},
            format="json",
        )
        self.assertEqual(create_res.status_code, 201, create_res.data)
        rid = create_res.data["id"]

        off1 = self.db.offers.find_one({"ride_id": ObjectId(rid), "driver_id": d1_id})
        self.assertIsNotNone(off1)

        # D1 refuse -> dispatch vers D2
        self.api.credentials(HTTP_AUTHORIZATION=f"Bearer {d1_tok}")
        ref_res = self.api.post(f"/api/v1/offers/{off1['_id']}/refuse", {"command_id": "ref-1"}, format="json")
        self.assertEqual(ref_res.status_code, 200)

        off2 = self.db.offers.find_one({"ride_id": ObjectId(rid), "driver_id": d2_id})
        self.assertIsNotNone(off2)
        self.assertEqual(off2["status"], "EN_ATTENTE")

        # Rejeu d'acceptation par D1 dans la fenêtre 15s -> 409 et offre de D2 intacte
        replay = self.api.post(f"/api/v1/offers/{off1['_id']}/accept", {"command_id": "acc-replay"}, format="json")
        self.assertEqual(replay.status_code, 409)
        self.assertEqual(self.db.offers.find_one({"_id": off2["_id"]})["status"], "EN_ATTENTE")

        # D2 accepte -> disponibilité EN_COURSE, puis TERMINEE -> libération DISPONIBLE
        self.api.credentials(HTTP_AUTHORIZATION=f"Bearer {d2_tok}")
        acc2 = self.api.post(f"/api/v1/offers/{off2['_id']}/accept", {"command_id": "acc-d2"}, format="json")
        self.assertEqual(acc2.status_code, 200)
        self.assertEqual(self.db.driver_profiles.find_one({"user_id": d2_id})["availability"], "EN_COURSE")

        ride_service.declare_arrival(rid, str(d2_id))
        ride_service.start_ride(rid, str(d2_id))
        ride_service.finish_ride(rid, str(d2_id), 6500)
        self.assertEqual(self.db.driver_profiles.find_one({"user_id": d2_id})["availability"], "DISPONIBLE")

    def test_ex05_driver_suspension_syncs_users_profiles_sessions_and_offers(self):
        p_id, _ = self._add_passenger()
        d_id, _ = self._add_driver(coords=[10.8262, 35.7644])
        ride = rides_repo.create_ride(str(p_id), MONASTIR, SOUSSE)
        offer = offers_repo.create_offer(str(ride["_id"]), str(d_id), 1)

        ok, _ = compliance_repo.set_driver_account_status(str(d_id), "SUSPENDU", reason="Contrôle", reviewer="Chef")
        self.assertTrue(ok)
        self.assertEqual(self.db.users.find_one({"_id": d_id})["status"], "suspended")
        prof = self.db.driver_profiles.find_one({"user_id": d_id})
        self.assertFalse(prof["enabled"])
        self.assertEqual(prof["availability"], "HORS_LIGNE")
        self.assertEqual(self.db.sessions.count_documents({"user_id": d_id, "revoked_at": None}), 0)
        self.assertEqual(self.db.offers.find_one({"_id": offer["_id"]})["status"], "RETIREE")

    def test_ex06_set_driver_available_rejects_missing_or_disabled_profile(self):
        uid = ObjectId()
        self.db.users.insert_one({"_id": uid, "role": "driver", "phone": "+21699000099", "status": "active"})
        with self.assertRaises(TaxiMException):
            availability_service.set_driver_available(str(uid))
        self.assertEqual(self.db.driver_profiles.count_documents({}), 0)

        d_disabled, _ = self._add_driver(phone="+21699000098", enabled=False)
        with self.assertRaises(DriverNotEnabled):
            availability_service.set_driver_available(str(d_disabled))
        self.assertFalse(self.db.driver_profiles.find_one({"user_id": d_disabled})["enabled"])

    def test_ex07_ex08_driver_deferred_deletion_on_terminal_and_full_pii_wipe(self):
        p_id, _ = self._add_passenger()
        d_id, d_tok = self._add_driver(coords=[10.8261, 35.7643])
        ride = rides_repo.create_ride(str(p_id), MONASTIR, SOUSSE)
        rid = str(ride["_id"])
        rides_repo.update_ride_status(
            rid, "ATTRIBUEE", {"driver_id": d_id, "assigned_at": datetime.now(timezone.utc)}
        )
        ride_service.declare_arrival(rid, str(d_id))
        ride_service.start_ride(rid, str(d_id))

        self.api.credentials(HTTP_AUTHORIZATION=f"Bearer {d_tok}")
        res = self.api.delete("/api/v1/me/delete")
        self.assertEqual(res.status_code, 202)
        self.assertFalse(self.db.driver_profiles.find_one({"user_id": d_id})["enabled"])
        self.assertIsNotNone(self.db.users.find_one({"_id": d_id}).get("deletion_requested_at"))
        self.assertNotEqual(self.db.users.find_one({"_id": d_id})["status"], "deleted")

        ride_service.finish_ride(rid, str(d_id), 4500)
        deleted_u = self.db.users.find_one({"_id": d_id})
        self.assertEqual(deleted_u["status"], "deleted")
        self.assertEqual(deleted_u["phone"], f"DELETED_{d_id}")
        self.assertNotIn("email", deleted_u)
        self.assertNotIn("email_normalized", deleted_u)
        self.assertNotIn("google_sub", deleted_u)
        self.assertIsNone(deleted_u["first_name"])
        self.assertIsNone(deleted_u["last_name"])
        self.assertIsNone(deleted_u["display_name"])
        self.assertIsNone(deleted_u["picture_url"])
        self.assertEqual(self.db.sessions.count_documents({"user_id": d_id, "revoked_at": None}), 0)
        deleted_p = self.db.driver_profiles.find_one({"user_id": d_id})
        self.assertFalse(deleted_p["enabled"])
        self.assertIsNone(deleted_p["vehicle_plate"])

    def test_ex09_backoffice_passenger_action_security_and_rbac(self):
        p_id, _ = self._add_passenger()
        d_id, _ = self._add_driver(phone="+21699000022")

        tok_support, _ = self._make_admin_session(profile="Support", email="sup@koursa.test")
        self.client.cookies["admin_token"] = tok_support
        self.assertEqual(self.client.get(f"/backoffice/passengers/{p_id}/action/?action=reactivate").status_code, 403)
        self.assertEqual(
            self.client.post(f"/backoffice/passengers/{p_id}/action/", {"action": "suspend", "reason": "Test"}).status_code,
            403,
        )

        tok_chef, _ = self._make_admin_session(profile="Complet", email="chef2@koursa.test")
        self.client.cookies["admin_token"] = tok_chef
        self.assertEqual(
            self.client.post(f"/backoffice/passengers/{p_id}/action/", {"action": "unknown"}).status_code,
            400,
        )
        self.assertEqual(
            self.client.post(f"/backoffice/passengers/{p_id}/action/", {"action": "suspend"}).status_code,
            400,
        )
        self.assertEqual(
            self.client.post(f"/backoffice/passengers/{d_id}/action/", {"action": "suspend", "reason": "Test"}).status_code,
            404,
        )

        ok_resp = self.client.post(
            f"/backoffice/passengers/{p_id}/action/",
            {"action": "suspend", "reason": "Fraude"},
        )
        self.assertEqual(ok_resp.status_code, 302)
        self.assertEqual(self.db.users.find_one({"_id": p_id})["status"], "suspended")
        self.assertEqual(self.db.sessions.count_documents({"user_id": p_id, "revoked_at": None}), 0)

    def test_ex10_scheduled_dispatch_skips_suspended_and_deleted_keeps_active(self):
        p_id, _ = self._add_passenger()
        d_susp, _ = self._add_driver(phone="+21699100001", coords=[10.8261, 35.7643], user_status="suspended")
        d_del, _ = self._add_driver(phone="+21699100002", coords=[10.8262, 35.7644], user_status="deleted")
        d_fr, _ = self._add_driver(phone="+21699100003", coords=[10.8263, 35.7645], user_status="ACTIF")
        d_en, _ = self._add_driver(phone="+21699100004", coords=[10.8264, 35.7646], user_status="active")

        ride = scheduled_ride_service.create_and_dispatch_scheduled_ride(
            str(p_id),
            MONASTIR,
            SOUSSE,
            datetime.now(timezone.utc) + timedelta(hours=3),
        )
        offers = list(self.db.scheduled_ride_offers.find({"scheduled_ride_id": ride["_id"]}))
        offered_drivers = {o["driver_id"] for o in offers}
        self.assertEqual(offered_drivers, {d_fr, d_en})
        self.assertNotIn(d_susp, offered_drivers)
        self.assertNotIn(d_del, offered_drivers)

    def test_ex13_idempotency_pending_conflict_and_exception_cleanup(self):
        uid = str(ObjectId())
        self.db.commands.insert_one({
            "command_id": "cmd-locked",
            "actor_id": ObjectId(uid),
            "action": "ride.create",
            "state": "PENDING",
            "created_at": datetime.now(timezone.utc),
        })
        called = mock.Mock(return_value=({"ok": True}, 201))
        with self.assertRaises(CommandConflict):
            idempotency.run_idempotent(uid, "cmd-locked", "ride.create", called)
        called.assert_not_called()

        def boom():
            raise RuntimeError("boom")

        with self.assertRaises(RuntimeError):
            idempotency.run_idempotent(uid, "cmd-retry", "ride.create", boom)
        self.assertIsNone(self.db.commands.find_one({"command_id": "cmd-retry", "actor_id": ObjectId(uid)}))

        body, status = idempotency.run_idempotent(uid, "cmd-retry", "ride.create", lambda: ({"ok": 1}, 201))
        self.assertEqual((body, status), ({"ok": 1}, 201))

    def test_ex14_backoffice_ride_detail_view_200_and_404(self):
        tok, _ = self._make_admin_session(profile="Complet")
        self.client.cookies["admin_token"] = tok
        p_id, _ = self._add_passenger()
        rid = ObjectId()
        self.db.rides.insert_one({
            "_id": rid,
            "passenger_id": p_id,
            "origin": MONASTIR,
            "destination": SOUSSE,
            "status": "TERMINEE",
            "amount_millimes": 8500,
            "created_at": datetime.now(timezone.utc),
        })

        resp = self.client.get(f"/backoffice/rides/{rid}/")
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode("utf-8")
        self.assertNotIn("ADM-", html)
        self.assertIn("8,500", html)
        self.assertEqual(self.client.get("/backoffice/rides/not-an-id/").status_code, 404)
        self.assertEqual(self.client.get(f"/backoffice/rides/{ObjectId()}/").status_code, 404)

    def test_ex15_rides_pagination_returns_422_on_invalid_limit_or_skip(self):
        _, p_tok = self._add_passenger()
        self.api.credentials(HTTP_AUTHORIZATION=f"Bearer {p_tok}")
        self.assertEqual(self.api.get("/api/v1/rides?limit=abc").status_code, 422)
        self.assertEqual(self.api.get("/api/v1/rides?skip=-1").status_code, 422)

    def test_ex16_ride_rating_validation_and_24h_edit_window(self):
        p_id, p_tok = self._add_passenger()
        d_id, _ = self._add_driver(coords=[10.8261, 35.7643])
        rid = ObjectId()
        self.db.rides.insert_one({
            "_id": rid,
            "passenger_id": p_id,
            "driver_id": d_id,
            "status": "TERMINEE",
            "origin": MONASTIR,
            "destination": SOUSSE,
            "amount_millimes": 5000,
            "finished_at": datetime.now(timezone.utc),
            "created_at": datetime.now(timezone.utc),
        })

        self.api.credentials(HTTP_AUTHORIZATION=f"Bearer {p_tok}")
        self.assertEqual(self.api.post(f"/api/v1/rides/{rid}/rating", {"rating": True}, format="json").status_code, 422)
        self.assertEqual(
            self.api.post(f"/api/v1/rides/{rid}/rating", {"rating": 5, "comment": "x" * 201}, format="json").status_code,
            422,
        )
        self.assertEqual(
            self.api.post(f"/api/v1/rides/{rid}/rating", {"rating": 5, "comment": "Très bien"}, format="json").status_code,
            200,
        )

        old_dt = datetime.now(timezone.utc) - timedelta(hours=25)
        self.db.rides.update_one({"_id": rid}, {"$set": {"finished_at": old_dt, "rating_updated_at": old_dt}})
        self.assertEqual(
            self.api.post(f"/api/v1/rides/{rid}/rating", {"rating": 4}, format="json").status_code,
            409,
        )

    @override_settings(ADMIN_2FA_ENABLED=True)
    def test_backoffice_hardening_post_logout_csv_and_2fa_preauth(self):
        tok_sup, _ = self._make_admin_session(profile="Support", email="sup2@koursa.test")
        self.client.cookies["admin_token"] = tok_sup
        self.assertEqual(self.client.get("/backoffice/documents/DRV-001/1/review/").status_code, 403)
        self.assertEqual(self.client.get("/backoffice/export/rides.csv").status_code, 403)

        tok_chef, secret = self._make_admin_session(profile="Complet", email="chef3@koursa.test")
        self.db.rides.insert_one({
            "_id": ObjectId(),
            "status": "TERMINEE",
            "origin": {"label": "=CMD|'/C calc'!A0"},
            "destination": {"label": "Sousse"},
            "amount_millimes": 5000,
            "created_at": datetime.now(timezone.utc),
        })
        self.client.cookies["admin_token"] = tok_chef
        csv_resp = self.client.get("/backoffice/export/rides.csv")
        self.assertEqual(csv_resp.status_code, 200)
        csv_body = (
            csv_resp.getvalue().decode("utf-8")
            if getattr(csv_resp, "streaming", False)
            else csv_resp.content.decode("utf-8")
        )
        self.assertIn("'=CMD|'/C calc'!A0", csv_body)

        # Logout révoque effectivement admin_sessions en base
        self.client.post("/backoffice/logout/")
        self.assertIsNone(admin_repo.get_admin_session(tok_chef))

        # API verify-2fa et Backoffice step=2 refusés sans jeton/cookie de pré-authentification
        otp = admin_repo.totp_code(secret)
        api_res = self.api.post(
            "/api/v1/admin/auth/verify-2fa",
            {"email": "chef3@koursa.test", "otp": otp},
            format="json",
        )
        self.assertEqual(api_res.status_code, 401)

        self.client.cookies.clear()
        bo_res = self.client.post(
            "/backoffice/login/",
            {"step": "2", "email": "chef3@koursa.test", "otp": otp},
        )
        self.assertNotIn("admin_token", bo_res.cookies)
