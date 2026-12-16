"""Nominatim + OSRM (mode GEO_PROVIDER=osm) et repli de l'itinéraire depuis Google — réponses SIMULÉES, aucun appel réseau."""
from unittest.mock import patch, MagicMock

import requests
from django.core.cache import cache
from django.test import SimpleTestCase, override_settings

from apps.geo.errors import GeoProviderDenied, GeoQuotaExceeded, GeoTimeout
from apps.geo.services import fare, geocoding, locate, osm, ratelimit, routes

FAKE_KEY = "AIzaFAKE_TEST_KEY_NOT_REAL_0000000000000"
LAT, LON = 35.7673, 10.8097          # position GPS de l'utilisateur
RIBAT = (35.7762, 10.8330)            # destination d'exemple


def ok(data):
    r = MagicMock()
    r.status_code = 200
    r.json.return_value = data
    return r


def status(code):
    r = MagicMock()
    r.status_code = code
    r.json.return_value = {}
    return r


class _Base(SimpleTestCase):
    def setUp(self):
        cache.clear()
        ratelimit.reset()


# ── Limiteur d'appels ──────────────────────────────────────────────────────────────────────────────────────
class RateLimitTests(SimpleTestCase):
    def setUp(self):
        ratelimit.reset()

    def test_calls_are_spaced_by_min_interval_for_the_whole_app(self):
        t = [100.0]
        slept = []
        clock, sleep = (lambda: t[0]), (lambda s: (slept.append(s), t.__setitem__(0, t[0] + s)))
        self.assertEqual(ratelimit.acquire("nominatim", 1.0, clock, sleep), 0)       # 1er appel : immédiat
        self.assertAlmostEqual(ratelimit.acquire("nominatim", 1.0, clock, sleep), 1.0)  # 2e : attend 1 s
        self.assertAlmostEqual(ratelimit.acquire("nominatim", 1.0, clock, sleep), 1.0)
        self.assertEqual(len(slept), 2)

    def test_providers_do_not_block_each_other(self):
        clock, sleep = (lambda: 50.0), (lambda s: None)
        ratelimit.acquire("nominatim", 1.0, clock, sleep)
        self.assertEqual(ratelimit.acquire("osrm", 0.2, clock, sleep), 0)

    @override_settings(GEO_MAX_QUEUE_WAIT_S=2.0)
    def test_too_long_a_queue_is_refused_not_waited_forever(self):
        clock, sleep = (lambda: 10.0), (lambda s: None)
        with self.assertRaises(GeoQuotaExceeded):
            for _ in range(10):
                ratelimit.acquire("nominatim", 1.0, clock, sleep)


