"""Commande de gestion Django du Maps Engine.

Exemples :
  python manage.py maps_engine indexes [--dry-run]
  python manage.py maps_engine import-overture --file chemin.geojsonseq [--bbox 35.7,10.7,35.85,10.9] [--country TN]
  python manage.py maps_engine discover-osm --bbox 35.74,10.78,35.79,10.85 [--mark-stale]
  python manage.py maps_engine refresh-hot-zones [--limit 5]
  python manage.py maps_engine revalidate [--limit 1000]
  python manage.py maps_engine status [--audit] [--overture-release]
"""
import json
from django.core.management.base import BaseCommand, CommandError

from apps.geo.engine import discovery, search, store
from apps.geo.engine.providers import overture as overture_provider


def _parse_bbox(raw: str):
    if not raw:
        return None
    parts = [p.strip() for p in raw.split(",")]
    if len(parts) != 4:
        raise CommandError("--bbox doit contenir 4 nombres : south,west,north,east")
    try:
        return tuple(float(p) for p in parts)
    except ValueError as exc:
        raise CommandError("--bbox invalide (nombres attendus)") from exc


class Command(BaseCommand):
    help = "Administration, importation ciblée (Overture/OSM), indexation et maintenance du Maps Engine."

    def add_arguments(self, parser):
        sub = parser.add_subparsers(dest="action", required=True)

        p_idx = sub.add_parser("indexes", help="Crée les index MongoDB du Maps Engine.")
        p_idx.add_argument("--dry-run", action="store_true")

        p_ov = sub.add_parser("import-overture", help="Importe un extrait Overture Maps (GeoJSON/NDJSON/GZ/Parquet).")
        p_ov.add_argument("--file", required=True, help="Chemin du fichier Overture local.")
        p_ov.add_argument("--bbox", default=None, help="Emprise south,west,north,east.")
        p_ov.add_argument("--country", default=None, help="Code pays ISO-2 (ex. TN).")
        p_ov.add_argument("--release", default=None, help="Identifiant de version Overture.")
        p_ov.add_argument("--limit", type=int, default=None, help="Nombre maximal de lieux à importer.")

        p_osm = sub.add_parser("discover-osm", help="Découverte ciblée OpenStreetMap (Overpass) sur une zone bornée.")
        p_osm.add_argument("--bbox", required=True, help="Emprise south,west,north,east.")
        p_osm.add_argument("--mark-stale", action="store_true", help="Marque comme obsolètes les lieux OSM non revus dans la zone.")

        p_hot = sub.add_parser("refresh-hot-zones", help="Met à jour les zones les plus recherchées par les utilisateurs.")
        p_hot.add_argument("--limit", type=int, default=5)

        p_rev = sub.add_parser("revalidate", help="Ré-évalue les scores de confiance et validations automatiques.")
        p_rev.add_argument("--limit", type=int, default=1000)

        p_st = sub.add_parser("status", help="Affiche l'état des fournisseurs, de la base interne et des zones chaudes.")
        p_st.add_argument("--audit", action="store_true", help="Inclut les doublons probables et fiches incohérentes.")
        p_st.add_argument("--overture-release", action="store_true", help="Consulte le catalogue STAC public Overture.")

        p_diag = sub.add_parser("diagnose", help="Exécute une recherche avec trace détaillée (intention, passes, fusion, scores).")
        p_diag.add_argument("query", help="Texte recherché.")
        p_diag.add_argument("--lat", type=float, default=None, help="Latitude GPS.")
        p_diag.add_argument("--lon", type=float, default=None, help="Longitude GPS.")
        p_diag.add_argument("--country", default=None, help="Code pays ISO-2 ou * pour mondial.")
        p_diag.add_argument("--limit", type=int, default=10, help="Nombre maximal de suggestions.")

    def handle(self, *args, **opts):
        action = opts["action"]
        if action == "indexes":
            out = store.ensure_indexes(dry_run=opts["dry_run"])
        elif action == "import-overture":
            bbox = _parse_bbox(opts["bbox"])
            out = discovery.import_overture(
                opts["file"], bbox=bbox, country=opts["country"], release=opts["release"], limit=opts["limit"]
            )
        elif action == "discover-osm":
            s, w, n, e = _parse_bbox(opts["bbox"])
            out = discovery.discover_osm_bbox(s, w, n, e, mark_missing_stale=opts["mark_stale"])
        elif action == "refresh-hot-zones":
            out = discovery.refresh_hot_zones(limit=opts["limit"])
        elif action == "revalidate":
            out = discovery.revalidate_places(limit=opts["limit"])
        elif action == "status":
            out = search.engine_status()
            if opts["audit"]:
                out["quality_audit"] = discovery.audit_quality(limit=30)
            if opts["overture_release"]:
                out["overture_stac"] = overture_provider.fetch_latest_release()
        elif action == "diagnose":
            out = search.search(
                opts["query"], lat=opts["lat"], lon=opts["lon"],
                country=opts["country"], limit=opts["limit"], explain=True,
            )
        else:
            raise CommandError(f"Action inconnue : {action}")

        self.stdout.write(json.dumps(out, ensure_ascii=False, indent=2, default=str))
