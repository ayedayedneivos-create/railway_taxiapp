"""
Inscription / connexion Google, dossier Chauffeur, validation administrative, notifications, contrôle d'accès.
Base mongomock (aucune donnée réelle touchée), jetons Google SIMULÉS (la vérification de signature est remplacée),
fichiers dans un dossier temporaire. Aucun appel réseau.
"""
import io
import json
import os
import shutil
import tempfile
from datetime import datetime, timedelta, timezone
from unittest import mock

import mongomock
from bson import ObjectId
from django.test import Client, SimpleTestCase, override_settings
from django.core.files.uploadedfile import SimpleUploadedFile
from PIL import Image

from domain import driver_application as da
from domain.services import dispatch_service
from persistence.repositories import accounts_repo, admin_repo

CLIENT_ID = "123456789-test.apps.googleusercontent.com"
NOW = datetime.now(timezone.utc)


def claims(sub="g-1", email="ali@example.com", verified=True, aud=CLIENT_ID, iss="https://accounts.google.com", **extra):
    return {"sub": sub, "email": email, "email_verified": verified, "aud": aud, "iss": iss,
            "name": "Ali Ben Salah", "given_name": "Ali", "family_name": "Ben Salah", "picture": "https://lh3.example/p.jpg", **extra}


def image_bytes(fmt="PNG", size=(90, 90)):
    buf = io.BytesIO()
    Image.frombytes("RGB", size, os.urandom(size[0] * size[1] * 3)).save(buf, fmt)
    return buf.getvalue()


PDF = b"%PDF-1.4\n" + b"0" * 1500 + b"\n%%EOF\n"
PERSONAL = {"first_name": "Ali", "last_name": "Ben Salah", "phone": "22 123 456", "address": "12 rue de la Corniche, Monastir",
            "birth_date": "1988-06-15", "id_number": "08123456"}
VEHICLE = {"brand": "Peugeot", "model": "301", "year": "2021", "color": "Jaune", "plate": "123 TUN 4567", "vehicle_type": "standard", "seats": "4"}


@override_settings(GOOGLE_OAUTH_CLIENT_IDS=[CLIENT_ID], DEV_OTP_ENABLED=True, DEBUG=True)
class Base(SimpleTestCase):
    def setUp(self):
        self.db = mongomock.MongoClient().taxim_reg_test
        for target, value in (("persistence.mongodb._db", self.db),):
            p = mock.patch(target, value)
            p.start()
            self.addCleanup(p.stop)
        accounts_repo._auth_indexes_ready = False
        accounts_repo.ensure_auth_indexes()
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        ctx = override_settings(DRIVER_DOCS_DIR=self.tmp)
        ctx.enable()
        self.addCleanup(ctx.disable)
        self.client = Client()

    # ── aides ────────────────────────────────────────────────────────────────────
    def google(self, role, **kw):
        c = claims(**{k: v for k, v in kw.items() if k in ("sub", "email", "verified", "aud", "iss")})
        with mock.patch("apps.accounts.google_auth._verify_signature", return_value=c):
            return self.client.post("/api/v1/auth/google", json.dumps({"id_token": "x" * 40, "role": role, "device_id": "t", "platform": "android"}),
                                    content_type="application/json")

    def login(self, role, **kw):
        r = self.google(role, **kw)
        self.assertEqual(r.status_code, 200, r.content)
        body = r.json()
        return body, {"HTTP_AUTHORIZATION": f"Bearer {body['token']}"}

    def api(self, method, path, auth, data=None, multipart=None):
        fn = getattr(self.client, method)
        if multipart is not None:
            return fn(path, multipart, **auth)
        return fn(path, json.dumps(data) if data is not None else None, content_type="application/json", **auth)

    def fill_driver(self, auth, upload_all=True):
        r = self.api("post", "/api/v1/driver/application", auth, {"personal": PERSONAL, "vehicle": VEHICLE})
        self.assertEqual(r.status_code, 200, r.content)
        if upload_all:
            for d in da.__dict__.get("_x", []):
                pass
            app = self.api("get", "/api/v1/driver/application", auth).json()
            for doc in app["documents"]:
                data = {"doc_id": doc["id"], "file": SimpleUploadedFile("scan.png", image_bytes(), content_type="image/png")}
                if doc["dated"]:
                    data["expires"] = (NOW + timedelta(days=400)).strftime("%Y-%m-%d")
                up = self.api("post", "/api/v1/driver/application/documents", auth, multipart=data)
                self.assertEqual(up.status_code, 201, up.content)

    def new_driver(self, **kw):
        body, auth = self.login("driver", **kw)
        return body, auth, body["user"]["id"]

    def admin_cookie(self, profile="Complet", name="Admin Test"):
        secret = admin_repo.create_admin(f"{profile.lower()}@t.test", "pw-test-123", name, profile)
        session, err = admin_repo.verify_admin_2fa(f"{profile.lower()}@t.test", admin_repo.totp_code(secret))
        self.assertIsNone(err)
        c = Client()
        c.cookies["admin_token"] = session["token"]
        c.cookies["admin_name"] = name
        return c


