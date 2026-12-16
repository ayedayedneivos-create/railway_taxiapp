"""Service métier du cycle de vie des courses immédiates et des transitions transactionnelles."""
from datetime import datetime, timezone
from bson import ObjectId
from django.conf import settings
from persistence.mongodb import get_db, run_in_transaction
from persistence.repositories.rides_repo import (
    find_ride_by_id, find_active_ride_for_passenger,
)
from domain.invariants import (
    MIN_AMOUNT_MILLIMES, MAX_AMOUNT_MILLIMES,
    MIN_DEPARTURE_DESTINATION_DISTANCE_METERS,
)
from domain.services.availability_service import release_driver_from_ride, release_solicited_drivers
from domain.states import is_ride_transition_allowed
from domain.coords import extract_coords
from domain.exceptions import (
    RideNotFound, RideAlreadyActive, InvalidRideTransition,
    RideCancellationNotAllowed, DepartureTooCloseToDestination,
    InvalidAmount,
)
import logging
import math


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _haversine_m(lon1, lat1, lon2, lat2) -> float:
    """Distance sphérique en mètres entre deux points WGS84."""
    R = 6_371_000
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlam = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlam / 2) ** 2
    return 2 * R * math.asin(math.sqrt(a))


def _extract_coords(loc: dict, role: str = "origin") -> tuple[float, float]:
    """Coordonnées STRICTES (lon, lat) ; lève InvalidRideLocation. Jamais de position par défaut."""
    return extract_coords(loc, role)


def validate_ride_creation(passenger_id: str, origin: dict, destination: dict):
    """
    F-018 : vérifie que la demande est recevable avant insertion.
    - Pas de course active
    - Départ ≠ destination (>= 300m)
    - Lieux immuables après création (garantis par le schéma)
    """
    if find_active_ride_for_passenger(passenger_id):
        raise RideAlreadyActive("Une course est déjà active pour ce passager.")

    orig_lon, orig_lat = _extract_coords(origin, "origin")
    dest_lon, dest_lat = _extract_coords(destination, "destination")
    dist = _haversine_m(orig_lon, orig_lat, dest_lon, dest_lat)
    if dist < MIN_DEPARTURE_DESTINATION_DISTANCE_METERS:
        raise DepartureTooCloseToDestination(
            f"Départ et destination trop proches ({dist:.0f}m < {MIN_DEPARTURE_DESTINATION_DISTANCE_METERS}m)."
        )


def create_and_dispatch_ride(
    passenger_id: str,
    origin: dict,
    destination: dict,
    proposed_amount_millimes: int = None,
    *,
    route_distance_m=None,
    route_duration_s=None,
    city_id: str = "monastir",
) -> dict:
    """Valide la demande, enregistre la course RECHERCHE puis lance le premier dispatch (ARC-11)."""
    from persistence.repositories.rides_repo import create_ride
    validate_ride_creation(passenger_id, origin, destination)
    ride = create_ride(
        passenger_id,
        origin,
        destination,
        proposed_amount_millimes=proposed_amount_millimes,
        route_distance_m=route_distance_m,
        route_duration_s=route_duration_s,
        city_id=city_id,
    )
    from domain.services.dispatch_service import dispatch_next
    try:
        dispatch_next(str(ride["_id"]))
    except Exception:
        logging.getLogger(__name__).exception("[RIDE] initial_dispatch_failed ride_id=%s", ride["_id"])
    return ride


def transition_ride(
    ride_id: str,
    expected_status: str,
    to_status: str,
    actor: str,
    extra_fields: dict | None = None,
    *,
    expected_version: int | None = None,
    db=None,
    session=None,
) -> bool:
    """Point unique de transition de statut d'une course (ARC-02)."""
    if not is_ride_transition_allowed(expected_status, to_status, actor):
        raise InvalidRideTransition(
            f"Transition interdite : '{expected_status}' -> '{to_status}' pour '{actor}'."
        )
    database = db if db is not None else get_db()
    query: dict = {"_id": ObjectId(str(ride_id)), "status": expected_status}
    if expected_version is not None:
        query["version"] = expected_version
    updates = {"status": to_status, "updated_at": _utc_now()}
    if extra_fields:
        for k, v in extra_fields.items():
            if k != "version":
                updates[k] = v
    result = database.rides.update_one(
        query,
        {"$set": updates, "$inc": {"version": 1}},
        session=session,
    )
    return result.matched_count > 0


