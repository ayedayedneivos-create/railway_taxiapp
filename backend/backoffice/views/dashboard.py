"""Vue du tableau de bord et des indicateurs clés du back-office Koursa (ADM-002)."""
from django.shortcuts import render

from backoffice.views.common import fmt_amount, require_right
from domain.services.admin_service import get_dashboard_metrics


@require_right("examine_docs", "suspend_accounts", "handle_complaints", "supervise_incidents", "view_sensitive")
def dashboard_view(request):
    m = get_dashboard_metrics()
    context = {
        "page_title": "Tableau de bord",
        "drivers_count": m["drivers_total"],
        "eligible_drivers": m["drivers_eligible"],
        "pending_validation": m["pending_validation"],
        "dossiers_to_examine": m["dossiers_pending"],
        "open_tickets": m["tickets_open"],
        "completed_rides_count": m["rides_completed"],
        "active_rides_count": m["rides_active"],
        "active_incidents": m["incidents_active"],
        "expired_docs": m["expired_docs"],
        "total_amount_tnd": fmt_amount(m["total_amount_millimes"]),
        "priority_alerts": m["priority_alerts"],
        "services_health": m["services_health"],
        "recent_rides": [
            {**r, "amount_tnd": fmt_amount(r.get("amount_millimes"))}
            for r in m["recent_rides"]
        ],
    }
    return render(request, "backoffice/dashboard.html", context)
