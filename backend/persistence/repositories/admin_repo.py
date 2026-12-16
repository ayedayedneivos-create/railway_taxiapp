"""Accès MongoDB aux administrateurs, sessions 2FA TOTP, droits RBAC et journal d'audit."""
import base64
import hashlib
import hmac
import secrets
import struct
import time
from datetime import datetime, timedelta, timezone

from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings
from django.contrib.auth.hashers import check_password, make_password

from persistence.mongodb import get_db

_TOTP_ENC_PREFIX = "enc:v1:"


def _totp_fernet() -> Fernet:
    """Clé Fernet dérivée d'ADMIN_TOTP_ENCRYPTION_KEY (ou SECRET_KEY à défaut)."""
    seed = (getattr(settings, "ADMIN_TOTP_ENCRYPTION_KEY", "") or settings.SECRET_KEY or "taxim-totp").strip()
    digest = hashlib.sha256(seed.encode("utf-8")).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def _encrypt_totp_secret(secret_b32: str) -> str:
    if not secret_b32:
        return ""
    if str(secret_b32).startswith(_TOTP_ENC_PREFIX):
        return str(secret_b32)
    token = _totp_fernet().encrypt(str(secret_b32).encode("utf-8")).decode("ascii")
    return f"{_TOTP_ENC_PREFIX}{token}"


def _decrypt_totp_secret(stored: str) -> str:
    val = str(stored or "").strip()
    if not val:
        return ""
    if not val.startswith(_TOTP_ENC_PREFIX):
        return val
    try:
        return _totp_fernet().decrypt(val[len(_TOTP_ENC_PREFIX):].encode("ascii")).decode("utf-8")
    except (InvalidToken, Exception):
        return ""

ADMIN_PROFILES = {
    "Complet": {
        "examine_docs": True,
        "suspend_accounts": True,
        "handle_complaints": True,
        "supervise_incidents": True,
        "view_sensitive": True,
    },
    "Support": {
        "examine_docs": False,
        "suspend_accounts": False,
        "handle_complaints": True,
        "supervise_incidents": False,
        "view_sensitive": False,
    },
    "Exploitation": {
        "examine_docs": False,
        "suspend_accounts": False,
        "handle_complaints": False,
        "supervise_incidents": True,
        "view_sensitive": False,
    },
}

ADMIN_SESSION_TTL = timedelta(hours=8)
ADMIN_PREAUTH_TTL = timedelta(minutes=5)
ADMIN_PREAUTH_MAX_ATTEMPTS = 5


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


# ── RBAC ───────────────────────────────────────────────────────────────────────
def has_right(profile: str, right: str) -> bool:
    """Vrai si le profil possède le droit demandé (profil inconnu = aucun droit)."""
    return bool(ADMIN_PROFILES.get(profile, {}).get(right, False))


# ── TOTP (RFC 6238) ────────────────────────────────────────────────────────────
def generate_totp_secret() -> str:
    """Secret base32 de 160 bits, à afficher une seule fois à l'administrateur."""
    return base64.b32encode(secrets.token_bytes(20)).decode()


