"""Base interne de lieux (MongoDB, collection maps_places) : recherche, enregistrement avec déduplication, validation, demande par zone.

Toutes les fonctions acceptent `db` (par défaut la base du projet via persistence.mongodb.get_db) pour les tests d'intégration.
Les fonctions de lecture utilisées par la recherche ne lèvent jamais : en cas d'indisponibilité MongoDB elles renvoient [] (la
recherche continue avec les autres sources).
"""
import logging
import threading
from datetime import datetime, timezone

from bson import ObjectId

from apps.geo.engine import dedup, schema, trust
from apps.geo.engine import lexicon as L
from apps.geo.engine import text as T
from apps.geo.engine.config import cfg
from apps.geo.engine.models import Candidate, SearchQuery, valid_coords

logger = logging.getLogger(__name__)
EARTH_R_M = 6_378_137.0
LICENSES = {"osm": "ODbL-1.0", "overture": "CDLA-Permissive-2.0", "internal": "TaxiTunisie"}
STORABLE_PROVIDERS = ("osm", "overture", "internal")      # Google/TomTom : conservation interdite (sauf place_id Google) → jamais enregistrés
PUBLISHED = ("verified", "auto_validated")
_indexed = False
_index_lock = threading.Lock()


def _now():
    return datetime.now(timezone.utc)


def _db(db=None):
    if db is not None:
        return db
    from persistence.mongodb import get_db
    return get_db()


def _places(db=None):
    return _db(db)[schema.PLACES]


def ensure_indexes(db=None, dry_run=False):
    return schema.create_all(_db(db), dry_run=dry_run)


def _ensure_once():
    """Crée les index au premier usage du processus (sans exiger l'exécution préalable du script de migration)."""
    global _indexed
    if _indexed:
        return
    with _index_lock:
        if not _indexed:
            try:
                ensure_indexes()
                _indexed = True
            except Exception:
                logger.warning("maps_engine.store: création des index impossible pour l'instant")


# ── conversions ───────────────────────────────────────────────────────────────────────────────────────────
def doc_to_candidate(doc: dict, provider: str = "internal") -> Candidate:
    lon, lat = doc["location"]["coordinates"]
    providers = [s["provider"] for s in doc.get("sources", [])]
    return Candidate(
        provider=provider, source_id=str(doc["_id"]), name=doc["name"], lat=lat, lon=lon,
        secondary=(doc.get("address") or {}).get("freeform"), city=doc.get("city"), region=doc.get("region"), country=doc.get("country"),
        category=doc.get("category"), aliases=list(doc.get("aliases", [])), confidence=float(doc.get("confidence", 0.5)),
        internal_id=str(doc["_id"]), status=doc.get("status"), external_ids=dict(doc.get("external_ids", {})),
        sources=list(dict.fromkeys([*providers, "internal"])),
        attribution=" · ".join(dict.fromkeys(s["attribution"] for s in doc.get("sources", []) if s.get("attribution"))) or None,
        extra={"availability": doc.get("availability"), "flags": doc.get("flags", [])})


def _index_fields(c_names: list) -> dict:
    norms = list(dict.fromkeys(n for n in (T.normalize(x) for x in c_names if x) if n))
    return {
        "name_norm": norms[0] if norms else "", "alias_norms": norms[1:],
        "name_prefixes": sorted({p for n in norms for p in T.prefixes(n)}),
        "name_skeletons": sorted({s for s in (T.skeleton(n) for n in norms) if s}),
    }


def _source_entry(c: Candidate, now) -> dict:
    return {"provider": c.provider, "id": c.source_id, "confidence": c.confidence, "license": LICENSES.get(c.provider),
            "attribution": c.attribution, "lat": c.lat, "lon": c.lon, "first_seen_at": now, "last_seen_at": now,
            "version": c.extra.get("version")}


