"""Confiance et validation automatique des lieux de la base interne.

Principe : une information n'est pas correcte parce qu'UNE source l'a renvoyée. La confiance combine les sources indépendantes
(probabiliste : 1 − Π(1 − poids·confiance_source)), puis des pénalités de cohérence. La publication automatique (`auto_validated`) exige
une confiance élevée ET au moins `auto_validate_min_sources` sources indépendantes ; `verified` et `rejected` sont des décisions
manuelles que l'automatisme ne remplace jamais. Un lieu ambigu, mal localisé ou contradictoire reste `candidate`.
"""
from apps.geo.engine.config import cfg
from apps.geo.engine.models import haversine_m, valid_coords

MANUAL_STATUSES = ("verified", "rejected")


def evaluate(doc: dict):
    """(confiance 0..1, statut, drapeaux) d'un document `maps_places`. Fonction pure : ne modifie pas le document."""
    t = cfg()["trust"]
    flags = []
    status = doc.get("status") or "candidate"
    loc = (doc.get("location") or {}).get("coordinates") or [None, None]
    if not valid_coords(loc[1], loc[0]):
        return 0.0, "rejected" if status not in MANUAL_STATUSES else status, ["invalid_coordinates"]
    if len((doc.get("name") or "").strip()) < t["min_name_len"]:
        return 0.0, "rejected" if status not in MANUAL_STATUSES else status, ["invalid_name"]

    sources = doc.get("sources") or []
    providers = {s.get("provider") for s in sources} | set(doc.get("corroborated_by") or [])
    miss = 1.0
    for s in sources:
        miss *= 1.0 - t["source_weight"] * float(s.get("confidence", 0.5))
    for extra in set(doc.get("corroborated_by") or []) - {s.get("provider") for s in sources}:
        miss *= 1.0 - t["source_weight"] * 0.7          # source externe ayant retrouvé le même lieu (sans que ses données soient conservées)
    conf = 1.0 - miss

    pts = [(s["lat"], s["lon"]) for s in sources if valid_coords(s.get("lat"), s.get("lon"))]
    if len(pts) >= 2 and max(haversine_m(*pts[0], *p) for p in pts[1:]) > t["coord_mismatch_m"]:
        flags.append("coordinates_disagree")
        conf -= t["coord_mismatch_penalty"]
    if not doc.get("category"):
        flags.append("no_category")
        conf -= 0.05
    if doc.get("availability") == "closed":
        flags.append("closed")
    conf = max(0.0, min(1.0, conf))

    if status in MANUAL_STATUSES:
        return conf, status, flags
    if doc.get("availability") == "closed":
        return conf, "stale", flags
    if "coordinates_disagree" in flags:
        return conf, "candidate", flags            # contradictoire : jamais publié automatiquement
    n = len(providers - {None})
    if (conf >= t["auto_validate_confidence"] and n >= t["auto_validate_min_sources"]) or conf >= t["single_source_confidence"]:
        return conf, "auto_validated", flags
    return conf, "candidate", flags
