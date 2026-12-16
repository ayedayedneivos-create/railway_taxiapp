"""Routes API REST d'administration (/api/v1/admin/*)."""
from config.url_helpers import api_path
from apps.admin_api import views

urlpatterns = [
    api_path("auth/login", views.AdminLoginView.as_view()),
    api_path("auth/verify-2fa", views.AdminVerify2FAView.as_view()),
    api_path("auth/logout", views.AdminLogoutView.as_view()),
    api_path("dashboard", views.AdminDashboardView.as_view()),
    api_path("drivers", views.AdminDriversListView.as_view()),
    api_path("drivers/<str:driver_id>", views.AdminDriverDetailView.as_view()),
    api_path("drivers/<str:driver_id>/<str:action>", views.AdminDriverActionView.as_view()),
    api_path("documents/<str:doc_id>/review", views.AdminDocumentReviewView.as_view()),
    api_path("complaints", views.AdminComplaintsView.as_view()),
    api_path("complaints/<str:ticket_id>", views.AdminComplaintsView.as_view()),
    api_path("complaints/<str:ticket_id>/messages", views.AdminComplaintMessagesView.as_view()),
    api_path("incidents", views.AdminIncidentsView.as_view()),
    api_path("incidents/<str:incident_id>/transitions", views.AdminIncidentTransitionView.as_view()),
    api_path("alerts", views.AdminAlertsView.as_view()),
    api_path("alerts/read-all", views.AdminAlertsView.as_view()),
    api_path("alerts/<str:alert_id>/read", views.AdminAlertReadView.as_view()),
    api_path("scheduled-rides", views.AdminScheduledRidesView.as_view()),
    api_path("scheduled-rides/<str:ride_id>/assign", views.AdminScheduledRideAssignView.as_view()),
    api_path("audit", views.AdminAuditView.as_view()),
]
