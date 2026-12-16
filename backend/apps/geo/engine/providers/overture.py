"""Connecteur et importateur Overture Maps (jeu de données ouvert — CDLA-Permissive-2.0, sans clé API).

Architecture adaptée à Django + MongoDB :
- À la recherche (`OvertureProvider.search`), on interroge les lieux Overture déjà importés dans MongoDB (`maps_places`,
  indexés par `location` 2dsphere, `name_prefixes`, `name_skeletons`, `sources.provider`), ce qui évite toute dépendance réseau
  permanente et garantit des temps de réponse locaux de quelques millisecondes.
- À l'importation (`import_file` / commande `manage.py maps_engine import-overture`), on ingère des extraits ciblés par zone
  géographique (`bbox`) et/ou pays (`country`) depuis les formats standards Overture : GeoJSON, GeoJSONSeq / NDJSON (y compris `.gz`),
  ou Parquet (si `pyarrow` ou `duckdb` est installé dans l'environnement, sans imposer de dépendance lourde obligatoire).
- Chaque lieu Overture porte sa provenance, son identifiant GERS (`id`), sa confiance et sa licence (`CDLA-Permissive-2.0`),
  et passe par la déduplication + scoring de confiance avant stockage dans `maps_places`.
"""
import gzip
import json
import logging
from pathlib import Path
from typing import Iterator, Optional, Tuple

import requests

from apps.geo.engine import store
from apps.geo.engine.config import cfg, provider_flag
from apps.geo.engine.models import Candidate, SearchQuery, valid_coords
from apps.geo.engine.providers.base import Provider

logger = logging.getLogger(__name__)
ATTRIBUTION = "© Overture Maps Foundation (CDLA-Permissive-2.0)"
STAC_CATALOG_URL = "https://stac.overturemaps.org/catalog.json"


class OvertureProvider(Provider):
    name = "overture"
    cacheable = False   # lecture locale indexée dans MongoDB

    def enabled(self):
        if not provider_flag("overture"):
            return False, "disabled"
        return True, None

    def search(self, q: SearchQuery):
        cands = store.search_local(q, provider="overture", limit=60)
        if q.country and q.country != "*":
            cc = q.country.upper()
            cands = [c for c in cands if not c.country or c.country.upper() == cc]
        return cands

    def nearby(self, lat: float, lon: float, radius_m: float, *, limit: int = 15, lang: str = "fr"):
        return store.nearby_local(lat, lon, radius_m, provider="overture", limit=max(limit * 2, 25))


# ── Normalisation d'un enregistrement Overture Places ─────────────────────────────────────────────────────
def _extract_coords(record: dict) -> Tuple[Optional[float], Optional[float]]:
    geom = record.get("geometry")
    if isinstance(geom, dict) and geom.get("type") == "Point":
        coords = geom.get("coordinates") or []
        if len(coords) >= 2:
            return coords[1], coords[0]
    if "lat" in record and "lon" in record:
        return record.get("lat"), record.get("lon")
    if "latitude" in record and "longitude" in record:
        return record.get("latitude"), record.get("longitude")
    bbox = record.get("bbox")
    if isinstance(bbox, dict) and all(k in bbox for k in ("ymin", "ymax", "xmin", "xmax")):
        return (float(bbox["ymin"]) + float(bbox["ymax"])) / 2.0, (float(bbox["xmin"]) + float(bbox["xmax"])) / 2.0
    return None, None


