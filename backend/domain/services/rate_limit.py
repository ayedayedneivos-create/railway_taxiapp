"""
Limitation de débit légère par cache Django — Projet TaxiM (SEC-10 / SEC-22).

Protège les endpoints d'authentification (mobile & admin) et d'envoi de pièces
contre les rafales et attaques par force brute, sans dépendance externe.
Désactivable en tests via AUTH_RATE_LIMIT_ENABLED=False (activable ponctuellement via override_settings).
"""
from django.conf import settings
from django.core.cache import cache


def client_ip(request) -> str:
    """Extrait l'adresse IP cliente (sans faire confiance aveuglément aux en-têtes sans proxy)."""
    meta = getattr(request, "META", {}) or {}
    xff = str(meta.get("HTTP_X_FORWARDED_FOR") or "").strip()
    if xff and not settings.DEBUG:
        return xff.split(",")[0].strip()[:64] or "unknown"
    return str(meta.get("REMOTE_ADDR") or "unknown").strip()[:64] or "unknown"


def _cache_key(bucket: str, identifier: str) -> str:
    return f"rl:{bucket}:{identifier}"


def is_rate_limited(bucket: str, identifier: str, limit: int, window_s: int = 300) -> bool:
    """Vrai si `identifier` a atteint ou dépassé `limit` essais dans la fenêtre courante."""
    if not getattr(settings, "AUTH_RATE_LIMIT_ENABLED", True):
        return False
    key = _cache_key(bucket, identifier or "unknown")
    count = cache.get(key) or 0
    return int(count) >= int(limit)


def record_attempt(bucket: str, identifier: str, window_s: int = 300) -> int:
    """Incrémente le compteur d'essais pour `identifier` et retourne le total."""
    if not getattr(settings, "AUTH_RATE_LIMIT_ENABLED", True):
        return 0
    key = _cache_key(bucket, identifier or "unknown")
    if cache.add(key, 1, timeout=window_s):
        return 1
    try:
        return int(cache.incr(key))
    except ValueError:
        cache.set(key, 1, timeout=window_s)
        return 1


def reset_attempts(bucket: str, identifier: str) -> None:
    """Réinitialise le compteur (ex. après authentification réussie)."""
    cache.delete(_cache_key(bucket, identifier or "unknown"))