# ── Nominatim : lecture de l'adresse ───────────────────────────────────────────────────────────────────────
class ParseNominatimTests(SimpleTestCase):
    def test_named_road_with_district_and_city(self):
        out = osm.parse_nominatim({"category": "highway", "address": {
            "road": "Boulevard de Bizerte", "suburb": "Sfax El Jadida", "city": "Sfax", "state": "Gouvernorat Sfax", "house_number": "12"}}, 34.74, 10.76)
        self.assertEqual((out["street"], out["street_number"], out["district"], out["city"], out["governorate"]),
                         ("Boulevard de Bizerte", "12", "Sfax El Jadida", "Sfax", "Sfax"))
        self.assertFalse(out["approximate"])

    def test_unnamed_road_with_ref_shows_the_ref_like_C100e(self):
        out = osm.parse_nominatim({"category": "highway", "type": "primary", "extratags": {"ref": "C100e"},
                                   "address": {"suburb": "Médina de Monastir", "state_district": "Délégation Monastir", "state": "Gouvernorat Monastir"}}, LAT, LON)
        self.assertEqual(out["street"], "C100e")
        self.assertEqual(out["location_type"], "OSM_HIGHWAY_REF")
        self.assertEqual(out["city"], "Monastir")
        self.assertFalse(out["approximate"])

    def test_ref_in_namedetails_is_also_used(self):
        out = osm.parse_nominatim({"category": "highway", "namedetails": {"ref": "C100e"}, "address": {"state_district": "Délégation Monastir"}}, LAT, LON)
        self.assertEqual(out["street"], "C100e")

    def test_ref_of_a_non_road_object_is_ignored(self):
        out = osm.parse_nominatim({"category": "landuse", "extratags": {"ref": "X1"}, "address": {"state_district": "Délégation Monastir"}}, LAT, LON)
        self.assertIsNone(out["street"])

    def test_cas_reel_utilisateur_sans_nom_ni_ref_ne_donne_jamais_le_quartier(self):
        # Réponse réelle de Nominatim à la position de l'utilisateur (22/11/2026) : route sans nom ni ref.
        out = osm.parse_nominatim({"category": "highway", "type": "residential", "name": "", "address": {
            "suburb": "Médina de Monastir", "county": "Bab El Gharbi", "state_district": "Délégation Monastir",
            "state": "Gouvernorat Monastir", "postcode": "5019"}}, LAT, LON)
        self.assertIsNone(out["street"])
        self.assertIsNone(out["district"])          # « Médina de Monastir » n'est jamais affiché sans route
        self.assertIsNone(out["address"])           # display_name (qui contient le quartier) non renvoyé
        self.assertEqual(out["city"], "Monastir")
        self.assertTrue(out["approximate"])

    def test_returned_coordinates_are_the_query_ones_never_modified_by_geocoding(self):
        out = osm.parse_nominatim({"lat": "35.9", "lon": "10.1", "address": {"road": "Rue X", "city": "Tunis"}}, LAT, LON)
        self.assertEqual((out["lat"], out["lon"]), (LAT, LON))


@override_settings(GEO_PROVIDER="osm")
class NominatimHttpTests(_Base):
    @patch("apps.geo.services.osm.requests.get")
    def test_reverse_sends_exact_coordinates_identifiable_user_agent_and_respects_1_per_second(self, get):
        get.return_value = ok({"category": "highway", "address": {"road": "Rue X", "city": "Monastir"}})
        with patch("apps.geo.services.osm.ratelimit.acquire") as acq:
            out = geocoding.reverse_geocode(LAT, LON)
        self.assertEqual(out["street"], "Rue X")
        self.assertEqual(out["provider"], "nominatim")
        acq.assert_called_once_with("nominatim", 1.0)
        params, headers = get.call_args.kwargs["params"], get.call_args.kwargs["headers"]
        self.assertEqual((float(params["lat"]), float(params["lon"])), (LAT, LON))
        self.assertEqual(params["format"], "jsonv2")
        self.assertIn("Koursa", headers["User-Agent"])
        self.assertTrue(get.call_args.args[0].endswith("/reverse"))

    @patch("apps.geo.services.osm.requests.get")
    def test_cache_avoids_a_second_call_and_keeps_the_new_query_coordinates(self, get):
        get.return_value = ok({"category": "highway", "address": {"road": "Rue X", "city": "Monastir"}})
        geocoding.reverse_geocode(LAT, LON)
        out = geocoding.reverse_geocode(LAT + 0.00001, LON)     # même cellule de ~11 m
        self.assertEqual(get.call_count, 1)
        self.assertEqual(out["lat"], LAT + 0.00001)

    @patch("apps.geo.services.osm.requests.get")
    def test_no_data_at_this_point_is_an_empty_answer_not_an_error(self, get):
        get.return_value = ok({"error": "Unable to geocode"})
        out = geocoding.reverse_geocode(LAT, LON)
        self.assertIsNone(out["street"])
        self.assertTrue(out["approximate"])

    @patch("apps.geo.services.osm.requests.get")
    def test_errors_are_explicit_never_an_invented_address(self, get):
        get.return_value = status(429)
        with self.assertRaises(GeoQuotaExceeded):
            geocoding.reverse_geocode(LAT, LON)
        cache.clear()
        get.return_value = status(500)
        with self.assertRaises(GeoProviderDenied):
            geocoding.reverse_geocode(LAT, LON)
        cache.clear()
        get.side_effect = requests.Timeout()
        with self.assertRaises(GeoTimeout):
            geocoding.reverse_geocode(LAT, LON)

    @patch("apps.geo.services.osm.requests.get")
    def test_osm_mode_never_calls_google(self, get):
        get.return_value = ok({"category": "highway", "address": {"road": "Rue X", "city": "Monastir"}})
        with patch("apps.geo.services.google_http.requests.request") as g:
            geocoding.reverse_geocode(LAT, LON)
            g.assert_not_called()
        self.assertNotIn("googleapis", get.call_args.args[0])

    @patch("apps.geo.services.osm.requests.get")
    def test_locate_uses_nominatim_street_and_never_proposes_an_establishment(self, get):
        get.return_value = ok({"category": "highway", "address": {"road": "Rue X", "suburb": "Skanès", "city": "Monastir"}})
        out = locate.locate(LAT, LON, 9)
        self.assertEqual((out["kind"], out["label"]), ("street", "Rue X, Skanès, Monastir"))
        self.assertEqual((out["lat"], out["lon"]), (LAT, LON))

    @patch("apps.geo.services.osm.requests.get")
    def test_locate_without_road_gives_city_only_never_the_district(self, get):
        get.return_value = ok({"category": "highway", "address": {"suburb": "Médina de Monastir", "state_district": "Délégation Monastir"}})
        out = locate.locate(LAT, LON, 64)
        self.assertEqual((out["kind"], out["label"], out["approximate"]), ("city", "Monastir", True))
        self.assertNotIn("Médina", out["label"])


