"""Découverte géographique multi-sources de destinations proches (mode requête vide du Maps Engine).

Séparation stricte avec la recherche explicite (`engine/search.py`) :
- Requête vide = découverte locale centrée sur les coordonnées GPS validées du passager.
- Expansion progressive de rayon configurable (ex. 2 km → 5 km → 12 km), jamais d'expansion nationale.
- Aucune liste statique de gouvernorats ou de villes, aucun biais pays codé en dur (international).
- Validation stricte des coordonnées, calcul Haversine exact depuis le point de référence, filtrage strict
  dans le rayon effectif, déduplication multi-sources (`dedup.cluster_with_trace`) et tri croissant par distance.
"""
import concurrent.futures
import logging
import math
import time
from typing import Optional

from django.conf import settings

from apps.geo.engine import cache, dedup, health, store
from apps.geo.engine.config import cfg
from apps.geo.engine.health import ProviderSkipped
from apps.geo.engine.models import Candidate, valid_coords
from apps.geo.engine.providers import get_providers
from apps.geo.engine.search import _EXTERNAL_PROVIDERS, _LOCAL_PROVIDERS, _get_executor, _get_semaphore, _pick_primary_error, _error_from_reason
from apps.geo.errors import GeoInvalidParams, GeoTimeout
from apps.geo.validation import haversine_m
from domain.exceptions import TaxiMException

logger = logging.getLogger(__name__)

# Catégories macro-administratives impropres à une destination taxi de proximité.
_NON_DESTINATION_TYPES = frozenset({
    "country",
    "continent",
    "administrative_area_level_1",
    "administrative_area_level_2",
    "postal_code",
    "colloquial_area",
    "natural_feature",
    "ocean",
    "sea",
})

_CACHE_VERSION = "nb1"


def _is_relevant_destination(cand: Candidate) -> bool:
    """Écarte les entités purement macro-administratives (pays, gouvernorat, code postal) sans bloquer les vrais POI/quartiers."""
    if not cand.name or not str(cand.name).strip():
        return False
    cat = (cand.category or "").lower().strip()
    if not cat:
        return True
    parts = [p.strip() for p in cat.replace(":", ",").split(",") if p.strip()]
    if not parts:
        return True
    # Si tous les types connus sont macro-administratifs ou 'political'/'geocode', on exclut.
    meaningful = [p for p in parts if p not in ("political", "geocode", "point_of_interest", "establishment")]
    if meaningful and all(p in _NON_DESTINATION_TYPES for p in meaningful):
        return False
    return True


def _position_cell(lat: float, lon: float, deg: float) -> str:
    return f"{round(lat / deg)}:{round(lon / deg)}"


def _run_nearby_provider(provider, lat: float, lon: float, radius_m: float, *, limit: int, lang: str, c: dict):
    """Exécute la découverte locale d'un connecteur avec sémaphore, cache par cellule+rayon et métriques santé."""
    name = provider.name
    sem = _get_semaphore(name, c["max_concurrent"].get(name, 4))
    if not sem.acquire(timeout=0.4):
        health.record_skip(name)
        return [], {"status": "skipped", "reason": "concurrency_limit", "cached": False, "ms": 0}, None

    t0 = time.monotonic()
    nb_cfg = c["nearby"]
    try:
        called = [False]

        def fetch():
            called[0] = True
            t_call = time.monotonic()
            try:
                res = provider.nearby(lat, lon, radius_m, limit=limit, lang=lang)
            except ProviderSkipped as sk:
                health.record_skip(name)
                raise sk
            except Exception as exc:
                health.record_failure(name, exc, (time.monotonic() - t_call) * 1000.0)
                raise
            health.record_success(name, (time.monotonic() - t_call) * 1000.0, len(res))
            return res

        if provider.cacheable:
            ttl = int(nb_cfg.get("cache_ttl_s", 300))
            cell_deg = float(nb_cfg.get("position_cell_deg", 0.005))
            cell = _position_cell(lat, lon, cell_deg)
            ck = cache.make_key(name, "nearby", _CACHE_VERSION, lang, int(round(radius_m)), cell)
            items = cache.get_or_fetch(ck, ttl, fetch)
        else:
            items = fetch()

        ms = round((time.monotonic() - t0) * 1000)
        return items, {"status": "ok", "count": len(items), "cached": not called[0], "ms": ms}, None
    except ProviderSkipped as sk:
        ms = round((time.monotonic() - t0) * 1000)
        return [], {"status": "skipped", "reason": sk.reason, "cached": False, "ms": ms}, None
    except Exception as exc:
        ms = round((time.monotonic() - t0) * 1000)
        return [], {"status": "error", "reason": health.error_kind(exc), "cached": False, "ms": ms}, exc
    finally:
        sem.release()