# ═════ Connexion / inscription Google ══════════════════════════════════════════════════════════════════════════
class GoogleAuthTests(Base):
    @override_settings(GOOGLE_OAUTH_CLIENT_IDS=[])
    def test_not_configured_is_explicit(self):
        r = self.google("passenger")
        self.assertEqual((r.status_code, r.json()["error"]), (503, "GOOGLE_AUTH_NOT_CONFIGURED"))

    def test_invalid_signature_or_expired_token_is_refused(self):
        with mock.patch("apps.accounts.google_auth._verify_signature", side_effect=ValueError("bad")):
            r = self.client.post("/api/v1/auth/google", json.dumps({"id_token": "x" * 40, "role": "passenger"}), content_type="application/json")
        self.assertEqual((r.status_code, r.json()["error"]), (401, "GOOGLE_TOKEN_INVALID"))
        self.assertEqual(self.db.users.count_documents({}), 0)

    def test_wrong_audience_issuer_or_unverified_email_are_refused(self):
        for kw in ({"aud": "autre-app.apps.googleusercontent.com"}, {"iss": "https://evil.example"}, {"verified": False}):
            r = self.google("passenger", **kw)
            self.assertEqual(r.status_code, 401, kw)
        self.assertEqual(self.db.users.count_documents({}), 0)

    def test_missing_or_unknown_role_is_refused(self):
        self.assertEqual(self.google("admin").status_code, 400)
        self.assertEqual(self.google("").status_code, 400)

    def test_new_passenger_is_created_active_and_admin_is_notified_with_a_link(self):
        body, _ = self.login("passenger")
        self.assertTrue(body["created"])
        u = body["user"]
        self.assertEqual((u["role"], u["email"], u["status"], u["auth_provider"]), ("passenger", "ali@example.com", "active", "google"))
        self.assertEqual(self.db.driver_profiles.count_documents({}), 0)   # aucun document administratif pour un passager
        alert = self.db.system_alerts.find_one({"kind": "inscription"})
        self.assertEqual(alert["text"], "Nouveau Passager inscrit sur Koursa.")
        self.assertEqual(alert["link"], f"/backoffice/passengers/{u['id']}/")
        self.assertFalse(alert["read"])

    def test_returning_user_is_logged_in_without_duplicate_or_second_notification(self):
        first, _ = self.login("passenger")
        again, _ = self.login("passenger")
        self.assertFalse(again["created"])
        self.assertEqual(again["user"]["id"], first["user"]["id"])
        self.assertEqual(self.db.users.count_documents({}), 1)
        self.assertEqual(self.db.system_alerts.count_documents({"kind": "inscription"}), 1)

    def test_same_email_with_another_google_id_never_creates_a_duplicate(self):
        first, _ = self.login("passenger", sub="g-1")
        other, _ = self.login("passenger", sub="g-2", email="ALI@Example.com")   # même e-mail, casse différente
        self.assertEqual(other["user"]["id"], first["user"]["id"])
        self.assertEqual(self.db.users.count_documents({}), 1)

    def test_unique_index_blocks_duplicate_emails_even_under_a_race(self):
        accounts_repo.ensure_auth_indexes()
        a, created_a = accounts_repo.create_google_user(role="passenger", email="x@y.z", google_sub="s1", first_name="A")
        b, created_b = accounts_repo.create_google_user(role="passenger", email="X@Y.Z", google_sub="s2", first_name="B")
        self.assertTrue(created_a)
        self.assertFalse(created_b)
        self.assertEqual(a["_id"], b["_id"])

    def test_same_gmail_gets_a_separate_driver_account_and_never_changes_the_passenger_role(self):
        p, _ = self.login("passenger", sub="p1", email="p@example.com")
        d, _ = self.login("driver", sub="p1", email="p@example.com")        # même Gmail, profil Chauffeur choisi
        self.assertTrue(d["created"])
        self.assertEqual((p["user"]["role"], d["user"]["role"]), ("passenger", "driver"))
        self.assertNotEqual(p["user"]["id"], d["user"]["id"])
        self.assertEqual(d["user"]["application_status"], "DRAFT")           # le formulaire Chauffeur s'ouvre
        self.assertFalse(d["role_mismatch"])
        self.assertEqual(self.db.driver_profiles.count_documents({}), 1)
        # le compte Passager n'a pas bougé et chaque profil retrouve SON compte (aucun doublon)
        p2, _ = self.login("passenger", sub="p1", email="p@example.com")
        d2, _ = self.login("driver", sub="p1", email="p@example.com")
        self.assertEqual((p2["user"]["id"], d2["user"]["id"]), (p["user"]["id"], d["user"]["id"]))
        self.assertEqual((p2["user"]["role"], d2["user"]["role"]), ("passenger", "driver"))
        self.assertFalse(p2["created"] or d2["created"])
        self.assertEqual(self.db.users.count_documents({}), 2)

    def test_driver_account_opens_for_a_gmail_that_is_already_a_passenger_then_full_validation_flow(self):
        self.login("passenger", sub="p1", email="p@example.com")
        d, auth = self.login("driver", sub="p1", email="p@example.com")
        uid = d["user"]["id"]
        self.assertEqual(self.api("get", "/api/v1/driver/application", auth).json()["status"], "DRAFT")
        self.fill_driver(auth)
        self.assertEqual(self.api("post", "/api/v1/driver/application/submit", auth, {}).status_code, 200)
        admin = self.admin_cookie()
        alerts = admin.get("/backoffice/alerts/").content.decode()
        self.assertIn("Nouveau Chauffeur inscrit. Son dossier est en attente de validation.", alerts)
        self.assertIn(f"/backoffice/drivers/{uid}/", alerts)
        for i in range(10):
            admin.post(f"/backoffice/documents/{uid}/{i}/review/", {"decision": "APPROUVE"})
        admin.post(f"/backoffice/drivers/{uid}/action/", {"action": "approve"})
        self.assertEqual(self.login("driver", sub="p1", email="p@example.com")[0]["user"]["application_status"], "APPROVED")
        self.assertEqual(self.api("post", "/api/v1/driver/status", auth, {"availability": "DISPONIBLE"}).status_code, 200)

    def test_phone_login_cannot_switch_the_role_of_a_google_account(self):
        body, _ = self.login("passenger", sub="p1", email="p@example.com")
        self.db.users.update_one({"_id": ObjectId(body["user"]["id"])}, {"$set": {"phone": "+21699111222"}})
        r = self.client.post("/api/v1/auth/session", json.dumps({"dev_phone": "+21699111222", "role": "driver"}), content_type="application/json")
        self.assertEqual(r.json()["user"]["role"], "passenger")

    def test_suspended_account_is_refused(self):
        body, _ = self.login("passenger")
        self.db.users.update_one({"_id": ObjectId(body["user"]["id"])}, {"$set": {"status": "suspended"}})
        self.assertEqual(self.google("passenger").status_code, 403)