# ── OSRM : itinéraire ──────────────────────────────────────────────────────────────────────────────────────
OSRM_OK = {"code": "Ok", "routes": [{"distance": 3171.9, "duration": 290.3,
                                      "geometry": {"type": "LineString", "coordinates": [[10.809646, 35.767257], [10.8200, 35.7700], [10.832634, 35.776551]]}}],
           "waypoints": [{"distance": 6.8}, {"distance": 9.1}]}


@override_settings(GEO_PROVIDER="osm")
class OsrmTests(_Base):
    @patch("apps.geo.services.osm.requests.get")
    def test_url_uses_lon_lat_order_exactly_and_geojson(self, get):
        get.return_value = ok(OSRM_OK)
        routes.compute_route((LAT, LON), RIBAT)
        url = get.call_args.args[0]
        self.assertTrue(url.startswith("https://router.project-osrm.org/route/v1/driving/"))
        self.assertTrue(url.endswith(f"{LON:.6f},{LAT:.6f};{RIBAT[1]:.6f},{RIBAT[0]:.6f}"))
        self.assertEqual(get.call_args.kwargs["params"]["geometries"], "geojson")
        self.assertEqual(get.call_args.kwargs["params"]["overview"], "full")

    @patch("apps.geo.services.osm.requests.get")
    def test_returns_distance_meters_duration_seconds_geometry_and_echoes_exact_coordinates(self, get):
        get.return_value = ok(OSRM_OK)
        out = routes.compute_route((LAT, LON), RIBAT)
        self.assertEqual((out["distance_m"], out["duration_s"], out["provider"]), (3172, 290, "osrm"))
        self.assertEqual(out["geometry"]["type"], "LineString")
        self.assertEqual(len(out["geometry"]["coordinates"]), 3)
        self.assertEqual(out["origin"], {"lat": LAT, "lon": LON})                       # départ GPS non modifié
        self.assertEqual(out["destination"], {"lat": RIBAT[0], "lon": RIBAT[1]})        # destination non modifiée
        self.assertEqual(out["snap_m"], [7, 9])

    @patch("apps.geo.services.osm.requests.get")
    def test_price_comes_from_the_road_distance_in_km_no_double_conversion(self, get):
        get.return_value = ok(OSRM_OK)
        out = routes.compute_route((LAT, LON), RIBAT)
        # 3172 m = 3,172 km → 1,5 + 0,9 × 3,172 = 4,35 DT → 4,5 DT (arrondi 0,5), jamais 3172 km
        self.assertEqual(out["fare"]["standard"], 4.5)
        self.assertEqual(fare.compute_fares(3172)["standard"], 4.5)

    @patch("apps.geo.services.osm.requests.get")
    def test_no_route_is_empty_without_geometry_never_a_straight_line(self, get):
        get.return_value = ok({"code": "NoRoute", "routes": []})
        out = routes.compute_route((LAT, LON), RIBAT)
        self.assertEqual((out["distance_m"], out["geometry"], out["fare"]), (None, None, None))

    @patch("apps.geo.services.osm.requests.get")
    def test_invalid_geometry_is_an_error_not_an_invented_route(self, get):
        get.return_value = ok({"code": "Ok", "routes": [{"distance": 1, "duration": 1, "geometry": {"type": "LineString", "coordinates": [[1, 2]]}}], "waypoints": []})
        with self.assertRaises(GeoProviderDenied):
            routes.compute_route((LAT, LON), RIBAT)

    @patch("apps.geo.services.osm.requests.get", side_effect=requests.Timeout())
    def test_osrm_down_is_an_explicit_error_and_nothing_is_cached(self, get):
        with self.assertRaises(GeoTimeout):
            routes.compute_route((LAT, LON), RIBAT)
        get.side_effect = None
        get.return_value = ok(OSRM_OK)
        self.assertEqual(routes.compute_route((LAT, LON), RIBAT)["distance_m"], 3172)

    @patch("apps.geo.services.osm.requests.get")
    def test_cache_key_is_the_exact_coordinates_a_different_destination_never_reuses_a_route(self, get):
        get.return_value = ok(OSRM_OK)
        routes.compute_route((LAT, LON), RIBAT)
        routes.compute_route((LAT, LON), RIBAT)
        self.assertEqual(get.call_count, 1)
        routes.compute_route((LAT, LON), (35.7607, 10.7533))
        self.assertEqual(get.call_count, 2)

    @patch("apps.geo.services.google_http.requests.request")
    @patch("apps.geo.services.osm.requests.get")
    def test_osm_mode_never_calls_google_routes(self, get, g):
        get.return_value = ok(OSRM_OK)
        routes.compute_route((LAT, LON), RIBAT)
        g.assert_not_called()


