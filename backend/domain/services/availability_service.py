"""Service de disponibilité chauffeur (passage en ligne/hors ligne et libération post-course)."""
import logging
from datetime import datetime, timezone
from bson import ObjectId
from domain.enums import is_account_active
from domain.invariants import (
    MAX_CONSECUTIVE_EXPIRATIONS,
    DRIVER_STATUS_DISPONIBLE,
    DRIVER_STATUS_HORS_LIGNE,
    DRIVER_STATUS_SOLLICITE,
    DRIVER_STATUS_EN_COURSE,
)
from domain.states import is_driver_availability_transition_allowed
from domain.exceptions import (
    DriverNotEnabled,
    DriverNotAvailable,
    AccountSuspended,
    DriverNotApproved,
)
from domain.driver_application import is_approved, effective_status
from persistence.repositories.accounts_repo import (
    find_driver_profile,
    find_user_by_id,
    update_driver_availability,
)

_logger = logging.getLogger(__name__)


def _service_is_open() -> bool:
    """Service disponible 24h/24 et 7j/7 sans coupure nocturne (DEC-005)."""
    return True


def set_driver_available(user_id: str) -> dict:
    """Passage à DISPONIBLE pour un chauffeur approuvé et actif uniquement."""
    user = find_user_by_id(user_id)
    if user is not None and not is_account_active(user.get("status")):
        raise AccountSuspended("Votre compte est suspendu ou désactivé.")

    profile = find_driver_profile(user_id)
    if not profile:
        raise DriverNotEnabled("Profil chauffeur introuvable ou non habilité.")

    from apps.accounts.staging_auth import is_staging_demo_driver_active
    if not is_approved(profile) and not is_staging_demo_driver_active(profile, user):
        raise DriverNotApproved(
            "Votre dossier chauffeur n'est pas validé : vous ne pouvez pas vous mettre disponible.",
            {"application_status": effective_status(profile)},
        )

    if not profile.get("enabled", False):
        raise DriverNotEnabled("Votre compte chauffeur est désactivé ou suspendu par l'exploitation.")

    if profile.get("availability") == "EN_COURSE":
        raise DriverNotAvailable("Vous êtes déjà engagé sur une course active.")

    update_driver_availability(
        user_id,
        DRIVER_STATUS_DISPONIBLE,
        extra_fields={"consecutive_offer_expirations": 0},
    )
    return {"availability": DRIVER_STATUS_DISPONIBLE}


def _driver_can_be_disponible(db, driver_oid: ObjectId, prof: dict | None, session=None) -> bool:
    if not prof or not prof.get("enabled", True):
        return False
    user = db.users.find_one({"_id": driver_oid}, {"status": 1}, session=session)
    if user is not None and str(user.get("status") or "active").lower() not in ("active", "actif"):
        return False
    return True


def mark_driver_solicited(db, driver_oid: ObjectId, now: datetime | None = None, session=None) -> bool:
    """Passe DISPONIBLE -> SOLLICITE lorsqu'une offre lui est présentée (ARC-03)."""
    if not is_driver_availability_transition_allowed(DRIVER_STATUS_DISPONIBLE, DRIVER_STATUS_SOLLICITE, "system"):
        return False
    now = now or datetime.now(timezone.utc)
    res = db.driver_profiles.update_one(
        {"user_id": driver_oid, "availability": DRIVER_STATUS_DISPONIBLE},
        {"$set": {"availability": DRIVER_STATUS_SOLLICITE, "updated_at": now}},
        session=session,
    )
    return res.matched_count > 0


def release_solicited_drivers(db, driver_oids, now: datetime | None = None, session=None) -> int:
    """Remet en DISPONIBLE (ou HORS_LIGNE si désactivé) les chauffeurs dont l'offre est retirée."""
    now = now or datetime.now(timezone.utc)
    count = 0
    seen = set()
    for oid in driver_oids:
        if not oid or str(oid) in seen:
            continue
        seen.add(str(oid))
        d_oid = oid if isinstance(oid, ObjectId) else ObjectId(str(oid))
        prof = db.driver_profiles.find_one(
            {"user_id": d_oid, "availability": DRIVER_STATUS_SOLLICITE},
            {"availability": 1, "enabled": 1},
            session=session,
        )
        if not prof:
            continue
        target = DRIVER_STATUS_DISPONIBLE if _driver_can_be_disponible(db, d_oid, prof, session=session) else DRIVER_STATUS_HORS_LIGNE
        res = db.driver_profiles.update_one(
            {"user_id": d_oid, "availability": DRIVER_STATUS_SOLLICITE},
            {"$set": {"availability": target, "updated_at": now}},
            session=session,
        )
        count += res.matched_count
    return count


