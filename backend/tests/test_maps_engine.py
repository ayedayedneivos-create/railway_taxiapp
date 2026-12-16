"""Suite complète de tests unitaires, backend et d'intégration (simulés / mongomock) du Taxi Tunisie Maps Engine.

Couvre :
- Normalisation multilingue (français, arabe, translittération, fautes de frappe) ;
- Connecteurs indépendants (Google, TomTom, OSM/Overpass, Overture Maps, base interne) ;
- Déduplication / fusion (doublons confirmés, probables, chaînes/succursales, homonymes) ;
- Classement GPS + pertinence textuelle + destinations lointaines + international ;
- Confiance, validation automatique, politique de conservation (Google/TomTom non stockés) ;
- Santé, disjoncteur, quotas, cache et singleflight (concurrence) ;
- Orchestrateur multi-sources & isolation des pannes de chaque fournisseur ;
- Endpoints HTTP DRF (autocomplete, details mp_*, statut admin, validation manuelle) et commande manage.py maps_engine ;
- Index géospatiaux MongoDB (create_indexes).
"""
import gzip
import json
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import mongomock
import requests
from django.core.cache import cache
from django.core.management import call_command
from django.test import SimpleTestCase, override_settings
from io import StringIO
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.geo import views
from apps.geo.engine import cache as engine_cache
from apps.geo.engine import dedup, discovery, health, ranking, schema, search, store, trust
from apps.geo.engine import text as T
from apps.geo.engine.models import Candidate, SearchQuery
from apps.geo.engine.providers import GoogleProvider, InternalProvider, OsmProvider, OvertureProvider, TomTomProvider
from apps.geo.engine.providers import osm as osm_mod
from apps.geo.engine.providers import overture as overture_mod
from apps.geo.errors import GeoProviderDenied, GeoQuotaExceeded, GeoTimeout
from persistence.migrations.create_indexes import create_indexes

FAKE_GOOGLE_KEY = "AIzaFAKE_GOOGLE_KEY_FOR_TESTS_000000"
FAKE_TOMTOM_KEY = "FAKE_TOMTOM_SECRET_KEY_NOT_REAL_999"
MONASTIR = (35.7643, 10.8113)
TUNIS = (36.8065, 10.1815)
PARIS = (48.8566, 2.3522)


def _mock_resp(data, status=200, headers=None):
    r = MagicMock()
    r.status_code = status
    r.headers = headers or {}
    r.json.return_value = data
    return r


class _FakeUser:
    id = "passenger-1"
    is_authenticated = True


# ═════════════════════════════════════════════════════════════════════════════════════════════════════════
# 1. NORMALISATION MULTILINGUE & TEXTE
# ═════════════════════════════════════════════════════════════════════════════════════════════════════════
class TextNormalizationTests(SimpleTestCase):
    def test_french_accents_punctuation_and_arabic_normalization(self):
        self.assertEqual(T.normalize("Rond-Point  3 Août!"), "rond point 3 aout")
        self.assertEqual(T.normalize("أحمد  إبراهيم  فاطمة"), "احمد ابراهيم فاطمه")
        self.assertEqual(T.normalize("١٢٣"), "123")
        self.assertTrue(T.has_arabic("المنستير"))
        self.assertFalse(T.has_arabic("Monastir"))

    def test_transliteration_skeleton_bridges_arabic_and_latin(self):
        self.assertEqual(T.skeleton(T.normalize("المنستير")), T.skeleton(T.normalize("Monastir")))
        score = T.text_score(T.normalize("المنستير"), [T.normalize("Monastir")], T.skeleton(T.normalize("المنستير")))
        self.assertGreaterEqual(score, 0.7)

    def test_fuzzy_typo_and_partial_match(self):
        self.assertGreaterEqual(T.text_score(T.normalize("pharmcie"), [T.normalize("Pharmacie Centrale")]), 0.65)
        self.assertGreaterEqual(T.text_score(T.normalize("biat mona"), [T.normalize("BIAT Monastir")]), 0.85)
        self.assertEqual(T.text_score(T.normalize("biat"), [T.normalize("BIAT")]), 1.0)


