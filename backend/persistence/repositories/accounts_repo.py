"""Accès MongoDB aux comptes utilisateurs, profils chauffeurs, sessions et appareils."""
import hashlib
import logging
import secrets
from datetime import datetime, timedelta, timezone
from bson import ObjectId
from persistence.mongodb import get_db
from domain.invariants import SESSION_TTL_DAYS

_logger = logging.getLogger(__name__)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _str(oid) -> str:
    """ObjectId → string pour l'API."""
    return str(oid) if oid else None


# ── Users ──────────────────────────────────────────────────────────────────────
def find_user_by_phone(phone: str, role: str | None = None) -> dict | None:
    if not isinstance(phone, str) or not phone:
        return None
    query = {"phone": phone}
    if role:
        query["role"] = role
    return get_db().users.find_one(query)


def create_user(phone: str, role: str = "passenger", name: str = "Utilisateur") -> dict:
    now = _utc_now()
    doc = {
        "phone": phone,
        "role": role,
        "first_name": name,
        "status": "active",
        "created_at": now,
        "updated_at": now,
    }
    result = get_db().users.insert_one(doc)
    doc["_id"] = result.inserted_id
    if role == "driver":
        get_db().driver_profiles.insert_one({
            "user_id": doc["_id"],
            "availability": "DISPONIBLE",
            "enabled": True,
            "created_at": now,
            "updated_at": now,
        })
    return doc


def normalize_email(email: str) -> str:
    return (email or "").strip().lower()


def find_user_by_email(email: str, role: str | None = None) -> dict | None:
    """Compte portant cet e-mail ; avec « role », uniquement le compte de CE rôle (un même Gmail peut avoir un compte Passager ET un compte Chauffeur)."""
    norm = normalize_email(email)
    if not norm:
        return None
    query = {"email_normalized": norm}
    if role:
        query["role"] = role
    return get_db().users.find_one(query)


def find_user_by_google_sub(sub: str, role: str | None = None) -> dict | None:
    if not sub:
        return None
    query = {"google_sub": sub}
    if role:
        query["role"] = role
    return get_db().users.find_one(query)


_auth_indexes_ready = False


def ensure_auth_indexes() -> None:
    """Un seul compte par identifiant (e-mail Google, google_sub ou téléphone) ET par rôle (index uniques partiels).
    Un même Gmail ou un même numéro de démonstration peut donc avoir un compte Passager et un compte Chauffeur distincts, sans doublon par rôle."""
    global _auth_indexes_ready
    if _auth_indexes_ready:
        return
    users = get_db().users
    # Anciens index (un seul compte tous rôles confondus) : remplacés de façon non destructive.
    for old in ("users_email_unique", "users_google_sub_unique", "users_phone_unique"):
        try:
            users.drop_index(old)
        except Exception as exc:
            _logger.debug("Ancien index %s déjà absent ou ignoré : %s", old, exc)
    users.create_index([("phone", 1), ("role", 1)], unique=True, partialFilterExpression={"phone": {"$type": "string"}}, name="users_phone_role_unique")
    users.create_index([("email_normalized", 1), ("role", 1)], unique=True, partialFilterExpression={"email_normalized": {"$type": "string"}}, name="users_email_role_unique")
    users.create_index([("google_sub", 1), ("role", 1)], unique=True, partialFilterExpression={"google_sub": {"$type": "string"}}, name="users_google_sub_role_unique")
    _auth_indexes_ready = True


def create_google_user(*, role: str, email: str, google_sub: str, first_name: str, last_name: str = "", picture_url: str | None = None):
    """
    Crée un compte issu d'une authentification Google VÉRIFIÉE côté serveur. Renvoie (document, créé).
    Si le compte existe déjà (course entre deux requêtes), renvoie le compte existant : jamais de doublon.
    Chauffeur : compte créé SANS accès chauffeur (DRAFT, enabled=False) tant que le dossier n'est pas validé.
    """
    from pymongo.errors import DuplicateKeyError
    existing = find_user_by_google_sub(google_sub, role) or find_user_by_email(email, role)
    if existing:
        return existing, False
    now = _utc_now()
    doc = {
        "role": role,
        "email": email,
        "email_normalized": normalize_email(email),
        "email_verified": True,
        "google_sub": google_sub,
        "auth_provider": "google",
        "first_name": first_name or "Utilisateur",
        "last_name": last_name or "",
        "picture_url": picture_url,
        "status": "active",
        "role_locked": True,          # le rôle ne change jamais par simple choix du profil à la reconnexion
        "created_at": now,
        "updated_at": now,
        "schema_version": 1,
    }
    try:
        result = get_db().users.insert_one(doc)
    except DuplicateKeyError:
        existing = find_user_by_google_sub(google_sub, role) or find_user_by_email(email, role)
        if existing:
            return existing, False
        raise
    doc["_id"] = result.inserted_id
    if role == "driver":
        get_db().driver_profiles.insert_one({
            "user_id": doc["_id"],
            "display_name": f"{first_name} {last_name}".strip() or "Chauffeur",
            "city_id": "monastir",
            "availability": "HORS_LIGNE",
            "enabled": False,
            "application_status": "DRAFT",
            "personal": {},
            "vehicle_info": {},
            "created_at": now,
            "updated_at": now,
        })
    return doc, True


