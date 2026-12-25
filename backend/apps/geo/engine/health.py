"""Santé, disjoncteur, quotas et coûts des sources.

- Disjoncteur par source : après N échecs consécutifs la source est écartée pour une durée (plus longue en cas de quota ou de refus
  de clé/facturation), puis UN seul essai la réactive. Une source écartée n'affecte jamais les autres.
- Plafond journalier interne optionnel (garde-fou de coûts ; ne contourne aucun quota du fournisseur).
- Compteurs d'usage par jour/source en MongoDB (appels, erreurs, quota, durée, résultats, coût estimé). Si MongoDB est indisponible,
  l'enregistrement est suspendu 60 s : il ne ralentit ni ne bloque jamais la recherche.
- Les messages d'erreur sont réduits à un code : aucune URL, aucune clé n'est conservée.
"""
import logging
import threading
import time
from datetime import datetime, timezone

from apps.geo.engine.config import cfg, PROVIDERS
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
_lock = threading.RLock()
_state = {}
_daily = {}                 # provider -> (jour, appels) : copie mémoire du compteur du jour
_persist_off_until = 0.0
USAGE_COLLECTION = "maps_provider_usage"


class ProviderSkipped(Exception):
    """La source n'a pas été interrogée pour une raison légitime (aucune position, file d'attente occupée…) : pas un échec."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def error_kind(exc) -> str:
    if isinstance(exc, GeoQuotaExceeded):
        return "quota"
    if isinstance(exc, GeoTimeout):
        return "timeout"
    if isinstance(exc, GeoInvalidResponse):
        return "invalid_response"
    if isinstance(exc, GeoProviderUnavailable):
        return "unavailable"
    if isinstance(exc, GeoBadRequest):
        return "bad_request"
    if isinstance(exc, GeoProviderDenied):
        return "denied"
    if isinstance(exc, GeoNotConfigured):
        return "not_configured"
    return "error"


def _new():
    return {"consecutive_failures": 0, "open_until": 0.0, "half_open": False, "last_error": None, "last_error_at": None,
            "last_ok_at": None, "calls": 0, "errors": 0, "quota_errors": 0, "total_ms": 0.0, "results": 0}


def _st(provider):
    return _state.setdefault(provider, _new())


def reset():
    """Remise à zéro (tests)."""
    global _persist_off_until
    with _lock:
        _state.clear()
        _daily.clear()
        _persist_off_until = 0.0


def _today():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _db():
    from persistence.mongodb import get_db
    return get_db()


def _usage_call_count(provider):
    """Appels du jour pour le plafond interne (mémoire, initialisée depuis MongoDB une fois par jour et par source)."""
    day = _today()
    cur = _daily.get(provider)
    if cur and cur[0] == day:
        return cur[1]
    n = 0
    if cfg()["persist_usage"] and time.monotonic() >= _persist_off_until:
        try:
            doc = _db()[USAGE_COLLECTION].find_one({"_id": f"{provider}:{day}"}, {"calls": 1})
            n = int((doc or {}).get("calls", 0))
        except Exception:
            _suspend_persistence()
    _daily[provider] = (day, n)
    return n


def _suspend_persistence():
    global _persist_off_until
    _persist_off_until = time.monotonic() + 60
    logger.warning("maps_engine.health: enregistrement d'usage suspendu 60 s (MongoDB indisponible)")


def _persist(provider, inc):
    if not cfg()["persist_usage"] or time.monotonic() < _persist_off_until:
        return
    try:
        _db()[USAGE_COLLECTION].update_one({"_id": f"{provider}:{_today()}"},
                                           {"$inc": inc, "$set": {"provider": provider, "day": _today()}}, upsert=True)
    except Exception:
        _suspend_persistence()


def allow(provider: str):
    """(autorisé, raison). Raisons : circuit_open:<type>, daily_limit."""
    c = cfg()
    now = time.monotonic()
    with _lock:
        st = _st(provider)
        if st["open_until"] > now:
            return False, f"circuit_open:{st['last_error'] or 'error'}"
        if st["open_until"] and not st["half_open"]:
            st["half_open"] = True       # cooldown écoulé : un essai unique est autorisé
        elif st["half_open"]:
            return False, "circuit_open:half_open_trial_running"
        limit = c["daily_limits"].get(provider, 0)
        if limit and _usage_call_count(provider) >= limit:
            return False, "daily_limit"
    return True, None


def record_success(provider: str, ms: float, n_results: int):
    with _lock:
        st = _st(provider)
        st.update(consecutive_failures=0, open_until=0.0, half_open=False, last_ok_at=time.time())
        st["calls"] += 1
        st["total_ms"] += ms
        st["results"] += n_results
        _bump_daily(provider)
    _persist(provider, {"calls": 1, "total_ms": int(ms), "results": n_results,
                        "cost_usd": cfg()["cost_per_call_usd"].get(provider, 0.0)})


def record_failure(provider: str, exc: Exception, ms: float):
    kind = error_kind(exc)
    c = cfg()["breaker"]
    with _lock:
        st = _st(provider)
        st["calls"] += 1
        st["errors"] += 1
        st["total_ms"] += ms
        st["last_error"], st["last_error_at"] = kind, time.time()
        if kind == "quota":
            st["quota_errors"] += 1
        _bump_daily(provider)
        st["half_open"] = False
        # Un HTTP 400 (bad_request) dépend de la requête et ne doit jamais ouvrir le disjoncteur global de la source.
        if kind == "bad_request":
            pass
        else:
            st["consecutive_failures"] += 1
            cooldown = {
                "quota": c["quota_cooldown_s"],
                "denied": c["denied_cooldown_s"],
                "not_configured": c["denied_cooldown_s"],
            }.get(kind, c["cooldown_s"])
            if kind in ("quota", "denied", "not_configured") or st["consecutive_failures"] >= c["failures"]:
                st["open_until"] = time.monotonic() + cooldown
                logger.warning("maps_engine: source %s écartée %ds (%s)", provider, cooldown, kind)
    _persist(provider, {"calls": 1, "errors": 1, "quota_errors": 1 if kind == "quota" else 0, "total_ms": int(ms),
                        "cost_usd": cfg()["cost_per_call_usd"].get(provider, 0.0)})


def record_skip(provider: str):
    """Source non interrogée (position absente, file occupée) : libère l'essai demi-ouvert sans compter d'échec."""
    with _lock:
        st = _st(provider)
        if st["half_open"]:
            st["half_open"] = False
            st["open_until"] = time.monotonic()    # prochain appel = nouvel essai


def _bump_daily(provider):
    day = _today()
    cur = _daily.get(provider)
    _daily[provider] = (day, (cur[1] if cur and cur[0] == day else 0) + 1)


def snapshot() -> dict:
    """État courant de chaque source (administration/supervision). Aucun secret."""
    now = time.monotonic()
    out = {}
    with _lock:
        for p in PROVIDERS:
            st = _st(p)
            out[p] = {
                "circuit": "open" if st["open_until"] > now else ("half_open" if st["half_open"] else "closed"),
                "retry_in_s": max(0, round(st["open_until"] - now)) if st["open_until"] > now else 0,
                "consecutive_failures": st["consecutive_failures"], "last_error": st["last_error"],
                "last_error_at": st["last_error_at"], "last_ok_at": st["last_ok_at"],
                "calls": st["calls"], "errors": st["errors"], "quota_errors": st["quota_errors"],
                "avg_ms": round(st["total_ms"] / st["calls"]) if st["calls"] else None, "results": st["results"],
                "calls_today": (_daily.get(p) or (None, 0))[1] if (_daily.get(p) or (None,))[0] == _today() else 0,
            }
    return out


def usage_history(days: int = 7) -> list:
    """Compteurs persistés (derniers jours) pour la supervision et le suivi des coûts."""
    try:
        return list(_db()[USAGE_COLLECTION].find({}, {"_id": 0}).sort("day", -1).limit(days * len(PROVIDERS)))
    except Exception:
        return []
