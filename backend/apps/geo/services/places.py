"""Places API (New) : autocomplétion, détails, lieux proches. Réponses reconstruites champ par champ."""
import hashlib
import logging
import math
import re
import time
from django.conf import settings
from django.core.cache import cache
from apps.geo.services.google_http import call_google
from apps.geo.validation import haversine_m
from domain.exceptions import TaxiMException

logger = logging.getLogger(__name__)

BASE = "https://places.googleapis.com/v1"
BIAS_RADIUS_M = 30_000  # priorité aux lieux proches de l'utilisateur
# Zone « locale » autour de la position réelle. Le simple biais ci-dessus n'est qu'une préférence : mesuré sur Google, pour
# « Rond-point 3 Août » depuis Monastir il ne renvoie AUCUN lieu de Monastir (seulement des rues à Djedeida et La Goulette), et
# pour « pharmacie » il renvoie des pharmacies de Sousse (17 à 21 km) avant celles de Monastir (1 à 2 km). Une requête complémentaire
# restreinte à cette zone (locationRestriction) est donc faite quand Google n'a pas assez de lieux proches. Rayon de 10 km : à 30 km
# Google remet en tête des lieux « connus » éloignés (Sousse) ; à 10 km il renvoie bien les lieux de la ville de l'utilisateur.
LOCAL_RADIUS_M = 10_000
LOCAL_MIN_KNOWN = 3  # en dessous de ce nombre de lieux proches (distance connue), la requête locale est lancée
_AC_FIELD_MASK = ("suggestions.placePrediction.placeId,suggestions.placePrediction.text,"
                  "suggestions.placePrediction.structuredFormat,suggestions.placePrediction.distanceMeters,"
                  "suggestions.placePrediction.types")


_ARABIC_RE = re.compile(r"[\u0600-\u06FF]")


def _predictions(base, lat, lon, session, *, local_only, attempts=2, timeout=None):
    """Un appel Google Places Autocomplete (New) → suggestions normalisées, dans l'ordre de Google.
    local_only=False : biais de position (recherche partout en Tunisie). local_only=True : restreint à la zone locale."""
    body = dict(base)
    if lat is not None and lon is not None:
        circle = {"circle": {"center": {"latitude": lat, "longitude": lon}, "radius": LOCAL_RADIUS_M if local_only else BIAS_RADIUS_M}}
        body["locationRestriction" if local_only else "locationBias"] = circle
        body["origin"] = {"latitude": lat, "longitude": lon}
    if session:
        body["sessionToken"] = session
    data = call_google("POST", f"{BASE}/places:autocomplete", json_body=body, field_mask=_AC_FIELD_MASK, attempts=attempts, timeout=timeout)
    out = []
    for s in data.get("suggestions", []):
        p = s.get("placePrediction") or {}
        if not p.get("placeId"):
            continue
        sf = p.get("structuredFormat") or {}
        out.append({
            "place_id": p["placeId"],
            "main_text": (sf.get("mainText") or {}).get("text") or (p.get("text") or {}).get("text"),
            "secondary_text": (sf.get("secondaryText") or {}).get("text"),
            "distance_m": p.get("distanceMeters"),
            "types": list(p.get("types") or []),   # nature du lieu (bank, route, locality…) : sert au classement du Maps Engine
            "lat": None, "lon": None, "provider": "google",  # coordonnées via /places/<id> (détails)
        })
    return out


def _distance_band(distance_m):
    """Tranche de distance « doublante » (≤1 km → 0, ≤2 km → 1, ≤4 km → 2, …) : pour les lieux au-delà de la zone locale, un lieu ne passe
    devant un autre que s'il est nettement plus proche ; sinon l'ordre de pertinence de Google est conservé."""
    km = distance_m / 1000
    return 0 if km <= 1 else math.ceil(math.log2(km))


def _rank_by_proximity(suggestions, local_ids):
    """Classement géographique complémentaire (Google ne garantit pas l'ordre par distance).

    1. Lieux de la zone locale (≤ LOCAL_RADIUS_M) à distance connue : du plus proche au plus éloigné.
    2. Lieux sans distance MAIS renvoyés par la requête restreinte à la zone (donc dans la zone, garanti par Google).
    3. Lieux au-delà de la zone, à distance connue : par tranches de distance, pertinence de Google conservée dans une tranche
       (la destination volontairement lointaine reste accessible et son meilleur résultat reste en tête).
    4. Lieux sans distance et sans garantie de zone : à la suite, dans l'ordre de Google.
    Aucune distance n'est inventée : `distance_m` reste celle de Google (None si inconnue). Aucun résultat n'est supprimé."""
    def key(item):
        idx, s = item
        d = s.get("distance_m")
        if d is not None:
            return (0, d, idx) if d <= LOCAL_RADIUS_M else (2, _distance_band(d), idx)
        return (1, 0, idx) if s["place_id"] in local_ids else (3, 0, idx)

    return [s for _, s in sorted(enumerate(suggestions), key=key)]


