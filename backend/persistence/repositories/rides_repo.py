"""Accès MongoDB aux courses immédiates, recherches actives et évaluations."""
import logging
from datetime import datetime, timedelta, timezone
from bson import ObjectId
from pymongo.errors import PyMongoError
from persistence.mongodb import get_db
from domain.exceptions import StorageUnavailable
from domain.invariants import PASSENGER_LOCATION_STATUSES, RIDE_ACTIVE_STATUSES, RIDE_SEARCH_DURATION_SECONDS
from domain.coords import extract_coords
from persistence.repositories.cities_repo import DEFAULT_CITY_CODE, get_city_config

logger = logging.getLogger(__name__)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _extract_coords(loc: dict, role: str = "origin") -> tuple[float, float]:
    """Coordonnées STRICTES (lon, lat) ; lève InvalidRideLocation. Jamais de position par défaut."""
    return extract_coords(loc, role)


def _clean_place_id(value) -> str | None:
    """place_id Google transmis par le mobile : texte court, sinon None (jamais inventé)."""
    if isinstance(value, str) and 0 < len(value.strip()) <= 300:
        return value.strip()
    return None


def _clean_captured_at(value) -> datetime | None:
    """Horodatage (ms epoch) de la position GPS ; None si absent ou invraisemblable (ni futur lointain, ni avant 2020)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        dt = datetime.fromtimestamp(value / 1000.0, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None
    if dt.year < 2020 or dt > _utc_now() + timedelta(minutes=10):
        return None
    return dt


def clean_route_metric(value, maximum: float):
    """Distance (m) ou durée (s) de l'itinéraire calculé par l'application : nombre fini, 0 < valeur <= maximum, sinon None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not (0 < value <= maximum) or value != value:
        return None
    return int(round(value))


ROUTE_DISTANCE_MAX_M = 1_000_000
ROUTE_DURATION_MAX_S = 86_400


def create_ride(passenger_id: str, origin: dict, destination: dict, proposed_amount_millimes: int = None,
                route_distance_m=None, route_duration_s=None, city_id: str = DEFAULT_CITY_CODE) -> dict:
    """
    Crée une course en état RECHERCHE.
    origin/destination : {"coordinates": [lon, lat], "label": "string"}
    DEC-006 : tarif convenu / proposé en millimes directement enregistré.
    route_distance_m / route_duration_s : itinéraire déjà calculé par l'application (facultatif ; jamais inventé).
    """
    now = _utc_now()
    orig_lon, orig_lat = _extract_coords(origin, "origin")
    dest_lon, dest_lat = _extract_coords(destination, "destination")
    city_cfg = get_city_config(city_id, db=get_db())
    search_ttl_s = int(city_cfg.get("ride_search_duration_seconds") or RIDE_SEARCH_DURATION_SECONDS)
    doc = {
        "generation": 1,
        "city_id": city_cfg["code"],
        "passenger_id": ObjectId(passenger_id),
        "driver_id": None,
        "status": "RECHERCHE",
        "origin": {
            "type": "Point",
            "coordinates": [orig_lon, orig_lat],
            "label": str(origin.get("label") or origin.get("address") or "Point de départ").strip()[:200] or "Point de départ",
        },
        "destination": {
            "type": "Point",
            "coordinates": [dest_lon, dest_lat],
            "label": str(destination.get("label") or destination.get("address") or "Point d'arrivée").strip()[:200] or "Point d'arrivée",
        },
        "search_expires_at": now + timedelta(seconds=search_ttl_s),
        "assigned_at": None,
        "arrived_at": None,
        "started_at": None,
        "finished_at": None,
        "amount_millimes": proposed_amount_millimes,
        "proposed_amount_millimes": proposed_amount_millimes,
        "route_distance_m": clean_route_metric(route_distance_m, ROUTE_DISTANCE_MAX_M),
        "route_duration_s": clean_route_metric(route_duration_s, ROUTE_DURATION_MAX_S),
        "passenger_location": None,
        # Provenance de la prise en charge (NVplan A4) : gps ou manual, et précision mesurée.
        "origin_source": origin.get("source", "gps"),
        "origin_accuracy_m": origin.get("accuracy_m"),
        "origin_place_id": _clean_place_id(origin.get("place_id")),
        "origin_captured_at": _clean_captured_at(origin.get("captured_at")),
        "origin_address_approximate": origin.get("address_approximate") if isinstance(origin.get("address_approximate"), bool) else None,
        "rating": None,
        "rating_comment": None,
        "rating_updated_at": None,
        "cancellation_reason": None,
        "cancelled_by": None,
        "reassignment_count": 0,
        "schema_version": 1,
        "created_at": now,
        "updated_at": now,
        "version": 1,
    }
    try:
        result = get_db().rides.insert_one(doc)
        if not getattr(result, "acknowledged", True):
            raise StorageUnavailable("Persistance de la course non confirmée.")
        doc["_id"] = result.inserted_id
    except StorageUnavailable:
        raise
    except PyMongoError as exc:
        logger.exception("[RIDE] persistence_failed passenger_id=%s", passenger_id)
        raise StorageUnavailable("Impossible d'enregistrer la course en base de données.") from exc

    logger.info(
        "[RIDE] persisted ride_id=%s passenger_id=%s status=%s amount_millimes=%s",
        doc["_id"], passenger_id, doc["status"], doc.get("amount_millimes"),
    )
    return doc


