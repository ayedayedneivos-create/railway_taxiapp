"""Service métier des réservations programmées (« Planifier un taxi »).

Règles principales :
- Réutilise `domain.coords.extract_coords` (strict WGS84 Tunisie), `apps.geo.services.fare.compute_fares`,
  et `persistence.repositories.notifications_repo` (déduplication via dedup_key).
- Jamais de confirmation fictive : toute création démarre en statut `pending` jusqu'à acceptation atomique
  d'un chauffeur éligible ou affectation administrative explicite.
- Protection contre les acceptations simultanées et les conflits horaires d'un chauffeur (±60 min).
"""
from datetime import datetime, timedelta, timezone
import logging
import threading
from bson import ObjectId

try:
    from zoneinfo import ZoneInfo
    TUNIS_TZ = ZoneInfo("Africa/Tunis")
except Exception:
    TUNIS_TZ = timezone(timedelta(hours=1))

from apps.geo.services.fare import compute_fares
from apps.rides.serializers import _clean, _driver_payload, _user_name
from domain.coords import extract_coords
from domain.driver_application import is_approved
from domain.enums import is_account_active
from domain.exceptions import (
    DepartureTooCloseToDestination,
    DriverNotApproved,
    DriverNotEnabled,
    DriverScheduleConflict,
    DuplicateScheduledRide,
    InvalidScheduledPayload,
    InvalidScheduledTime,
    OfferExpired,
    OfferNotForThisDriver,
    OfferNotFound,
    PermissionDenied,
    ScheduledRideInvalidTransition,
    ScheduledRideNotFound,
    ScheduledTimeTooFar,
    ScheduledTimeTooSoon,
)
from domain.invariants import (
    DRIVER_STATUS_DISPONIBLE,
    MIN_DEPARTURE_DESTINATION_DISTANCE_METERS,
    SCHEDULED_ACTIVE_STATUSES,
    SCHEDULED_CONFIRMED_STATUSES,
    SCHEDULED_CONFLICT_WINDOW_MINUTES,
    SCHEDULED_DUPLICATE_WINDOW_MINUTES,
    SCHEDULED_MAX_ADVANCE_DAYS,
    SCHEDULED_MAX_NOTES_CHARS,
    SCHEDULED_MAX_PASSENGERS,
    SCHEDULED_MAX_WAVES,
    SCHEDULED_MIN_LEAD_MINUTES,
    SCHEDULED_OFFER_ACCEPTED,
    SCHEDULED_OFFER_EXPIRED,
    SCHEDULED_OFFER_PENDING,
    SCHEDULED_OFFER_REJECTED,
    SCHEDULED_OFFER_TTL_MINUTES,
    SCHEDULED_REMINDER_MINUTES,
    SCHEDULED_STATUS_ASSIGNED,
    SCHEDULED_STATUS_CANCELLED,
    SCHEDULED_STATUS_COMPLETED,
    SCHEDULED_STATUS_CONFIRMED,
    SCHEDULED_STATUS_EXPIRED,
    SCHEDULED_STATUS_PENDING,
    SCHEDULED_WAVE_SIZE,
)
from domain.services.ride_service import _haversine_m
from persistence.mongodb import get_db
from persistence.repositories.notifications_repo import notify_admin, notify_user
from persistence.repositories.scheduled_rides_repo import (
    _CTX_DB,
    atomic_claim_scheduled_ride,
    create_scheduled_offer,
    create_scheduled_ride,
    find_passenger_duplicate,
    find_scheduled_offer_by_id,
    find_scheduled_ride_by_id,
    has_driver_schedule_conflict,
    list_offers_for_scheduled_ride,
    withdraw_other_offers,
)

logger = logging.getLogger(__name__)

_driver_locks_guard = threading.Lock()
_driver_locks: dict[str, threading.Lock] = {}


def _driver_lock(driver_id: str) -> threading.Lock:
    with _driver_locks_guard:
        lk = _driver_locks.get(driver_id)
        if lk is None:
            lk = _driver_locks[driver_id] = threading.Lock()
        return lk


def _db():
    ctx_db = _CTX_DB.get()
    return ctx_db if ctx_db is not None else get_db()


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(dt) -> datetime | None:
    if not isinstance(dt, datetime):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _iso(dt) -> str | None:
    a = _aware(dt)
    return a.isoformat() if a else None


def _fmt_tunis(dt: datetime) -> str:
    try:
        local = _aware(dt).astimezone(TUNIS_TZ)
        return local.strftime("%d/%m/%Y à %H:%M")
    except Exception:
        return dt.strftime("%d/%m/%Y à %H:%M")


