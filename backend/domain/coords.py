"""
Extraction STRICTE des coordonnées d'un lieu de course (départ / destination).

Règle (coding.md, priorité 1) : une position absente ou invalide n'est JAMAIS remplacée par des
coordonnées fixes (l'ancien code renvoyait le centre de Monastir). Une erreur explicite est levée et
le mobile demande à l'utilisateur de choisir son point de départ.
"""
import math

from domain.exceptions import InvalidRideLocation

# Emprise de la Tunisie avec marge (la plateforme ne dessert que la Tunisie).
LAT_MIN, LAT_MAX = 30.0, 37.8
LON_MIN, LON_MAX = 7.3, 11.8

_ROLE_MESSAGES = {
    "origin": "Votre position de départ est absente ou invalide. Choisissez votre point de départ sur la carte.",
    "destination": "La destination est absente ou invalide. Choisissez votre destination.",
}


def _raw_pair(loc):
    """Renvoie (lon, lat) brut selon les formats acceptés, ou None si aucun format ne correspond."""
    if not isinstance(loc, dict):
        return None
    coords = loc.get("coordinates")
    if isinstance(coords, dict) and "coordinates" in coords:
        c = coords["coordinates"]
        if isinstance(c, (list, tuple)) and len(c) >= 2:
            return c[0], c[1]
        return None
    if isinstance(coords, (list, tuple)) and len(coords) >= 2:
        return coords[0], coords[1]
    for lon_key, lat_key in (("lon", "lat"), ("lng", "lat"), ("longitude", "latitude")):
        if lon_key in loc and lat_key in loc:
            return loc[lon_key], loc[lat_key]
    return None


def extract_coords(loc, role: str = "origin") -> tuple[float, float]:
    """Retourne (lon, lat) valides ou lève InvalidRideLocation. Aucune valeur par défaut."""
    message = _ROLE_MESSAGES.get(role, _ROLE_MESSAGES["origin"])
    pair = _raw_pair(loc)
    if pair is None:
        raise InvalidRideLocation(message, {"field": role, "reason": "missing_coordinates"})
    try:
        lon, lat = float(pair[0]), float(pair[1])
    except (TypeError, ValueError):
        raise InvalidRideLocation(message, {"field": role, "reason": "not_a_number"})
    if not (math.isfinite(lon) and math.isfinite(lat)):
        raise InvalidRideLocation(message, {"field": role, "reason": "not_finite"})
    if lat == 0 and lon == 0:
        raise InvalidRideLocation(message, {"field": role, "reason": "null_island"})
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        raise InvalidRideLocation(message, {"field": role, "reason": "out_of_range"})
    if not (LAT_MIN <= lat <= LAT_MAX and LON_MIN <= lon <= LON_MAX):
        raise InvalidRideLocation(message, {"field": role, "reason": "outside_service_area"})
    return lon, lat
