"""Serializers courses et offres.

Règles de la mission « réservation, attribution et suivi GPS » :
- aucune valeur fictive : une information inconnue est renvoyée à null (jamais un nom, une plaque ou une note inventés) ;
- le téléphone n'est partagé qu'une fois la course acceptée (ATTRIBUEE, SUR_PLACE, EN_COURS) ;
- la position du chauffeur n'est renvoyée que pendant la course active, celle du passager seulement jusqu'à la prise
  en charge ; les vues vérifient que le lecteur est le passager ou le chauffeur de la course ;
- avant acceptation, l'offre ne montre au chauffeur que le prénom et la photo du passager.
"""
import logging
from datetime import datetime, timezone
from domain.invariants import PASSENGER_LOCATION_STATUSES

logger = logging.getLogger(__name__)

# Statuts où les deux parties se connaissent (course acceptée et non terminée).
CONTACT_STATUSES = ("ATTRIBUEE", "SUR_PLACE", "EN_COURS")
DRIVER_LOCATION_STATUSES = CONTACT_STATUSES


def get_db():
    """Accès base résolu à l'appel (permet de remplacer la base dans les tests)."""
    from persistence.mongodb import get_db as _get_db
    return _get_db()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(dt):
    if not isinstance(dt, datetime):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _clean(value):
    """Texte non vide, sinon None."""
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _user_name(user: dict | None) -> str | None:
    if not user:
        return None
    name = _clean(user.get("display_name"))
    if name:
        return name
    full = f"{user.get('first_name') or ''} {user.get('last_name') or ''}".strip()
    return full or None


def _location_block(loc, now: datetime) -> dict | None:
    """Position stockée → {coordinates [lon, lat], captured_at, age_s, precision_m}, ou None si absente ou invalide."""
    if not isinstance(loc, dict):
        return None
    coords = loc.get("coordinates")
    if not (isinstance(coords, (list, tuple)) and len(coords) == 2):
        return None
    captured = _aware(loc.get("captured_at"))
    age_s = max(0, int((now - captured).total_seconds())) if captured else None
    return {
        "coordinates": [coords[0], coords[1]],
        "captured_at": captured.isoformat() if captured else None,
        "age_s": age_s,
        "precision_m": loc.get("precision_m"),
    }


_UNLOADED = object()


def _driver_rating(driver_oid, profile: dict | None = None) -> tuple[float | None, int]:
    """Moyenne des notes : lecture O(1) des compteurs du profil avec repli sur `rides`."""
    if isinstance(profile, dict):
        r_count = profile.get("rating_count")
        r_sum = profile.get("rating_sum")
        if (
            isinstance(r_count, int)
            and not isinstance(r_count, bool)
            and isinstance(r_sum, (int, float))
            and not isinstance(r_sum, bool)
        ):
            if r_count <= 0:
                return None, 0
            return round(float(r_sum) / r_count, 1), r_count
    try:
        values = [
            r["rating"] for r in get_db().rides.find({"driver_id": driver_oid, "rating": {"$ne": None}}, {"rating": 1}).limit(500)
            if isinstance(r.get("rating"), (int, float)) and not isinstance(r.get("rating"), bool)
        ]
    except Exception:
        logger.exception("Calcul de la note du chauffeur impossible")
        return None, 0
    if not values:
        return None, 0
    return round(sum(values) / len(values), 1), len(values)


def _passenger_payload(doc: dict, status: str | None, now: datetime, *, user=_UNLOADED) -> dict | None:
    if not doc.get("passenger_id"):
        return None
    if user is _UNLOADED:
        try:
            user = get_db().users.find_one({"_id": doc["passenger_id"]})
        except Exception:
            logger.exception("Lecture du passager impossible")
            return None
    if not user:
        return None
    info = {
        "id": str(user["_id"]),
        "display_name": _user_name(user),
        "photo_url": _clean(user.get("picture_url")),
        "phone": _clean(user.get("phone")) if status in CONTACT_STATUSES else None,
        "rating": None,
    }
    if status in PASSENGER_LOCATION_STATUSES:
        block = _location_block(doc.get("passenger_location"), now)
        if block:
            info["current_location"] = block["coordinates"]
            info["location_captured_at"] = block["captured_at"]
            info["location_age_s"] = block["age_s"]
            info["location_accuracy_m"] = block["precision_m"]
    return info


