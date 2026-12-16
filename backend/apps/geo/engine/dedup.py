"""Détection des doublons et fusion de lieux issus de sources différentes.

Niveaux de correspondance (score + seuils configurables, config.dedup) :
- confirmed : même identifiant externe, OU score ≥ seuil → fusion automatique ;
- probable  : plausible mais pas assez sûr → les lieux restent SÉPARÉS (lien conservé) ;
- similar   : nom (quasi) identique mais lieux éloignés → homonymes ou succursales d'une chaîne : jamais fusionnés ;
- distinct  : autres cas.
Google ne fournit pas de coordonnées à l'autocomplétion : le rapprochement se fait alors sur la distance à l'utilisateur
(même distance à ±nocoord_ring_m ET noms très proches), plus strict qu'avec des coordonnées.
"""
from collections import namedtuple

from apps.geo.engine import lexicon as L
from apps.geo.engine import text as T
from apps.geo.engine.config import cfg
from apps.geo.engine.models import Candidate, haversine_m

Match = namedtuple("Match", "level score name_sim dist_m")

# Priorité de la source pour choisir les coordonnées/le libellé d'un lieu fusionné.
_GEO_PRIORITY = ("internal", "osm", "overture", "tomtom", "google")


def _cand_brands(c: Candidate) -> set:
    out = set()
    for n in c.name_norms():
        out.update(L.brands_in_text(n))
    return out


def _cand_domain_conflicts(c: Candidate, brands: set) -> set:
    """Renvoie les domaines en conflit portés par un candidat (ex. « insurance », « service auto » pour une marque bancaire)."""
    domains = {L.BRAND_DOMAINS[b] for b in brands if b in L.BRAND_DOMAINS}
    if not domains:
        return set()
    cat_low = (c.category or "").lower()
    hits = set()
    for dom in domains:
        for n in c.name_norms():
            toks = T.tokens(n)
            for kw in L.CONFLICTING_BUSINESS_KEYWORDS.get(dom, ()):
                ph = tuple(kw.split())
                if L._find_phrase(toks, ph) >= 0 or (" " not in kw and len(kw) >= 5 and kw in cat_low):
                    hits.add((dom, kw))
        if dom == "bank" and any(x in cat_low for x in ("insur", "assur", "leasing", "auto", "car_repair")) and not any(
            b in cat_low for b in ("bank", "banque", "atm")
        ):
            hits.add((dom, "__cat_conflict__"))
    return hits


def _best_name_sim(a: Candidate, b: Candidate) -> float:
    sim = max((T.name_similarity(x, y) for x in a.name_norms() for y in b.name_norms()), default=0.0)
    # Même marque reconnue dans des langues différentes (ex. « مصرف الزيتونة » et « Banque Zitouna ») avec catégorie compatible :
    # permet la fusion multi-sources lorsque la position ou la distance concorde.
    ba, bb = _cand_brands(a), _cand_brands(b)
    if ba and bb and (ba & bb) and (_category_overlap(a, b) or not a.category or not b.category):
        sim = max(sim, 0.90)
    return sim


def _category_overlap(a: Candidate, b: Candidate) -> bool:
    ta = set(T.tokens(T.normalize((a.category or "").replace(":", " ").replace(",", " "))))
    tb = set(T.tokens(T.normalize((b.category or "").replace(":", " ").replace(",", " "))))
    if ta & tb:
        return True
    # Correspondance sémantique via le lexique (ex. Google « finance,bank » vs OSM « amenity:bank » vs Overture « financial_service »)
    for key in L.CATEGORIES:
        if L.category_matches(key, a.category) and L.category_matches(key, b.category):
            return True
    return False