# ── Mode Google : repli OpenStreetMap si Google refuse ─────────────────────────────────────────────────────
@override_settings(GOOGLE_MAPS_SERVER_KEY=FAKE_KEY, GEO_PROVIDER="google")
class GoogleModeFallbackTests(_Base):
    def _denied(self):
        return MagicMock(status_code=403, json=lambda: {"error": {"status": "PERMISSION_DENIED", "message": "billing"}})

    @patch("apps.geo.services.osm.requests.get")
    @patch("apps.geo.services.google_http.requests.request")
    def test_google_route_denied_falls_back_to_osrm(self, g, o):
        g.return_value = self._denied()
        o.return_value = ok(OSRM_OK)
        out = routes.compute_route((LAT, LON), RIBAT)
        self.assertEqual((out["provider"], out["distance_m"]), ("osrm", 3172))

    @patch("apps.geo.services.osm.requests.get", side_effect=requests.Timeout())
    @patch("apps.geo.services.google_http.requests.request")
    def test_both_down_raises_the_real_google_cause(self, g, _o):
        g.return_value = self._denied()
        with self.assertRaises(GeoProviderDenied):
            routes.compute_route((LAT, LON), RIBAT)


class FareTests(SimpleTestCase):
    def test_price_grows_with_distance_not_a_fixed_amount(self):
        short, long_ = fare.compute_fares(2_000), fare.compute_fares(20_000)
        self.assertLess(short["standard"], long_["standard"])

    def test_tier_multipliers_and_base_minimum(self):
        f = fare.compute_fares(100)
        self.assertGreaterEqual(f["standard"], 1.5)
        self.assertLess(f["standard"], f["van"])
        self.assertLess(f["van"], f["premium"])

    def test_unknown_distance_gives_no_price(self):
        self.assertIsNone(fare.compute_fares(None))
