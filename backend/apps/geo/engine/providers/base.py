"""Contrat commun des connecteurs. Un connecteur ne connaît ni les autres sources ni le service central."""
from typing import List, Tuple, Optional

from apps.geo.engine.models import Candidate, SearchQuery


class Provider:
    name: str = ""
    cacheable: bool = False      # résultats mis en cache par le service central (TTL dans config.cache_ttl)

    def enabled(self) -> Tuple[bool, Optional[str]]:
        """(actif, raison de désactivation). Ne fait aucun appel réseau."""
        raise NotImplementedError

    def search(self, q: SearchQuery) -> List[Candidate]:
        """Interroge la source. Lève les exceptions de apps.geo.errors (quota, refus, délai…) ou ProviderSkipped."""
        raise NotImplementedError

    def nearby(self, lat: float, lon: float, radius_m: float, *, limit: int = 15, lang: str = "fr") -> List[Candidate]:
        """Découverte géographique à proximité (requête vide). Par défaut, renvoie []."""
        return []
