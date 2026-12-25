"""Erreurs de l'intégration Google (format uniforme du projet : error / message / detail)."""
from domain.exceptions import TaxiMException


class GeoNotConfigured(TaxiMException):
    http_status = 503
    error_code = "geo_not_configured"


class GeoQuotaExceeded(TaxiMException):
    http_status = 503
    error_code = "geo_quota_exceeded"


class GeoProviderDenied(TaxiMException):
    http_status = 502
    error_code = "geo_provider_denied"


class GeoProviderUnavailable(GeoProviderDenied):
    """Panne temporaire fournisseur (HTTP 5xx, réseau, DNS) : distincte d'un refus d'authentification 401/403."""
    http_status = 503
    error_code = "geo_provider_unavailable"


class GeoInvalidResponse(GeoProviderDenied):
    """Réponse fournisseur malformée (JSON invalide ou structure inattendue)."""
    http_status = 502
    error_code = "geo_invalid_response"


class GeoTimeout(TaxiMException):
    http_status = 504
    error_code = "geo_timeout"


class GeoInvalidParams(TaxiMException):
    http_status = 400
    error_code = "invalid_coordinates"