# ═════════════════════════════════════════════════════════════════════════════════════════════════════════
# 2. CONNECTEURS INDÉPENDANTS (TomTom, OSM, Overture, Google)
# ═════════════════════════════════════════════════════════════════════════════════════════════════════════
class TomTomProviderTests(SimpleTestCase):
    @override_settings(TOMTOM_ENABLED=True, TOMTOM_API_KEY="")
    def test_disabled_cleanly_when_key_missing(self):
        ok, reason = TomTomProvider().enabled()
        self.assertFalse(ok)
        self.assertEqual(reason, "no_key")

    @override_settings(TOMTOM_ENABLED=True, TOMTOM_API_KEY=FAKE_TOMTOM_KEY, MAPS_REGION_CODES=["TN"])
    @patch("apps.geo.engine.providers.tomtom.requests.get")
    def test_parse_poi_and_international_country_and_no_key_leak_in_logs(self, mock_get):
        mock_get.return_value = _mock_resp({
            "results": [{
                "type": "POI", "id": "tt-biat-1", "score": 0.95, "dist": 1200.0,
                "poi": {"name": "BIAT Agence Monastir", "brands": [{"name": "BIAT"}], "categories": ["bank"]},
                "address": {"freeformAddress": "Av. Habib Bourguiba, Monastir", "municipality": "Monastir",
                            "countrySubdivision": "Monastir", "countryCode": "TN"},
                "position": {"lat": 35.7724, "lon": 10.8291},
            }]
        })
        q = SearchQuery("BIAT", lat=MONASTIR[0], lon=MONASTIR[1])
        res = TomTomProvider().search(q)
        self.assertEqual(len(res), 1)
        self.assertEqual((res[0].provider, res[0].name, res[0].category, res[0].country), ("tomtom", "BIAT Agence Monastir", "bank", "TN"))
        self.assertIn("BIAT", res[0].aliases)
        self.assertEqual(mock_get.call_args.kwargs["params"]["countrySet"], "TN")

        # Recherche internationale (Paris) : ne force pas TN
        q_paris = SearchQuery("Tour Eiffel", lat=PARIS[0], lon=PARIS[1])
        TomTomProvider().search(q_paris)
        self.assertNotIn("countrySet", mock_get.call_args.kwargs["params"])

        # Erreur 403 : GeoProviderDenied et la clé n'apparaît jamais dans les logs
        mock_get.return_value = _mock_resp({"error": FAKE_TOMTOM_KEY}, status=403, headers={"Tracking-ID": "tr-1"})
        with self.assertLogs("apps.geo.engine.providers.tomtom", level="WARNING") as logs:
            with self.assertRaises(GeoProviderDenied):
                TomTomProvider().search(q)
        self.assertNotIn(FAKE_TOMTOM_KEY, "\n".join(logs.output))

        # Erreur 429 : GeoQuotaExceeded ; Timeout : GeoTimeout
        mock_get.return_value = _mock_resp({}, status=429)
        with self.assertRaises(GeoQuotaExceeded):
            TomTomProvider().search(q)
        mock_get.side_effect = requests.Timeout()
        with self.assertRaises(GeoTimeout):
            TomTomProvider().search(q)


class OsmProviderTests(SimpleTestCase):
    @override_settings(OSM_ENABLED=True, OVERPASS_URLS=["https://ov1.test/api", "https://ov2.test/api"])
    @patch("apps.geo.engine.providers.osm.ratelimit.acquire", return_value=0.0)
    @patch("apps.geo.engine.providers.osm.requests.post")
    def test_failover_between_overpass_servers_and_odbl_attribution(self, mock_post, _rl):
        mock_post.side_effect = [
            requests.Timeout(),
            _mock_resp({"elements": [{
                "type": "node", "id": 12345, "lat": 35.7724, "lon": 10.8291,
                "tags": {"name": "BIAT Monastir", "name:ar": "بنك تونس العربي الدولي", "amenity": "bank", "addr:city": "Monastir"},
            }]}),
        ]
        res = OsmProvider().search(SearchQuery("biat", lat=MONASTIR[0], lon=MONASTIR[1]))
        self.assertEqual(mock_post.call_count, 2)
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0].source_id, "n12345")
        self.assertEqual(res[0].attribution, osm_mod.ATTRIBUTION)
        self.assertIn("بنك تونس العربي الدولي", res[0].aliases)

    def test_skips_cleanly_without_gps_position(self):
        with self.assertRaises(health.ProviderSkipped):
            OsmProvider().search(SearchQuery("biat", lat=None, lon=None))