def _new_doc(c: Candidate, now) -> dict:
    doc = {
        "name": c.name, "aliases": list(c.aliases), "category": c.category, "address": {"freeform": c.secondary},
        "city": c.city, "city_norm": T.normalize(c.city or ""), "region": c.region, "country": (c.country or "").upper() or None,
        "location": {"type": "Point", "coordinates": [float(c.lon), float(c.lat)]},
        "sources": [_source_entry(c, now)], "external_ids": {c.provider: c.source_id}, "ext_keys": [f"{c.provider}:{c.source_id}"],
        "corroborated_by": [], "status": "candidate", "confidence": 0.0, "flags": [],
        "availability": c.extra.get("availability") or "unknown", "metadata": dict(c.extra.get("metadata") or {}),
        "discovered_at": now, "last_seen_at": now, "last_verified_at": None, "possible_duplicates": [],
        "history": [{"at": now, "action": "created", "detail": c.provider}],
        **_index_fields([c.name, *c.aliases]),
    }
    return doc


def _apply(doc: dict, c: Candidate, now) -> dict:
    """Intègre la vue d'une source dans un document existant (enrichissement) ; la géométrie existante est conservée."""
    for s in doc["sources"]:
        if s["provider"] == c.provider and s["id"] == c.source_id:
            s.update(last_seen_at=now, confidence=c.confidence, lat=c.lat, lon=c.lon, attribution=c.attribution)
            break
    else:
        doc["sources"].append(_source_entry(c, now))
    doc["external_ids"].setdefault(c.provider, c.source_id)
    doc["ext_keys"] = sorted({*doc.get("ext_keys", []), f"{c.provider}:{c.source_id}"})
    names = [n for n in [c.name, *c.aliases] if n and n != doc["name"]]
    doc["aliases"] = list(dict.fromkeys([*doc.get("aliases", []), *names]))
    for f_doc, val in (("category", c.category), ("city", c.city), ("region", c.region)):
        if not doc.get(f_doc) and val:
            doc[f_doc] = val
    if not doc.get("country") and c.country:
        doc["country"] = c.country.upper()
    if not (doc.get("address") or {}).get("freeform") and c.secondary:
        doc["address"] = {"freeform": c.secondary}
    doc["city_norm"] = T.normalize(doc.get("city") or "")
    doc["metadata"] = {**(c.extra.get("metadata") or {}), **doc.get("metadata", {})}
    if c.extra.get("availability") in ("open", "closed"):
        doc["availability"] = c.extra["availability"]
    doc["last_seen_at"] = now
    doc.update(_index_fields([doc["name"], *doc["aliases"]]))
    return doc


def _finalize(doc: dict, now, action: str, detail: str = ""):
    conf, status, flags = trust.evaluate(doc)
    changed = (doc.get("status"), round(doc.get("confidence", 0), 3)) != (status, round(conf, 3))
    doc["confidence"], doc["flags"] = round(conf, 4), flags
    if doc.get("status") not in trust.MANUAL_STATUSES:
        doc["status"] = status
    hist = doc.setdefault("history", [])
    if changed or action != "seen":
        hist.append({"at": now, "action": action, "detail": f"{detail} → {doc['status']} ({doc['confidence']})".strip()})
        del hist[:-20]
    return doc


# ── recherche ─────────────────────────────────────────────────────────────────────────────────────────────
def _geo_within(lat, lon, radius_m):
    return {"$geoWithin": {"$centerSphere": [[lon, lat], radius_m / EARTH_R_M]}}


def _in_radius(doc, lat, lon, radius_m):
    coords = (doc.get("location") or {}).get("coordinates") or []
    if len(coords) < 2:
        return False
    return dedup.haversine_m(lat, lon, coords[1], coords[0]) <= radius_m