def classify(a: Candidate, b: Candidate) -> Match:
    c = cfg()["dedup"]
    if a.ext_keys() & b.ext_keys():
        return Match("confirmed", 1.0, 1.0, None)
    # Ne jamais fusionner une rue/zone avec un établissement, ni deux marques distinctes (ex. BIAT et BNA voisines).
    ka = L.candidate_kind(a.category, a.name_norms()[0] if a.name_norms() else "")
    kb = L.candidate_kind(b.category, b.name_norms()[0] if b.name_norms() else "")
    if (ka == "poi" and kb in ("street", "area")) or (kb == "poi" and ka in ("street", "area")):
        return Match("distinct", 0.0, 0.0, None)
    ba, bb = _cand_brands(a), _cand_brands(b)
    if ba and bb and not (ba & bb):
        return Match("distinct", 0.0, 0.0, None)
    shared = ba & bb
    if shared:
        da = _cand_domain_conflicts(a, shared)
        db = _cand_domain_conflicts(b, shared)
        if bool(da) != bool(db):
            # Ex. « BIAT » (banque) et « BIAT Insurance » (assurance) ou « Amen Bank » et « Amen Service Auto » : jamais fusionnés.
            return Match("distinct", 0.0, 0.0, None)
    name_sim = _best_name_sim(a, b)
    similar = Match("similar", name_sim, name_sim, None) if name_sim >= 0.8 else Match("distinct", name_sim, name_sim, None)
    if a.has_coords and b.has_coords:
        d = haversine_m(a.lat, a.lon, b.lat, b.lon)
        if d > c["merge_distance_m"]:
            return Match(similar.level, name_sim, name_sim, d)
        geo = 1.0 - (d / c["merge_distance_m"]) ** 2          # plateau près de 0 m : l'écart de pointage entre sources est normal
        score = c["name_w"] * name_sim + c["geo_w"] * geo + c["cat_w"] * (1.0 if _category_overlap(a, b) else 0.0)
        if score >= c["confirmed"] and name_sim >= 0.8:
            return Match("confirmed", score, name_sim, d)
        if score >= c["probable"] and name_sim >= 0.6:
            return Match("probable", score, name_sim, d)
        return Match(similar.level, score, name_sim, d)
    # Au moins une source sans coordonnées (Google) : rapprochement par distance à l'utilisateur.
    if a.distance_m is not None and b.distance_m is not None:
        dd = abs(a.distance_m - b.distance_m)
        if dd <= c["nocoord_ring_m"] and name_sim >= c["nocoord_name_sim"]:
            return Match("confirmed", name_sim, name_sim, dd)
        if dd <= 2 * c["nocoord_ring_m"] and name_sim >= 0.7:
            return Match("probable", name_sim, name_sim, dd)
    return Match(similar.level, name_sim, name_sim, None)


def merge(primary: Candidate, other: Candidate) -> Candidate:
    """Fusionne `other` dans `primary` (ordre de priorité : primary garde son nom, son identité publique et ses coordonnées si valides).
    Les alias et identifiants externes s'additionnent ; la provenance est conservée dans `sources`."""
    names = [n for n in [other.name, *other.aliases] if n and n != primary.name]
    primary.aliases = list(dict.fromkeys([*primary.aliases, *names]))
    primary.sources = list(dict.fromkeys([*primary.sources, *other.sources]))
    primary.external_ids = {**other.external_ids, **primary.external_ids}
    if not primary.has_coords and other.has_coords:
        primary.lat, primary.lon = other.lat, other.lon
    for f in ("secondary", "city", "region", "country", "category", "attribution"):
        if not getattr(primary, f) and getattr(other, f):
            setattr(primary, f, getattr(other, f))
    if primary.distance_m is None:
        primary.distance_m = other.distance_m
    if other.status == "verified" or (other.status == "auto_validated" and primary.status not in ("verified",)):
        primary.status = other.status
    primary.internal_id = primary.internal_id or other.internal_id
    primary.confidence = max(primary.confidence, other.confidence)
    primary.rank_prior = max([x for x in (primary.rank_prior, other.rank_prior) if x is not None], default=None)
    primary.extra = {**other.extra, **primary.extra}
    return primary


def _priority(c: Candidate) -> tuple:
    # Priorité stricte aux sources disposant déjà de coordonnées valides (internal > osm > overture > tomtom > google) ;
    # aucune préférence biaisée vers Google, afin de conserver la géométrie vérifiée et éviter un aller-retour Place Details inutile.
    coord_rank = 0 if c.has_coords else 1
    src_rank = _GEO_PRIORITY.index(c.provider) if c.provider in _GEO_PRIORITY else len(_GEO_PRIORITY)
    return (coord_rank, src_rank)


def cluster_with_trace(candidates) -> tuple:
    """Regroupe les doublons CONFIRMÉS et retourne `(clusters, probables, merges_trace)` sans modifier les entrées en place."""
    clusters, probables, merges_trace = [], [], []
    for cand in sorted(candidates, key=_priority):
        target = None
        matched = None
        for c in clusters:
            m = classify(c, cand)
            if m.level == "confirmed":
                target = c
                matched = m
                break
            if m.level == "probable":
                probables.append((c, cand, m))
        if target is None:
            clusters.append(Candidate.from_dict(cand.to_dict()))
        else:
            merge(target, cand)
            merges_trace.append({
                "primary": f"{target.provider}:{target.source_id}",
                "merged": f"{cand.provider}:{cand.source_id}",
                "name": target.name,
                "score": round(matched.score, 3),
                "dist_m": None if matched.dist_m is None else round(matched.dist_m, 1),
            })
    return clusters, probables, merges_trace


def cluster(candidates):
    """Regroupe les doublons CONFIRMÉS. Renvoie (lieux fusionnés, paires probables [(a, b, Match)]). Les entrées ne sont pas modifiées en place."""
    clusters, probables, _trace = cluster_with_trace(candidates)
    return clusters, probables
