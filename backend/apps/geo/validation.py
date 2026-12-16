"""Validation des paramètres reçus (jamais de confiance dans le client)."""
import math
import re
from apps.geo.errors import GeoInvalidParams
from apps.geo.services.geocoding import validate_coords
from apps.geo.services.google_http import GeoBadRequest

PLACE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,300}$")
SESSION_RE = re.compile(r"^[A-Za-z0-9-]{8,64}$")
COUNTRY_RE = re.compile(r"^(\*|[A-Za-z]{2})$")
MAX_ROUTE_DISTANCE_M = 600_000
MAX_NEARBY_RADIUS_M = 200


def haversine_m(lat1, lon1, lat2, lon2):
    r = 6_371_000
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def clean_query(q):
    q = "".join(ch for ch in (q or "") if ch.isprintable()).strip()
    q = " ".join(q.split())
    if not (3 <= len(q) <= 100):
        raise GeoBadRequest("Le texte de recherche doit contenir entre 3 et 100 caractères.")
    return q


def clean_place_id(pid):
    if not isinstance(pid, str) or not PLACE_ID_RE.match(pid):
        raise GeoBadRequest("Identifiant de lieu invalide.")
    return pid


def clean_session(s):
    if s in (None, ""):
        return None
    if not isinstance(s, str) or not SESSION_RE.match(s):
        raise GeoBadRequest("Identifiant de session invalide.")
    return s


def clean_radius(r):
    try:
        r = float(r)
    except (TypeError, ValueError):
        raise GeoBadRequest("rayon invalide.")
    if not (0 < r <= MAX_NEARBY_RADIUS_M):
        raise GeoBadRequest(f"Le rayon doit être compris entre 1 et {MAX_NEARBY_RADIUS_M} m.")
    return r


def clean_route(body):
    if not isinstance(body, dict):
        raise GeoInvalidParams("Corps de requête invalide.")
    o, d = body.get("origin"), body.get("destination")
    if not isinstance(o, dict) or not isinstance(d, dict):
        raise GeoInvalidParams("origin et destination requis.")
    olat, olon = validate_coords(o.get("lat"), o.get("lon"))
    dlat, dlon = validate_coords(d.get("lat"), d.get("lon"))
    dist = haversine_m(olat, olon, dlat, dlon)
    if dist < 20:
        raise GeoInvalidParams("Départ et destination identiques.")
    if dist > MAX_ROUTE_DISTANCE_M:
        raise GeoInvalidParams("Trajet trop long (> 600 km).")
    return (olat, olon), (dlat, dlon)


def clean_global_coords(raw_lat, raw_lon):
    """Coordonnées GPS internationales optionnelles (Maps Engine) : valide les bornes WGS84 sans restreindre au seul territoire tunisien."""
    if raw_lat in (None, "") or raw_lon in (None, ""):
        return None, None
    try:
        lat, lon = float(raw_lat), float(raw_lon)
    except (TypeError, ValueError):
        raise GeoInvalidParams("lat et lon doivent être des nombres.")
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0) or (lat == 0.0 and lon == 0.0) or not (math.isfinite(lat) and math.isfinite(lon)):
        raise GeoInvalidParams("Coordonnées géographiques invalides.")
    return lat, lon


def clean_country(c):
    """Code pays ISO-3166 alpha-2 optionnel (ex. 'TN', 'FR') ou '*' pour recherche mondiale."""
    if c in (None, ""):
        return None
    if not isinstance(c, str) or not COUNTRY_RE.match(c.strip()):
        raise GeoBadRequest("Code pays invalide (attendu ISO-2 ou '*').")
    c = c.strip()
    return "*" if c == "*" else c.upper()


def clean_limit(val, default=10, maximum=25):
    if val in (None, ""):
        return default
    try:
        n = int(val)
    except (TypeError, ValueError):
        raise GeoBadRequest("Paramètre limit invalide.")
    return max(1, min(maximum, n))


def clean_nearby_discovery_radius(r, max_radius_m=15_000):
    """Rayon optionnel pour la découverte multi-sources de destinations proches (borné par config, jamais national)."""
    if r in (None, ""):
        return None
    try:
        val = float(r)
    except (TypeError, ValueError):
        raise GeoBadRequest("rayon invalide.")
    if not math.isfinite(val) or not (50 <= val <= max_radius_m):
        raise GeoBadRequest(f"Le rayon doit être compris entre 50 et {int(max_radius_m)} m.")
    return val


def clean_location_source(src):
    allowed = {"fresh_gps", "recent_gps", "manual_pickup", "gps", "manual", "unknown"}
    s = str(src or "unknown").strip().lower()
    return s if s in allowed else "unknown"


def clean_lang(val):
    s = str(val or "fr").strip().lower()
    return "ar" if s.startswith("ar") else "fr"
