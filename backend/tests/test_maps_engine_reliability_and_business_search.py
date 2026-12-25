"""Tests ciblés — fiabilité Maps Engine, recherche d'entreprises/POI (Linpack, Esprim),
classification multilingue AR/FR/EN, rejet du bruit, injection de 10 pannes fournisseurs et hygiène du cache.
"""
from unittest.mock import MagicMock, patch

import mongomock
import requests
from django.core.cache import cache
from django.test import SimpleTestCase, override_settings

from apps.geo.engine import cache as engine_cache
from apps.geo.engine import dedup, health, ranking, search, store
from apps.geo.engine import text as T
from apps.geo.engine.models import Candidate, SearchQuery
from apps.geo.engine.providers import GoogleProvider, OsmProvider, TomTomProvider
from apps.geo.engine.providers import osm as osm_mod
from apps.geo.errors import (
    GeoInvalidResponse,
    GeoProviderDenied,
    GeoProviderUnavailable,
    GeoQuotaExceeded,
    GeoTimeout,
)
from apps.geo.services import google_http, places

MONASTIR_C100E = (35.7560, 10.8180)
SAHLINE_RR82 = (35.7510, 10.7080)
TUNIS = (36.8065, 10.1815)
SOUSSE = (35.8256, 10.6369)


def _resp(status=200, payload=None, json_err=False):
    r = MagicMock()
    r.status_code = status
    r.headers = {}
    if json_err:
        r.json.side_effect = ValueError("invalid json")
    else:
        r.json.return_value = payload if payload is not None else {}
    return r


class QueryClassificationAndTextMatchingTests(SimpleTestCase):
    def test_multilingual_query_classification(self):
        cases = [
            ("Linpack", "ambiguous", None),
            ("Esprim", "ambiguous", None),
            ("Société Linpack", "business", "company"),
            ("مصنع سارتكس", "business", "company"),
            ("Magasin Monastir", "business", "shop"),
            ("Pharmacie Centrale", "business", "pharmacy"),
            ("Municipalité Monastir", "poi", "public_service"),
            ("Hôpital Fattouma Bourguiba", "poi", "hospital"),
            ("Ribat de Monastir", "landmark", "landmark"),
            ("Avenue Habib Bourguiba", "street", None),
            ("12 Rue de la République", "address", None),
            ("C100e", "address", None),
            ("Cité El Omrane", "neighborhood", None),
        ]
        for raw, exp_type, exp_cat in cases:
            q = SearchQuery(raw)
            self.assertEqual(q.intent.query_type, exp_type, f"query_type mismatch for {raw!r}")
            self.assertEqual(q.intent.category, exp_cat, f"category mismatch for {raw!r}")

    def test_exact_token_match_beats_fuzzy_and_rejects_unrelated_prefix_noise(self):
        # Linpack → PGH • LinPack (exact token), rejette Linda Creek
        q_lin = SearchQuery("Linpack", lat=MONASTIR_C100E[0], lon=MONASTIR_C100E[1])
        self.assertGreaterEqual(T.text_score(q_lin.norm, [T.normalize("PGH • LinPack")], q_lin.skel), 0.90)
        self.assertLess(T.text_score(q_lin.norm, [T.normalize("Linda Creek")], q_lin.skel), 0.32)

        # Esprim → ESPRIM exact token, rejette Espace Montassar / Espace Rosa Garden (bug réel observé sur Railway)
        q_esp = SearchQuery("Esprim", lat=SAHLINE_RR82[0], lon=SAHLINE_RR82[1])
        s_esprim = T.text_score(q_esp.norm, [T.normalize("Ecole Supérieur Privée d'Ingénieur de Monastir - ESPRIM")], q_esp.skel)
        s_esprit = T.text_score(q_esp.norm, [T.normalize("Esprit")], q_esp.skel)
        s_espace = T.text_score(q_esp.norm, [T.normalize("Espace Montassar")], q_esp.skel)
        self.assertGreaterEqual(s_esprim, 0.90)
        self.assertGreater(s_esprim, s_esprit)
        self.assertLess(s_espace, 0.32)

    def test_ranking_rejects_unrelated_high_rank_prior_and_prioritizes_exact_business_match(self):
        q_esp = SearchQuery("Esprim", lat=SAHLINE_RR82[0], lon=SAHLINE_RR82[1])
        cands = [
            Candidate("internal", "esp1", "Espace Montassar", lat=35.6546, lon=10.8853, category="amenity:events_venue", rank_prior=1.0),
            Candidate("tomtom", "tt_esprit", "Esprit", lat=36.8522, lon=10.2080, city="Tunis", category="college/university", rank_prior=1.0),
            Candidate("google", "g_esprim", "Ecole Supérieur Privée d'Ingénieur de Monastir - ESPRIM",
                      secondary="C100e, Monastir, Tunisie", distance_m=9248, category="university,point_of_interest", rank_prior=0.95),
        ]
        ranked, trace = ranking.rank_with_trace(cands, q_esp)
        names = [c.name for c in ranked]
        self.assertEqual(names[0], "Ecole Supérieur Privée d'Ingénieur de Monastir - ESPRIM")
        self.assertNotIn("Espace Montassar", names)
        self.assertEqual(ranked[0].extra["match_quality"], "exact")
        self.assertEqual(ranked[0].extra["proximity_band"], "nearby")

        # Même si le fuzzy (Esprit) était plus proche que le match exact (ESPRIM à 30 km), le match exact reste #1
        q_from_tunis = SearchQuery("Esprim", lat=36.85, lon=10.21)
        exact_far = Candidate("google", "g_far", "Ecole Supérieur Privée d'Ingénieur de Monastir - ESPRIM",
                              lat=35.7651, lon=10.8090, secondary="Monastir, Tunisie", category="university")
        fuzzy_near = Candidate("tomtom", "tt_near", "Esprit", lat=36.8522, lon=10.2080, city="Tunis", category="university", rank_prior=1.0)
        ranked_far = ranking.rank([fuzzy_near, exact_far], q_from_tunis)
        self.assertEqual(ranked_far[0].source_id, "g_far")
        self.assertEqual(ranked_far[0].extra["proximity_band"], "distant")

    def test_unrelated_linpack_fuzzy_noise_with_rank_prior_1_is_rejected(self):
        q = SearchQuery("Linpack", lat=MONASTIR_C100E[0], lon=MONASTIR_C100E[1])
        noise = Candidate("tomtom", "noise1", "Linda Creek", lat=35.757, lon=10.819, category="waterway", rank_prior=1.0)
        self.assertEqual(ranking.rank([noise], q), [])


