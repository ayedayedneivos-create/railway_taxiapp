"""Connecteur OpenStreetMap via Overpass API (recherche ciblée par nom autour de la position) + client Overpass partagé avec la découverte.

- Aucune dépendance exclusive à un serveur public : `settings.OVERPASS_URLS` est essayé dans l'ordre (serveur privé possible).
- Requêtes ciblées : nom (variantes de graphie via classes d'accents) dans un rayon autour de la position GPS, sorties limitées. Sans position,
  la source est ignorée (pas de requête mondiale) : la recherche lointaine est couverte par la base interne, Google et TomTom.
- Politique d'usage : espacement des appels (apps.geo.services.ratelimit), délais, User-Agent identifiable, cache long (OSM autorise la conservation).
- Licence : ODbL. Chaque résultat porte l'attribution « © OpenStreetMap contributors ».
"""
import logging
import math
import re
import time

import requests
from requests.adapters import HTTPAdapter
from django.conf import settings

from apps.geo.engine import lexicon as L
from apps.geo.engine import text as T
from apps.geo.engine.config import cfg, provider_flag
from apps.geo.engine.health import ProviderSkipped
from apps.geo.engine.models import Candidate, SearchQuery, valid_coords
from apps.geo.engine.providers.base import Provider
from apps.geo.errors import GeoProviderDenied, GeoQuotaExceeded, GeoTimeout
from apps.geo.services import ratelimit

logger = logging.getLogger(__name__)
_ORIG_POST = requests.post
_SESSION = requests.Session()
_ADAPTER = HTTPAdapter(pool_connections=4, pool_maxsize=8)
_SESSION.mount("https://", _ADAPTER)
_SESSION.mount("http://", _ADAPTER)
ATTRIBUTION = "© OpenStreetMap contributors (ODbL)"
SEARCH_RADIUS_M = 15_000
OVERPASS_MIN_INTERVAL_S = 1.0
_CATEGORY_KEYS = ("amenity", "shop", "tourism", "leisure", "office", "healthcare", "public_transport", "railway", "aeroway",
                  "junction", "place", "man_made", "craft", "highway", "building")
_ACCENTS = {"a": "aàâäá", "e": "eéèêë", "i": "iîïí", "o": "oôöó", "u": "uùûüú", "c": "cç", "n": "nñ", "ا": "اأإآ", "ي": "يى", "ه": "هة"}


def accent_regex(token: str) -> str:
    """Expression régulière Overpass tolérante aux accents/variantes d'alif pour un mot déjà normalisé (échappée)."""
    out = []
    for ch in token:
        if ch in _ACCENTS:
            out.append("[" + _ACCENTS[ch] + "]")
        elif re.match(r"\w", ch):
            out.append(ch)       # (un nom normalisé ne contient que des lettres/chiffres : aucun métacaractère à échapper)
    return "".join(out)


def name_regex(norm: str) -> str:
    """Mots de la saisie joints par séparateurs usuels (espace, tiret, apostrophe)."""
    return "[ '-]+".join(accent_regex(t) for t in T.tokens(norm))


_down_until: dict = {}      # url → instant (monotonic) avant lequel le serveur Overpass est écarté après un 429 / 5xx / délai / réponse invalide
_COOLDOWN_S = {429: 120.0, "5xx": 60.0, "timeout": 45.0, "invalid": 90.0}


def _mark_down(url: str, kind) -> None:
    _down_until[url] = time.monotonic() + _COOLDOWN_S.get(kind, 45.0)


