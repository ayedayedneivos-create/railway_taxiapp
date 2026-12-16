"""Tests approfondis du Maps Engine : intention, matching AR/FR/EN, anti-confusion rue/établissement,
intégrité des marques, GPS dynamique multi-villes, localité explicite, expansion mondiale, déduplication multilingue,
recherche par catégorie Overture/interne, tolérance aux pannes et cache.
"""
from unittest.mock import MagicMock, patch

import mongomock
from django.core.cache import cache
from django.test import SimpleTestCase, override_settings

from apps.geo.engine import cache as engine_cache
from apps.geo.engine import dedup, health, lexicon, ranking, search, store
from apps.geo.engine.models import Candidate, SearchQuery
from apps.geo.engine.providers import osm as osm_mod
from apps.geo.engine.providers import overture as overture_mod
from apps.geo.engine.providers.google import GoogleProvider
from apps.geo.engine.providers.osm import OsmProvider
from apps.geo.engine.providers.tomtom import TomTomProvider
from apps.geo.errors import GeoProviderDenied, GeoQuotaExceeded, GeoTimeout

MONASTIR = (35.7672672, 10.8097062)
SOUSSE = (35.8256, 10.6369)
MAHDIA = (35.5047, 11.0622)
SFAX = (34.7406, 10.7603)
TUNIS = (36.8065, 10.1815)
GABES = (33.8815, 10.0982)
PARIS = (48.8566, 2.3522)


class LexiconAndIntentTests(SimpleTestCase):
    def test_multilingual_categories_and_brands(self):
        for q_text, exp_cat, exp_brand in (
            ("بنك الزيتونة", "bank", "zitouna"),
            ("Banque Zitouna", "bank", "zitouna"),
            ("Zitouna Bank", "bank", "zitouna"),
            ("bank zitouna monastir", "bank", "zitouna"),
            ("Biat bank monastir", "bank", "biat"),
            ("بنك الأمان المنستير", "bank", "amen"),
            ("pharmacie", "pharmacy", None),
            ("صيدلية", "pharmacy", None),
            ("restaurant", "restaurant", None),
            ("مطعم", "restaurant", None),
            ("hôtel", "hotel", None),
            ("محطة", "station", None),
        ):
            q = SearchQuery(q_text)
            self.assertEqual(q.intent.category, exp_cat, q_text)
            if exp_brand:
                self.assertIn(exp_brand, q.intent.brands.values(), q_text)

    def test_street_words_are_not_confused_with_bank_brands(self):
        # « نهج الزيتون » (olivier) ≠ marque Zitouna ; « نهج الأمانة » ≠ marque Amen
        self.assertEqual(lexicon.brands_in_text(SearchQuery("نهج الزيتون").norm), set())
        self.assertEqual(lexicon.brands_in_text(SearchQuery("نهج الأمانة").norm), set())
        self.assertEqual(lexicon.candidate_kind("street", SearchQuery("نهج الزيتون").norm), "street")
        self.assertEqual(lexicon.candidate_kind(None, SearchQuery("نهج الأمانة").norm), "street")
        self.assertEqual(lexicon.candidate_kind("point_of_interest,bank,finance", "مصرف الزيتونة"), "poi")