def _extract_names(props: dict) -> Tuple[Optional[str], list]:
    names = props.get("names")
    if isinstance(names, str):
        return names.strip() or None, []
    if not isinstance(names, dict):
        primary = props.get("name") or props.get("primary_name")
        return (str(primary).strip() if primary else None), []
    primary = names.get("primary")
    aliases = []
    common = names.get("common")
    if isinstance(common, dict):
        for v in common.values():
            if isinstance(v, str) and v.strip():
                aliases.append(v.strip())
    elif isinstance(common, list):
        for entry in common:
            if isinstance(entry, dict) and entry.get("value"):
                aliases.append(str(entry["value"]).strip())
            elif isinstance(entry, str) and entry.strip():
                aliases.append(entry.strip())
    for rule in names.get("rules") or []:
        if isinstance(rule, dict) and rule.get("value"):
            aliases.append(str(rule["value"]).strip())
    brand = props.get("brand") or {}
    if isinstance(brand, dict):
        bnames = brand.get("names") or {}
        if isinstance(bnames, dict) and bnames.get("primary"):
            aliases.append(str(bnames["primary"]).strip())
    primary = str(primary).strip() if primary else (aliases[0] if aliases else None)
    aliases = [a for a in dict.fromkeys(aliases) if a and a != primary]
    return primary, aliases


def _extract_category(props: dict) -> Tuple[Optional[str], list]:
    cats = props.get("categories")
    if isinstance(cats, dict):
        primary = cats.get("primary") or cats.get("main")
        alts = [str(x) for x in (cats.get("alternate") or []) if x]
        return (str(primary) if primary else None), alts
    if isinstance(cats, str):
        return cats, []
    return props.get("category"), []


def _extract_address(props: dict) -> dict:
    addrs = props.get("addresses")
    if isinstance(addrs, list) and addrs and isinstance(addrs[0], dict):
        a = addrs[0]
        return {
            "freeform": a.get("freeform"),
            "city": a.get("locality"),
            "region": a.get("region"),
            "country": (a.get("country") or "").upper() or None,
            "postcode": a.get("postcode"),
        }
    return {
        "freeform": props.get("address"),
        "city": props.get("locality") or props.get("city"),
        "region": props.get("region"),
        "country": (props.get("country") or "").upper() or None,
        "postcode": props.get("postcode"),
    }


def feature_to_candidate(record: dict, *, bbox=None, country: Optional[str] = None, release: Optional[str] = None) -> Optional[Candidate]:
    """Convertit un enregistrement Overture Places (GeoJSON Feature ou dict/Parquet) en Candidate.
    Renvoie None si l'enregistrement est hors filtre (bbox/pays), sous le seuil de confiance ou sans géométrie/nom."""
    if not isinstance(record, dict):
        return None
    props = record.get("properties") if isinstance(record.get("properties"), dict) else record
    lat, lon = _extract_coords(record)
    if not valid_coords(lat, lon):
        return None
    lat, lon = float(lat), float(lon)
    if bbox:
        s, w, n, e = bbox
        if not (s <= lat <= n and w <= lon <= e):
            return None
    addr = _extract_address(props)
    if country and addr["country"] and addr["country"] != country.upper():
        return None
    if country and not addr["country"] and not bbox:
        return None
    name, aliases = _extract_names(props)
    oid = record.get("id") or props.get("id")
    if not name or not oid:
        return None
    raw_conf = props.get("confidence")
    try:
        conf = float(raw_conf) if raw_conf is not None else 0.65
    except (TypeError, ValueError):
        conf = 0.65
    if conf < cfg()["trust"]["overture_min_confidence"]:
        return None
    category, alt_categories = _extract_category(props)
    op_status = (props.get("operating_status") or "").lower()
    availability = "closed" if op_status in ("closed", "permanently_closed") else ("open" if op_status == "open" else "unknown")
    secondary = ", ".join(x for x in (addr["freeform"], addr["city"], addr["region"]) if x and x != name) or None
    meta = {
        "overture_release": release or props.get("version"),
        "alt_categories": alt_categories[:5],
        "postcode": addr["postcode"],
        "upstream_sources": [s.get("dataset") for s in (props.get("sources") or []) if isinstance(s, dict) and s.get("dataset")][:5],
        "websites": (props.get("websites") or [])[:2] if isinstance(props.get("websites"), list) else [],
        "phones": (props.get("phones") or [])[:2] if isinstance(props.get("phones"), list) else [],
    }
    return Candidate(
        provider="overture", source_id=str(oid), name=name, lat=lat, lon=lon,
        secondary=secondary, city=addr["city"], region=addr["region"], country=addr["country"],
        category=category, aliases=aliases, confidence=max(0.0, min(1.0, conf)), attribution=ATTRIBUTION,
        extra={"availability": availability, "version": release or props.get("version"), "metadata": {k: v for k, v in meta.items() if v}},
    )


