"""Vue d'état du service public (GET /api/v1/service/status)."""
import pytz
from datetime import datetime
from django.conf import settings
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.permissions import AllowAny
from domain.invariants import BRAND_NAME, SERVICE_END_HOUR, SERVICE_HOURS_DISPLAY, SERVICE_START_HOUR
from persistence.repositories.cities_repo import get_city_config


class ServiceStatusView(APIView):
    """Retourne l'état d'ouverture 24h/24, la marque et les paramètres tarifaires de la ville."""
    permission_classes = [AllowAny]
    authentication_classes = []

    def get(self, request):
        city_id = (request.query_params.get("city_id") or "").strip().lower() or None
        cfg = get_city_config(city_id)
        base_m = int(cfg["pricing_base_fare_millimes"])
        km_m = int(cfg["pricing_km_fare_millimes"])
        tz = pytz.timezone(cfg.get("timezone") or settings.TIME_ZONE)
        now_local = datetime.now(tz)
        from apps.accounts.staging_auth import (
            is_staging_otp_active,
            is_staging_provisional_dossier_active,
        )
        return Response({
            "brand": BRAND_NAME,
            "is_open": bool(cfg.get("active", True)),
            "open": bool(cfg.get("active", True)),
            "city_id": cfg["code"],
            "timezone": cfg.get("timezone") or settings.TIME_ZONE,
            "hours": SERVICE_HOURS_DISPLAY,
            "schedule": {"start": SERVICE_START_HOUR, "end": SERVICE_END_HOUR},
            "server_time_local": now_local.isoformat(),
            "app_env": getattr(settings, "APP_ENV", "production"),
            "auth": {
                "staging_otp_enabled": is_staging_otp_active(),
                "staging_provisional_dossier_enabled": is_staging_provisional_dossier_active(),
            },
            "pricing_model": "NEGOTIATED",
            "pricing_description": "Tarif suggéré ajustable avec négociation directe chauffeur-passager",
            "base_fare_millimes": base_m,
            "km_fare_millimes": km_m,
            "base_fare_dt": base_m / 1000.0,
            "km_fare_dt": km_m / 1000.0,
            "zone": {
                "code": cfg["code"],
                "name": cfg.get("name", "Monastir & Régions"),
                "description": f"Zone active {SERVICE_HOURS_DISPLAY} — Tarification négociée en direct.",
                "status": "ACTIVE_24_7" if cfg.get("active", True) else "INACTIVE",
            },
        })
