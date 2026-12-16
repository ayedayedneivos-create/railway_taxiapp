"""Places (New), Routes et endpoints HTTP — appels Google SIMULÉS, aucun coût."""
from unittest.mock import patch, MagicMock

import requests
from django.core.cache import cache
from django.test import SimpleTestCase, override_settings
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.geo import views, validation as v
from apps.geo.errors import GeoInvalidParams, GeoProviderDenied, GeoQuotaExceeded, GeoTimeout
from apps.geo.services import places, routes
from apps.geo.services.google_http import GeoBadRequest

FAKE_KEY = "AIzaFAKE_TEST_KEY_NOT_REAL_0000000000000"
LAT, LON = 35.7673, 10.8097


def resp(data, status=200):
    r = MagicMock()
    r.status_code = status
    r.json.return_value = data
    return r


class _User:
    id = "u1"
    is_authenticated = True


@override_settings(GOOGLE_MAPS_SERVER_KEY=FAKE_KEY, GEO_PROVIDER="google")
class PlacesTests(SimpleTestCase):
    def setUp(self):
        cache.clear()

    @patch("apps.geo.services.google_http.requests.request")
    def test_autocomplete_sends_tunisia_bias_origin_and_ranks_by_distance(self, rq):
        rq.return_value = resp({"suggestions": [
            {"placePrediction": {"placeId": "far", "text": {"text": "Pharmacie Loin"}, "distanceMeters": 9000,
             "structuredFormat": {"mainText": {"text": "Pharmacie Loin"}, "secondaryText": {"text": "Sousse"}}}},
            {"placePrediction": {"placeId": "near", "text": {"text": "Pharmacie Proche"}, "distanceMeters": 150,
             "structuredFormat": {"mainText": {"text": "Pharmacie Proche"}, "secondaryText": {"text": "Monastir"}}}},
        ]})
        out = places.autocomplete("pharmacie", LAT, LON, "sess-1234-abcd")
        self.assertEqual([s["place_id"] for s in out["suggestions"]], ["near", "far"])  # lieu le plus proche d'abord (avant : ordre de Google)
        body = rq.call_args_list[0].kwargs["json"]  # 1re requête : recherche nationale biaisée
        self.assertEqual(body["includedRegionCodes"], ["tn"])
        self.assertEqual(body["origin"], {"latitude": LAT, "longitude": LON})
        self.assertEqual(body["locationBias"]["circle"]["center"], {"latitude": LAT, "longitude": LON})
        self.assertEqual(body["sessionToken"], "sess-1234-abcd")

    @patch("apps.geo.services.google_http.requests.request")
    def test_key_is_in_header_never_in_url_or_params(self, rq):
        rq.return_value = resp({"suggestions": []})
        places.autocomplete("pharmacie", LAT, LON)
        args, kwargs = rq.call_args
        self.assertEqual(kwargs["headers"]["X-Goog-Api-Key"], FAKE_KEY)
        self.assertNotIn(FAKE_KEY, args[1])
        self.assertNotIn(FAKE_KEY, repr(kwargs.get("params")))

    @patch("apps.geo.services.google_http.requests.request")
    def test_details_returns_real_name_address_and_coordinates_with_minimal_field_mask(self, rq):
        rq.return_value = resp({"id": "abc", "displayName": {"text": "Café Central"}, "formattedAddress": "Rue X, Monastir",
                                "location": {"latitude": 35.77, "longitude": 10.81}})
        out = places.details("abc", "sess-1234-abcd")
        self.assertEqual((out["name"], out["address"], out["lat"], out["lon"]), ("Café Central", "Rue X, Monastir", 35.77, 10.81))
        self.assertEqual(rq.call_args.kwargs["headers"]["X-Goog-FieldMask"], "id,displayName,formattedAddress,location")

    @patch("apps.geo.services.google_http.requests.request")
    def test_details_without_coordinates_never_invents_any(self, rq):
        rq.return_value = resp({"id": "abc", "displayName": {"text": "Lieu"}, "formattedAddress": "Quelque part"})
        out = places.details("abc")
        self.assertIsNone(out["lat"])
        self.assertIsNone(out["lon"])

    @patch("apps.geo.services.google_http.requests.request")
    def test_nearby_returns_names_and_distances(self, rq):
        rq.return_value = resp({"places": [{"id": "p1", "displayName": {"text": "Boulangerie"}, "formattedAddress": "Av. Y",
                                            "location": {"latitude": LAT + 0.0005, "longitude": LON}}]})
        out = places.nearby(LAT, LON, 100)
        self.assertEqual(out["places"][0]["name"], "Boulangerie")
        self.assertTrue(40 < out["places"][0]["distance_m"] < 70)
        body = rq.call_args.kwargs["json"]
        self.assertEqual(body["rankPreference"], "DISTANCE")
        self.assertEqual(body["regionCode"], "TN")

    @patch("apps.geo.services.google_http.requests.request")
    def test_cache_avoids_second_call(self, rq):
        rq.return_value = resp({"places": []})
        places.nearby(LAT, LON, 100)
        places.nearby(LAT, LON, 100)
        self.assertEqual(rq.call_count, 1)

    @patch("apps.geo.services.google_http.requests.request")
    def test_errors_map_to_clean_codes_and_never_leak_key(self, rq):
        rq.return_value = resp({"error": {"status": "PERMISSION_DENIED", "message": f"billing disabled {FAKE_KEY}"}}, 403)
        with self.assertLogs("apps.geo.services.google_http", level="WARNING") as logs:
            with self.assertRaises(GeoProviderDenied):
                places.nearby(LAT, LON, 100)
        self.assertNotIn(FAKE_KEY, "\n".join(logs.output))
        rq.return_value = resp({"error": {"status": "RESOURCE_EXHAUSTED"}}, 429)
        with self.assertRaises(GeoQuotaExceeded):
            places.nearby(LAT + 1, LON, 100)

    @patch("apps.geo.services.google_http.time.sleep")
    @patch("apps.geo.services.google_http.requests.request", side_effect=requests.Timeout())
    def test_timeout_maps_to_504_after_one_retry(self, rq, _s):
        with self.assertRaises(GeoTimeout):
            places.nearby(LAT, LON, 100)
        self.assertEqual(rq.call_count, 2)


