"""Choix du libellé de la position actuelle (apps.geo.services.locate) — sources Google SIMULÉES, aucun coût."""
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings

from apps.geo.errors import GeoProviderDenied, GeoQuotaExceeded
from apps.geo.services import locate as L

LAT, LON = 35.7673, 10.8097


def addr(street="Avenue Habib Bourguiba", number="12", district="Skanès", city="Monastir", gov="Monastir", approx=False):
    return {"address": "x", "street": street, "street_number": number if street else None, "district": district,
            "city": city, "governorate": gov, "approximate": approx, "location_type": "ROOFTOP", "lat": LAT, "lon": LON}


def place(name="Cardio Gym", dist=12, pid="p1"):
    return {"place_id": pid, "name": name, "address": "Av. X", "lat": LAT, "lon": LON, "distance_m": dist}


def run(address=None, nearby=None, accuracy=9, address_exc=None, nearby_exc=None):
    with patch.object(L.geocoding, "reverse_geocode", side_effect=address_exc, return_value=address) as g, \
         patch.object(L.places, "nearby", side_effect=nearby_exc, return_value={"places": nearby or []}) as n:
        out = L.locate(LAT, LON, accuracy)
        return out, g, n


@override_settings(GEO_PROVIDER="google")
class PlaceMatchLimitTests(SimpleTestCase):
    def test_limit_depends_on_accuracy(self):
        self.assertEqual(L.place_match_limit(9), 20)     # 1,5 × 9 = 13,5 → plancher 20 m
        self.assertEqual(L.place_match_limit(20), 30)    # 1,5 × 20
        self.assertEqual(L.place_match_limit(40), 40)    # plafond 40 m
        self.assertIsNone(L.place_match_limit(41))       # trop imprécis : aucun établissement
        self.assertIsNone(L.place_match_limit(None))     # précision inconnue


@override_settings(GEO_PROVIDER="google")
class PriorityOrderTests(SimpleTestCase):
    def test_1_close_place_wins_and_is_exact(self):
        out, _, _ = run(addr(), [place(dist=12)])
        self.assertEqual(out["kind"], "place")
        self.assertEqual(out["label"], "Cardio Gym, Monastir")
        self.assertEqual(out["place_id"], "p1")
        self.assertFalse(out["approximate"])

    def test_far_place_is_rejected_even_if_famous(self):
        out, _, _ = run(addr(), [place(name="Hôtel Célèbre", dist=85)])
        self.assertEqual(out["kind"], "street")
        self.assertNotIn("Hôtel", out["label"])
        self.assertTrue(any("écarté" in c for c in out["criteria"]))

    def test_nearest_of_several_places_is_chosen(self):
        out, _, _ = run(addr(), [place("Loin", 30, "a"), place("Proche", 8, "b"), place("Moyen", 18, "c")])
        self.assertEqual(out["place_id"], "b")

    def test_2_street_with_number(self):
        out, _, _ = run(addr(), [])
        self.assertEqual(out["kind"], "street")
        self.assertEqual(out["label"], "12 Avenue Habib Bourguiba, Skanès, Monastir")

    def test_2_street_without_number_invents_none(self):
        out, _, _ = run(addr(number=None), [])
        self.assertEqual(out["label"], "Avenue Habib Bourguiba, Skanès, Monastir")

    def test_3_district_without_street_is_never_displayed(self):
        # Cas réel « Monastir Médina » : un quartier sans rue peut être à des km de la position → ville seule, approximatif.
        out, _, _ = run(addr(street=None, approx=True), [])
        self.assertEqual(out["kind"], "city")
        self.assertNotIn("Skanès", out["label"])
        self.assertTrue(out["approximate"])

    def test_4_city_and_governorate_when_nothing_else(self):
        out, _, _ = run(addr(street=None, district=None, gov="Gouvernorat de Monastir", approx=True), [])
        self.assertEqual(out["kind"], "city")
        self.assertEqual(out["label"], "Monastir, Gouvernorat de Monastir")

    def test_5_coordinates_when_google_knows_nothing(self):
        out, _, _ = run({"address": None, "street": None, "street_number": None, "district": None, "city": None,
                         "governorate": None, "approximate": True, "location_type": None, "lat": LAT, "lon": LON}, [])
        self.assertEqual(out["kind"], "coordinates")
        self.assertIsNone(out["label"])   # le mobile affiche les coordonnées : aucun nom inventé


@override_settings(GEO_PROVIDER="google")
class AccuracyTests(SimpleTestCase):
    def test_poor_accuracy_never_names_a_place(self):
        out, _, n = run(addr(), [place(dist=5)], accuracy=80)
        self.assertEqual(out["kind"], "street")
        n.assert_not_called()   # économie d'un appel Places inutile

    def test_unknown_accuracy_never_names_a_place(self):
        out, _, n = run(addr(), [place(dist=5)], accuracy=None)
        self.assertEqual(out["kind"], "street")
        n.assert_not_called()

    def test_gps_9m_with_place_at_15m_is_accepted_but_at_25m_is_not(self):
        self.assertEqual(run(addr(), [place(dist=15)], accuracy=9)[0]["kind"], "place")
        self.assertEqual(run(addr(), [place(dist=25)], accuracy=9)[0]["kind"], "street")


@override_settings(GEO_PROVIDER="google")
class FailureTests(SimpleTestCase):
    def test_places_down_but_geocoding_ok_still_gives_a_street(self):
        out, _, _ = run(addr(), nearby_exc=GeoProviderDenied("x"))
        self.assertEqual(out["kind"], "street")
        self.assertTrue(any("Places indisponible" in c for c in out["criteria"]))

    def test_geocoding_down_but_places_ok_gives_the_place(self):
        out, _, _ = run(None, [place(dist=10)], address_exc=GeoProviderDenied("x"))
        self.assertEqual(out["kind"], "place")
        self.assertEqual(out["label"], "Cardio Gym")   # ville inconnue : rien d'inventé

    def test_billing_disabled_everywhere_raises_the_real_error_not_an_empty_address(self):
        with self.assertRaises(GeoProviderDenied):
            run(None, address_exc=GeoProviderDenied("billing"), nearby_exc=GeoProviderDenied("billing"))

    def test_quota_error_is_propagated(self):
        with self.assertRaises(GeoQuotaExceeded):
            run(None, address_exc=GeoQuotaExceeded("q"), nearby_exc=GeoQuotaExceeded("q"))

    def test_zero_results_everywhere_is_coordinates_not_an_error(self):
        empty = {"address": None, "street": None, "street_number": None, "district": None, "city": None,
                 "governorate": None, "approximate": True, "location_type": None, "lat": LAT, "lon": LON}
        out, _, _ = run(empty, [])
        self.assertEqual(out["kind"], "coordinates")

    def test_coordinates_outside_tunisia_rejected(self):
        from apps.geo.errors import GeoInvalidParams
        with self.assertRaises(GeoInvalidParams):
            L.locate(48.85, 2.35, 9)
