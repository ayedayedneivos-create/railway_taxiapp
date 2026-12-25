"""Classement des résultats multi-sources — scoring documenté, centralisé et testable.

Critères (poids dans `config.DEFAULTS["ranking"]`, détail par résultat dans `extra["score_parts"]`) :
- text        : exactitude / similarité du nom, alias, marque (Zitouna = الزيتونة = مصرف الزيتونة = Zitouna Bank), translittération, fautes.
                Le « noyau » de la saisie (sans mot de catégorie ni lieu : « biat bank monastir » → « biat ») est comparé au nom.
                Si une marque est explicitement demandée (ex. Zitouna, BIAT, Amen), un établissement d'une AUTRE marque ou sans lien
                avec cette marque ne peut pas masquer son écart via le `rank_prior` d'une source.
- category    : adéquation nature de l'entité ↔ intention. « بنك … » = une banque : une rue ou un quartier ne peut pas être une banque
                (sa pertinence textuelle est fortement réduite, il n'est jamais supprimé) ; un établissement d'une autre catégorie est légèrement réduit.
- distance    : proximité GPS, en décroissance douce ; JAMAIS un filtre ni un rayon fixe. Elle est pondérée par la pertinence
                (un résultat sans rapport avec la saisie ne monte pas parce qu'il est proche).
- locality    : localité explicitement saisie (« banque zitouna tunis »). Elle est déduite des adresses réellement renvoyées par les sources
                (aucune ville codée en dur) ; quand elle est reconnue, le poids de la position GPS est réduit : la destination demandée prime.
- quality / validation / source / rank_prior : fiabilité de la donnée, corroboration entre sources, statut de validation interne, ordre de la source.
"""
import re
from apps.geo.engine import lexicon as L
from apps.geo.engine import text as T
from apps.geo.engine.config import cfg
from apps.geo.engine.models import Candidate, SearchQuery

_STATUS_BONUS = {"verified": 1.0, "auto_validated": 0.7}
_ADDR_SPLIT_RE = re.compile(r"[,،]")
_TIER_MULT = {0: 1.0, 1: 0.75, 2: 0.55, 3: 0.25}


def _locality_tokens(c: Candidate) -> tuple:
    """Sépare les jetons de localité réelle (ville / région / segments non-voie) des jetons présents seulement dans un nom de rue
    (ex. « Route de Tunis, Sfax » a pour ville « Sfax » et NON « Tunis »)."""
    primary_parts = [x for x in (c.city, c.region) if x]
    secondary_street_parts = []
    if c.secondary:
        segs = [s.strip() for s in _ADDR_SPLIT_RE.split(c.secondary) if s.strip()]
        if c.city or c.region:
            # Ville/région déjà structurées : le reste de `secondary` est surtout la rue (poids faible pour la localité).
            secondary_street_parts.extend(segs)
        else:
            # Source sans `city` structuré (Google : « Rue, Ville, Pays » ou « Ville, Pays ») :
            # - le premier segment s'il commence par un mot de voie (« Route de Tunis, Sfax ») va en secondaire ;
            # - le dernier segment lorsqu'il y a au moins 2 segments est le PAYS (« Monastir, Tunisie », « المنستير، تونس ») :
            #   il va en secondaire pour que la recherche d'une ville (« Tunis » / « تونس ») ne confonde jamais pays et capitale.
            for idx, seg in enumerate(segs):
                seg_toks = T.tokens(T.normalize(seg))
                is_leading_street = idx == 0 and len(segs) >= 2 and seg_toks and seg_toks[0] in L.STREET_WORDS
                is_trailing_country = idx == len(segs) - 1 and len(segs) >= 2
                if is_leading_street or is_trailing_country:
                    secondary_street_parts.append(seg)
                else:
                    primary_parts.append(seg)
    primary = _with_stripped_articles(set(T.tokens(T.normalize(" ".join(primary_parts)))))
    street_only = _with_stripped_articles(set(T.tokens(T.normalize(" ".join(secondary_street_parts))))) - primary
    return primary, street_only


