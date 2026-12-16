"""Accès MongoDB aux offres temporaires envoyées aux chauffeurs."""
from datetime import datetime, timedelta, timezone
from bson import ObjectId
from persistence.mongodb import get_db
from domain.invariants import OFFER_DURATION_SECONDS


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def create_offer(ride_id: str, driver_id: str, generation: int, *, duration_seconds: int | None = None) -> dict:
    """
    Crée une offre EN_ATTENTE.
    Contrainte : index unique partiel garantit 1 offre EN_ATTENTE par C et par course.
    """
    now = _utc_now()
    ttl_s = int(duration_seconds) if duration_seconds and duration_seconds > 0 else OFFER_DURATION_SECONDS
    doc = {
        "ride_id": ObjectId(ride_id),
        "driver_id": ObjectId(driver_id),
        "generation": generation,
        "status": "EN_ATTENTE",
        "expires_at": now + timedelta(seconds=ttl_s),
        "created_at": now,
        "responded_at": None,
        "schema_version": 1,
    }
    result = get_db().offers.insert_one(doc)
    doc["_id"] = result.inserted_id
    return doc


def find_offer_by_id(offer_id: str) -> dict | None:
    try:
        return get_db().offers.find_one({"_id": ObjectId(offer_id)})
    except Exception:
        return None


def find_active_offer_for_driver(driver_id: str) -> dict | None:
    """Lecture seule de l'offre EN_ATTENTE non échue du chauffeur (expiration gérée par le planificateur)."""
    now = _utc_now()
    uid = ObjectId(driver_id)
    return get_db().offers.find_one({
        "driver_id": uid,
        "status": "EN_ATTENTE",
        "expires_at": {"$gte": now},
    })


def find_offers_for_ride(ride_id: str) -> list:
    return list(get_db().offers.find({"ride_id": ObjectId(ride_id)}))


def update_offer_status(offer_id: str, new_status: str) -> bool:
    result = get_db().offers.update_one(
        {"_id": ObjectId(offer_id), "status": "EN_ATTENTE"},
        {"$set": {"status": new_status, "responded_at": _utc_now()}},
    )
    return result.matched_count > 0


def count_solicited_drivers_for_ride(ride_id: str) -> int:
    """Nombre de chauffeurs déjà sollicités pour cette course (toutes générations)."""
    return get_db().offers.count_documents({"ride_id": ObjectId(ride_id)})


def get_solicited_driver_ids_for_ride(ride_id: str) -> list:
    """Liste des driver_id déjà sollicités — pour exclusion en réattribution."""
    docs = get_db().offers.find(
        {"ride_id": ObjectId(ride_id)},
        {"driver_id": 1},
    )
    return [str(d["driver_id"]) for d in docs]
