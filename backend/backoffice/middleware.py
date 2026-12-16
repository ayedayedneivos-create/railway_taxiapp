"""Middleware de contrôle d'accès et de session sur le back-office web Koursa."""
from django.shortcuts import redirect

from persistence.repositories.admin_repo import get_admin_session

PREFIX = "/backoffice/"
PUBLIC_PATHS = ("/backoffice/login/", "/backoffice/logout/")
LOGIN_URL = "/backoffice/login/"


class BackofficeAuthMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        path = request.path
        if path.startswith(PREFIX) and not path.startswith(PUBLIC_PATHS):
            token = request.COOKIES.get("admin_token")
            session = get_admin_session(token) if token else None
            if session is None:
                return redirect(LOGIN_URL)
            request.admin_session = session
        return self.get_response(request)