def distance_score(d_m, half_km: float) -> float:
    if d_m is None:
        return 0.0
    return 1.0 / (1.0 + (d_m / 1000.0) / half_km)


def _with_stripped_articles(tokens) -> set:
    out = set(tokens)
    out.update(t[2:] for t in tokens if t.startswith("ال") and len(t) > 3)
    return out


def _tok_in(tok: str, toks, *, allow_prefix: bool = True) -> bool:
    """Le mot saisi correspond-il à l'un des mots du lieu (exact, préfixe optionnel, faute de frappe, translittération) ?
    Note : pour une localité (`allow_prefix=False`), on refuse le préfixe afin que « Tunis » ne corresponde JAMAIS à « Tunisie »
    (présent dans l'adresse Google de TOUTES les villes tunisiennes : « Monastir, Tunisie »)."""
    sk = T.skeleton(tok)
    for n in toks:
        if n == tok:
            return True
        if allow_prefix and len(tok) >= 3 and len(n) >= 3 and n.startswith(tok):
            return True
        if len(tok) >= 4 and T._ratio(tok, n) >= (0.90 if not allow_prefix else 0.85):
            return True
        if sk and T.has_arabic(tok) != T.has_arabic(n) and T.skeleton(n) == sk:
            return True
    return False


def _matches_subtype(c: Candidate, subtype_key: str) -> bool:
    spec = L.SUBTYPES.get(subtype_key)
    if not spec:
        return False
    blob = T.normalize(" ".join(x for x in (c.name, c.secondary, c.category, *(c.aliases or [])) if x))
    return any(tag in blob for tag in spec["cand_tags"])


def analyse(c: Candidate, q: SearchQuery) -> dict:
    """Mise en correspondance saisie ↔ lieu : mots du noyau, marques, domaine métier, localité, sous-types et nature du lieu."""
    it = q.intent
    names = c.name_norms()
    name_toks = _with_stripped_articles({t for n in names for t in T.tokens(n)})
    name_brands = set()
    for n in names:
        name_brands.update(L.brands_in_text(n))

    first = names[0] if names else ""
    kind = L.candidate_kind(c.category, first)
    cat = it.category
    requested_brands = set(it.brands.values())
    name_has_cat_word = bool(cat) and any(w in name_toks for w in (x for ph in L.CATEGORIES[cat]["words"] for x in ph.split()))

    if cat:
        if L.category_matches(cat, c.category):
            fit = 1.0
        elif kind in ("street", "area"):
            fit = -1.0
        elif kind == "poi":
            fit = -0.3
        else:
            fit = 0.6 if name_has_cat_word else 0.0
    elif requested_brands and kind in ("street", "area"):
        # Marque reconnue (ex. « Zitouna » / « BIAT ») : une rue homonyme est hors sujet par rapport à un POI de marque.
        fit = -0.8
    elif it.street:
        if kind == "street":
            fit = 1.0
        elif kind == "poi":
            fit = -0.4
        else:
            fit = 0.2
    else:
        fit = 0.0

    matched, leftover = [], []
    for t in it.core_tokens:
        b = it.brands.get(t)
        if b:
            # Pour une marque explicitement demandée, on exige la reconnaissance de la marque elle-même (jamais un simple préfixe sur une rue).
            is_match = (b in name_brands) and kind not in ("street", "area")
        else:
            is_match = _tok_in(t, name_toks)
        (matched if is_match else leftover).append(t)

    loc_primary, loc_street = _locality_tokens(c)
    loc_matched_primary = [t for t in leftover if _tok_in(t, loc_primary, allow_prefix=False)]
    loc_matched_street = [t for t in leftover if t not in loc_matched_primary and _tok_in(t, loc_street, allow_prefix=False)]
    loc_matched = loc_matched_primary + loc_matched_street
    unmatched = [t for t in leftover if t not in loc_matched]
    effective = len(matched) + len(unmatched)
    loc_score = 0.0
    if loc_matched and not unmatched:
        loc_score = 1.0 if loc_matched_primary else 0.35

    brand_hit = bool(requested_brands & name_brands) and kind not in ("street", "area")
    brand_missing = bool(requested_brands) and not brand_hit
    conflicting_brand = brand_missing and bool(name_brands - requested_brands)
    domain_conflict = any(L.entity_domain_conflict(it, n, c.category) for n in (names or [""]))
    subtype_match = any(_matches_subtype(c, st) for st in getattr(it, "subtypes", ()))

    core_text = 0.0
    if matched and effective:
        cov = len(matched) / effective
        if cov == 1.0:
            # Correspondance sémantique complète (catégorie confirmée + tous les mots/marques présents)
            core_text = 1.0 if (fit >= 0.6 or brand_hit) else 0.92
        else:
            core_text = 0.8 * cov

    return {
        "kind": kind, "fit": fit, "core_text": core_text,
        "loc_hit": loc_score >= 0.9, "loc_score": loc_score,
        "loc_matched_primary": loc_matched_primary,
        "unmatched_count": len(unmatched),
        "name_toks": name_toks,
        "has_core": bool(it.core_tokens), "name_has_cat_word": name_has_cat_word,
        "brand_hit": brand_hit, "brand_missing": brand_missing, "conflicting_brand": conflicting_brand,
        "domain_conflict": domain_conflict, "subtype_match": subtype_match,
    }