def autocomplete(q, lat=None, lon=None, session=None, region_codes=None, *, attempts=2, local_budget_s=None, timeout=None,
                 allow_local_restriction=True):
    """Suggestions Google Places API (New) — fournisseur UNIQUE de la recherche de lieux (Photon retiré).

    Les coordonnées d'un lieu sont obtenues au choix, via `details` (même jeton de session : une seule facturation de session).
    Si Google refuse (clé, API non activée, facturation, quota), l'erreur réelle est renvoyée : aucun repli, aucune donnée inventée.

    Avec une position réelle : les résultats sont classés par proximité (voir _rank_by_proximity). Sans position : ordre de Google,
    aucun biais, aucune coordonnée inventée.
    """
    has_pos = lat is not None and lon is not None
    # Cellule de position d'environ 110 m : les distances et le classement mis en cache restent justes pour ce voisinage.
    pos_key = f"{lat:.3f}:{lon:.3f}" if has_pos else "none"
    regions = ["tn"] if region_codes is None else [r.lower() for r in region_codes if r and r != "*"]
    reg_suffix = "" if region_codes is None else f":{','.join(regions) or 'all'}"
    loc_suffix = "" if allow_local_restriction else ":noloc"
    # Clé sans espace ni caractère interdit par Memcached (élimine CacheKeyWarning sur les requêtes multi-mots).
    q_hash = hashlib.sha1(q.strip().lower().encode("utf-8")).hexdigest()[:16]
    ck = f"geo:ac:{q_hash}:{pos_key}{reg_suffix}{loc_suffix}"
    # Le cache sert AUSSI quand un jeton de session est présent : le quota Google d'autocomplétion est limité (100 requêtes/jour
    # constaté sur ce projet) et l'application envoie toujours un jeton. Une réponse en cache évite un appel Google ; le choix du
    # lieu (details) garde son jeton de session.
    hit = cache.get(ck)
    if hit is not None:
        return hit
    # Langue des libellés : arabe si la saisie est en arabe, français sinon.
    base = {"input": q, "languageCode": "ar" if _ARABIC_RE.search(q) else "fr"}
    if regions:
        base["includedRegionCodes"] = regions
    t_start = time.monotonic()
    local_failed = False
    out = _predictions(base, lat, lon, session, local_only=False, attempts=attempts, timeout=timeout)
    if has_pos:
        local_ids = set()
        known_dists = [s["distance_m"] for s in out if s["distance_m"] is not None]
        known_local = sum(1 for d in known_dists if d <= LOCAL_RADIUS_M)
        all_far_destination = len(known_dists) >= 3 and min(known_dists) > 25_000
        # `local_budget_s` (recherche interactive du Maps Engine) : si la requête nationale a déjà consommé ce budget,
        # ou si la recherche vise manifestement une destination lointaine / internationale, on évite l'appel local superflu.
        in_budget = local_budget_s is None or (time.monotonic() - t_start) < local_budget_s
        if allow_local_restriction and not all_far_destination and known_local < LOCAL_MIN_KNOWN and in_budget:
            # Pas assez de lieux locaux : requête complémentaire limitée à la zone (la recherche principale, elle, reste nationale).
            try:
                local = _predictions(base, lat, lon, session, local_only=True, attempts=attempts, timeout=timeout)
            except TaxiMException:
                logger.warning("places.autocomplete: requête locale indisponible, résultats de la recherche nationale conservés")
                local = []
                local_failed = True
            local_ids = {s["place_id"] for s in local}
            known = {s["place_id"] for s in out}
            out = out + [s for s in local if s["place_id"] not in known]
        out = _rank_by_proximity(out, local_ids)
    result = {"suggestions": out, "provider": "google"}
    # Ne jamais empoisonner le cache si la requête locale complémentaire a échoué sans résultat ; TTL court (30 s) sur réponse vide saine.
    if out:
        cache.set(ck, result, 600)
    elif not local_failed:
        cache.set(ck, result, 30)
    return result


def search_text(q, lat=None, lon=None, region_codes=None, *, attempts=1, timeout=None, limit=8):
    """Recherche textuelle Google Places (New) (`places:searchText`) dédiée aux entreprises, usines et POI nommés.

    Complète `autocomplete` lorsqu'un nom d'établissement ou d'entreprise (ex. « Linpack », « ESPRIM », clinique, société)
    est absent ou incomplet en autocomplétion, en renvoyant directement coordonnées, adresse formatée et types réels.
    """
    has_pos = lat is not None and lon is not None
    pos_key = f"{lat:.3f}:{lon:.3f}" if has_pos else "none"
    regions = ["tn"] if region_codes is None else [r.lower() for r in region_codes if r and r != "*"]
    reg_suffix = "" if region_codes is None else f":{','.join(regions) or 'all'}"
    lang_code = "ar" if _ARABIC_RE.search(q or "") else "fr"
    q_hash = hashlib.sha1((q or "").strip().lower().encode("utf-8")).hexdigest()[:16]
    ck = f"geo:st:{q_hash}:{pos_key}:{lang_code}{reg_suffix}"
    hit = cache.get(ck)
    if hit is not None:
        return hit

    body = {
        "textQuery": q,
        "languageCode": lang_code,
        "maxResultCount": max(1, min(10, int(limit or 8))),
    }
    if len(regions) == 1:
        body["regionCode"] = regions[0].upper()
    if has_pos:
        body["locationBias"] = {
            "circle": {"center": {"latitude": float(lat), "longitude": float(lon)}, "radius": float(BIAS_RADIUS_M)}
        }

    data = call_google(
        "POST",
        f"{BASE}/places:searchText",
        json_body=body,
        field_mask="places.id,places.displayName,places.formattedAddress,places.location,places.types,places.primaryType",
        attempts=attempts,
        timeout=timeout,
    )
    items = []
    for p in data.get("places", []):
        if not isinstance(p, dict) or not p.get("id"):
            continue
        item = _place(p, lat, lon)
        if not item.get("name"):
            continue
        item["types"] = list(p.get("types") or [])
        item["primary_type"] = p.get("primaryType")
        items.append(item)
    result = {"places": items, "provider": "google"}
    if items:
        cache.set(ck, result, 600)
    return result


