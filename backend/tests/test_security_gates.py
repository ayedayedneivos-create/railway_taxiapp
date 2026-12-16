"""Garde-fous de sécurité : back-office, API admin, en-tête de développement (opusplan SEC-1/SEC-2)."""
from unittest import mock

from django.test import SimpleTestCase, override_settings

from apps.accounts.authentication import MongoSessionAuthentication


class BackofficeGateTests(SimpleTestCase):
    def test_dashboard_redirects_without_cookie(self):
        resp = self.client.get("/backoffice/")
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(resp["Location"].endswith("/backoffice/login/"))

    def test_login_page_is_public(self):
        with mock.patch("backoffice.middleware.get_admin_session") as gate:
            resp = self.client.get("/backoffice/login/")
            gate.assert_not_called()
        self.assertNotEqual(resp.status_code, 302)

    def test_invalid_token_redirects(self):
        with mock.patch("backoffice.middleware.get_admin_session", return_value=None):
            self.client.cookies["admin_token"] = "forged"
            resp = self.client.get("/backoffice/drivers/")
        self.assertEqual(resp.status_code, 302)


class AdminApiGateTests(SimpleTestCase):
    def test_admin_dashboard_requires_token(self):
        resp = self.client.get("/api/v1/admin/dashboard")
        self.assertEqual(resp.status_code, 401)  # pas d'identifiants : DRF renvoie 401 (challenge Bearer)

    def test_admin_dashboard_rejects_unknown_token(self):
        with mock.patch("apps.admin_api.permissions.get_admin_session", return_value=None):
            resp = self.client.get("/api/v1/admin/dashboard", HTTP_X_ADMIN_TOKEN="nope")
        self.assertEqual(resp.status_code, 401)  # jeton refusé : 401 exact (TST-13)

    def test_login_response_has_no_demo_hint(self):
        user = {"email": "a@b.test"}
        with mock.patch("apps.admin_api.views.verify_admin_login", return_value=(user, None)), \
             mock.patch("apps.admin_api.views.create_admin_preauth", return_value="pre-tok"):
            resp = self.client.post("/api/v1/admin/auth/login", {"email": "a@b.test", "password": "x"},
                                    content_type="application/json")
        self.assertEqual(resp.status_code, 200)
        self.assertNotIn("hint", resp.json())


class DevHeaderGateTests(SimpleTestCase):
    def _request(self, dev_phone="+21655000000"):
        req = mock.Mock()
        req.headers = {"X-Dev-Phone": dev_phone} if dev_phone else {}
        req.path = "/api/v1/me"
        return req

    @override_settings(DEBUG=True, DEV_OTP_ENABLED=False)
    def test_dev_header_ignored_when_dev_otp_disabled(self):
        with mock.patch("persistence.repositories.accounts_repo.find_user_by_phone") as finder:
            result = MongoSessionAuthentication().authenticate(self._request())
            finder.assert_not_called()
        self.assertIsNone(result)

    @override_settings(DEBUG=True, DEV_OTP_ENABLED=True)
    def test_dev_header_ignored_even_when_dev_otp_enabled(self):
        with mock.patch("persistence.repositories.accounts_repo.find_user_by_phone") as finder:
            result = MongoSessionAuthentication().authenticate(self._request())
            finder.assert_not_called()
        self.assertIsNone(result)