def overpass(ql: str, timeout_s: float) -> dict:
    """Exécute une requête Overpass avec bascule entre serveurs, budget de temps borné et mise à l'écart temporaire d'un serveur défaillant
    (429 / 5xx / délai dépassé / réponse non-JSON) : les recherches suivantes passent directement aux serveurs sains."""
    all_urls = list(getattr(settings, "OVERPASS_URLS", []))
    if not all_urls:
        raise GeoProviderDenied("Aucun serveur Overpass configuré.")
    now = time.monotonic()
    urls = [u for u in all_urls if _down_until.get(u, 0) <= now] or all_urls    # tous écartés : on retente quand même
    deadline = time.monotonic() + max(timeout_s, 2.0)
    last = None
    for i, url in enumerate(urls):
        rem = deadline - time.monotonic()
        if rem < 0.8 and i > 0:
            break
        # Donne au serveur prioritaire un budget suffisant (jusqu'à 4,5 s) tout en gardant de la marge pour la bascule s'il échoue vite (429/502).
        per_try = rem if i == len(urls) - 1 else min(rem, max(2.5, rem * 0.65))
        try:
            ratelimit.acquire("overpass", OVERPASS_MIN_INTERVAL_S)
        except GeoQuotaExceeded:
            raise ProviderSkipped("busy")
        http_post = _SESSION.post if requests.post is _ORIG_POST else requests.post
        try:
            resp = http_post(url, data={"data": ql}, headers={"User-Agent": settings.GEO_USER_AGENT}, timeout=(min(per_try * 0.7, 4.0), per_try))
        except requests.Timeout:
            last = GeoTimeout("Overpass n'a pas répondu à temps.")
            _mark_down(url, "timeout")
            continue
        except requests.RequestException:
            last = GeoProviderDenied("Serveur Overpass indisponible.")
            _mark_down(url, "timeout")
            continue
        if resp.status_code == 200:
            try:
                data = resp.json()
            except ValueError:
                last = GeoProviderDenied("Réponse Overpass illisible.")
                _mark_down(url, "invalid")
                continue
            _down_until.pop(url, None)
            return data
        logger.warning("overpass: HTTP %s sur un serveur", resp.status_code)
        if resp.status_code == 429:
            last = GeoQuotaExceeded("Overpass surchargé.")
            _mark_down(url, 429)
        elif resp.status_code >= 500:
            last = GeoTimeout(f"Serveur Overpass temporairement indisponible (HTTP {resp.status_code}).")
            _mark_down(url, "5xx")
        else:
            last = GeoProviderDenied("Erreur Overpass.")
            _mark_down(url, "invalid")
    raise last or GeoProviderDenied("Overpass indisponible.")


def element_to_candidate(el: dict):
    """Élément Overpass → Candidate (ou None s'il est inutilisable : sans nom ou sans coordonnées valides)."""
    tags = el.get("tags") or {}
    name = tags.get("name") or tags.get("name:fr") or tags.get("name:ar") or tags.get("name:en") or tags.get("brand")
    lat = el.get("lat", (el.get("center") or {}).get("lat"))
    lon = el.get("lon", (el.get("center") or {}).get("lon"))
    if not name or not valid_coords(lat, lon):
        return None
    aliases = [v for k in ("name:ar", "name:fr", "name:en", "alt_name", "official_name", "short_name", "old_name", "brand", "operator")
               for v in str(tags.get(k, "")).split(";") if v and v != name]
    category = next((f"{k}:{tags[k]}" for k in _CATEGORY_KEYS if tags.get(k) and tags[k] not in ("yes", "no")), None)
    street = " ".join(x for x in (tags.get("addr:housenumber"), tags.get("addr:street")) if x) or None
    city = tags.get("addr:city") or tags.get("addr:town") or tags.get("addr:village")
    # Qualité intrinsèque : un objet OSM documenté (marque, wikidata, contacts, horaires, adresse) est plus fiable.
    quality = 0.5 + 0.07 * sum(bool(tags.get(k)) for k in ("brand", "wikidata", "website", "phone", "opening_hours", "addr:street", "addr:city"))
    ext = f"{el.get('type', 'n')[0]}{el.get('id')}"
    return Candidate(
        provider="osm", source_id=ext, name=name, lat=float(lat), lon=float(lon),
        secondary=", ".join(x for x in (street, city) if x) or None, city=city, country=(tags.get("addr:country") or None),
        category=category, aliases=list(dict.fromkeys(aliases)), confidence=min(quality, 0.85), attribution=ATTRIBUTION,
        extra={"tags": {k: tags[k] for k in ("brand", "wikidata", "website", "phone", "opening_hours", "operator") if tags.get(k)}})


def name_filter_regex(q: SearchQuery) -> str:
    """Expression Overpass du NOM recherché (sans mots de catégorie ni lieu) : marques reconnues → alternance de leurs graphies AR/FR/EN.

    « biat bank monastir » → `biat` ; « بنك الزيتونة » → `(zitouna|zeitouna|…|الزيتونة)` ; « pharmacie ibn sina » → `ibn[ '-]+sina`.
    Si une marque est reconnue, seuls les mots de marque filtrent le nom (les autres mots, le plus souvent un lieu, sont départagés par le classement).
    """
    it = q.intent
    toks = [t for t in it.core_tokens if t in it.brands] or list(it.core_tokens)
    parts = []
    for t in toks:
        key = it.brands.get(t)
        if key:
            parts.append("(" + "|".join(accent_regex(v) for v in L.brand_short_variants(key)) + ")")
        else:
            parts.append(accent_regex(t))
    return "[ '-]+".join(p for p in parts if p).replace('"', '\\"')