@override_settings(GOOGLE_MAPS_SERVER_KEY=FAKE_KEY, GEO_PROVIDER="google")
class RoutesTests(SimpleTestCase):
    def setUp(self):
        cache.clear()

    @patch("apps.geo.services.google_http.requests.request")
    def test_distance_duration_and_polyline(self, rq):
        rq.return_value = resp({"routes": [{"distanceMeters": 18500, "duration": "1260s",
                                            "polyline": {"encodedPolyline": "abc123"}}]})
        out = routes.compute_route((LAT, LON), (35.8256, 10.6369))
        self.assertEqual({k: out[k] for k in ("distance_m", "duration_s", "polyline", "provider")},
                         {"distance_m": 18500, "duration_s": 1260, "polyline": "abc123", "provider": "google"})
        self.assertEqual(out["fare"]["standard"], 18.0)  # 1,5 + 0,9 × 18,5 km, arrondi à 0,5 DT
        body = rq.call_args.kwargs["json"]
        self.assertEqual(body["travelMode"], "DRIVE")
        self.assertEqual(body["routingPreference"], "TRAFFIC_UNAWARE")
        self.assertEqual(rq.call_args.kwargs["headers"]["X-Goog-FieldMask"],
                         "routes.distanceMeters,routes.duration,routes.polyline.encodedPolyline")

    @patch("apps.geo.services.google_http.requests.request")
    def test_no_route_is_an_empty_answer(self, rq):
        rq.return_value = resp({})
        out = routes.compute_route((LAT, LON), (35.8, 10.6))
        self.assertEqual((out["distance_m"], out["duration_s"], out["polyline"], out["fare"]), (None, None, None, None))