class OvertureProviderAndImporterTests(SimpleTestCase):
    def setUp(self):
        self.db = mongomock.MongoClient()["taxim_test_overture"]

    def test_import_geojson_and_ndjson_gz_filters_bbox_country_confidence_and_searches(self):
        features = [
            {
                "type": "Feature", "id": "ov-biat-monastir",
                "geometry": {"type": "Point", "coordinates": [10.8290, 35.7725]},
                "properties": {
                    "names": {"primary": "BIAT Nouvelle Agence", "common": {"ar": "وكالة بيات الجديدة"}},
                    "categories": {"primary": "bank", "alternate": ["financial_service"]},
                    "confidence": 0.91,
                    "operating_status": "open",
                    "addresses": [{"freeform": "Avenue de la Corniche", "locality": "Monastir", "region": "Monastir", "country": "TN"}],
                    "sources": [{"dataset": "meta"}],
                },
            },
            {   # Sous le seuil de confiance (0.5) → filtré
                "type": "Feature", "id": "ov-low-conf",
                "geometry": {"type": "Point", "coordinates": [10.8291, 35.7726]},
                "properties": {"names": {"primary": "Lieu Douteux"}, "confidence": 0.2, "addresses": [{"country": "TN"}]},
            },
            {   # Hors emprise / pays différent → filtré
                "type": "Feature", "id": "ov-paris",
                "geometry": {"type": "Point", "coordinates": [2.2945, 48.8584]},
                "properties": {"names": {"primary": "Tour Eiffel"}, "confidence": 0.99, "addresses": [{"country": "FR", "locality": "Paris"}]},
            },
        ]
        with tempfile.TemporaryDirectory() as tmp:
            gz_path = Path(tmp) / "tunisia_places.geojsonseq.gz"
            with gzip.open(gz_path, "wt", encoding="utf-8") as fh:
                for f in features:
                    fh.write(json.dumps(f, ensure_ascii=False) + "\n")

            stats = overture_mod.import_file(gz_path, bbox=(35.7, 10.7, 35.85, 10.9), country="TN", release="2026-10", db=self.db)
            self.assertEqual(stats["read"], 3)
            self.assertEqual(stats["filtered"], 2)
            self.assertEqual(stats["inserted"], 1)

            # Recherche locale Overture (français et arabe)
            with patch("apps.geo.engine.store._db", return_value=self.db):
                fr_hits = OvertureProvider().search(SearchQuery("BIAT Nouvelle", lat=MONASTIR[0], lon=MONASTIR[1]))
                ar_hits = OvertureProvider().search(SearchQuery("وكالة بيات", lat=MONASTIR[0], lon=MONASTIR[1]))
                self.assertEqual(len(fr_hits), 1)
                self.assertEqual(len(ar_hits), 1)
                self.assertEqual(fr_hits[0].attribution, overture_mod.ATTRIBUTION)
                # InternalProvider exclut les documents purement Overture (indépendance d'Overture)
                int_hits = InternalProvider().search(SearchQuery("BIAT Nouvelle", lat=MONASTIR[0], lon=MONASTIR[1]))
                self.assertEqual(len(int_hits), 0)