def parse_and_validate_scheduled_at(raw_value, now: datetime | None = None) -> datetime:
    """Valide une date/heure ISO-8601 future respectant le délai minimum et l'horizon maximal."""
    now = _aware(now) or _utc_now()
    if isinstance(raw_value, datetime):
        dt = raw_value
    elif isinstance(raw_value, str) and raw_value.strip():
        txt = raw_value.strip()
        if txt.endswith(("Z", "z")):
            txt = txt[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(txt)
        except ValueError as exc:
            raise InvalidScheduledTime("Format de date et heure invalide (ISO-8601 attendu).") from exc
    else:
        raise InvalidScheduledTime("La date et l'heure de prise en charge sont requises.")

    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=TUNIS_TZ)
    dt_utc = dt.astimezone(timezone.utc)

    if dt_utc < now:
        raise ScheduledTimeTooSoon("Impossible de planifier une course dans le passé.")
    if dt_utc < now + timedelta(minutes=SCHEDULED_MIN_LEAD_MINUTES):
        raise ScheduledTimeTooSoon(
            f"La réservation doit être effectuée au moins {SCHEDULED_MIN_LEAD_MINUTES} minutes à l'avance."
        )
    if dt_utc > now + timedelta(days=SCHEDULED_MAX_ADVANCE_DAYS):
        raise ScheduledTimeTooFar(
            f"La réservation ne peut pas dépasser {SCHEDULED_MAX_ADVANCE_DAYS} jours à l'avance."
        )
    return dt_utc


def create_and_dispatch_scheduled_ride(
    passenger_id: str,
    origin: dict,
    destination: dict,
    scheduled_at_raw,
    *,
    passengers_count=1,
    has_luggage: bool = False,
    notes: str = "",
    route_distance_m=None,
    route_duration_s=None,
    estimated_amount_millimes=None,
    now: datetime | None = None,
) -> dict:
    now = _aware(now) or _utc_now()

    orig_lon, orig_lat = extract_coords(origin, "origin")
    dest_lon, dest_lat = extract_coords(destination, "destination")
    dist_m = _haversine_m(orig_lon, orig_lat, dest_lon, dest_lat)
    if dist_m < MIN_DEPARTURE_DESTINATION_DISTANCE_METERS:
        raise DepartureTooCloseToDestination(
            f"Départ et destination trop proches ({dist_m:.0f} m < {MIN_DEPARTURE_DESTINATION_DISTANCE_METERS} m)."
        )

    scheduled_at = parse_and_validate_scheduled_at(scheduled_at_raw, now=now)

    if isinstance(passengers_count, bool):
        raise InvalidScheduledPayload(
            f"Nombre de passagers invalide (1 à {SCHEDULED_MAX_PASSENGERS}).",
        )
    try:
        pax = int(passengers_count)
    except (TypeError, ValueError) as exc:
        raise InvalidScheduledPayload(
            f"Nombre de passagers invalide (1 à {SCHEDULED_MAX_PASSENGERS}).",
        ) from exc
    if not (1 <= pax <= SCHEDULED_MAX_PASSENGERS):
        raise InvalidScheduledPayload(
            f"Nombre de passagers invalide (1 à {SCHEDULED_MAX_PASSENGERS}).",
        )
    passengers_count = pax
    if notes is not None and not isinstance(notes, str):
        raise InvalidScheduledPayload("Commentaire invalide.")
    notes_clean = (notes or "").strip()
    if len(notes_clean) > SCHEDULED_MAX_NOTES_CHARS:
        raise InvalidScheduledPayload(f"Commentaire trop long ({SCHEDULED_MAX_NOTES_CHARS} caractères max).")

    if find_passenger_duplicate(passenger_id, scheduled_at, SCHEDULED_DUPLICATE_WINDOW_MINUTES):
        raise DuplicateScheduledRide(
            "Une réservation programmée similaire existe déjà sur ce créneau."
        )

    # Tarif estimé calculé uniquement si la distance routière réelle est disponible.
    est_millimes = None
    if isinstance(estimated_amount_millimes, int) and not isinstance(estimated_amount_millimes, bool) and estimated_amount_millimes > 0:
        est_millimes = estimated_amount_millimes
    elif isinstance(route_distance_m, (int, float)) and not isinstance(route_distance_m, bool) and route_distance_m > 0:
        fares = compute_fares(route_distance_m)
        if fares and fares.get("standard") is not None:
            est_millimes = int(round(fares["standard"] * 1000))

    expires_at = scheduled_at - timedelta(minutes=10)
    if expires_at <= now:
        expires_at = scheduled_at

    ride = create_scheduled_ride(
        passenger_id,
        origin,
        destination,
        scheduled_at,
        passengers_count=passengers_count,
        has_luggage=bool(has_luggage),
        notes=notes_clean,
        route_distance_m=route_distance_m,
        route_duration_s=route_duration_s,
        estimated_amount_millimes=est_millimes,
        expires_at=expires_at,
        now=now,
    )
    dispatch_scheduled_wave(str(ride["_id"]), now=now)
    return find_scheduled_ride_by_id(str(ride["_id"])) or ride


