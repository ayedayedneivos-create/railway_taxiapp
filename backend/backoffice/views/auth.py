"""Vues d'authentification et de 2FA TOTP du back-office Koursa (ADM-001)."""
from django.conf import settings
from django.shortcuts import redirect, render

from domain.services.rate_limit import client_ip, is_rate_limited, record_attempt, reset_attempts
from persistence.repositories.admin_repo import (
    create_admin_preauth,
    create_admin_session,
    get_admin_preauth_email,
    log_audit_event,
    revoke_admin_session,
)


def _open_admin_session(request, session):
    """Pose le cookie de session admin HttpOnly et redirige vers le tableau de bord."""
    resp = redirect("backoffice:dashboard")
    resp.set_cookie("admin_token", session["token"], httponly=True, samesite="Lax", secure=not settings.DEBUG)
    resp.delete_cookie("admin_preauth", path="/backoffice/login/")
    return resp


def login_view(request):
    import backoffice.views as pkg

    step = request.GET.get("step", "1")
    email = get_admin_preauth_email(request.COOKIES.get("admin_preauth")) or "" if step == "2" else ""
    error = None
    http_status = 200

    if request.method == "POST":
        action = request.POST.get("action")
        ip = client_ip(request)
        if action == "login":
            email_input = request.POST.get("email", "").strip()
            email_norm = email_input.lower()
            pass_input = request.POST.get("password", "").strip()
            if is_rate_limited("bo_login_ip", ip, 10, 300) or (
                email_norm and is_rate_limited("bo_login_email", email_norm, 5, 900)
            ):
                log_audit_event("Blocage rate-limit connexion Admin", email_norm or ip, f"ip={ip}", "Système")
                error = "Trop de tentatives de connexion. Réessayez plus tard."
                http_status = 429
            else:
                user, err = pkg.verify_admin_login(email_input, pass_input)
                if err:
                    record_attempt("bo_login_ip", ip, 300)
                    if email_norm:
                        record_attempt("bo_login_email", email_norm, 900)
                    error = err
                elif not getattr(settings, "ADMIN_2FA_ENABLED", True):
                    if email_norm:
                        reset_attempts("bo_login_email", email_norm)
                    return _open_admin_session(request, create_admin_session(user))
                else:
                    if email_norm:
                        reset_attempts("bo_login_email", email_norm)
                    pre_token = create_admin_preauth(user["email"])
                    resp = redirect("/backoffice/login/?step=2")
                    resp.set_cookie(
                        "admin_preauth",
                        pre_token,
                        httponly=True,
                        samesite="Lax",
                        secure=not settings.DEBUG,
                        path="/backoffice/login/",
                        max_age=300,
                    )
                    return resp
        elif action == "verify-2fa":
            pre_token = request.COOKIES.get("admin_preauth") or request.POST.get("pre_auth_token", "")
            email_input = get_admin_preauth_email(pre_token) or request.POST.get("email", "").strip()
            otp_input = request.POST.get("otp", "").strip()
            if is_rate_limited("bo_2fa_ip", ip, 10, 300):
                log_audit_event("Blocage rate-limit 2FA Admin", (email_input or ip).lower(), f"ip={ip}", "Système")
                error = "Trop de tentatives 2FA. Reconnectez-vous plus tard."
                step = "2"
                email = email_input
                http_status = 429
            else:
                session, err = pkg.verify_admin_2fa(
                    email_input,
                    otp_input,
                    pre_auth_token=pre_token,
                    require_preauth=True,
                )
                if err:
                    record_attempt("bo_2fa_ip", ip, 300)
                    error = err
                    step = "2"
                    email = email_input
                else:
                    reset_attempts("bo_2fa_ip", ip)
                    return _open_admin_session(request, session)

    return render(request, "backoffice/login.html", {
        "step": step,
        "email": email,
        "error": error,
        "two_factor": getattr(settings, "ADMIN_2FA_ENABLED", True),
        "no_shell": True,
        "page_title": "Connexion",
    }, status=http_status)


def logout_view(request):
    token = request.COOKIES.get("admin_token")
    if token:
        revoke_admin_session(token)
    if hasattr(request, "session"):
        request.session.flush()
    resp = redirect("backoffice:login")
    resp.delete_cookie("admin_token")
    resp.delete_cookie("admin_preauth", path="/backoffice/login/")
    resp.delete_cookie("admin_name")
    resp.delete_cookie("admin_email")
    resp.delete_cookie("admin_profile")
    return resp
