"""Routes chauffeur : disponibilité, GPS, état consolidé et dossier KYC (/api/v1/driver/*)."""
from config.url_helpers import api_path
from apps.drivers.views import (
    DriverStatusView,
    DriverLocationView,
    DriverStateView,
    DriverProfileView,
    DriverDossierView,
    DriverDocumentsView,
    DriverComplianceView,
    DriverApplicationView,
    DriverApplicationDocumentView,
    DriverApplicationDocumentFileView,
    DriverApplicationSubmitView,
)

urlpatterns = [
    api_path("status", DriverStatusView.as_view()),
    api_path("location", DriverLocationView.as_view()),
    api_path("state", DriverStateView.as_view()),
    api_path("profile", DriverProfileView.as_view()),
    api_path("dossier", DriverDossierView.as_view()),
    api_path("documents", DriverDocumentsView.as_view()),
    api_path("compliance", DriverComplianceView.as_view()),
    api_path("application", DriverApplicationView.as_view()),
    api_path("application/documents", DriverApplicationDocumentView.as_view()),
    api_path("application/documents/<int:doc_id>/file", DriverApplicationDocumentFileView.as_view()),
    api_path("application/submit", DriverApplicationSubmitView.as_view()),
]
