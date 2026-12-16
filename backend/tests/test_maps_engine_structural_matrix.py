"""Suite matricielle structurelle du Maps Engine (12 gouvernorats, intention, domaines, R1/R2/R3, hygiène, traçabilité).

Vérifie systématiquement :
1. Les 12 gouvernorats tunisiens (GPS dynamique sans ville codée en dur + priorité d'une localité lointaine explicite).
2. Sémantique des sous-types (« Pharmacie de nuit » / « صيدلية حراسة » : open_now=False, sans fuite mondiale) vs ouverture explicite (« Pharmacy open now »).
3. Séparation stricte des domaines d'entités (BIAT vs BIAT Insurance, Amen Bank vs Amen Service Auto) & rues/POI dans les deux sens.
4. Récupération progressive R1 → R2 → R3 (بنك الأمان Monastir, صيدلية حراسة Sfax, destinations internationales).
5. Hygiène des coordonnées/distances, recalcul depuis le cache TomTom, neutralité multi-fournisseurs, déterminisme sur 5 permutations et `explain=True`.
"""
import json
import math
import random
from io import StringIO
from unittest.mock import MagicMock, patch

import mongomock
from django.core.cache import cache
from django.core.management import call_command
from django.test import SimpleTestCase, override_settings

from apps.geo.engine import dedup, health, ranking, search, store
from apps.geo.engine.models import Candidate, SearchQuery
from apps.geo.engine.providers import GoogleProvider, OsmProvider, TomTomProvider

GOVERNORATES_12 = {
    "Tunis": (36.8065, 10.1815),
    "Ariana": (36.8625, 10.1956),
    "Ben Arous": (36.7531, 10.2189),
    "Manouba": (36.8081, 10.0972),
    "Nabeul": (36.4561, 10.7376),
    "Bizerte": (37.2744, 9.8739),
    "Sousse": (35.8256, 10.6369),
    "Monastir": (35.7643, 10.8113),
    "Mahdia": (35.5047, 11.0622),
    "Sfax": (34.7406, 10.7603),
    "Kairouan": (35.6781, 10.0963),
    "Gabes": (33.8815, 10.0982),
}


class IntentAndSubtypeStructuralTests(SimpleTestCase):
    def test_night_duty_pharmacy_sets_subtype_never_open_now_and_clears_core(self):
        for raw in ("Pharmacie de nuit", "Pharmacie de garde", "صيدلية حراسة", "صيدلية ليلية"):
            q = SearchQuery(raw, lat=34.7406, lon=10.7603)
            self.assertEqual(q.intent.category, "pharmacy", raw)
            self.assertIn("night_duty", q.intent.subtypes, raw)
            self.assertFalse(q.intent.open_now, raw)
            self.assertEqual(q.intent.core_tokens, [], raw)
            self.assertFalse(q.intent.street, raw)

    def test_open_now_only_for_explicit_open_phrases_and_strips_provider_text(self):
        for raw, exp_cat, exp_prov in (
            ("Pharmacy open now", "pharmacy", "pharmacy"),
            ("Pharmacie ouverte maintenant", "pharmacy", "pharmacie"),
            ("مطعم مفتوح الان", "restaurant", "مطعم"),
        ):
            q = SearchQuery(raw, lat=36.8065, lon=10.1815)
            self.assertEqual(q.intent.category, exp_cat, raw)
            self.assertTrue(q.intent.open_now, raw)
            self.assertEqual(q.intent.core_tokens, [], raw)
            self.assertEqual(q.provider_text.lower(), exp_prov, raw)

    def test_street_vs_poi_classification_and_bidirectional_priority(self):
        # POI de marque sur une avenue ≠ requête purement rue
        q_bank_on_av = SearchQuery("Banque Zitouna Avenue Habib Bourguiba")
        self.assertEqual(q_bank_on_av.intent.category, "bank")
        self.assertFalse(q_bank_on_av.intent.street)

        # Requête rue pure : la rue l'emporte sur un café/commerce situé dans la même rue
        q_st = SearchQuery("نهج الزيتون", lat=35.7643, lon=10.8113)
        self.assertTrue(q_st.intent.street)
        street_cand = Candidate("tomtom", "st1", "نهج الزيتون", lat=35.7645, lon=10.8115, category="street")
        cafe_on_st = Candidate("tomtom", "caf1", "Café نهج الزيتون", lat=35.7644, lon=10.8114, category="cafe")
        ranked_st = ranking.rank([cafe_on_st, street_cand], q_st)
        self.assertEqual(ranked_st[0].source_id, "st1")

        # Requête avenue française : la voie bat un commerce homonyme
        q_av = SearchQuery("Avenue Habib Bourguiba", lat=35.7643, lon=10.8113)
        self.assertTrue(q_av.intent.street)
        av_cand = Candidate("osm", "w1", "Avenue Habib Bourguiba", lat=35.7646, lon=10.8116, category="highway:primary")
        shop_cand = Candidate("tomtom", "sh1", "Boutique Avenue Habib Bourguiba", lat=35.7644, lon=10.8114, category="shop")
        self.assertEqual(ranking.rank([shop_cand, av_cand], q_av)[0].source_id, "w1")

    def test_expanded_brands_and_multi_categories(self):
        for raw, exp_cat, exp_brand in (
            ("TotalEnergies", None, "total"),
            ("Station Shell", "station", "shell"),
            ("محطة بنزين عجيل", "fuel", "agil"),
            ("Carrefour", None, "carrefour"),
            ("Monoprix", None, "monoprix"),
            ("عزيزة", None, "aziza"),
            ("Hopital", "hospital", None),
            ("مستشفى", "hospital", None),
            ("mosquée", "mosque", None),
            ("aeroport", "airport", None),
        ):
            q = SearchQuery(raw)
            self.assertEqual(q.intent.category, exp_cat, raw)
            if exp_brand:
                self.assertIn(exp_brand, q.intent.brands.values(), raw)


