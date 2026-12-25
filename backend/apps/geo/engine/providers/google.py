"""Connecteur Google Places (New) : réutilise l'intégration existante (apps.geo.services.places.autocomplete) — aucune requête dupliquée,
même clé serveur, même cache/session que l'existant. Les coordonnées s'obtiennent au choix via /places/<id> (détails, même session).
Rien de Google n'est enregistré dans la base interne, hormis le place_id (autorisé) lors d'une correspondance confirmée."""
import logging
import time
from django.conf import settings

from apps.geo.engine import text as T
from apps.geo.engine.config import cfg, provider_flag, region_codes
from apps.geo.engine.models import Candidate, SearchQuery
from apps.geo.engine.providers.base import Provider
from apps.geo.services import places
from domain.exceptions import TaxiMException

logger = logging.getLogger(__name__)

_TN_LAT, _TN_LON = (30.0, 37.8), (7.3, 11.8)


def _effective_regions(q: SearchQuery):
    """Régions transmises à Google Places : respecte un pays explicite, laisse libre hors Tunisie, sinon utilise MAPS_REGION_CODES."""
    if q.country == "*":
        return []
    if q.country:
        return [q.country.lower()]
    explicit_country = getattr(q.intent, "explicit_country", None)
    if explicit_country:
        if explicit_country == "TN" and region_codes() == ["TN"]:
            return None
        return [explicit_country.lower()]
    if q.has_position and not (_TN_LAT[0] <= q.lat <= _TN_LAT[1] and _TN_LON[0] <= q.lon <= _TN_LON[1]):
        return []
    regs = region_codes()
    if regs == ["TN"]:
        return None     # utilise la clé de cache par défaut de places.autocomplete
    return [r.lower() for r in regs]


class GoogleProvider(Provider):
    name = "google"
    cacheable = False       # cache géré par places.py

    def enabled(self):
        if not provider_flag("google"):
            return False, "disabled"
        if not getattr(settings, "GOOGLE_MAPS_SERVER_KEY", ""):
            return False, "no_key"
        return True, None

    def search(self, q: SearchQuery):
        # Recherche interactive : une seule tentative (le délai global du moteur prime) et requête locale complémentaire abandonnée
        # si la requête nationale a déjà consommé le budget — les autres sources répondent pendant ce temps (voir search.py).
        t = cfg()["timeouts"]["google"]
        t0 = time.monotonic()
        explicit_country = getattr(q.intent, "explicit_country", None)
        allow_local = q.country != "*" and not (explicit_country and explicit_country != "TN")
        query_text = q.provider_text or q.text
        regions = _effective_regions(q)
        out = places.autocomplete(
            query_text, q.lat, q.lon, q.session,
            region_codes=regions, attempts=1,
            local_budget_s=min(3.5, t * 0.65), timeout=(min(5.0, t * 0.65), t),
            allow_local_restriction=allow_local,
        )
        cands = []
        seen_ids = set()
        for i, s in enumerate(out.get("suggestions", [])):
            if not s.get("place_id") or not s.get("main_text"):
                continue
            seen_ids.add(s["place_id"])
            cands.append(Candidate(
                provider="google", source_id=s["place_id"], name=s["main_text"], secondary=s.get("secondary_text"),
                category=",".join(s.get("types") or []) or None,     # nature du lieu (bank, route, locality…) fournie par Google
                distance_m=s.get("distance_m"), confidence=0.7, rank_prior=max(0.3, 1.0 - 0.07 * i),
                external_ids={"google": s["place_id"]}, attribution=None))

        # Repli ciblé Google Places Text Search (`places:searchText`) pour entreprises / usines / POI nommés :
        # déclenché uniquement si l'autocomplétion ne trouve aucune correspondance textuelle forte et que le budget temps le permet.
        remaining = t - (time.monotonic() - t0)
        q_type = getattr(q.intent, "query_type", "ambiguous")
        has_strong_hit = any(T.text_score(q.norm, c.name_norms(), q.skel) >= 0.80 for c in cands)
        wants_text_search = (
            remaining >= 1.5
            and bool(q.intent.core_tokens)
            and q_type in ("business", "poi", "landmark", "ambiguous")
            and (not cands or not has_strong_hit)
        )
        if wants_text_search:
            try:
                st_out = places.search_text(
                    query_text, q.lat, q.lon,
                    region_codes=regions,
                    attempts=1,
                    timeout=(min(3.0, remaining * 0.6), max(1.2, remaining)),
                    limit=min(8, max(5, q.limit)),
                )
                for i, p in enumerate(st_out.get("places", [])):
                    pid = p.get("place_id")
                    name = p.get("name")
                    if not pid or not name or pid in seen_ids:
                        continue
                    seen_ids.add(pid)
                    types = list(p.get("types") or [])
                    primary_type = p.get("primary_type")
                    cat_parts = ([primary_type] if primary_type else []) + [tp for tp in types if tp != primary_type]
                    cands.append(Candidate(
                        provider="google",
                        source_id=pid,
                        name=name,
                        lat=p.get("lat"),
                        lon=p.get("lon"),
                        secondary=p.get("address"),
                        category=",".join(cat_parts) or None,
                        distance_m=p.get("distance_m"),
                        confidence=0.78,
                        rank_prior=max(0.3, 0.95 - 0.07 * i),
                        external_ids={"google": pid},
                        attribution=None,
                    ))
            except TaxiMException as exc:
                logger.debug("google.search_text fallback ignoré (%s)", getattr(exc, "error_code", type(exc).__name__))
        return cands

    def nearby(self, lat: float, lon: float, radius_m: float, *, limit: int = 15, lang: str = "fr"):
        t = cfg()["timeouts"]["google"]
        out = places.search_nearby_global(
            lat, lon, radius_m,
            limit=max(1, min(20, limit)),
            lang=lang,
            attempts=1,
            timeout=(min(4.0, t * 0.6), t),
        )
        cands = []
        for i, p in enumerate(out.get("places", [])):
            if not p.get("place_id") or not p.get("name"):
                continue
            types = list(p.get("types") or [])
            primary_type = p.get("primary_type")
            cat_parts = ([primary_type] if primary_type else []) + [tp for tp in types if tp != primary_type]
            cands.append(Candidate(
                provider="google",
                source_id=p["place_id"],
                name=p["name"],
                lat=p.get("lat"),
                lon=p.get("lon"),
                secondary=p.get("address"),
                category=",".join(cat_parts) or None,
                distance_m=p.get("distance_m"),
                confidence=0.75,
                rank_prior=max(0.3, 1.0 - 0.05 * i),
                external_ids={"google": p["place_id"]},
                attribution=None,
            ))
        return cands