def _bbox_around(lat: float, lon: float, radius_m: int) -> str:
    """Boîte englobante (south,west,north,east) autour du GPS : exploite l'index spatial Overpass bien plus vite que `around:`."""
    dlat = radius_m / 111_320.0
    dlon = radius_m / (111_320.0 * max(0.2, math.cos(math.radians(lat))))
    s = max(-90.0, lat - dlat)
    n = min(90.0, lat + dlat)
    w = max(-180.0, lon - dlon)
    e = min(180.0, lon + dlon)
    return f"({s:.4f},{w:.4f},{n:.4f},{e:.4f})"


def build_query(q: SearchQuery, timeout: float, radius_m: int = SEARCH_RADIUS_M) -> str:
    """Requête Overpass ciblée autour de la position GPS par emprise spatiale (contexte de pertinence ; rien n'est filtré par ville)."""
    bbox = _bbox_around(q.lat, q.lon, radius_m)
    head = f"[out:json][timeout:{max(3, int(timeout))}];("
    tail = ");out center tags 30;"
    filters = L.osm_filters(q.intent.category)
    rx = name_filter_regex(q)
    if not rx:        # catégorie seule (« pharmacie », « صيدلية حراسة », « Pharmacy open now ») : tous les établissements de ce type à proximité
        return head + "".join(f"nwr[{f}]{bbox};" for f in filters) + tail
    keys = ("name:ar", "name", "brand") if q.lang == "ar" else ("name", "brand", "name:ar")
    if filters:       # catégorie + nom : établissement de cette catégorie portant ce nom
        return head + "".join(f'nwr[{f}]["{k}"~"{rx}",i]{bbox};' for f in filters for k in keys) + tail
    if getattr(q.intent, "street", False):
        st_keys = ("name:ar", "name") if q.lang == "ar" else ("name", "name:ar")
        return head + "".join(f'way["highway"]["{k}"~"{rx}",i]{bbox};' for k in st_keys) + tail
    return head + "".join(f'nwr["{k}"~"{rx}",i]{bbox};' for k in keys[:2]) + tail


def build_nearby_query(lat: float, lon: float, radius_m: float, timeout: float, limit: int = 25) -> str:
    """Requête Overpass ciblée pour découvrir des destinations réelles nommées autour de (lat, lon)."""
    bbox = _bbox_around(lat, lon, int(max(100, min(15_000, round(radius_m)))))
    cap = max(10, min(40, int(limit or 25)))
    head = f"[out:json][timeout:{max(3, int(timeout))}];("
    tail = f");out center tags {cap};"
    # Destinations utiles pour un passager taxi (transport, santé, universités, hôtels, commerces majeurs, lieux publics).
    clauses = (
        f'nwr["amenity"~"hospital|clinic|university|college|bus_station|ferry_terminal|bank|pharmacy|marketplace|townhall|cinema|theatre|cafe|restaurant|school|police|post_office"]["name"]{bbox};'
        f'nwr["aeroway"="aerodrome"]["name"]{bbox};'
        f'nwr["railway"~"station|halt"]["name"]{bbox};'
        f'nwr["tourism"~"hotel|attraction|museum|resort"]["name"]{bbox};'
        f'nwr["shop"~"mall|supermarket|department_store"]["name"]{bbox};'
        f'nwr["leisure"~"marina|park|stadium|sports_centre"]["name"]{bbox};'
    )
    return head + clauses + tail


class OsmProvider(Provider):
    name = "osm"
    cacheable = True

    def enabled(self):
        if not provider_flag("osm"):
            return False, "disabled"
        if not getattr(settings, "OVERPASS_URLS", []):
            return False, "no_server"
        return True, None

    def search(self, q: SearchQuery):
        if not q.has_position:
            raise ProviderSkipped("no_position")
        timeout = cfg()["timeouts"]["osm"]
        data = overpass(build_query(q, timeout), timeout)
        seen, out = set(), []
        for el in data.get("elements", []):
            c = element_to_candidate(el)
            if c and c.source_id not in seen:
                seen.add(c.source_id)
                out.append(c)
        return out

    def nearby(self, lat: float, lon: float, radius_m: float, *, limit: int = 15, lang: str = "fr"):
        if not valid_coords(lat, lon):
            raise ProviderSkipped("no_position")
        timeout = cfg()["timeouts"]["osm"]
        data = overpass(build_nearby_query(lat, lon, radius_m, timeout, limit=max(limit * 2, 25)), timeout)
        seen, out = set(), []
        for el in data.get("elements", []):
            c = element_to_candidate(el)
            if c and c.source_id not in seen:
                seen.add(c.source_id)
                out.append(c)
        return out
