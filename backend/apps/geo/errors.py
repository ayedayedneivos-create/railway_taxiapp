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


class GeoTimeout(TaxiMException):
    http_status = 504
    error_code = "geo_timeout"


class GeoInvalidParams(TaxiMException):
    http_status = 400
    error_code = "invalid_coordinates"