def _retrieval_terms(q: SearchQuery) -> list:
    """Clauses MongoDB de récupération par préfixes de mots, calculées sur le NOYAU de la saisie (sans mots de catégorie ni de lieu) :
    « biat bank monastir » retrouve « BIAT » ; une marque reconnue accepte toutes ses graphies courtes (Zitouna = الزيتونة)."""
    it = q.intent
    toks = [t for t in it.core_tokens if t in it.brands] or list(it.core_tokens) or T.significant_tokens(q.norm)
    terms = []
    for t in toks:
        key = it.brands.get(t)
        pres = sorted({p for v in L.brand_short_variants(key) for p in T.prefixes(v)}) if key else T.prefixes(t)
        if not pres:
            continue
        terms.append({"name_prefixes": pres[0]} if len(pres) == 1 else {"$or": [{"name_prefixes": p} for p in pres]})
    return terms


def _category_clause(q: SearchQuery):
    """Clause de récupération par catégorie indexée pour les recherches par type seul (« pharmacie », « صيدلية », « مطعم »)."""
    cat = q.intent.category
    if not cat or q.intent.core_tokens:
        return None
    tags = L.CATEGORIES[cat]["tags"]
    return {"category": {"$regex": "|".join(tags), "$options": "i"}}


def search_local(q: SearchQuery, *, statuses=None, provider=None, exclude_only_provider=None, limit=80, db=None) -> list:
    """Lieux de la base interne dont le nom/alias ou la catégorie correspond à la saisie (récupération par préfixes, tolérante aux fautes
    de fin de mot et à la translittération), nationale ET autour de la position ; le classement fin est fait par ranking.py."""
    terms = _retrieval_terms(q)
    cat_clause = _category_clause(q)
    if not terms and not cat_clause:
        return []
    skel = q.core_skel or q.skel
    _ensure_once()
    base = {"status": {"$in": list(statuses)}} if statuses else {"status": {"$nin": ["rejected", "stale"]}}
    if provider:
        base["sources.provider"] = provider
    elif exclude_only_provider:
        # Exclut les documents qui proviennent UNIQUEMENT de `exclude_only_provider` (et non vérifiés manuellement)
        # afin que la désactivation de ce fournisseur soit réellement indépendante.
        base["$or"] = [
            {"status": "verified"},
            {"sources": {"$elemMatch": {"provider": {"$ne": exclude_only_provider}}}},
        ]
    or_branches = []
    if terms:
        or_branches.append({"$and": terms})
    if skel:
        or_branches.append({"name_skeletons": skel})
    if cat_clause:
        or_branches.append(cat_clause)
    text_clause = or_branches[0] if len(or_branches) == 1 else {"$or": or_branches}
    try:
        coll = _places(db)
        found = {}
        for d in coll.find({"$and": [base, text_clause]}).limit(limit):
            found[d["_id"]] = d
        if q.has_position:
            try:
                for d in coll.find({"$and": [base, text_clause, {"location": _geo_within(q.lat, q.lon, 50_000)}]}).limit(limit):
                    found[d["_id"]] = d
            except NotImplementedError:
                pass   # mongomock ne supporte pas $geoWithin : les résultats textuels ci-dessus suffisent
        if len(found) < 3:     # peu de résultats stricts : élargit (au moins un mot en préfixe), borné à la zone si la position est connue
            parts = [base, {"$or": terms}]
            if q.has_position:
                try:
                    for d in coll.find({"$and": [*parts, {"location": _geo_within(q.lat, q.lon, 30_000)}]}).limit(40):
                        found.setdefault(d["_id"], d)
                except NotImplementedError:
                    for d in coll.find({"$and": parts}).limit(80):
                        if _in_radius(d, q.lat, q.lon, 30_000):
                            found.setdefault(d["_id"], d)
            else:
                for d in coll.find({"$and": parts}).limit(40):
                    found.setdefault(d["_id"], d)
    except Exception:
        logger.warning("maps_engine.store: recherche interne indisponible", exc_info=False)
        return []
    out = []
    for d in found.values():
        try:
            out.append(doc_to_candidate(d, provider or "internal"))
        except (KeyError, TypeError):
            continue
    return out


