"""Gestionnaire d'exceptions DRF traduisant les erreurs métier Koursa en réponses JSON."""
import logging
from rest_framework.views import exception_handler
from rest_framework.response import Response
from domain.exceptions import TaxiMException

logger = logging.getLogger(__name__)


def taxim_exception_handler(exc, context):
    # Exceptions métier TaxiM
    if isinstance(exc, TaxiMException):
        logger.info("TaxiMException [%s]: %s", exc.error_code, exc.message)
        return Response(
            {"error": exc.error_code, "message": exc.message, "detail": exc.detail},
            status=exc.http_status,
        )

    # DRF exceptions standards
    response = exception_handler(exc, context)
    if response is not None:
        return response

    # Erreurs inattendues
    logger.exception("Erreur interne non gérée", exc_info=exc)
    return Response(
        {"error": "INTERNAL_ERROR", "message": "Erreur interne.", "detail": {}},
        status=500,
    )