# ── Lecture de fichiers Overture (GeoJSON, NDJSON/GeoJSONSeq, GZ, Parquet optionnel) ───────────────────────
def iter_features(path) -> Iterator[dict]:
    """Itère les enregistrements d'un export Overture sans charger tout le fichier en mémoire lorsque le format est en flux."""
    p = Path(path)
    suffixes = [s.lower() for s in p.suffixes]
    if ".parquet" in suffixes:
        yield from _iter_parquet(p)
        return
    opener = gzip.open if ".gz" in suffixes else open
    with opener(p, "rt", encoding="utf-8") as fh:
        # Détecte FeatureCollection vs GeoJSONSeq/NDJSON en lisant le premier caractère utile.
        pos = fh.tell()
        first = ""
        while True:
            ch = fh.read(1)
            if not ch:
                return
            if not ch.isspace():
                first = ch
                break
        fh.seek(pos)
        if first == "[" or ".geojson" in suffixes and ".geojsonseq" not in suffixes:
            try:
                data = json.load(fh)
                if isinstance(data, dict) and isinstance(data.get("features"), list):
                    for feat in data["features"]:
                        yield feat
                    return
                if isinstance(data, list):
                    for feat in data:
                        yield feat
                    return
            except json.JSONDecodeError:
                fh.seek(pos)
        for line in fh:
            line = line.strip().lstrip("\x1e")   # RFC 8142 GeoJSONSeq record separator
            if not line:
                continue
            yield json.loads(line)


def _iter_parquet(path: Path) -> Iterator[dict]:
    try:
        import pyarrow.parquet as pq
    except ImportError as exc:
        raise RuntimeError(
            "Le format Parquet Overture requiert `pyarrow` (ou convertissez l'extrait en GeoJSON/GeoJSONSeq avec DuckDB/overturemaps CLI)."
        ) from exc
    pf = pq.ParquetFile(str(path))
    for batch in pf.iter_batches(batch_size=1000):
        for row in batch.to_pylist():
            yield row


def import_file(path, *, bbox=None, country: Optional[str] = None, release: Optional[str] = None, limit: Optional[int] = None, db=None) -> dict:
    """Importe un extrait Overture ciblé dans MongoDB (`maps_places`) avec déduplication et scoring de confiance."""
    stats = {"read": 0, "filtered": 0, "inserted": 0, "merged": 0, "updated": 0, "rejected": 0, "errors": 0}
    store.ensure_indexes(db)
    for rec in iter_features(path):
        stats["read"] += 1
        try:
            cand = feature_to_candidate(rec, bbox=bbox, country=country, release=release)
        except Exception:
            stats["errors"] += 1
            continue
        if cand is None:
            stats["filtered"] += 1
            continue
        res = store.upsert_candidate(cand, db=db)
        action = res.get("action")
        if action in stats:
            stats[action] += 1
        if limit and (stats["inserted"] + stats["merged"] + stats["updated"]) >= limit:
            break
    return stats


def fetch_latest_release(timeout_s: float = 5.0) -> Optional[dict]:
    """Interroge le catalogue public STAC d'Overture Maps (informatif uniquement, aucune clé requise, jamais bloquant)."""
    try:
        resp = requests.get(STAC_CATALOG_URL, timeout=(2.5, timeout_s))
        if resp.status_code != 200:
            return None
        data = resp.json()
        latest = data.get("latest")
        releases = [l.get("title") or l.get("href") for l in (data.get("links") or []) if l.get("rel") == "child"]
        return {"catalog": STAC_CATALOG_URL, "latest": latest, "releases_count": len(releases)}
    except Exception:
        return None
