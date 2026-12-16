"""
Résolution « Où suis-je ? » : combine Geocoding (rue, quartier, ville) et Places (établissements proches)
pour produire UN libellé fiable pour la position actuelle. Aucune donnée inventée.

Ordre de priorité (GPS.md / demande utilisateur) :
  1. établissement connu, SI sa distance à la position est compatible avec la précision GPS ;
  2. numéro + nom de la rue ;
  3. (supprimé) un quartier SANS rue n'est jamais affiché : trop imprécis, il induit en erreur ;
  4. ville (+ gouvernorat), approximatif ;
  5. coordonnées (le mobile affiche alors les coordonnées, jamais un nom inventé).

Critères de choix de l'établissement (expliqués dans `criteria`) :
  - on ignore tout établissement si la précision GPS est > 40 m (position trop incertaine pour nommer un lieu) ;
  - distance maximale admise = 1,5 × précision, bornée entre 20 m et 40 m ;
  - parmi les candidats admis, le plus proche l'emporte ; un établissement plus loin est écarté même s'il est « connu ».
"""
import logging
from django.conf import settings

from apps.geo.errors import GeoNotConfigured
from apps.geo.services import geocoding, places
from domain.exceptions import TaxiMException

logger = logging.getLogger(__name__)

MAX_ACCURACY_FOR_PLACE_M = 40
MIN_MATCH_M, MAX_MATCH_M = 20, 40
NEARBY_RADIUS_M = 60


def place_match_limit(accuracy_m):
    """Distance maximale (m) entre la position et l'établissement pour le proposer ; None si la précision l'interdit."""
    if accuracy_m is None or accuracy_m > MAX_ACCURACY_FOR_PLACE_M:
        return None
    return max(MIN_MATCH_M, min(MAX_MATCH_M, 1.5 * accuracy_m))


def _join(*parts):
    return ", ".join(p for p in parts if p)


def locate(lat, lon, accuracy_m=None):
    lat, lon = geocoding.validate_coords(lat, lon)
    criteria, errors = [], []

    address = None
    try:
        address = geocoding.reverse_geocode(lat, lon)
    except GeoNotConfigured:
        raise
    except TaxiMException as e:
        errors.append(e)
        criteria.append(f"géocodage indisponible ({e.error_code})")

    limit = place_match_limit(accuracy_m)
    chosen = None
    if settings.GEO_PROVIDER == "osm":
        criteria.append("établissements non proposés (mode OpenStreetMap)")
    elif limit is None:
        criteria.append("précision GPS insuffisante pour nommer un établissement" if accuracy_m is not None
                        else "précision GPS inconnue : aucun établissement proposé")
    else:
        try:
            nearby = places.nearby(lat, lon, NEARBY_RADIUS_M).get("places", [])
            candidates = [p for p in nearby if p.get("name") and p.get("distance_m") is not None]
            candidates.sort(key=lambda p: p["distance_m"])
            if not candidates:
                criteria.append("aucun établissement à proximité")
            elif candidates[0]["distance_m"] <= limit:
                chosen = candidates[0]
                criteria.append(f"établissement à {chosen['distance_m']} m (limite {limit:.0f} m pour ±{accuracy_m:.0f} m)")
            else:
                criteria.append(f"établissement le plus proche à {candidates[0]['distance_m']} m > limite {limit:.0f} m : écarté")
        except TaxiMException as e:
            errors.append(e)
            criteria.append(f"Places indisponible ({e.error_code})")

    # Les deux sources ont échoué : on remonte l'erreur réelle (jamais une adresse vide sans raison).
    if address is None and chosen is None and errors:
        raise errors[0]

    street = address and address.get("street")
    street_line = None
    if street:
        number = address.get("street_number")
        street_line = f"{number} {street}" if number else street
    district = address and address.get("district")
    city = address and address.get("city")
    governorate = address and address.get("governorate")
    approximate_geocode = bool(address and address.get("approximate"))

    base = {
        "street": street, "street_number": address and address.get("street_number"),
        "district": district, "city": city, "governorate": governorate,
        "address": address and address.get("address"),
        "accuracy_m": accuracy_m, "lat": lat, "lon": lon,
    }

    if chosen:
        label = _join(chosen["name"], city)
        secondary = chosen.get("address")
        return {**base, "label": label, "secondary": secondary, "kind": "place", "place_id": chosen["place_id"],
                "distance_m": chosen["distance_m"], "approximate": False, "criteria": criteria}
    if street_line:
        return {**base, "label": _join(street_line, district if district != city else None, city), "secondary": None,
                "kind": "street", "place_id": None, "distance_m": None,
                "approximate": approximate_geocode, "criteria": criteria + ["rue fiable utilisée"]}
    # Sans rue, un quartier (polygone large côté Google, lieu le plus proche côté OSM) peut être très éloigné de la
    # position réelle (cas « Monastir Médina » vs route C100e) : on n'affiche alors que la ville, de façon approximative.
    if city:
        return {**base, "label": _join(city, governorate if governorate != city else None), "secondary": None,
                "kind": "city", "place_id": None, "distance_m": None, "approximate": True,
                "criteria": criteria + ["ville utilisée (quartier inconnu)"]}
    return {**base, "label": None, "secondary": None, "kind": "coordinates", "place_id": None, "distance_m": None,
            "approximate": True, "criteria": criteria + ["aucune adresse disponible : coordonnées"]}
