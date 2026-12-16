"""Vues back-office de supervision technique, incidents et alertes (ADM-010 & ADM-011)."""
from django.shortcuts import redirect, render

from backoffice.views.common import get_admin_info, require_post, require_right
from persistence.repositories.supervision_repo import (
    create_incident,
    get_alerts,
    get_incidents,
    get_services_health,
    mark_alert_read,
    mark_all_alerts_read,
    update_incident_status,
)


@require_right("supervise_incidents")
def supervision_view(request):
    services = get_services_health()
    incidents = get_incidents()
    alerts = get_alerts()

    return render(request, "backoffice/supervision.html", {
        "page_title": "État du service",
        "services": services,
        "incidents": incidents,
        "alerts_count": len([a for a in alerts if not a.get("read")]),
    })


@require_post
@require_right("supervise_incidents")
def incident_create_view(request):
    name = request.POST.get("name", "").strip()
    service = request.POST.get("service", "API et réservations")
    severity = request.POST.get("severity", "Normale")
    detail = request.POST.get("detail", "").strip()

    if name:
        create_incident(name, service, severity, detail)

    return redirect("backoffice:supervision")


@require_post
@require_right("supervise_incidents")
def incident_action_view(request, incident_id, action):
    reviewer = get_admin_info(request)["name"]
    if action == "progress":
        update_incident_status(incident_id, "En cours", reviewer=reviewer)
    elif action == "resolve":
        update_incident_status(incident_id, "Résolu", reviewer=reviewer)

    return redirect("backoffice:supervision")


@require_right("supervise_incidents")
def alerts_view(request):
    alerts = get_alerts()
    return render(request, "backoffice/alerts.html", {
        "page_title": "Alertes",
        "alerts": alerts,
        "unread_count": len([a for a in alerts if not a.get("read")]),
    })


@require_post
@require_right("supervise_incidents")
def alert_read_view(request, alert_id):
    mark_alert_read(alert_id, is_read=True)
    return redirect("backoffice:alerts")


@require_post
@require_right("supervise_incidents")
def alerts_read_all_view(request):
    mark_all_alerts_read()
    return redirect("backoffice:alerts")