def _normalize_and_filter(
    raw_candidates: list,
    ref_lat: float,
    ref_lon: float,
    radius_m: float,
    min_distance_m: float,
) -> tuple[list[Candidate], int]:
    """Valide coordonnées/nom, recalcule Haversine exact depuis (ref_lat, ref_lon) et applique la borne géographique stricte."""
    valid: list[Candidate] = []
    filtered_out = 0
    for cand in raw_candidates:
        if not isinstance(cand, Candidate):
            filtered_out += 1
            continue
        if not cand.has_coords or not _is_relevant_destination(cand):
            filtered_out += 1
            continue
        dist = haversine_m(ref_lat, ref_lon, cand.lat, cand.lon)
        if not math.isfinite(dist) or dist < 0 or dist > radius_m or dist < min_distance_m:
            filtered_out += 1
            continue
        # Crée une copie avec distance Haversine exacte depuis la référence validée (ne fait jamais confiance au fournisseur seul).
        copy_cand = Candidate.from_dict(cand.to_dict())
        copy_cand.distance_m = dist
        valid.append(copy_cand)
    return valid, filtered_out


def _quality_tiebreaker(cand: Candidate) -> float:
    """Critère secondaire uniquement en cas d'égalité de distance : statut vérifié, nombre de sources, confiance."""
    verified = 1.0 if cand.status == "verified" else (0.5 if cand.status == "auto_validated" else 0.0)
    multi = min(1.0, len(cand.sources) / 3.0)
    return verified * 0.5 + multi * 0.25 + float(cand.confidence or 0.5) * 0.25


def _rank_nearby(candidates: list[Candidate], limit: int) -> list[Candidate]:
    """Tri géographique strict : distance Haversine croissante en critère primaire, qualité en critère secondaire."""
    ranked = sorted(
        candidates,
        key=lambda c: (
            round(c.distance_m) if c.distance_m is not None else float("inf"),
            -_quality_tiebreaker(c),
            (c.name or "").lower(),
        ),
    )
    return ranked[:limit]


def _persist_open_nearby(raw_candidates: list) -> None:
    try:
        stored = 0
        for cand in raw_candidates:
            if cand.provider in store.STORABLE_PROVIDERS and cand.provider != "internal" and cand.has_coords and stored < 15:
                store.upsert_candidate(cand)
                stored += 1
    except Exception:
        logger.debug("maps_engine.nearby: post-traitement ignoré", exc_info=True)