def compute_relevance(c: Candidate, q: SearchQuery, an: dict, explicit_loc: bool, explicit_loc_toks: set, r: dict) -> dict:
    """Dimension 1 : pertinence sémantique (texte, marque, domaine métier, catégorie/voie, localité explicite, sous-type) + palier."""
    base_text = T.text_score(q.norm, c.name_norms(), q.skel)
    text = max(base_text, an["core_text"])
    exact_name_hit = (base_text >= 0.90) or (an["core_text"] >= 0.92 and not an["brand_missing"])

    locality = an["loc_score"]
    if explicit_loc and explicit_loc_toks and locality < 1.0:
        if all(_tok_in(t, an["name_toks"], allow_prefix=False) for t in explicit_loc_toks):
            locality = 1.0
    loc_mismatch = explicit_loc and locality < 0.9

    # `rank_prior` d'une source ne peut JAMAIS ressusciter un résultat sans lien textuel/catégoriel, ni compenser
    # une marque absente, un conflit de domaine ou une localité manquante.
    has_genuine_basis = (
        text >= r["min_text_score"]
        or (bool(q.intent.category) and not an["has_core"] and an["fit"] >= 0)
    )
    if (
        c.rank_prior is not None
        and has_genuine_basis
        and not an["brand_missing"]
        and not an["domain_conflict"]
        and not loc_mismatch
    ):
        text = max(text, 0.7 * c.rank_prior)

    if an["domain_conflict"]:
        text *= r.get("domain_conflict_factor", 0.12)
    if an["conflicting_brand"]:
        text *= r["brand_mismatch_factor"]
    elif an["brand_missing"]:
        text *= r["brand_missing_factor"]

    cat = q.intent.category
    rel_bonus = 0.0
    if cat:
        if an["kind"] in ("street", "area"):
            text *= r["nature_mismatch_factor"]
        elif an["fit"] < 0:
            text *= r["other_category_factor"]
        elif an["fit"] >= 1.0 and (not an["has_core"] or (an["loc_hit"] and an["unmatched_count"] == 0)):
            text = max(text, 0.90 if an["loc_hit"] else 0.85)
    elif q.intent.street:
        if an["kind"] == "street":
            text = max(text, 0.85)
        elif an["kind"] == "poi":
            text *= r["other_category_factor"]
    elif q.intent.brands and an["kind"] in ("street", "area"):
        text *= r["nature_mismatch_factor"]

    if (
        exact_name_hit
        and not an["domain_conflict"]
        and not an["brand_missing"]
        and not an["conflicting_brand"]
        and not (cat and an["kind"] in ("street", "area"))
    ):
        rel_bonus += r.get("exact_match_bonus", 0.14)

    if getattr(q.intent, "subtypes", ()) and an["subtype_match"] and not an["domain_conflict"]:
        rel_bonus += r.get("subtype_bonus", 0.10)
    if getattr(q.intent, "open_now", False) and "open_now" in c.extra:
        if c.extra["open_now"] is True:
            rel_bonus += r.get("open_now_bonus", 0.12)
        elif c.extra["open_now"] is False:
            text *= r.get("closed_now_factor", 0.55)

    # Calcul du palier sémantique explicite (0 = idéal, 1 = localité manquante, 2 = catégorie/nature partielle, 3 = conflit marque/domaine/voie)
    poi_required = bool(cat or q.intent.brands)
    if an["domain_conflict"] or an["brand_missing"] or (poi_required and an["kind"] in ("street", "area")):
        tier = 3
    elif (cat and an["fit"] < 0) or (q.intent.street and an["kind"] == "poi"):
        tier = 2
    elif loc_mismatch:
        tier = 1
    else:
        tier = 0

    has_intent_fit = bool(cat or q.intent.street or q.intent.brands)
    cat_norm = max(0.0, (an["fit"] + 1.0) / 2.0) if has_intent_fit else 0.5
    relevance = min(1.35, 0.70 * text + 0.16 * cat_norm + (0.14 * locality if explicit_loc else 0.0) + rel_bonus)
    match_quality = "exact" if exact_name_hit else ("category" if (cat and not an["has_core"] and an["fit"] >= 0) else ("strong" if text >= 0.75 else "fuzzy"))
    return {
        "text": text, "locality": locality, "loc_mismatch": loc_mismatch,
        "tier": tier, "relevance": relevance, "rel_bonus": rel_bonus,
        "exact_match": exact_name_hit, "match_quality": match_quality,
    }