# ═════ Dossier Chauffeur ══════════════════════════════════════════════════════════════════════════════════════
class DriverApplicationTests(Base):
    def test_new_driver_starts_in_draft_with_an_empty_dossier_and_no_notification_yet(self):
        body, auth, uid = self.new_driver()
        self.assertEqual((body["user"]["role"], body["user"]["application_status"]), ("driver", "DRAFT"))
        prof = self.db.driver_profiles.find_one({"user_id": ObjectId(uid)})
        self.assertFalse(prof["enabled"])
        docs = self.db.driver_compliance.find_one({"driver_id": uid})["docs"]
        self.assertEqual(len(docs), 10)
        self.assertTrue(all(d["status"] == "MANQUANT" and not d["submitted"] for d in docs))
        self.assertEqual(self.db.system_alerts.count_documents({"kind": "dossier", "user_id": {"$exists": True}}), 0)

    def test_draft_saves_valid_fields_and_reports_invalid_ones(self):
        _, auth, _ = self.new_driver()
        r = self.api("post", "/api/v1/driver/application", auth, {"personal": {"first_name": "Ali", "phone": "123"}, "vehicle": {"year": "1850", "seats": "4"}})
        body = r.json()
        self.assertEqual(r.status_code, 200)
        self.assertIn("phone", body["errors"]["personal"])
        self.assertIn("year", body["errors"]["vehicle"])
        self.assertEqual(body["application"]["personal"]["first_name"], "Ali")
        self.assertEqual(body["application"]["vehicle"]["seats"], 4)

    def test_incomplete_dossier_can_be_submitted_and_the_admin_is_notified(self):
        """Champs ou photos manquants : l'envoi reste possible ; l'administration voit ce qui manque et décide."""
        body, auth, uid = self.new_driver()
        app = self.api("get", "/api/v1/driver/application", auth).json()
        self.assertTrue(app["can_submit"])                                  # bouton « Envoyer » actif même dossier vide
        self.assertEqual(len(app["missing"]["documents"]), 10)              # le manque reste signalé à titre d'information
        # quelques champs seulement, une seule photo
        self.api("post", "/api/v1/driver/application", auth, {"personal": {"first_name": "Ali", "last_name": "Ben Salah"}, "vehicle": {"plate": "123 TUN 4567"}})
        self.api("post", "/api/v1/driver/application/documents", auth, multipart={"doc_id": 0, "file": SimpleUploadedFile("cin.png", image_bytes())})
        r = self.api("post", "/api/v1/driver/application/submit", auth, {})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["application"]["status"], "PENDING_REVIEW")
        self.assertIn("Votre dossier a été envoyé avec succès", r.json()["message"])
        alert = self.db.system_alerts.find_one({"kind": "dossier", "user_id": uid})
        self.assertEqual(alert["text"], "Nouveau Chauffeur inscrit. Son dossier est en attente de validation.")
        self.assertEqual(alert["link"], f"/backoffice/drivers/{uid}/")
        # pièces : la photo envoyée est « en examen », les absentes restent « manquantes » (pas de faux « en examen »)
        docs = {d["id"]: d["status"] for d in self.db.driver_compliance.find_one({"driver_id": uid})["docs"]}
        self.assertEqual(docs[0], "EN_EXAMEN")
        self.assertTrue(all(s == "MANQUANT" for i, s in docs.items() if i != 0))
        # l'administration voit la fiche partielle
        admin = self.admin_cookie()
        fiche = admin.get(f"/backoffice/drivers/{uid}/")
        self.assertEqual(fiche.status_code, 200)
        self.assertIn("Ben Salah", fiche.content.decode())
        self.assertIn("123 TUN 4567", fiche.content.decode())
        self.assertIn("Nouveau Chauffeur inscrit", admin.get("/backoffice/alerts/").content.decode())

    def test_completely_empty_dossier_can_also_be_submitted_without_crashing(self):
        _, auth, uid = self.new_driver()
        r = self.api("post", "/api/v1/driver/application/submit", auth, {})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(self.db.driver_profiles.find_one({"user_id": ObjectId(uid)})["application_status"], "PENDING_REVIEW")
        self.assertEqual(self.db.system_alerts.count_documents({"kind": "dossier", "user_id": uid}), 1)
        self.assertEqual(self.admin_cookie().get(f"/backoffice/drivers/{uid}/").status_code, 200)

    def test_admin_decisions_on_an_incomplete_dossier(self):
        auth, uid = None, None
        _, auth, uid = self.new_driver()
        self.api("post", "/api/v1/driver/application/submit", auth, {})
        admin = self.admin_cookie()
        # valider un dossier dont les pièces ne sont pas approuvées reste refusé (règle de l'administration inchangée)
        admin.post(f"/backoffice/drivers/{uid}/action/", {"action": "approve"})
        self.assertEqual(self.db.driver_profiles.find_one({"user_id": ObjectId(uid)})["application_status"], "PENDING_REVIEW")
        self.assertEqual(self.api("post", "/api/v1/driver/status", auth, {"availability": "DISPONIBLE"}).status_code, 403)
        # l'administration peut demander des compléments, puis le chauffeur complète et renvoie
        admin.post(f"/backoffice/drivers/{uid}/action/", {"action": "more_info", "reason": "Ajoutez vos photos"})
        app = self.api("get", "/api/v1/driver/application", auth).json()
        self.assertEqual((app["status"], app["editable"], app["can_submit"]), ("MORE_INFORMATION_REQUIRED", True, True))
        self.fill_driver(auth)
        self.assertEqual(self.api("post", "/api/v1/driver/application/submit", auth, {}).status_code, 200)

    def test_a_submitted_dossier_still_cannot_be_modified_or_resubmitted(self):
        _, auth, _ = self.new_driver()
        self.assertEqual(self.api("post", "/api/v1/driver/application/submit", auth, {}).status_code, 200)
        self.assertEqual(self.api("post", "/api/v1/driver/application/submit", auth, {}).status_code, 409)
        self.assertFalse(self.api("get", "/api/v1/driver/application", auth).json()["can_submit"])

    def test_document_upload_validation(self):
        _, auth, uid = self.new_driver()
        url = "/api/v1/driver/application/documents"

        def up(content, name="a.png", doc_id=0, expires=None):
            data = {"doc_id": doc_id, "file": SimpleUploadedFile(name, content)}
            if expires:
                data["expires"] = expires
            return self.api("post", url, auth, multipart=data)

        self.assertEqual(up(b"hello world " * 200, "a.txt").status_code, 422)                       # format
        self.assertEqual(up(b"\x89PNG\r\n\x1a\n" + b"junk" * 600).status_code, 422)                  # PNG corrompu
        self.assertEqual(up(b"\xff\xd8\xff" + b"x" * 5000).status_code, 422)                         # JPEG corrompu
        self.assertEqual(up(b"%PDF-1.4 " + b"x" * 3000).status_code, 422)                            # PDF sans fin
        self.assertEqual(up(b"\x89PNG").status_code, 422)                                            # trop petit
        self.assertEqual(up(image_bytes(size=(1500, 1500))).status_code, 422)                        # > 5 Mo
        self.assertEqual(up(image_bytes(), doc_id=99).status_code, 422)                              # pièce inconnue
        self.assertEqual(up(image_bytes(), doc_id=2).status_code, 422)                               # pièce datée sans échéance
        past = (NOW - timedelta(days=3)).strftime("%Y-%m-%d")
        self.assertEqual(up(image_bytes(), doc_id=2, expires="pas-une-date").status_code, 422)       # date illisible
        self.assertEqual(up(image_bytes(), doc_id=5).status_code, 422)                               # carte grise : date obligatoire
        self.assertEqual(up(image_bytes(), doc_id=5, expires=(NOW + timedelta(days=300)).strftime("%Y-%m-%d")).status_code, 201)
        self.assertEqual(up(image_bytes(), doc_id=2, expires=past).status_code, 201)                 # date passée : l'administrateur juge le papier
        ok = up(image_bytes(), doc_id=0)
        self.assertEqual(ok.status_code, 201)
        self.assertTrue(up(PDF, "a.pdf", doc_id=1).status_code == 201)                               # PDF accepté
        self.assertEqual(self.api("post", url, auth, multipart={"doc_id": 0}).status_code, 422)       # pas de fichier
        stored = self.db.driver_compliance.find_one({"driver_id": uid})["docs"][0]
        self.assertEqual((stored["status"], stored["version"], stored["file"]["content_type"]), ("EN_EXAMEN", 1, "image/png"))
        self.assertTrue(os.path.isfile(os.path.join(self.tmp, uid, stored["file"]["stored_name"])))
        self.assertNotIn("stored_name", json.dumps(ok.json()))       # jamais de chemin de fichier côté client

    def test_file_type_comes_from_content_not_from_the_declared_name(self):
        _, auth, _ = self.new_driver()
        r = self.api("post", "/api/v1/driver/application/documents", auth,
                     multipart={"doc_id": 0, "file": SimpleUploadedFile("photo.exe", image_bytes("JPEG"), content_type="application/x-msdownload")})
        self.assertEqual(r.status_code, 201)
        self.assertEqual(r.json()["document"]["content_type"], "image/jpeg")

    def test_full_submission_sets_pending_review_notifies_admin_and_locks_the_dossier(self):
        body, auth, uid = self.new_driver()
        self.fill_driver(auth)
        r = self.api("post", "/api/v1/driver/application/submit", auth, {})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["application"]["status"], "PENDING_REVIEW")
        self.assertIn("Votre dossier a été envoyé avec succès", r.json()["message"])
        self.assertIn("en attente de validation par l'administration", r.json()["message"])
        prof = self.db.driver_profiles.find_one({"user_id": ObjectId(uid)})
        self.assertEqual((prof["application_status"], prof["enabled"]), ("PENDING_REVIEW", False))
        alert = self.db.system_alerts.find_one({"kind": "dossier", "user_id": uid})
        self.assertEqual(alert["text"], "Nouveau Chauffeur inscrit. Son dossier est en attente de validation.")
        self.assertEqual(alert["link"], f"/backoffice/drivers/{uid}/")
        # le chauffeur se reconnecte et voit son statut
        again, auth2 = self.login("driver")
        self.assertEqual(again["user"]["application_status"], "PENDING_REVIEW")
        self.assertEqual(self.api("get", "/api/v1/driver/application", auth2).json()["status"], "PENDING_REVIEW")
        # modification impossible pendant l'examen
        self.assertEqual(self.api("post", "/api/v1/driver/application", auth, {"personal": {"first_name": "X"}, "vehicle": {}}).status_code, 409)
        self.assertEqual(self.api("post", "/api/v1/driver/application/submit", auth, {}).status_code, 409)

    def test_driver_reads_only_his_own_document(self):
        _, auth_a, uid_a = self.new_driver(sub="a", email="a@example.com")
        _, auth_b, _ = self.new_driver(sub="b", email="b@example.com")
        self.api("post", "/api/v1/driver/application/documents", auth_a, multipart={"doc_id": 0, "file": SimpleUploadedFile("a.png", image_bytes())})
        self.assertEqual(self.api("get", "/api/v1/driver/application/documents/0/file", auth_a).status_code, 200)
        self.assertEqual(self.api("get", "/api/v1/driver/application/documents/0/file", auth_b).status_code, 404)
        self.assertEqual(self.client.get("/api/v1/driver/application/documents/0/file").status_code, 401)

    def test_stored_name_can_never_escape_the_private_folder(self):
        from persistence.repositories.driver_application_repo import document_file_path
        _, auth, uid = self.new_driver()
        secret = os.path.join(self.tmp, "secret.png")
        open(secret, "wb").write(image_bytes())
        self.db.driver_compliance.update_one({"driver_id": uid}, {"$set": {"docs.0.file": {"stored_name": "../secret.png", "content_type": "image/png"}}})
        self.assertIsNone(document_file_path(uid, 0))

    def test_legacy_fake_upload_endpoints_are_refused_for_new_accounts(self):
        _, auth, _ = self.new_driver()
        self.assertEqual(self.api("post", "/api/v1/driver/documents", auth, {"doc_id": 0, "file_name": "x.jpg"}).status_code, 409)
        self.assertEqual(self.api("post", "/api/v1/driver/dossier", auth, {"dossier_status": "VALIDE"}).status_code, 409)