def find_eligible_drivers_for_scheduled(
    origin_lon: float,
    origin_lat: float,
    scheduled_at: datetime,
    excluded_ids: set[str],
    now: datetime | None = None,
) -> list[tuple[int | None, ObjectId]]:
    """Renvoie [(distance_m|None, driver_oid), ...] triés par proximité (sinon disponibilité sans coordonnée)."""
    db = _db()
    candidates = []
    for prof in db.driver_profiles.find({
        "enabled": True,
        "availability": DRIVER_STATUS_DISPONIBLE,
        "$or": [{"application_status": "APPROVED"}, {"application_status": {"$exists": False}}],
    }):
        uid = prof.get("user_id")
        if not uid:
            continue
        uid_s = str(uid)
        if uid_s in excluded_ids:
            continue
        user = db.users.find_one({"_id": uid}, {"status": 1})
        if user and not is_account_active(user.get("status")):
            continue
        if has_driver_schedule_conflict(uid_s, scheduled_at, SCHEDULED_CONFLICT_WINDOW_MINUTES):
            continue
        coords = (prof.get("last_location") or {}).get("coordinates")
        dist_m = None
        if isinstance(coords, (list, tuple)) and len(coords) == 2:
            try:
                dist_m = int(round(_haversine_m(float(coords[0]), float(coords[1]), origin_lon, origin_lat)))
            except Exception:
                dist_m = None
        candidates.append((dist_m, uid))

    candidates.sort(key=lambda item: (0 if item[0] is not None else 1, item[0] if item[0] is not None else 10**12, str(item[1])))
    return candidates


def _escalate_to_admin(ride: dict, now: datetime) -> None:
    db = _db()
    ride_id = str(ride["_id"])
    res = db.scheduled_rides.update_one(
        {"_id": ride["_id"], "status": SCHEDULED_STATUS_PENDING, "needs_admin_intervention": False},
        {"$set": {"needs_admin_intervention": True, "escalated_to_admin_at": now, "updated_at": now}},
    )
    dt_label = _fmt_tunis(ride["scheduled_at"])
    o_lbl = (ride.get("origin") or {}).get("label") or "Départ"
    d_lbl = (ride.get("destination") or {}).get("label") or "Destination"
    if res.matched_count or not ride.get("needs_admin_intervention"):
        notify_admin(
            "scheduled_ride_unassigned",
            f"Réservation programmée sans chauffeur ({dt_label}) : {o_lbl} → {d_lbl}",
            "/backoffice/rides/",
            user_id=str(ride["passenger_id"]),
            dedup_key=f"sched_admin_unassigned:{ride_id}",
        )
    notify_user(
        str(ride["passenger_id"]),
        "scheduled_ride_no_driver",
        "Aucun chauffeur disponible pour le moment",
        f"Votre demande pour le {dt_label} reste en attente et a été transmise à notre équipe de supervision.",
        data={"scheduled_ride_id": ride_id},
        dedup_key=f"sched_no_driver:{ride_id}",
    )


def dispatch_scheduled_wave(ride_id: str, now: datetime | None = None) -> int:
    """Envoie une vague d'offres aux chauffeurs éligibles ; escalade à l'admin si épuisée ou vide."""
    now = _aware(now) or _utc_now()
    db = _db()
    ride = find_scheduled_ride_by_id(ride_id)
    if not ride or ride.get("status") != SCHEDULED_STATUS_PENDING:
        return 0
    if ride.get("driver_id") is not None:
        return 0

    existing_offers = list_offers_for_scheduled_ride(ride_id)
    if any(o.get("status") == SCHEDULED_OFFER_PENDING and (_aware(o.get("expires_at")) or now) >= now for o in existing_offers):
        return 0

    wave = int(ride.get("dispatch_wave") or 0) + 1
    if wave > SCHEDULED_MAX_WAVES:
        _escalate_to_admin(ride, now)
        return 0

    excluded = {str(o["driver_id"]) for o in existing_offers}
    orig_lon, orig_lat = extract_coords(ride["origin"], "origin")
    eligible = find_eligible_drivers_for_scheduled(orig_lon, orig_lat, ride["scheduled_at"], excluded, now=now)
    if not eligible:
        _escalate_to_admin(ride, now)
        return 0

    exp = min(now + timedelta(minutes=SCHEDULED_OFFER_TTL_MINUTES), _aware(ride.get("expires_at")) or _aware(ride["scheduled_at"]))
    dt_label = _fmt_tunis(ride["scheduled_at"])
    o_lbl = (ride.get("origin") or {}).get("label") or "Départ"
    d_lbl = (ride.get("destination") or {}).get("label") or "Destination"

    created = 0
    for dist_m, driver_oid in eligible[:SCHEDULED_WAVE_SIZE]:
        offer = create_scheduled_offer(ride_id, str(driver_oid), wave=wave, distance_to_pickup_m=dist_m, expires_at=exp, now=now)
        if offer:
            created += 1
            notify_user(
                str(driver_oid),
                "scheduled_ride_offer",
                "Nouvelle réservation programmée",
                f"Course prévue le {dt_label} : {o_lbl} → {d_lbl}",
                data={
                    "scheduled_ride_id": ride_id,
                    "offer_id": str(offer["_id"]),
                    "scheduled_at": _iso(ride["scheduled_at"]),
                },
                dedup_key=f"sched_offer:{ride_id}:{driver_oid}",
            )

    db.scheduled_rides.update_one(
        {"_id": ride["_id"], "status": SCHEDULED_STATUS_PENDING},
        {"$set": {"dispatch_wave": wave, "updated_at": now}},
    )
    return created


