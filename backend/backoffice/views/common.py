"""Utilitaires partagés du back-office Koursa : pagination, formatage, RBAC et accès base."""
import logging
import math
from datetime import datetime
from functools import wraps
from django.http import HttpResponseForbidden
from persistence.repositories.admin_repo import has_right

logger = logging.getLogger("backoffice.views")


def get_bo_db():
    """Retourne la base MongoDB via `backoffice.views.get_db` (compatible avec les mocks de tests)."""
    import backoffice.views as pkg
    return pkg.get_db()


def parse_page(request, default: int = 1) -> int:
    try:
        return max(1, int(request.GET.get("page", default)))
    except (TypeError, ValueError):
        return default


def pagination_ctx(page: int, page_size: int, total: int) -> dict:
    total_pages = max(1, math.ceil(total / page_size)) if page_size > 0 else 1
    current = min(max(1, page), total_pages)
    return {
        "page": current,
        "page_size": page_size,
        "total_pages": total_pages,
        "has_prev": current > 1,
        "has_next": current < total_pages,
        "prev_page": current - 1,
        "next_page": current + 1,
    }


def forbidden_for(request, right: str) -> bool:
    """Vrai si la session administrateur ne possède pas le droit RBAC requis."""
    session = getattr(request, "admin_session", None) or {}
    return not has_right(session.get("profile", ""), right)


def require_post(view_fn):
    """Refuse toute requête non-POST avec HTTP 403 (protection CSRF)."""
    @wraps(view_fn)
    def _wrapped(request, *args, **kwargs):
        if request.method != "POST":
            return HttpResponseForbidden("Méthode non autorisée.")
        return view_fn(request, *args, **kwargs)
    return _wrapped


def require_right(*rights: str):
    """Exige au moins un des droits RBAC listés, sinon renvoie HTTP 403."""
    def _decorator(view_fn):
        @wraps(view_fn)
        def _wrapped(request, *args, **kwargs):
            if not any(not forbidden_for(request, r) for r in rights):
                return HttpResponseForbidden("Droit insuffisant.")
            return view_fn(request, *args, **kwargs)
        return _wrapped
    return _decorator


def fmt_amount(millimes) -> str:
    if millimes is None:
        return "—"
    try:
        val = int(millimes) / 1000.0
        return f"{val:.3f}".replace(".", ",") + " DT"
    except (TypeError, ValueError) as exc:
        logger.debug("Montant non formatable (%r) : %s", millimes, exc)
        return str(millimes)


def fmt_date(dt) -> str:
    if not dt:
        return "—"
    if isinstance(dt, datetime):
        return dt.strftime("%d/%m/%Y %H:%M")
    return str(dt)


def get_admin_info(request) -> dict:
    """Identité de l'administrateur authentifié : issue exclusivement de la session MongoDB vérifiée."""
    admin_session = getattr(request, "admin_session", None)
    if isinstance(admin_session, dict) and admin_session.get("email"):
        return {
            "name": admin_session.get("name", "Admin"),
            "profile": admin_session.get("profile", "Support"),
            "email": admin_session.get("email", ""),
        }
    return {
        "name": "Admin",
        "profile": "Support",
        "email": "",
    }
