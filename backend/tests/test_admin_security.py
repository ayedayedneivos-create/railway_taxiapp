"""Sécurité admin (NVplan A6) : TOTP RFC 6238, mots de passe hachés, sessions hachées, RBAC, CSRF, cookie."""
import time
from unittest import mock

import mongomock
from django.test import Client, SimpleTestCase

from persistence.repositories import admin_repo
from persistence.repositories.admin_repo import (
    check_password, create_admin, has_right, make_password, totp_code, verify_admin_2fa,
    verify_admin_login, verify_totp, get_admin_session, revoke_admin_session,
)

RFC_SECRET = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"  # « 12345678901234567890 » en base32


class TotpTests(SimpleTestCase):
    def test_rfc6238_vectors_6_digits(self):
        self.assertEqual(totp_code(RFC_SECRET, at=59), "287082")
        self.assertEqual(totp_code(RFC_SECRET, at=1111111109), "081804")

    def test_accepts_current_code_and_adjacent_step(self):
        now = time.time()
        self.assertTrue(verify_totp(RFC_SECRET, totp_code(RFC_SECRET, at=now)))
        self.assertTrue(verify_totp(RFC_SECRET, totp_code(RFC_SECRET, at=now - 30)))

    def test_rejects_wrong_or_malformed_codes(self):
        current = totp_code(RFC_SECRET)
        wrong = "000000" if current != "000000" else "111111"
        self.assertFalse(verify_totp(RFC_SECRET, wrong))
        self.assertFalse(verify_totp(RFC_SECRET, "12345"))
        self.assertFalse(verify_totp(RFC_SECRET, "abcdef"))

    def test_fixed_demo_code_is_no_longer_accepted(self):
        # Instant RFC figé (at=59 → code valide 287082 != 123456) : assertion inconditionnelle (TST-13).
        with mock.patch("persistence.repositories.admin_repo.time.time", return_value=59.0):
            self.assertFalse(verify_totp(RFC_SECRET, "123456"))


class RbacTests(SimpleTestCase):
    def test_support_cannot_examine_documents_or_suspend(self):
        self.assertFalse(has_right("Support", "examine_docs"))
        self.assertFalse(has_right("Support", "suspend_accounts"))
        self.assertTrue(has_right("Support", "handle_complaints"))

    def test_exploitation_supervises_incidents_only(self):
        self.assertTrue(has_right("Exploitation", "supervise_incidents"))
        self.assertFalse(has_right("Exploitation", "handle_complaints"))

    def test_unknown_profile_has_no_rights(self):
        self.assertFalse(has_right("Inconnu", "examine_docs"))
        self.assertFalse(has_right("", "view_sensitive"))


class PasswordTests(SimpleTestCase):
    def test_passwords_are_hashed_not_stored_plain(self):
        h = make_password("Très-Secret-2026!")
        self.assertNotIn("Très-Secret-2026!", h)
        self.assertTrue(check_password("Très-Secret-2026!", h))
        self.assertFalse(check_password("autre", h))


class AdminFlowTests(SimpleTestCase):
    """Flux complet sur MongoDB simulée : création, connexion, 2FA, session hachée, révocation."""

    def setUp(self):
        self.db = mongomock.MongoClient().taxim_admin_test
        patcher = mock.patch.object(admin_repo, "get_db", return_value=self.db)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_full_login_flow_and_hashed_session(self):
        secret = create_admin("admin@exemple.test", "Mot-de-passe-tres-long-1", "Test", "Complet")
        self.assertTrue(secret)

        user, err = verify_admin_login("admin@exemple.test", "Mot-de-passe-tres-long-1")
        self.assertIsNone(err)
        self.assertNotIn("Mot-de-passe-tres-long-1", str(self.db.admin_users.find_one()))

        session, err = verify_admin_2fa("admin@exemple.test", totp_code(secret))
        self.assertIsNone(err)
        token = session["token"]
        stored = self.db.admin_sessions.find_one()
        self.assertNotIn(token, str(stored), "le jeton clair ne doit jamais être stocké")

        self.assertEqual(get_admin_session(token)["profile"], "Complet")
        revoke_admin_session(token)
        self.assertIsNone(get_admin_session(token))

    def test_wrong_password_and_wrong_otp_are_refused(self):
        secret = create_admin("b@exemple.test", "Mot-de-passe-tres-long-2", "B", "Support")
        self.assertIsNotNone(verify_admin_login("b@exemple.test", "mauvais")[1])
        self.assertIsNotNone(verify_admin_2fa("b@exemple.test", "000000" if totp_code(secret) != "000000" else "111111")[1])

    def test_duplicate_admin_refused(self):
        create_admin("c@exemple.test", "Mot-de-passe-tres-long-3", "C", "Complet")
        with self.assertRaises(ValueError):
            create_admin("c@exemple.test", "Mot-de-passe-tres-long-3", "C", "Complet")


class AdminApiRbacTests(SimpleTestCase):
    def _session(self, profile):
        return {"email": "x@y.test", "profile": profile, "token_hash": "h"}

    def test_support_session_cannot_approve_a_driver(self):
        with mock.patch("apps.admin_api.permissions.get_admin_session", return_value=self._session("Support")):
            resp = self.client.post("/api/v1/admin/drivers/DRV-002/approve", {}, content_type="application/json",
                                    HTTP_X_ADMIN_TOKEN="t")
        self.assertEqual(resp.status_code, 403)


class BackofficeCsrfAndCookieTests(SimpleTestCase):
    def test_post_without_csrf_token_is_refused(self):
        client = Client(enforce_csrf_checks=True)
        session = {"email": "x@y.test", "profile": "Complet", "token_hash": "h"}
        with mock.patch("backoffice.middleware.get_admin_session", return_value=session):
            client.cookies["admin_token"] = "t"
            resp = client.post("/backoffice/drivers/DRV-002/action/", {"action": "approve"})
        self.assertEqual(resp.status_code, 403)

    def test_login_sets_httponly_admin_cookie(self):
        session = {"token": "tok123", "email": "x@y.test", "name": "X", "profile": "Complet"}
        with mock.patch("backoffice.views.verify_admin_login", return_value=({"email": "x@y.test"}, None)), \
             mock.patch("backoffice.views.verify_admin_2fa", return_value=(session, None)):
            resp = self.client.post("/backoffice/login/", {"action": "verify-2fa", "email": "x@y.test", "otp": "123456"})
        self.assertTrue(resp.cookies["admin_token"]["httponly"])
        self.assertEqual(resp.cookies["admin_token"]["samesite"], "Lax")