def _ensure_driver_eligible(driver_id: str) -> None:
    db = _db()
    prof = db.driver_profiles.find_one({"user_id": ObjectId(driver_id)})
    if not prof:
        raise DriverNotEnabled("Profil chauffeur introuvable.")
    if not prof.get("enabled"):
        raise DriverNotEnabled("Votre compte chauffeur n'est pas habilité.")
    if not is_approved(prof):
        raise DriverNotApproved("Votre dossier chauffeur n'est pas encore validé.")


def accept_scheduled_offer(offer_id: str, driver_id: str, now: datetime | None = None) -> dict:
    """Acceptation atomique d'une offre programmée : une seule acceptation réussit et prévient les conflits horaires."""
    now = _aware(now) or _utc_now()
    offer = find_scheduled_offer_by_id(offer_id)
    if not offer:
        raise OfferNotFound("Offre programmée introuvable.")
    if str(offer["driver_id"]) != driver_id:
        raise OfferNotForThisDriver("Cette offre ne vous est pas destinée.")
    _ensure_driver_eligible(driver_id)

    if offer.get("status") != SCHEDULED_OFFER_PENDING:
        raise OfferExpired("Cette offre n'est plus disponible.")
    exp = _aware(offer.get("expires_at"))
    if exp and exp < now:
        _db().scheduled_ride_offers.update_one(
            {"_id": offer["_id"], "status": SCHEDULED_OFFER_PENDING},
            {"$set": {"status": SCHEDULED_OFFER_EXPIRED, "responded_at": now}},
        )
        raise OfferExpired("Cette offre a expiré.")

    ride_id = str(offer["scheduled_ride_id"])
    with _driver_lock(driver_id):
        ride = find_scheduled_ride_by_id(ride_id)
        if not ride:
            raise ScheduledRideNotFound("Réservation introuvable.")
        if ride.get("status") != SCHEDULED_STATUS_PENDING or ride.get("driver_id") is not None:
            raise OfferExpired("Cette réservation a déjà été acceptée par un autre chauffeur.")
        sched_dt = _aware(ride.get("scheduled_at"))
        if sched_dt and sched_dt <= now:
            raise OfferExpired("L'heure prévue de cette réservation est dépassée.")

        if has_driver_schedule_conflict(driver_id, sched_dt, SCHEDULED_CONFLICT_WINDOW_MINUTES):
            raise DriverScheduleConflict(
                f"Vous avez déjà une réservation confirmée à moins de {SCHEDULED_CONFLICT_WINDOW_MINUTES} minutes de cet horaire."
            )

        claimed = atomic_claim_scheduled_ride(
            ride_id,
            int(ride["version"]),
            {
                "status": SCHEDULED_STATUS_CONFIRMED,
                "driver_id": ObjectId(driver_id),
                "assignment_source": "driver",
                "confirmed_at": now,
                "needs_admin_intervention": False,
                "updated_at": now,
            },
        )
        if not claimed:
            raise OfferExpired("Cette réservation vient d'être attribuée ou annulée.")

        # Re-vérification post-claim (sécurité multi-processus) : annule si un conflit concurrent vient d'être écrit
        if has_driver_schedule_conflict(driver_id, sched_dt, SCHEDULED_CONFLICT_WINDOW_MINUTES, exclude_ride_id=ride_id):
            _db().scheduled_rides.update_one(
                {"_id": claimed["_id"], "driver_id": ObjectId(driver_id), "status": SCHEDULED_STATUS_CONFIRMED},
                {"$set": {"status": SCHEDULED_STATUS_PENDING, "driver_id": None, "assignment_source": None,
                          "confirmed_at": None, "updated_at": now}},
            )
            raise DriverScheduleConflict(
                f"Conflit horaire détecté avec une autre réservation confirmée (±{SCHEDULED_CONFLICT_WINDOW_MINUTES} min)."
            )

        _db().scheduled_ride_offers.update_one(
            {"_id": offer["_id"], "status": SCHEDULED_OFFER_PENDING},
            {"$set": {"status": SCHEDULED_OFFER_ACCEPTED, "responded_at": now}},
        )
        withdraw_other_offers(ride_id, accepted_offer_id=offer_id, now=now)

    dt_label = _fmt_tunis(claimed["scheduled_at"])
    notify_user(
        str(claimed["passenger_id"]),
        "scheduled_ride_confirmed",
        "Réservation confirmée",
        f"Un chauffeur a accepté votre trajet programmé du {dt_label}.",
        data={"scheduled_ride_id": ride_id, "driver_id": driver_id},
        dedup_key=f"sched_confirmed:{ride_id}:{driver_id}",
    )
    return claimed


