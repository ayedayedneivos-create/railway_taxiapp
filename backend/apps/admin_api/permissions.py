"""Permission DRF contrôlant la session et les droits RBAC sur l'API d'administration."""
from rest_framework.permissions import BasePermission

from persistence.repositories.admin_repo import get_admin_session


class IsAdminSession(BasePermission):
    message = "Session administrateur requise."

    def has_permission(self, request, view):
        token = request.headers.get("X-Admin-Token")
        if not token:
            return False
        session = get_admin_session(token)
        if session is None:
            return False
        request.admin_session = session
        return True


def check_right(request, right):
    """Lève 403 si le profil de la session admin ne possède pas le droit demandé (NVplan A6)."""
    from rest_framework.exceptions import PermissionDenied
    from persistence.repositories.admin_repo import has_right

    session = getattr(request, "admin_session", None) or {}
    if not has_right(session.get("profile", ""), right):
        raise PermissionDenied("Droit insuffisant pour cette action.")