def find_user_by_id(user_id: str) -> dict | None:
    try:
        return get_db().users.find_one({"_id": ObjectId(user_id)})
    except Exception:
        return None


def create_passenger(
    phone: str,
    first_name: str,
    consents: dict,
    *,
    auth_provider: str = "firebase_phone",
    is_staging_test: bool = False,
    is_staging_demo: bool = False,
    role_locked: bool = True,
) -> dict:
    doc = {
        "phone": phone,
        "role": "passenger",
        "auth_provider": auth_provider,
        "first_name": first_name,
        "consents": consents,
        "status": "active",
        "role_locked": bool(role_locked),
        "is_staging_test": bool(is_staging_test),
        "is_staging_demo": bool(is_staging_demo),
        "deletion_requested_at": None,
        "deletion_effective_at": None,
        "created_at": _utc_now(),
        "updated_at": _utc_now(),
        "schema_version": 1,
    }
    result = get_db().users.insert_one(doc)
    doc["_id"] = result.inserted_id
    return doc


def create_phone_driver(
    phone: str,
    first_name: str = "Chauffeur",
    *,
    auth_provider: str = "firebase_phone",
    is_staging_test: bool = False,
    is_staging_demo: bool = False,
) -> tuple[dict, bool]:
    """
    Crée un compte Chauffeur issu d'une vérification téléphone (Firebase en prod, ou OTP simulé en staging).
    Sécurité identique à l'inscription Google Chauffeur :
    - `role_locked=True` : le rôle ne peut pas être changé à la reconnexion.
    - `application_status="DRAFT"`, `enabled=False`, `availability="HORS_LIGNE"` tant que
      le dossier n'a pas été validé (ou finalisé pour le seul compte démo en staging).
    Renvoie `(document, créé)`.
    """
    from pymongo.errors import DuplicateKeyError

    existing = find_user_by_phone(phone, role="driver")
    if existing:
        return existing, False

    now = _utc_now()
    clean_name = (first_name or "").strip() or "Chauffeur"
    doc = {
        "phone": phone,
        "role": "driver",
        "auth_provider": auth_provider,
        "first_name": clean_name,
        "last_name": "",
        "status": "active",
        "role_locked": True,
        "is_staging_test": bool(is_staging_test),
        "is_staging_demo": bool(is_staging_demo),
        "deletion_requested_at": None,
        "deletion_effective_at": None,
        "created_at": now,
        "updated_at": now,
        "schema_version": 1,
    }
    try:
        result = get_db().users.insert_one(doc)
    except DuplicateKeyError:
        existing = find_user_by_phone(phone, role="driver")
        if existing:
            return existing, False
        raise
    doc["_id"] = result.inserted_id
    get_db().driver_profiles.insert_one({
        "user_id": doc["_id"],
        "display_name": clean_name,
        "city_id": "monastir",
        "availability": "HORS_LIGNE",
        "enabled": False,
        "application_status": "DRAFT",
        "is_staging_test": bool(is_staging_test),
        "is_staging_demo": bool(is_staging_demo),
        "staging_demo_access": False,
        "provisional_dossier": bool(is_staging_test),
        "personal": {"phone": phone},
        "vehicle_info": {},
        "created_at": now,
        "updated_at": now,
    })
    return doc, True


def update_user(user_id: str, fields: dict) -> bool:
    fields["updated_at"] = _utc_now()
    result = get_db().users.update_one(
        {"_id": ObjectId(user_id)},
        {"$set": fields},
    )
    return result.matched_count > 0


def request_account_deletion(user_id: str) -> datetime:
    """
    DEC-001 : marque la demande de suppression.
    La suppression effective est différée jusqu'à l'état terminal d'une course active.
    """
    requested_at = _utc_now()
    get_db().users.update_one(
        {"_id": ObjectId(user_id)},
        {"$set": {"deletion_requested_at": requested_at, "updated_at": requested_at}},
    )
    return requested_at