def refuse_scheduled_offer(offer_id: str, driver_id: str, reason: str = "", now: datetime | None = None) -> dict:
    now = _aware(now) or _utc_now()
    offer = find_scheduled_offer_by_id(offer_id)
    if not offer:
        raise OfferNotFound("Offre programmée introuvable.")
    if str(offer["driver_id"]) != driver_id:
        raise OfferNotForThisDriver("Cette offre ne vous est pas destinée.")
    res = _db().scheduled_ride_offers.update_one(
        {"_id": offer["_id"], "status": SCHEDULED_OFFER_PENDING},
        {"$set": {"status": SCHEDULED_OFFER_REJECTED, "rejection_reason": (reason or "").strip(), "responded_at": now}},
    )
    if res.matched_count == 0:
        raise OfferExpired("Cette offre a déjà été traitée.")

    ride_id = str(offer["scheduled_ride_id"])
    remaining = _db().scheduled_ride_offers.count_documents({
        "scheduled_ride_id": offer["scheduled_ride_id"],
        "status": SCHEDULED_OFFER_PENDING,
        "expires_at": {"$gte": now},
    })
    if remaining == 0:
        dispatch_scheduled_wave(ride_id, now=now)
    return {"status": SCHEDULED_OFFER_REJECTED, "scheduled_ride_id": ride_id}


def cancel_scheduled_ride(
    ride_id: str, actor_id: str, actor_role: str, reason: str = "", now: datetime | None = None
) -> dict:
    now = _aware(now) or _utc_now()
    ride = find_scheduled_ride_by_id(ride_id)
    if not ride:
        raise ScheduledRideNotFound("Réservation introuvable.")

    if actor_role == "passenger" and str(ride["passenger_id"]) != actor_id:
        raise PermissionDenied("Cette réservation ne vous appartient pas.")
    if actor_role == "driver" and str(ride.get("driver_id")) != actor_id:
        raise PermissionDenied("Vous n'êtes pas affecté à cette réservation.")

    if ride.get("status") not in SCHEDULED_ACTIVE_STATUSES:
        raise ScheduledRideInvalidTransition(f"Impossible d'annuler une réservation au statut '{ride.get('status')}'.")

    res = _db().scheduled_rides.update_one(
        {"_id": ride["_id"], "status": {"$in": SCHEDULED_ACTIVE_STATUSES}, "version": ride["version"]},
        {"$set": {
            "status": SCHEDULED_STATUS_CANCELLED,
            "cancelled_by": actor_role,
            "cancellation_reason": (reason or "").strip(),
            "cancelled_at": now,
            "updated_at": now,
        }, "$inc": {"version": 1}},
    )
    if res.matched_count == 0:
        raise ScheduledRideInvalidTransition("La réservation vient déjà d'être modifiée.")

    withdraw_other_offers(ride_id, now=now)
    dt_label = _fmt_tunis(ride["scheduled_at"])

    if actor_role == "passenger" and ride.get("driver_id"):
        notify_user(
            str(ride["driver_id"]),
            "scheduled_ride_cancelled",
            "Réservation annulée par le passager",
            f"Le trajet programmé du {dt_label} a été annulé par le passager.",
            data={"scheduled_ride_id": ride_id},
            dedup_key=f"sched_cancelled_p:{ride_id}",
        )
    elif actor_role == "driver":
        notify_user(
            str(ride["passenger_id"]),
            "scheduled_ride_cancelled",
            "Réservation annulée par le chauffeur",
            f"Le chauffeur a annulé la prise en charge du {dt_label}. Veuillez replanifier ou contacter le support.",
            data={"scheduled_ride_id": ride_id},
            dedup_key=f"sched_cancelled_d:{ride_id}",
        )
        notify_admin(
            "scheduled_ride_driver_cancelled",
            f"Annulation chauffeur sur la réservation programmée {ride_id} ({dt_label})",
            "/backoffice/rides/",
            user_id=str(ride["driver_id"]) if ride.get("driver_id") else None,
            dedup_key=f"sched_admin_driver_cancel:{ride_id}",
        )
    elif actor_role == "admin":
        notify_user(
            str(ride["passenger_id"]),
            "scheduled_ride_cancelled",
            "Réservation annulée",
            f"Votre réservation programmée du {dt_label} a été annulée.",
            data={"scheduled_ride_id": ride_id},
            dedup_key=f"sched_cancelled_a:{ride_id}",
        )
    return find_scheduled_ride_by_id(ride_id) or {**ride, "status": SCHEDULED_STATUS_CANCELLED}