class RankingIntentAndMultiGpsTests(SimpleTestCase):
    def test_zitouna_arabic_excludes_street_and_ranks_by_proximity_across_synonyms(self):
        """Cas réel : « بنك الزيتونة » depuis Monastir → Monastir (2 km) > Sousse (20 km) > Mahdia (37 km) > Sfax > Tunis,
        et « نهج الزيتون » à 600 m ne passe jamais devant une banque Zitouna."""
        q = SearchQuery("بنك الزيتونة", lat=MONASTIR[0], lon=MONASTIR[1])
        cands = [
            Candidate("tomtom", "st1", "نهج الزيتون", lat=35.7640, lon=10.8120, secondary="المنستير", category="street", rank_prior=0.95),
            Candidate("tomtom", "tunis", "بنك الزيتونة", lat=TUNIS[0], lon=TUNIS[1], secondary="تونس", category="bank", rank_prior=0.93),
            Candidate("tomtom", "sfax", "بنك الزيتونة", lat=SFAX[0], lon=SFAX[1], secondary="صفاقس", category="bank", rank_prior=0.90),
            Candidate("tomtom", "mahdia", "مصرف الزيتونة", lat=MAHDIA[0], lon=MAHDIA[1], secondary="المهدية", category="bank", rank_prior=0.70),
            Candidate("google", "sousse", "مصرف الزيتونة", secondary="سوسة، تونس", distance_m=19900, category="bank,finance", rank_prior=0.86),
            Candidate("google", "mon", "مصرف الزيتونة", secondary="المنستير، تونس", distance_m=2100, category="bank,finance", rank_prior=0.93),
        ]
        ranked = ranking.rank(cands, q)
        ids = [c.source_id for c in ranked]
        self.assertEqual(ids[0], "mon")
        self.assertEqual(ids[1], "sousse")
        self.assertLess(ids.index("mahdia"), ids.index("sfax"))
        self.assertLess(ids.index("sfax"), ids.index("tunis"))
        self.assertNotIn("st1", ids[:4])

    def test_amen_monastir_drops_streets_and_competing_banks(self):
        """Cas réel capture 2 : « بنك الأمان المنستير » ne doit montrer ni « نهج الأمانة » ni « التجاري بنك » avant AMEN Bank."""
        q = SearchQuery("بنك الأمان المنستير", lat=MONASTIR[0], lon=MONASTIR[1])
        cands = [
            Candidate("tomtom", "s1", "نهج الأمانة", lat=35.766, lon=10.810, secondary="نهج الأمانة، المنستير", category="street", rank_prior=1.0),
            Candidate("tomtom", "s2", "نهج الزمان", lat=35.765, lon=10.811, secondary="نهج الزمان، المنستير", category="street", rank_prior=0.93),
            Candidate("tomtom", "att", "التجاري بنك", lat=35.768, lon=10.812, secondary="شارع الحبيب بورقيبة، المنستير", category="bank", rank_prior=0.86),
            Candidate("tomtom", "ubci", "UBCI Monastir", lat=35.769, lon=10.813, secondary="المنستير", category="bank", rank_prior=0.79),
            Candidate("tomtom", "amen", "AMEN Monastir", lat=35.770, lon=10.815, secondary="شارع القائد الأعلى، المنستير", category="bank", rank_prior=0.72),
        ]
        ranked = ranking.rank(cands, q)
        self.assertTrue(ranked)
        self.assertEqual(ranked[0].source_id, "amen")
        top_ids = [c.source_id for c in ranked]
        self.assertNotIn("att", top_ids)
        self.assertNotIn("ubci", top_ids)
        self.assertNotIn("s1", top_ids)

    def test_biat_monastir_ranks_banks_above_closer_street(self):
        q = SearchQuery("Biat bank monastir", lat=MONASTIR[0], lon=MONASTIR[1])
        cands = [
            Candidate("tomtom", "rue", "Rue Bani Hassen", lat=35.768, lon=10.810, secondary="Monastir", category="street", rank_prior=0.72),
            Candidate("tomtom", "biat1", "BIAT", lat=35.771, lon=10.818, secondary="Avenue Hédi Chaker, Monastir", category="bank", rank_prior=1.0),
            Candidate("tomtom", "biat2", "BIAT 2 - Monastir", lat=35.775, lon=10.825, secondary="Monastir", category="bank", rank_prior=0.93),
        ]
        ranked = ranking.rank(cands, q)
        self.assertEqual([c.source_id for c in ranked[:2]], ["biat1", "biat2"])
        self.assertNotIn("rue", [c.source_id for c in ranked])

    def test_dynamic_gps_adapts_to_any_city_without_hardcoding(self):
        """Même requête « Banque Zitouna » depuis Monastir, Sfax, Tunis, Gabès : la ville du GPS passe toujours #1."""
        branches = [
            Candidate("tomtom", "mon", "Banque Zitouna", lat=MONASTIR[0], lon=MONASTIR[1], city="Monastir", secondary="Monastir", category="bank"),
            Candidate("tomtom", "sfax", "Banque Zitouna", lat=SFAX[0], lon=SFAX[1], city="Sfax", secondary="Sfax", category="bank"),
            Candidate("tomtom", "tunis", "Banque Zitouna", lat=TUNIS[0], lon=TUNIS[1], city="Tunis", secondary="Tunis", category="bank"),
            Candidate("tomtom", "gabes", "Banque Zitouna", lat=GABES[0], lon=GABES[1], city="Gabès", secondary="Gabès", category="bank"),
        ]
        for expected_id, pos in (("mon", MONASTIR), ("sfax", SFAX), ("tunis", TUNIS), ("gabes", GABES)):
            q = SearchQuery("Banque Zitouna", lat=pos[0], lon=pos[1])
            ranked = ranking.rank([Candidate.from_dict(c.to_dict()) for c in branches], q)
            self.assertEqual(ranked[0].source_id, expected_id, f"GPS={expected_id}")

    def test_explicit_distant_locality_overrides_gps_proximity(self):
        """GPS à Monastir + « Banque Zitouna Tunis » → Tunis passe #1 (même si Monastir a « , Tunisie » dans son adresse) ;
        GPS à Sfax + « Banque Zitouna Monastir » → Monastir passe #1."""
        branches = [
            Candidate("google", "mon", "Agence Banque Zitouna Monastir", distance_m=1200, secondary="Monastir, Tunisie", category="bank,finance", rank_prior=1.0),
            Candidate("google", "tunis", "Agence Banque Zitouna Bab Bnet", distance_m=128000, secondary="Boulevard Bab Benet, Tunis, Tunisie", category="bank,finance", rank_prior=0.85),
            Candidate("tomtom", "sfax", "Banque Zitouna", lat=SFAX[0], lon=SFAX[1], city="Sfax", secondary="Route de Tunis, Sfax", category="bank"),
        ]
        r_tunis = ranking.rank([Candidate.from_dict(c.to_dict()) for c in branches], SearchQuery("Banque Zitouna Tunis", lat=MONASTIR[0], lon=MONASTIR[1]))
        self.assertEqual(r_tunis[0].source_id, "tunis")

        r_mon = ranking.rank([Candidate.from_dict(c.to_dict()) for c in branches], SearchQuery("Banque Zitouna Monastir", lat=SFAX[0], lon=SFAX[1]))
        self.assertEqual(r_mon[0].source_id, "mon")


