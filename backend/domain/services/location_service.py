"""Validation des positions GPS chauffeur (bornes géographiques, fraîcheur, précision, ordre)."""
from datetime import datetime, timedelta, timezone

from domain.exceptions import (
    FutureLocationFix, ImpreciseLocationFix, InvalidLocationPayload, StaleLocationFix,
)
from domain.invariants import GPS_MAX_AGE_SECONDS, GPS_MIN_PRECISION_METERS

CLOCK_SKEW_SECONDS = 5
# Dérive d'horloge maximale corrigée à partir de client_sent_at (NVplan H-06).
MAX_CLOCK_CORRECTION_SECONDS = 600


def _to_float(value, field: str) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        raise InvalidLocationPayload(f"{field} : nombre requis.")


def _extract_lon_lat(data) -> tuple[float, float]:
    """Accepte lon/lat, lng/lat, longitude/latitude, ou GeoJSON {coordinates: {coordinates: [lon, lat]}}."""
    coords = data.get("coordinates")
    if isinstance(coords, dict):
        coords = coords.get("coordinates")
    if isinstance(coords, (list, tuple)) and len(coords) >= 2:
        lon, lat = coords[0], coords[1]
    else:
        lon = data.get("lon", data.get("lng", data.get("longitude")))
        lat = data.get("lat", data.get("latitude"))
    lon = _to_float(lon, "longitude")
    lat = _to_float(lat, "latitude")
    if not (-180.0 <= lon <= 180.0) or not (-90.0 <= lat <= 90.0):
        raise InvalidLocationPayload("Coordonnées hors plage WGS84.")
    if lon == 0.0 and lat == 0.0:
        raise InvalidLocationPayload("Coordonnées nulles refusées.")
    return lon, lat


def _parse_captured_at(raw) -> datetime:
    if not raw or not isinstance(raw, str):
        raise InvalidLocationPayload("captured_at requis (horodatage ISO-8601 de la mesure).")
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        raise InvalidLocationPayload("captured_at : format ISO-8601 invalide.")
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def parse_driver_fix(data, now: datetime | None = None) -> dict:
    """
    Valide la charge utile et renvoie un dict normalisé :
    {lon, lat, precision_m, captured_at (aware UTC), sequence, device_session_id}.
    Lève une TaxiMException (422) si la position doit être refusée.
    """
    now = now or datetime.now(timezone.utc)
    lon, lat = _extract_lon_lat(data)

    precision_raw = data.get("precision_m", data.get("accuracy"))
    if precision_raw is None:
        raise InvalidLocationPayload("precision_m requise.")
    precision_m = _to_float(precision_raw, "precision_m")
    if precision_m <= 0:
        raise InvalidLocationPayload("precision_m doit être positive.")
    if precision_m > GPS_MIN_PRECISION_METERS:
        raise ImpreciseLocationFix(
            f"Précision {precision_m:.0f} m supérieure au maximum {GPS_MIN_PRECISION_METERS} m."
        )

    captured_at = _parse_captured_at(data.get("captured_at"))
    # Correction de dérive : client_sent_at = heure du téléphone à l'envoi. Décalage = heure serveur - heure téléphone.
    clock_offset = timedelta(0)
    if data.get("client_sent_at"):
        sent_at = _parse_captured_at(data.get("client_sent_at"))
        offset = now - sent_at
        bound = timedelta(seconds=MAX_CLOCK_CORRECTION_SECONDS)
        clock_offset = max(-bound, min(bound, offset))
        captured_at = captured_at + clock_offset
    age = now - captured_at
    if age > timedelta(seconds=GPS_MAX_AGE_SECONDS):
        raise StaleLocationFix(
            f"Position mesurée il y a {age.total_seconds():.0f} s (maximum {GPS_MAX_AGE_SECONDS} s)."
        )
    if age < -timedelta(seconds=CLOCK_SKEW_SECONDS):
        raise FutureLocationFix("Horodatage de mesure postérieur à l'heure serveur.")

    try:
        sequence = int(data.get("sequence", 0))
    except (TypeError, ValueError):
        raise InvalidLocationPayload("sequence : entier requis.")

    return {
        "lon": lon,
        "lat": lat,
        "precision_m": precision_m,
        "captured_at": captured_at,
        "sequence": sequence,
        "device_session_id": str(data.get("device_session_id", "") or ""),
        "clock_offset_s": clock_offset.total_seconds(),
    }