def cancel_ride(ride_id: str, actor: str, reason: str = "") -> dict:
    """
    Annulation passager (avant EN_COURS) ou chauffeur.
    Si ALLOW_SINGLE_REASSIGNMENT_ON_DRIVER_CANCEL est actif, une annulation chauffeur
    en ATTRIBUEE réouvre RECHERCHE une seule fois (reassignment_count == 0).
    """
    ride = find_ride_by_id(ride_id)
    if not ride:
        raise RideNotFound()

    status = ride["status"]

    # Pas d'annulation EN_COURS — STACK_ET_DOMAINE.md
    if status == "EN_COURS":
        raise RideCancellationNotAllowed("Impossible d'annuler une course EN_COURS.")

    if not is_ride_transition_allowed(status, "ANNULEE", actor):
        raise InvalidRideTransition(
            f"L'acteur '{actor}' ne peut pas annuler depuis '{status}'."
        )

    should_reassign = (
        actor == "driver"
        and status == "ATTRIBUEE"
        and int(ride.get("reassignment_count") or 0) == 0
        and getattr(settings, "ALLOW_SINGLE_REASSIGNMENT_ON_DRIVER_CANCEL", False)
    )

    if should_reassign:
        def _tx_reassign(db, session):
            ok = transition_ride(
                ride_id,
                "ATTRIBUEE",
                "RECHERCHE",
                "system",
                {
                    "driver_id": None,
                    "assigned_at": None,
                    "reassignment_count": 1,
                    "last_cancelled_by": "driver",
                    "last_cancellation_reason": reason,
                },
                expected_version=ride.get("version"),
                db=db,
                session=session,
            )
            if not ok:
                raise InvalidRideTransition("État de la course modifié entre-temps — réessayez.")
            release_driver_from_ride(db, ride.get("driver_id"), session=session)

        run_in_transaction(_tx_reassign, db=get_db())
        try:
            from domain.services.dispatch_service import dispatch_next
            dispatch_next(ride_id)
        except Exception:
            logging.getLogger(__name__).exception("Réattribution après annulation chauffeur impossible (%s)", ride_id)
        return {"status": "RECHERCHE", "reassigned": True}

    extra = {
        "cancellation_reason": reason,
        "cancelled_by": actor,
    }

    def _tx_cancel(db, session):
        ok = transition_ride(
            ride_id,
            status,
            "ANNULEE",
            actor,
            extra,
            expected_version=ride.get("version"),
            db=db,
            session=session,
        )
        if not ok:
            raise InvalidRideTransition("État de la course modifié entre-temps — réessayez.")
        _retire_pending_offers(ride_id, db=db, session=session)
        release_driver_from_ride(db, ride.get("driver_id"), session=session)

    run_in_transaction(_tx_cancel, db=get_db())
    _run_deferred_deletions_for_ride(ride)
    return {"status": "ANNULEE"}


def _run_deferred_deletions_for_ride(ride: dict) -> None:
    from persistence.repositories.accounts_repo import process_deferred_deletion_if_requested
    for uid in (ride.get("passenger_id"), ride.get("driver_id")):
        if uid:
            try:
                process_deferred_deletion_if_requested(str(uid))
            except Exception:
                logging.getLogger(__name__).exception("Suppression différée impossible (compte %s)", uid)


def _on_ride_terminal(ride: dict) -> None:
    """Libère le chauffeur EN_COURSE et exécute la suppression différée (DEC-001) en fin de course."""
    db = get_db()
    driver_id = ride.get("driver_id")
    if driver_id:
        try:
            release_driver_from_ride(db, driver_id)
        except Exception:
            logging.getLogger(__name__).exception("Libération chauffeur impossible en fin de course (%s)", ride.get("_id"))
    _run_deferred_deletions_for_ride(ride)


def _retire_pending_offers(ride_id: str, db=None, session=None) -> None:
    """Course annulée : l'offre encore en attente est retirée et les chauffeurs SOLLICITE redeviennent DISPONIBLE."""
    try:
        database = db if db is not None else get_db()
        ride_oid = ObjectId(ride_id)
        pending_drivers = [
            o["driver_id"]
            for o in database.offers.find(
                {"ride_id": ride_oid, "status": "EN_ATTENTE"},
                {"driver_id": 1},
                session=session,
            )
        ]
        now = _utc_now()
        database.offers.update_many(
            {"ride_id": ride_oid, "status": "EN_ATTENTE"},
            {"$set": {"status": "RETIREE", "responded_at": now}},
            session=session,
        )
        if pending_drivers:
            release_solicited_drivers(database, pending_drivers, now=now, session=session)
    except Exception:
        # L'annulation est déjà enregistrée ; l'acceptation reste refusée de toute façon (course plus en RECHERCHE).
        logging.getLogger(__name__).exception("Retrait des offres en attente impossible (course %s)", ride_id)


