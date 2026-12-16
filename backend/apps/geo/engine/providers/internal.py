"""Connecteur de la base interne Taxi Tunisie (MongoDB, collection maps_places).

Retourne les lieux internes vérifiés, auto-validés ou candidats issus de sources ouvertes (hors documents purement Overture,
qui relèvent de OvertureProvider afin que la désactivation d'Overture soit réellement indépendante).
"""
from apps.geo.engine import store
from apps.geo.engine.config import provider_flag
from apps.geo.engine.models import SearchQuery
from apps.geo.engine.providers.base import Provider


class InternalProvider(Provider):
    name = "internal"
    cacheable = False   # recherche indexée en MongoDB (< quelques ms)

    def enabled(self):
        if not provider_flag("internal"):
            return False, "disabled"
        return True, None

    def search(self, q: SearchQuery):
        cands = store.search_local(q, exclude_only_provider="overture", limit=60)
        if q.country and q.country != "*":
            cc = q.country.upper()
            cands = [c for c in cands if not c.country or c.country.upper() == cc]
        return cands

    def nearby(self, lat: float, lon: float, radius_m: float, *, limit: int = 15, lang: str = "fr"):
        return store.nearby_local(lat, lon, radius_m, exclude_only_provider="overture", limit=max(limit * 2, 25))