def execute_account_deletion(user_id: str):
    """
    Suppression effective : anonymisation complète des champs personnels, profil chauffeur,
    sessions, offres en attente, notifications et pièces sur disque (EX-08).
    Appelé après fin de course active (DEC-001).
    """
    now = _utc_now()
    uid = ObjectId(user_id)
    db = get_db()
    db.users.update_one(
        {"_id": uid},
        {
            "$set": {
                "status": "deleted",
                "phone": f"DELETED_{user_id}",
                "first_name": None,
                "last_name": None,
                "display_name": None,
                "picture_url": None,
                "consents": {},
                "deletion_effective_at": now,
                "updated_at": now,
            },
            "$unset": {
                "email": "",
                "email_normalized": "",
                "google_sub": "",
            },
        },
    )
    # Révoquer toutes les sessions
    db.sessions.update_many(
        {"user_id": uid, "revoked_at": None},
        {"$set": {"revoked_at": now}},
    )
    # Retirer les offres en attente et désactiver/anonymiser le profil chauffeur
    db.offers.update_many(
        {"driver_id": uid, "status": "EN_ATTENTE"},
        {"$set": {"status": "RETIREE", "responded_at": now}},
    )
    db.driver_profiles.update_one(
        {"user_id": uid},
        {
            "$set": {
                "enabled": False,
                "availability": "HORS_LIGNE",
                "display_name": None,
                "personal": {},
                "vehicle_info": {},
                "vehicle_plate": None,
                "vehicle_model": None,
                "last_location": None,
                "updated_at": now,
            },
        },
    )
    db.user_notifications.delete_many({"user_id": uid})
    try:
        from pathlib import Path
        import shutil
        from django.conf import settings as dj_settings
        docs_dir = Path(getattr(dj_settings, "DRIVER_DOCS_DIR", ""))
        if str(docs_dir):
            target = docs_dir / str(user_id)
            if target.exists() and target.is_dir():
                shutil.rmtree(target, ignore_errors=True)
    except Exception as exc:
        _logger.warning("Suppression des fichiers KYC sur disque en échec (user=%s) : %s", user_id, exc)


def process_deferred_deletion_if_requested(user_id: str) -> bool:
    """Exécute la suppression différée (DEC-001) dès qu'aucune course active n'est en cours."""
    user = find_user_by_id(user_id)
    if not user or not user.get("deletion_requested_at") or user.get("status") == "deleted":
        return False
    uid = ObjectId(user_id)
    db = get_db()
    has_active = db.rides.find_one({
        "$or": [
            {"passenger_id": uid, "status": {"$in": ["RECHERCHE", "ATTRIBUEE", "SUR_PLACE", "EN_COURS"]}},
            {"driver_id": uid, "status": {"$in": ["ATTRIBUEE", "SUR_PLACE", "EN_COURS"]}},
        ]
    }, {"_id": 1})
    if has_active:
        return False
    execute_account_deletion(user_id)
    return True


# ── Driver profiles ────────────────────────────────────────────────────────────
def find_driver_profile(user_id: str) -> dict | None:
    try:
        return get_db().driver_profiles.find_one({"user_id": ObjectId(user_id)})
    except Exception:
        return None


def update_driver_availability(user_id: str, availability: str, extra_fields: dict | None = None) -> bool:
    updates = {"availability": availability, "updated_at": _utc_now()}
    if extra_fields:
        updates.update(extra_fields)
    result = get_db().driver_profiles.update_one(
        {"user_id": ObjectId(user_id)},
        {"$set": updates},
    )
    return result.matched_count > 0


def update_driver_location(user_id: str, lon: float, lat: float,
                           precision_m: float, captured_at: datetime,
                           sequence: int, device_session_id: str) -> bool:
    """
    Met à jour last_location ET insère une trace, seulement si la mesure est plus récente
    que la position déjà enregistrée (protection contre les envois hors d'ordre).
    Renvoie False si la position a été ignorée (hors d'ordre ou profil absent).
    """
    db = get_db()
    location_doc = {
        "type": "Point",
        "coordinates": [lon, lat],  # WGS84 [longitude, latitude]
        "captured_at": captured_at,
        "precision_m": precision_m,
        "sequence": sequence,
    }
    result = db.driver_profiles.update_one(
        {
            "user_id": ObjectId(user_id),
            "$or": [
                {"last_location.captured_at": {"$lt": captured_at}},
                {"last_location.captured_at": None},
                {"last_location.captured_at": {"$exists": False}},
                {"last_location": None},
                {"last_location": {"$exists": False}},
            ],
        },
        {"$set": {"last_location": location_doc, "updated_at": _utc_now()}},
    )
    if result.matched_count == 0:
        return False
    # Trace (conservation 30j — TTL index)
    db.driver_locations.insert_one({
        "driver_id": ObjectId(user_id),
        "ride_id": None,  # None si hors course
        "location": {"type": "Point", "coordinates": [lon, lat]},
        "captured_at": captured_at,
        "precision_m": precision_m,
        "sequence": sequence,
        "device_session_id": device_session_id,
        "created_at": _utc_now(),
    })
    return True


