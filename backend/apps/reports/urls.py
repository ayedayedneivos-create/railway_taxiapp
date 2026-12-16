"""Routes de signalement d'incidents et de réclamations (/api/v1/reports/*)."""
from config.url_helpers import api_path
from apps.reports.views import (
    ReportCreateView,
    ComplaintsListCreateView,
    ComplaintDetailView,
    ComplaintMessageAddView,
)

urlpatterns = [
    api_path("", ReportCreateView.as_view()),
    api_path("complaints", ComplaintsListCreateView.as_view()),
    api_path("complaints/<str:ticket_id>", ComplaintDetailView.as_view()),
    api_path("complaints/<str:ticket_id>/messages", ComplaintMessageAddView.as_view()),
]
