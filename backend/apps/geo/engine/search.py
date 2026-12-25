"""Service central de recherche multi-sources du Maps Engine.

Orchestre en parallèle les 5 sources indépendantes (base interne, Overture Maps, Google Places, TomTom, OpenStreetMap) :
- exécution parallèle bornée (pool de threads + sémaphore par source) ;
- cache et déduplication en vol (singleflight) pour les sources autorisées (TomTom, OSM) ;
- santé / disjoncteur / quotas indépendants : une panne ou un quota dépassé sur une source n'affecte jamais les autres ;
- attente intelligente : dès que la base locale et au moins une source externe ont répondu, on n'attend les retardataires que `soft_wait_s` ;
- déduplication multi-sources, classement textuel + proximité GPS + qualité/confiance ;
- enrichissement contrôlé en arrière-plan (enregistrement des seuls lieux ouverts autorisés + corroboration sans conservation Google/TomTom)
  et suivi des zones recherchées.
"""
import concurrent.futures
import logging
import threading
import time

from apps.geo.engine import cache, dedup, health, lexicon, ranking, store, text as T
from apps.geo.engine.config import cfg, region_codes
from apps.geo.engine.health import ProviderSkipped
from apps.geo.engine.models import SearchQuery, valid_coords
from apps.geo.engine.providers import get_providers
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

_LOCAL_PROVIDERS = frozenset({"internal", "overture"})
_EXTERNAL_PROVIDERS = frozenset({"google", "tomtom", "osm"})

_pool_lock = threading.Lock()
_executor = None
_semaphores = {}


def _get_executor(max_workers: int) -> concurrent.futures.ThreadPoolExecutor:
    global _executor
    with _pool_lock:
        if _executor is None:
            _executor = concurrent.futures.ThreadPoolExecutor(max_workers=max(4, max_workers), thread_name_prefix="maps-engine")
        return _executor


def _get_semaphore(provider_name: str, limit: int) -> threading.Semaphore:
    with _pool_lock:
        sem = _semaphores.get(provider_name)
        if sem is None:
            sem = _semaphores[provider_name] = threading.Semaphore(max(1, limit))
        return sem


def _outcome_for(status: str, reason: str = None, count: int = 0) -> str:
    """Distingue explicitement succès avec résultats, succès vide, timeout, quota, auth, panne et réponse invalide."""
    if status == "ok":
        return "ok_results" if count > 0 else "ok_empty"
    if status == "disabled":
        return "disabled"
    if status == "skipped":
        if reason and "circuit_open:" in reason:
            sub = reason.split(":", 1)[1]
            return _outcome_for("error", sub, 0)
        if reason == "daily_limit":
            return "rate_limited"
        return "skipped"
    if status == "timeout" or reason in ("timeout", "deadline", "soft_deadline"):
        return "timeout"
    if reason in ("quota", "daily_limit"):
        return "rate_limited"
    if reason in ("denied", "not_configured", "no_key"):
        return "auth_error"
    if reason == "invalid_response":
        return "invalid_response"
    if reason == "bad_request":
        return "bad_request"
    return "unavailable"