# ═════ Accès chauffeur : seulement après validation ═══════════════════════════════════════════════════════════
class AccessControlTests(Base):
    def assert_blocked(self, auth):
        status = self.api("post", "/api/v1/driver/status", auth, {"availability": "DISPONIBLE"})
        self.assertEqual((status.status_code, status.json()["error"]), (403, "DRIVER_NOT_APPROVED"))
        loc = self.api("post", "/api/v1/driver/location", auth, {"lat": 35.77, "lon": 10.82})
        self.assertEqual(loc.status_code, 403)
        self.assertEqual(self.api("get", "/api/v1/offers/active", auth).status_code, 403)

    def test_draft_pending_rejected_and_more_info_drivers_have_no_driver_access(self):
        _, auth, uid = self.new_driver()
        self.assert_blocked(auth)                                                     # DRAFT
        for status in ("PENDING_REVIEW", "REJECTED", "MORE_INFORMATION_REQUIRED"):
            self.db.driver_profiles.update_one({"user_id": ObjectId(uid)}, {"$set": {"application_status": status}})
            self.assert_blocked(auth)
        self.assertEqual(self.api("get", "/api/v1/driver/application", auth).status_code, 200)   # mais il voit son dossier

    def test_passenger_cannot_use_driver_endpoints(self):
        _, auth = self.login("passenger")
        self.assertEqual(self.api("post", "/api/v1/driver/status", auth, {"availability": "DISPONIBLE"}).status_code, 403)
        self.assertEqual(self.api("get", "/api/v1/driver/application", auth).status_code, 403)
        self.assertEqual(self.api("post", "/api/v1/driver/application/submit", auth, {}).status_code, 403)

    def test_service_layer_also_refuses_unapproved_drivers(self):
        from domain.services.availability_service import set_driver_available
        from domain.exceptions import DriverNotApproved
        _, _, uid = self.new_driver()
        with self.assertRaises(DriverNotApproved):
            set_driver_available(uid)

    def test_dispatch_never_offers_a_ride_to_an_unapproved_driver(self):
        def driver(status):
            uid = ObjectId()
            prof = {"user_id": uid, "availability": "DISPONIBLE", "enabled": True,
                    "last_location": {"type": "Point", "coordinates": [10.826, 35.778], "captured_at": datetime.now(timezone.utc)}}
            if status:
                prof["application_status"] = status
            self.db.driver_profiles.insert_one(prof)
            return uid
        pending, rejected, approved, legacy = driver("PENDING_REVIEW"), driver("REJECTED"), driver("APPROVED"), driver(None)
        found, excluded = [], set()
        for _ in range(4):
            c = dispatch_service.nearest_eligible_driver(10.826, 35.778, excluded, datetime.now(timezone.utc))
            if not c:
                break
            found.append(c[1])
            excluded.add(str(c[1]))
        self.assertEqual(set(found), {approved, legacy})
        self.assertNotIn(pending, found)
        self.assertNotIn(rejected, found)


