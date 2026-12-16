"""Routes du back-office web d'administration Koursa (ADM-001 à ADM-012)."""
from django.urls import path
from . import views

app_name = "backoffice"

urlpatterns = [
    # ADM-001 : Connexion & 2FA
    path("login/", views.login_view, name="login"),
    path("logout/", views.logout_view, name="logout"),

    # ADM-002 : Tableau de bord & KPIs
    path("", views.dashboard_view, name="dashboard"),

    # ADM-003 : Chauffeurs & Fiches
    path("drivers/", views.drivers_view, name="drivers"),
    path("drivers/<str:driver_id>/", views.driver_detail_view, name="driver_detail"),
    path("drivers/<str:driver_id>/action/", views.driver_action_view, name="driver_action"),
    path("drivers/<str:driver_id>/documents/<int:doc_id>/file/", views.driver_document_file_view, name="driver_document_file"),

    # ADM-004 : Vérification Documentaire (10 pièces)
    path("documents/", views.documents_view, name="documents"),
    path("documents/<str:driver_id>/<int:doc_id>/review/", views.document_review_view, name="document_review"),

    # ADM-005 : File d'attente des Dossiers
    path("queue/", views.queue_view, name="queue"),

    # ADM-006 : Passagers
    path("passengers/", views.passengers_view, name="passengers"),
    path("passengers/<str:passenger_id>/action/", views.passenger_action_view, name="passenger_action"),
    path("passengers/<str:passenger_id>/", views.passenger_detail_view, name="passenger_detail"),

    # ADM-007 : Courses & Trajets
    path("rides/", views.rides_view, name="rides"),
    path("rides/<str:ride_id>/", views.ride_detail_view, name="ride_detail"),
    path("scheduled-rides/<str:ride_id>/assign/", views.scheduled_ride_assign_view, name="scheduled_ride_assign"),
    path("export/rides.csv", views.export_rides_csv_view, name="export_rides_csv"),

    # ADM-008 & ADM-009 : Réclamations & Traitement Tickets
    path("tickets/", views.tickets_view, name="tickets"),
    path("tickets/<str:ticket_id>/", views.ticket_detail_view, name="ticket_detail"),
    path("tickets/<str:ticket_id>/reply/", views.ticket_reply_view, name="ticket_reply"),
    path("tickets/<str:ticket_id>/update/", views.ticket_update_view, name="ticket_update"),

    # ADM-010 : Supervision Technique & Incidents
    path("supervision/", views.supervision_view, name="supervision"),
    path("supervision/incidents/create/", views.incident_create_view, name="incident_create"),
    path("supervision/incidents/<str:incident_id>/<str:action>/", views.incident_action_view, name="incident_action"),

    # ADM-011 : Alertes & Échéances
    path("alerts/", views.alerts_view, name="alerts"),
    path("alerts/<str:alert_id>/read/", views.alert_read_view, name="alert_read"),
    path("alerts/read-all/", views.alerts_read_all_view, name="alerts_read_all"),

    # ADM-012 : Paramètres, RBAC & Journal d'Audit
    path("settings/", views.settings_view, name="settings"),
]