class ErrorClassificationAndBreakerTests(SimpleTestCase):
    def setUp(self):
        health.reset()
        cache.clear()

    @override_settings(GOOGLE_MAPS_SERVER_KEY="FAKE_G_KEY")
    @patch("apps.geo.services.google_http.requests.request")
    def test_google_http_5xx_network_and_malformed_json_do_not_trigger_auth_ban(self, mock_req):
        # 1. HTTP 503 → GeoProviderUnavailable (et non 1800s auth ban)
        mock_req.return_value = _resp(503, {"error": {"status": "UNAVAILABLE", "message": "backend down"}})
        with self.assertRaises(GeoProviderUnavailable) as ctx:
            google_http.call_google("POST", "https://places.googleapis.com/v1/places:autocomplete", field_mask="x", attempts=1)
        self.assertEqual(health.error_kind(ctx.exception), "unavailable")
        health.record_failure("google", ctx.exception, 100.0)
        allowed, _ = health.allow("google")
        self.assertTrue(allowed, "Un seul 503 ne doit pas ouvrir le disjoncteur immédiatement")

        # 2. Erreur réseau/DNS → GeoProviderUnavailable
        mock_req.side_effect = requests.ConnectionError("DNS failed")
        with self.assertRaises(GeoProviderUnavailable):
            google_http.call_google("POST", "https://places.googleapis.com/v1/places:autocomplete", field_mask="x", attempts=1)

        # 3. JSON malformé → GeoInvalidResponse
        mock_req.side_effect = None
        mock_req.return_value = _resp(200, json_err=True)
        with self.assertRaises(GeoInvalidResponse) as ctx_inv:
            google_http.call_google("POST", "https://places.googleapis.com/v1/places:autocomplete", field_mask="x", attempts=1)
        self.assertEqual(health.error_kind(ctx_inv.exception), "invalid_response")

        # 4. HTTP 403 → vrai GeoProviderDenied (ouvre immédiatement le disjoncteur auth)
        mock_req.return_value = _resp(403, {"error": {"status": "PERMISSION_DENIED", "message": "forbidden"}})
        with self.assertRaises(GeoProviderDenied) as ctx_den:
            google_http.call_google("POST", "https://places.googleapis.com/v1/places:autocomplete", field_mask="x", attempts=1)
        self.assertEqual(health.error_kind(ctx_den.exception), "denied")

    def test_circuit_breaker_opens_after_3_timeouts_and_recovers_via_half_open(self):
        with override_settings(MAPS_ENGINE_OVERRIDES={"persist_usage": False, "breaker": {"failures": 3, "cooldown_s": 0.05}}):
            for _ in range(3):
                health.record_failure("osm", GeoTimeout("timeout"), 1200.0)
            allowed, reason = health.allow("osm")
            self.assertFalse(allowed)
            self.assertEqual(reason, "circuit_open:timeout")

            import time
            time.sleep(0.08)
            # Essai unique half-open autorisé
            allowed_trial, _ = health.allow("osm")
            self.assertTrue(allowed_trial)
            health.record_success("osm", 180.0, 2)
            self.assertEqual(health.snapshot()["osm"]["circuit"], "closed")


