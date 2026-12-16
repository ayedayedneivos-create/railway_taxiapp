"""Vue de consultation du résultat d'une commande idempotente par son identifiant."""
from bson import ObjectId
from rest_framework.views import APIView
from rest_framework.response import Response
from apps.accounts.permissions import IsAuthenticated
from persistence.mongodb import get_db


class CommandResultView(APIView):
    """GET /api/v1/commands/{command_id} — résultat d'une commande, réservé à son auteur."""
    permission_classes = [IsAuthenticated]

    def get(self, request, command_id):
        doc = get_db().commands.find_one({
            "command_id": command_id,
            "actor_id": ObjectId(request.user.id),
        })
        if not doc:
            return Response({"error": "COMMAND_NOT_FOUND",
                             "message": "Commande introuvable ou accès refusé.", "detail": {}}, status=404)
        return Response({
            "command_id":    doc["command_id"],
            "action":        doc.get("action"),
            "result_status": doc.get("result_status"),
            "result_body":   doc.get("result_body"),
            "created_at":    doc["created_at"].isoformat() + "Z",
        })