def _place(p, lat=None, lon=None):
    loc = p.get("location") or {}
    plat, plon = loc.get("latitude"), loc.get("longitude")
    item = {
        "place_id": p.get("id"),
        "name": (p.get("displayName") or {}).get("text"),
        "address": p.get("formattedAddress"),
        "lat": plat, "lon": plon,
    }
    if lat is not None and plat is not None and plon is not None:
        item["distance_m"] = round(haversine_m(lat, lon, plat, plon))
    return item


def details(place_id, session=None):
    ck = f"geo:pd:{place_id}"
    hit = cache.get(ck)
    if hit is not None:
        return hit
    params = {"languageCode": "fr"}
    if session:
        params["sessionToken"] = session
    data = call_google("GET", f"{BASE}/places/{place_id}", params=params,
                       field_mask="id,displayName,formattedAddress,location")
    result = _place(data)
    if result["lat"] is None or result["lon"] is None:
        # Un lieu sans coordonnées est inutilisable comme destination : jamais de coordonnées par défaut.
        return {"place_id": place_id, "name": result["name"], "address": result["address"], "lat": None, "lon": None}
    cache.set(ck, result, 24 * 3600)
    return result


def nearby(lat, lon, radius):
    if settings.GEO_PROVIDER == "osm":
        return {"places": [], "provider": "osm"}   # établissements proches : non fournis en mode OpenStreetMap
    ck = f"geo:nb:{lat:.4f}:{lon:.4f}:{int(radius)}"
    hit = cache.get(ck)
    if hit is not None:
        return hit
    body = {
        "locationRestriction": {"circle": {"center": {"latitude": lat, "longitude": lon}, "radius": radius}},
        "rankPreference": "DISTANCE", "maxResultCount": 5, "languageCode": "fr", "regionCode": "TN",
    }
    data = call_google("POST", f"{BASE}/places:searchNearby", json_body=body,
                       field_mask="places.id,places.displayName,places.formattedAddress,places.location")
    result = {"places": [_place(p, lat, lon) for p in data.get("places", []) if p.get("id")]}
    cache.set(ck, result, 3600)
    return result


def search_nearby_global(lat, lon, radius_m, *, limit=10, lang="fr", attempts=1, timeout=None):
    """Découverte internationale Google Places Nearby (New) pour le Maps Engine.

    Contrairement à `nearby()` (réservé à locate.py / ≤200 m / TN), cette fonction :
    - n'impose aucun regionCode pays ;
    - utilise `locationRestriction.circle` + `rankPreference: DISTANCE` ;
    - fonctionne quelle que soit la valeur de `GEO_PROVIDER` dès lors que Google Places est configuré ;
    - renvoie les types Google pour la normalisation et le filtrage du Maps Engine.
    """
    max_results = max(1, min(20, int(limit or 10)))
    rad = max(50.0, min(50_000.0, float(radius_m)))
    lang_code = "ar" if str(lang or "").lower().startswith("ar") else "fr"
    ck = f"geo:nbg:{lat:.3f}:{lon:.3f}:{int(rad)}:{max_results}:{lang_code}"
    hit = cache.get(ck)
    if hit is not None:
        return hit
    body = {
        "locationRestriction": {"circle": {"center": {"latitude": float(lat), "longitude": float(lon)}, "radius": rad}},
        "rankPreference": "DISTANCE",
        "maxResultCount": max_results,
        "languageCode": lang_code,
    }
    data = call_google(
        "POST",
        f"{BASE}/places:searchNearby",
        json_body=body,
        field_mask="places.id,places.displayName,places.formattedAddress,places.location,places.types,places.primaryType",
        attempts=attempts,
        timeout=timeout,
    )
    items = []
    for p in data.get("places", []):
        if not p.get("id"):
            continue
        item = _place(p, lat, lon)
        item["types"] = list(p.get("types") or [])
        item["primary_type"] = p.get("primaryType")
        items.append(item)
    result = {"places": items, "provider": "google"}
    cache.set(ck, result, 300 if items else 30)
    return result