def compute_geo_score(c: Candidate, q: SearchQuery, text: float, explicit_loc: bool, r: dict) -> tuple:
    """Dimension 2 : proximité GPS pondérée par la pertinence (jamais de rayon bloquant ni de promotion du hors-sujet proche)."""
    dist_m = c.distance_from(q.lat, q.lon)
    dist = distance_score(dist_m, r["distance_half_km"])
    dist_term = dist * (0.35 + 0.65 * min(1.0, text))
    if explicit_loc:
        dist_term *= r["explicit_locality_distance_factor"]
    return dist_m, dist, dist_term


def compute_trust_score(c: Candidate, an: dict, loc_mismatch: bool, r: dict) -> dict:
    """Dimension 3 : fiabilité neutre vis-à-vis des fournisseurs (corroboration + confiance + statut + rang si légitime)."""
    corroboration = min(1.0, (len(set(c.sources)) - 1) * 0.5)
    quality = 0.5 * c.confidence + 0.5 * corroboration
    validation = _STATUS_BONUS.get(c.status, 0.0)
    source = max((r["source_prior"].get(s, 0.5) for s in c.sources), default=0.5)
    rp = 0.0 if (an["brand_missing"] or an["domain_conflict"] or loc_mismatch) else (c.rank_prior or 0.0)
    trust_val = 0.40 * quality + 0.25 * validation + 0.20 * source + 0.15 * rp
    return {"quality": quality, "validation": validation, "source": source, "rank_prior": rp, "trust": trust_val}


def score_candidate(c: Candidate, q: SearchQuery, explicit_loc: bool = False, explicit_loc_toks: set = None) -> float:
    r = cfg()["ranking"]
    an = c.extra.get("_analysis") or analyse(c, q)
    c.extra["_analysis"] = an

    rel = compute_relevance(c, q, an, explicit_loc, explicit_loc_toks, r)
    dist_m, dist, geo = compute_geo_score(c, q, rel["text"], explicit_loc, r)
    tr = compute_trust_score(c, an, rel["loc_mismatch"], r)

    raw_score = r.get("w_relevance", 0.58) * rel["relevance"] + r.get("w_geo", 0.30) * geo + r.get("w_trust", 0.12) * tr["trust"]
    c.score = round(raw_score * _TIER_MULT[rel["tier"]], 6)

    parts = {
        "text": rel["text"], "distance": dist, "rank_prior": tr["rank_prior"],
        "quality": tr["quality"], "validation": tr["validation"], "source": tr["source"],
        "category": an["fit"], "locality": rel["locality"],
        "relevance": rel["relevance"], "geo": geo, "trust": tr["trust"],
        "tier": float(rel["tier"]), "domain_conflict": 1.0 if an["domain_conflict"] else 0.0,
    }
    c.extra["score_parts"] = {k: round(v, 4) for k, v in parts.items()}
    c.extra["distance_m_used"] = None if dist_m is None else round(dist_m)
    c.extra["match_quality"] = rel["match_quality"]
    c.extra["proximity_band"] = (
        "unknown" if dist_m is None else ("nearby" if dist_m <= 15_000 else ("regional" if dist_m <= 50_000 else "distant"))
    )
    return c.score