def declare_arrival(ride_id: str, driver_id: str) -> dict:
    """F-026 : chauffeur déclare SUR_PLACE."""
    ride = find_ride_by_id(ride_id)
    if not ride:
        raise RideNotFound()
    if str(ride.get("driver_id")) != driver_id:
        from domain.exceptions import PermissionDenied
        raise PermissionDenied("Cette course n'est pas la vôtre.")
    ok = transition_ride(
        ride_id,
        ride["status"],
        "SUR_PLACE",
        "driver",
        {"arrived_at": _utc_now()},
        expected_version=ride.get("version"),
    )
    if not ok:
        raise InvalidRideTransition("État de la course modifié entre-temps — réessayez.")
    return {"status": "SUR_PLACE"}


def start_ride(ride_id: str, driver_id: str) -> dict:
    """F-027 : chauffeur démarre EN_COURS."""
    ride = find_ride_by_id(ride_id)
    if not ride:
        raise RideNotFound()
    if str(ride.get("driver_id")) != driver_id:
        from domain.exceptions import PermissionDenied
        raise PermissionDenied()
    ok = transition_ride(
        ride_id,
        ride["status"],
        "EN_COURS",
        "driver",
        {"started_at": _utc_now()},
        expected_version=ride.get("version"),
    )
    if not ok:
        raise InvalidRideTransition("État de la course modifié entre-temps — réessayez.")
    return {"status": "EN_COURS"}


def finish_ride(ride_id: str, driver_id: str, amount_millimes: int) -> dict:
    """
    F-031 : clôture normale + montant compteur.
    DEC-002 : montant déclaré au compteur, règlement espèces, aucun statut Payé.
    """
    if isinstance(amount_millimes, bool) or not isinstance(amount_millimes, int) or not (
        MIN_AMOUNT_MILLIMES <= amount_millimes <= MAX_AMOUNT_MILLIMES
    ):
        raise InvalidAmount(
            f"Montant hors bornes : {amount_millimes} millimes "
            f"(attendu {MIN_AMOUNT_MILLIMES}–{MAX_AMOUNT_MILLIMES})."
        )
    ride = find_ride_by_id(ride_id)
    if not ride:
        raise RideNotFound()
    if str(ride.get("driver_id")) != driver_id:
        from domain.exceptions import PermissionDenied
        raise PermissionDenied()

    def _tx_finish(db, session):
        ok = transition_ride(
            ride_id,
            ride["status"],
            "TERMINEE",
            "driver",
            {"amount_millimes": amount_millimes, "finished_at": _utc_now()},
            expected_version=ride.get("version"),
            db=db,
            session=session,
        )
        if not ok:
            raise InvalidRideTransition("État de la course modifié entre-temps — réessayez.")
        release_driver_from_ride(db, ride.get("driver_id"), session=session)

    run_in_transaction(_tx_finish, db=get_db())
    _run_deferred_deletions_for_ride(ride)
    return {"status": "TERMINEE", "amount_millimes": amount_millimes}


def declare_no_show(ride_id: str, driver_id: str, reason: str = "ABSENT") -> dict:
    """F-030 : passager absent."""
    ride = find_ride_by_id(ride_id)
    if not ride:
        raise RideNotFound()
    if str(ride.get("driver_id")) != driver_id:
        from domain.exceptions import PermissionDenied
        raise PermissionDenied()
    if ride["status"] != "SUR_PLACE":
        raise InvalidRideTransition("Déclaration d'absence possible seulement en SUR_PLACE.")

    def _tx_no_show(db, session):
        ok = transition_ride(
            ride_id,
            "SUR_PLACE",
            "ANNULEE",
            "system",
            {"cancellation_reason": reason, "cancelled_by": "driver"},
            expected_version=ride.get("version"),
            db=db,
            session=session,
        )
        if not ok:
            raise InvalidRideTransition("État de la course modifié entre-temps — réessayez.")
        release_driver_from_ride(db, ride.get("driver_id"), session=session)

    run_in_transaction(_tx_no_show, db=get_db())
    _run_deferred_deletions_for_ride(ride)
    return {"status": "ANNULEE", "reason": reason}
