"""Limiteur d'appels sortants vers les services publics (Nominatim : 1 requête/s maximum pour TOUTE l'application).

Les appels sont espacés d'au moins `min_interval` secondes. Si l'attente nécessaire dépasse GEO_MAX_QUEUE_WAIT_S,
l'appel est refusé (« service occupé ») plutôt que mis en file indéfiniment.
Limite connue : l'état est propre à chaque processus serveur ; avec plusieurs workers, utiliser un verrou partagé (Redis).
"""
import threading
import time
from django.conf import settings
from apps.geo.errors import GeoQuotaExceeded

_lock = threading.Lock()
_next_slot = {}          # fournisseur -> instant (monotonic) du prochain créneau libre


def acquire(provider: str, min_interval: float, clock=time.monotonic, sleep=time.sleep) -> float:
    """Réserve un créneau et attend si nécessaire. Renvoie le temps attendu (s)."""
    with _lock:
        now = clock()
        slot = max(now, _next_slot.get(provider, 0.0))
        wait = slot - now
        if wait > settings.GEO_MAX_QUEUE_WAIT_S:
            raise GeoQuotaExceeded("Service de localisation occupé, réessayez dans un instant.")
        _next_slot[provider] = slot + min_interval
    if wait > 0:
        sleep(wait)
    return wait


def reset():
    """Pour les tests."""
    with _lock:
        _next_slot.clear()