def discover_nearby(
    lat,
    lon,
    *,
    radius_m: Optional[float] = None,
    limit: Optional[int] = None,
    lang: str = "fr",
    source: str = "unknown",
    accuracy_m: Optional[float] = None,
    providers=None,
    explain: bool = False,
) -> dict:
    """Découverte multi-sources de destinations proches autour de coordonnées GPS validées.

    Renvoie :
      {
        "mode": "nearby",
        "distance_kind": "straight_line",
        "reference": {"lat": ..., "lon": ..., "source": ..., "accuracy_m": ...},
        "radius_used_m": ...,
        "radii_tried_m": [...],
        "places": [...],
        "suggestions": [...],   # format unifié identique à /places/autocomplete pour le mobile
        "provider": "maps_engine",
        "sources_used": [...],
        "providers_status": {...},
        "degraded_sources": [...],
        "attributions": [...],
        "diagnostics": {...},
      }
    """
    if not valid_coords(lat, lon):
        raise GeoInvalidParams("Coordonnées géographiques invalides pour la découverte locale.")
    ref_lat, ref_lon = float(lat), float(lon)

    c = cfg()
    nb_cfg = c["nearby"]
    max_radius_m = float(nb_cfg.get("max_radius_m", 15_000))
    min_distance_m = float(nb_cfg.get("min_distance_m", 25))
    min_results = int(nb_cfg.get("min_results", 6))
    eff_limit = max(1, min(int(nb_cfg.get("max_limit", 20)), int(limit or nb_cfg.get("default_limit", 10))))
    lang_code = "ar" if str(lang or "").lower().startswith("ar") else "fr"

    if radius_m is not None:
        try:
            req_rad = float(radius_m)
        except (TypeError, ValueError):
            raise GeoInvalidParams("Rayon de découverte invalide.")
        if not math.isfinite(req_rad) or req_rad <= 0 or req_rad > max_radius_m:
            raise GeoInvalidParams(f"Le rayon doit être compris entre 1 et {int(max_radius_m)} m.")
        radii_plan = [req_rad]
    else:
        configured_radii = [float(r) for r in nb_cfg.get("radii_m", [2000, 5000, 12000]) if 0 < float(r) <= max_radius_m]
        radii_plan = sorted(set(configured_radii)) or [2000.0, 5000.0, min(12000.0, max_radius_m)]

    active_list = list(providers) if providers is not None else get_providers()
    t_start = time.monotonic()
    overall_deadline = t_start + float(nb_cfg.get("deadline_s", 6.0))

    latest_by_provider: dict[str, list[Candidate]] = {}
    all_raw: list[Candidate] = []
    providers_status: dict = {}
    sources_used: set = set()
    external_errors: list = []
    external_ok = 0
    radii_tried: list[int] = []
    radius_used = radii_plan[0]
    merged: list[Candidate] = []
    ranked: list[Candidate] = []
    valid_count = 0
    filtered_out = 0
    duplicates_removed = 0
    cache_hits = 0

    for rad in radii_plan:
        if radii_tried and time.monotonic() >= overall_deadline - 0.35:
            break
        radii_tried.append(int(round(rad)))
        radius_used = rad
        to_run = []
        for p in active_list:
            ok, reason = p.enabled()
            if not ok:
                providers_status[p.name] = {"status": "disabled", "reason": reason}
                continue
            allowed, reason = health.allow(p.name)
            if not allowed:
                providers_status[p.name] = {"status": "skipped", "reason": reason}
                if p.name in _EXTERNAL_PROVIDERS:
                    err = _error_from_reason(reason)
                    if err:
                        external_errors.append(err)
                continue
            to_run.append(p)

        if to_run:
            pool = _get_executor(c["max_workers"])
            futures = {
                pool.submit(_run_nearby_provider, p, ref_lat, ref_lon, rad, limit=max(eff_limit, 12), lang=lang_code, c=c): p
                for p in to_run
            }
            pending = set(futures.keys())
            soft_deadline = None
            local_total = sum(1 for p in to_run if p.name in _LOCAL_PROVIDERS)
            local_done = 0
            ext_with_results_pass = 0

            while pending:
                now = time.monotonic()
                target = overall_deadline if soft_deadline is None else min(overall_deadline, soft_deadline)
                remaining = target - now
                if remaining <= 0:
                    break
                done, pending = concurrent.futures.wait(pending, timeout=remaining, return_when=concurrent.futures.FIRST_COMPLETED)
                if not done:
                    break
                for fut in done:
                    p = futures[fut]
                    if p.name in _LOCAL_PROVIDERS:
                        local_done += 1
                    try:
                        items, st, exc = fut.result()
                    except Exception as exc:
                        items, st = [], {"status": "error", "reason": health.error_kind(exc), "cached": False, "ms": 0}
                    providers_status[p.name] = {**st, "radius_m": int(round(rad))}
                    if st.get("cached"):
                        cache_hits += 1
                    if st.get("status") == "ok":
                        if items:
                            latest_by_provider[p.name] = items
                            sources_used.add(p.name)
                        if p.name in _EXTERNAL_PROVIDERS:
                            external_ok += 1
                            if items:
                                ext_with_results_pass += 1
                    elif exc is not None and p.name in _EXTERNAL_PROVIDERS:
                        external_errors.append(exc)

                if soft_deadline is None and ext_with_results_pass >= 1 and local_done >= local_total:
                    soft_deadline = time.monotonic() + float(nb_cfg.get("soft_wait_s", 1.0))

            cut_reason = "soft_deadline" if soft_deadline is not None and time.monotonic() < overall_deadline else "deadline"
            for fut in pending:
                p = futures[fut]
                providers_status[p.name] = {"status": "timeout", "reason": cut_reason, "radius_m": int(round(rad))}
                if p.name in _EXTERNAL_PROVIDERS and cut_reason == "deadline":
                    external_errors.append(GeoTimeout(f"{p.name} a dépassé le délai global."))

        all_raw = [cand for lst in latest_by_provider.values() for cand in lst]
        valid_cands, filtered_out = _normalize_and_filter(all_raw, ref_lat, ref_lon, rad, min_distance_m)
        valid_count = len(valid_cands)
        merged, _probables, _merges = dedup.cluster_with_trace(valid_cands)
        # Recalcule la distance exacte sur les entités fusionnées (au cas où une géométrie primaire a été retenue)
        final_eligible = []
        for m in merged:
            if not m.has_coords:
                continue
            d = haversine_m(ref_lat, ref_lon, m.lat, m.lon)
            if math.isfinite(d) and min_distance_m <= d <= rad:
                m.distance_m = d
                final_eligible.append(m)
        duplicates_removed = max(0, valid_count - len(merged))
        ranked = _rank_nearby(final_eligible, eff_limit)
        if len(ranked) >= min_results:
            break

    # Si aucune donnée n'est disponible et qu'aucune source externe n'a répondu, remonte l'erreur réelle (jamais de faux résultats).
    if not ranked and external_ok == 0 and external_errors:
        primary_err = _pick_primary_error(external_errors, providers_status)
        if isinstance(primary_err, TaxiMException):
            raise primary_err

    suggestions = []
    places_out = []
    for cand in ranked:
        sug = cand.to_suggestion(ref_lat, ref_lon)
        suggestions.append(sug)
        places_out.append({
            "place_id": sug["place_id"],
            "name": sug["main_text"],
            "address": sug["secondary_text"],
            "lat": sug["lat"],
            "lon": sug["lon"],
            "distance_m": sug["distance_m"],
            "provider": sug["provider"],
            "sources": sug["sources"],
            "category": sug["category"],
            "attribution": sug["attribution"],
        })

    attributions = list(dict.fromkeys(s["attribution"] for s in suggestions if s.get("attribution")))
    used = sorted({src for s in suggestions for src in (s.get("sources") or [])} | sources_used)
    degraded = sorted(
        n for n, st in providers_status.items()
        if st.get("status") == "error"
        or (st.get("status") == "timeout" and st.get("reason") != "soft_deadline")
        or (st.get("status") == "skipped" and st.get("reason") not in ("no_position",))
    )

    elapsed_ms = round((time.monotonic() - t_start) * 1000)
    diagnostics = {
        "mode": "nearby",
        "location_source": source,
        "radius_used_m": int(round(radius_used)),
        "radii_tried_m": radii_tried,
        "raw_count": len(all_raw),
        "valid_count": valid_count,
        "filtered_out_count": filtered_out,
        "duplicates_removed_count": duplicates_removed,
        "final_count": len(suggestions),
        "cache_hits": cache_hits,
        "elapsed_ms": elapsed_ms,
    }
    _log_nearby(ref_lat, ref_lon, accuracy_m, diagnostics, providers_status, degraded)

    if c["persist_results"] and all_raw:
        if c["persist_async"]:
            _get_executor(c["max_workers"]).submit(_persist_open_nearby, all_raw)
        else:
            _persist_open_nearby(all_raw)

    out = {
        "mode": "nearby",
        "distance_kind": "straight_line",
        "reference": {
            "lat": round(ref_lat, 6),
            "lon": round(ref_lon, 6),
            "source": source,
            "accuracy_m": accuracy_m,
        },
        "radius_used_m": int(round(radius_used)),
        "max_radius_m": int(round(max_radius_m)),
        "radii_tried_m": radii_tried,
        "count": len(suggestions),
        "cache_hit": cache_hits > 0,
        "places": places_out,
        "suggestions": suggestions,
        "provider": "maps_engine",
        "sources_used": used,
        "providers_status": providers_status,
        "degraded_sources": degraded,
        "attributions": attributions,
    }
    if explain:
        out["diagnostics"] = diagnostics
    return out


