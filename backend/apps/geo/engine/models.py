"""Structures communes du Maps Engine : requête de recherche et lieu normalisé (Candidate), indépendants de tout fournisseur."""
import hashlib
import math
from dataclasses import dataclass, field, asdict
from typing import Optional

from apps.geo.engine import lexicon, text as T
from apps.geo.validation import haversine_m   # distance orthodromique déjà fournie par l'intégration géo existante (réutilisée, non dupliquée)


def valid_coords(lat, lon) -> bool:
    try:
        lat, lon = float(lat), float(lon)
    except (TypeError, ValueError):
        return False
    return -90 <= lat <= 90 and -180 <= lon <= 180 and not (lat == 0 and lon == 0) and math.isfinite(lat) and math.isfinite(lon)


@dataclass
class SearchQuery:
    text: str
    lat: Optional[float] = None
    lon: Optional[float] = None
    session: Optional[str] = None
    limit: int = 10
    country: Optional[str] = None   # ISO-3166 alpha-2 (ex. "TN", "FR"), "*" = monde, None = défaut/contexte GPS
    norm: str = ""
    skel: str = ""
    lang: str = "fr"

    intent: object = None           # lexicon.QueryIntent (catégorie / voie / marque / noyau de la saisie)
    core_norm: str = ""             # saisie sans mots de catégorie ni de voie (« biat bank monastir » → « biat monastir »)
    core_skel: str = ""
    provider_text: str = ""         # texte nettoyé transmis aux fournisseurs (ex. sans « open now »)

    def __post_init__(self):
        self.norm = T.normalize(self.text)
        self.skel = T.skeleton(self.norm)
        self.lang = "ar" if T.has_arabic(self.text) else "fr"
        self.intent = lexicon.detect(self.norm, raw_text=self.text)
        # Le noyau n'est utilisé que s'il reste au moins un mot ; sinon (« pharmacie ») la catégorie seule porte la recherche.
        self.core_norm = self.intent.core_norm
        self.core_skel = T.skeleton(self.core_norm) if self.core_norm else ""
        self.provider_text = self.intent.provider_query or self.text

    @property
    def has_position(self) -> bool:
        return valid_coords(self.lat, self.lon)

    def position_cell(self, deg: float) -> str:
        if not self.has_position:
            return "none"
        return f"{round(self.lat / deg)}:{round(self.lon / deg)}"


@dataclass
class Candidate:
    """Un lieu vu par une source, dans le format commun du moteur."""
    provider: str
    source_id: str
    name: str
    lat: Optional[float] = None
    lon: Optional[float] = None
    secondary: Optional[str] = None
    city: Optional[str] = None
    region: Optional[str] = None
    country: Optional[str] = None
    category: Optional[str] = None
    aliases: list = field(default_factory=list)
    distance_m: Optional[float] = None
    confidence: float = 0.5                # qualité intrinsèque de l'information selon la source (0..1)
    rank_prior: Optional[float] = None     # position dans la liste de la source (1 = premier) quand la source ordonne par pertinence
    internal_id: Optional[str] = None
    status: Optional[str] = None           # statut de validation interne (verified / auto_validated / candidate …)
    external_ids: dict = field(default_factory=dict)   # {provider: id} — identifiants dont la conservation est autorisée
    sources: list = field(default_factory=list)        # fournisseurs ayant contribué (après fusion)
    attribution: Optional[str] = None
    extra: dict = field(default_factory=dict)
    score: float = 0.0

    def __post_init__(self):
        if not self.sources:
            self.sources = [self.provider]
        self.external_ids = dict(self.external_ids or {})
        if self.source_id:
            self.external_ids.setdefault(self.provider, self.source_id)
        if not valid_coords(self.lat, self.lon):
            self.lat = None
            self.lon = None
        else:
            self.lat = float(self.lat)
            self.lon = float(self.lon)
        if self.distance_m is not None:
            try:
                d = float(self.distance_m)
                self.distance_m = d if (math.isfinite(d) and d >= 0) else None
            except (TypeError, ValueError):
                self.distance_m = None

    # ── dérivés ──────────────────────────────────────────────────────────────────────────────────────────
    @property
    def has_coords(self) -> bool:
        return valid_coords(self.lat, self.lon)

    def name_norms(self) -> list:
        return [n for n in dict.fromkeys(T.normalize(x) for x in [self.name, *self.aliases] if x) if n]

    def ext_keys(self) -> set:
        return {f"{p}:{i}" for p, i in self.external_ids.items() if i}

    def distance_from(self, lat, lon):
        if valid_coords(lat, lon) and self.has_coords:
            return haversine_m(lat, lon, self.lat, self.lon)
        return self.distance_m

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "Candidate":
        return cls(**d)

    def public_id(self) -> str:
        """Identifiant renvoyé au mobile. Résolution /places/<id> uniquement si les coordonnées sont absentes (Google sans lat/lon)."""
        if self.provider == "google" and not self.has_coords and "google" in self.external_ids:
            return self.external_ids["google"]
        if self.internal_id:
            return f"mp_{self.internal_id}"
        if self.provider == "google" and "google" in self.external_ids:
            return self.external_ids["google"]
        raw = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in str(self.source_id))[:80]
        return f"{self.provider[:3]}_{raw or hashlib.sha1(self.name.encode()).hexdigest()[:12]}"

    def to_suggestion(self, user_lat=None, user_lon=None) -> dict:
        """Format de réponse compatible avec le mobile existant (place_id, main_text, secondary_text, distance_m, lat, lon, provider)."""
        dist = self.distance_from(user_lat, user_lon)
        has_coords = self.has_coords
        return {
            "place_id": self.public_id(),
            "main_text": self.name,
            "secondary_text": self.secondary or self.city or None,
            "distance_m": round(dist) if dist is not None else None,
            # Coordonnées directes dès qu'une géométrie valide est connue ; /places/<id> sinon.
            "lat": self.lat if has_coords else None,
            "lon": self.lon if has_coords else None,
            "provider": self.provider,
            "sources": list(self.sources),
            "category": self.category,
            "verified": self.status == "verified",
            "score": round(self.score, 4),
            "attribution": self.attribution,
        }
