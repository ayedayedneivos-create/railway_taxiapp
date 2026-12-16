"""Extraction stricte des coordonnées de course (coding.md, priorité 1). Sans base de données."""
from unittest import TestCase

from domain.coords import extract_coords
from domain.exceptions import InvalidRideLocation


class ExtractCoordsTests(TestCase):
    def test_accepts_all_documented_formats_and_returns_lon_lat(self):
        self.assertEqual(extract_coords({"lon": 10.8097, "lat": 35.7673}), (10.8097, 35.7673))
        self.assertEqual(extract_coords({"lng": 10.8097, "lat": 35.7673}), (10.8097, 35.7673))
        self.assertEqual(extract_coords({"longitude": 10.8097, "latitude": 35.7673}), (10.8097, 35.7673))
        self.assertEqual(extract_coords({"coordinates": [10.8097, 35.7673]}), (10.8097, 35.7673))
        self.assertEqual(extract_coords({"coordinates": {"coordinates": [10.8097, 35.7673]}}), (10.8097, 35.7673))

    def test_real_gps_coordinates_are_preserved_exactly(self):
        # Une vraie position (ex. Tunis) n'est jamais remplacée ni arrondie.
        self.assertEqual(extract_coords({"lon": 10.1815, "lat": 36.8065}), (10.1815, 36.8065))

    def test_missing_coordinates_raise_instead_of_defaulting_to_monastir(self):
        for bad in (None, {}, {"label": "Départ"}, "x", [], {"coordinates": []}, {"coordinates": {"coordinates": []}}):
            with self.assertRaises(InvalidRideLocation, msg=repr(bad)):
                extract_coords(bad)

    def test_invalid_numbers_raise(self):
        for bad in ({"lon": "abc", "lat": 35.7}, {"lon": None, "lat": 35.7}, {"lon": float("nan"), "lat": 35.7},
                    {"lon": float("inf"), "lat": 35.7}):
            with self.assertRaises(InvalidRideLocation, msg=repr(bad)):
                extract_coords(bad)

    def test_null_island_and_out_of_range_raise(self):
        for bad in ({"lon": 0, "lat": 0}, {"lon": 10.8, "lat": 95}, {"lon": 190, "lat": 35.7}):
            with self.assertRaises(InvalidRideLocation, msg=repr(bad)):
                extract_coords(bad)

    def test_swapped_lat_lon_is_rejected(self):
        # lat/lon inversés (35.7 en longitude, 10.8 en latitude) : hors Tunisie → refusé, pas « corrigé » en silence.
        with self.assertRaises(InvalidRideLocation):
            extract_coords({"lon": 35.7, "lat": 10.8})

    def test_outside_service_area_raises(self):
        with self.assertRaises(InvalidRideLocation) as ctx:
            extract_coords({"lon": 2.35, "lat": 48.85})  # Paris
        self.assertEqual(ctx.exception.detail["reason"], "outside_service_area")

    def test_error_is_explicit_and_asks_user_to_choose_pickup(self):
        with self.assertRaises(InvalidRideLocation) as ctx:
            extract_coords({}, "origin")
        self.assertEqual(ctx.exception.http_status, 400)
        self.assertEqual(ctx.exception.error_code, "INVALID_RIDE_LOCATION")
        self.assertIn("Choisissez votre point de départ", ctx.exception.message)
        self.assertEqual(ctx.exception.detail["field"], "origin")

    def test_destination_message_differs(self):
        with self.assertRaises(InvalidRideLocation) as ctx:
            extract_coords({}, "destination")
        self.assertIn("destination", ctx.exception.message.lower())
        self.assertEqual(ctx.exception.detail["field"], "destination")