def complete_scheduled_ride(ride_id: str, driver_id: str, now: datetime | None = None) -> dict:
    now = _aware(now) or _utc_now()
    ride = find_scheduled_ride_by_id(ride_id)
    if not ride:
        raise ScheduledRideNotFound("Réservation introuvable.")
    if str(ride.get("driver_id")) != driver_id:
        raise PermissionDenied("Vous n'êtes pas affecté à cette réservation.")
    if ride.get("status") not in SCHEDULED_CONFIRMED_STATUSES:
        raise ScheduledRideInvalidTransition("Seule une réservation confirmée/affectée peut être terminée.")

    res = _db().scheduled_rides.update_one(
        {"_id": ride["_id"], "status": {"$in": SCHEDULED_CONFIRMED_STATUSES}, "version": ride["version"]},
        {"$set": {"status": SCHEDULED_STATUS_COMPLETED, "completed_at": now, "updated_at": now}, "$inc": {"version": 1}},
    )
    if res.matched_count == 0:
        raise ScheduledRideInvalidTransition("Transition impossible sur cette réservation.")

    notify_user(
        str(ride["passenger_id"]),
        "scheduled_ride_completed",
        "Trajet programmé terminé",
        f"Votre trajet du {_fmt_tunis(ride['scheduled_at'])} a été marqué comme terminé.",
        data={"scheduled_ride_id": ride_id},
        dedup_key=f"sched_completed:{ride_id}",
    )
    return find_scheduled_ride_by_id(ride_id) or {**ride, "status": SCHEDULED_STATUS_COMPLETED}


def admin_assign_scheduled_ride(ride_id: str, driver_id: str, now: datetime | None = None) -> dict:
    now = _aware(now) or _utc_now()
    _ensure_driver_eligible(driver_id)
    ride = find_scheduled_ride_by_id(ride_id)
    if not ride:
        raise ScheduledRideNotFound("Réservation introuvable.")
    if ride.get("status") != SCHEDULED_STATUS_PENDING:
        raise ScheduledRideInvalidTransition("Seule une réservation en attente peut être affectée manuellement.")
    if has_driver_schedule_conflict(driver_id, ride["scheduled_at"], SCHEDULED_CONFLICT_WINDOW_MINUTES):
        raise DriverScheduleConflict("Ce chauffeur a déjà une réservation sur un créneau incompatible.")

    updated = atomic_claim_scheduled_ride(
        ride_id,
        int(ride["version"]),
        {
            "status": SCHEDULED_STATUS_ASSIGNED,
            "driver_id": ObjectId(driver_id),
            "assignment_source": "admin",
            "confirmed_at": now,
            "needs_admin_intervention": False,
            "updated_at": now,
        },
    )
    if not updated:
        raise ScheduledRideInvalidTransition("La réservation a déjà été traitée.")
    withdraw_other_offers(ride_id, now=now)

    dt_label = _fmt_tunis(updated["scheduled_at"])
    notify_user(
        str(updated["passenger_id"]),
        "scheduled_ride_confirmed",
        "Chauffeur affecté à votre réservation",
        f"Un chauffeur a été affecté par l'administration pour votre départ du {dt_label}.",
        data={"scheduled_ride_id": ride_id, "driver_id": driver_id},
        dedup_key=f"sched_confirmed:{ride_id}:{driver_id}",
    )
    notify_user(
        driver_id,
        "scheduled_ride_assigned",
        "Réservation programmée affectée",
        f"L'administration vous a affecté la prise en charge du {dt_label}.",
        data={"scheduled_ride_id": ride_id},
        dedup_key=f"sched_assigned:{ride_id}:{driver_id}",
    )
    return updated


def process_scheduled_rides_cycle(now: datetime | None = None, db=None) -> dict:
    """Cycle périodique : expire les offres échues (vague suivante / admin), expire les attentes, envoie rappels T-30 min."""
    token = _CTX_DB.set(db) if db is not None else None
    try:
        return _run_scheduled_cycle_inner(now)
    finally:
        if token is not None:
            _CTX_DB.reset(token)