# ═════════════════════════════════════════════════════════════════════════════════════════════════════════
# 3. DÉDUPLICATION, FUSION, CLASSEMENT & CONFIANCE
# ═════════════════════════════════════════════════════════════════════════════════════════════════════════
class DedupRankingTrustTests(SimpleTestCase):
    def test_dedup_merges_confirmed_keeps_distinct_branches_and_flags_probables(self):
        a = Candidate("osm", "n1", "BIAT Agence Corniche", lat=35.7725, lon=10.8290, city="Monastir", category="bank", confidence=0.8)
        b = Candidate("overture", "ov1", "BIAT Agence Corniche", lat=35.7726, lon=10.8291, city="Monastir", category="bank", confidence=0.9)
        branch2 = Candidate("tomtom", "tt2", "BIAT Agence Corniche", lat=35.8256, lon=10.6369, city="Sousse", category="bank", confidence=0.85)
        google_same = Candidate("google", "ChIJ_biat1", "BIAT Agence Corniche", distance_m=1850, confidence=0.8)
        a.distance_m = 1840

        self.assertEqual(dedup.classify(a, b).level, "confirmed")
        self.assertEqual(dedup.classify(a, branch2).level, "similar")        # autre branche à Sousse : jamais fusionnée
        self.assertEqual(dedup.classify(google_same, a).level, "confirmed")  # Google sans coords : même anneau de distance + nom identique

        merged, _prob = dedup.cluster([a, b, branch2, google_same])
        self.assertEqual(len(merged), 2)
        biat_monastir = next(c for c in merged if c.city == "Monastir")
        self.assertEqual(set(biat_monastir.sources), {"google", "osm", "overture"})
        self.assertIn("google", biat_monastir.external_ids)

    def test_ranking_prefers_local_match_but_keeps_far_and_exact_destinations_findable(self):
        rp_monastir = Candidate("osm", "n1", "Rond-point 3 Août", lat=35.7700, lon=10.8200, city="Monastir", confidence=0.8)
        rp_tunis = Candidate("osm", "n2", "Rond-point 3 Août", lat=36.8065, lon=10.1815, city="Tunis", confidence=0.8)
        q_mon = SearchQuery("Rond-point 3 Août", lat=MONASTIR[0], lon=MONASTIR[1])
        ranked = ranking.rank([rp_tunis, rp_monastir], q_mon)
        self.assertEqual([c.city for c in ranked], ["Monastir", "Tunis"])

        # Destination lointaine volontaire depuis Monastir : reste trouvable et première
        tech = Candidate("tomtom", "t1", "Technopôle El Gazala", lat=36.8942, lon=10.1873, city="Ariana", confidence=0.85)
        weak_local = Candidate("osm", "n3", "El Café", lat=35.7644, lon=10.8114, city="Monastir", confidence=0.5)
        q_far = SearchQuery("Technopole El Gazala", lat=MONASTIR[0], lon=MONASTIR[1])
        ranked_far = ranking.rank([weak_local, tech], q_far)
        self.assertEqual(ranked_far[0].name, "Technopôle El Gazala")

    def test_trust_requires_multiple_sources_and_blocks_contradictory_coords(self):
        single = {
            "name": "BIAT Corniche", "category": "bank", "location": {"type": "Point", "coordinates": [10.829, 35.772]},
            "sources": [{"provider": "osm", "confidence": 0.75, "lat": 35.772, "lon": 10.829}], "status": "candidate",
        }
        conf1, st1, _ = trust.evaluate(single)
        self.assertEqual(st1, "candidate")          # 1 seule source → jamais auto-validé

        dual = {
            **single,
            "sources": [
                {"provider": "osm", "confidence": 0.8, "lat": 35.7720, "lon": 10.8290},
                {"provider": "overture", "confidence": 0.85, "lat": 35.7721, "lon": 10.8291},
            ],
        }
        conf2, st2, flags2 = trust.evaluate(dual)
        self.assertEqual(st2, "auto_validated")     # 2 sources indépendantes cohérentes → auto_validated
        self.assertGreater(conf2, conf1)
        self.assertNotIn("coordinates_disagree", flags2)

        conflict = {
            **single,
            "sources": [
                {"provider": "osm", "confidence": 0.85, "lat": 35.7720, "lon": 10.8290},
                {"provider": "overture", "confidence": 0.85, "lat": 35.7760, "lon": 10.8290},  # ~445 m d'écart
            ],
        }
        _, st3, flags3 = trust.evaluate(conflict)
        self.assertIn("coordinates_disagree", flags3)
        self.assertEqual(st3, "candidate")          # contradictoire → pas publié automatiquement


