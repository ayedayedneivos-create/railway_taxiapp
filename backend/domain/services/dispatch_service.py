"""Répartition séquentielle des offres chauffeur et cycle d'expiration des courses."""
import logging
import os
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone

from bson import ObjectId
from django.conf import settings
from pymongo.errors import DuplicateKeyError

from domain.invariants import (
    GPS_MAX_AGE_SECONDS, GPS_OFFLINE_AFTER_SILENCE_MINUTES,
    MAX_DRIVER_RADIUS_METERS, MAX_OFFERS_PER_SEARCH, OFFER_DURATION_SECONDS,
)
from domain.services.availability_service import (
    handle_driver_offer_expiration, mark_driver_solicited, release_solicited_drivers,
)
from domain.services.ride_service import _extract_coords, _haversine_m, transition_ride
from persistence.mongodb import get_db, run_in_transaction
from persistence.repositories.cities_repo import DEFAULT_CITY_CODE, get_city_config
from persistence.repositories.offers_repo import create_offer


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _as_aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _solicited_driver_ids(ride_oid: ObjectId) -> set:
    """Chauffeurs déjà sollicités pour CETTE course (toutes générations)."""
    return {str(o["driver_id"]) for o in get_db().offers.find({"ride_id": ride_oid}, {"driver_id": 1})}


def _pending_driver_ids() -> set:
    """Chauffeurs ayant une offre en attente sur n'importe quelle course (index offers_one_pending_per_driver)."""
    return {str(o["driver_id"]) for o in get_db().offers.find({"status": "EN_ATTENTE"}, {"driver_id": 1})}


# Course déjà attribuée à un chauffeur (index rides_one_active_per_driver) : il ne reçoit pas d'autre offre.
_BUSY_RIDE_STATUSES = ("ATTRIBUEE", "SUR_PLACE", "EN_COURS")


def _busy_driver_ids() -> set:
    """Chauffeurs qui ont déjà une course acceptée en cours."""
    return {
        str(r["driver_id"])
        for r in get_db().rides.find({"status": {"$in": list(_BUSY_RIDE_STATUSES)}, "driver_id": {"$ne": None}}, {"driver_id": 1})
    }


def _matches_city(prof: dict, target_city: str) -> bool:
    prof_city = str(prof.get("city_id") or "").strip().lower()
    if not prof_city:
        return target_city == DEFAULT_CITY_CODE
    return prof_city == target_city


def _is_mongomock_db(db) -> bool:
    client = getattr(db, "client", None)
    mod = getattr(type(client), "__module__", "") if client is not None else ""
    return mod.startswith("mongomock")


