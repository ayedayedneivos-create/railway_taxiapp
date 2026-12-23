"""
Contrôles isolés du mode DÉMONSTRATION STAGING Koursa (OTP fixe + dossier chauffeur provisoire prérempli).

Sécurité stricte (non négociable) :
- Désactivé par défaut (APP_ENV="production", STAGING_OTP_ENABLED=False).
- Impossible à activer hors APP_ENV="staging".
- Restreint EXCLUSIVEMENT au numéro fixe STAGING_DEMO_PHONE (+21628254235) et au code fixe STAGING_DEMO_OTP (123456).
- Tout autre numéro ou tout autre code est refusé.
- Aucun contournement sur les comptes réels (un compte existant sans `is_staging_test=True` est toujours refusé).
- Aucun compte de démonstration ne peut être utilisé en production (refusé dans MongoSessionAuthentication).
- Aucun changement de rôle automatique sur un compte existant (conflit 409 ROLE_CONFLICT diagnostiqué).
- Les documents provisoires ne sont JAMAIS marqués APPROUVE.
- Aucun faux jeton Firebase n'est jamais généré ni accepté.
"""
import hmac
import re

from django.conf import settings

from domain.driver_application import normalize_phone

DEFAULT_STAGING_DEMO_PHONE = "+21628254235"
DEFAULT_STAGING_DEMO_OTP = "123456"
_SIX_DIGITS_RE = re.compile(r"^\d{6}$")


def is_staging_env() -> bool:
    return str(getattr(settings, "APP_ENV", "production") or "production").strip().lower() == "staging"


def is_staging_otp_active() -> bool:
    """Vrai uniquement si APP_ENV=staging ET STAGING_OTP_ENABLED=True côté serveur."""
    return is_staging_env() and bool(getattr(settings, "STAGING_OTP_ENABLED", False))


def is_staging_provisional_dossier_active() -> bool:
    """Vrai uniquement si APP_ENV=staging ET STAGING_PROVISIONAL_DOSSIER_ENABLED=True côté serveur."""
    return is_staging_env() and bool(getattr(settings, "STAGING_PROVISIONAL_DOSSIER_ENABLED", False))


def get_staging_demo_phone() -> str | None:
    """Numéro unique autorisé pour le mode démonstration staging (par défaut +21628254235)."""
    raw = getattr(settings, "STAGING_DEMO_PHONE", DEFAULT_STAGING_DEMO_PHONE)
    return normalize_phone(raw)


def get_staging_demo_otp() -> str:
    """Code OTP fixe unique autorisé en mode démonstration staging (par défaut 123456)."""
    raw = str(getattr(settings, "STAGING_DEMO_OTP", DEFAULT_STAGING_DEMO_OTP) or DEFAULT_STAGING_DEMO_OTP).strip()
    return raw if _SIX_DIGITS_RE.fullmatch(raw) else DEFAULT_STAGING_DEMO_OTP


def is_valid_staging_otp_code(code) -> bool:
    """Accepte UNIQUEMENT le code OTP fixe configuré pour la démonstration staging (123456)."""
    if code is None or isinstance(code, bool):
        return False
    cleaned = str(code).strip()
    if not _SIX_DIGITS_RE.fullmatch(cleaned):
        return False
    expected = get_staging_demo_otp()
    return hmac.compare_digest(cleaned, expected)


def is_phone_allowed_for_staging(phone: str) -> bool:
    """Accepte UNIQUEMENT le numéro de démonstration fixe configuré (+21628254235)."""
    normalized = normalize_phone(phone)
    allowed = get_staging_demo_phone()
    if not normalized or not allowed:
        return False
    return hmac.compare_digest(normalized, allowed)


def is_staging_demo_account(user_doc: dict | None) -> bool:
    """Vrai si le document utilisateur correspond à un compte de démonstration / test staging."""
    if not isinstance(user_doc, dict):
        return False
    return bool(user_doc.get("is_staging_test") or user_doc.get("is_staging_demo"))


def is_staging_demo_driver_active(profile: dict | None, user_doc: dict | None = None) -> bool:
    """
    Autorise l'accès opérationnel limité AU SEUL compte chauffeur de démonstration en STAGING.
    - Jamais True hors APP_ENV='staging' + STAGING_OTP_ENABLED + STAGING_PROVISIONAL_DOSSIER_ENABLED.
    - Jamais True pour un vrai chauffeur ni pour un numéro autre que +21628254235.
    - Les documents provisoires restent EN_EXAMEN (jamais APPROUVE).
    """
    if not (is_staging_otp_active() and is_staging_provisional_dossier_active()):
        return False
    if not isinstance(profile, dict):
        return False
    if not (profile.get("is_staging_demo") and profile.get("staging_demo_access")):
        return False
    if user_doc is not None:
        if not is_staging_demo_account(user_doc):
            return False
        if not is_phone_allowed_for_staging(user_doc.get("phone")):
            return False
        if str(user_doc.get("status") or "active").lower() not in ("active", "actif"):
            return False
    return True


def mask_phone(phone: str) -> str:
    """Masque un numéro pour la journalisation (seuls les 2 derniers chiffres restent visibles)."""
    clean = str(phone or "").strip()
    if len(clean) <= 2:
        return "**"
    return "*" * (len(clean) - 2) + clean[-2:]