def _run_provider(provider, q: SearchQuery, c: dict):
    """Exécute un connecteur avec sémaphore de concurrence, cache optionnel et mise à jour santé/métriques."""
    name = provider.name
    sem = _get_semaphore(name, c["max_concurrent"].get(name, 4))
    if not sem.acquire(timeout=0.5):
        health.record_skip(name)
        return [], {"status": "skipped", "outcome": "skipped", "reason": "concurrency_limit", "cached": False, "ms": 0}, None

    t0 = time.monotonic()
    try:
        called = [False]

        def fetch():
            called[0] = True
            t_call = time.monotonic()
            try:
                res = provider.search(q)
            except ProviderSkipped as sk:
                health.record_skip(name)
                raise sk
            except Exception as exc:
                health.record_failure(name, exc, (time.monotonic() - t_call) * 1000.0)
                raise
            health.record_success(name, (time.monotonic() - t_call) * 1000.0, len(res))
            return res

        if provider.cacheable:
            ttl = c["cache_ttl"].get(name, 0)
            cell_deg = c["position_cell_deg"].get(name, 0.01)
            it = q.intent
            eff_country = q.country or getattr(it, "explicit_country", None) or ""
            intent_sig = f"{it.category or ''}:{'1' if it.street else '0'}:{'|'.join(getattr(it, 'subtypes', ()))}:{T.normalize(q.provider_text)}"
            ck = cache.make_key(name, q.norm, q.lang, eff_country, q.position_cell(cell_deg), intent_sig)
            items = cache.get_or_fetch(ck, ttl, fetch)
        else:
            items = fetch()

        ms = round((time.monotonic() - t0) * 1000)
        return items, {"status": "ok", "outcome": _outcome_for("ok", count=len(items)), "count": len(items), "cached": not called[0], "ms": ms}, None
    except ProviderSkipped as sk:
        ms = round((time.monotonic() - t0) * 1000)
        return [], {"status": "skipped", "outcome": _outcome_for("skipped", sk.reason), "reason": sk.reason, "cached": False, "ms": ms}, None
    except Exception as exc:
        ms = round((time.monotonic() - t0) * 1000)
        reason = health.error_kind(exc)
        return [], {"status": "error", "outcome": _outcome_for("error", reason), "reason": reason, "cached": False, "ms": ms}, exc
    finally:
        sem.release()


def _error_from_reason(reason: str):
    if not reason:
        return None
    if "quota" in reason or reason == "daily_limit":
        return GeoQuotaExceeded("Limite de recherche atteinte sur les fournisseurs actifs.")
    if "timeout" in reason:
        return GeoTimeout("Les fournisseurs de recherche n'ont pas répondu à temps.")
    if "unavailable" in reason:
        return GeoProviderUnavailable("Les fournisseurs de recherche sont temporairement indisponibles.")
    if "invalid_response" in reason:
        return GeoInvalidResponse("Réponse invalide reçue des fournisseurs de recherche.")
    if "denied" in reason:
        return GeoProviderDenied("Accès refusé par les fournisseurs de recherche.")
    if "not_configured" in reason or "no_key" in reason:
        return GeoNotConfigured("Aucun fournisseur de recherche configuré.")
    return None


_PROVIDER_LABELS = {"google": "Google Places", "tomtom": "TomTom", "osm": "OpenStreetMap", "overture": "Overture", "internal": "Base interne"}
_REASON_LABELS = {
    "quota": "quota atteint", "daily_limit": "plafond journalier", "timeout": "délai dépassé", "deadline": "délai dépassé",
    "denied": "accès refusé", "unavailable": "service indisponible", "invalid_response": "réponse invalide",
    "bad_request": "requête refusée", "not_configured": "non configuré", "no_key": "clé absente", "error": "erreur technique",
}


def _friendly_reason(reason: str) -> str:
    if not reason:
        return "indisponible"
    if reason.startswith("circuit_open:"):
        sub = reason.split(":", 1)[1]
        return f"temporairement écarté ({_REASON_LABELS.get(sub, sub)})"
    return _REASON_LABELS.get(reason, reason)


def _pick_primary_error(errors: list, providers_status: dict = None):
    """Construit l'erreur la plus informative en précisant les fournisseurs réellement en échec et leur cause (sans jamais imputer à Google seul)."""
    priority = (GeoQuotaExceeded, GeoTimeout, GeoProviderDenied, GeoNotConfigured, TaxiMException)
    primary = None
    for cls in priority:
        for err in errors:
            if isinstance(err, cls):
                primary = err
                break
        if primary is not None:
            break
    primary = primary or (errors[0] if errors else None)
    if primary is None or not providers_status:
        return primary
    failing = {
        name: st.get("reason") or st.get("status")
        for name, st in sorted(providers_status.items())
        if name in _EXTERNAL_PROVIDERS and (
            st.get("status") in ("error", "timeout")
            or (st.get("status") == "skipped" and st.get("reason") not in ("no_position",))
        )
    }
    if not failing:
        return primary
    summary = ", ".join(f"{_PROVIDER_LABELS.get(n, n)} ({_friendly_reason(r)})" for n, r in failing.items())
    msg = f"Échec de recherche : {summary}."
    if isinstance(primary, TaxiMException):
        return primary.__class__(msg, detail={"providers": failing})
    return primary.__class__(msg)