@override_settings(
    MAPS_ENGINE_ENABLED=True,
    GOOGLE_PLACES_ENABLED=True,
    TOMTOM_ENABLED=True,
    OSM_ENABLED=True,
    OVERTURE_ENABLED=True,
    INTERNAL_PLACES_ENABLED=True,
    GOOGLE_MAPS_SERVER_KEY="FAKE_G_KEY",
    TOMTOM_API_KEY="FAKE_T_KEY",
    MAPS_REGION_CODES=["TN"],
    OVERPASS_URLS=["https://ov1.test/api", "https://ov2.test/api"],
    MAPS_ENGINE_OVERRIDES={"persist_async": False, "persist_usage": False, "persist_results": False},
)
class FailureInjectionAndProviderFailoverTests(SimpleTestCase):
    """Couvre les 10 scénarios d'injection de pannes (Stage 8) + Google searchText + OSM Nominatim fallback."""

    def setUp(self):
        cache.clear()
        health.reset()
        osm_mod._down_until.clear()
        self.db = mongomock.MongoClient()["taxim_reliability_test"]
        store.ensure_indexes(self.db)
        p = patch("apps.geo.engine.store._db", return_value=self.db)
        p.start()
        self.addCleanup(p.stop)

    # 1. OSM timeout + 2. OSM connection failure -> Google/TomTom retournent Linpack / Esprim sans erreur
    def test_01_02_osm_timeout_and_connection_failure_isolated_and_google_succeeds(self):
        linpack_cand = Candidate(
            "google", "ChIJ_linpack", "PGH • LinPack",
            lat=35.721638, lon=10.7566345, secondary="Menzel Harb, Tunisie",
            category="corporate_office,point_of_interest,establishment", confidence=0.85,
        )
        for osm_err, exp_outcome in (
            (GeoTimeout("Overpass timeout"), "timeout"),
            (GeoProviderUnavailable("OSM DNS failed"), "unavailable"),
        ):
            cache.clear()
            health.reset()
            with (
                patch.object(GoogleProvider, "search", return_value=[linpack_cand]),
                patch.object(TomTomProvider, "search", return_value=[]),
                patch.object(OsmProvider, "search", side_effect=osm_err),
            ):
                out = search.search("Linpack", lat=MONASTIR_C100E[0], lon=MONASTIR_C100E[1])
                self.assertEqual(len(out["suggestions"]), 1)
                self.assertEqual(out["suggestions"][0]["main_text"], "PGH • LinPack")
                self.assertEqual(out["providers_status"]["google"]["outcome"], "ok_results")
                self.assertEqual(out["providers_status"]["tomtom"]["outcome"], "ok_empty")
                self.assertEqual(out["providers_status"]["osm"]["outcome"], exp_outcome)
                self.assertIn("osm", out["degraded_sources"])
                self.assertNotIn("tomtom", out["degraded_sources"])

    # 3. Google HTTP 429 & 4. Google HTTP 5xx -> TomTom prend le relais sans casser la recherche
    def test_03_04_google_429_and_5xx_failover_to_tomtom(self):
        tt_cand = Candidate("tomtom", "tt1", "Hôpital Fattouma Bourguiba", lat=35.768, lon=10.819, city="Monastir", category="hospital")
        for g_err, exp_outcome in (
            (GeoQuotaExceeded("429"), "rate_limited"),
            (GeoProviderUnavailable("503"), "unavailable"),
        ):
            cache.clear()
            health.reset()
            with (
                patch.object(GoogleProvider, "search", side_effect=g_err),
                patch.object(TomTomProvider, "search", return_value=[tt_cand]),
                patch.object(OsmProvider, "search", return_value=[]),
            ):
                out = search.search("Fattouma Bourguiba", lat=MONASTIR_C100E[0], lon=MONASTIR_C100E[1])
                self.assertEqual(len(out["suggestions"]), 1)
                self.assertEqual(out["suggestions"][0]["main_text"], "Hôpital Fattouma Bourguiba")
                self.assertEqual(out["providers_status"]["google"]["outcome"], exp_outcome)
                self.assertEqual(out["providers_status"]["tomtom"]["outcome"], "ok_results")

    # 5. TomTom indisponible -> Google continue
    def test_05_tomtom_unavailable_isolated(self):
        g_cand = Candidate("google", "ChIJ_esp", "Ecole Supérieur Privée d'Ingénieur de Monastir - ESPRIM",
                           secondary="C100e, Monastir, Tunisie", distance_m=9248, category="university")
        with (
            patch.object(GoogleProvider, "search", return_value=[g_cand]),
            patch.object(TomTomProvider, "search", side_effect=GeoProviderUnavailable("503")),
            patch.object(OsmProvider, "search", side_effect=GeoTimeout("timeout")),
        ):
            out = search.search("Esprim", lat=SAHLINE_RR82[0], lon=SAHLINE_RR82[1])
            self.assertEqual(len(out["suggestions"]), 1)
            self.assertEqual(out["suggestions"][0]["main_text"], "Ecole Supérieur Privée d'Ingénieur de Monastir - ESPRIM")
            self.assertEqual(out["providers_status"]["tomtom"]["outcome"], "unavailable")
            self.assertEqual(out["providers_status"]["osm"]["outcome"], "timeout")

    # 6. Repli OSM Overpass -> Nominatim /search en cas de timeout Overpass
    @patch("apps.geo.engine.providers.osm.ratelimit.acquire", return_value=0.0)
    @patch("apps.geo.engine.providers.osm.requests.get")
    @patch("apps.geo.engine.providers.osm.requests.post")
    def test_06_osm_overpass_timeout_recovers_via_nominatim_search(self, mock_post, mock_get, _rl):
        mock_post.side_effect = requests.Timeout()
        mock_get.return_value = _resp(200, [{
            "osm_type": "way", "osm_id": 9988, "name": "Ribat de Monastir",
            "display_name": "Ribat de Monastir, Monastir, Tunisie",
            "lat": "35.7762", "lon": "10.8331", "class": "historic", "type": "castle",
            "address": {"city": "Monastir", "country_code": "tn"}, "namedetails": {"name": "Ribat de Monastir"},
        }])
        res = OsmProvider().search(SearchQuery("Ribat de Monastir", lat=MONASTIR_C100E[0], lon=MONASTIR_C100E[1]))
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0].name, "Ribat de Monastir")
        self.assertEqual(res[0].attribution, osm_mod.ATTRIBUTION)

    # 7. Zéro résultat d'une source ≠ panne + 8. Déduplication multi-sources
    def test_07_08_empty_vs_error_and_multispource_dedup(self):
        g_lin = Candidate("google", "ChIJ_lin", "PGH • LinPack", lat=35.721638, lon=10.7566345, secondary="Menzel Harb", category="corporate_office")
        t_lin = Candidate("tomtom", "tt_lin", "PGH LinPack", lat=35.721650, lon=10.756640, city="Menzel Harb", category="company")
        with (
            patch.object(GoogleProvider, "search", return_value=[g_lin]),
            patch.object(TomTomProvider, "search", return_value=[t_lin]),
            patch.object(OsmProvider, "search", return_value=[]),
        ):
            out = search.search("Linpack", lat=MONASTIR_C100E[0], lon=MONASTIR_C100E[1])
            self.assertEqual(len(out["suggestions"]), 1)
            self.assertEqual(set(out["suggestions"][0]["sources"]), {"google", "tomtom"})
            self.assertEqual(out["providers_status"]["osm"]["outcome"], "ok_empty")
            self.assertEqual(out["degraded_sources"], [])

    # 9. Données malformées d'une source -> isolées sans planter les autres + rejet coordonnées invalides
    def test_09_malformed_provider_and_invalid_coords_rejected(self):
        bad_cand = Candidate("osm", "bad1", "", lat=0.0, lon=0.0)
        good_cand = Candidate("google", "g_ok", "PGH • LinPack", lat=35.721638, lon=10.7566345, category="corporate_office")
        with (
            patch.object(GoogleProvider, "search", return_value=[good_cand]),
            patch.object(TomTomProvider, "search", side_effect=GeoInvalidResponse("malformed json")),
            patch.object(OsmProvider, "search", return_value=[bad_cand]),
        ):
            out = search.search("Linpack", lat=MONASTIR_C100E[0], lon=MONASTIR_C100E[1])
            self.assertEqual(len(out["suggestions"]), 1)
            self.assertEqual(out["suggestions"][0]["main_text"], "PGH • LinPack")
            self.assertEqual(out["providers_status"]["tomtom"]["outcome"], "invalid_response")

    # 10. Toutes les sources externes indisponibles -> erreur structurée, jamais de résultat inventé ni cache empoisonné
    def test_10_all_providers_unavailable_raises_clean_error_without_poisoning_cache(self):
        with (
            patch.object(GoogleProvider, "search", side_effect=GeoTimeout("G timeout")),
            patch.object(TomTomProvider, "search", side_effect=GeoProviderUnavailable("TT 503")),
            patch.object(OsmProvider, "search", side_effect=GeoTimeout("OSM timeout")),
        ):
            with self.assertRaises(GeoTimeout):
                search.search("Linpack", lat=MONASTIR_C100E[0], lon=MONASTIR_C100E[1])

        # Reprise immédiate au tour suivant : aucun échec n'a été mis en cache
        health.reset()
        good = Candidate("google", "g_lin", "PGH • LinPack", lat=35.721638, lon=10.7566345, category="corporate_office")
        with (
            patch.object(GoogleProvider, "search", return_value=[good]),
            patch.object(TomTomProvider, "search", return_value=[]),
            patch.object(OsmProvider, "search", return_value=[]),
        ):
            out = search.search("Linpack", lat=MONASTIR_C100E[0], lon=MONASTIR_C100E[1])
            self.assertEqual(len(out["suggestions"]), 1)

    # Google Places searchText fallback quand autocomplete renvoie vide pour une entreprise
    def test_google_provider_falls_back_to_search_text_for_business_when_autocomplete_empty(self):
        with (
            patch("apps.geo.engine.providers.google.places.autocomplete", return_value={"suggestions": [], "provider": "google"}),
            patch("apps.geo.engine.providers.google.places.search_text", return_value={
                "places": [{
                    "place_id": "ChIJ_linpack_st",
                    "name": "PGH • LinPack",
                    "address": "PQC4+MM2, Menzel Harb, Tunisie",
                    "lat": 35.721638,
                    "lon": 10.7566345,
                    "distance_m": 6729,
                    "types": ["corporate_office", "point_of_interest"],
                    "primary_type": "corporate_office",
                }],
                "provider": "google",
            }) as mock_st,
        ):
            res = GoogleProvider().search(SearchQuery("Linpack", lat=MONASTIR_C100E[0], lon=MONASTIR_C100E[1]))
            mock_st.assert_called_once()
            self.assertEqual(len(res), 1)
            self.assertEqual(res[0].name, "PGH • LinPack")
            self.assertAlmostEqual(res[0].lat, 35.721638, places=5)
            self.assertAlmostEqual(res[0].lon, 10.7566345, places=5)