def find_ride_by_id(ride_id: str) -> dict | None:
    try:
        return get_db().rides.find_one({"_id": ObjectId(ride_id)})
    except Exception:
        return None


def find_active_ride_for_passenger(passenger_id: str) -> dict | None:
    return get_db().rides.find_one({
        "passenger_id": ObjectId(passenger_id),
        "status": {"$in": RIDE_ACTIVE_STATUSES},
    })


def find_active_ride_for_driver(driver_id: str) -> dict | None:
    return get_db().rides.find_one({
        "driver_id": ObjectId(driver_id),
        "status": {"$in": ["ATTRIBUEE", "SUR_PLACE", "EN_COURS"]},
    })


def get_ride_history(user_id: str, role: str, limit: int = 20, skip: int = 0, *, before_id: str | None = None) -> list:
    field = "passenger_id" if role == "passenger" else "driver_id"
    db = get_db()
    query: dict = {field: ObjectId(user_id), "status": {"$nin": ["RECHERCHE"]}}
    if before_id:
        anchor_oid = ObjectId(str(before_id))
        anchor = db.rides.find_one({"_id": anchor_oid}, {"created_at": 1})
        if anchor and anchor.get("created_at") is not None:
            anchor_dt = anchor["created_at"]
            query["$or"] = [
                {"created_at": {"$lt": anchor_dt}},
                {"created_at": anchor_dt, "_id": {"$lt": anchor_oid}},
            ]
        else:
            query["_id"] = {"$lt": anchor_oid}
        return list(db.rides.find(query).sort([("created_at", -1), ("_id", -1)]).limit(limit))
    cursor = (
        db.rides
        .find(query)
        .sort([("created_at", -1), ("_id", -1)])
        .skip(skip)
        .limit(limit)
    )
    return list(cursor)


def update_ride_status(ride_id: str, new_status: str, extra_fields: dict = None,
                       *, expected_status=None, expected_version: int | None = None) -> bool:
    """
    Mise à jour optimiste : filtre sur le statut attendu par l'appelant et la version courante (EX-03).
    """
    oid = ObjectId(ride_id)
    query: dict = {"_id": oid}
    if expected_status is None and expected_version is None:
        ride = find_ride_by_id(ride_id)
        if not ride:
            return False
        query["status"] = ride["status"]
        query["version"] = ride.get("version", 1)
    else:
        if expected_status is not None:
            if isinstance(expected_status, (list, tuple, set)):
                query["status"] = {"$in": list(expected_status)}
            else:
                query["status"] = expected_status
        if expected_version is not None:
            query["version"] = expected_version

    updates = {"status": new_status, "updated_at": _utc_now()}
    if extra_fields:
        for k, v in extra_fields.items():
            if k != "version":
                updates[k] = v
    result = get_db().rides.update_one(
        query,
        {"$set": updates, "$inc": {"version": 1}},
    )
    return result.matched_count > 0


