"""Repository MongoDB pour les réservations programmées (« Planifier un taxi »)."""
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from bson import ObjectId
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from persistence.mongodb import get_db

_CTX_DB: ContextVar = ContextVar("scheduled_rides_ctx_db", default=None)


def _db():
    return _CTX_DB.get() or get_db()
from persistence.repositories.rides_repo import clean_route_metric, ROUTE_DISTANCE_MAX_M, ROUTE_DURATION_MAX_S
from domain.coords import extract_coords
from domain.invariants import (
    SCHEDULED_ACTIVE_STATUSES,
    SCHEDULED_CONFIRMED_STATUSES,
    SCHEDULED_STATUS_CANCELLED,
    SCHEDULED_STATUS_COMPLETED,
    SCHEDULED_STATUS_EXPIRED,
    SCHEDULED_STATUS_PENDING,
    SCHEDULED_OFFER_PENDING,
    SCHEDULED_OFFER_WITHDRAWN,
    SCHEDULED_OFFER_EXPIRED,
)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(dt) -> datetime | None:
    if not isinstance(dt, datetime):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _oid(val) -> ObjectId | None:
    try:
        return val if isinstance(val, ObjectId) else ObjectId(str(val))
    except Exception:
        return None


def create_scheduled_ride(
    passenger_id: str,
    origin: dict,
    destination: dict,
    scheduled_at: datetime,
    *,
    passengers_count: int = 1,
    has_luggage: bool = False,
    notes: str = "",
    route_distance_m=None,
    route_duration_s=None,
    estimated_amount_millimes: int | None = None,
    expires_at: datetime | None = None,
    city_id: str = "monastir",
    now: datetime | None = None,
) -> dict:
    now = now or _utc_now()
    orig_lon, orig_lat = extract_coords(origin, "origin")
    dest_lon, dest_lat = extract_coords(destination, "destination")
    doc = {
        "city_id": str(city_id or "monastir").strip().lower() or "monastir",
        "passenger_id": ObjectId(passenger_id),
        "driver_id": None,
        "assignment_source": None,
        "status": SCHEDULED_STATUS_PENDING,
        "origin": {
            "type": "Point",
            "coordinates": [orig_lon, orig_lat],
            "label": (origin.get("label") or origin.get("address") or "Point de départ").strip(),
        },
        "destination": {
            "type": "Point",
            "coordinates": [dest_lon, dest_lat],
            "label": (destination.get("label") or destination.get("address") or "Destination").strip(),
        },
        "scheduled_at": _aware(scheduled_at),
        "passengers_count": int(passengers_count),
        "has_luggage": bool(has_luggage),
        "notes": (notes or "").strip(),
        "route_distance_m": clean_route_metric(route_distance_m, ROUTE_DISTANCE_MAX_M),
        "route_duration_s": clean_route_metric(route_duration_s, ROUTE_DURATION_MAX_S),
        "estimated_amount_millimes": estimated_amount_millimes,
        "dispatch_wave": 0,
        "needs_admin_intervention": False,
        "escalated_to_admin_at": None,
        "reminder_sent_at": None,
        "confirmed_at": None,
        "completed_at": None,
        "cancelled_at": None,
        "cancelled_by": None,
        "cancellation_reason": None,
        "expires_at": _aware(expires_at) if expires_at else (_aware(scheduled_at) - timedelta(minutes=10)),
        "schema_version": 1,
        "created_at": now,
        "updated_at": now,
        "version": 1,
    }
    res = _db().scheduled_rides.insert_one(doc)
    doc["_id"] = res.inserted_id
    return doc


def find_scheduled_ride_by_id(ride_id: str) -> dict | None:
    oid = _oid(ride_id)
    if oid is None:
        return None
    return _db().scheduled_rides.find_one({"_id": oid})


def find_passenger_duplicate(passenger_id: str, scheduled_at: datetime, window_minutes: int) -> dict | None:
    target = _aware(scheduled_at)
    delta = timedelta(minutes=window_minutes)
    for ride in _db().scheduled_rides.find({
        "passenger_id": ObjectId(passenger_id),
        "status": {"$in": SCHEDULED_ACTIVE_STATUSES},
    }):
        r_dt = _aware(ride.get("scheduled_at"))
        if r_dt and abs((r_dt - target).total_seconds()) <= delta.total_seconds():
            return ride
    return None


def list_scheduled_rides_for_passenger(
    passenger_id: str, status_filter: str = "all", limit: int = 50, now: datetime | None = None
) -> list:
    now = now or _utc_now()
    query: dict = {"passenger_id": ObjectId(passenger_id)}
    sf = (status_filter or "all").lower().strip()
    if sf == "pending":
        query["status"] = SCHEDULED_STATUS_PENDING
    elif sf == "confirmed":
        query["status"] = {"$in": SCHEDULED_CONFIRMED_STATUSES}
    elif sf == "upcoming":
        query["status"] = {"$in": SCHEDULED_ACTIVE_STATUSES}
    elif sf == "completed":
        query["status"] = SCHEDULED_STATUS_COMPLETED
    elif sf == "cancelled":
        query["status"] = {"$in": [SCHEDULED_STATUS_CANCELLED, SCHEDULED_STATUS_EXPIRED]}
    elif sf == "expired":
        query["status"] = SCHEDULED_STATUS_EXPIRED

    docs = list(_db().scheduled_rides.find(query).sort("scheduled_at", -1 if sf in ("completed", "cancelled", "all") else 1).limit(limit))
    if sf == "upcoming":
        docs = [d for d in docs if (_aware(d.get("scheduled_at")) or now) >= now]
    return docs


