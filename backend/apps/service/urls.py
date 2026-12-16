"""Routes d'état public du service (/api/v1/service/*)."""
from config.url_helpers import api_path
from apps.service.views import ServiceStatusView

urlpatterns = [
    api_path("status", ServiceStatusView.as_view()),
]