def _driver_payload(
    doc: dict,
    status: str | None,
    now: datetime,
    *,
    profile=_UNLOADED,
    user=_UNLOADED,
    rating_cache: dict[str, tuple[float | None, int]] | None = None,
) -> dict | None:
    if not doc.get("driver_id"):
        return None
    did = doc["driver_id"]
    did_s = str(did)
    if profile is _UNLOADED or user is _UNLOADED:
        try:
            db = get_db()
            if profile is _UNLOADED:
                profile = db.driver_profiles.find_one({"user_id": did})
            if user is _UNLOADED:
                user = db.users.find_one({"_id": did})
        except Exception:
            logger.exception("Lecture du chauffeur impossible")
            return None
    profile_dict = profile if isinstance(profile, dict) else {}
    user_dict = user if isinstance(user, dict) else {}
    vehicle = profile_dict.get("vehicle_info") if isinstance(profile_dict.get("vehicle_info"), dict) else {}
    if rating_cache is not None and did_s in rating_cache:
        rating_avg, rating_count = rating_cache[did_s]
    else:
        rating_avg, rating_count = _driver_rating(did, profile=profile_dict)
        if rating_cache is not None:
            rating_cache[did_s] = (rating_avg, rating_count)
    info = {
        "id": did_s,
        "display_name": _clean(profile_dict.get("display_name")) or _user_name(user_dict),
        "photo_url": _clean(user_dict.get("picture_url")),
        "phone": _clean(user_dict.get("phone")) if status in CONTACT_STATUSES else None,
        "vehicle_plate": _clean(profile_dict.get("vehicle_plate")) or _clean(vehicle.get("plate")),
        "vehicle_model": _clean(profile_dict.get("vehicle_model")) or _clean(f"{vehicle.get('brand') or ''} {vehicle.get('model') or ''}"),
        "vehicle_brand": _clean(vehicle.get("brand")),
        "vehicle_color": _clean(vehicle.get("color")),
        "rating_avg": rating_avg,
        "rating_count": rating_count,
        "current_location": None,
        "last_location": None,
        "location_captured_at": None,
        "location_age_s": None,
        "location_accuracy_m": None,
    }
    if status in DRIVER_LOCATION_STATUSES:
        block = _location_block(profile_dict.get("last_location"), now)
        if block:
            info["current_location"] = block["coordinates"]
            info["last_location"] = block
            info["location_captured_at"] = block["captured_at"]
            info["location_age_s"] = block["age_s"]
            info["location_accuracy_m"] = block["precision_m"]
    return info


def _serialize_ride_doc(
    doc: dict,
    now: datetime,
    *,
    users_map: dict | None = None,
    profiles_map: dict | None = None,
    rating_cache: dict[str, tuple[float | None, int]] | None = None,
) -> dict:
    status = doc.get("status")
    p_oid = doc.get("passenger_id")
    d_oid = doc.get("driver_id")
    p_user = users_map.get(str(p_oid)) if (users_map is not None and p_oid is not None) else _UNLOADED
    d_user = users_map.get(str(d_oid)) if (users_map is not None and d_oid is not None) else _UNLOADED
    d_prof = profiles_map.get(str(d_oid)) if (profiles_map is not None and d_oid is not None) else _UNLOADED
    return {
        "id":             str(doc["_id"]),
        "status":         status,
        "generation":     doc.get("generation", 1),
        "passenger_id":   str(p_oid) if p_oid else None,
        "passenger":      _passenger_payload(doc, status, now, user=p_user),
        "driver_id":      str(d_oid) if d_oid else None,
        "driver":         _driver_payload(doc, status, now, profile=d_prof, user=d_user, rating_cache=rating_cache),
        "origin":         _loc(doc.get("origin")),
        "destination":    _loc(doc.get("destination")),
        "search_expires_at": _iso(doc.get("search_expires_at")),
        "assigned_at":    _iso(doc.get("assigned_at")),
        "arrived_at":     _iso(doc.get("arrived_at")),
        "started_at":     _iso(doc.get("started_at")),
        "finished_at":    _iso(doc.get("finished_at")),
        "amount_millimes":doc.get("amount_millimes"),
        "route_distance_m": doc.get("route_distance_m"),
        "route_duration_s": doc.get("route_duration_s"),
        "rating":         doc.get("rating"),
        "rating_comment": doc.get("rating_comment"),
        "cancellation_reason": doc.get("cancellation_reason"),
        "cancelled_by":   doc.get("cancelled_by"),
        "created_at":     _iso(doc.get("created_at")),
    }


def serialize_ride(doc: dict, now: datetime | None = None) -> dict:
    if not doc:
        return {}
    return _serialize_ride_doc(doc, now or _now())