def nearest_eligible_driver(
    origin_lon: float,
    origin_lat: float,
    excluded: set,
    now: datetime,
    *,
    gps_max_age_seconds: int = GPS_MAX_AGE_SECONDS,
    max_radius_meters: int = MAX_DRIVER_RADIUS_METERS,
    city_id: str | None = None,
):
    """Renvoie (distance_m, driver_id) du chauffeur éligible le plus proche ($near + batch users), ou None."""
    db = get_db()
    target_city = str(city_id or DEFAULT_CITY_CODE).strip().lower() or DEFAULT_CITY_CODE
    fresh_after = now - timedelta(seconds=int(gps_max_age_seconds))
    excluded_oids = [ObjectId(str(eid)) for eid in excluded if ObjectId.is_valid(str(eid))]

    from apps.accounts.staging_auth import (
        is_phone_allowed_for_staging,
        is_staging_demo_account,
        is_staging_otp_active,
        is_staging_provisional_dossier_active,
    )
    staging_demo_dispatch_allowed = is_staging_otp_active() and is_staging_provisional_dossier_active()
    approval_or: list[dict] = [
        {"application_status": "APPROVED"},
        {"application_status": {"$exists": False}},
    ]
    if staging_demo_dispatch_allowed:
        approval_or.append({"is_staging_demo": True, "staging_demo_access": True})

    and_clauses: list[dict] = [
        {"$or": approval_or},
    ]
    if target_city == DEFAULT_CITY_CODE:
        and_clauses.append(
            {"$or": [{"city_id": DEFAULT_CITY_CODE}, {"city_id": None}, {"city_id": {"$exists": False}}, {"city_id": ""}]}
        )
    else:
        and_clauses.append({"city_id": target_city})

    base_filter: dict = {
        "availability": "DISPONIBLE",
        "enabled": True,
        "last_location.captured_at": {"$gte": fresh_after},
        "$and": and_clauses,
    }
    if excluded_oids:
        base_filter["user_id"] = {"$nin": excluded_oids}

    projection = {"user_id": 1, "last_location.coordinates": 1, "city_id": 1, "application_status": 1, "is_staging_demo": 1, "staging_demo_access": 1}

    candidates: list[tuple[float, dict]] = []
    use_geo_near = not _is_mongomock_db(db)
    if use_geo_near:
        geo_filter = {
            **base_filter,
            "last_location": {
                "$near": {
                    "$geometry": {"type": "Point", "coordinates": [origin_lon, origin_lat]},
                    "$maxDistance": int(max_radius_meters),
                }
            },
        }
        try:
            for prof in db.driver_profiles.find(geo_filter, projection).limit(25):
                if not _matches_city(prof, target_city):
                    continue
                coords = (prof.get("last_location") or {}).get("coordinates")
                if not (isinstance(coords, (list, tuple)) and len(coords) >= 2):
                    continue
                dist = _haversine_m(origin_lon, origin_lat, coords[0], coords[1])
                if dist <= max_radius_meters:
                    candidates.append((dist, prof))
        except NotImplementedError:
            use_geo_near = False

    if not use_geo_near:
        for prof in db.driver_profiles.find(base_filter, projection):
            if not _matches_city(prof, target_city):
                continue
            uid = prof["user_id"]
            if str(uid) in excluded:
                continue
            coords = (prof.get("last_location") or {}).get("coordinates")
            if not (isinstance(coords, (list, tuple)) and len(coords) >= 2):
                continue
            dist = _haversine_m(origin_lon, origin_lat, coords[0], coords[1])
            if dist <= max_radius_meters:
                candidates.append((dist, prof))
        candidates.sort(key=lambda item: item[0])
        candidates = candidates[:25]

    if not candidates:
        return None

    candidate_uids = [prof["user_id"] for _, prof in candidates]
    users_by_id = {
        u["_id"]: u
        for u in db.users.find({"_id": {"$in": candidate_uids}}, {"status": 1, "phone": 1, "is_staging_test": 1, "is_staging_demo": 1})
    }
    for dist, prof in candidates:
        uid = prof["user_id"]
        if str(uid) in excluded:
            continue
        user = users_by_id.get(uid)
        if user is not None and str(user.get("status") or "active").lower() not in ("active", "actif"):
            continue
        # Un chauffeur non-APPROVED ne peut être éligible QUE s'il est l'unique compte démo autorisé en STAGING.
        if prof.get("application_status") and prof.get("application_status") != "APPROVED":
            if not (
                staging_demo_dispatch_allowed
                and prof.get("is_staging_demo")
                and prof.get("staging_demo_access")
                and is_staging_demo_account(user)
                and is_phone_allowed_for_staging((user or {}).get("phone"))
            ):
                continue
        return (dist, uid)
    return None