def set_passenger_location(ride_id: str, passenger_id: str, fix: dict) -> bool:
    """
    Enregistre la position du passager (fix validé par parse_driver_fix) seulement si la course lui appartient,
    est acceptée et pas encore en route, et si la mesure est plus récente que la précédente.
    Ne modifie ni le statut ni la version de la course. Renvoie False si la position est ignorée.
    """
    result = get_db().rides.update_one(
        {
            "_id": ObjectId(ride_id),
            "passenger_id": ObjectId(passenger_id),
            "status": {"$in": PASSENGER_LOCATION_STATUSES},
            "$or": [
                {"passenger_location": None},
                {"passenger_location": {"$exists": False}},
                {"passenger_location.captured_at": None},
                {"passenger_location.captured_at": {"$exists": False}},
                {"passenger_location.captured_at": {"$lt": fix["captured_at"]}},
            ],
        },
        {"$set": {"passenger_location": {
            "type": "Point",
            "coordinates": [fix["lon"], fix["lat"]],  # WGS84 [longitude, latitude]
            "captured_at": fix["captured_at"],
            "precision_m": fix["precision_m"],
            "sequence": fix["sequence"],
            "received_at": _utc_now(),
        }}},
    )
    return result.matched_count > 0


def add_rating(ride_id: str, rating: int, comment: str | None) -> bool:
    now = _utc_now()
    db = get_db()
    oid = ObjectId(ride_id)
    existing = db.rides.find_one(
        {"_id": oid, "status": "TERMINEE"},
        {"driver_id": 1, "rating": 1},
    )
    if not existing:
        return False
    old_rating = existing.get("rating")
    old_num = (
        float(old_rating)
        if isinstance(old_rating, (int, float)) and not isinstance(old_rating, bool)
        else None
    )
    result = db.rides.update_one(
        {"_id": oid, "status": "TERMINEE"},
        {"$set": {"rating": rating, "rating_comment": comment,
                  "rating_updated_at": now, "updated_at": now}},
    )
    if result.matched_count == 0:
        return False
    driver_oid = existing.get("driver_id")
    if driver_oid is not None:
        prof = db.driver_profiles.find_one(
            {"user_id": driver_oid},
            {"rating_sum": 1, "rating_count": 1},
        )
        if prof is not None:
            has_counters = (
                isinstance(prof.get("rating_count"), int)
                and not isinstance(prof.get("rating_count"), bool)
                and isinstance(prof.get("rating_sum"), (int, float))
                and not isinstance(prof.get("rating_sum"), bool)
            )
            if has_counters and (old_num is None or prof.get("rating_count", 0) >= 1):
                if old_num is not None:
                    db.driver_profiles.update_one(
                        {"user_id": driver_oid},
                        {"$inc": {"rating_sum": float(rating) - old_num}, "$set": {"updated_at": now}},
                    )
                else:
                    db.driver_profiles.update_one(
                        {"user_id": driver_oid},
                        {"$inc": {"rating_sum": float(rating), "rating_count": 1}, "$set": {"updated_at": now}},
                    )
            else:
                values = [
                    float(r["rating"])
                    for r in db.rides.find({"driver_id": driver_oid, "rating": {"$ne": None}}, {"rating": 1}).limit(500)
                    if isinstance(r.get("rating"), (int, float)) and not isinstance(r.get("rating"), bool)
                ]
                db.driver_profiles.update_one(
                    {"user_id": driver_oid},
                    {"$set": {"rating_sum": sum(values), "rating_count": len(values), "updated_at": now}},
                )
    return True


def list_all_rides(limit: int = 50) -> list:
    cursor = get_db().rides.find().sort("created_at", -1).limit(limit)
    res = []
    for r in cursor:
        r["id"] = str(r.get("_id"))
        res.append(r)
    return res