def _run_scheduled_cycle_inner(now: datetime | None = None) -> dict:
    now = _aware(now) or _utc_now()
    db = _db()
    offers_expired = 0
    rides_expired = 0
    reminders_sent = 0

    # 1. Expiration des offres échues → vague suivante ou escalade admin (filtré en base PERF-04)
    touched_rides = set()
    for off in list(db.scheduled_ride_offers.find({"status": SCHEDULED_OFFER_PENDING, "expires_at": {"$lt": now}})):
        exp = _aware(off.get("expires_at"))
        if exp and exp < now:
            res = db.scheduled_ride_offers.update_one(
                {"_id": off["_id"], "status": SCHEDULED_OFFER_PENDING},
                {"$set": {"status": SCHEDULED_OFFER_EXPIRED, "responded_at": now}},
            )
            if res.matched_count:
                offers_expired += 1
                touched_rides.add(str(off["scheduled_ride_id"]))
    for rid in touched_rides:
        dispatch_scheduled_wave(rid, now=now)

    # 1b. Rattrapage : si un chauffeur vient de passer DISPONIBLE pour une réservation en attente sans offre active
    recovery_offers = 0
    recovery_cutoff = now + timedelta(minutes=10)
    for ride in list(db.scheduled_rides.find({
        "status": SCHEDULED_STATUS_PENDING,
        "driver_id": None,
        "needs_admin_intervention": True,
        "scheduled_at": {"$gt": recovery_cutoff},
    })):
        r_sched = _aware(ride.get("scheduled_at"))
        if not r_sched or r_sched <= recovery_cutoff:
            continue
        rid_s = str(ride["_id"])
        existing_offers = list_offers_for_scheduled_ride(rid_s)
        if any(o.get("status") == SCHEDULED_OFFER_PENDING and (_aware(o.get("expires_at")) or now) >= now for o in existing_offers):
            continue
        excluded = {str(o["driver_id"]) for o in existing_offers}
        orig_lon, orig_lat = extract_coords(ride["origin"], "origin")
        eligible = find_eligible_drivers_for_scheduled(orig_lon, orig_lat, r_sched, excluded, now=now)
        if not eligible:
            continue
        wave = int(ride.get("dispatch_wave") or 0) + 1
        exp = min(now + timedelta(minutes=SCHEDULED_OFFER_TTL_MINUTES), _aware(ride.get("expires_at")) or r_sched)
        dt_label = _fmt_tunis(r_sched)
        o_lbl = (ride.get("origin") or {}).get("label") or "Départ"
        d_lbl = (ride.get("destination") or {}).get("label") or "Destination"
        created_rec = 0
        for dist_m, driver_oid in eligible[:SCHEDULED_WAVE_SIZE]:
            offer = create_scheduled_offer(rid_s, str(driver_oid), wave=wave, distance_to_pickup_m=dist_m, expires_at=exp, now=now)
            if offer:
                created_rec += 1
                recovery_offers += 1
                notify_user(
                    str(driver_oid),
                    "scheduled_ride_offer",
                    "Nouvelle réservation programmée",
                    f"Course prévue le {dt_label} : {o_lbl} → {d_lbl}",
                    data={
                        "scheduled_ride_id": rid_s,
                        "offer_id": str(offer["_id"]),
                        "scheduled_at": _iso(r_sched),
                    },
                    dedup_key=f"sched_offer:{rid_s}:{driver_oid}",
                )
        if created_rec:
            db.scheduled_rides.update_one(
                {"_id": ride["_id"], "status": SCHEDULED_STATUS_PENDING},
                {"$set": {"dispatch_wave": wave, "updated_at": now}},
            )

    # 2. Expiration des réservations restées pending au-delà de expires_at ou scheduled_at (filtré en base PERF-04)
    for ride in list(db.scheduled_rides.find({
        "status": SCHEDULED_STATUS_PENDING,
        "$or": [{"expires_at": {"$lt": now}}, {"scheduled_at": {"$lte": now}}],
    })):
        r_exp = _aware(ride.get("expires_at"))
        r_sched = _aware(ride.get("scheduled_at"))
        if (r_exp and r_exp < now) or (r_sched and r_sched <= now):
            res = db.scheduled_rides.update_one(
                {"_id": ride["_id"], "status": SCHEDULED_STATUS_PENDING, "version": ride["version"]},
                {"$set": {"status": SCHEDULED_STATUS_EXPIRED, "updated_at": now}, "$inc": {"version": 1}},
            )
            if res.matched_count:
                rides_expired += 1
                rid_s = str(ride["_id"])
                withdraw_other_offers(rid_s, now=now)
                dt_label = _fmt_tunis(ride["scheduled_at"])
                notify_user(
                    str(ride["passenger_id"]),
                    "scheduled_ride_expired",
                    "Réservation expirée",
                    f"Aucun chauffeur n'a pu confirmer votre réservation du {dt_label}.",
                    data={"scheduled_ride_id": rid_s},
                    dedup_key=f"sched_expired:{rid_s}",
                )
                notify_admin(
                    "scheduled_ride_expired",
                    f"Réservation programmée expirée ({dt_label}) : {rid_s}",
                    "/backoffice/rides/",
                    user_id=str(ride["passenger_id"]),
                    dedup_key=f"sched_admin_expired:{rid_s}",
                )

    # 3. Rappels 30 minutes avant prise en charge (filtré en base PERF-04)
    reminder_cutoff = now + timedelta(minutes=SCHEDULED_REMINDER_MINUTES)
    for ride in list(db.scheduled_rides.find({
        "status": {"$in": SCHEDULED_CONFIRMED_STATUSES},
        "reminder_sent_at": None,
        "scheduled_at": {"$gt": now, "$lte": reminder_cutoff},
    })):
        r_sched = _aware(ride.get("scheduled_at"))
        if not r_sched or not (now < r_sched <= reminder_cutoff):
            continue
        claim = db.scheduled_rides.update_one(
            {"_id": ride["_id"], "status": {"$in": SCHEDULED_CONFIRMED_STATUSES}, "reminder_sent_at": None},
            {"$set": {"reminder_sent_at": now, "updated_at": now}},
        )
        if not claim.matched_count:
            continue
        reminders_sent += 1
        rid_s = str(ride["_id"])
        dt_label = _fmt_tunis(r_sched)
        o_lbl = (ride.get("origin") or {}).get("label") or "Départ"
        notify_user(
            str(ride["passenger_id"]),
            "scheduled_ride_reminder",
            "Rappel : votre taxi arrive bientôt",
            f"Votre trajet programmé du {dt_label} ({o_lbl}) approche.",
            data={"scheduled_ride_id": rid_s},
            dedup_key=f"sched_reminder_p:{rid_s}",
        )
        if ride.get("driver_id"):
            notify_user(
                str(ride["driver_id"]),
                "scheduled_ride_reminder",
                "Rappel : prise en charge prévue",
                f"Course programmée prévue le {dt_label} au départ de {o_lbl}.",
                data={"scheduled_ride_id": rid_s},
                dedup_key=f"sched_reminder_d:{rid_s}",
            )

    return {
        "scheduled_offers_expired": offers_expired,
        "scheduled_recovery_offers": recovery_offers,
        "scheduled_rides_expired": rides_expired,
        "scheduled_reminders_sent": reminders_sent,
    }


