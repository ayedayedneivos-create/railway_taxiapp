"""Itinéraire : Google Routes API (principal) puis repli OpenStreetMap/OSRM si Google refuse (facturation, clé, quota).
Le trajet est TOUJOURS calculé entre les deux coordonnées exactes reçues ; le tarif en découle (distance routière)."""
import logging
from django.conf import settings
from django.core.cache import cache
from apps.geo.errors import GeoNotConfigured, GeoProviderDenied, GeoQuotaExceeded, GeoTimeout
from apps.geo.services import fare, osm
from apps.geo.services.google_http import call_google

logger = logging.getLogger(__name__)
URL = "https://routes.googleapis.com/directions/v2:computeRoutes"
FALLBACK_ERRORS = (GeoNotConfigured, GeoProviderDenied, GeoQuotaExceeded, GeoTimeout)


def _google_route(olat, olon, dlat, dlon):
    body = {
        "origin": {"location": {"latLng": {"latitude": olat, "longitude": olon}}},
        "destination": {"location": {"latLng": {"latitude": dlat, "longitude": dlon}}},
        "travelMode": "DRIVE", "routingPreference": "TRAFFIC_UNAWARE",
        "languageCode": "fr", "units": "METRIC",
    }
    data = call_google("POST", URL, json_body=body,
                       field_mask="routes.distanceMeters,routes.duration,routes.polyline.encodedPolyline")
    routes = data.get("routes") or []
    if not routes:
        return {"distance_m": None, "duration_s": None, "polyline": None, "geometry": None, "provider": "google"}  # aucun itinéraire
    r = routes[0]
    dur = str(r.get("duration", ""))
    seconds = None
    if dur.endswith("s"):
        try:
            seconds = int(float(dur[:-1]))
        except ValueError:
            seconds = None
    return {"distance_m": r.get("distanceMeters"), "duration_s": seconds,
            "polyline": (r.get("polyline") or {}).get("encodedPolyline"), "geometry": None, "provider": "google"}


def _route_osrm_only(origin, destination, key):
    """Mode test : OSRM uniquement. Cache 10 min, clé = coordonnées exactes (5 décimales ≈ 1 m) : jamais un autre trajet."""
    ck = f"geo:rt-osrm:{key}"
    hit = cache.get(ck)
    if hit is not None:
        return hit
    result = osm.route(origin, destination)
    result["fare"] = fare.compute_fares(result.get("distance_m"))
    if result.get("distance_m") is not None:
        cache.set(ck, result, 600)
    return result


def compute_route(origin, destination):
    (olat, olon), (dlat, dlon) = origin, destination
    key = f"{olat:.5f}:{olon:.5f}:{dlat:.5f}:{dlon:.5f}"
    if settings.GEO_PROVIDER == "osm":
        return _route_osrm_only(origin, destination, key)
    for ck in (f"geo:rt:{key}", f"geo:rt-osm:{key}"):
        hit = cache.get(ck)
        if hit is not None:
            return hit
    try:
        result = _google_route(olat, olon, dlat, dlon)
        ttl, ck = 1800, f"geo:rt:{key}"
    except FALLBACK_ERRORS as google_error:
        logger.info("routes: Google indisponible (%s) — repli OpenStreetMap/OSRM", google_error.error_code)
        try:
            result = osm.route((olat, olon), (dlat, dlon))
        except FALLBACK_ERRORS:
            raise google_error  # la vraie cause (ex. facturation) reste visible
        ttl, ck = 600, f"geo:rt-osm:{key}"
    result["fare"] = fare.compute_fares(result.get("distance_m"))
    if result.get("distance_m") is not None:
        cache.set(ck, result, ttl)
    return result
