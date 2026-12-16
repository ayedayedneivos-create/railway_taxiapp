"""
Services publics OpenStreetMap, gratuits et SANS clé — destinés aux TESTS (politiques d'usage respectées, disponibilité non garantie) :

  - Nominatim  /reverse : GPS → adresse (rue, quartier, ville, gouvernorat).
  - OSRM       /route   : itinéraire routier réel (distance m, durée s, géométrie GeoJSON). Ordre des coordonnées : LON,LAT.

Règles : User-Agent identifiable, délais, cache, limiteur global (Nominatim ≤ 1 requête/s), aucune clé, aucune coordonnée
modifiée : les coordonnées reçues du GPS sont transmises telles quelles, le résultat du géocodage ne les change jamais.
Chaque réponse porte `provider` ; en cas d'échec une erreur explicite est levée (jamais d'adresse ni de trajet inventés).
"""
import logging
import requests
from django.conf import settings
from apps.geo.errors import GeoProviderDenied, GeoQuotaExceeded, GeoTimeout
from apps.geo.services import ratelimit

logger = logging.getLogger(__name__)

# Un départ / une arrivée trop éloigné du réseau routier rend l'itinéraire douteux (OSRM « accroche » au plus proche).
SNAP_WARN_M = 300


def _get(provider: str, url: str, params: dict, min_interval: float):
    """GET JSON avec limiteur global, User-Agent, délais et traduction des erreurs. Jamais de donnée sensible journalisée."""
    ratelimit.acquire(provider, min_interval)
    timeout = (settings.GEO_CONNECT_TIMEOUT_S, settings.GEO_READ_TIMEOUT_S + 3)
    try:
        r = requests.get(url, params=params, headers={"User-Agent": settings.GEO_USER_AGENT, "Accept": "application/json"}, timeout=timeout)
    except requests.Timeout:
        raise GeoTimeout(f"Le service {provider} n'a pas répondu à temps.")
    except requests.RequestException:
        logger.warning("%s: erreur réseau (détails masqués)", provider)
        raise GeoProviderDenied(f"Service {provider} indisponible.")
    if r.status_code in (429, 403):
        logger.warning("%s: HTTP %s (limite d'usage ?)", provider, r.status_code)
        raise GeoQuotaExceeded(f"Service {provider} : limite d'usage atteinte, réessayez plus tard.")
    if r.status_code != 200:
        logger.warning("%s: HTTP %s", provider, r.status_code)
        raise GeoProviderDenied(f"Service {provider} indisponible.")
    try:
        return r.json()
    except ValueError:
        raise GeoProviderDenied(f"Réponse {provider} illisible.")


# ── Nominatim : géocodage inverse ─────────────────────────────────────────────────────────────────────────

def _strip_admin(value):
    """« Délégation Monastir » → « Monastir » ; « Gouvernorat Sfax » → « Sfax »."""
    import re
    return re.sub(r"^(Délégation|Delegation|Gouvernorat)\s+(de\s+)?", "", value or "", flags=re.I).strip() or None


def parse_nominatim(j: dict, lat: float, lon: float) -> dict:
    """Réponse Nominatim → même structure que le géocodage Google. Les coordonnées renvoyées sont celles de la REQUÊTE."""
    a = j.get("address") or {}
    category = j.get("category") or j.get("class")
    extra = {**(j.get("namedetails") or {}), **(j.get("extratags") or {})}
    road = a.get("road") or a.get("pedestrian") or a.get("footway") or a.get("path")
    # Route sans nom mais avec référence (ex. « C100e ») : la référence est affichée comme nom de route.
    if not road and category == "highway" and extra.get("ref"):
        road = str(extra["ref"]).strip()
    city = a.get("city") or a.get("town") or a.get("village") or a.get("municipality") or _strip_admin(a.get("state_district")) or _strip_admin(a.get("state"))
    # Quartier : seulement avec une route. Sans route, Nominatim donne le quartier (grand polygone) du point, ce qui
    # peut être éloigné de la position réelle ; il n'est alors pas présenté comme adresse.
    district = (a.get("suburb") or a.get("neighbourhood") or a.get("quarter") or a.get("residential") or a.get("county")) if road else None
    return {
        "address": j.get("display_name") if road else None,
        "street": road or None,
        "street_number": a.get("house_number") if road else None,
        "district": district if district and district != city else None,
        "city": city,
        "governorate": _strip_admin(a.get("state")),
        "approximate": road is None,
        "location_type": "OSM_HIGHWAY_REF" if (road and not a.get("road") and extra.get("ref")) else ("OSM" if road else "OSM_AREA"),
        "lat": lat, "lon": lon,           # coordonnées de la requête, jamais celles du résultat
        "provider": "nominatim",
    }


def reverse(lat: float, lon: float) -> dict:
    j = _get("nominatim", settings.NOMINATIM_URL, {
        "lat": f"{lat:.7f}", "lon": f"{lon:.7f}", "format": "jsonv2", "zoom": 18, "addressdetails": 1,
        "namedetails": 1, "extratags": 1, "accept-language": "fr",
    }, settings.NOMINATIM_MIN_INTERVAL_S)
    if j.get("error"):  # « Unable to geocode » : aucune donnée à cet endroit (pas une panne)
        return {"address": None, "street": None, "street_number": None, "district": None, "city": None, "governorate": None,
                "approximate": True, "location_type": None, "lat": lat, "lon": lon, "provider": "nominatim"}
    return parse_nominatim(j, lat, lon)


# ── OSRM : itinéraire routier ─────────────────────────────────────────────────────────────────────────────

def route(origin, destination) -> dict:
    """Itinéraire réel entre DEUX coordonnées exactes. OSRM attend `longitude,latitude` (jamais l'inverse)."""
    (olat, olon), (dlat, dlon) = origin, destination
    url = f"{settings.OSRM_URL.rstrip('/')}/route/v1/driving/{olon:.6f},{olat:.6f};{dlon:.6f},{dlat:.6f}"
    data = _get("osrm", url, {"overview": "full", "geometries": "geojson", "alternatives": "false", "steps": "false"},
                settings.OSRM_MIN_INTERVAL_S)
    routes = data.get("routes") or []
    if data.get("code") != "Ok" or not routes:
        # Aucun itinéraire routier : réponse vide explicite, jamais une ligne droite inventée.
        return {"distance_m": None, "duration_s": None, "geometry": None, "polyline": None, "provider": "osrm",
                "origin": {"lat": olat, "lon": olon}, "destination": {"lat": dlat, "lon": dlon}}
    r = routes[0]
    geom = r.get("geometry") or {}
    coords = geom.get("coordinates") or []
    if geom.get("type") != "LineString" or len(coords) < 2:
        raise GeoProviderDenied("Géométrie OSRM invalide.")
    waypoints = data.get("waypoints") or []
    snaps = [round(w.get("distance", 0)) for w in waypoints]
    if any(s > SNAP_WARN_M for s in snaps):
        logger.warning("osrm: point éloigné du réseau routier (accroche %s m) — itinéraire à vérifier", snaps)
    return {
        "distance_m": round(r["distance"]),
        "duration_s": round(r["duration"]),
        "geometry": {"type": "LineString", "coordinates": coords},   # GeoJSON [lon, lat]
        "polyline": None,
        "provider": "osrm",
        "snap_m": snaps,
        # Coordonnées réellement envoyées à OSRM (traçabilité) : identiques au départ GPS validé et à la destination choisie.
        "origin": {"lat": olat, "lon": olon},
        "destination": {"lat": dlat, "lon": dlon},
    }