class MultilingualDedupAndCategoryStoreTests(SimpleTestCase):
    def test_multilingual_same_brand_merges_while_distinct_brands_and_streets_never_merge(self):
        g_z = Candidate("google", "ChIJ_z", "مصرف الزيتونة", distance_m=1200, category="bank,finance")
        t_z = Candidate("tomtom", "tt_z", "Banque Zitouna Agence Monastir", lat=35.770, lon=10.815, distance_m=1215, category="bank")
        self.assertEqual(dedup.classify(g_z, t_z).level, "confirmed")

        # Deux banques différentes à 15 m l'une de l'autre : JAMAIS fusionnées
        biat = Candidate("tomtom", "tt_biat", "BIAT", lat=35.7700, lon=10.8150, category="bank")
        bna = Candidate("osm", "n_bna", "BNA", lat=35.7701, lon=10.8150, category="amenity:bank")
        self.assertEqual(dedup.classify(biat, bna).level, "distinct")

        # Une rue et une banque à 20 m : JAMAIS fusionnées
        rue = Candidate("tomtom", "tt_rue", "نهج الزيتون", lat=35.7700, lon=10.8150, category="street")
        self.assertEqual(dedup.classify(t_z, rue).level, "distinct")

    def test_local_and_overture_category_search_works_in_arabic_french_english(self):
        db = mongomock.MongoClient()["taxim_test_cat"]
        store.ensure_indexes(db)
        store.upsert_candidate(
            Candidate("overture", "ov-ph-1", "Ibn Sina", lat=SOUSSE[0], lon=SOUSSE[1], city="Sousse", country="TN",
                      category="pharmacy", confidence=0.9, attribution=overture_mod.ATTRIBUTION),
            db=db,
        )
        for q_text in ("صيدلية", "pharmacie", "pharmacy"):
            res = store.search_local(SearchQuery(q_text, lat=SOUSSE[0], lon=SOUSSE[1]), provider="overture", db=db)
            self.assertEqual(len(res), 1, q_text)
            self.assertEqual(res[0].name, "Ibn Sina")


