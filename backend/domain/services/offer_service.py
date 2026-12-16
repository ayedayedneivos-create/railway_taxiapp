"""
Service métier des offres chauffeur — Projet TaxiM (ARC-02 / ARC-03 / ARC-04 / ARC-11).

Centralise la lecture, l'acceptation transactionnelle et le refus des offres,
ainsi que les transitions associées sur `offers`, `rides` et `driver_profiles`.
"""
import logging
from datetime import datetime, timezone

from bson import ObjectId
from pymongo.errors import DuplicateKeyError

from apps.rides.serializers import serialize_ride
from domain.exceptions import (
    AccountSuspended,
    DriverAlreadyAssigned,
    DriverNotAvailable,
    InvalidRideTransition,
    OfferExpired,
    OfferNotForThisDriver,
    OfferNotFound,
)
from domain.services.availability_service import release_solicited_drivers
from domain.services.dispatch_service import dispatch_next
from domain.services.ride_service import transition_ride
from domain.states import is_offer_transition_allowed
from persistence.mongodb import get_db as _orig_get_db
from persistence.mongodb import run_in_transaction
from persistence.repositories.cities_repo import get_city_config

logger = logging.getLogger(__name__)


def get_db():
    return _orig_get_db()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _oid(value: str) -> ObjectId | None:
    try:
        return ObjectId(str(value))
    except Exception:
        return None


def get_active_offer_for_driver(driver_id: str, *, db=None) -> dict | None:
    """Lit l'offre EN_ATTENTE non échue du chauffeur (expiration laissée au planificateur) et retire un éventuel orphelin de course close."""
    database = db if db is not None else get_db()
    now = _now()
    uid = ObjectId(str(driver_id))

    offer = database.offers.find_one({
        "driver_id": uid,
        "status": "EN_ATTENTE",
        "expires_at": {"$gte": now},
    })
    if not offer:
        return None
    ride = database.rides.find_one({"_id": offer["ride_id"]}, {"status": 1})
    if not ride or ride.get("status") != "RECHERCHE":
        database.offers.update_one(
            {"_id": offer["_id"], "status": "EN_ATTENTE"},
            {"$set": {"status": "RETIREE", "responded_at": now}},
        )
        release_solicited_drivers(database, [uid], now=now)
        return None
    return offer


def accept_offer(offer_id: str, driver_id: str, *, db=None) -> dict:
    """Accepte atomiquement une offre, attribue la course via `transition_ride` et passe le chauffeur EN_COURSE."""
    database = db if db is not None else get_db()
    driver_oid = ObjectId(str(driver_id))
    offer_oid = _oid(offer_id)
    offer = database.offers.find_one({"_id": offer_oid}) if offer_oid else None
    if not offer:
        raise OfferNotFound()
    if str(offer["driver_id"]) != str(driver_id):
        raise OfferNotForThisDriver()
    if offer.get("status") != "EN_ATTENTE":
        raise OfferExpired("Cette offre n'est plus en attente.")
    now = _now()
    if offer["expires_at"].replace(tzinfo=timezone.utc) <= now:
        raise OfferExpired("Cette offre a expiré.")

    user = database.users.find_one({"_id": driver_oid}, {"status": 1})
    if user is not None and str(user.get("status") or "active").lower() not in ("active", "actif"):
        raise AccountSuspended("Votre compte est suspendu ou désactivé.")

    profile = database.driver_profiles.find_one(
        {"user_id": driver_oid},
        {"availability": 1, "enabled": 1},
    )
    if profile is not None:
        if profile.get("enabled") is False:
            raise DriverNotAvailable("Votre compte chauffeur est désactivé : vous ne pouvez pas accepter de course.")
        if profile.get("availability") in ("HORS_LIGNE", "EN_COURSE"):
            raise DriverNotAvailable("Vous êtes hors ligne ou déjà en course : impossible d'accepter cette offre.")

    def _tx_accept(tx_db, session):
        offer_claim = tx_db.offers.update_one(
            {
                "_id": offer["_id"],
                "driver_id": driver_oid,
                "status": "EN_ATTENTE",
                "expires_at": {"$gt": now},
            },
            {"$set": {"status": "ACCEPTEE", "responded_at": now}},
            session=session,
        )
        if offer_claim.matched_count == 0:
            raise OfferExpired("Offre expirée ou déjà traitée.")

        def _revert_offer_if_no_tx():
            if session is None:
                tx_db.offers.update_one(
                    {"_id": offer["_id"], "status": "ACCEPTEE"},
                    {"$set": {"status": "RETIREE", "responded_at": _now()}},
                )

        try:
            claimed = transition_ride(
                str(offer["ride_id"]),
                "RECHERCHE",
                "ATTRIBUEE",
                "system",
                {"driver_id": driver_oid, "assigned_at": now},
                db=tx_db,
                session=session,
            )
        except DuplicateKeyError:
            _revert_offer_if_no_tx()
            raise DriverAlreadyAssigned("Vous avez déjà une course active.")
        except InvalidRideTransition:
            _revert_offer_if_no_tx()
            raise OfferExpired("Course déjà attribuée ou annulée.")

        if not claimed:
            _revert_offer_if_no_tx()
            raise OfferExpired("Course déjà attribuée ou annulée.")

        other_drivers = [
            o["driver_id"]
            for o in tx_db.offers.find(
                {"ride_id": offer["ride_id"], "status": "EN_ATTENTE", "_id": {"$ne": offer["_id"]}},
                {"driver_id": 1},
                session=session,
            )
        ]
        tx_db.offers.update_many(
            {"ride_id": offer["ride_id"], "status": "EN_ATTENTE", "_id": {"$ne": offer["_id"]}},
            {"$set": {"status": "RETIREE", "responded_at": now}},
            session=session,
        )
        if other_drivers:
            release_solicited_drivers(tx_db, other_drivers, now=now, session=session)

        if profile is not None:
            tx_db.driver_profiles.update_one(
                {"user_id": driver_oid},
                {"$set": {"availability": "EN_COURSE", "consecutive_offer_expirations": 0, "updated_at": now}},
                session=session,
            )

    run_in_transaction(_tx_accept, db=database)

    logger.info(
        "[OFFER] accepted ride_id=%s offer_id=%s driver_id=%s",
        offer["ride_id"], offer_id, driver_id,
    )
    body = {"detail": "Offre acceptée.", "ride_id": str(offer["ride_id"])}
    ride = database.rides.find_one({"_id": offer["ride_id"]})
    try:
        body["ride"] = serialize_ride(ride) if ride else None
    except Exception:
        logger.exception("Sérialisation de la course acceptée impossible (la réservation est déjà enregistrée)")
    if ride and ride.get("passenger_id"):
        try:
            from django.conf import settings
            from domain.services.fcm_service import (
                build_ride_accepted_push_params,
                enqueue_passenger_ride_accepted_push,
                notify_passenger_ride_accepted,
                record_outbox_event,
            )
            from persistence.repositories.notifications_repo import notify_user

            passenger_id = str(ride["passenger_id"])
            notify_user(
                passenger_id,
                "ride_accepted",
                "Chauffeur trouvé",
                "Votre chauffeur est en route vers votre point de prise en charge.",
                data={"ride_id": str(ride["_id"]), "status": "ATTRIBUEE"},
                dedup_key=f"ride_accepted:{ride['_id']}",
                db=database,
            )
            if getattr(settings, "FCM_ASYNC_VIA_OUTBOX", False):
                enqueue_passenger_ride_accepted_push(database, passenger_id, ride, offer_id=offer["_id"])
            else:
                delivery = notify_passenger_ride_accepted(passenger_id, ride, db=database)
                record_outbox_event(
                    database,
                    event_type="ride.accepted",
                    ride_id=ride["_id"],
                    offer_id=offer["_id"],
                    target_user_id=ride["passenger_id"],
                    delivery=delivery,
                    retry_payload=build_ride_accepted_push_params(passenger_id, ride),
                )
        except Exception:
            logger.exception("[OFFER] post_accept_notify_failed ride_id=%s", ride.get("_id"))
    return body