# ═════ Administration : fiche, pièces, décisions, notifications ══════════════════════════════════════════════
class AdminReviewTests(Base):
    def submitted_driver(self, **kw):
        _, auth, uid = self.new_driver(**kw)
        self.fill_driver(auth)
        self.assertEqual(self.api("post", "/api/v1/driver/application/submit", auth, {}).status_code, 200)
        return auth, uid

    def approve_all_docs(self, admin, uid):
        for i in range(10):
            admin.post(f"/backoffice/documents/{uid}/{i}/review/", {"decision": "APPROUVE"})

    def test_backoffice_pages_require_an_admin_session(self):
        _, uid = self.submitted_driver()
        for url in (f"/backoffice/drivers/{uid}/", f"/backoffice/drivers/{uid}/documents/0/file/", "/backoffice/alerts/"):
            r = Client().get(url)
            self.assertEqual((r.status_code, r["Location"]), (302, "/backoffice/login/"), url)

    def test_new_registrations_are_visible_in_the_existing_admin_site(self):
        _, uid = self.submitted_driver()
        passenger, _ = self.login("passenger", sub="p9", email="p9@example.com")
        admin = self.admin_cookie()
        alerts = admin.get("/backoffice/alerts/").content.decode()
        self.assertIn("Nouveau Chauffeur inscrit. Son dossier est en attente de validation.", alerts)
        self.assertIn("Nouveau Passager inscrit sur Koursa.", alerts)
        self.assertIn(f"/backoffice/drivers/{uid}/", alerts)
        self.assertIn(f"/backoffice/passengers/{passenger['user']['id']}/", alerts)
        self.assertIn("Ali", admin.get("/backoffice/drivers/").content.decode())
        fiche = admin.get(f"/backoffice/drivers/{uid}/").content.decode()
        for expected in ("Ali", "Ben Salah", "123 TUN 4567", "Peugeot", "ali@example.com", "08123456", "En attente de validation", "Carte grise"):
            self.assertIn(expected, fiche)
        self.assertIn("p9@example.com", admin.get(f"/backoffice/passengers/{passenger['user']['id']}/").content.decode())
        self.assertIn("p9@example.com", admin.get("/backoffice/passengers/").content.decode())

    def test_admin_views_and_downloads_the_real_file_and_each_access_is_audited(self):
        _, uid = self.submitted_driver()
        admin = self.admin_cookie()
        r = admin.get(f"/backoffice/drivers/{uid}/documents/0/file/")
        self.assertEqual((r.status_code, r["Content-Type"], r["X-Content-Type-Options"]), (200, "image/png", "nosniff"))
        self.assertTrue(b"".join(r.streaming_content).startswith(b"\x89PNG"))
        d = admin.get(f"/backoffice/drivers/{uid}/documents/0/file/?download=1")
        self.assertIn("attachment", d["Content-Disposition"])
        self.assertTrue(self.db.audit_events.find_one({"action": "Consultation pièce chauffeur"}))
        self.assertEqual(admin.get(f"/backoffice/drivers/{uid}/documents/99/file/").status_code, 404)

    def test_admin_without_the_examine_right_cannot_see_documents_or_decide(self):
        _, uid = self.submitted_driver()
        support = self.admin_cookie("Support", "Agent Support")
        self.assertEqual(support.get(f"/backoffice/drivers/{uid}/documents/0/file/").status_code, 403)
        self.assertEqual(support.post(f"/backoffice/drivers/{uid}/action/", {"action": "approve"}).status_code, 403)
        self.assertEqual(self.db.driver_profiles.find_one({"user_id": ObjectId(uid)})["application_status"], "PENDING_REVIEW")

    def test_approval_requires_every_document_then_activates_and_notifies_the_driver(self):
        auth, uid = self.submitted_driver()
        admin = self.admin_cookie(name="Admin Karim")
        early = admin.post(f"/backoffice/drivers/{uid}/action/", {"action": "approve"})
        self.assertIn("flash=", early["Location"])
        self.assertEqual(self.db.driver_profiles.find_one({"user_id": ObjectId(uid)})["application_status"], "PENDING_REVIEW")   # refus : pièces non approuvées
        self.approve_all_docs(admin, uid)
        done = admin.post(f"/backoffice/drivers/{uid}/action/", {"action": "approve"})
        self.assertIn("flash=", done["Location"])
        prof = self.db.driver_profiles.find_one({"user_id": ObjectId(uid)})
        self.assertEqual((prof["application_status"], prof["enabled"], prof["reviewed_by"]), ("APPROVED", True, "Admin Karim"))
        self.assertIsNotNone(prof["reviewed_at"])
        # notification au chauffeur, texte exact
        notifs = self.api("get", "/api/v1/me/notifications", auth).json()["notifications"]
        self.assertEqual(len(notifs), 1)
        self.assertEqual(notifs[0]["message"], da.APPROVED_MESSAGE)
        self.assertTrue(notifs[0]["message"].startswith("Félicitations ! Votre dossier a été validé par l'administration Koursa."))
        self.assertIn("Vous pouvez accéder à votre espace Chauffeur.", notifs[0]["message"])
        # audit : qui, quoi
        ev = self.db.audit_events.find_one({"action": "Décision dossier chauffeur (APPROVED)"})
        self.assertEqual((ev["user"], ev["target"]), ("Admin Karim", uid))
        # accès chauffeur ouvert
        self.assertEqual(self.api("post", "/api/v1/driver/status", auth, {"availability": "DISPONIBLE"}).status_code, 200)
        self.assertEqual(self.login("driver")[0]["user"]["application_status"], "APPROVED")
        self.assertEqual(self.api("post", "/api/v1/me/notifications/read", auth, {}).json()["marked"], 1)

    def test_reject_needs_a_reason_shows_it_to_the_driver_and_allows_a_corrected_resubmission(self):
        auth, uid = self.submitted_driver()
        admin = self.admin_cookie()
        admin.post(f"/backoffice/drivers/{uid}/action/", {"action": "reject", "reason": ""})
        self.assertEqual(self.db.driver_profiles.find_one({"user_id": ObjectId(uid)})["application_status"], "PENDING_REVIEW")
        admin.post(f"/backoffice/drivers/{uid}/action/", {"action": "reject", "reason": "Permis illisible"})
        app = self.api("get", "/api/v1/driver/application", auth).json()
        self.assertEqual((app["status"], app["reason"], app["editable"]), ("REJECTED", "Permis illisible", True))
        self.assertEqual(self.api("post", "/api/v1/driver/status", auth, {"availability": "DISPONIBLE"}).status_code, 403)
        self.assertIn("Permis illisible", self.api("get", "/api/v1/me/notifications", auth).json()["notifications"][0]["message"])
        # correction du document refusé puis renvoi
        up = self.api("post", "/api/v1/driver/application/documents", auth, multipart={
            "doc_id": 2, "expires": (NOW + timedelta(days=500)).strftime("%Y-%m-%d"), "file": SimpleUploadedFile("permis.png", image_bytes())})
        self.assertEqual((up.status_code, up.json()["document"]["version"]), (201, 2))
        again = self.api("post", "/api/v1/driver/application/submit", auth, {})
        self.assertEqual(again.status_code, 200)
        self.assertEqual(again.json()["application"]["status"], "PENDING_REVIEW")
        self.assertEqual(self.db.system_alerts.count_documents({"kind": "dossier", "user_id": uid}), 2)      # inscription + renvoi

    def test_more_information_required_flow(self):
        auth, uid = self.submitted_driver()
        admin = self.admin_cookie()
        admin.post(f"/backoffice/drivers/{uid}/action/", {"action": "more_info", "reason": "Merci d'ajouter la visite technique récente"})
        app = self.api("get", "/api/v1/driver/application", auth).json()
        self.assertEqual((app["status"], app["editable"]), ("MORE_INFORMATION_REQUIRED", True))
        self.assertIn("visite technique", app["reason"])
        self.assertEqual(self.api("post", "/api/v1/driver/status", auth, {"availability": "DISPONIBLE"}).status_code, 403)
        note = self.api("get", "/api/v1/me/notifications?unread=1", auth).json()["notifications"][0]
        self.assertEqual(note["kind"], "dossier_more_information_required")


