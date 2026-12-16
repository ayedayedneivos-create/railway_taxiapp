"""Géocodage inverse (apps.geo.services.geocoding) — appels Google SIMULÉS, aucun coût."""
from django.test import SimpleTestCase
from unittest.mock import patch, MagicMock

import requests
from django.core.cache import cache
from django.test import override_settings

from apps.geo.errors import GeoInvalidParams, GeoNotConfigured, GeoProviderDenied, GeoQuotaExceeded, GeoTimeout
from apps.geo.services import geocoding

FAKE_KEY = "AIzaFAKE_TEST_KEY_NOT_REAL_0000000000000"


def google_ok(types_street=True, location_type="ROOFTOP"):
    comps = [
        {"long_name": "12", "types": ["street_number"]},
        {"long_name": "Avenue Habib Bourguiba", "types": ["route"]},
        {"long_name": "Skanès", "types": ["sublocality", "political"]},
        {"long_name": "Monastir", "types": ["locality", "political"]},
        {"long_name": "Gouvernorat de Monastir", "types": ["administrative_area_level_1"]},
    ]
    if not types_street:
        comps = [c for c in comps if "route" not in c["types"] and "street_number" not in c["types"]]
    return {"status": "OK", "results": [{
        "formatted_address": "12 Avenue Habib Bourguiba, Monastir, Tunisie",
        "address_components": comps, "geometry": {"location_type": location_type}}]}


def resp(data, status_code=200):
    r = MagicMock()
    r.status_code = status_code
    r.json.return_value = data
    return r


@override_settings(GOOGLE_MAPS_SERVER_KEY=FAKE_KEY, GEO_PROVIDER="google")
class ReverseGeocodeTests(SimpleTestCase):
    def setUp(self):
        cache.clear()

    @patch("apps.geo.services.geocoding.requests.get")
    def test_extracts_street_district_city_and_coordinates(self, get):
        get.return_value = resp(google_ok())
        out = geocoding.reverse_geocode(35.7673, 10.8097)
        self.assertEqual(out["street"], "Avenue Habib Bourguiba")
        self.assertEqual(out["street_number"], "12")
        self.assertEqual(out["district"], "Skanès")
        self.assertEqual(out["city"], "Monastir")
        self.assertEqual(out["governorate"], "Gouvernorat de Monastir")
        self.assertFalse(out["approximate"])
        self.assertEqual((out["lat"], out["lon"]), (35.7673, 10.8097))

    @patch("apps.geo.services.geocoding.requests.get")
    def test_no_street_means_approximate_and_no_invented_number(self, get):
        get.return_value = resp(google_ok(types_street=False, location_type="APPROXIMATE"))
        out = geocoding.reverse_geocode(35.7673, 10.8097)
        self.assertTrue(out["approximate"])
        self.assertIsNone(out["street"])
        self.assertIsNone(out["street_number"])

    @patch("apps.geo.services.geocoding.requests.get")
    def test_zero_results_is_an_empty_answer_not_an_error(self, get):
        get.return_value = resp({"status": "ZERO_RESULTS", "results": []})
        out = geocoding.reverse_geocode(35.7673, 10.8097)
        self.assertIsNone(out["address"])
        self.assertTrue(out["approximate"])

    @patch("apps.geo.services.geocoding.requests.get")
    def test_second_identical_call_uses_cache(self, get):
        get.return_value = resp(google_ok())
        geocoding.reverse_geocode(35.7673, 10.8097)
        geocoding.reverse_geocode(35.76731, 10.80972)  # même point à ~1 m
        self.assertEqual(get.call_count, 1)

    @patch("apps.geo.services.geocoding.requests.get")
    def test_quota_error_maps_to_503(self, get):
        get.return_value = resp({"status": "OVER_QUERY_LIMIT"})
        with self.assertRaises(GeoQuotaExceeded):
            geocoding.reverse_geocode(35.7, 10.8)

    @patch("apps.geo.services.geocoding.requests.get")
    def test_denied_key_or_billing_maps_to_502_without_leaking_the_key(self, get):
        get.return_value = resp({"status": "REQUEST_DENIED",
                                 "error_message": f"The provided API key {FAKE_KEY} is invalid / billing not enabled"})
        with self.assertLogs("apps.geo.services.geocoding", level="WARNING") as logs:
            with self.assertRaises(GeoProviderDenied):
                geocoding.reverse_geocode(35.7, 10.8)
        self.assertNotIn(FAKE_KEY, "\n".join(logs.output))

    @patch("apps.geo.services.geocoding.time.sleep")
    @patch("apps.geo.services.geocoding.requests.get", side_effect=requests.Timeout())
    def test_timeout_maps_to_504_after_one_retry(self, get, _sleep):
        with self.assertRaises(GeoTimeout):
            geocoding.reverse_geocode(35.7, 10.8)
        self.assertEqual(get.call_count, 2)

    @patch("apps.geo.services.geocoding.requests.get", side_effect=requests.ConnectionError(f"https://x?key={FAKE_KEY}"))
    def test_network_error_never_logs_the_url_or_key(self, get):
        with self.assertLogs("apps.geo.services.geocoding", level="WARNING") as logs:
            with self.assertRaises(GeoProviderDenied):
                geocoding.reverse_geocode(35.7, 10.8)
        self.assertNotIn(FAKE_KEY, "\n".join(logs.output))

    def test_rejects_coordinates_outside_tunisia_and_non_numbers(self):
        for lat, lon in ((48.85, 2.35), ("abc", 10.8), (None, None), (35.7, 99)):
            with self.assertRaises(GeoInvalidParams):
                geocoding.reverse_geocode(lat, lon)

    @override_settings(GOOGLE_MAPS_SERVER_KEY="")
    def test_missing_key_raises_not_configured(self):
        with self.assertRaises(GeoNotConfigured):
            geocoding.reverse_geocode(35.7, 10.8)

    @patch("apps.geo.services.geocoding.requests.get")
    def test_key_is_sent_as_param_but_never_returned(self, get):
        get.return_value = resp(google_ok())
        out = geocoding.reverse_geocode(35.7673, 10.8097)
        self.assertEqual(get.call_args.kwargs["params"]["key"], FAKE_KEY)
        self.assertNotIn(FAKE_KEY, repr(out))