def refuse_offer(offer_id: str, driver_id: str, *, db=None) -> dict:
    """Refuse une offre EN_ATTENTE, libère le chauffeur SOLLICITE et répartit au suivant."""
    database = db if db is not None else get_db()
    offer_oid = _oid(offer_id)
    offer = database.offers.find_one({"_id": offer_oid}) if offer_oid else None
    if not offer:
        raise OfferNotFound()
    if str(offer["driver_id"]) != str(driver_id):
        raise OfferNotForThisDriver()
    if not is_offer_transition_allowed(offer.get("status"), "REFUSEE", "driver"):
        raise OfferExpired("Offre déjà traitée.")

    now = _now()
    res = database.offers.update_one(
        {"_id": offer["_id"], "status": "EN_ATTENTE"},
        {"$set": {"status": "REFUSEE", "responded_at": now}},
    )
    if res.matched_count == 0:
        raise OfferExpired("Offre déjà traitée.")

    driver_oid = ObjectId(str(driver_id))
    database.driver_profiles.update_one(
        {"user_id": driver_oid},
        {"$set": {"consecutive_offer_expirations": 0, "updated_at": now}},
    )
    release_solicited_drivers(database, [driver_oid], now=now)

    next_offer = dispatch_next(str(offer["ride_id"]))
    if next_offer is None:
        ride = database.rides.find_one({"_id": offer["ride_id"]}, {"city_id": 1, "status": 1, "version": 1})
        max_offers = int(get_city_config((ride or {}).get("city_id"), db=database)["max_offers_per_search"])
        solicited_count = database.offers.count_documents({"ride_id": offer["ride_id"]})
        has_pending = database.offers.find_one({"ride_id": offer["ride_id"], "status": "EN_ATTENTE"}, {"_id": 1})
        if ride and ride.get("status") == "RECHERCHE" and solicited_count >= max_offers and not has_pending:
            transition_ride(
                str(offer["ride_id"]),
                "RECHERCHE",
                "EXPIREE",
                "system",
                expected_version=ride.get("version"),
                db=database,
            )
    logger.info(
        "[OFFER] refused ride_id=%s offer_id=%s driver_id=%s next_offer_id=%s",
        offer["ride_id"], offer_id, driver_id, next_offer["_id"] if next_offer else None,
    )
    return {"detail": "Offre refusée."}