def rank_with_trace(cands, q: SearchQuery, limit=None) -> tuple:
    """Classe de façon déterministe et renvoie `(ranked_list, ranking_trace)`."""
    r = cfg()["ranking"]
    for c in cands:
        c.extra["_analysis"] = analyse(c, q)
    explicit_loc_toks = set()
    for c in cands:
        an = c.extra["_analysis"]
        if an["loc_hit"] and not an["brand_missing"] and not an["domain_conflict"] and not (q.intent.category and an["kind"] in ("street", "area")):
            explicit_loc_toks.update(an["loc_matched_primary"])
    explicit_loc = bool(explicit_loc_toks)

    kept, dropped = [], []
    for c in cands:
        score_candidate(c, q, explicit_loc, explicit_loc_toks)
        t_score = c.extra["score_parts"]["text"]
        if t_score >= r["min_text_score"]:
            kept.append(c)
        else:
            dropped.append({"name": c.name, "provider": c.provider, "text": t_score, "tier": int(c.extra["score_parts"]["tier"])})

    # Priorité stricte à une correspondance de nom exacte : si au moins un candidat en palier 0 est une correspondance exacte,
    # un simple rapprochement flou (faute de frappe / quasi-homonyme ex. « Esprit » pour « Esprim ») ne peut jamais le dépasser par simple proximité.
    has_exact_tier0 = any(
        int(c.extra["score_parts"].get("tier", 0)) == 0 and c.extra.get("match_quality") == "exact"
        for c in kept
    )
    if has_exact_tier0 and q.intent.core_tokens:
        for c in kept:
            if int(c.extra["score_parts"].get("tier", 0)) == 0 and c.extra.get("match_quality") == "fuzzy":
                c.extra["score_parts"]["tier"] = 1.0
                c.score = round(c.score * _TIER_MULT[1], 6)

    def _sort_key(c: Candidate):
        d = c.distance_from(q.lat, q.lon)
        return (
            int(c.extra["score_parts"].get("tier", 0)),
            -round(c.score, 6),
            d if d is not None else 1e12,
            T.normalize(c.name),
            c.public_id(),
        )

    kept.sort(key=_sort_key)
    for c in cands:
        c.extra.pop("_analysis", None)
    final = kept[:limit] if limit else kept
    trace = {
        "explicit_locality": sorted(explicit_loc_toks),
        "input_count": len(cands),
        "kept_count": len(kept),
        "dropped_below_min_text": dropped[:15],
        "top_scores": [
            {
                "name": c.name, "provider": c.provider, "score": round(c.score, 4),
                "dist_m": c.extra.get("distance_m_used"),
                "proximity_band": c.extra.get("proximity_band"),
                "match_quality": c.extra.get("match_quality"),
                "tier": int(c.extra.get("score_parts", {}).get("tier", 0)),
                "relevance": c.extra.get("score_parts", {}).get("relevance"),
                "geo": c.extra.get("score_parts", {}).get("geo"),
                "trust": c.extra.get("score_parts", {}).get("trust"),
            }
            for c in final
        ],
    }
    return final, trace


def rank(cands, q: SearchQuery, limit=None) -> list:
    """Classe (décroissant, déterministe) et écarte le bruit textuel sans rapport avec la saisie."""
    ranked, _trace = rank_with_trace(cands, q, limit=limit)
    return ranked