# ═════ Comptes de test existants (téléphone) ════════════════════════════════════════════════════════════════
class ExistingTestAccountsTests(Base):
    def test_existing_driver_without_status_field_keeps_working_and_no_data_is_modified(self):
        uid = ObjectId()
        self.db.users.insert_one({"_id": uid, "phone": "+21699000001", "role": "driver", "first_name": "Chauffeur Monastir", "status": "active"})
        before = {"user_id": uid, "availability": "HORS_LIGNE", "enabled": True, "docs_valid": True}
        self.db.driver_profiles.insert_one(dict(before))
        r = self.client.post("/api/v1/auth/session", json.dumps({"dev_phone": "+21699000001", "role": "driver"}), content_type="application/json")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["user"]["application_status"], "APPROVED")        # lu comme approuvé (aucun champ ajouté)
        auth = {"HTTP_AUTHORIZATION": f"Bearer {r.json()['token']}"}
        self.assertEqual(self.api("post", "/api/v1/driver/status", auth, {"availability": "DISPONIBLE"}).status_code, 200)
        prof = self.db.driver_profiles.find_one({"user_id": uid})
        self.assertNotIn("application_status", prof)
        self.assertEqual(da.effective_status(prof), "APPROVED")

    def test_existing_passenger_phone_login_still_works(self):
        uid = ObjectId()
        self.db.users.insert_one({"_id": uid, "phone": "+21698765432", "role": "passenger", "first_name": "Passager", "status": "active"})
        r = self.client.post("/api/v1/auth/session", json.dumps({"dev_phone": "+21698765432", "role": "passenger"}), content_type="application/json")
        self.assertEqual((r.status_code, r.json()["user"]["id"], r.json()["user"]["role"]), (200, str(uid), "passenger"))
        me = self.client.get("/api/v1/me", HTTP_AUTHORIZATION=f"Bearer {r.json()['token']}")
        self.assertEqual(me.status_code, 200)

    def test_google_account_without_phone_can_read_me(self):
        _, auth = self.login("passenger")
        me = self.api("get", "/api/v1/me", auth)
        self.assertEqual((me.status_code, me.json()["email"]), (200, "ali@example.com"))