def _dispatch_diagnostics(
    origin_lon: float,
    origin_lat: float,
    excluded: set,
    now: datetime,
    *,
    gps_max_age_seconds: int = GPS_MAX_AGE_SECONDS,
    max_radius_meters: int = MAX_DRIVER_RADIUS_METERS,
    city_id: str | None = None,
) -> dict:
    """Compte les filtres d'éligibilité pour diagnostic sans PII quand aucun candidat n'est trouvé."""
    target_city = str(city_id or DEFAULT_CITY_CODE).strip().lower() or DEFAULT_CITY_CODE
    fresh_after = now - timedelta(seconds=int(gps_max_age_seconds))
    stats = {"available_enabled": 0, "approved": 0, "fresh_gps": 0, "in_radius": 0, "excluded_hit": 0}
    for prof in get_db().driver_profiles.find({"availability": "DISPONIBLE", "enabled": True}).limit(200):
        if not _matches_city(prof, target_city):
            continue
        stats["available_enabled"] += 1
        app_status = prof.get("application_status")
        if "application_status" in prof and app_status != "APPROVED":
            continue
        stats["approved"] += 1
        loc = prof.get("last_location")
        captured = loc.get("captured_at") if isinstance(loc, dict) else None
        if not isinstance(captured, datetime) or _as_aware(captured) < _as_aware(fresh_after):
            continue
        coords = loc.get("coordinates") if isinstance(loc, dict) else None
        if not (isinstance(coords, (list, tuple)) and len(coords) >= 2):
            continue
        stats["fresh_gps"] += 1
        if str(prof["user_id"]) in excluded:
            stats["excluded_hit"] += 1
            continue
        distance = _haversine_m(origin_lon, origin_lat, coords[0], coords[1])
        if distance <= max_radius_meters:
            stats["in_radius"] += 1
    return stats


def dispatch_next(ride_id: str, now: datetime | None = None):
    """Crée l'offre suivante pour une course en recherche. Renvoie le document d'offre ou None."""
    now = now or _now()
    db = get_db()
    ride_oid = ObjectId(ride_id)
    ride = db.rides.find_one({"_id": ride_oid})
    if not ride or ride.get("status") != "RECHERCHE":
        return None
    if ride.get("search_expires_at") and _as_aware(ride["search_expires_at"]) <= _as_aware(now):
        return None
    if db.offers.find_one({"ride_id": ride_oid, "status": "EN_ATTENTE"}):
        return None  # une offre est déjà en attente sur cette course

    city_cfg = get_city_config(ride.get("city_id"), db=db)
    city_code = city_cfg["code"]
    max_offers = int(city_cfg.get("max_offers_per_search") or MAX_OFFERS_PER_SEARCH)
    gps_max_age = int(city_cfg.get("gps_max_age_seconds") or GPS_MAX_AGE_SECONDS)
    max_radius = int(city_cfg.get("max_driver_radius_meters") or MAX_DRIVER_RADIUS_METERS)
    offer_ttl = int(city_cfg.get("offer_duration_seconds") or OFFER_DURATION_SECONDS)

    solicited = _solicited_driver_ids(ride_oid)
    if len(solicited) >= max_offers:
        _logger.info("[DISPATCH] max_offers_reached ride_id=%s count=%d", ride_id, len(solicited))
        return None
    excluded = solicited | _pending_driver_ids() | _busy_driver_ids()
    lon, lat = _extract_coords(ride["origin"])
    _logger.info("[DISPATCH] start ride_id=%s city=%s solicited=%d excluded=%d", ride_id, city_code, len(solicited), len(excluded))
    candidate = nearest_eligible_driver(
        lon,
        lat,
        excluded,
        now,
        gps_max_age_seconds=gps_max_age,
        max_radius_meters=max_radius,
        city_id=city_code,
    )
    if candidate is None:
        diag_stats = _dispatch_diagnostics(
            lon,
            lat,
            excluded,
            now,
            gps_max_age_seconds=gps_max_age,
            max_radius_meters=max_radius,
            city_id=city_code,
        )
        _logger.info(
            "[DISPATCH] no_eligible_driver ride_id=%s available=%d approved=%d fresh_gps=%d in_radius=%d excluded_hit=%d",
            ride_id,
            diag_stats["available_enabled"],
            diag_stats["approved"],
            diag_stats["fresh_gps"],
            diag_stats["in_radius"],
            diag_stats["excluded_hit"],
        )
        return None
    distance_m, driver_oid = candidate
    try:
        offer = create_offer(ride_id, str(driver_oid), generation=len(solicited) + 1, duration_seconds=offer_ttl)
    except DuplicateKeyError:
        # Une autre requête a créé l'offre au même instant (index uniques) : rien à faire, aucune offre en double.
        return None

    mark_driver_solicited(db, driver_oid, now=now)

    _logger.info(
        "[DISPATCH] offer_created ride_id=%s offer_id=%s driver_id=%s generation=%d distance_m=%.0f",
        ride_id, offer["_id"], driver_oid, offer["generation"], distance_m,
    )
    try:
        from persistence.repositories.notifications_repo import notify_user
        from domain.services.fcm_service import (
            build_offer_push_params,
            enqueue_driver_new_offer_push,
            notify_driver_new_offer,
            record_outbox_event,
        )

        origin_label = ((ride.get("origin") or {}).get("label")) or "Point de départ"
        dest_label = ((ride.get("destination") or {}).get("label")) or "Destination"
        notify_user(
            str(driver_oid),
            "ride_offer",
            "Nouvelle course !",
            f"{origin_label} → {dest_label}",
            data={
                "ride_id": ride_id,
                "offer_id": str(offer["_id"]),
                "origin_label": origin_label,
                "destination_label": dest_label,
                "amount_millimes": ride.get("amount_millimes"),
            },
            dedup_key=f"ride_offer:{offer['_id']}",
            db=db,
        )
        if getattr(settings, "FCM_ASYNC_VIA_OUTBOX", False):
            enqueue_driver_new_offer_push(db, str(driver_oid), offer, ride)
        else:
            delivery = notify_driver_new_offer(str(driver_oid), offer, ride, db=db)
            record_outbox_event(
                db,
                event_type="offer.created",
                ride_id=ride_oid,
                offer_id=offer["_id"],
                target_user_id=driver_oid,
                delivery=delivery,
                retry_payload=build_offer_push_params(str(driver_oid), offer, ride),
            )
    except Exception:
        _logger.exception("[DISPATCH] post_offer_notify_failed ride_id=%s offer_id=%s", ride_id, offer["_id"])
    return offer


