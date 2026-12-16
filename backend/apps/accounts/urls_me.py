"""Routes du compte courant et des appareils mobiles (/api/v1/me*, /api/v1/devices)."""
from config.url_helpers import api_path
from apps.accounts.views_me import MeView, MeDeleteView, MyNotificationsView, MyNotificationsReadView
from apps.accounts.views_auth import DevicesView

urlpatterns = [
    api_path("me", MeView.as_view()),
    api_path("me/delete", MeDeleteView.as_view()),
    api_path("me/notifications", MyNotificationsView.as_view()),
    api_path("me/notifications/read", MyNotificationsReadView.as_view()),
    api_path("devices", DevicesView.as_view()),
]
