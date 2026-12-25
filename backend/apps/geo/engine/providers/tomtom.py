"""Connecteur TomTom Search API (Fuzzy Search) — appels serveur uniquement.

- Clé : settings.TOMTOM_API_KEY (.env). Absente → source désactivée proprement ; refusée (401/403) → GeoProviderDenied (le disjoncteur
  l'écarte ; aucune nouvelle tentative sur une erreur définitive). 429 → GeoQuotaExceeded. 5xx → une seule nouvelle tentative.
- La clé voyage dans la requête TomTom (paramètre `key`) : elle n'est JAMAIS journalisée (on ne consigne ni l'URL ni le message d'erreur).
- Conditions TomTom : aucune donnée n'est conservée en base ; seul un cache mémoire de courte durée est utilisé (config.cache_ttl.tomtom).
- La position GPS contextualise la recherche (biais, rayon) sans la restreindre.
"""
import logging
import random
import time

import requests
from requests.adapters import HTTPAdapter
from django.conf import settings

from apps.geo.engine.config import cfg, provider_flag, region_codes
from apps.geo.engine.models import Candidate, SearchQuery, valid_coords
from apps.geo.engine.providers.base import Provider
from apps.geo.errors import (
    GeoInvalidResponse,
    GeoNotConfigured,
    GeoProviderDenied,
    GeoProviderUnavailable,
    GeoQuotaExceeded,
    GeoTimeout,
)
from apps.geo.services.google_http import GeoBadRequest

logger = logging.getLogger(__name__)
LANGS = {"fr": "fr-FR", "ar": "ar"}

# Pool HTTP keep-alive TomTom (réutilise la session TLS entre recherches, sans casser les tests qui substituent `requests.get`).
_ORIG_GET = requests.get
_SESSION = requests.Session()
_ADAPTER = HTTPAdapter(pool_connections=6, pool_maxsize=12)
_SESSION.mount("https://", _ADAPTER)
_SESSION.mount("http://", _ADAPTER)