# ── Sessions ───────────────────────────────────────────────────────────────────
def create_session(user_id: str, device_id: str, platform: str) -> str:
    """Crée une session, retourne le token brut (à transmettre au client)."""
    raw_token = secrets.token_urlsafe(48)
    token_hash = hashlib.sha256(raw_token.encode()).hexdigest()
    expires_at = _utc_now() + timedelta(days=SESSION_TTL_DAYS)
    get_db().sessions.insert_one({
        "user_id": ObjectId(user_id),
        "token_hash": token_hash,
        "device_id": device_id,
        "fcm_token": None,
        "platform": platform,
        "expires_at": expires_at,
        "revoked_at": None,
        "created_at": _utc_now(),
    })
    return raw_token


def find_session_by_token(raw_token: str) -> dict | None:
    token_hash = hashlib.sha256(raw_token.encode()).hexdigest()
    return get_db().sessions.find_one({
        "token_hash": token_hash,
        "revoked_at": None,
        "expires_at": {"$gt": _utc_now()},
    })


def revoke_session(raw_token: str):
    token_hash = hashlib.sha256(raw_token.encode()).hexdigest()
    get_db().sessions.update_one(
        {"token_hash": token_hash},
        {"$set": {"revoked_at": _utc_now()}},
    )


def register_fcm_token(
    user_id: str,
    device_id: str,
    fcm_token: str,
    raw_token: str | None = None,
    db=None,
) -> bool:
    """
    Associe `fcm_token` à la session authentifiée de l'utilisateur (ou à défaut sa session active la plus récente).
    Efface d'abord ce même token sur toute autre session active (ex. changement de compte sur un même téléphone).
    """
    _db = db if db is not None else get_db()
    token = (fcm_token or "").strip()
    if not token:
        return False
    uid = ObjectId(user_id)
    now = _utc_now()

    clear_filter: dict = {"fcm_token": token, "revoked_at": None}
    current_hash = hashlib.sha256(raw_token.encode()).hexdigest() if raw_token else None
    if current_hash:
        clear_filter["token_hash"] = {"$ne": current_hash}
    else:
        clear_filter["user_id"] = {"$ne": uid}
    _db.sessions.update_many(clear_filter, {"$set": {"fcm_token": None, "updated_at": now}})

    updates: dict = {"fcm_token": token, "fcm_token_updated_at": now}
    if device_id and device_id != "unknown":
        updates["device_id"] = device_id

    if current_hash:
        res = _db.sessions.update_one(
            {"token_hash": current_hash, "user_id": uid, "revoked_at": None},
            {"$set": updates},
        )
        if res.matched_count > 0:
            return True

    res = _db.sessions.update_one(
        {"user_id": uid, "device_id": device_id, "revoked_at": None},
        {"$set": updates},
    )
    if res.matched_count > 0:
        return True

    if device_id == "unknown":
        latest = list(
            _db.sessions.find({"user_id": uid, "revoked_at": None})
            .sort([("created_at", -1), ("_id", -1)])
            .limit(1)
        )
        if latest:
            res2 = _db.sessions.update_one({"_id": latest[0]["_id"]}, {"$set": updates})
            return res2.matched_count > 0

    return False


def get_active_fcm_tokens(user_id: str, now: datetime | None = None, db=None) -> list[str]:
    """Renvoie la liste dédupliquée des tokens FCM actifs (session non révoquée et non expirée) d'un utilisateur."""
    _db = db if db is not None else get_db()
    now = now or _utc_now()
    try:
        uid = ObjectId(user_id)
    except Exception:
        return []
    cursor = _db.sessions.find(
        {
            "user_id": uid,
            "revoked_at": None,
            "fcm_token": {"$ne": None},
            "$or": [
                {"expires_at": {"$gt": now}},
                {"expires_at": None},
                {"expires_at": {"$exists": False}},
            ],
        }
    ).sort([("created_at", -1), ("_id", -1)])
    tokens: list[str] = []
    seen: set[str] = set()
    for sess in cursor:
        raw = sess.get("fcm_token")
        if isinstance(raw, str):
            tok = raw.strip()
            if tok and tok not in seen:
                seen.add(tok)
                tokens.append(tok)
    return tokens


def clear_fcm_token(fcm_token: str, db=None) -> int:
    """Supprime un token FCM invalide ou désenregistré des sessions."""
    _db = db if db is not None else get_db()
    token = (fcm_token or "").strip()
    if not token:
        return 0
    res = _db.sessions.update_many(
        {"fcm_token": token},
        {"$set": {"fcm_token": None, "fcm_token_invalidated_at": _utc_now()}},
    )
    return int(res.modified_count)