def expire_due_offers(now: datetime | None = None, db=None) -> int:
    """Passe EN_ATTENTE → EXPIREE les offres échues, applique DEC-003 (3 expirations -> HORS_LIGNE) et répartit."""
    now = now or _now()
    db = db if db is not None else get_db()
    count = 0
    for offer in list(db.offers.find({"status": "EN_ATTENTE", "expires_at": {"$lt": now}})):
        result = db.offers.update_one(
            {"_id": offer["_id"], "status": "EN_ATTENTE"},
            {"$set": {"status": "EXPIREE", "responded_at": now}},
        )
        if result.matched_count:
            count += 1
            handle_driver_offer_expiration(db, offer["driver_id"], now=now)
            dispatch_next(str(offer["ride_id"]), now)
    return count


def expire_due_searches(now: datetime | None = None, db=None) -> int:
    """Passe RECHERCHE → EXPIREE les courses dont la recherche a dépassé search_expires_at (transactionnel)."""
    now = now or _now()
    db = db if db is not None else get_db()
    due_rides = list(db.rides.find(
        {"status": "RECHERCHE", "search_expires_at": {"$lt": now}},
        {"_id": 1, "passenger_id": 1, "version": 1},
    ))
    if not due_rides:
        return 0

    def _tx_expire_searches(database, session):
        expired_ids = []
        for r in due_rides:
            if transition_ride(
                str(r["_id"]),
                "RECHERCHE",
                "EXPIREE",
                "system",
                expected_version=r.get("version"),
                db=database,
                session=session,
            ):
                expired_ids.append(r["_id"])
        if expired_ids:
            pending_drivers = [
                o["driver_id"]
                for o in database.offers.find(
                    {"ride_id": {"$in": expired_ids}, "status": "EN_ATTENTE"},
                    {"driver_id": 1},
                    session=session,
                )
            ]
            database.offers.update_many(
                {"ride_id": {"$in": expired_ids}, "status": "EN_ATTENTE"},
                {"$set": {"status": "RETIREE", "responded_at": now}},
                session=session,
            )
            if pending_drivers:
                release_solicited_drivers(database, pending_drivers, now=now, session=session)
        return expired_ids

    expired_ids = run_in_transaction(_tx_expire_searches, db=db)
    if expired_ids:
        from persistence.repositories.accounts_repo import process_deferred_deletion_if_requested
        expired_set = set(expired_ids)
        for r in due_rides:
            if r["_id"] in expired_set and r.get("passenger_id"):
                try:
                    process_deferred_deletion_if_requested(str(r["passenger_id"]))
                except Exception as exc:
                    _logger.warning("Suppression différée passager en échec (user=%s) : %s", r.get("passenger_id"), exc)
    return len(expired_ids)