def nearby_local(lat: float, lon: float, radius_m: float, *, statuses=None, provider=None, exclude_only_provider=None, limit=40, db=None) -> list:
    """Lieux géolocalisés de la base interne (ou Overture stockée en MongoDB) dans un rayon exact autour de (lat, lon)."""
    if not valid_coords(lat, lon) or radius_m <= 0:
        return []
    _ensure_once()
    base = {"status": {"$in": list(statuses)}} if statuses else {"status": {"$nin": ["rejected", "stale"]}}
    if provider:
        base["sources.provider"] = provider
    elif exclude_only_provider:
        base["$or"] = [
            {"status": "verified"},
            {"sources": {"$elemMatch": {"provider": {"$ne": exclude_only_provider}}}},
        ]
    docs = []
    try:
        coll = _places(db)
        try:
            docs = list(coll.find({"$and": [base, {"location": _geo_within(lat, lon, radius_m)}]}).limit(max(limit * 2, 60)))
        except NotImplementedError:
            # Repli mongomock : filtrage Haversine exact en Python.
            for d in coll.find(base).limit(max(limit * 8, 400)):
                if _in_radius(d, lat, lon, radius_m):
                    docs.append(d)
    except Exception:
        logger.warning("maps_engine.store: découverte locale indisponible", exc_info=False)
        return []
    out = []
    for d in docs:
        try:
            cand = doc_to_candidate(d, provider or "internal")
        except (KeyError, TypeError):
            continue
        if not cand.has_coords:
            continue
        dist = cand.distance_from(lat, lon)
        if dist is None or dist > radius_m:
            continue
        cand.distance_m = dist
        out.append(cand)
    out.sort(key=lambda c: c.distance_m if c.distance_m is not None else float("inf"))
    return out[:limit]


def get_by_id(place_id: str, db=None):
    """Récupère un lieu interne par son ObjectId (avec ou sans préfixe `mp_`)."""
    raw = place_id[3:] if isinstance(place_id, str) and place_id.startswith("mp_") else place_id
    try:
        oid = ObjectId(raw)
    except Exception:
        return None
    try:
        doc = _places(db).find_one({"_id": oid})
    except Exception:
        return None
    if not doc:
        return None
    lon, lat = (doc.get("location") or {}).get("coordinates") or [None, None]
    return {
        "place_id": f"mp_{doc['_id']}",
        "name": doc.get("name"),
        "address": (doc.get("address") or {}).get("freeform") or doc.get("city"),
        "lat": lat,
        "lon": lon,
        "category": doc.get("category"),
        "city": doc.get("city"),
        "country": doc.get("country"),
        "status": doc.get("status"),
        "verified": doc.get("status") == "verified",
        "sources": [s.get("provider") for s in doc.get("sources", []) if s.get("provider")],
    }


# ── enregistrement avec déduplication ─────────────────────────────────────────────────────────────────────
def _nearby_docs(c: Candidate, coll):
    radius = cfg()["dedup"]["merge_distance_m"] * 1.2
    ext_keys = sorted(c.ext_keys())
    if not c.has_coords:
        return list(coll.find({"ext_keys": {"$in": ext_keys}}).limit(20)) if ext_keys else []
    flt = {"$or": [{"ext_keys": {"$in": ext_keys}}, {"location": _geo_within(c.lat, c.lon, radius)}]}
    try:
        return list(coll.find(flt).limit(50))
    except NotImplementedError:
        # Repli pour mongomock (tests unitaires / dev sans MongoDB) : filtre exact en mémoire
        out = {d["_id"]: d for d in coll.find({"ext_keys": {"$in": ext_keys}}).limit(20)} if ext_keys else {}
        for d in coll.find({}):
            if _in_radius(d, c.lat, c.lon, radius):
                out[d["_id"]] = d
                if len(out) >= 50:
                    break
        return list(out.values())