def list_scheduled_rides_for_driver(driver_id: str, limit: int = 50) -> list:
    return list(
        _db().scheduled_rides.find({"driver_id": ObjectId(driver_id)})
        .sort("scheduled_at", 1)
        .limit(limit)
    )


def list_admin_scheduled_rides(needs_admin_only: bool = False, status_filter: str | None = None, limit: int = 100) -> list:
    q: dict = {}
    if needs_admin_only:
        q["needs_admin_intervention"] = True
    if status_filter:
        q["status"] = status_filter
    return list(_db().scheduled_rides.find(q).sort("scheduled_at", 1).limit(limit))


def create_scheduled_offer(
    scheduled_ride_id: str,
    driver_id: str,
    wave: int,
    distance_to_pickup_m: int | None,
    expires_at: datetime,
    now: datetime | None = None,
) -> dict | None:
    now = now or _utc_now()
    doc = {
        "scheduled_ride_id": ObjectId(scheduled_ride_id),
        "driver_id": ObjectId(driver_id),
        "wave": int(wave),
        "distance_to_pickup_m": distance_to_pickup_m,
        "status": SCHEDULED_OFFER_PENDING,
        "expires_at": _aware(expires_at),
        "rejection_reason": None,
        "responded_at": None,
        "created_at": now,
        "schema_version": 1,
    }
    try:
        res = _db().scheduled_ride_offers.insert_one(doc)
        doc["_id"] = res.inserted_id
        return doc
    except DuplicateKeyError:
        return None


def find_scheduled_offer_by_id(offer_id: str) -> dict | None:
    oid = _oid(offer_id)
    if oid is None:
        return None
    return _db().scheduled_ride_offers.find_one({"_id": oid})


def list_pending_offers_for_driver(driver_id: str, now: datetime | None = None) -> list:
    now = now or _utc_now()
    docs = list(
        _db().scheduled_ride_offers.find({
            "driver_id": ObjectId(driver_id),
            "status": SCHEDULED_OFFER_PENDING,
        }).sort("created_at", -1)
    )
    active = []
    for o in docs:
        exp = _aware(o.get("expires_at"))
        if exp and exp < now:
            _db().scheduled_ride_offers.update_one(
                {"_id": o["_id"], "status": SCHEDULED_OFFER_PENDING},
                {"$set": {"status": SCHEDULED_OFFER_EXPIRED, "responded_at": now}},
            )
            continue
        active.append(o)
    return active


def list_offers_for_scheduled_ride(scheduled_ride_id: str) -> list:
    oid = _oid(scheduled_ride_id)
    if oid is None:
        return []
    return list(_db().scheduled_ride_offers.find({"scheduled_ride_id": oid}))


def withdraw_other_offers(scheduled_ride_id: str, accepted_offer_id: str | None = None, now: datetime | None = None) -> int:
    now = now or _utc_now()
    q: dict = {"scheduled_ride_id": ObjectId(scheduled_ride_id), "status": SCHEDULED_OFFER_PENDING}
    if accepted_offer_id:
        q["_id"] = {"$ne": ObjectId(accepted_offer_id)}
    return _db().scheduled_ride_offers.update_many(
        q,
        {"$set": {"status": SCHEDULED_OFFER_WITHDRAWN, "responded_at": now}},
    ).modified_count


def has_driver_schedule_conflict(
    driver_id: str, scheduled_at: datetime, window_minutes: int, exclude_ride_id: str | None = None
) -> bool:
    """Vérifie si le chauffeur a déjà une réservation confirmée/affectée dans la fenêtre ±window_minutes."""
    target = _aware(scheduled_at)
    excl = _oid(exclude_ride_id) if exclude_ride_id else None
    window_s = window_minutes * 60
    for r in _db().scheduled_rides.find({
        "driver_id": ObjectId(driver_id),
        "status": {"$in": SCHEDULED_CONFIRMED_STATUSES},
    }):
        if excl and r["_id"] == excl:
            continue
        r_dt = _aware(r.get("scheduled_at"))
        if r_dt and abs((r_dt - target).total_seconds()) < window_s:
            return True
    return False


def atomic_claim_scheduled_ride(ride_id: str, version: int, updates: dict) -> dict | None:
    return _db().scheduled_rides.find_one_and_update(
        {
            "_id": ObjectId(ride_id),
            "status": SCHEDULED_STATUS_PENDING,
            "driver_id": None,
            "version": version,
        },
        {
            "$set": updates,
            "$inc": {"version": 1},
        },
        return_document=ReturnDocument.AFTER,
    )
