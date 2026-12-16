"""
Vérification RÉELLE de la signature des jetons Google par google-auth (aucune simulation de `_verify_signature`) :
on signe de vrais JWT RS256 avec une clé de test et on fournit le certificat correspondant à la place de celui de Google.
Prouve que signature, expiration, émetteur, audience et e-mail vérifié sont bien contrôlés côté serveur.
"""
import time
from datetime import datetime, timedelta, timezone
from unittest import mock

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from django.test import SimpleTestCase, override_settings
from google.auth import crypt, jwt

from apps.accounts.google_auth import verify_google_id_token
from domain.exceptions import GoogleAuthNotConfigured, GoogleTokenInvalid

CLIENT_ID = "123456789-test.apps.googleusercontent.com"


def _make_key_and_cert():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "test")])
    now = datetime.now(timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(1).not_valid_before(now - timedelta(days=1)).not_valid_after(now + timedelta(days=30)).sign(key, hashes.SHA256()))
    key_pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    return key_pem, cert.public_bytes(serialization.Encoding.PEM).decode()


KEY_PEM, CERT_PEM = _make_key_and_cert()
OTHER_KEY_PEM, _ = _make_key_and_cert()


def token(payload_over=None, key_pem=KEY_PEM):
    now = int(time.time())
    payload = {"iss": "https://accounts.google.com", "aud": CLIENT_ID, "sub": "1234567890", "email": "ali@example.com",
               "email_verified": True, "name": "Ali Ben Salah", "iat": now, "exp": now + 3600, **(payload_over or {})}
    signer = crypt.RSASigner.from_string(key_pem, "k1")
    return jwt.encode(signer, payload).decode()


@override_settings(GOOGLE_OAUTH_CLIENT_IDS=[CLIENT_ID])
class RealSignatureTests(SimpleTestCase):
    def setUp(self):
        p = mock.patch("google.oauth2.id_token._fetch_certs", return_value={"k1": CERT_PEM})
        p.start()
        self.addCleanup(p.stop)

    def test_valid_token_is_accepted(self):
        out = verify_google_id_token(token())
        self.assertEqual((out["sub"], out["email"]), ("1234567890", "ali@example.com"))

    def test_token_signed_with_another_key_is_refused(self):
        with self.assertRaises(GoogleTokenInvalid):
            verify_google_id_token(token(key_pem=OTHER_KEY_PEM))

    def test_tampered_payload_is_refused(self):
        t = token()
        head, payload, sig = t.split(".")
        forged = ".".join([head, payload[:-3] + ("AAA" if not payload.endswith("AAA") else "BBB"), sig])
        with self.assertRaises(GoogleTokenInvalid):
            verify_google_id_token(forged)

    def test_expired_token_is_refused(self):
        past = int(time.time()) - 7200
        with self.assertRaises(GoogleTokenInvalid):
            verify_google_id_token(token({"iat": past - 100, "exp": past}))

    def test_token_for_another_application_is_refused(self):
        with self.assertRaises(GoogleTokenInvalid):
            verify_google_id_token(token({"aud": "autre.apps.googleusercontent.com"}))

    def test_wrong_issuer_is_refused(self):
        with self.assertRaises(GoogleTokenInvalid):
            verify_google_id_token(token({"iss": "https://evil.example"}))

    def test_unverified_email_is_refused(self):
        with self.assertRaises(GoogleTokenInvalid):
            verify_google_id_token(token({"email_verified": False}))

    def test_garbage_and_empty_values_are_refused(self):
        for bad in ("", None, "abc", "a.b.c" * 20, 12345):
            with self.assertRaises(GoogleTokenInvalid):
                verify_google_id_token(bad)

    @override_settings(GOOGLE_OAUTH_CLIENT_IDS=[])
    def test_without_configured_client_id_nothing_is_accepted(self):
        with self.assertRaises(GoogleAuthNotConfigured):
            verify_google_id_token(token())