def find_match(c: Candidate, db=None):
    """Doc interne CONFIRMÉ identique à `c` (pour la corroboration d'un lieu Google/TomTom), ou None."""
    best = None
    for d in _nearby_docs(c, _places(db)):
        m = dedup.classify(doc_to_candidate(d), c)
        if m.level == "confirmed" and (best is None or m.score > best[1].score):
            best = (d, m)
    return best


def upsert_candidate(c: Candidate, *, now=None, db=None) -> dict:
    """Enregistre un lieu d'une source OUVERTE (OSM, Overture) : fusion si doublon confirmé, lien si probable, création sinon.
    Retourne {"id", "action": inserted|merged|updated|rejected|ignored}."""
    now = now or _now()
    if c.provider not in STORABLE_PROVIDERS or not c.has_coords or not c.name:
        return {"id": None, "action": "ignored"}
    coll = _places(db)
    confirmed, probable = None, []
    for d in _nearby_docs(c, coll):
        m = dedup.classify(doc_to_candidate(d), c)
        if m.level == "confirmed" and (confirmed is None or m.score > confirmed[1].score):
            confirmed = (d, m)
        elif m.level == "probable":
            probable.append(d)
    if confirmed:
        doc = confirmed[0]
        known = f"{c.provider}:{c.source_id}" in doc.get("ext_keys", [])
        _apply(doc, c, now)
        _finalize(doc, now, "seen" if known else "merged", c.provider)
        coll.replace_one({"_id": doc["_id"]}, doc)
        return {"id": str(doc["_id"]), "action": "updated" if known else "merged"}
    doc = _finalize(_new_doc(c, now), now, "created", c.provider)
    doc["_id"] = ObjectId()
    doc["possible_duplicates"] = [p["_id"] for p in probable]
    coll.insert_one(doc)
    for p in probable:       # lien réciproque : correspondance ambiguë conservée séparée, à valider
        coll.update_one({"_id": p["_id"]}, {"$addToSet": {"possible_duplicates": doc["_id"]}})
    return {"id": str(doc["_id"]), "action": "rejected" if doc["status"] == "rejected" else "inserted"}


def corroborate(c: Candidate, *, db=None) -> bool:
    """Un lieu Google/TomTom correspond à un lieu interne : on retient QUE le fait (source corroborante) et le place_id Google (autorisé).
    Aucune donnée TomTom/Google n'est conservée. Re-évalue la confiance."""
    now = _now()
    hit = find_match(c, db)
    if not hit:
        return False
    doc = hit[0]
    if c.provider not in doc.get("corroborated_by", []) or (c.provider == "google" and "google" not in doc.get("external_ids", {})):
        doc["corroborated_by"] = sorted({*doc.get("corroborated_by", []), c.provider})
        if c.provider == "google" and c.source_id:
            doc["external_ids"]["google"] = c.source_id
            doc["ext_keys"] = sorted({*doc.get("ext_keys", []), f"google:{c.source_id}"})
        _finalize(doc, now, "corroborated", c.provider)
        _places(db).replace_one({"_id": doc["_id"]}, doc)
    return True


def set_status(place_id, status: str, by: str = "admin", db=None) -> bool:
    """Décision manuelle (verified / rejected / candidate) : seule voie vers `verified`."""
    if status not in ("verified", "rejected", "candidate"):
        raise ValueError("statut invalide")
    now = _now()
    upd = {"$set": {"status": status, "last_verified_at": now if status == "verified" else None},
           "$push": {"history": {"$each": [{"at": now, "action": f"manual_{status}", "detail": by}], "$slice": -20}}}
    return _places(db).update_one({"_id": ObjectId(place_id)}, upd).matched_count == 1


# ── maintenance, découverte, supervision ──────────────────────────────────────────────────────────────────
def revalidate(limit=1000, db=None) -> dict:
    """Ré-évalue la confiance/le statut des lieux non décidés manuellement (par lots)."""
    now, n, changed = _now(), 0, 0
    coll = _places(db)
    for doc in coll.find({"status": {"$in": ["candidate", "auto_validated", "stale"]}}).limit(limit):
        before = (doc.get("status"), doc.get("confidence"))
        _finalize(doc, now, "seen")
        n += 1
        if before != (doc["status"], doc["confidence"]):
            changed += 1
            coll.replace_one({"_id": doc["_id"]}, doc)
    return {"examined": n, "changed": changed}