class DomainConflictAndGovernoratesMatrixTests(SimpleTestCase):
    def test_12_governorates_dynamic_gps_and_explicit_remote_locality(self):
        # Une agence Zitouna et une agence BIAT par gouvernorat : la position GPS réelle choisit toujours #1 sans liste figée
        all_zitouna = [
            Candidate("osm", f"z_{gov}", "Banque Zitouna", lat=pos[0] + 0.002, lon=pos[1] + 0.002, city=gov, secondary=f"{gov}, Tunisie", category="bank")
            for gov, pos in GOVERNORATES_12.items()
        ]
        for gov, pos in GOVERNORATES_12.items():
            q = SearchQuery("Banque Zitouna", lat=pos[0], lon=pos[1])
            ranked = ranking.rank([Candidate.from_dict(c.to_dict()) for c in all_zitouna], q)
            self.assertTrue(ranked, gov)
            self.assertEqual(ranked[0].source_id, f"z_{gov}", f"Gouvernorat={gov}")

        # Localité lointaine explicite depuis Tunis → Kairouan passe #1 ; depuis Gabes → Bizerte passe #1
        ranked_kairouan = ranking.rank([Candidate.from_dict(c.to_dict()) for c in all_zitouna],
                                       SearchQuery("Banque Zitouna Kairouan", lat=GOVERNORATES_12["Tunis"][0], lon=GOVERNORATES_12["Tunis"][1]))
        self.assertEqual(ranked_kairouan[0].source_id, "z_Kairouan")

        all_biat = [
            Candidate("tomtom", f"b_{gov}", f"BIAT {gov}", lat=pos[0] + 0.002, lon=pos[1] + 0.002, city=gov, secondary=f"{gov}, Tunisie", category="bank")
            for gov, pos in GOVERNORATES_12.items()
        ]
        ranked_bizerte = ranking.rank([Candidate.from_dict(c.to_dict()) for c in all_biat],
                                      SearchQuery("BIAT Bizerte", lat=GOVERNORATES_12["Gabes"][0], lon=GOVERNORATES_12["Gabes"][1]))
        self.assertEqual(ranked_bizerte[0].source_id, "b_Bizerte")

    def test_biat_vs_insurance_and_amen_vs_service_auto_separation_and_no_dedup_merge(self):
        pos = GOVERNORATES_12["Mahdia"]
        biat_bank = Candidate("tomtom", "b1", "BIAT", lat=pos[0] + 0.004, lon=pos[1] + 0.004, city="Mahdia", category="bank", confidence=0.85)
        biat_ins = Candidate("google", "g_ins", "BIAT Insurance", secondary="Mahdia, Tunisie", distance_m=150, category="insurance_agency,finance", confidence=0.9, rank_prior=1.0)
        biat_assur = Candidate("osm", "o_ass", "BIAT Assurances", lat=pos[0] + 0.0005, lon=pos[1] + 0.0005, city="Mahdia", category="office:insurance")

        # 1. « BIAT » → BIAT banque passe #1 et les assurances ne passent jamais devant
        ranked_biat = ranking.rank([Candidate.from_dict(c.to_dict()) for c in (biat_ins, biat_assur, biat_bank)],
                                   SearchQuery("BIAT", lat=pos[0], lon=pos[1]))
        self.assertTrue(ranked_biat)
        self.assertEqual(ranked_biat[0].source_id, "b1")
        self.assertNotIn("g_ins", [c.source_id for c in ranked_biat[:2]])

        # 2. Si l'utilisateur demande explicitement « BIAT Assurance » → BIAT Assurances passe #1
        ranked_ins = ranking.rank([Candidate.from_dict(c.to_dict()) for c in (biat_bank, biat_ins, biat_assur)],
                                  SearchQuery("BIAT Assurance", lat=pos[0], lon=pos[1]))
        self.assertIn(ranked_ins[0].source_id, ("g_ins", "o_ass"))

        # 3. Dedup ne fusionne JAMAIS BIAT banque avec BIAT Insurance même à 10 m
        b_near = Candidate("tomtom", "b2", "BIAT", lat=pos[0] + 0.0005, lon=pos[1] + 0.0006, category="bank")
        self.assertEqual(dedup.classify(b_near, biat_assur).level, "distinct")

        # 4. Amen Bank vs Amen Service Auto
        m_pos = GOVERNORATES_12["Monastir"]
        amen_bank = Candidate("tomtom", "ab1", "Amen Bank", lat=m_pos[0] + 0.003, lon=m_pos[1], city="Monastir", category="bank")
        amen_auto = Candidate("tomtom", "aa1", "Amen Service Auto", lat=m_pos[0] + 0.0005, lon=m_pos[1], city="Monastir", category="repair")
        self.assertEqual(dedup.classify(amen_bank, amen_auto).level, "distinct")
        ranked_amen = ranking.rank([amen_auto, amen_bank], SearchQuery("بنك الأمان", lat=m_pos[0], lon=m_pos[1]))
        self.assertEqual(ranked_amen[0].source_id, "ab1")
        self.assertNotIn("aa1", [c.source_id for c in ranked_amen])

    def test_night_duty_pharmacy_boosts_garde_without_excluding_normal_pharmacies(self):
        pos = GOVERNORATES_12["Sfax"]
        garde = Candidate("osm", "p_garde", "Pharmacie de Garde Centre", lat=pos[0] + 0.005, lon=pos[1], category="amenity:pharmacy")
        normal = Candidate("osm", "p_norm", "Pharmacie El Habib", lat=pos[0] + 0.005, lon=pos[1], category="amenity:pharmacy")
        ranked = ranking.rank([normal, garde], SearchQuery("Pharmacie de nuit", lat=pos[0], lon=pos[1]))
        self.assertEqual([c.source_id for c in ranked], ["p_garde", "p_norm"])

    def test_open_now_boosts_confirmed_open_and_penalizes_confirmed_closed(self):
        pos = GOVERNORATES_12["Tunis"]
        p_closed = Candidate("osm", "c1", "Pharmacie A", lat=pos[0] + 0.002, lon=pos[1], category="amenity:pharmacy", extra={"open_now": False})
        p_open = Candidate("osm", "o1", "Pharmacie B", lat=pos[0] + 0.002, lon=pos[1], category="amenity:pharmacy", extra={"open_now": True})
        ranked = ranking.rank([p_closed, p_open], SearchQuery("Pharmacy open now", lat=pos[0], lon=pos[1]))
        self.assertEqual(ranked[0].source_id, "o1")

    def test_sanitization_neutrality_and_5_permutation_determinism(self):
        # Coordonnées (0,0), NaN, hors bornes et distance négative nettoyés à la construction
        dirty = Candidate("osm", "bad1", "Lieu Test", lat=0.0, lon=0.0, distance_m=-120.0)
        self.assertFalse(dirty.has_coords)
        self.assertIsNone(dirty.lat)
        self.assertIsNone(dirty.distance_m)
        nan_cand = Candidate("tomtom", "bad2", "Lieu NaN", lat=math.nan, lon=10.8, distance_m=math.nan)
        self.assertFalse(nan_cand.has_coords)
        self.assertIsNone(nan_cand.distance_m)

        # Déduplication : la géométrie TomTom/OSM passe devant Google sans coordonnées, tout en conservant `google` dans `sources`
        pos = GOVERNORATES_12["Monastir"]
        g = Candidate("google", "ChIJ_z1", "Banque Zitouna Monastir", distance_m=1205, category="bank")
        tt = Candidate("tomtom", "tt_z1", "Banque Zitouna Monastir", lat=35.770, lon=10.815, distance_m=1200, category="bank")
        merged, _ = dedup.cluster([g, tt])
        self.assertEqual(len(merged), 1)
        sug = merged[0].to_suggestion(*pos)
        self.assertEqual(sug["provider"], "tomtom")
        self.assertIsNotNone(sug["lat"])
        self.assertIsNotNone(sug["lon"])
        self.assertEqual(set(sug["sources"]), {"tomtom", "google"})
        self.assertIn("google", merged[0].external_ids)

        # Déterminisme strict sur 5 permutations aléatoires
        items = [
            Candidate("osm", "n1", "Pharmacie Centrale", lat=35.765, lon=10.812, category="amenity:pharmacy", confidence=0.8),
            Candidate("osm", "n2", "Pharmacie du Port", lat=35.765, lon=10.812, category="amenity:pharmacy", confidence=0.8),
            Candidate("osm", "n3", "Pharmacie El Amen", lat=35.775, lon=10.822, category="amenity:pharmacy", confidence=0.8),
            Candidate("osm", "n4", "Pharmacie Skanes", lat=35.785, lon=10.790, category="amenity:pharmacy", confidence=0.8),
        ]
        q = SearchQuery("pharmacie", lat=pos[0], lon=pos[1])
        baseline = None
        rng = random.Random(42)
        for _ in range(5):
            perm = [Candidate.from_dict(c.to_dict()) for c in items]
            rng.shuffle(perm)
            order = [c.public_id() for c in ranking.rank(perm, q)]
            if baseline is None:
                baseline = order
            else:
                self.assertEqual(order, baseline)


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
    MAPS_ENGINE_OVERRIDES={"persist_async": False, "persist_usage": False, "persist_results": False},
)
class ProgressiveRetrievalAndCacheHygieneTests(SimpleTestCase):
    def setUp(self):
        cache.clear()
        health.reset()
        self.db = mongomock.MongoClient()["taxim_test_matrix"]
        store.ensure_indexes(self.db)
        self.db_patch = patch("apps.geo.engine.store._db", return_value=self.db)
        self.db_patch.start()
        self.addCleanup(self.db_patch.stop)

    def test_r2_local_recall_recovers_amen_monastir_when_r1_only_returns_far_arabic_branches(self):
        pos = GOVERNORATES_12["Monastir"]
        far_ar = Candidate("google", "ChIJ_gromb", "بنك الأمان", secondary="قرمبالية، تونس", distance_m=96500, category="bank")
        local_lat = Candidate("tomtom", "tt_amen_mon", "AMEN Monastir", lat=35.7720, lon=10.8180, city="Monastir", secondary="Monastir", category="bank")

        def fake_tt(q: SearchQuery):
            if "amen" in q.norm:
                return [local_lat]
            return []

        def fake_google(q: SearchQuery):
            if "amen" in q.norm:
                return []
            return [far_ar]

        with (
            patch.object(GoogleProvider, "search", side_effect=fake_google),
            patch.object(TomTomProvider, "search", side_effect=fake_tt),
            patch.object(OsmProvider, "search", return_value=[]),
        ):
            out = search.search("بنك الأمان", lat=pos[0], lon=pos[1], explain=True)
            self.assertEqual(out["suggestions"][0]["place_id"], "tom_tt_amen_mon")
            self.assertEqual(out["suggestions"][0]["main_text"], "AMEN Monastir")
            self.assertTrue(any(p["pass"] == "R2_local_recall" for p in out["debug_trace"]["passes"]))
            self.assertFalse(any(p["pass"] == "R3_global" for p in out["debug_trace"]["passes"]))

    def test_night_duty_and_open_now_never_trigger_r3_global_expansion(self):
        sfax = GOVERNORATES_12["Sfax"]
        with (
            patch.object(GoogleProvider, "search", return_value=[]) as mock_g,
            patch.object(TomTomProvider, "search", return_value=[]) as mock_tt,
            patch.object(OsmProvider, "search", return_value=[]),
        ):
            out_nd = search.search("صيدلية حراسة", lat=sfax[0], lon=sfax[1], explain=True)
            self.assertEqual(out_nd["suggestions"], [])
            # R2 a essayé pharmacie de garde / pharmacie, mais R3 country="*" ne doit JAMAIS être appelé
            for call in list(mock_g.call_args_list) + list(mock_tt.call_args_list):
                self.assertNotEqual(call.args[0].country, "*")
            self.assertFalse(any(p["pass"] == "R3_global" for p in out_nd["debug_trace"]["passes"]))

        cache.clear()
        tunis = GOVERNORATES_12["Tunis"]
        with (
            patch.object(GoogleProvider, "search", return_value=[]) as mock_g,
            patch.object(TomTomProvider, "search", return_value=[]) as mock_tt,
            patch.object(OsmProvider, "search", return_value=[]),
        ):
            out_open = search.search("Pharmacy open now", lat=tunis[0], lon=tunis[1], explain=True)
            for call in list(mock_g.call_args_list) + list(mock_tt.call_args_list):
                self.assertNotEqual(call.args[0].country, "*")
                self.assertNotIn("open", call.args[0].provider_text.lower())
            self.assertFalse(any(p["pass"] == "R3_global" for p in out_open["debug_trace"]["passes"]))

    def test_tomtom_cell_cache_recalculates_exact_distance_on_gps_move(self):
        # Même cellule 0.01° (round(35.7610/0.01)==round(35.7645/0.01)==3576, ~390 m d'écart) : cache utilisé ET distance_m recalculée
        poi_lat, poi_lon = 35.7720, 10.8180
        cached_item = Candidate("tomtom", "tt_m", "BIAT Monastir", lat=poi_lat, lon=poi_lon, city="Monastir", category="bank", distance_m=9999.0)
        with (
            patch.object(GoogleProvider, "search", return_value=[]),
            patch.object(TomTomProvider, "search", return_value=[cached_item]) as mock_tt,
            patch.object(OsmProvider, "search", return_value=[]),
        ):
            r1 = search.search("BIAT", lat=35.7610, lon=10.8110)
            r2 = search.search("BIAT", lat=35.7645, lon=10.8110)
            self.assertEqual(mock_tt.call_count, 1)  # 2e appel servi depuis le cache TomTom de cellule
            self.assertTrue(r2["providers_status"]["tomtom"]["cached"])
            self.assertNotEqual(r1["suggestions"][0]["distance_m"], r2["suggestions"][0]["distance_m"])
            self.assertLess(r2["suggestions"][0]["distance_m"], r1["suggestions"][0]["distance_m"])

    def test_international_destinations_and_explicit_country_work_seamlessly(self):
        tunis = GOVERNORATES_12["Tunis"]
        # Pays explicite dans la saisie (« Gare de Lyon France ») → TomTom reçoit countrySet="FR" dès R1
        with patch("apps.geo.engine.providers.tomtom.requests.get") as mock_get:
            r = MagicMock(status_code=200)
            r.json.return_value = {"results": [{
                "type": "POI", "id": "tt-gdl", "score": 0.95,
                "poi": {"name": "Gare de Lyon", "categories": ["railway station"]},
                "address": {"freeformAddress": "Paris, France", "municipality": "Paris", "countryCode": "FR"},
                "position": {"lat": 48.8443, "lon": 2.3744},
            }]}
            mock_get.return_value = r
            with override_settings(TOMTOM_API_KEY="FAKE_T", GOOGLE_PLACES_ENABLED=False, OSM_ENABLED=False):
                out = search.search("Gare de Lyon France", lat=tunis[0], lon=tunis[1], explain=True)
                self.assertEqual(out["suggestions"][0]["main_text"], "Gare de Lyon")
                self.assertEqual(mock_get.call_args.kwargs["params"]["countrySet"], "FR")
                self.assertFalse(any(p["pass"] == "R3_global" for p in out["debug_trace"]["passes"]))

    def test_diagnose_management_command_outputs_explain_trace(self):
        pos = GOVERNORATES_12["Monastir"]
        with (
            patch.object(GoogleProvider, "search", return_value=[]),
            patch.object(TomTomProvider, "search", return_value=[
                Candidate("tomtom", "tt_d", "Banque Zitouna", lat=35.770, lon=10.815, city="Monastir", category="bank"),
            ]),
            patch.object(OsmProvider, "search", return_value=[]),
        ):
            buf = StringIO()
            call_command("maps_engine", "diagnose", "Banque Zitouna", lat=pos[0], lon=pos[1], stdout=buf)
            parsed = json.loads(buf.getvalue())
            self.assertIn("debug_trace", parsed)
            self.assertEqual(parsed["debug_trace"]["intent"]["category"], "bank")
            self.assertEqual(parsed["suggestions"][0]["main_text"], "Banque Zitouna")
