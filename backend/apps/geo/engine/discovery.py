"""Découverte contrôlée, enrichissement, mise à jour ciblée et audit de qualité du Maps Engine.

Principe : aucune exploration mondiale massive. Toutes les opérations sont bornées géographiquement (emprise maximale
`config.discovery.max_bbox_deg`), ciblées par catégories utiles au transport taxi ou pilotées par les zones réellement
recherchées par les utilisateurs (`maps_zone_demand`).
"""
import logging
from datetime import datetime, timezone
from typing import Iterable, Optional

from apps.geo.engine import schema, store
from apps.geo.engine.config import cfg
from apps.geo.engine.providers import osm as osm_provider
from apps.geo.engine.providers import overture as overture_provider

logger = logging.getLogger(__name__)

# Catégories prioritaires pour le transport (banques, santé, tourisme, universités, transports, commerces, lieux publics)
DEFAULT_OSM_CATEGORIES = (
    ("amenity", "bank|pharmacy|hospital|clinic|doctors|university|college|school|bus_station|taxi|fuel|cafe|restaurant|post_office|police|townhall|marketplace|place_of_worship|cinema|theatre|library|parking"),
    ("tourism", "hotel|motel|hostel|guest_house|attraction|museum"),
    ("shop", "supermarket|mall|department_store|bakery|convenience|electronics|mobile_phone"),
    ("aeroway", "aerodrome|terminal"),
    ("railway", "station|halt"),
    ("public_transport", "station"),
    ("leisure", "fitness_centre|sports_centre|stadium|park|marina"),
    ("junction", "roundabout"),
)


def _validate_bbox(south: float, west: float, north: float, east: float):
    max_deg = cfg()["discovery"]["max_bbox_deg"]
    if not (-90 <= south < north <= 90 and -180 <= west < east <= 180):
        raise ValueError("Emprise (bbox) invalide : attendu south < north et west < east.")
    if (north - south) > max_deg or (east - west) > max_deg:
        raise ValueError(f"Emprise trop grande (max {max_deg}° par côté) : privilégiez des zones ciblées.")


def discover_osm_bbox(
    south: float,
    west: float,
    north: float,
    east: float,
    categories: Optional[Iterable] = None,
    *,
    mark_missing_stale: bool = False,
    timeout_s: float = 25.0,
    db=None,
) -> dict:
    """Découverte ciblée de lieux OpenStreetMap dans une zone géographique bornée, avec déduplication et scoring."""
    _validate_bbox(south, west, north, east)
    cats = list(categories) if categories is not None else list(DEFAULT_OSM_CATEGORIES)
    limit = cfg()["discovery"]["osm_limit"]
    bbox_str = f"({south:.5f},{west:.5f},{north:.5f},{east:.5f})"
    clauses = []
    for k, v in cats:
        if v:
            clauses.append(f'nwr["{k}"~"^({v})$"]["name"]{bbox_str};')
        else:
            clauses.append(f'nwr["{k}"]["name"]{bbox_str};')
    ql = f"[out:json][timeout:{int(timeout_s)}];(" + "".join(clauses) + f");out center tags {int(limit)};"

    started_at = datetime.now(timezone.utc)
    store.ensure_indexes(db)
    data = osm_provider.overpass(ql, timeout_s=timeout_s)
    summary = {"fetched": 0, "inserted": 0, "merged": 0, "updated": 0, "rejected": 0, "ignored": 0, "stale": 0}
    seen = set()
    for el in data.get("elements", []):
        cand = osm_provider.element_to_candidate(el)
        if not cand or cand.source_id in seen:
            continue
        seen.add(cand.source_id)
        summary["fetched"] += 1
        res = store.upsert_candidate(cand, now=started_at, db=db)
        act = res.get("action", "ignored")
        if act in summary:
            summary[act] += 1

    if mark_missing_stale and summary["fetched"] > 0:
        summary["stale"] = store.mark_stale("osm", before=started_at, bbox=(south, west, north, east), db=db)
    return summary


def import_overture(path, *, bbox=None, country: Optional[str] = None, release: Optional[str] = None, limit: Optional[int] = None, db=None) -> dict:
    """Importation ciblée d'un fichier Overture Maps (GeoJSON, GeoJSONSeq/NDJSON, GZ, Parquet)."""
    if bbox is not None:
        _validate_bbox(*bbox)
    return overture_provider.import_file(path, bbox=bbox, country=country, release=release, limit=limit, db=db)


def refresh_hot_zones(limit: int = 5, categories=None, *, db=None) -> dict:
    """Met à jour en priorité les zones les plus recherchées par les utilisateurs (demande réelle, pas de balayage global)."""
    zones = store.hot_zones(limit=limit, db=db)
    half = cfg()["discovery"]["hot_zone_cell_deg"] / 2.0
    report = {"zones_examined": len(zones), "zones_refreshed": 0, "errors": 0, "details": []}
    for z in zones:
        lat, lon = z.get("lat"), z.get("lon")
        if lat is None or lon is None:
            continue
        try:
            res = discover_osm_bbox(lat - half, lon - half, lat + half, lon + half, categories=categories, db=db)
            store.mark_zone_refreshed(z["_id"], db=db)
            report["zones_refreshed"] += 1
            report["details"].append({"zone": z["_id"], "lat": lat, "lon": lon, **res})
        except Exception as exc:
            report["errors"] += 1
            report["details"].append({"zone": z["_id"], "error": type(exc).__name__})
    return report


def revalidate_places(limit: int = 1000, *, db=None) -> dict:
    """Ré-évalue la confiance et le statut de validation automatique des lieux internes."""
    out = store.revalidate(limit=limit, db=db)
    out["stats"] = store.stats(db=db)
    return out


def audit_quality(limit: int = 50, *, db=None) -> dict:
    """Identifie les doublons probables et les fiches incohérentes pour revue ou enrichissement."""
    coll = store._db(db)[schema.PLACES]
    proj = {"name": 1, "city": 1, "country": 1, "status": 1, "confidence": 1, "flags": 1, "possible_duplicates": 1}
    dups = []
    for d in coll.find({"possible_duplicates.0": {"$exists": True}}, proj).limit(limit):
        dups.append({
            "id": str(d["_id"]), "name": d.get("name"), "city": d.get("city"), "status": d.get("status"),
            "confidence": d.get("confidence"), "possible_duplicates": [str(x) for x in d.get("possible_duplicates", [])],
        })
    inconsistent = []
    for d in coll.find({"flags": {"$in": ["coordinates_disagree", "invalid_coordinates", "invalid_name"]}}, proj).limit(limit):
        inconsistent.append({
            "id": str(d["_id"]), "name": d.get("name"), "city": d.get("city"), "status": d.get("status"),
            "confidence": d.get("confidence"), "flags": d.get("flags", []),
        })
    return {"possible_duplicates": dups, "inconsistent": inconsistent}