def serialize_rides_batch(docs: list[dict], now: datetime | None = None) -> list[dict]:
    """Sérialise une liste de courses avec préchargement groupé ($in) des passagers, chauffeurs et profils."""
    if not docs:
        return []
    ts = now or _now()
    user_oids = []
    driver_oids = []
    seen_u = set()
    seen_d = set()
    for d in docs:
        for key in ("passenger_id", "driver_id"):
            val = d.get(key)
            if val is not None and str(val) not in seen_u:
                seen_u.add(str(val))
                user_oids.append(val)
        dval = d.get("driver_id")
        if dval is not None and str(dval) not in seen_d:
            seen_d.add(str(dval))
            driver_oids.append(dval)

    db = get_db()
    users_map: dict = {}
    profiles_map: dict = {}
    try:
        if user_oids:
            users_map = {str(u["_id"]): u for u in db.users.find({"_id": {"$in": user_oids}})}
        if driver_oids:
            profiles_map = {str(p["user_id"]): p for p in db.driver_profiles.find({"user_id": {"$in": driver_oids}})}
    except Exception:
        logger.exception("Préchargement groupé impossible lors de la sérialisation des courses")
        return [serialize_ride(d, ts) for d in docs]

    rating_cache: dict[str, tuple[float | None, int]] = {}
    return [
        _serialize_ride_doc(d, ts, users_map=users_map, profiles_map=profiles_map, rating_cache=rating_cache)
        for d in docs
    ]


def _first_name(name: str | None) -> str | None:
    if not name:
        return None
    return name.split()[0]


def serialize_offer(doc: dict, now: datetime | None = None) -> dict:
    """Offre vue par le chauffeur sollicité : détails de la demande, sans téléphone ni identité complète du passager."""
    if not doc:
        return {}
    now = now or _now()
    expires = _aware(doc.get("expires_at"))
    res = {
        "id":        str(doc["_id"]),
        "ride_id":   str(doc["ride_id"]),
        "driver_id": str(doc["driver_id"]),
        "generation":doc.get("generation"),
        "status":    doc.get("status"),
        "expires_at":_iso(doc.get("expires_at")),
        "created_at":_iso(doc.get("created_at")),
        # Heure du serveur et temps restant calculé par le serveur : le compte à rebours ne dépend pas de l'horloge du téléphone.
        "server_time": now.isoformat(),
        "seconds_remaining": max(0, int((expires - now).total_seconds())) if expires else None,
    }
    from persistence.repositories.rides_repo import find_ride_by_id
    ride = find_ride_by_id(str(doc["ride_id"]))
    if ride:
        s_ride = serialize_ride(ride, now)
        full = s_ride.get("passenger") or {}
        reduced = {"display_name": _first_name(full.get("display_name")), "photo_url": full.get("photo_url")} if full else None
        s_ride["passenger"] = reduced
        res["ride"] = s_ride
        res["passenger"] = reduced
        res["origin"] = s_ride.get("origin")
        res["destination"] = s_ride.get("destination")
        res["amount_millimes"] = s_ride.get("amount_millimes")
        res["requested_at"] = s_ride.get("created_at")
        res["ride_distance_m"] = s_ride.get("route_distance_m")
        res["ride_duration_s"] = s_ride.get("route_duration_s")
        res["distance_to_pickup_m"] = _distance_to_pickup_m(doc.get("driver_id"), ride)
        res["distance_is_approximate"] = True  # à vol d'oiseau, pas la distance routière
    return res


def _distance_to_pickup_m(driver_oid, ride: dict) -> int | None:
    """Distance à vol d'oiseau entre la dernière position du chauffeur et le point de prise en charge ; None si inconnue."""
    try:
        from domain.coords import extract_coords
        from domain.services.ride_service import _haversine_m
        profile = get_db().driver_profiles.find_one({"user_id": driver_oid}) or {}
        coords = (profile.get("last_location") or {}).get("coordinates")
        if not (isinstance(coords, (list, tuple)) and len(coords) == 2):
            return None
        o_lon, o_lat = extract_coords(ride["origin"], "origin")
        return int(round(_haversine_m(coords[0], coords[1], o_lon, o_lat)))
    except Exception:
        logger.exception("Distance chauffeur → client impossible à calculer")
        return None


def _loc(loc: dict) -> dict | None:
    if not loc:
        return None
    return {
        "coordinates": loc.get("coordinates"),  # [lon, lat]
        "label":       loc.get("label"),
    }


def _iso(dt) -> str | None:
    if dt is None:
        return None
    return dt.isoformat() + ("Z" if not getattr(dt, "tzinfo", None) else "")
