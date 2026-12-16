"""Vues API de signalement d'incidents et de gestion des réclamations support."""
from rest_framework.views import APIView
from rest_framework.response import Response
from apps.accounts.permissions import IsPassengerOrDriver
from persistence.mongodb import get_db
from persistence.repositories.rides_repo import find_ride_by_id
from domain.invariants import REPORT_CONTENT_MAX_CHARS
from datetime import datetime, timezone


class ReportCreateView(APIView):
    """POST /api/v1/reports — signalement lié à une course."""
    permission_classes = [IsPassengerOrDriver]

    def post(self, request):
        ride_id = request.data.get("ride_id")
        content = (request.data.get("content") or "").strip()

        if not ride_id:
            return Response({"error": "MISSING_FIELD", "message": "ride_id requis.", "detail": {}}, status=400)
        if not content or len(content) > REPORT_CONTENT_MAX_CHARS:
            return Response({"error": "VALIDATION_ERROR",
                             "message": f"content : 1–{REPORT_CONTENT_MAX_CHARS} caractères.", "detail": {}}, status=422)

        ride = find_ride_by_id(ride_id)
        if not ride:
            return Response({"error": "RIDE_NOT_FOUND", "message": "Course introuvable.", "detail": {}}, status=404)

        # Vérifier que l'utilisateur est lié à cette course
        uid = request.user.id
        if str(ride.get("passenger_id")) != uid and str(ride.get("driver_id")) != uid:
            return Response({"error": "PERMISSION_DENIED",
                             "message": "Vous n'êtes pas lié à cette course.", "detail": {}}, status=403)

        from bson import ObjectId
        doc = {
            "ride_id":       ObjectId(ride_id),
            "reporter_id":   ObjectId(uid),
            "reporter_role": request.user.role,
            "content":       content,
            "status":        "NEW",
            "created_at":    datetime.now(timezone.utc),
        }
        result = get_db().reports.insert_one(doc)
        return Response({"id": str(result.inserted_id), "detail": "Signalement enregistré."}, status=201)


class ComplaintsListCreateView(APIView):
    """GET /api/v1/complaints — Liste des réclamations de l'utilisateur
       POST /api/v1/complaints — Création d'une réclamation (passager ou chauffeur)
    """
    permission_classes = [IsPassengerOrDriver]

    def get(self, request):
        from persistence.repositories.support_repo import get_user_tickets
        tickets = get_user_tickets(user_id=request.user.id)
        return Response({"tickets": tickets}, status=200)

    def post(self, request):
        from persistence.repositories.support_repo import create_ticket
        is_passenger = request.user.role == "passenger"
        author_name = getattr(request.user, "name", None) or ("Passager" if is_passenger else "Chauffeur")
        raw_description = request.data.get("description", "")
        if raw_description is None:
            raw_description = ""
        if not isinstance(raw_description, str):
            return Response({"error": "VALIDATION_ERROR", "message": "Description invalide.", "detail": {}}, status=422)
        description = raw_description.strip()
        raw_category = request.data.get("category", "Autre problème")
        if raw_category is None:
            raw_category = "Autre problème"
        if not isinstance(raw_category, str):
            return Response({"error": "VALIDATION_ERROR", "message": "Catégorie invalide.", "detail": {}}, status=422)
        category = raw_category.strip() or "Autre problème"
        ride = request.data.get("ride")

        if not description:
            return Response({"error": "MISSING_DESCRIPTION", "message": "Description requise."}, status=400)
        if len(description) > 2000:
            return Response({"error": "VALIDATION_ERROR", "message": "Description trop longue (2000 caractères maximum).", "detail": {}}, status=422)
        if len(category) > 80:
            return Response({"error": "VALIDATION_ERROR", "message": "Catégorie trop longue (80 caractères maximum).", "detail": {}}, status=422)
            
        ticket = create_ticket(
            author=author_name,
            role="Passager" if is_passenger else "Chauffeur",
            description=description,
            category=category,
            ride=ride,
            user_id=request.user.id
        )
        return Response(ticket, status=201)


class ComplaintDetailView(APIView):
    """GET /api/v1/complaints/<ticket_id> — Détail et messages d'un ticket"""
    permission_classes = [IsPassengerOrDriver]

    def get(self, request, ticket_id):
        from persistence.repositories.support_repo import get_ticket_by_id
        ticket = get_ticket_by_id(ticket_id)
        if not ticket:
            return Response({"error": "NOT_FOUND", "message": "Ticket introuvable."}, status=404)
        # Ownership (opusplan S5) : seul l'auteur du ticket peut le lire.
        if str(ticket.get("user_id")) != request.user.id:
            return Response({"error": "PERMISSION_DENIED", "message": "Accès refusé.", "detail": {}}, status=403)
        # Masquer les notes internes
        ticket["messages"] = [m for m in ticket.get("messages", []) if not m.get("internal", False)]
        return Response(ticket, status=200)


class ComplaintMessageAddView(APIView):
    """POST /api/v1/complaints/<ticket_id>/messages — Ajouter un message utilisateur"""
    permission_classes = [IsPassengerOrDriver]

    def post(self, request, ticket_id):
        from persistence.repositories.support_repo import add_ticket_message
        text = request.data.get("text", "").strip()
        author_name = getattr(request.user, "name", None) or (
            "Passager" if request.user.role == "passenger" else "Chauffeur"
        )
        if not text:
            return Response({"error": "MISSING_TEXT", "message": "Texte requis."}, status=400)
        # Ownership (opusplan S5) : on ne répond qu'à ses propres tickets.
        from persistence.repositories.support_repo import get_ticket_by_id
        ticket = get_ticket_by_id(ticket_id)
        if not ticket or str(ticket.get("user_id")) != request.user.id:
            return Response({"error": "PERMISSION_DENIED", "message": "Accès refusé.", "detail": {}}, status=403)
        ok, msg = add_ticket_message(ticket_id, author_name, text, internal=False)
        return Response({"success": ok, "message": msg}, status=200 if ok else 400)

