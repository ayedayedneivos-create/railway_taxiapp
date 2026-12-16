"""Routes d'authentification mobile (/api/v1/auth/*)."""
from config.url_helpers import api_path
from apps.accounts.views_auth import SessionView, GoogleSessionView, RefreshView, LogoutView

urlpatterns = [
    api_path("session", SessionView.as_view()),
    api_path("google", GoogleSessionView.as_view()),
    api_path("refresh", RefreshView.as_view()),
    api_path("logout", LogoutView.as_view()),
]
