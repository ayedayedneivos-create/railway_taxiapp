"""Schéma MongoDB du Maps Engine (collections, index) — module SANS dépendance Django, partagé avec persistence/migrations/create_indexes.py.

maps_places : base interne de lieux (un document = un lieu canonique, avec la provenance de chaque source) :
  name, name_norm, aliases[], alias_norms[], name_prefixes[] (récupération tolérante aux fautes), name_skeletons[] (translittération),
  category, address{freeform}, city, city_norm, region, country (ISO2), location (GeoJSON Point [lon, lat]),
  sources[{provider, id, confidence, license, attribution, lat, lon, first_seen_at, last_seen_at}], external_ids{provider: id},
  ext_keys["provider:id"], corroborated_by[], status (candidate | auto_validated | verified | rejected | stale), confidence, flags[],
  availability (open | closed | unknown), discovered_at, last_seen_at, last_verified_at, metadata{}, possible_duplicates[], history[].
maps_provider_usage : _id "<source>:<jour>" → compteurs d'appels, erreurs, quota, durée, résultats, coût estimé.
maps_zone_demand    : _id "<cellule>" → recherches/lieux non trouvés par zone (priorise la découverte/mise à jour).
Conservation : jamais de donnée Google/TomTom hormis le place_id Google (autorisé) ; OSM (ODbL) et Overture (CDLA-Permissive) avec attribution.
"""
from pymongo import ASCENDING, DESCENDING, GEOSPHERE

PLACES = "maps_places"
USAGE = "maps_provider_usage"
DEMAND = "maps_zone_demand"

INDEXES = {
    PLACES: [
        ([("location", GEOSPHERE)], {"name": "maps_places_geo"}),
        ([("name_prefixes", ASCENDING)], {"name": "maps_places_name_prefixes"}),
        ([("name_skeletons", ASCENDING)], {"name": "maps_places_name_skeletons"}),
        ([("name_norm", ASCENDING)], {"name": "maps_places_name_norm"}),
        ([("ext_keys", ASCENDING)], {"name": "maps_places_ext_keys"}),
        ([("country", ASCENDING), ("city_norm", ASCENDING), ("status", ASCENDING)], {"name": "maps_places_country_city_status"}),
        ([("category", ASCENDING), ("status", ASCENDING)], {"name": "maps_places_category_status"}),
        ([("status", ASCENDING), ("confidence", DESCENDING)], {"name": "maps_places_status_confidence"}),
        ([("sources.provider", ASCENDING), ("last_seen_at", ASCENDING)], {"name": "maps_places_source_seen"}),
    ],
    USAGE: [([("day", DESCENDING), ("provider", ASCENDING)], {"name": "maps_usage_day_provider"})],
    DEMAND: [([("searches", DESCENDING)], {"name": "maps_demand_searches"})],
}


def create_all(db, dry_run=False):
    out = []
    for coll, specs in INDEXES.items():
        for keys, kw in specs:
            out.append(f"{'[DRY-RUN] ' if dry_run else ''}{coll}: {kw['name']}")
            if not dry_run:
                db[coll].create_index(keys, **kw)
    return out