def handle_driver_offer_expiration(db, driver_oid, now: datetime | None = None, session=None) -> str | None:
    """
    Applique DEC-003 après expiration d'une offre :
    incrémente `consecutive_offer_expirations` et passe HORS_LIGNE au bout de 3 expirations consécutives.
    """
    now = now or datetime.now(timezone.utc)
    d_oid = driver_oid if isinstance(driver_oid, ObjectId) else ObjectId(str(driver_oid))
    prof = db.driver_profiles.find_one(
        {"user_id": d_oid},
        {"availability": 1, "enabled": 1, "consecutive_offer_expirations": 1},
        session=session,
    )
    if not prof:
        return None
    new_count = int(prof.get("consecutive_offer_expirations") or 0) + 1
    updates: dict = {"consecutive_offer_expirations": new_count, "updated_at": now}
    new_avail = prof.get("availability")
    if new_count >= MAX_CONSECUTIVE_EXPIRATIONS:
        new_avail = DRIVER_STATUS_HORS_LIGNE
        updates["availability"] = new_avail
    elif prof.get("availability") == DRIVER_STATUS_SOLLICITE:
        new_avail = DRIVER_STATUS_DISPONIBLE if _driver_can_be_disponible(db, d_oid, prof, session=session) else DRIVER_STATUS_HORS_LIGNE
        updates["availability"] = new_avail
    db.driver_profiles.update_one({"user_id": d_oid}, {"$set": updates}, session=session)
    return new_avail


def release_driver_from_ride(db, driver_oid, now: datetime | None = None, session=None) -> str | None:
    """Libère un chauffeur EN_COURSE vers DISPONIBLE (ou HORS_LIGNE si compte suspendu/désactivé)."""
    if not driver_oid:
        return None
    now = now or datetime.now(timezone.utc)
    d_oid = driver_oid if isinstance(driver_oid, ObjectId) else ObjectId(str(driver_oid))
    prof = db.driver_profiles.find_one(
        {"user_id": d_oid, "availability": DRIVER_STATUS_EN_COURSE},
        {"availability": 1, "enabled": 1},
        session=session,
    )
    if not prof:
        return None
    target = DRIVER_STATUS_DISPONIBLE if _driver_can_be_disponible(db, d_oid, prof, session=session) else DRIVER_STATUS_HORS_LIGNE
    db.driver_profiles.update_one(
        {"user_id": d_oid, "availability": DRIVER_STATUS_EN_COURSE},
        {"$set": {"availability": target, "updated_at": now}},
        session=session,
    )
    return target


def set_driver_offline(user_id: str) -> dict:
    """Passage explicite HORS_LIGNE par le chauffeur (DEC-004 : retire toute offre EN_ATTENTE)."""
    from bson import ObjectId
    from persistence.mongodb import get_db

    db = get_db()
    uid = ObjectId(user_id)
    now = datetime.now(timezone.utc)
    update_driver_availability(user_id, DRIVER_STATUS_HORS_LIGNE)

    pending = list(db.offers.find({"driver_id": uid, "status": "EN_ATTENTE"}, {"_id": 1, "ride_id": 1}))
    if pending:
        db.offers.update_many(
            {"driver_id": uid, "status": "EN_ATTENTE"},
            {"$set": {"status": "RETIREE", "responded_at": now}},
        )
        from domain.services.dispatch_service import dispatch_next
        for o in pending:
            try:
                dispatch_next(str(o["ride_id"]), now)
            except Exception as exc:
                _logger.warning("Re-dispatch impossible après passage HORS_LIGNE (ride=%s) : %s", o.get("ride_id"), exc)
    return {"availability": DRIVER_STATUS_HORS_LIGNE}