# ═════════════════════════════════════════════════════════════════════════════════════════════════════════
# 4. SANTÉ, DISJONCTEUR, QUOTAS & CACHE SINGLEFLIGHT
# ═════════════════════════════════════════════════════════════════════════════════════════════════════════
class HealthAndCacheTests(SimpleTestCase):
    def setUp(self):
        cache.clear()
        health.reset()

    @override_settings(MAPS_ENGINE_OVERRIDES={"persist_usage": False, "breaker": {"failures": 2, "cooldown_s": 60, "quota_cooldown_s": 300}})
    def test_circuit_breaker_and_daily_limit(self):
        self.assertEqual(health.allow("tomtom"), (True, None))
        health.record_failure("tomtom", GeoQuotaExceeded("429"), 50)
        ok, reason = health.allow("tomtom")
        self.assertFalse(ok)
        self.assertIn("circuit_open:quota", reason)
        # Les autres sources ne sont pas affectées
        self.assertEqual(health.allow("osm"), (True, None))

        with override_settings(MAPS_ENGINE_OVERRIDES={"persist_usage": False, "daily_limits": {"osm": 1}}):
            health.record_success("osm", 40, 2)
            self.assertEqual(health.allow("osm"), (False, "daily_limit"))

    def test_singleflight_cache_coalesces_concurrent_requests(self):
        calls = []
        barrier = threading.Event()

        def slow_fetch():
            calls.append(1)
            barrier.wait(timeout=2)
            return [Candidate("tomtom", "id1", "BIAT Monastir", lat=35.77, lon=10.82)]

        results = []

        def worker():
            results.append(engine_cache.get_or_fetch("maps:test:sf1", 60, slow_fetch))

        t1, t2 = threading.Thread(target=worker), threading.Thread(target=worker)
        t1.start()
        t2.start()
        time.sleep(0.05)
        barrier.set()
        t1.join(timeout=3)
        t2.join(timeout=3)
        self.assertEqual(len(calls), 1)             # 2 requêtes simultanées = 1 seul appel externe
        self.assertEqual(len(results), 2)
        # 3e requête séquentielle : servie par le cache (0 appel supplémentaire)
        hit = engine_cache.get_or_fetch("maps:test:sf1", 60, slow_fetch)
        self.assertEqual(len(calls), 1)
        self.assertEqual(hit[0].name, "BIAT Monastir")