@override_settings(
    MAPS_ENGINE_ENABLED=True,
    GOOGLE_PLACES_ENABLED=True,
    TOMTOM_ENABLED=True,
    OSM_ENABLED=True,
    OVERTURE_ENABLED=True,
    INTERNAL_PLACES_ENABLED=True,
    GOOGLE_MAPS_SERVER_KEY="FAKE_G",
    TOMTOM_API_KEY="FAKE_T",
    MAPS_REGION_CODES=["TN"],
    OVERPASS_URLS=["https://ov1.test/api", "https://ov2.test/api"],
    MAPS_ENGINE_OVERRIDES={"persist_async": False, "persist_usage": False, "persist_results": False},
)
class ResilienceGlobalAndCacheTests(SimpleTestCase):
    def setUp(self):
        cache.clear()
        health.reset()
        osm_mod._down_until.clear()
        self.db = mongomock.MongoClient()["taxim_test_resilience"]
        store.ensure_indexes(self.db)
        self.db_patch = patch("apps.geo.engine.store._db", return_value=self.db)
        self.db_patch.start()
        self.addCleanup(self.db_patch.stop)

    def test_google_timeout_returns_tomtom_biat_results_without_error(self):
        """Cas réel « Biat bank monastir » : Google expire, TomTom répond → résultats BIAT retournés en HTTP 200."""
        with (
            patch.object(GoogleProvider, "search", side_effect=GeoTimeout("Google timeout")),
            patch.object(TomTomProvider, "search", return_value=[
                Candidate("tomtom", "tt1", "BIAT", lat=35.771, lon=10.818, secondary="Avenue Hédi Chaker, Monastir", category="bank", confidence=0.9),
                Candidate("tomtom", "tt2", "BIAT 2 - Monastir", lat=35.775, lon=10.825, secondary="Monastir", category="bank", confidence=0.85),
            ]),
            patch.object(OsmProvider, "search", side_effect=GeoTimeout("Overpass timeout")),
        ):
            out = search.search("Biat bank monastir", lat=MONASTIR[0], lon=MONASTIR[1], session="s1")
            self.assertEqual(len(out["suggestions"]), 2)
            self.assertEqual(out["suggestions"][0]["main_text"], "BIAT")
            self.assertIn("tomtom", out["sources_used"])
            self.assertIn("google", out["degraded_sources"])
            self.assertIn("osm", out["degraded_sources"])

    def test_automatic_global_expansion_finds_tour_eiffel_from_monastir(self):
        """GPS à Monastir + « Tour Eiffel » sans country=* : passe 1 en TN vide → expansion mondiale auto → Tour Eiffel Paris."""
        def fake_tt(q: SearchQuery):
            if q.country == "*":
                return [Candidate("tomtom", "tt_eiffel", "Tour Eiffel", lat=48.8584, lon=2.2945, city="Paris", country="FR", category="landmark", confidence=0.95)]
            return []

        with (
            patch.object(GoogleProvider, "search", return_value=[]),
            patch.object(TomTomProvider, "search", side_effect=fake_tt),
            patch.object(OsmProvider, "search", return_value=[]),
        ):
            out = search.search("Tour Eiffel", lat=MONASTIR[0], lon=MONASTIR[1])
            self.assertEqual(len(out["suggestions"]), 1)
            self.assertEqual(out["suggestions"][0]["main_text"], "Tour Eiffel")
            self.assertTrue(out["providers_status"]["tomtom"].get("global_fallback"))

    def test_all_external_fail_returns_internal_verified_match_instead_of_error(self):
        store.upsert_candidate(
            Candidate("osm", "n_hosp", "Hôpital Fattouma Bourguiba", lat=35.768, lon=10.819, city="Monastir", country="TN",
                      category="amenity:hospital", confidence=0.9, attribution=osm_mod.ATTRIBUTION),
            db=self.db,
        )
        with (
            patch.object(GoogleProvider, "search", side_effect=GeoTimeout("G timeout")),
            patch.object(TomTomProvider, "search", side_effect=GeoQuotaExceeded("TT 429")),
            patch.object(OsmProvider, "search", side_effect=GeoProviderDenied("OSM 503")),
        ):
            out = search.search("Fattouma Bourguiba", lat=MONASTIR[0], lon=MONASTIR[1])
            self.assertEqual(len(out["suggestions"]), 1)
            self.assertEqual(out["suggestions"][0]["main_text"], "Hôpital Fattouma Bourguiba")
            self.assertIn("internal", out["sources_used"])
            self.assertEqual(out["providers_status"]["internal"]["status"], "ok")
            self.assertEqual(out["providers_status"]["google"]["status"], "error")
            self.assertEqual(out["providers_status"]["tomtom"]["status"], "error")
            self.assertEqual(out["providers_status"]["osm"]["status"], "error")

    def test_no_gps_allows_explicit_search_without_invented_coordinates(self):
        with (
            patch.object(GoogleProvider, "search", return_value=[]),
            patch.object(TomTomProvider, "search", return_value=[
                Candidate("tomtom", "tt_sfax", "Banque Zitouna", lat=SFAX[0], lon=SFAX[1], city="Sfax", secondary="Sfax", category="bank"),
            ]),
        ):
            out = search.search("Banque Zitouna Sfax", lat=None, lon=None)
            self.assertEqual(len(out["suggestions"]), 1)
            self.assertIsNone(out["suggestions"][0]["distance_m"])
            self.assertEqual(out["providers_status"]["osm"]["status"], "skipped")
            self.assertEqual(out["providers_status"]["osm"]["reason"], "no_position")
            self.assertNotIn("osm", out["degraded_sources"])

    @patch("apps.geo.engine.providers.osm.ratelimit.acquire", return_value=0.0)
    @patch("apps.geo.engine.providers.osm.requests.post")
    def test_overpass_server_cooldown_skips_429_server_on_next_call(self, mock_post, _rl):
        r429 = MagicMock(status_code=429)
        r200 = MagicMock(status_code=200)
        r200.json.return_value = {"elements": []}
        mock_post.side_effect = [r429, r200, r200]

        osm_mod.overpass("[out:json];out;", 5.0)
        self.assertEqual(mock_post.call_count, 2)
        # Second appel : ov1 est en cooldown (429), on va directement sur ov2 sans perdre de temps
        osm_mod.overpass("[out:json];out;", 5.0)
        self.assertEqual(mock_post.call_count, 3)
        self.assertEqual(mock_post.call_args.args[0], "https://ov2.test/api")

    @patch("apps.geo.engine.providers.osm.ratelimit.acquire", return_value=0.0)
    @patch("apps.geo.engine.providers.osm.requests.post")
    def test_overpass_504_and_invalid_html_trigger_failover_and_cooldown(self, mock_post, _rl):
        r504 = MagicMock(status_code=504)
        r_html = MagicMock(status_code=200)
        r_html.json.side_effect = ValueError("not json")
        r200 = MagicMock(status_code=200)
        r200.json.return_value = {"elements": [{"type": "node", "id": 1, "lat": 35.77, "lon": 10.81, "tags": {"name": "BIAT", "amenity": "bank"}}]}

        # 504 sur serveur 1 → bascule vers serveur 2
        mock_post.side_effect = [r504, r200]
        data = osm_mod.overpass("[out:json];out;", 5.0)
        self.assertEqual(len(data["elements"]), 1)
        self.assertIn("https://ov1.test/api", osm_mod._down_until)

        # Tous les serveurs en panne (504 + HTML invalide) → lève une erreur sans planter les autres fournisseurs
        osm_mod._down_until.clear()
        mock_post.side_effect = [r504, r_html]
        with self.assertRaises((GeoTimeout, GeoProviderDenied)):
            osm_mod.overpass("[out:json];out;", 5.0)
        self.assertIn("https://ov1.test/api", osm_mod._down_until)
        self.assertIn("https://ov2.test/api", osm_mod._down_until)

    def test_single_provider_available_google_only_or_tomtom_only_returns_results(self):
        # Google seul disponible (TomTom 504/timeout + OSM 429)
        with (
            patch.object(GoogleProvider, "search", return_value=[
                Candidate("google", "ChIJ_g", "BIAT", secondary="Monastir, Tunisie", distance_m=900, category="bank,finance", confidence=0.8),
            ]),
            patch.object(TomTomProvider, "search", side_effect=GeoTimeout("TomTom timeout")),
            patch.object(OsmProvider, "search", side_effect=GeoQuotaExceeded("Overpass 429")),
        ):
            out = search.search("BIAT", lat=MONASTIR[0], lon=MONASTIR[1])
            self.assertEqual(len(out["suggestions"]), 1)
            self.assertEqual(out["sources_used"], ["google"])
            self.assertEqual(out["degraded_sources"], ["osm", "tomtom"])

        # TomTom seul disponible (Google quota + OSM 504)
        health.reset()
        cache.clear()
        with (
            patch.object(GoogleProvider, "search", side_effect=GeoQuotaExceeded("Google 429")),
            patch.object(TomTomProvider, "search", return_value=[
                Candidate("tomtom", "tt_g", "BIAT", lat=35.771, lon=10.818, city="Monastir", secondary="Monastir", category="bank", confidence=0.9),
            ]),
            patch.object(OsmProvider, "search", side_effect=GeoTimeout("Overpass 504")),
        ):
            out = search.search("BIAT", lat=MONASTIR[0], lon=MONASTIR[1])
            self.assertEqual(len(out["suggestions"]), 1)
            self.assertEqual(out["sources_used"], ["tomtom"])
            self.assertEqual(out["degraded_sources"], ["google", "osm"])

    def test_empty_cache_uses_short_ttl(self):
        with patch("apps.geo.engine.cache.django_cache.set") as mock_set:
            engine_cache.get_or_fetch("maps:osm:empty_key", 21600, lambda: [])
            self.assertEqual(mock_set.call_args.args[2], 30)
            engine_cache.get_or_fetch("maps:osm:full_key", 21600, lambda: [Candidate("osm", "n1", "BIAT", lat=35.7, lon=10.8)])
            self.assertEqual(mock_set.call_args.args[2], 21600)

    def test_arabic_brand_transliteration_fallback_recovers_latin_indexed_banks(self):
        def fake_tt(q: SearchQuery):
            if "biat" in q.norm:
                return [Candidate("tomtom", "tt_b1", "BIAT", lat=35.771, lon=10.818, city="Monastir", secondary="Monastir", category="bank", confidence=0.9)]
            return []

        with (
            patch.object(GoogleProvider, "search", return_value=[]),
            patch.object(TomTomProvider, "search", side_effect=fake_tt),
            patch.object(OsmProvider, "search", return_value=[]),
        ):
            out = search.search("بنك بياط", lat=MONASTIR[0], lon=MONASTIR[1])
            self.assertEqual(len(out["suggestions"]), 1)
            self.assertEqual(out["suggestions"][0]["main_text"], "BIAT")
            self.assertTrue(out["providers_status"]["tomtom"].get("brand_translit_fallback"))

    def test_all_external_fail_error_names_exact_failing_providers_and_causes(self):
        with (
            patch.object(GoogleProvider, "search", side_effect=GeoQuotaExceeded("429")),
            patch.object(TomTomProvider, "search", side_effect=GeoTimeout("timeout")),
            patch.object(OsmProvider, "search", side_effect=GeoProviderDenied("503")),
        ):
            with self.assertRaises(GeoQuotaExceeded) as ctx:
                search.search("inexistant_xyz", lat=MONASTIR[0], lon=MONASTIR[1])
            msg = ctx.exception.message
            self.assertIn("Google Places (quota atteint)", msg)
            self.assertIn("TomTom (délai dépassé)", msg)
            self.assertIn("OpenStreetMap (accès refusé)", msg)
            self.assertEqual(ctx.exception.detail["providers"], {"google": "quota", "osm": "denied", "tomtom": "timeout"})

