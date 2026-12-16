"""Vues du profil utilisateur courant, suppression de compte et notifications."""
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.permissions import AllowAny

from persistence.repositories.accounts_repo import (
    find_user_by_phone, find_user_by_id, create_passenger, update_user,
    request_account_deletion, execute_account_deletion, find_driver_profile,
)
from persistence.repositories.rides_repo import (
    find_active_ride_for_passenger, find_active_ride_for_driver,
)
from apps.accounts.serializers import serialize_user, serialize_driver_profile


class MeView(APIView):
    """GET/PATCH /api/v1/me"""

    def get(self, request):
        user = find_user_by_id(request.user.id)   # par identifiant : un compte Google n'a pas forcément de téléphone
        data = serialize_user(user)
        if request.user.role == "driver":
            profile = find_driver_profile(request.user.id)
            data["driver_profile"] = serialize_driver_profile(profile) if profile else None
        return Response(data)

    def patch(self, request):
        allowed = {}
        # Alias : le client envoie « display_name » ; le champ stocké est « first_name » (NVplan C-10).
        name_field = "first_name" if "first_name" in request.data else "display_name"
        if name_field in request.data and request.user.role == "passenger":
            fn = str(request.data[name_field]).strip()
            if not (1 <= len(fn) <= 50):
                return Response({"error": "VALIDATION_ERROR",
                                 "message": "Prénom : 1–50 caractères.", "detail": {}}, status=422)
            allowed["first_name"] = fn
        if not allowed:
            return Response({"error": "NOTHING_TO_UPDATE", "message": "Aucun champ modifiable.", "detail": {}}, status=400)
        update_user(request.user.id, allowed)
        return Response({"detail": "Profil mis à jour."})


class MeDeleteView(APIView):
    """DELETE /api/v1/me — DEC-001 : suppression différée si course active (passager ou chauffeur, EX-07)."""

    def delete(self, request):
        active = (
            find_active_ride_for_driver(request.user.id)
            if request.user.role == "driver"
            else find_active_ride_for_passenger(request.user.id)
        )
        if active:
            # Marquer la demande ; effacement après fin de course
            requested_at = request_account_deletion(request.user.id)
            if request.user.role == "driver":
                from persistence.mongodb import get_db
                from bson import ObjectId
                get_db().driver_profiles.update_one(
                    {"user_id": ObjectId(request.user.id)},
                    {"$set": {"enabled": False}},
                )
            return Response({
                "detail": "Suppression différée : une course est en cours. "
                          "Le compte sera supprimé à la fin de la course.",
                "deletion_requested_at": requested_at.isoformat(),
            }, status=202)

        # Pas de course active : suppression immédiate
        execute_account_deletion(request.user.id)
        return Response({"detail": "Compte supprimé."}, status=200)


class RegisterPassengerView(APIView):
    """
    POST /api/v1/me — Création du profil passager (F-003).
    Appelé après une première session réussie pour un numéro inconnu.
    """
    permission_classes = [AllowAny]
    authentication_classes = []

    def post(self, request):
        from domain.driver_application import normalize_phone
        raw_phone = request.data.get("phone")
        first_name = request.data.get("first_name")
        consents = request.data.get("consents") or {}

        if not raw_phone:
            return Response({"error": "MISSING_FIELD", "message": "phone requis.", "detail": {}}, status=400)
        if not isinstance(raw_phone, str):
            return Response({"error": "VALIDATION_ERROR", "message": "Numéro de téléphone invalide.", "detail": {}}, status=422)
        phone = normalize_phone(raw_phone)
        if not phone:
            return Response({"error": "VALIDATION_ERROR", "message": "Numéro tunisien invalide (+216 puis 8 chiffres).", "detail": {}}, status=422)
        first_name_clean = first_name.strip() if isinstance(first_name, str) else ""
        if not (1 <= len(first_name_clean) <= 50):
            return Response({"error": "VALIDATION_ERROR", "message": "Prénom : 1–50 caractères.", "detail": {}}, status=422)
        if not isinstance(consents, dict) or not consents.get("terms") or not consents.get("data"):
            return Response({"error": "CONSENTS_REQUIRED",
                             "message": "Consentements requis (terms + data).", "detail": {}}, status=422)

        if find_user_by_phone(phone):
            return Response({"error": "PHONE_ALREADY_EXISTS",
                             "message": "Ce numéro est déjà enregistré.", "detail": {}}, status=409)

        user = create_passenger(phone, first_name_clean, {
            "terms": True, "data": True, "ts": __import__("datetime").datetime.utcnow().isoformat()
        })
        return Response(serialize_user(user), status=201)


class MyNotificationsView(APIView):
    """GET /api/v1/me/notifications[?unread=1] — notifications de l'utilisateur connecté (ex. décision sur le dossier chauffeur)."""

    def get(self, request):
        from persistence.repositories.notifications_repo import list_user_notifications
        unread = request.query_params.get("unread") in ("1", "true")
        return Response({"notifications": list_user_notifications(request.user.id, unread_only=unread)})


class MyNotificationsReadView(APIView):
    """POST /api/v1/me/notifications/read  {"ids": [...]}  (sans ids : toutes)."""

    def post(self, request):
        from persistence.repositories.notifications_repo import mark_user_notifications_read
        ids = request.data.get("ids")
        n = mark_user_notifications_read(request.user.id, ids if isinstance(ids, list) else None)
        return Response({"marked": n})
