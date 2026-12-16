"""Tarif suggéré calculé en millimes entiers à partir de la DISTANCE ROUTIÈRE (ARC-17)."""
from django.conf import settings

TIER_MULTIPLIERS_PERMILLE = {"standard": 1000, "van": 1500, "premium": 2100}


def _round_half_millimes(millimes: int) -> int:
    """Arrondi entier au palier de 500 millimes (0,5 DT) le plus proche."""
    return ((int(millimes) + 250) // 500) * 500


def compute_fares_millimes(distance_m, city_id: str | None = None) -> dict | None:
    """{'standard': int, 'van': int, 'premium': int} en millimes ; None si distance inconnue."""
    if distance_m is None or distance_m < 0:
        return None
    if city_id:
        from persistence.repositories.cities_repo import get_city_config
        cfg = get_city_config(city_id)
        base_m = int(cfg["pricing_base_fare_millimes"])
        km_m = int(cfg["pricing_km_fare_millimes"])
    else:
        base_m = int(getattr(settings, "PRICING_BASE_FARE_MILLIMES", round(settings.PRICING_BASE_FARE_DT * 1000)))
        km_m = int(getattr(settings, "PRICING_KM_FARE_MILLIMES", round(settings.PRICING_KM_FARE_DT * 1000)))
    raw_m = base_m + int((km_m * float(distance_m) + 500.0) // 1000.0)
    return {
        tier: max(
            _round_half_millimes((raw_m * mult + 500) // 1000),
            _round_half_millimes((base_m * mult + 500) // 1000),
        )
        for tier, mult in TIER_MULTIPLIERS_PERMILLE.items()
    }


def compute_fares(distance_m, city_id: str | None = None):
    """{'standard': DT, 'van': DT, 'premium': DT} ; None si la distance est inconnue."""
    fares_m = compute_fares_millimes(distance_m, city_id=city_id)
    if fares_m is None:
        return None
    return {tier: round(val / 1000.0, 3) for tier, val in fares_m.items()}