def _post_process(q: SearchQuery, raw_candidates: list, merged: list, ranked: list, persist_results: bool):
    """Enrichissement contrôlé après réponse (ne bloque jamais l'utilisateur).

    - Enregistre uniquement les lieux ouverts autorisés (OSM, Overture) via déduplication + score de confiance.
    - Corrobore les lieux internes existants à partir des correspondances Google/TomTom sans conserver leurs données.
    - Enregistre la demande géographique par cellule pour guider les mises à jour ciblées.
    """
    try:
        if persist_results:
            stored = 0
            for c in raw_candidates:
                if c.provider in store.STORABLE_PROVIDERS and c.provider != "internal" and stored < 15:
                    store.upsert_candidate(c)
                    stored += 1
            for m in merged:
                if not m.has_coords:
                    continue
                for ext_prov in ("google", "tomtom"):
                    if ext_prov in m.sources:
                        try:
                            probe = m.__class__(
                                provider=ext_prov,
                                source_id=m.external_ids.get(ext_prov) or "",
                                name=m.name,
                                lat=m.lat,
                                lon=m.lon,
                                aliases=list(m.aliases),
                                category=m.category,
                            )
                            store.corroborate(probe)
                        except Exception as exc:
                            logger.debug("maps_engine.corroborate ignoré (%s) : %s", ext_prov, exc)
        if q.has_position:
            store.record_demand(q.lat, q.lon, searches=1, unmatched=0 if ranked else 1)
    except Exception:
        logger.debug("maps_engine.search: post-traitement ignoré", exc_info=True)


def _is_valid_candidate(cand) -> bool:
    """Validation stricte avant exposition : nom non vide, coordonnées valides lorsqu'elles sont renseignées."""
    if not cand or not isinstance(cand.name, str) or not cand.name.strip():
        return False
    if (cand.lat is None) != (cand.lon is None):
        return False
    if cand.lat is not None and not valid_coords(cand.lat, cand.lon):
        return False
    return True


def _has_relevant_hit(items: list, q: SearchQuery) -> bool:
    """Vrai si au moins un candidat d'une source externe correspond réellement à la saisie (évite qu'un bruit flou coupe Google/TomTom)."""
    if not items:
        return False
    if not q.intent.core_tokens:
        return True
    for cand in items:
        if T.text_score(q.norm, cand.name_norms(), q.skel) >= 0.75:
            return True
    return False


def _refresh_distances(cands: list, q: SearchQuery) -> None:
    """Recalcule systématiquement la distance réelle à l'utilisateur sur tout candidat géolocalisé
    (indispensable lorsque TomTom/OSM provient d'un cache partagé par cellule de position)."""
    if not q.has_position:
        return
    for cand in cands:
        if cand.has_coords:
            cand.distance_m = cand.distance_from(q.lat, q.lon)


def _run_secondary_pass(providers_subset: list, extra_queries: list, *, lat, lon, session, limit, country, c: dict,
                        providers_status: dict, sources_used: set, status_flag: str,
                        deadline_monotonic: float | None = None) -> list:
    if not providers_subset or not extra_queries:
        return []
    if deadline_monotonic is not None:
        remaining = deadline_monotonic - time.monotonic()
        if remaining <= 0.3:
            return []
        wait_timeout = min(3.5, remaining, c["deadline_s"])
    else:
        wait_timeout = min(3.5, c["deadline_s"])
    q_list = [SearchQuery(text=qt, lat=lat, lon=lon, session=session, limit=limit, country=country) for qt in extra_queries]
    pool = _get_executor(c["max_workers"])
    futs = {pool.submit(_run_provider, p, q_ex, c): (p, q_ex) for q_ex in q_list for p in providers_subset}
    done, _pend = concurrent.futures.wait(futs.keys(), timeout=wait_timeout)
    collected = []
    for fut in done:
        p, _qex = futs[fut]
        try:
            items, st, _exc = fut.result()
        except Exception as exc:
            logger.debug("maps_engine.secondary_pass échec (%s) : %s", p.name, exc)
            continue
        if st.get("status") == "ok" and items:
            collected.extend(items)
            sources_used.add(p.name)
            prev = providers_status.get(p.name) or {}
            providers_status[p.name] = {**prev, **st, status_flag: True}
    return collected