# ═════ Règles de domaine ═══════════════════════════════════════════════════════════════════════════════════════
class DomainRulesTests(SimpleTestCase):
    def test_phone_normalization(self):
        self.assertEqual(da.normalize_phone("22 123 456"), "+21622123456")
        self.assertEqual(da.normalize_phone("+216 22 123 456"), "+21622123456")
        self.assertEqual(da.normalize_phone("00216 22123456"), "+21622123456")
        self.assertIsNone(da.normalize_phone("1234"))
        self.assertIsNone(da.normalize_phone("+33612345678"))

    def test_personal_validation_rules(self):
        ok, err = da.validate_personal(PERSONAL, today=datetime(2026, 11, 23).date())
        self.assertEqual(err, {})
        self.assertEqual(ok["phone"], "+21622123456")
        _, err = da.validate_personal({**PERSONAL, "birth_date": "2012-01-01"}, today=datetime(2026, 11, 23).date())
        self.assertIn("birth_date", err)                                               # mineur
        _, err = da.validate_personal({}, today=datetime(2026, 11, 23).date())
        self.assertEqual(set(err), set(da.PERSONAL_FIELDS))

    def test_vehicle_validation_rules(self):
        ok, err = da.validate_vehicle(VEHICLE, today=datetime(2026, 11, 23).date())
        self.assertEqual((err, ok["plate"], ok["seats"], ok["year"]), ({}, "123 TUN 4567", 4, 2021))
        _, err = da.validate_vehicle({**VEHICLE, "year": "2090", "seats": "30", "vehicle_type": "camion"}, today=datetime(2026, 11, 23).date())
        self.assertEqual(set(err), {"year", "seats", "vehicle_type"})

    def test_text_is_sanitized(self):
        self.assertEqual(da.clean_text("  Ali\x00 \n  Ben\t Salah  "), "Ali Ben Salah")
        self.assertEqual(len(da.clean_text("x" * 500, 80)), 80)

    def test_expiry_rules(self):
        today = datetime(2026, 11, 23).date()
        self.assertEqual(da.validate_expiry("2027-01-01", today), ("2027-01-01", None))
        self.assertIsNotNone(da.validate_expiry("2026-01-01", today)[1])
        self.assertIsNotNone(da.validate_expiry("", today)[1])
        self.assertIsNotNone(da.validate_expiry("2999-01-01", today)[1])

    def test_status_defaults(self):
        self.assertEqual(da.effective_status({"application_status": "REJECTED"}), "REJECTED")
        self.assertEqual(da.effective_status({"enabled": True}), "APPROVED")      # profil de test historique
        self.assertIsNone(da.effective_status(None))
        self.assertFalse(da.is_approved({"application_status": "DRAFT"}))
        self.assertEqual(set(da.ALL_STATUSES), {"DRAFT", "PENDING_REVIEW", "APPROVED", "REJECTED", "MORE_INFORMATION_REQUIRED"})
