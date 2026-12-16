"""Vues API REST d'administration Koursa (authentification 2FA, dossiers, tickets, supervision, audit)."""
from rest_framework.exceptions import PermissionDenied
from rest_framework.views import APIView
from rest_framework.response import Response
from apps.admin_api.permissions import IsAdminSession, check_right
from domain.services.admin_service import decide_driver_action, get_dashboard_metrics
from domain.services.rate_limit import client_ip, is_rate_limited, record_attempt, reset_attempts
from persistence.repositories.admin_repo import (
    has_right,
    verify_admin_login,
    verify_admin_2fa,
    create_admin_preauth,
    revoke_admin_session,
    get_audit_events,
    log_audit_event
)
from persistence.repositories.compliance_repo import (
    get_all_drivers_compliance,
    check_driver_compliance,
    get_driver_documents,
    review_driver_document,
)
from persistence.repositories.support_repo import (
    get_all_tickets,
    get_ticket_by_id,
    add_ticket_message,
    update_ticket_status
)
from persistence.repositories.supervision_repo import (
    get_services_health,
    get_incidents,
    create_incident,
    update_incident_status,
    get_alerts,
    mark_alert_read,
    mark_all_alerts_read
)


class AdminLoginView(APIView):
    """POST /api/v1/admin/auth/login — Étape 1 : identifiants"""
    permission_classes = []
    def post(self, request):
        ip = client_ip(request)
        email = str(request.data.get("email") or "").strip().lower()
        password = request.data.get("password", "")
        if is_rate_limited("adm_login_ip", ip, 10, 300) or (email and is_rate_limited("adm_login_email", email, 5, 900)):
            log_audit_event("Blocage rate-limit connexion Admin", email or ip, f"ip={ip}", "Système")
            return Response(
                {"error": "RATE_LIMITED", "message": "Trop de tentatives de connexion. Réessayez plus tard."},
                status=429,
            )
        user, err = verify_admin_login(email, password)
        if err:
            record_attempt("adm_login_ip", ip, 300)
            if email:
                record_attempt("adm_login_email", email, 900)
            return Response({"error": "AUTH_FAILED", "message": err}, status=401)
        if email:
            reset_attempts("adm_login_email", email)
        pre_auth_token = create_admin_preauth(user["email"])
        return Response({
            "status": "2FA_REQUIRED",
            "message": "Identifiants valides. Saisissez le code 2FA.",
            "email": user["email"],
            "pre_auth_token": pre_auth_token,
        }, status=200)


class AdminVerify2FAView(APIView):
    """POST /api/v1/admin/auth/verify-2fa — Étape 2 : code 2FA nominatif"""
    permission_classes = []
    def post(self, request):
        ip = client_ip(request)
        email = str(request.data.get("email") or "").strip().lower()
        if is_rate_limited("adm_2fa_ip", ip, 10, 300):
            log_audit_event("Blocage rate-limit 2FA Admin", email or ip, f"ip={ip}", "Système")
            return Response(
                {"error": "RATE_LIMITED", "message": "Trop de tentatives 2FA. Réessayez plus tard."},
                status=429,
            )
        otp = request.data.get("otp", "")
        pre_auth_token = request.data.get("pre_auth_token", "")
        session, err = verify_admin_2fa(email, otp, pre_auth_token=pre_auth_token, require_preauth=True)
        if err:
            record_attempt("adm_2fa_ip", ip, 300)
            return Response({"error": "2FA_INVALID", "message": err}, status=401)
        reset_attempts("adm_2fa_ip", ip)
        return Response({
            "token": session["token"],
            "email": session["email"],
            "name": session["name"],
            "profile": session["profile"],
            "message": "Session administrateur établie."
        }, status=200)


class AdminLogoutView(APIView):
    """POST /api/v1/admin/auth/logout — Révocation de session"""
    permission_classes = []
    def post(self, request):
        token = request.headers.get("X-Admin-Token") or request.data.get("token")
        if token:
            revoke_admin_session(token)
        return Response({"detail": "Session révoquée avec succès."}, status=200)


class AdminDashboardView(APIView):
    """GET /api/v1/admin/dashboard — Indicateurs clés du pilote (service partagé ARC-08)"""
    permission_classes = [IsAdminSession]
    def get(self, request):
        profile = (getattr(request, "admin_session", None) or {}).get("profile", "")
        if not any(has_right(profile, r) for r in ("examine_docs", "suspend_accounts", "handle_complaints", "supervise_incidents", "view_sensitive")):
            raise PermissionDenied("Droit insuffisant pour cette action.")
        m = get_dashboard_metrics()
        return Response({
            "drivers_total": m["drivers_total"],
            "drivers_eligible": m["drivers_eligible"],
            "dossiers_pending": m["dossiers_pending"],
            "tickets_open": m["tickets_open"],
            "incidents_active": m["incidents_active"],
            "alerts_unread": m["alerts_unread"],
            "rides_total": m["rides_total"],
            "rides_completed": m["rides_completed"],
            "total_turnover_dt": m["total_turnover_dt"],
            "services_health": m["services_health"],
        }, status=200)