class ValidationTests(SimpleTestCase):
    def test_query_length_and_cleaning(self):
        self.assertEqual(v.clean_query("  pharmacie   centrale \n"), "pharmacie centrale")
        for bad in (None, "", "ab", "x" * 101):
            with self.assertRaises(GeoBadRequest):
                v.clean_query(bad)

    def test_place_id_and_session_format(self):
        self.assertEqual(v.clean_place_id("ChIJ_abc-123"), "ChIJ_abc-123")
        for bad in ("../etc", "a b", "x" * 301, ""):
            with self.assertRaises(GeoBadRequest):
                v.clean_place_id(bad)
        self.assertIsNone(v.clean_session(None))
        with self.assertRaises(GeoBadRequest):
            v.clean_session("bad session!")

    def test_nearby_radius_limit(self):
        self.assertEqual(v.clean_radius("150"), 150.0)
        for bad in (0, -5, 201, "abc"):
            with self.assertRaises(GeoBadRequest):
                v.clean_radius(bad)

    def test_route_validation(self):
        ok = v.clean_route({"origin": {"lat": 35.77, "lon": 10.81}, "destination": {"lat": 35.82, "lon": 10.63}})
        self.assertEqual(ok[0], (35.77, 10.81))
        for bad in (None, {}, {"origin": {"lat": 35.77, "lon": 10.81}},
                    {"origin": {"lat": 35.77, "lon": 10.81}, "destination": {"lat": 35.77, "lon": 10.81}},   # identiques
                    {"origin": {"lat": 48.8, "lon": 2.3}, "destination": {"lat": 35.77, "lon": 10.81}},      # hors Tunisie
                    {"origin": {"lat": 30.1, "lon": 7.4}, "destination": {"lat": 37.7, "lon": 11.7}}):       # > 600 km
            with self.assertRaises(GeoInvalidParams, msg=repr(bad)):
                v.clean_route(bad)


@override_settings(GOOGLE_MAPS_SERVER_KEY=FAKE_KEY, GEO_PROVIDER="google")
class HttpEndpointTests(SimpleTestCase):
    """Les vues, authentifiées, ne renvoient jamais la clé ni un champ brut Google."""

    def setUp(self):
        cache.clear()
        self.f = APIRequestFactory()

    def call(self, view, request):
        force_authenticate(request, user=_User())
        r = view(request)
        r.render()
        return r

    @patch("apps.geo.services.google_http.requests.request")
    def test_nearby_endpoint_ok_and_key_absent_from_body(self, rq):
        rq.return_value = resp({"places": [{"id": "p1", "displayName": {"text": "Banque"}, "formattedAddress": "Av Z",
                                            "location": {"latitude": LAT, "longitude": LON}, "secretField": "x"}]})
        r = self.call(views.NearbyView.as_view(), self.f.get("/x", {"lat": LAT, "lon": LON, "radius": 80}))
        self.assertEqual(r.status_code, 200)
        self.assertNotIn(FAKE_KEY, r.content.decode())
        self.assertNotIn("secretField", r.content.decode())

    def test_invalid_params_return_400_with_project_error_format(self):
        r = self.call(views.NearbyView.as_view(), self.f.get("/x", {"lat": 48.8, "lon": 2.3}))
        self.assertEqual(r.status_code, 400)
        r2 = self.call(views.AutocompleteView.as_view(), self.f.get("/x", {"q": "ab", "lat": LAT, "lon": LON}))
        self.assertEqual(r2.status_code, 400)

    @patch("apps.geo.services.google_http.requests.request")
    def test_route_endpoint(self, rq):
        rq.return_value = resp({"routes": [{"distanceMeters": 1000, "duration": "120s", "polyline": {"encodedPolyline": "zz"}}]})
        req = self.f.post("/x", {"origin": {"lat": LAT, "lon": LON}, "destination": {"lat": 35.82, "lon": 10.63}}, format="json")
        r = self.call(views.RouteView.as_view(), req)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data["duration_s"], 120)

    def test_unauthenticated_request_is_refused(self):
        r = views.NearbyView.as_view()(self.f.get("/x", {"lat": LAT, "lon": LON}))
        self.assertIn(r.status_code, (401, 403))