def _passenger_view(doc: dict, reveal_contact: bool) -> dict | None:
    if not doc.get("passenger_id"):
        return None
    user = _db().users.find_one({"_id": doc["passenger_id"]})
    if not user:
        return None
    name = _user_name(user)
    if reveal_contact:
        return {
            "id": str(user["_id"]),
            "display_name": name,
            "photo_url": _clean(user.get("picture_url")),
            "phone": _clean(user.get("phone")),
        }
    first = name.split()[0] if name else None
    return {
        "id": str(user["_id"]),
        "display_name": first,
        "photo_url": _clean(user.get("picture_url")),
        "phone": None,
    }


def serialize_scheduled_ride(doc: dict, *, viewer_role: str = "passenger", now: datetime | None = None) -> dict:
    if not doc:
        return {}
    now = now or _utc_now()
    status = doc.get("status")
    reveal_contact = viewer_role in ("admin", "passenger") or (
        viewer_role == "driver" and status in SCHEDULED_CONFIRMED_STATUSES
    )
    driver_info = _driver_payload(doc, "ATTRIBUEE" if status in SCHEDULED_CONFIRMED_STATUSES else status, now)
    if driver_info and (
        viewer_role == "driver_offer"
        or (status not in SCHEDULED_CONFIRMED_STATUSES and viewer_role != "admin")
    ):
        driver_info["phone"] = None

    return {
        "id": str(doc["_id"]),
        "status": status,
        "assignment_source": doc.get("assignment_source"),
        "passenger_id": str(doc["passenger_id"]) if doc.get("passenger_id") else None,
        "passenger": _passenger_view(doc, reveal_contact),
        "driver_id": str(doc["driver_id"]) if doc.get("driver_id") else None,
        "driver": driver_info,
        "origin": {
            "coordinates": (doc.get("origin") or {}).get("coordinates"),
            "label": (doc.get("origin") or {}).get("label"),
        },
        "destination": {
            "coordinates": (doc.get("destination") or {}).get("coordinates"),
            "label": (doc.get("destination") or {}).get("label"),
        },
        "scheduled_at": _iso(doc.get("scheduled_at")),
        "passengers_count": doc.get("passengers_count", 1),
        "has_luggage": bool(doc.get("has_luggage")),
        "notes": doc.get("notes") or "",
        "route_distance_m": doc.get("route_distance_m"),
        "route_duration_s": doc.get("route_duration_s"),
        "estimated_amount_millimes": doc.get("estimated_amount_millimes"),
        "needs_admin_intervention": bool(doc.get("needs_admin_intervention")),
        "expires_at": _iso(doc.get("expires_at")),
        "confirmed_at": _iso(doc.get("confirmed_at")),
        "completed_at": _iso(doc.get("completed_at")),
        "cancelled_at": _iso(doc.get("cancelled_at")),
        "cancelled_by": doc.get("cancelled_by"),
        "cancellation_reason": doc.get("cancellation_reason"),
        "created_at": _iso(doc.get("created_at")),
        "updated_at": _iso(doc.get("updated_at")),
    }


def serialize_scheduled_offer(offer: dict, now: datetime | None = None) -> dict:
    if not offer:
        return {}
    now = now or _utc_now()
    ride = find_scheduled_ride_by_id(str(offer["scheduled_ride_id"]))
    exp = _aware(offer.get("expires_at"))
    out = {
        "id": str(offer["_id"]),
        "scheduled_ride_id": str(offer["scheduled_ride_id"]),
        "driver_id": str(offer["driver_id"]),
        "wave": offer.get("wave", 1),
        "status": offer.get("status"),
        "distance_to_pickup_m": offer.get("distance_to_pickup_m"),
        "expires_at": _iso(exp),
        "seconds_remaining": max(0, int((exp - now).total_seconds())) if exp else None,
        "created_at": _iso(offer.get("created_at")),
    }
    if ride:
        sr = serialize_scheduled_ride(ride, viewer_role="driver_offer", now=now)
        sr["passenger"] = _passenger_view(ride, reveal_contact=False)
        out["ride"] = sr
    return out
