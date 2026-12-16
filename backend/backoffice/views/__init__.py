"""Façade du package de vues du back-office Koursa (ADM-001 à ADM-012)."""
from persistence.mongodb import get_db
from persistence.repositories.admin_repo import verify_admin_2fa, verify_admin_login

from backoffice.views.auth import login_view, logout_view
from backoffice.views.common import forbidden_for as _forbidden_for
from backoffice.views.dashboard import dashboard_view
from backoffice.views.drivers import (
    document_review_view,
    documents_view,
    driver_action_view,
    driver_detail_view,
    driver_document_file_view,
    drivers_view,
    queue_view,
)
from backoffice.views.passengers import (
    passenger_action_view,
    passenger_detail_view,
    passengers_view,
)
from backoffice.views.rides import (
    export_rides_csv_view,
    ride_detail_view,
    rides_view,
    scheduled_ride_assign_view,
)
from backoffice.views.settings_views import settings_view
from backoffice.views.supervision import (
    alert_read_view,
    alerts_read_all_view,
    alerts_view,
    incident_action_view,
    incident_create_view,
    supervision_view,
)
from backoffice.views.tickets import (
    ticket_detail_view,
    ticket_reply_view,
    ticket_update_view,
    tickets_view,
)

__all__ = [
    "get_db",
    "verify_admin_login",
    "verify_admin_2fa",
    "_forbidden_for",
    "login_view",
    "logout_view",
    "dashboard_view",
    "drivers_view",
    "driver_detail_view",
    "driver_document_file_view",
    "driver_action_view",
    "documents_view",
    "document_review_view",
    "queue_view",
    "passengers_view",
    "passenger_detail_view",
    "passenger_action_view",
    "rides_view",
    "scheduled_ride_assign_view",
    "ride_detail_view",
    "export_rides_csv_view",
    "tickets_view",
    "ticket_detail_view",
    "ticket_reply_view",
    "ticket_update_view",
    "supervision_view",
    "incident_create_view",
    "incident_action_view",
    "alerts_view",
    "alert_read_view",
    "alerts_read_all_view",
    "settings_view",
]