def totp_code(secret_b32: str, at: float | None = None, step: int = 30, digits: int = 6) -> str:
    key = base64.b32decode(secret_b32, casefold=True)
    counter = int((time.time() if at is None else at) // step)
    digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code = (struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF) % (10 ** digits)
    return str(code).zfill(digits)


def _verify_totp_step(secret_b32: str, otp: str, window: int = 1) -> int | None:
    """Retourne le pas TOTP exact validé, ou None si invalide."""
    otp = (otp or "").strip()
    if not otp.isdigit() or len(otp) != 6 or not secret_b32:
        return None
    now = time.time()
    base_step = int(now // 30)
    matched_step = None
    for delta in range(-window, window + 1):
        step = base_step + delta
        candidate = totp_code(secret_b32, at=step * 30)
        if hmac.compare_digest(candidate, otp):
            matched_step = step
    return matched_step


def verify_totp(secret_b32: str, otp: str, window: int = 1) -> bool:
    """Accepte le pas courant ± `window` pas de 30 s. Comparaison à temps constant."""
    return _verify_totp_step(secret_b32, otp, window=window) is not None


# ── Comptes ────────────────────────────────────────────────────────────────────
def create_admin(email: str, password: str, name: str, profile: str) -> str:
    """Crée un administrateur. Renvoie le secret TOTP (affiché une seule fois par la commande)."""
    if profile not in ADMIN_PROFILES:
        raise ValueError(f"Profil inconnu : {profile}")
    db = get_db()
    email = email.strip().lower()
    if db["admin_users"].find_one({"email": email}):
        raise ValueError("Cet administrateur existe déjà.")
    secret = generate_totp_secret()
    db["admin_users"].insert_one({
        "email": email,
        "password_hash": make_password(password),
        "name": name,
        "profile": profile,
        "totp_secret": _encrypt_totp_secret(secret),
        "status": "ACTIF",
        "created_at": _now(),
    })
    log_audit_event("Création administrateur", email, f"profil {profile}", "système")
    return secret


def verify_admin_login(email, password):
    email_norm = (email or "").strip().lower()
    user = get_db()["admin_users"].find_one({"email": email_norm, "status": "ACTIF"})
    if not user:
        log_audit_event("Échec connexion Admin", email_norm or "inconnu", "Compte introuvable ou inactif", "Système")
        return None, "Identifiants incorrects."
    if not check_password(password or "", user.get("password_hash", "")):
        log_audit_event("Échec connexion Admin", email_norm or "inconnu", "Mot de passe incorrect", "Système")
        return None, "Identifiants incorrects."
    return user, None


def create_admin_preauth(email: str) -> str:
    """Jeton court à usage unique (TTL 5 min) prouvant que le mot de passe vient d'être vérifié."""
    token = secrets.token_urlsafe(32)
    now = _now()
    get_db()["admin_preauth"].insert_one({
        "token_hash": _token_hash(token),
        "email": (email or "").strip().lower(),
        "attempts": 0,
        "created_at": now,
        "expires_at": now + ADMIN_PREAUTH_TTL,
    })
    return token


def get_admin_preauth_email(pre_auth_token: str | None) -> str | None:
    """Retourne l'e-mail associé au jeton de pré-authentification s'il est valide et non expiré (SEC-20)."""
    if not pre_auth_token:
        return None
    db = get_db()
    preauth = db["admin_preauth"].find_one({"token_hash": _token_hash(str(pre_auth_token))})
    if not preauth:
        return None
    exp = preauth.get("expires_at")
    if exp and exp.replace(tzinfo=timezone.utc) < _now():
        db["admin_preauth"].delete_one({"_id": preauth["_id"]})
        return None
    return preauth.get("email") or None


def verify_admin_2fa(email, otp, pre_auth_token=None, require_preauth=False):
    db = get_db()
    email_norm = (email or "").strip().lower()
    preauth_hash = _token_hash(pre_auth_token) if pre_auth_token else None

    if require_preauth:
        if not preauth_hash:
            log_audit_event("Échec 2FA Admin", email_norm or "inconnu", "Jeton de pré-authentification absent", "Système")
            return None, "Session de pré-authentification manquante ou expirée. Reconnectez-vous."
        preauth = db["admin_preauth"].find_one({"token_hash": preauth_hash, "email": email_norm})
        if not preauth:
            log_audit_event("Échec 2FA Admin", email_norm or "inconnu", "Jeton de pré-authentification invalide", "Système")
            return None, "Session de pré-authentification manquante ou expirée. Reconnectez-vous."
        exp = preauth.get("expires_at")
        if exp and exp.replace(tzinfo=timezone.utc) < _now():
            db["admin_preauth"].delete_one({"_id": preauth["_id"]})
            log_audit_event("Échec 2FA Admin", email_norm or "inconnu", "Pré-authentification expirée", "Système")
            return None, "Session de pré-authentification expirée. Reconnectez-vous."
        if preauth.get("attempts", 0) >= ADMIN_PREAUTH_MAX_ATTEMPTS:
            db["admin_preauth"].delete_one({"_id": preauth["_id"]})
            log_audit_event("Échec 2FA Admin", email_norm or "inconnu", "Trop de tentatives 2FA", "Système")
            return None, "Trop de tentatives 2FA. Reconnectez-vous."

    user = db["admin_users"].find_one({"email": email_norm, "status": "ACTIF"})
    if not user:
        log_audit_event("Échec 2FA Admin", email_norm or "inconnu", "Compte introuvable ou inactif", "Système")
        return None, "Code 2FA incorrect."

    plain_secret = _decrypt_totp_secret(user.get("totp_secret", ""))
    matched_step = _verify_totp_step(plain_secret, otp)
    if matched_step is None:
        if require_preauth and preauth_hash:
            db["admin_preauth"].update_one({"token_hash": preauth_hash}, {"$inc": {"attempts": 1}})
        log_audit_event("Échec 2FA Admin", email_norm or "inconnu", "Code 2FA invalide", "Système")
        return None, "Code 2FA incorrect."

    last_step = user.get("last_totp_step")
    if last_step is not None and matched_step <= int(last_step):
        if require_preauth and preauth_hash:
            db["admin_preauth"].update_one({"token_hash": preauth_hash}, {"$inc": {"attempts": 1}})
        log_audit_event("Échec 2FA Admin", email_norm or "inconnu", "Tentative de rejeu TOTP", "Système")
        return None, "Code 2FA déjà utilisé. Attendez le prochain code."

    db["admin_users"].update_one({"_id": user["_id"]}, {"$set": {"last_totp_step": matched_step}})
    if preauth_hash:
        db["admin_preauth"].delete_one({"token_hash": preauth_hash})
    return create_admin_session(user, "Connexion Admin 2FA réussie"), None


def create_admin_session(user, audit_label="Connexion Admin réussie (sans 2FA)"):
    """Ouvre une session admin pour un administrateur DÉJÀ authentifié (mot de passe vérifié, et code 2FA si exigé)."""
    token = secrets.token_hex(32)
    session = {
        "token_hash": _token_hash(token),
        "email": user["email"],
        "name": user.get("name", "Admin"),
        "profile": user.get("profile", "Support"),
        "created_at": _now(),
        "expires_at": _now() + ADMIN_SESSION_TTL,
    }
    get_db()["admin_sessions"].insert_one(session)
    log_audit_event(audit_label, user["email"], "Session établie")
    # Le jeton clair n'est renvoyé qu'ici ; seul son hash est stocké.
    return {**session, "token": token}


def get_admin_session(token):
    if not token:
        return None
    db = get_db()
    session = db["admin_sessions"].find_one({"token_hash": _token_hash(token)})
    if not session:
        return None
    expires = session.get("expires_at")
    if expires and expires.replace(tzinfo=timezone.utc) < _now():
        db["admin_sessions"].delete_one({"_id": session["_id"]})
        return None
    user = db["admin_users"].find_one({"email": session.get("email")})
    if not user or user.get("status") != "ACTIF":
        db["admin_sessions"].delete_one({"_id": session["_id"]})
        return None
    session["profile"] = user.get("profile", session.get("profile", "Support"))
    session["name"] = user.get("name", session.get("name", "Admin"))
    return session


def revoke_admin_session(token):
    if not token:
        return
    db = get_db()
    session = db["admin_sessions"].find_one({"token_hash": _token_hash(token)})
    if session:
        log_audit_event("Déconnexion Admin", session.get("email", "Admin"), "Révocation de session")
        db["admin_sessions"].delete_one({"_id": session["_id"]})


def log_audit_event(action, target, reason="", user="Admin"):
    db = get_db()
    now = _now()
    db["audit_events"].insert_one({
        "action": action,
        "target": target,
        "reason": reason,
        "user": user,
        "time": now.strftime("%d/%m/%Y %H:%M:%S"),
        "timestamp": now,
    })


def get_audit_events(limit=50):
    db = get_db()
    cursor = db["audit_events"].find().sort("timestamp", -1).limit(limit)
    res = []
    for doc in cursor:
        doc["_id"] = str(doc["_id"])
        res.append(doc)
    return res