def _log_nearby(ref_lat: float, ref_lon: float, accuracy_m, diag: dict, providers_status: dict, degraded: list) -> None:
    """Journal diagnostique borné : aucune clé, aucun jeton ; coordonnées arrondies hors GEO_DIAGNOSTIC_LOGS."""
    try:
        prec = 5 if getattr(settings, "GEO_DIAGNOSTIC_LOGS", False) else 2
        per = " ".join(
            f"{n}={st.get('status')}{('/' + str(st.get('reason'))) if st.get('reason') else ''}:{st.get('count', 0)}:{st.get('ms', 0)}ms"
            f"{'[cache]' if st.get('cached') else ''}"
            for n, st in sorted(providers_status.items())
        )
        logger.info(
            "maps_engine.nearby mode=%s src=%s ref=(%.*f,%.*f) acc_m=%s radius_m=%d tried=%s raw=%d valid=%d filtered=%d dedup=%d final=%d cache_hits=%d ms=%d degraded=%s | %s",
            diag["mode"],
            diag["location_source"],
            prec, ref_lat,
            prec, ref_lon,
            accuracy_m,
            diag["radius_used_m"],
            diag["radii_tried_m"],
            diag["raw_count"],
            diag["valid_count"],
            diag["filtered_out_count"],
            diag["duplicates_removed_count"],
            diag["final_count"],
            diag["cache_hits"],
            diag["elapsed_ms"],
            ",".join(degraded) or "-",
            per,
        )
    except Exception:
        logger.debug("maps_engine._log_nearby ignoré", exc_info=True)
