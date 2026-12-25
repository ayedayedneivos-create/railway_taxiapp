"""Client HTTP commun Places (New) / Routes : clé dans l'EN-TÊTE (jamais dans l'URL), délais, 1 nouvelle tentative,
traduction des erreurs Google, journaux sans clé."""
import logging
import random
import time
import requests
from requests.adapters import HTTPAdapter
from django.conf import settings
from apps.geo.errors import (
    GeoInvalidResponse,
    GeoNotConfigured,
    GeoProviderDenied,
    GeoProviderUnavailable,
    GeoQuotaExceeded,
    GeoTimeout,
)
from domain.exceptions import TaxiMException

logger = logging.getLogger(__name__)

# Pool HTTP keep-alive : réutilise la connexion TLS vers Google Places/Routes (divise par ~50 la latence des recherches suivantes)
# tout en restant 100 % compatible avec les tests qui substituent `requests.request`.
_ORIG_REQUEST = requests.request
_SESSION = requests.Session()
_ADAPTER = HTTPAdapter(pool_connections=6, pool_maxsize=12)
_SESSION.mount("https://", _ADAPTER)
_SESSION.mount("http://", _ADAPTER)


class GeoBadRequest(TaxiMException):
    http_status = 400
    error_code = "invalid_geo_request"


def _safe(text, key):
    return (text or "")[:160].replace(key, "***") if key else (text or "")[:160]


def call_google(method: str, url: str, *, field_mask: str, json_body=None, params=None, attempts: int = 2, timeout=None) -> dict:
    key = settings.GOOGLE_MAPS_SERVER_KEY
    if not key:
        raise GeoNotConfigured("Clé Google serveur non configurée.")
    headers = {"X-Goog-Api-Key": key, "X-Goog-FieldMask": field_mask, "Content-Type": "application/json"}
    timeout = timeout or (settings.GEO_CONNECT_TIMEOUT_S, settings.GEO_READ_TIMEOUT_S)
    resp = None
    http_call = _SESSION.request if requests.request is _ORIG_REQUEST else requests.request
    # Par défaut une seule nouvelle tentative ; les recherches interactives du Maps Engine passent attempts=1 (le délai global prime).
    for attempt in range(1, max(1, attempts) + 1):
        try:
            resp = http_call(method, url, headers=headers, json=json_body, params=params, timeout=timeout)
            if resp.status_code >= 500 and attempt < attempts:
                time.sleep(0.25 * attempt + random.uniform(0.0, 0.15))
                continue
            break
        except requests.Timeout:
            if attempt >= attempts:
                raise GeoTimeout("Google n'a pas répondu à temps.")
            time.sleep(0.25 * attempt + random.uniform(0.0, 0.15))
        except requests.RequestException:
            logger.warning("google_http: erreur réseau (détails masqués)")
            if attempt >= attempts:
                raise GeoProviderUnavailable("Service Google temporairement indisponible.")
            time.sleep(0.25 * attempt + random.uniform(0.0, 0.15))
    if resp.status_code == 200:
        try:
            data = resp.json()
        except ValueError:
            raise GeoInvalidResponse("Réponse Google illisible.")
        if not isinstance(data, dict):
            raise GeoInvalidResponse("Structure de réponse Google invalide.")
        return data
    try:
        raw_err = resp.json()
        err = raw_err.get("error", {}) if isinstance(raw_err, dict) else {}
    except ValueError:
        err = {}
    status, message = err.get("status", ""), _safe(err.get("message", ""), key)
    logger.warning("google_http: HTTP %s %s — %s", resp.status_code, status, message)
    if resp.status_code == 429 or status == "RESOURCE_EXHAUSTED":
        raise GeoQuotaExceeded("Quota Google dépassé.")
    if resp.status_code in (401, 403) or status in ("PERMISSION_DENIED", "UNAUTHENTICATED"):
        raise GeoProviderDenied("Requête refusée par Google (clé, API ou facturation non autorisée).")
    if resp.status_code == 400:
        raise GeoBadRequest("Requête invalide.")
    if resp.status_code == 404 or resp.status_code >= 500:
        raise GeoProviderUnavailable(f"Service Google temporairement indisponible (HTTP {resp.status_code}).")
    raise GeoProviderUnavailable("Erreur du service Google.")
