"""Cache des réponses de sources (TomTom, OSM) + « vol unique » : des requêtes identiques simultanées n'appellent la source qu'une fois.

Google n'est volontairement PAS mis en cache ici : son cache reste celui de places.py (limites de conservation des données Google).
Le cache stocke des Candidate sérialisés ; la distance à l'utilisateur est recalculée à chaque réponse (jamais figée).
"""
import hashlib
import threading

from django.core.cache import cache as django_cache

from apps.geo.engine.models import Candidate

_lock = threading.Lock()
_inflight = {}


def make_key(provider: str, *parts) -> str:
    h = hashlib.sha1("|".join(str(p) for p in parts).encode("utf-8")).hexdigest()
    return f"maps:{provider}:{h}"


def get_or_fetch(key: str, ttl: int, fetch):
    """Renvoie la liste de Candidate en cache ou la récupère via `fetch()` (appelée une seule fois pour les demandes simultanées)."""
    if ttl > 0:
        hit = django_cache.get(key)
        if hit is not None:
            return [Candidate.from_dict(d) for d in hit]
    with _lock:
        slot = _inflight.get(key)
        leader = slot is None
        if leader:
            slot = _inflight[key] = {"event": threading.Event(), "result": None, "error": None}
    if not leader:
        slot["event"].wait(timeout=30)
        if slot["error"] is not None:
            raise slot["error"]
        if slot["result"] is not None:
            return [Candidate.from_dict(d) for d in slot["result"]]
        return fetch()          # le chef a expiré sans résultat : on tente nous-mêmes
    try:
        result = fetch()
        dicts = [c.to_dict() for c in result]
        slot["result"] = dicts
        if ttl > 0:
            # Une liste vide n'est conservée que 30 s max (évite de figer un résultat vide temporaire pendant des heures).
            eff_ttl = ttl if dicts else min(ttl, 30)
            django_cache.set(key, dicts, eff_ttl)
        return result
    except Exception as exc:
        slot["error"] = exc
        raise
    finally:
        slot["event"].set()
        with _lock:
            _inflight.pop(key, None)