def mark_silent_drivers_offline(now: datetime | None = None, db=None) -> int:
    """Chauffeurs actifs sans position depuis GPS_OFFLINE_AFTER_SILENCE_MINUTES → HORS_LIGNE."""
    now = now or _now()
    db = db if db is not None else get_db()
    cutoff = now - timedelta(minutes=GPS_OFFLINE_AFTER_SILENCE_MINUTES)
    result = db.driver_profiles.update_many(
        {
            "availability": {"$in": ["DISPONIBLE", "SOLLICITE"]},
            "$and": [
                {"$or": [
                    {"last_location.captured_at": {"$lt": cutoff}},
                    {"last_location.captured_at": None},
                    {"last_location.captured_at": {"$exists": False}},
                    {"last_location": None},
                    {"last_location": {"$exists": False}},
                ]},
                {"$or": [
                    {"updated_at": {"$lt": cutoff}},
                    {"updated_at": None},
                    {"updated_at": {"$exists": False}},
                ]},
            ],
        },
        {"$set": {"availability": "HORS_LIGNE", "updated_at": now}},
    )
    if result.modified_count:
        _logger.info("[DISPATCH] silent_drivers_marked_offline count=%d", result.modified_count)
    return result.modified_count


_location_redispatch_lock = threading.Lock()
_last_location_redispatch_monotonic = 0.0


def redispatch_unoffered_searches(now: datetime, db=None) -> int:
    """Courses en recherche sans offre en attente : tente une répartition (ex. après un chauffeur revenu DISPONIBLE)."""
    db = db if db is not None else get_db()
    count = 0
    for ride in list(db.rides.find({"status": "RECHERCHE"}, {"_id": 1})):
        if dispatch_next(str(ride["_id"]), now):
            count += 1
    return count


def maybe_redispatch_on_driver_event(
    now: datetime | None = None,
    *,
    min_interval_s: float | None = None,
) -> int:
    """Déclenche un redispatch sur événement GPS/statut uniquement en mode opportuniste et borné (PERF-02)."""
    if not getattr(settings, "DISPATCH_OPPORTUNISTIC_IN_REQUESTS", False):
        return 0
    global _last_location_redispatch_monotonic
    if min_interval_s is not None:
        effective_interval = max(0.0, float(min_interval_s))
    elif getattr(settings, "_IS_TESTING", False):
        effective_interval = 0.0
    else:
        effective_interval = max(0.0, float(getattr(settings, "DISPATCH_REDISPATCH_ON_LOCATION_MIN_INTERVAL_S", 2.0) or 0.0))

    if not _location_redispatch_lock.acquire(blocking=False):
        return 0
    try:
        current = time.monotonic()
        if effective_interval > 0 and (current - _last_location_redispatch_monotonic) < effective_interval:
            return 0
        _last_location_redispatch_monotonic = current
        return redispatch_unoffered_searches(now or _now())
    finally:
        _location_redispatch_lock.release()


