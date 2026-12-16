"""
Vues offres — Projet TaxiM (ARC-11 : contrôleurs légers déléguant à `offer_service`).

- GET  /offers/active        : offre EN_ATTENTE du chauffeur (aucune création à la volée).
- POST /offers/{id}/accept   : acceptation transactionnelle + attribution course (idempotente par command_id).
- POST /offers/{id}/refuse   : refus + libération chauffeur + répartition au suivant.
"""
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.permissions import IsApprovedDriver as IsDriver
from apps.rides.serializers import serialize_offer
from domain.services.idempotency import run_idempotent
from domain.services.offer_service import (
    accept_offer,
    get_active_offer_for_driver,
    refuse_offer,
)
from persistence.mongodb import get_db as _orig_get_db


def get_db():
    return _orig_get_db()


class OffersActiveView(APIView):
    """GET /api/v1/offers/active"""
    permission_classes = [IsDriver]

    def get(self, request):
        offer = get_active_offer_for_driver(request.user.id, db=get_db())
        if not offer:
            return Response({"detail": "Aucune offre en cours."}, status=404)
        return Response(serialize_offer(offer))


class OfferAcceptView(APIView):
    """POST /api/v1/offers/{id}/accept"""
    permission_classes = [IsDriver]

    def post(self, request, offer_id):
        def _accept():
            return accept_offer(offer_id, request.user.id, db=get_db()), 200

        body, status = run_idempotent(request.user.id, request.data.get("command_id"), "offer.accept", _accept)
        return Response(body, status=status)


class OfferRefuseView(APIView):
    """POST /api/v1/offers/{id}/refuse"""
    permission_classes = [IsDriver]

    def post(self, request, offer_id):
        def _refuse():
            return refuse_offer(offer_id, request.user.id, db=get_db()), 200

        body, status = run_idempotent(request.user.id, request.data.get("command_id"), "offer.refuse", _refuse)
        return Response(body, status=status)