def _needs_local_recall(q: SearchQuery, ranked: list, rank_trace: dict) -> list:
    """Détermine si la passe R2 (requêtes complémentaires locales AR→latin/FR) doit compléter R1."""
    comp = lexicon.complementary_queries(q)
    if not comp:
        return []
    tier0 = [cand for cand in ranked if int(cand.extra.get("score_parts", {}).get("tier", 0)) == 0]
    if not tier0:
        return comp[:2]
    if q.has_position and not rank_trace.get("explicit_locality"):
        min_d = min((d for cand in tier0 for d in (cand.distance_from(q.lat, q.lon),) if d is not None), default=None)
        if min_d is None or min_d > 10_000:
            return comp[:2]
    return []


def search(q_text: str, lat=None, lon=None, session=None, *, country=None, limit=None, providers=None, explain: bool = False) -> dict:
    """Point d'entrée unique de recherche multi-sources.

    Renvoie un dictionnaire compatible avec l'endpoint `/api/v1/geo/places/autocomplete` existant :
      {"suggestions": [...], "provider": "maps_engine", "sources_used": [...], "providers_status": {...}, "attributions": [...]}
    Lorsque `explain=True`, ajoute `debug_trace` décrivant intention, passes R1/R2/R3, déduplication et classement.
    """
    c = cfg()
    t_search = time.monotonic()
    overall_deadline = t_search + c["deadline_s"]
    q = SearchQuery(text=q_text, lat=lat, lon=lon, session=session, limit=limit or c["results_limit"], country=country)
    if len(q.norm) < c["min_query_chars"]:
        out = {"suggestions": [], "provider": "maps_engine", "sources_used": [], "providers_status": {}, "attributions": []}
        if explain:
            out["debug_trace"] = {"query": {"raw": q_text, "norm": q.norm}, "passes": [], "raw_count": 0, "merged_count": 0}
        return out

    active_list = list(providers) if providers is not None else get_providers()
    providers_status = {}
    external_errors = []
    to_run = []
    passes_trace = []

    for p in active_list:
        ok, reason = p.enabled()
        if not ok:
            providers_status[p.name] = {"status": "disabled", "outcome": "disabled", "reason": reason}
            continue
        allowed, reason = health.allow(p.name)
        if not allowed:
            providers_status[p.name] = {"status": "skipped", "outcome": _outcome_for("skipped", reason), "reason": reason}
            if p.name in _EXTERNAL_PROVIDERS:
                err = _error_from_reason(reason)
                if err:
                    external_errors.append(err)
            continue
        to_run.append(p)

    raw_candidates = []
    sources_used = set()
    external_ok = 0
    external_with_results = 0
    external_with_relevant_results = 0

    if to_run:
        pool = _get_executor(c["max_workers"])
        futures = {pool.submit(_run_provider, p, q, c): p for p in to_run}
        pending = set(futures.keys())
        start = time.monotonic()
        hard_deadline = overall_deadline
        soft_deadline = None

        local_total = sum(1 for p in to_run if p.name in _LOCAL_PROVIDERS)
        local_done = 0

        while pending:
            now = time.monotonic()
            target = hard_deadline if soft_deadline is None else min(hard_deadline, soft_deadline)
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
                    reason = health.error_kind(exc)
                    items, st = [], {"status": "error", "outcome": _outcome_for("error", reason), "reason": reason, "cached": False, "ms": 0}
                valid_items = [cand for cand in items if _is_valid_candidate(cand)]
                if len(valid_items) != len(items) and st.get("status") == "ok":
                    st = {**st, "count": len(valid_items), "outcome": _outcome_for("ok", count=len(valid_items))}
                providers_status[p.name] = st
                if st.get("status") == "ok":
                    if valid_items:
                        raw_candidates.extend(valid_items)
                        sources_used.add(p.name)
                    if p.name in _EXTERNAL_PROVIDERS:
                        external_ok += 1
                        if valid_items:
                            external_with_results += 1
                            if _has_relevant_hit(valid_items, q):
                                external_with_relevant_results += 1
                elif exc is not None and p.name in _EXTERNAL_PROVIDERS:
                    external_errors.append(exc)

            # Dès que les sources locales et au moins une source externe AVEC résultats pertinents ont répondu,
            # borne l'attente des retardataires sans jamais couper une source en vol à cause d'un bruit flou.
            if soft_deadline is None and external_with_relevant_results >= 1 and local_done >= local_total:
                soft_deadline = time.monotonic() + c["soft_wait_s"]

        cut_reason = "soft_deadline" if soft_deadline is not None and time.monotonic() < hard_deadline else "deadline"
        for fut in pending:
            p = futures[fut]
            providers_status[p.name] = {"status": "timeout", "outcome": "timeout", "reason": cut_reason}
            if p.name in _EXTERNAL_PROVIDERS and cut_reason == "deadline":
                external_errors.append(GeoTimeout(f"{p.name} a dépassé le délai global."))

    passes_trace.append({"pass": "R1", "raw": len(raw_candidates), "external_ok": external_ok})

    # Recalcule les distances GPS réelles avant déduplication (protège Google sans coords + caches TomTom/OSM)
    _refresh_distances(raw_candidates, q)
    merged, probables, merges_trace = dedup.cluster_with_trace(raw_candidates)
    ranked, rank_trace = ranking.rank_with_trace(merged, q, limit=q.limit)

    # Passe R2 : rappel local bilingue (marques AR→latin, pharmacie de garde / حراسة, catégories AR→FR) si R1 n'a rien trouvé localement (≤10 km).
    if external_ok >= 1:
        r2_queries = _needs_local_recall(q, ranked, rank_trace)
        if r2_queries:
            ext_prov = [p for p in to_run if p.name in ("google", "tomtom")]
            r2_cands = _run_secondary_pass(
                ext_prov, r2_queries, lat=lat, lon=lon, session=session, limit=q.limit, country=country,
                c=c, providers_status=providers_status, sources_used=sources_used, status_flag="brand_translit_fallback",
                deadline_monotonic=overall_deadline,
            )
            passes_trace.append({"pass": "R2_local_recall", "queries": r2_queries, "fetched": len(r2_cands)})
            if r2_cands:
                raw_candidates.extend(r2_cands)
                _refresh_distances(raw_candidates, q)
                merged, probables, merges_trace = dedup.cluster_with_trace(raw_candidates)
                ranked, rank_trace = ranking.rank_with_trace(merged, q, limit=q.limit)

    # Passe R3 : expansion mondiale automatique UNIQUEMENT s'il existe un noyau propre non-marque/non-modificateur
    # (exclut formellement « Pharmacie de nuit », « صيدلية حراسة », « Pharmacy open now » qui n'ont pas de nom propre étranger).
    tier0_r12 = [cand for cand in ranked if int(cand.extra.get("score_parts", {}).get("tier", 0)) == 0]
    weak_local_only = (
        bool(tier0_r12)
        and bool(q.intent.core_tokens)
        and not q.intent.brands
        and max((T.text_score(q.norm, cand.name_norms(), q.skel) for cand in tier0_r12), default=0.0) < 0.45
    )
    eligible_for_global = (
        (not tier0_r12 or weak_local_only)
        and q.country is None
        and not getattr(q.intent, "explicit_country", None)
        and bool(region_codes())
        and external_ok >= 1
        and not q.intent.brands
        and bool(q.intent.core_tokens)
    )
    if eligible_for_global:
        global_ext = [p for p in to_run if p.name in ("google", "tomtom")]
        g_cands = _run_secondary_pass(
            global_ext, [q.provider_text or q_text], lat=lat, lon=lon, session=session, limit=q.limit, country="*",
            c=c, providers_status=providers_status, sources_used=sources_used, status_flag="global_fallback",
            deadline_monotonic=overall_deadline,
        )
        passes_trace.append({"pass": "R3_global", "fetched": len(g_cands)})
        if g_cands:
            raw_candidates.extend(g_cands)
            _refresh_distances(raw_candidates, q)
            merged, probables, merges_trace = dedup.cluster_with_trace(raw_candidates)
            ranked, rank_trace = ranking.rank_with_trace(merged, q, limit=q.limit)

    # Si aucun résultat n'est disponible et qu'aucune source externe n'a réussi, remonte l'erreur réelle (repli mobile sur lieux enregistrés).
    if not ranked and external_ok == 0 and external_errors:
        primary_err = _pick_primary_error(external_errors, providers_status)
        if isinstance(primary_err, TaxiMException):
            raise primary_err

    suggestions = [cand.to_suggestion(q.lat, q.lon) for cand in ranked]
    attributions = list(dict.fromkeys(s["attribution"] for s in suggestions if s.get("attribution")))
    used = sorted({src for s in suggestions for src in (s.get("sources") or [])} | sources_used)
    # Sources défaillantes (erreur / délai global / quota) alors que d'autres ont répondu ; un arrêt volontaire (`soft_deadline`) n'est pas une panne.
    degraded = sorted(
        n for n, st in providers_status.items()
        if st.get("status") == "error"
        or (st.get("status") == "timeout" and st.get("reason") != "soft_deadline")
        or (st.get("status") == "skipped" and st.get("reason") not in ("no_position",))
    )
    _log_search(q, providers_status, len(raw_candidates), len(merged), len(suggestions),
                (time.monotonic() - t_search) * 1000.0, degraded, passes_trace)

    if c["persist_results"] or q.has_position:
        if c["persist_async"]:
            _get_executor(c["max_workers"]).submit(_post_process, q, raw_candidates, merged, ranked, c["persist_results"])
        else:
            _post_process(q, raw_candidates, merged, ranked, c["persist_results"])

    out = {
        "suggestions": suggestions,
        "provider": "maps_engine",
        "sources_used": used,
        "providers_status": providers_status,
        "degraded_sources": degraded,
        "attributions": attributions,
    }
    if explain:
        out["debug_trace"] = {
            "query": {
                "raw": q.text, "norm": q.norm, "provider_text": q.provider_text,
                "lang": q.lang, "country_arg": q.country, "has_position": q.has_position,
            },
            "intent": {
                "category": q.intent.category, "street": q.intent.street,
                "query_type": getattr(q.intent, "query_type", "ambiguous"),
                "core_tokens": list(q.intent.core_tokens), "brands": dict(q.intent.brands),
                "subtypes": list(getattr(q.intent, "subtypes", ())),
                "open_now": getattr(q.intent, "open_now", False),
                "explicit_country": getattr(q.intent, "explicit_country", None),
            },
            "passes": passes_trace,
            "raw_count": len(raw_candidates),
            "merged_count": len(merged),
            "probables_count": len(probables),
            "merges": merges_trace[:20],
            "ranking": rank_trace,
        }
    return out