def _acquire_distributed_lock(db, name: str, owner_id: str, lease_s: float = 30.0, now: datetime | None = None) -> bool:
    """Acquiert un bail distribué atomique dans `scheduler_locks` (ARC-06)."""
    now = now or _now()
    expires_at = now + timedelta(seconds=lease_s)
    res = db.scheduler_locks.update_one(
        {
            "_id": name,
            "$or": [
                {"expires_at": {"$lte": now}},
                {"expires_at": None},
                {"owner_id": owner_id},
            ],
        },
        {"$set": {"owner_id": owner_id, "acquired_at": now, "expires_at": expires_at}},
    )
    if res.matched_count > 0:
        return True
    try:
        db.scheduler_locks.insert_one({
            "_id": name,
            "owner_id": owner_id,
            "acquired_at": now,
            "expires_at": expires_at,
        })
        return True
    except DuplicateKeyError:
        return False


def _release_distributed_lock(db, name: str, owner_id: str) -> None:
    try:
        db.scheduler_locks.delete_one({"_id": name, "owner_id": owner_id})
    except Exception as exc:
        _logger.warning("Libération du verrou distribué %s en échec : %s", name, exc)


def run_cycle(
    now: datetime | None = None,
    *,
    use_lock: bool = True,
    lock_lease_s: float = 30.0,
    db=None,
) -> dict:
    """Un passage complet du planificateur sous verrou distribué MongoDB."""
    now = now or _now()
    database = db if db is not None else get_db()
    owner_id = f"{os.getpid()}:{uuid.uuid4().hex[:8]}"
    if use_lock and not _acquire_distributed_lock(database, "dispatch_cycle", owner_id, lease_s=lock_lease_s, now=now):
        return {"skipped_locked": True}
    try:
        counters = {
            "searches_expired": expire_due_searches(now, db=database),
            "offers_expired": expire_due_offers(now, db=database),
            "drivers_offline": mark_silent_drivers_offline(now, db=database),
            "offers_created": redispatch_unoffered_searches(now, db=database),
        }
        try:
            from domain.services.scheduled_ride_service import process_scheduled_rides_cycle
            counters.update(process_scheduled_rides_cycle(now, db=database))
        except Exception:
            _logger.exception("Cycle des réservations programmées en échec")
        try:
            from domain.services.fcm_service import process_pending_outbox
            outbox_stats = process_pending_outbox(limit=50, now=now, db=database)
            counters["outbox_processed"] = outbox_stats["processed"]
            counters["outbox_sent"] = outbox_stats["sent"]
        except Exception:
            _logger.exception("Traitement de l'outbox FCM en échec")
        return counters
    finally:
        if use_lock:
            _release_distributed_lock(database, "dispatch_cycle", owner_id)


# ── Planificateur opportuniste ────────────────────────────────────────────────
CYCLE_MIN_INTERVAL_SECONDS = 2.0
_cycle_lock = threading.Lock()
_last_cycle_monotonic = 0.0
_logger = logging.getLogger(__name__)


def run_cycle_if_due(now: datetime | None = None, min_interval_s: float = CYCLE_MIN_INTERVAL_SECONDS) -> dict | None:
    """Exécute run_cycle en dev si DISPATCH_OPPORTUNISTIC_IN_REQUESTS=True (désactivable en production multi-workers)."""
    if not getattr(settings, "DISPATCH_OPPORTUNISTIC_IN_REQUESTS", True):
        return None
    global _last_cycle_monotonic
    if not _cycle_lock.acquire(blocking=False):
        return None  # un passage est déjà en cours dans ce processus
    try:
        current = time.monotonic()
        if current - _last_cycle_monotonic < min_interval_s:
            return None
        _last_cycle_monotonic = current
        return run_cycle(now, use_lock=True)
    except Exception:
        _logger.exception("Passage opportuniste du planificateur en échec")
        return None
    finally:
        _cycle_lock.release()