def mark_stale(provider: str, before, bbox=None, db=None) -> int:
    """Lieux d'une source non revus depuis `before` lors d'une exploration COMPLÈTE de la zone : marqués `stale` (jamais supprimés)."""
    flt = {"status": {"$in": ["candidate", "auto_validated"]},
           "$and": [{"sources": {"$elemMatch": {"provider": provider, "last_seen_at": {"$lt": before}}}},
                    {"sources": {"$not": {"$elemMatch": {"provider": {"$ne": provider}}}}}]}   # seules les sources uniques `provider` sont concernées
    now = _now()
    update = {"$set": {"status": "stale"}, "$push": {"history": {"$each": [{"at": now, "action": "stale", "detail": provider}], "$slice": -20}}}
    if bbox:
        s, w, n, e = bbox
        try:
            return _places(db).update_many({**flt, "location": {"$geoWithin": {"$box": [[w, s], [e, n]]}}}, update).modified_count
        except NotImplementedError:
            ids = [d["_id"] for d in _places(db).find(flt, {"location": 1})
                   if len((d.get("location") or {}).get("coordinates") or []) >= 2
                   and s <= d["location"]["coordinates"][1] <= n and w <= d["location"]["coordinates"][0] <= e]
            return _places(db).update_many({"_id": {"$in": ids}}, update).modified_count if ids else 0
    return _places(db).update_many(flt, update).modified_count


def stats(db=None) -> dict:
    try:
        coll = _places(db)
        by_status = {r["_id"]: r["n"] for r in coll.aggregate([{"$group": {"_id": "$status", "n": {"$sum": 1}}}])}
        by_source = {r["_id"]: r["n"] for r in coll.aggregate([{"$unwind": "$sources"}, {"$group": {"_id": "$sources.provider", "n": {"$sum": 1}}}])}
        return {"total": coll.estimated_document_count(), "by_status": by_status, "by_source": by_source,
                "with_possible_duplicates": coll.count_documents({"possible_duplicates.0": {"$exists": True}}),
                "inconsistent": coll.count_documents({"flags": {"$in": ["coordinates_disagree", "invalid_coordinates", "invalid_name"]}})}
    except Exception:
        return {"error": "mongodb_unavailable"}


# ── demande par zone (priorise la découverte/mise à jour des zones réellement utilisées) ──────────────────
def _cell(lat, lon):
    d = cfg()["discovery"]["hot_zone_cell_deg"]
    return f"{round(lat / d)}:{round(lon / d)}", round(round(lat / d) * d, 4), round(round(lon / d) * d, 4)


def record_demand(lat, lon, searches=1, unmatched=0, db=None):
    if not valid_coords(lat, lon):
        return
    cid, clat, clon = _cell(lat, lon)
    _db(db)[schema.DEMAND].update_one(
        {"_id": cid}, {"$inc": {"searches": searches, "unmatched": unmatched}, "$set": {"lat": clat, "lon": clon, "last_search_at": _now()}}, upsert=True)


def hot_zones(limit=5, db=None):
    """Zones les plus recherchées dont les données ouvertes n'ont pas été rafraîchies récemment."""
    from datetime import timedelta
    older = _now() - timedelta(days=cfg()["discovery"]["refresh_days"])
    flt = {"$or": [{"last_refresh_at": {"$exists": False}}, {"last_refresh_at": {"$lt": older}}]}
    return list(_db(db)[schema.DEMAND].find(flt).sort([("unmatched", -1), ("searches", -1)]).limit(limit))


def mark_zone_refreshed(cell_id, db=None):
    _db(db)[schema.DEMAND].update_one({"_id": cell_id}, {"$set": {"last_refresh_at": _now()}})
