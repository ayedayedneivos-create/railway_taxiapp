"""Vue back-office des paramètres, profils RBAC et journal d'audit (ADM-012)."""
from django.conf import settings
from django.shortcuts import render

from backoffice.views.common import get_admin_info, require_right
from domain.invariants import SERVICE_HOURS_DISPLAY
from persistence.repositories.admin_repo import ADMIN_PROFILES, get_audit_events


@require_right("view_sensitive")
def settings_view(request):
    audit_events = get_audit_events(limit=50)
    current_profile = get_admin_info(request)["profile"]

    return render(request, "backoffice/settings.html", {
        "page_title": "Paramètres et journal",
        "two_factor_enabled": getattr(settings, "ADMIN_2FA_ENABLED", True),
        "current_profile": current_profile,
        "profiles": ADMIN_PROFILES,
        "audit_events": audit_events,
        "service_hours": f"{SERVICE_HOURS_DISPLAY} (Continu)",
        "zone_name": "Monastir & Régions",
    })