# ═════════════════════════════════════════════════════════════════════════════════════════════════════════
# 5. ORCHESTRATEUR MULTI-SOURCES, ISOLATION DES PANNES, STORE & ENDPOINTS
# ═════════════════════════════════════════════════════════════════════════════════════════════════════════
@override_settings(
    MAPS_ENGINE_ENABLED=True,
    GOOGLE_MAPS_SERVER_KEY=FAKE_GOOGLE_KEY,
    TOMTOM_API_KEY=FAKE_TOMTOM_KEY,
    GOOGLE_PLACES_ENABLED=True,
    TOMTOM_ENABLED=True,
    OSM_ENABLED=True,
    OVERTURE_ENABLED=True,
    INTERNAL_PLACES_ENABLED=True,
    MAPS_ENGINE_OVERRIDES={"persist_async": False, "persist_usage": False, "persist_results": True},
)
class MultiSourceOrchestrationAndApiTests(SimpleTestCase):
    def setUp(self):
        cache.clear()
        health.reset()
        self.db = mongomock.MongoClient()["taxim_test_engine"]
        store.ensure_indexes(self.db)
        self.db_patch = patch("apps.geo.engine.store._db", return_value=self.db)
        self.db_patch.start()
        self.addCleanup(self.db_patch.stop)
        self.factory = APIRequestFactory()

    def _auth_call(self, view, req, **kwargs):
        force_authenticate(req, user=_FakeUser())
        r = view(req, **kwargs)
        r.render()
        return r

    def test_all_four_sources_merge_and_google_tomtom_data_are_never_persisted(self):
        # Pré-charge un lieu Overture dans la base interne
        store.upsert_candidate(
            Candidate("overture", "ov-biat", "BIAT Corniche", lat=35.7725, lon=10.8290, city="Monastir", country="TN",
                      category="bank", confidence=0.88, attribution=overture_mod.ATTRIBUTION),
            db=self.db,
        )
        with (
            patch.object(GoogleProvider, "search", return_value=[
                Candidate("google", "ChIJ_biat", "BIAT Corniche", secondary="Monastir, Tunisie", distance_m=1845, confidence=0.8),
            ]),
            patch.object(TomTomProvider, "search", return_value=[
                Candidate("tomtom", "tt-biat", "BIAT Corniche", lat=35.7725, lon=10.8290, secondary="Monastir", city="Monastir",
                          country="TN", category="bank", distance_m=1843, confidence=0.9),
                Candidate("tomtom", "tt-only", "BIAT Skanes", lat=35.7780, lon=10.7900, secondary="Skanes, Monastir",
                          city="Monastir", country="TN", category="bank", confidence=0.85),
            ]),
            patch.object(OsmProvider, "search", return_value=[
                Candidate("osm", "n999", "BIAT Corniche", lat=35.7725, lon=10.8290, city="Monastir", country="TN",
                          category="amenity:bank", confidence=0.8, attribution=osm_mod.ATTRIBUTION),
            ]),
        ):
            out = search.search("BIAT", lat=MONASTIR[0], lon=MONASTIR[1], session="sess-1234-abcd")
            self.assertEqual(out["provider"], "maps_engine")
            self.assertEqual(len(out["suggestions"]), 2)
            top = out["suggestions"][0]
            self.assertEqual(top["main_text"], "BIAT Corniche")
            self.assertTrue({"google", "tomtom", "osm", "overture"}.issubset(set(top["sources"])))

            # Vérifie que la fiche TomTom seule ("BIAT Skanes") n'a JAMAIS été stockée en base (politique TomTom)
            self.assertIsNone(self.db[schema.PLACES].find_one({"name": "BIAT Skanes"}))
            # Vérifie que la fiche BIAT Corniche (OSM + Overture + corroboration Google/TomTom) est auto_validated
            doc = self.db[schema.PLACES].find_one({"name": "BIAT Corniche"})
            self.assertIsNotNone(doc)
            self.assertEqual(doc["status"], "auto_validated")
            self.assertIn("google", doc["external_ids"])
            self.assertNotIn("tomtom", doc["external_ids"])
            # La demande géographique de zone a été enregistrée
            self.assertEqual(self.db[schema.DEMAND].count_documents({}), 1)

    def test_google_quota_exceeded_falls_back_seamlessly_to_tomtom_osm_overture(self):
        with (
            patch.object(GoogleProvider, "search", side_effect=GeoQuotaExceeded("Google 429")),
            patch.object(TomTomProvider, "search", return_value=[
                Candidate("tomtom", "tt1", "BIAT Nouvelle Agence", lat=35.7725, lon=10.8290, city="Monastir", category="bank", confidence=0.9),
            ]),
            patch.object(OsmProvider, "search", return_value=[]),
        ):
            out = search.search("BIAT Nouvelle", lat=MONASTIR[0], lon=MONASTIR[1])
            self.assertEqual(len(out["suggestions"]), 1)
            self.assertEqual(out["suggestions"][0]["provider"], "tomtom")
            self.assertEqual(out["suggestions"][0]["lat"], 35.7725)
            self.assertEqual(out["providers_status"]["google"]["status"], "error")
            self.assertEqual(out["providers_status"]["google"]["reason"], "quota")

    def test_all_external_fail_with_empty_internal_raises_quota_error_for_mobile_fallback(self):
        with (
            patch.object(GoogleProvider, "search", side_effect=GeoQuotaExceeded("Google 429")),
            patch.object(TomTomProvider, "search", side_effect=GeoProviderDenied("TomTom 403")),
            patch.object(OsmProvider, "search", side_effect=GeoTimeout("Overpass timeout")),
        ):
            with self.assertRaises(GeoQuotaExceeded):
                search.search("inexistant", lat=MONASTIR[0], lon=MONASTIR[1])

    def test_http_autocomplete_details_and_admin_endpoints(self):
        res = store.upsert_candidate(
            Candidate("osm", "n77", "Clinique Al Amal", lat=35.7680, lon=10.8150, city="Monastir", country="TN",
                      category="amenity:clinic", confidence=0.8, attribution=osm_mod.ATTRIBUTION),
            db=self.db,
        )
        internal_pid = f"mp_{res['id']}"

        # 1. Endpoint autocomplete (international Paris accepté sans erreur 400 !)
        with (
            patch.object(GoogleProvider, "search", return_value=[]),
            patch.object(TomTomProvider, "search", return_value=[
                Candidate("tomtom", "tt-paris", "Tour Eiffel", lat=48.8584, lon=2.2945, city="Paris", country="FR", confidence=0.95),
            ]),
            patch.object(OsmProvider, "search", return_value=[]),
        ):
            r = self._auth_call(views.AutocompleteView.as_view(), self.factory.get("/x", {"q": "Tour Eiffel", "lat": PARIS[0], "lon": PARIS[1]}))
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.data["suggestions"][0]["main_text"], "Tour Eiffel")

        # 2. Endpoint PlaceDetailsView résout mp_<id> depuis MongoDB sans appel Google
        r_det = self._auth_call(views.PlaceDetailsView.as_view(), self.factory.get(f"/x/{internal_pid}"), place_id=internal_pid)
        self.assertEqual(r_det.status_code, 200)
        self.assertEqual(r_det.data["name"], "Clinique Al Amal")
        self.assertEqual(r_det.data["lat"], 35.7680)

        # 3. Endpoint admin status refusé sans X-Admin-Token, autorisé avec session admin
        r_unauth = views.MapsEngineStatusView.as_view()(self.factory.get("/x"))
        self.assertEqual(r_unauth.status_code, 401)

        with patch("apps.admin_api.permissions.get_admin_session", return_value={"email": "ops@taxitunisie.tn", "profile": "Complet"}):
            r_adm = views.MapsEngineStatusView.as_view()(self.factory.get("/x?audit=1", HTTP_X_ADMIN_TOKEN="tok"))
            r_adm.render()
            self.assertEqual(r_adm.status_code, 200)
            self.assertIn("providers", r_adm.data)
            self.assertIn("internal_store", r_adm.data)
            self.assertNotIn(FAKE_TOMTOM_KEY, r_adm.content.decode())
            self.assertNotIn(FAKE_GOOGLE_KEY, r_adm.content.decode())

            # Validation manuelle → verified
            req_val = self.factory.post("/x", {"status": "verified"}, format="json", HTTP_X_ADMIN_TOKEN="tok")
            r_val = views.MapsEnginePlaceReviewView.as_view()(req_val, place_id=internal_pid)
            r_val.render()
            self.assertEqual(r_val.status_code, 200)
            self.assertEqual(store.get_by_id(internal_pid, db=self.db)["status"], "verified")

    def test_discovery_osm_hot_zones_and_management_command_and_indexes(self):
        # Garde-fou bbox trop grande
        with self.assertRaises(ValueError):
            discovery.discover_osm_bbox(30.0, 7.0, 37.0, 12.0, db=self.db)

        # Découverte OSM ciblée + hot zones + commande CLI
        store.record_demand(MONASTIR[0], MONASTIR[1], searches=5, unmatched=2, db=self.db)
        fake_ovp = {"elements": [{
            "type": "node", "id": 505, "lat": 35.765, "lon": 10.812,
            "tags": {"name": "Pharmacie du Port", "amenity": "pharmacy", "addr:city": "Monastir"},
        }]}
        with patch("apps.geo.engine.providers.osm.overpass", return_value=fake_ovp):
            rep = discovery.refresh_hot_zones(limit=2, db=self.db)
        self.assertEqual(rep["zones_refreshed"], 1)
        self.assertEqual(rep["details"][0]["inserted"], 1)

        # create_indexes inclut les index géospatiaux et de recherche du Maps Engine
        idx_lines = create_indexes(self.db, dry_run=False)
        joined = "\n".join(idx_lines)
        for expected in ("maps_places_geo", "maps_places_name_prefixes", "maps_places_name_skeletons", "maps_places_ext_keys"):
            self.assertIn(expected, joined)

        # Commande Django manage.py maps_engine status
        buf = StringIO()
        call_command("maps_engine", "status", stdout=buf)
        parsed = json.loads(buf.getvalue())
        self.assertEqual(parsed["internal_store"]["total"], 1)