@override_settings(GOOGLE_MAPS_SERVER_KEY=FAKE_KEY, GEO_PROVIDER="google")
class MultiResultTests(SimpleTestCase):
    """Google renvoie souvent plusieurs résultats : Plus Code en tête, rue ou quartier dans les suivants."""

    def setUp(self):
        cache.clear()

    @patch("apps.geo.services.geocoding.requests.get")
    def test_plus_code_first_then_street_result_is_used(self, get):
        get.return_value = resp({"status": "OK", "results": [
            {"types": ["plus_code"], "formatted_address": "QR85+VMP Monastir", "address_components": [
                {"long_name": "QR85+VMP", "types": ["plus_code"]}, {"long_name": "Monastir", "types": ["locality"]}],
             "geometry": {"location_type": "GEOMETRIC_CENTER"}},
            {"types": ["route"], "formatted_address": "Rue de la Corniche, Monastir", "address_components": [
                {"long_name": "Rue de la Corniche", "types": ["route"]}, {"long_name": "Skanès", "types": ["sublocality_level_1"]},
                {"long_name": "Monastir", "types": ["locality"]}],
             "geometry": {"location_type": "GEOMETRIC_CENTER"}},
        ]})
        out = geocoding.reverse_geocode(35.7673, 10.8097)
        self.assertEqual(out["street"], "Rue de la Corniche")
        self.assertEqual(out["district"], "Skanès")
        self.assertNotIn("QR85", out["address"] or "")

    @patch("apps.geo.services.geocoding.requests.get")
    def test_plus_code_only_never_becomes_the_address(self, get):
        get.return_value = resp({"status": "OK", "results": [
            {"types": ["plus_code"], "formatted_address": "QR85+VMP Monastir", "address_components": [
                {"long_name": "Monastir", "types": ["locality"]}, {"long_name": "Gouvernorat de Monastir", "types": ["administrative_area_level_1"]}],
             "geometry": {"location_type": "GEOMETRIC_CENTER"}}]})
        out = geocoding.reverse_geocode(35.7673, 10.8097)
        self.assertIsNone(out["address"])
        self.assertEqual(out["city"], "Monastir")
        self.assertIsNone(out["street"])
        self.assertTrue(out["approximate"])

    @patch("apps.geo.services.geocoding.requests.get")
    def test_district_found_in_a_later_result_completes_the_first(self, get):
        get.return_value = resp({"status": "OK", "results": [
            {"types": ["street_address"], "formatted_address": "5 Rue X, Monastir", "address_components": [
                {"long_name": "5", "types": ["street_number"]}, {"long_name": "Rue X", "types": ["route"]},
                {"long_name": "Monastir", "types": ["locality"]}], "geometry": {"location_type": "ROOFTOP"}},
            {"types": ["neighborhood"], "formatted_address": "Médina, Monastir", "address_components": [
                {"long_name": "Médina de Monastir", "types": ["neighborhood"]}, {"long_name": "Monastir", "types": ["locality"]}],
             "geometry": {"location_type": "APPROXIMATE"}}]})
        out = geocoding.reverse_geocode(35.7673, 10.8097)
        self.assertEqual((out["street_number"], out["street"], out["district"]), ("5", "Rue X", "Médina de Monastir"))
        self.assertFalse(out["approximate"])
