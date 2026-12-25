"""Configuration centralisée du Maps Engine.

Tous les réglages (délais, poids de classement, seuils de déduplication/validation, limites) sont ici, avec des valeurs par défaut
raisonnables. Ils se surchargent par `settings.MAPS_ENGINE_OVERRIDES` (dict imbriqué, fusion profonde) — utilisé par les tests et
par l'exploitation. Les clés API ne sont JAMAIS ici : elles viennent de `settings` (donc du .env).
"""
import copy
from django.conf import settings

PROVIDERS = ("internal", "overture", "google", "tomtom", "osm")

DEFAULTS = {
    # Délai maximal PAR source (secondes) et budget global unique sur R1+R2+R3 (PERF-14).
    "timeouts": {"google": 5.5, "tomtom": 5.0, "osm": 4.5, "overture": 1.2, "internal": 1.0},
    "deadline_s": 9.5,          # attente maximale globale de la recherche (inférieure au timeout mobile de 15 s)
    "soft_wait_s": 1.8,         # une fois la base locale + une source externe AVEC résultats pertinents prêtes, attente bornée des retardataires
    "max_workers": 12,          # fils d'exécution partagés (limite globale de concurrence)
    "max_concurrent": {"google": 4, "tomtom": 4, "osm": 2, "overture": 4, "internal": 6},   # appels simultanés par source
    "results_limit": 10,
    "min_query_chars": 2,
    "persist_results": True,    # enregistre dans la base interne les lieux autorisés (OSM/Overture) rencontrés par une recherche
    "persist_async": True,
    "persist_usage": True,      # compteurs d'usage/coût par jour et par source (MongoDB)
    # Cache (secondes). Google n'est PAS ici : son cache reste dans places.py (limites de conservation Google).
    "cache_ttl": {"tomtom": 300, "osm": 6 * 3600},
    "position_cell_deg": {"tomtom": 0.01, "osm": 0.02},  # un cache partagé par cellule de position (≈1 km / ≈2 km)
    # Disjoncteur : N échecs consécutifs ouvrent la source pour une durée, puis un essai unique la réactive.
    "breaker": {"failures": 3, "cooldown_s": 60, "quota_cooldown_s": 900, "denied_cooldown_s": 1800},
    "daily_limits": {"google": 0, "tomtom": 0, "osm": 0, "overture": 0, "internal": 0},        # 0 = pas de plafond interne
    "cost_per_call_usd": {"google": 0.0, "tomtom": 0.0, "osm": 0.0, "overture": 0.0, "internal": 0.0},   # estimation, à renseigner selon le contrat
    "ranking": {
        "w_relevance": 0.58, "w_geo": 0.30, "w_trust": 0.12,
        "w_text": 0.44, "w_distance": 0.28, "w_rank_prior": 0.05, "w_quality": 0.10,
        "w_validation": 0.06, "w_source": 0.05, "w_category": 0.10, "w_locality": 0.14,
        "nature_mismatch_factor": 0.35,      # rue / quartier alors qu'un établissement est demandé : pertinence textuelle × 0,35
        "other_category_factor": 0.75,       # établissement d'une autre catégorie (ou POI sur requête rue) : × 0,75
        "brand_mismatch_factor": 0.15,       # établissement d'une AUTRE marque que celle demandée : fortement rétrogradé
        "brand_missing_factor": 0.12,        # marque demandée absente du nom/alias : élimine les faux positifs homonymes (ex. بياط vs بياطة)
        "domain_conflict_factor": 0.12,      # domaine conflictuel explicite (ex. BIAT Insurance, Amen Service Auto)
        "subtype_bonus": 0.10,               # bonus précision sous-type (ex. pharmacie de garde / حراسة)
        "open_now_bonus": 0.12,              # bonus uniquement si l'ouverture immédiate est explicitement demandée et connue
        "closed_now_factor": 0.55,           # réduction uniquement si explicitement fermé lors d'une requête « open now »
        "explicit_locality_distance_factor": 0.25,   # localité saisie reconnue : le poids du GPS est divisé par 4
        "distance_half_km": 10.0,    # distance à laquelle le score de proximité vaut 0,5 (discriminant local → régional → national)
        "source_prior": {"internal": 0.90, "google": 0.75, "tomtom": 0.75, "overture": 0.75, "osm": 0.75},
        "min_text_score": 0.32,      # en dessous, le résultat n'est pas retenu (élimine les faux positifs faibles ex. Espace pour Esprim)
        "exact_match_bonus": 0.14,   # avantage explicite d'une correspondance exacte sur un simple rapprochement flou plus proche
    },
    "dedup": {
        "merge_distance_m": 250.0,
        "confirmed": 0.85, "probable": 0.70,
        "name_w": 0.65, "geo_w": 0.30, "cat_w": 0.05,
        "nocoord_ring_m": 60.0,      # Google (sans coordonnées) : même distance à l'utilisateur à ±60 m …
        "nocoord_name_sim": 0.85,    # … ET noms très proches
    },
    "trust": {
        "source_weight": 0.8,        # poids d'une source dans la confiance combinée (ou probabiliste)
        "auto_validate_confidence": 0.80,
        "auto_validate_min_sources": 2,      # jamais de validation automatique sur une seule source
        "single_source_confidence": 0.99,
        "coord_mismatch_m": 150.0, "coord_mismatch_penalty": 0.15,
        "min_name_len": 2,
        "overture_min_confidence": 0.5,       # sous ce seuil, l'enregistrement Overture n'est pas importé
    },
    "discovery": {"max_bbox_deg": 0.5, "osm_limit": 2000, "stale_days": 90, "hot_zone_cell_deg": 0.05, "refresh_days": 30},
    "nearby": {
        "radii_m": [2000, 5000, 12000],     # expansion locale progressive (urbain -> commune -> périphérie proche)
        "max_radius_m": 15000,              # borne maximale configurable (jamais d'expansion nationale)
        "min_distance_m": 25,               # évite de suggérer le point exact déjà occupé par le passager
        "min_results": 6,                   # seuil sous lequel le rayon suivant est interrogé
        "default_limit": 10,
        "max_limit": 20,
        "deadline_s": 6.0,
        "soft_wait_s": 1.0,
        "cache_ttl_s": 300,                 # 5 min par cellule géographique + rayon + langue
        "position_cell_deg": 0.005,         # cellule ≈ 550 m ; distances toujours recalculées depuis (lat, lon) exactes
    },
}


def _merge(base, over):
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            _merge(base[k], v)
        else:
            base[k] = v
    return base


def cfg():
    """Configuration effective (défauts + surcharges)."""
    return _merge(copy.deepcopy(DEFAULTS), getattr(settings, "MAPS_ENGINE_OVERRIDES", None))


def region_codes():
    return [c for c in getattr(settings, "MAPS_REGION_CODES", ["TN"]) if c]


def provider_flag(name: str) -> bool:
    return bool(getattr(settings, {
        "google": "GOOGLE_PLACES_ENABLED", "tomtom": "TOMTOM_ENABLED", "osm": "OSM_ENABLED",
        "overture": "OVERTURE_ENABLED", "internal": "INTERNAL_PLACES_ENABLED",
    }[name], True))