class TomTomProvider(Provider):
    name = "tomtom"
    cacheable = True

    def enabled(self):
        if not provider_flag("tomtom"):
            return False, "disabled"
        if not getattr(settings, "TOMTOM_API_KEY", ""):
            return False, "no_key"
        return True, None

    def _idx_set(self, q: SearchQuery) -> str:
        it = q.intent
        q_type = getattr(it, "query_type", "ambiguous")
        if getattr(it, "category", None) or getattr(it, "brands", None):
            return "POI"
        if q_type in ("business", "poi"):
            return "POI,Geo,Addr"
        if getattr(it, "street", False) or q_type in ("street", "address"):
            return "Str,Xstr,Addr,PAD,POI"
        return "POI,Geo,Addr,Str,PAD,Xstr"

    def _request(self, q: SearchQuery, timeout: float, endpoint: str = "search") -> dict:
        key = getattr(settings, "TOMTOM_API_KEY", "")
        if not key:
            raise GeoNotConfigured("Clé TomTom absente.")
        params = {
            "key": key, "limit": 15, "language": LANGS.get(q.lang, "fr-FR"),
            "typeahead": "true",
        }
        if endpoint == "search":
            params["idxSet"] = self._idx_set(q)
        explicit_country = getattr(q.intent, "explicit_country", None)
        if q.country == "*":
            pass
        elif q.country:
            params["countrySet"] = q.country.upper()
        elif explicit_country:
            params["countrySet"] = explicit_country.upper()
        elif region_codes() and (not q.has_position or (30.0 <= q.lat <= 37.8 and 7.3 <= q.lon <= 11.8)):
            params["countrySet"] = ",".join(region_codes())
        if q.has_position:
            # lat/lon SANS radius : biais de proximité TomTom (favorise la zone locale sans bloquer les destinations lointaines)
            params.update(lat=f"{q.lat:.6f}", lon=f"{q.lon:.6f}")
        query_text = q.provider_text or q.text
        url = f"{settings.TOMTOM_BASE_URL}/search/2/{endpoint}/{requests.utils.quote(query_text, safe='')}.json"
        http_get = _SESSION.get if requests.get is _ORIG_GET else requests.get
        deadline = time.monotonic() + timeout
        for attempt in (1, 2):
            remaining = deadline - time.monotonic()
            if remaining <= 0.5:
                raise GeoTimeout("TomTom n'a pas répondu à temps.")
            try:
                # Délai de connexion proportionnel au délai total : évite l'échec d'une poignée de main TLS initiale lente.
                resp = http_get(url, params=params, timeout=(min(remaining * 0.75, 7.0), remaining))
            except requests.Timeout:
                raise GeoTimeout("TomTom n'a pas répondu à temps.")
            except requests.RequestException:
                logger.warning("tomtom: erreur réseau (détails masqués)")
                raise GeoProviderUnavailable("Service TomTom temporairement indisponible.")
            if resp.status_code >= 500 and attempt == 1 and deadline - time.monotonic() > 2.0:
                time.sleep(0.2 + random.uniform(0.0, 0.15))
                continue
            break
        if resp.status_code == 200:
            try:
                data = resp.json()
            except ValueError:
                raise GeoInvalidResponse("Réponse TomTom illisible.")
            if not isinstance(data, dict):
                raise GeoInvalidResponse("Structure de réponse TomTom invalide.")
            return data
        tracking = resp.headers.get("Tracking-ID", "")
        logger.warning("tomtom: HTTP %s (Tracking-ID %s)", resp.status_code, tracking)
        if resp.status_code == 429:
            raise GeoQuotaExceeded("Quota TomTom dépassé.")
        if resp.status_code in (401, 403):
            raise GeoProviderDenied("Requête refusée par TomTom (clé invalide ou non autorisée).")
        if resp.status_code == 400:
            raise GeoBadRequest("Requête TomTom invalide.")
        if resp.status_code == 404 or resp.status_code >= 500:
            raise GeoProviderUnavailable(f"Service TomTom temporairement indisponible (HTTP {resp.status_code}).")
        raise GeoProviderUnavailable("Erreur du service TomTom.")

    def search(self, q: SearchQuery):
        timeout = cfg()["timeouts"]["tomtom"]
        t0 = time.monotonic()
        data = self._request(q, timeout, endpoint="search")
        results = parse_results(data.get("results") or [])
        # Si fuzzy search ne retourne rien pour une recherche d'établissement/entreprise, tenter poiSearch dans le budget restant.
        remaining = timeout - (time.monotonic() - t0)
        q_type = getattr(q.intent, "query_type", "ambiguous")
        if not results and remaining >= 1.8 and bool(q.intent.core_tokens) and q_type in ("business", "poi", "landmark"):
            try:
                poi_data = self._request(q, remaining, endpoint="poiSearch")
                results = parse_results(poi_data.get("results") or [])
            except Exception:
                pass
        return results

    def _request_nearby(self, lat: float, lon: float, radius_m: float, *, limit: int, lang: str, timeout: float) -> dict:
        key = getattr(settings, "TOMTOM_API_KEY", "")
        if not key:
            raise GeoNotConfigured("Clé TomTom absente.")
        params = {
            "key": key,
            "lat": f"{float(lat):.6f}",
            "lon": f"{float(lon):.6f}",
            "radius": int(max(50, min(50_000, round(radius_m)))),
            "limit": max(1, min(30, int(limit or 15))),
            "language": LANGS.get(lang, "fr-FR"),
        }
        url = f"{settings.TOMTOM_BASE_URL}/search/2/nearbySearch/.json"
        http_get = _SESSION.get if requests.get is _ORIG_GET else requests.get
        deadline = time.monotonic() + timeout
        for attempt in (1, 2):
            remaining = deadline - time.monotonic()
            if remaining <= 0.5:
                raise GeoTimeout("TomTom n'a pas répondu à temps.")
            try:
                resp = http_get(url, params=params, timeout=(min(remaining * 0.75, 5.0), remaining))
            except requests.Timeout:
                raise GeoTimeout("TomTom n'a pas répondu à temps.")
            except requests.RequestException:
                logger.warning("tomtom nearby: erreur réseau (détails masqués)")
                raise GeoProviderUnavailable("Service TomTom temporairement indisponible.")
            if resp.status_code >= 500 and attempt == 1 and deadline - time.monotonic() > 1.5:
                time.sleep(0.2 + random.uniform(0.0, 0.15))
                continue
            break
        if resp.status_code == 200:
            try:
                data = resp.json()
            except ValueError:
                raise GeoInvalidResponse("Réponse TomTom illisible.")
            if not isinstance(data, dict):
                raise GeoInvalidResponse("Structure de réponse TomTom invalide.")
            return data
        tracking = resp.headers.get("Tracking-ID", "")
        logger.warning("tomtom nearby: HTTP %s (Tracking-ID %s)", resp.status_code, tracking)
        if resp.status_code == 429:
            raise GeoQuotaExceeded("Quota TomTom dépassé.")
        if resp.status_code in (401, 403):
            raise GeoProviderDenied("Requête refusée par TomTom (clé invalide ou non autorisée).")
        if resp.status_code == 400:
            raise GeoBadRequest("Requête TomTom invalide.")
        if resp.status_code == 404 or resp.status_code >= 500:
            raise GeoProviderUnavailable(f"Service TomTom temporairement indisponible (HTTP {resp.status_code}).")
        raise GeoProviderUnavailable("Erreur du service TomTom.")

    def nearby(self, lat: float, lon: float, radius_m: float, *, limit: int = 15, lang: str = "fr"):
        timeout = cfg()["timeouts"]["tomtom"]
        data = self._request_nearby(lat, lon, radius_m, limit=limit, lang=lang, timeout=timeout)
        return parse_results(data.get("results") or [])


def parse_results(results) -> list:
    out = []
    for r in results:
        pos = r.get("position") or {}
        addr = r.get("address") or {}
        poi = r.get("poi") or {}
        kind = r.get("type")
        if kind == "POI":
            name = poi.get("name")
            category = (poi.get("categories") or [None])[0]
        elif kind == "Street":
            name, category = addr.get("streetName") or addr.get("freeformAddress"), "street"
        elif kind == "Geography":
            name, category = addr.get("municipality") or addr.get("freeformAddress"), "area"
        else:
            name, category = addr.get("freeformAddress"), "address"
        if not name or not r.get("id") or not valid_coords(pos.get("lat"), pos.get("lon")):
            continue
        secondary = addr.get("freeformAddress")
        if secondary == name:
            secondary = ", ".join(x for x in (addr.get("municipality"), addr.get("country")) if x and x != name) or None
        aliases = [b["name"] for b in (poi.get("brands") or []) if b.get("name") and b["name"] != name]
        score = float(r.get("score") or 0)
        out.append(Candidate(
            provider="tomtom", source_id=r["id"], name=name, lat=pos["lat"], lon=pos["lon"], secondary=secondary,
            city=addr.get("municipality"), region=addr.get("countrySubdivision"), country=addr.get("countryCode"),
            category=category, aliases=aliases, distance_m=r.get("dist"), confidence=min(1.0, 0.55 + 0.35 * min(score, 1.0)),
            rank_prior=max(0.3, 1.0 - 0.07 * len(out)), attribution=None))
    return out