class AdminDriversListView(APIView):
    """GET /api/v1/admin/drivers — Liste des chauffeurs et conformité"""
    permission_classes = [IsAdminSession]
    def get(self, request):
        check_right(request, 'examine_docs')
        drivers = get_all_drivers_compliance()
        return Response({"drivers": drivers}, status=200)


class AdminDriverDetailView(APIView):
    """GET /api/v1/admin/drivers/<driver_id> — Fiche détaillée & pièces"""
    permission_classes = [IsAdminSession]
    def get(self, request, driver_id):
        check_right(request, 'examine_docs')
        dossier = get_driver_documents(driver_id)
        if not dossier:
            return Response({"error": "NOT_FOUND", "message": "Dossier chauffeur introuvable."}, status=404)
        comp = check_driver_compliance(driver_id)
        dossier["_id"] = str(dossier["_id"])
        dossier["compliance"] = comp
        return Response(dossier, status=200)


class AdminDriverActionView(APIView):
    """POST /api/v1/admin/drivers/<driver_id>/<action> — approve, suspend, reactivate, reject, more_info"""
    permission_classes = [IsAdminSession]
    def post(self, request, driver_id, action):
        check_right(request, 'suspend_accounts' if action in ('suspend', 'reactivate') else 'examine_docs')
        if action not in ("approve", "suspend", "reactivate", "reject", "more_info"):
            return Response({"error": "INVALID_ACTION", "message": f"Action {action} inconnue."}, status=400)
        reason = str(request.data.get("reason") or "").strip()
        reviewer = getattr(request, "admin_session", {}).get("name", "Admin")
        ok, msg = decide_driver_action(driver_id, action, reason=reason, reviewer=reviewer)
        status_code = 200 if ok else 422
        return Response({"success": ok, "message": msg}, status=status_code)


class AdminDocumentReviewView(APIView):
    """POST /api/v1/admin/documents/<doc_id>/review — Approbation ou refus motivé"""
    permission_classes = [IsAdminSession]
    def post(self, request, doc_id):
        check_right(request, 'examine_docs')
        raw_driver_id = request.data.get("driver_id", "")
        driver_id = str(raw_driver_id).strip() if isinstance(raw_driver_id, str) else ""
        decision = str(request.data.get("decision") or "").upper() # APPROUVE, REFUSE, REMPLACE
        reason = str(request.data.get("reason") or "").strip()
        reviewer = getattr(request, "admin_session", {}).get("name", "Admin")
        
        if not driver_id:
            return Response({"error": "MISSING_FIELD", "message": "driver_id est requis."}, status=400)
        
        ok, msg = review_driver_document(driver_id, doc_id, decision, reason=reason, reviewer=reviewer)
        status_code = 200 if ok else 422
        return Response({"success": ok, "message": msg}, status=status_code)


class AdminComplaintsView(APIView):
    """GET /api/v1/admin/complaints[/{id}] & PATCH /api/v1/admin/complaints/<id>"""
    permission_classes = [IsAdminSession]
    def get(self, request, ticket_id=None):
        check_right(request, 'handle_complaints')
        if ticket_id:
            ticket = get_ticket_by_id(ticket_id)
            if not ticket:
                return Response({"error": "NOT_FOUND", "message": "Ticket introuvable."}, status=404)
            return Response({"ticket": ticket}, status=200)
        status_filter = request.query_params.get("status")
        query = request.query_params.get("q")
        tickets = get_all_tickets(filter_status=status_filter, query=query)
        return Response({"tickets": tickets}, status=200)

    def patch(self, request, ticket_id=None):
        check_right(request, 'handle_complaints')
        if not ticket_id:
            return Response({"error": "MISSING_TICKET_ID", "message": "Identifiant ticket requis."}, status=400)
        status = request.data.get("status")
        priority = request.data.get("priority")
        owner = request.data.get("owner")
        reviewer = getattr(request, "admin_session", {}).get("name", "Admin")
        ok, msg = update_ticket_status(ticket_id, status=status, priority=priority, owner=owner, reviewer=reviewer)
        return Response({"success": ok, "message": msg}, status=200 if ok else 400)


class AdminComplaintMessagesView(APIView):
    """POST /api/v1/admin/complaints/<id>/messages — Réponse ou note interne"""
    permission_classes = [IsAdminSession]
    def post(self, request, ticket_id):
        check_right(request, 'handle_complaints')
        text = str(request.data.get("text") or "").strip()
        internal = bool(request.data.get("internal", False))
        author = getattr(request, "admin_session", {}).get("name", "Admin")
        if not text:
            return Response({"error": "MISSING_TEXT", "message": "Le texte du message est requis."}, status=400)
        ok, msg = add_ticket_message(ticket_id, author, text, internal=internal)
        return Response({"success": ok, "message": msg}, status=200 if ok else 400)


