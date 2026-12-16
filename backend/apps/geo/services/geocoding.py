"""Géocodage inverse Google (Geocoding API). La clé n'est jamais journalisée ni renvoyée."""
import logging
import time
import requests
from django.conf import settings
from django.core.cache import cache
from apps.geo.errors import GeoNotConfigured, GeoQuotaExceeded, GeoProviderDenied, GeoTimeout, GeoInvalidParams

logger = logging.getLogger(__name__)
URL = "https://maps.googleapis.com/maps/api/geocode/json"
CACHE_TTL_S = 24 * 3600
# Emprise de la Tunisie avec marge
LAT_RANGE, LON_RANGE = (30.0, 37.8), (7.3, 11.8)


def validate_coords(lat, lon):
    try:
        lat, lon = float(lat), float(lon)
    except (TypeError, ValueError):
        raise GeoInvalidParams("lat et lon doivent être des nombres.")
    if not (LAT_RANGE[0] <= lat <= LAT_RANGE[1] and LON_RANGE[0] <= lon <= LON_RANGE[1]):
        raise GeoInvalidParams("Coordonnées hors de la Tunisie.")
    return lat, lon


def _component(components, *types):
    for c in components:
        if any(t in c.get("types", []) for t in types):
            return c.get("long_name")
    return None


def _pick_best(results):
    """Résultat le plus utile : le premier qui contient une rue ; sinon le premier qui n'est pas un Plus Code."""
    for r in results:
        if any("route" in c.get("types", []) for c in r.get("address_components", [])):
            return r
    for r in results:
        if "plus_code" not in r.get("types", []):
            return r
    return results[0]


def _reverse_osm(lat, lon):
    """Nominatim (test, sans clé) : cache 6 h par cellule de ~11 m ; les coordonnées renvoyées sont celles de la requête."""
    from apps.geo.services import osm   # import tardif : osm → validation → geocoding
    ck = f"geo:rev-osm:{lat:.4f}:{lon:.4f}"
    hit = cache.get(ck)
    if hit is not None:
        return {**hit, "lat": lat, "lon": lon}
    out = osm.reverse(lat, lon)
    cache.set(ck, out, 6 * 3600)
    return out


def reverse_geocode(lat, lon):
    lat, lon = validate_coords(lat, lon)
    if settings.GEO_PROVIDER == "osm":
        return _reverse_osm(lat, lon)
    key = settings.GOOGLE_MAPS_SERVER_KEY
    if not key:
        raise GeoNotConfigured("Clé Google serveur non configurée.")
    ck = f"geo:rev:{lat:.4f}:{lon:.4f}"
    hit = cache.get(ck)
    if hit is not None:
        return hit
    data = None
    for attempt in (1, 2):  # une seule nouvelle tentative
        try:
            r = requests.get(URL, params={"latlng": f"{lat},{lon}", "language": "fr", "key": key},
                             timeout=(settings.GEO_CONNECT_TIMEOUT_S, settings.GEO_READ_TIMEOUT_S))
            if r.status_code >= 500 and attempt == 1:
                time.sleep(0.3)
                continue
            data = r.json()
            break
        except requests.Timeout:
            if attempt == 2:
                raise GeoTimeout("Google n'a pas répondu à temps.")
            time.sleep(0.3)
        except (requests.RequestException, ValueError):
            logger.warning("geocoding: erreur réseau/JSON (détails masqués)")  # jamais l'URL (contient la clé)
            raise GeoProviderDenied("Service de géocodage indisponible.")
    status = data.get("status")
    if status == "OVER_QUERY_LIMIT":
        raise GeoQuotaExceeded("Quota Google dépassé.")
    if status in ("REQUEST_DENIED", "INVALID_REQUEST"):
        logger.warning("geocoding: %s — %s", status, (data.get("error_message") or "")[:120].replace(key, "***"))
        raise GeoProviderDenied("Requête refusée par Google (clé ou API non autorisée).")
    results = data.get("results") or []
    if status == "ZERO_RESULTS" or not results:
        out = {"address": None, "street": None, "street_number": None, "district": None, "city": None,
               "governorate": None, "approximate": True, "location_type": None, "lat": lat, "lon": lon}
    else:
        best = _pick_best(results)
        comps = best.get("address_components", [])
        # Quartier / ville / gouvernorat : le meilleur résultat d'abord, puis les autres résultats (Google les répartit).
        all_comps = comps + [c for r in results if r is not best for c in r.get("address_components", [])]
        street = _component(comps, "route")
        ltype = (best.get("geometry") or {}).get("location_type")
        is_plus_code = "plus_code" in best.get("types", [])
        out = {
            "address": None if is_plus_code else best.get("formatted_address"),  # un Plus Code n'est pas une adresse lisible
            "street": street,
            "street_number": _component(comps, "street_number") if street else None,
            "district": _component(all_comps, "sublocality", "sublocality_level_1", "sublocality_level_2", "neighborhood"),
            "city": _component(all_comps, "locality", "administrative_area_level_2"),
            "governorate": _component(all_comps, "administrative_area_level_1"),
            "approximate": street is None or ltype in ("APPROXIMATE", "GEOMETRIC_CENTER"),
            "location_type": ltype,
            "lat": lat, "lon": lon,
        }
    cache.set(ck, out, CACHE_TTL_S)
    return out
