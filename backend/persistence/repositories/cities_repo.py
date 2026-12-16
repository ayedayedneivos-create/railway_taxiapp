"""
Configuration multi-villes (`cities`) — Projet TaxiM (ARC-05 / ARC-17).

Monastir (`monastir`) reste la ville pilote par défaut. Les lectures ne créent pas
de documents fictifs à la volée et basculent sur les paramètres `settings`/`invariants`
si la collection `cities` est vide ou si aucune base n'est connectée.
"""
from datetime import datetime, timezone

from django.conf import settings

from domain.invariants import (
    GPS_MAX_AGE_SECONDS,
    MAX_DRIVER_RADIUS_METERS,
    MAX_OFFERS_PER_SEARCH,
    OFFER_DURATION_SECONDS,
    RIDE_SEARCH_DURATION_SECONDS,
)
from persistence import mongodb

DEFAULT_CITY_CODE = "monastir"


def get_db():
    return mongodb.get_db()


def default_city_config(city_code: str = DEFAULT_CITY_CODE) -> dict:
    """Paramètres par défaut dérivés de `settings` et `domain.invariants`."""
    code = str(city_code or DEFAULT_CITY_CODE).strip().lower() or DEFAULT_CITY_CODE
    is_monastir = code == DEFAULT_CITY_CODE
    return {
        "code": code,
        "name": "Monastir & Régions" if is_monastir else code.title(),
        "currency": "TND",
        "timezone": getattr(settings, "TIME_ZONE", "Africa/Tunis"),
        "active": True,
        "offer_duration_seconds": int(OFFER_DURATION_SECONDS),
        "ride_search_duration_seconds": int(RIDE_SEARCH_DURATION_SECONDS),
        "max_offers_per_search": int(MAX_OFFERS_PER_SEARCH),
        "max_driver_radius_meters": int(MAX_DRIVER_RADIUS_METERS),
        "gps_max_age_seconds": int(GPS_MAX_AGE_SECONDS),
        "pricing_base_fare_millimes": int(getattr(settings, "PRICING_BASE_FARE_MILLIMES", 1500)),
        "pricing_km_fare_millimes": int(getattr(settings, "PRICING_KM_FARE_MILLIMES", 900)),
    }


def get_city_config(city_id: str | None = None, *, db=None) -> dict:
    """Lit la configuration d'une ville depuis `cities`, ou renvoie les valeurs par défaut."""
    code = str(city_id or DEFAULT_CITY_CODE).strip().lower() or DEFAULT_CITY_CODE
    base = default_city_config(code)
    doc = None
    try:
        database = db if db is not None else (get_db() if mongodb._db is not None or mongodb._client is not None else None)
        if database is not None:
            doc = database.cities.find_one({"code": code})
    except Exception:
        doc = None
    if not doc:
        return base
    merged = {**base}
    for key in (
        "name",
        "currency",
        "timezone",
        "active",
        "offer_duration_seconds",
        "ride_search_duration_seconds",
        "max_offers_per_search",
        "max_driver_radius_meters",
        "gps_max_age_seconds",
        "pricing_base_fare_millimes",
        "pricing_km_fare_millimes",
    ):
        if key in doc and doc[key] is not None:
            merged[key] = doc[key]
    return merged


def upsert_city_config(city_code: str, overrides: dict | None = None, *, db=None) -> dict:
    """Crée ou met à jour explicitement une ville dans `cities`."""
    code = str(city_code or DEFAULT_CITY_CODE).strip().lower() or DEFAULT_CITY_CODE
    database = db if db is not None else get_db()
    payload = {**default_city_config(code), **(overrides or {}), "code": code, "updated_at": datetime.now(timezone.utc)}
    database.cities.update_one({"code": code}, {"$set": payload}, upsert=True)
    return payload