class AdminIncidentsView(APIView):
    """GET /api/v1/admin/incidents & POST /api/v1/admin/incidents"""
    permission_classes = [IsAdminSession]
    def get(self, request):
        check_right(request, 'supervise_incidents')
        items = get_incidents()
        health = get_services_health()
        return Response({"incidents": items, "services_health": health}, status=200)

    def post(self, request):
        check_right(request, 'supervise_incidents')
        name = request.data.get("name", "")
        service = request.data.get("service", "API et réservations")
        severity = request.data.get("severity", "Normale")
        detail = request.data.get("detail", "")
        if not name:
            return Response({"error": "MISSING_NAME", "message": "Nom de l'incident requis."}, status=400)
        doc = create_incident(name, service, severity, detail)
        doc["_id"] = str(doc["_id"])
        return Response(doc, status=201)


class AdminIncidentTransitionView(APIView):
    """POST /api/v1/admin/incidents/<id>/transitions"""
    permission_classes = [IsAdminSession]
    def post(self, request, incident_id):
        check_right(request, 'supervise_incidents')
        new_status = request.data.get("status", "") # En cours, Résolu
        reviewer = getattr(request, "admin_session", {}).get("name", "Admin")
        ok, msg = update_incident_status(incident_id, new_status, reviewer=reviewer)
        return Response({"success": ok, "message": msg}, status=200 if ok else 400)


class AdminAlertsView(APIView):
    """GET /api/v1/admin/alerts & POST /api/v1/admin/alerts/read-all"""
    permission_classes = [IsAdminSession]
    def get(self, request):
        check_right(request, 'supervise_incidents')
        unread_only = request.query_params.get("unread", "").lower() == "true"
        alerts = get_alerts(unread_only=unread_only)
        return Response({"alerts": alerts}, status=200)

    def post(self, request):
        check_right(request, 'supervise_incidents')
        mark_all_alerts_read()
        return Response({"detail": "Toutes les alertes sont marquées comme lues."}, status=200)


class AdminAlertReadView(APIView):
    """POST /api/v1/admin/alerts/<id>/read"""
    permission_classes = [IsAdminSession]
    def post(self, request, alert_id):
        check_right(request, 'supervise_incidents')
        is_read = request.data.get("read", True)
        mark_alert_read(alert_id, is_read=is_read)
        return Response({"detail": "Statut de lecture mis à jour."}, status=200)


class AdminAuditView(APIView):
    """GET /api/v1/admin/audit — Journal des actions d'exploitation"""
    permission_classes = [IsAdminSession]
    def get(self, request):
        check_right(request, 'view_sensitive')
        try:
            limit = max(1, min(int(request.query_params.get("limit", 50)), 200))
        except (TypeError, ValueError):
            return Response({"error": "VALIDATION_ERROR", "message": "limit entier attendu."}, status=422)
        events = get_audit_events(limit=limit)
        return Response({"audit": events}, status=200)


class AdminScheduledRidesView(APIView):
    """GET /api/v1/admin/scheduled-rides — Liste des réservations programmées (ou en attente d'intervention)."""
    permission_classes = [IsAdminSession]

    def get(self, request):
        check_right(request, 'supervise_incidents')
        from domain.services.dispatch_service import run_cycle_if_due
        from persistence.repositories.scheduled_rides_repo import list_admin_scheduled_rides
        from domain.services.scheduled_ride_service import serialize_scheduled_ride
        run_cycle_if_due()
        needs_admin = request.query_params.get("needs_admin", "").lower() == "true"
        status_filter = request.query_params.get("status") or None
        rides = list_admin_scheduled_rides(needs_admin_only=needs_admin, status_filter=status_filter)
        return Response(
            {"scheduled_rides": [serialize_scheduled_ride(r, viewer_role="admin") for r in rides]},
            status=200,
        )


class AdminScheduledRideAssignView(APIView):
    """POST /api/v1/admin/scheduled-rides/<ride_id>/assign — Affectation manuelle d'un chauffeur."""
    permission_classes = [IsAdminSession]

    def post(self, request, ride_id):
        check_right(request, 'supervise_incidents')
        from domain.services.scheduled_ride_service import admin_assign_scheduled_ride, serialize_scheduled_ride
        driver_id = request.data.get("driver_id")
        if not driver_id:
            return Response({"error": "MISSING_DRIVER", "message": "driver_id requis.", "detail": {}}, status=400)
        ride = admin_assign_scheduled_ride(ride_id, str(driver_id))
        log_audit_event("scheduled_ride_assign", getattr(request, "admin_session", {}).get("email", "admin"),
                        f"Réservation {ride_id} affectée à {driver_id}")
        return Response(serialize_scheduled_ride(ride, viewer_role="admin"), status=200)