def _log_search(q: SearchQuery, providers_status: dict, raw: int, merged: int, ranked: int, ms: float, degraded: list, passes_trace: list = None) -> None:
    """Journal structuré d'une recherche (aucune clé, aucune coordonnée précise, texte saisi non journalisé : seulement sa longueur et son intention)."""
    try:
        per = " ".join(f"{n}={st.get('status')}{('/' + str(st.get('reason'))) if st.get('reason') else ''}:{st.get('count', 0)}:{st.get('ms', 0)}ms"
                       for n, st in sorted(providers_status.items()))
        passes = ",".join(p.get("pass", "") for p in (passes_trace or [])) or "R1"
        it = q.intent
        logger.info("maps_engine.search len=%d lang=%s gps=%s cat=%s street=%s brand=%s sub=%s open=%s ctry=%s passes=%s raw=%d merged=%d results=%d total_ms=%d degraded=%s | %s",
                    len(q.norm), q.lang, q.has_position, it.category, it.street, bool(it.brands),
                    ",".join(getattr(it, "subtypes", ())) or "-", getattr(it, "open_now", False),
                    getattr(it, "explicit_country", None) or "-", passes, raw, merged, ranked, round(ms),
                    ",".join(degraded) or "-", per)
    except Exception as exc:
        logger.debug("maps_engine._log_search ignoré : %s", exc)


def engine_status(db=None) -> dict:
    """Synthèse complète de surveillance du Maps Engine (sans aucun secret)."""
    providers_cfg = {}
    for p in get_providers():
        ok, reason = p.enabled()
        providers_cfg[p.name] = {"enabled": ok, "reason": reason, "cacheable": p.cacheable}
    return {
        "providers": providers_cfg,
        "health": health.snapshot(),
        "usage_7d": health.usage_history(days=7),
        "internal_store": store.stats(db=db),
        "hot_zones": store.hot_zones(limit=10, db=db),
    }
