"""Tests unitaires et d'intégration de la découverte GPS de destinations proches (Maps Engine).

Couvre intégralement les scénarios obligatoires de non-régression :
- Test A : Monastir (35.7673, 10.8097) — filtrage strict du rayon, rejet des villes lointaines (Tunis/Ariana/Nabeul/Bizerte…).
- Test B : Sousse (35.8256, 10.6369) — adaptation dynamique, exclusion de Monastir, recalcul Haversine.
- Test C : Tunis (36.8065, 10.1815) — résultats locaux triés par distance croissante.
- Test D : International hors Tunisie (Paris 48.8566, 2.3522) — aucun défaut tunisien, aucun regionCode='TN'.
- Test G : Recherche explicite longue distance (Aéroport Tunis-Carthage depuis Monastir) préservée sans blocage local.
- Test H : Coordonnées invalides (None, NaN, Inf, lat=95, lon=200, (0, 0), candidats malformés).
- Test I : Déduplication multi-fournisseurs (même lieu fusionné, deux lieux distincts conservés séparément).
- Test J : Invalidation du cache par déplacement géographique (Monastir → Sousse) et recalcul des distances.
- Expansion progressive du rayon (2 km → 5 km → 12 km), jamais d'expansion nationale.
- Intégration HTTP GET /api/v1/geo/places/nearby-destinations, adaptateurs fournisseurs et journaux sans secrets.
"""
import logging
from unittest.mock import patch

from django.core.cache import cache as django_cache
from django.test import SimpleTestCase, override_settings
from rest_framework.test import APIClient

from apps.geo.engine import health
from apps.geo.engine.models import Candidate
from apps.geo.engine.nearby import discover_nearby
from apps.geo.engine.providers.base import Provider
from apps.geo.engine.providers.osm import build_nearby_query
from apps.geo.engine.providers.tomtom import TomTomProvider
from apps.geo.errors import GeoInvalidParams
from apps.geo.services import places as google_places
from apps.geo.validation import haversine_m


class _FakeNearbyProvider(Provider):
    """Fournisseur déterministe pour isoler la logique de découverte locale sans appel réseau."""

    def __init__(self, name: str, handler, *, cacheable: bool = True, attribution: str = ""):
        self.name = name
        self._handler = handler
        self.cacheable = cacheable
        self.attribution = attribution
        self.calls: list[tuple[float, float, float]] = []

    def enabled(self):
        return True, None

    def search(self, q):
        return []

    def nearby(self, lat, lon, radius_m, *, limit=15, lang="fr"):
        self.calls.append((lat, lon, radius_m))
        return list(self._handler(lat, lon, radius_m, limit, lang))


def _cand(
    source: str,
    cid: str,
    name: str,
    lat: float,
    lon: float,
    *,
    address: str = "",
    category: str = "poi",
    attribution: str = None,
    quality: float = 0.7,
) -> Candidate:
    return Candidate(
        provider=source,
        source_id=cid,
        name=name,
        secondary=address or None,
        lat=lat,
        lon=lon,
        category=category,
        attribution=attribution,
        confidence=quality,
    )


class MapsEngineNearbyDiscoveryTests(SimpleTestCase):
    def setUp(self):
        django_cache.clear()
        health.reset()

    def tearDown(self):
        django_cache.clear()
        health.reset()

    # ── TEST A : Monastir (bug exact de production éliminé) ──────────────────

    def test_A_monastir_returns_nearby_only_and_filters_distant_governorates(self):
        """Position Monastir (C100e) : lieux proches Monastir triés par distance, zéro fuite Tunis/Ariana/Nabeul/Bizerte."""
        monastir = (35.7673, 10.8097)
        fixture = [
            # Lieux réels proches de C100e, Monastir (ordre volontairement désordonné)
            _cand("tomtom", "m3", "Aéroport International Monastir Habib Bourguiba", 35.7581, 10.7547, address="Skanes, Monastir", category="airport"),
            _cand("osm", "m1", "Clinique El Amel", 35.7695, 10.8132, address="C100e, Monastir", category="hospital", attribution="© OpenStreetMap contributors (ODbL)"),
            _cand("google", "m2", "Marina Cap Monastir", 35.7775, 10.8364, address="Route de la Corniche, Monastir", category="marina"),
            _cand("tomtom", "m4", "Ribat de Monastir", 35.7761, 10.8331, address="Centre-ville, Monastir", category="landmark"),
            _cand("osm", "m5", "Gare de Monastir", 35.7712, 10.8245, address="Avenue de la Gare, Monastir", category="transit_station", attribution="© OpenStreetMap contributors (ODbL)"),
            _cand("google", "m6", "Faculté de Médecine de Monastir", 35.7638, 10.8185, address="Avenue Avicenne, Monastir", category="university"),
            # Fuites lointaines injectées pour prouver le filtrage strict de rayon
            _cand("google", "leak_tunis", "Centre-ville de Tunis", 36.8065, 10.1815, address="Tunis"),
            _cand("tomtom", "leak_ariana", "Centre-ville de l'Ariana", 36.8625, 10.1956, address="Ariana"),
            _cand("osm", "leak_nabeul", "Centre-ville de Nabeul", 36.4513, 10.7357, address="Nabeul"),
            _cand("google", "leak_bizerte", "Centre-ville de Bizerte", 37.2744, 9.8739, address="Bizerte"),
        ]
        prov = _FakeNearbyProvider("tomtom", lambda lat, lon, r, lim, lang: fixture)

        res = discover_nearby(
            monastir[0],
            monastir[1],
            providers=[prov],
            source="fresh_gps",
            accuracy_m=12.0,
            explain=True,
        )

        names = [s["main_text"] for s in res["suggestions"]]
        self.assertEqual(res["mode"], "nearby")
        self.assertEqual(res["distance_kind"], "straight_line")
        self.assertGreaterEqual(len(names), 5)

        # Aucune ville lointaine ne doit passer le filtre strict de rayon
        for forbidden in ("Centre-ville de Tunis", "Centre-ville de l'Ariana", "Centre-ville de Nabeul", "Centre-ville de Bizerte"):
            self.assertNotIn(forbidden, names)

        # Toutes les distances sont recalculées depuis Monastir, <= radius_used_m et strictement croissantes
        dists = [s["distance_m"] for s in res["suggestions"]]
        self.assertEqual(dists, sorted(dists))
        for s in res["suggestions"]:
            expected_d = round(haversine_m(monastir[0], monastir[1], s["lat"], s["lon"]))
            self.assertLessEqual(abs(s["distance_m"] - expected_d), 1)
            self.assertLessEqual(s["distance_m"], res["radius_used_m"])

        # Le lieu le plus proche (Clinique El Amel ~400 m) doit être en premier
        self.assertEqual(names[0], "Clinique El Amel")
        self.assertEqual(res["diagnostics"]["filtered_out_count"], 4)

    # ── TEST B : Sousse ──────────────────────────────────────────────────────

    def test_B_sousse_adapts_dynamically_and_excludes_monastir(self):
        """Position Sousse : renvoie uniquement les lieux de Sousse et exclut Monastir (~17 km)."""
        sousse = (35.8256, 10.6369)
        fixture = [
            _cand("google", "s1", "Médina de Sousse", 35.8276, 10.6388, address="Centre-ville, Sousse"),
            _cand("tomtom", "s2", "Gare de Sousse", 35.8292, 10.6414, address="Avenue Habib Bourguiba, Sousse"),
            _cand("osm", "s3", "CHU Farhat Hached", 35.8214, 10.6295, address="Sousse"),
            _cand("google", "s4", "Mall of Sousse", 35.8698, 10.5621, address="Kalâa Kebira, Sousse"),
            _cand("tomtom", "s5", "Port El Kantaoui", 35.8931, 10.5944, address="Hammam Sousse"),
            _cand("osm", "s6", "Plage Boujaafar", 35.8339, 10.6391, address="Sousse"),
            # Monastir (~17 km) dépasse largement max_radius_m (12 km) → doit être exclu
            _cand("google", "m_far", "Ribat de Monastir", 35.7761, 10.8331, address="Monastir"),
        ]
        prov = _FakeNearbyProvider("google", lambda lat, lon, r, lim, lang: fixture)

        res = discover_nearby(sousse[0], sousse[1], providers=[prov], source="fresh_gps")
        names = [s["main_text"] for s in res["suggestions"]]
        self.assertIn("Médina de Sousse", names)
        self.assertIn("Gare de Sousse", names)
        self.assertNotIn("Ribat de Monastir", names)
        dists = [s["distance_m"] for s in res["suggestions"]]
        self.assertEqual(dists, sorted(dists))

    # ── TEST C : Tunis ───────────────────────────────────────────────────────

    def test_C_tunis_returns_tunis_nearby_sorted_ascending(self):
        """Position Tunis : lieux locaux de Tunis uniquement, triés par distance croissante."""
        tunis = (36.8065, 10.1815)
        fixture = [
            _cand("google", "t3", "Aéroport Tunis-Carthage", 36.8510, 10.2272, address="Charguia, Tunis"),
            _cand("tomtom", "t1", "Avenue Habib Bourguiba", 36.8001, 10.1846, address="Tunis"),
            _cand("osm", "t2", "Gare de Tunis (Place Barcelone)", 36.7950, 10.1806, address="Tunis"),
            _cand("google", "t4", "Médina de Tunis", 36.7989, 10.1710, address="Tunis"),
            _cand("tomtom", "t5", "Parc du Belvédère", 36.8211, 10.1748, address="Tunis"),
            _cand("osm", "t6", "Cité de la Culture", 36.8112, 10.1862, address="Tunis"),
        ]
        prov = _FakeNearbyProvider("google", lambda lat, lon, r, lim, lang: fixture)

        res = discover_nearby(tunis[0], tunis[1], providers=[prov], source="fresh_gps")
        names = [s["main_text"] for s in res["suggestions"]]
        self.assertEqual(names[0], "Cité de la Culture")  # ~665 m vs Avenue HB ~763 m
        dists = [s["distance_m"] for s in res["suggestions"]]
        self.assertEqual(dists, sorted(dists))
        self.assertTrue(all(d <= res["radius_used_m"] for d in dists))

    # ── TEST D : International (hors Tunisie) ────────────────────────────────

    def test_D_international_paris_without_tunisia_bias(self):
        """Position internationale (Paris) : lieux locaux parisiens, zéro défaut tunisien, pas de regionCode='TN'."""
        paris = (48.8566, 2.3522)
        fixture = [
            _cand("google", "p1", "Cathédrale Notre-Dame de Paris", 48.8530, 2.3499, address="Paris, France"),
            _cand("tomtom", "p2", "Centre Pompidou", 48.8606, 2.3522, address="Paris, France"),
            _cand("osm", "p3", "Musée du Louvre", 48.8606, 2.3376, address="Paris, France"),
            _cand("google", "p4", "Gare de Lyon", 48.8443, 2.3730, address="Paris, France"),
            _cand("tomtom", "p5", "Tour Eiffel", 48.8584, 2.2945, address="Paris, France"),
            _cand("osm", "p6", "Hôtel de Ville", 48.8569, 2.3514, address="Paris, France"),
            # Vérifie que même si un défaut tunisien s'infiltrait, il serait rejeté
            _cand("internal", "tn_leak", "Centre-ville de Monastir", 35.7643, 10.8113, address="Monastir"),
        ]
        prov = _FakeNearbyProvider("google", lambda lat, lon, r, lim, lang: fixture)

        res = discover_nearby(paris[0], paris[1], providers=[prov], source="fresh_gps")
        names = [s["main_text"] for s in res["suggestions"]]
        self.assertIn("Cathédrale Notre-Dame de Paris", names)
        self.assertIn("Centre Pompidou", names)
        self.assertNotIn("Centre-ville de Monastir", names)
        self.assertTrue(all("Tunis" not in n and "Monastir" not in n for n in names))
        dists = [s["distance_m"] for s in res["suggestions"]]
        self.assertEqual(dists, sorted(dists))

        # Vérifie que l'adaptateur Google global n'envoie AUCUN regionCode='TN'
        captured_body = {}

        def _fake_call(method, url, json_body=None, field_mask=None, **kwargs):
            captured_body.update(json_body or {})
            return {"places": []}

        with override_settings(GOOGLE_MAPS_SERVER_KEY="test-key-not-secret", GEO_PROVIDER="osm"):
            with patch("apps.geo.services.places.call_google", side_effect=_fake_call):
                google_places.search_nearby_global(paris[0], paris[1], 2000, limit=10, lang="fr")

        self.assertNotIn("regionCode", captured_body)
        self.assertEqual(captured_body["rankPreference"], "DISTANCE")
        self.assertEqual(
            captured_body["locationRestriction"]["circle"]["center"],
            {"latitude": paris[0], "longitude": paris[1]},
        )
        self.assertEqual(captured_body["locationRestriction"]["circle"]["radius"], 2000.0)

    # ── TEST H : Coordonnées invalides et candidats malformés ────────────────

    def test_H_invalid_coordinates_rejected_and_malformed_candidates_filtered(self):
        """Rejet strict de None, NaN, Inf, hors plage, (0, 0) ; filtrage sûr des candidats malformés."""
        bad_coords = [
            (None, 10.8),
            (35.7, None),
            (float("nan"), 10.8),
            (35.7, float("inf")),
            (95.0, 10.8),
            (-91.0, 10.8),
            (35.7, 200.0),
            (0.0, 0.0),
        ]
        for lat, lon in bad_coords:
            with self.subTest(lat=lat, lon=lon):
                with self.assertRaises(GeoInvalidParams):
                    discover_nearby(lat, lon, providers=[])

        # Candidats malformés / macro-administratifs filtrés sans plantage
        monastir = (35.7673, 10.8097)
        dirty = [
            _cand("osm", "ok1", "Hôpital Fattouma Bourguiba", 35.7712, 10.8220, address="Monastir", category="hospital"),
            _cand("osm", "bad_nan", "Lieu NaN", float("nan"), 10.81),
            _cand("osm", "bad_zero", "Null Island", 0.0, 0.0),
            _cand("osm", "bad_name", "   ", 35.7680, 10.8105),
            _cand("google", "bad_admin", "Gouvernorat de Monastir", 35.7680, 10.8110, category="administrative_area_level_1"),
            _cand("google", "bad_self", "Point exact passager", 35.7673, 10.8097, category="poi"),  # < 25 m
        ]
        prov = _FakeNearbyProvider("osm", lambda lat, lon, r, lim, lang: dirty)
        res = discover_nearby(monastir[0], monastir[1], providers=[prov])
        self.assertEqual([s["main_text"] for s in res["suggestions"]], ["Hôpital Fattouma Bourguiba"])

    # ── TEST I : Déduplication multi-fournisseurs ────────────────────────────

    def test_I_deduplicates_multi_provider_same_place_and_keeps_distinct_places(self):
        """Même lieu retourné par Google + TomTom + OSM → 1 résultat ; deux lieux homonymes distincts → 2 résultats."""
        monastir = (35.7673, 10.8097)
        p_google = _FakeNearbyProvider(
            "google",
            lambda lat, lon, r, lim, lang: [
                _cand("google", "g_marina", "Marina Cap Monastir", 35.7775, 10.8364, address="Corniche, Monastir", category="marina"),
                _cand("google", "g_biat_1", "BIAT Monastir Centre", 35.7731, 10.8260, address="Avenue Bourguiba, Monastir", category="bank"),
            ],
        )
        p_tomtom = _FakeNearbyProvider(
            "tomtom",
            lambda lat, lon, r, lim, lang: [
                _cand("tomtom", "t_marina", "Marina Cap Monastir", 35.7776, 10.8365, address="Monastir", category="marina"),
                # Deuxième agence BIAT réellement distincte (~1,8 km plus loin) : doit rester séparée !
                _cand("tomtom", "t_biat_2", "BIAT Monastir Skanes", 35.7630, 10.7940, address="Route Skanes, Monastir", category="bank"),
            ],
        )
        p_osm = _FakeNearbyProvider(
            "osm",
            lambda lat, lon, r, lim, lang: [
                _cand(
                    "osm",
                    "o_marina",
                    "Marina Cap Monastir",
                    35.7775,
                    10.8363,
                    address="Port de Plaisance, Monastir",
                    category="marina",
                    attribution="© OpenStreetMap contributors (ODbL)",
                ),
            ],
        )

        res = discover_nearby(monastir[0], monastir[1], providers=[p_google, p_tomtom, p_osm], explain=True)
        names = [s["main_text"] for s in res["suggestions"]]
        # Marina fusionnée en 1 seule entrée ; les deux agences BIAT distinctes conservées
        self.assertEqual(len(names), 3)
        marina = next(s for s in res["suggestions"] if "Marina" in s["main_text"])
        self.assertGreaterEqual(len(marina["sources"]), 2)
        self.assertIn("osm", marina["sources"])
        self.assertEqual(marina["attribution"], "© OpenStreetMap contributors (ODbL)")
        self.assertTrue(any("Centre" in n for n in names))
        self.assertTrue(any("Skanes" in n for n in names))
        self.assertGreaterEqual(res["diagnostics"]["duplicates_removed_count"], 2)

    # ── TEST J : Invalidation du cache lors d'un déplacement ─────────────────

    def test_J_cache_invalidation_when_moving_from_monastir_to_sousse(self):
        """Déplacement Monastir → Sousse : le cache de Monastir n'est PAS réutilisé pour Sousse."""
        monastir = (35.7670, 10.8097)
        sousse = (35.8256, 10.6369)

        monastir_places = [
            _cand("tomtom", "m1", "Clinique El Amel", 35.7695, 10.8132, address="Monastir"),
            _cand("tomtom", "m2", "Gare de Monastir", 35.7712, 10.8245, address="Monastir"),
            _cand("tomtom", "m3", "Faculté de Médecine", 35.7638, 10.8185, address="Monastir"),
            _cand("tomtom", "m4", "Stade Mustapha Ben Jannet", 35.7740, 10.8192, address="Monastir"),
            _cand("tomtom", "m5", "Pharmacie du Port", 35.7720, 10.8120, address="Monastir"),
            _cand("tomtom", "m6", "Lycée Bourguiba Monastir", 35.7652, 10.8152, address="Monastir"),
        ]
        sousse_places = [
            _cand("tomtom", "s1", "Médina de Sousse", 35.8276, 10.6388, address="Sousse"),
            _cand("tomtom", "s2", "Gare de Sousse", 35.8292, 10.6414, address="Sousse"),
            _cand("tomtom", "s3", "CHU Farhat Hached", 35.8214, 10.6295, address="Sousse"),
            _cand("tomtom", "s4", "Plage Boujaafar", 35.8339, 10.6391, address="Sousse"),
            _cand("tomtom", "s5", "Théâtre Municipal Sousse", 35.8268, 10.6402, address="Sousse"),
            _cand("tomtom", "s6", "Musée Archéologique Sousse", 35.8229, 10.6352, address="Sousse"),
        ]

        def handler(lat, lon, r, lim, lang):
            if haversine_m(lat, lon, *monastir) < 2000:
                return monastir_places
            return sousse_places

        prov = _FakeNearbyProvider("tomtom", handler, cacheable=True)

        # 1) Premier appel Monastir → miss cache (6 lieux dans 2 km → 1 seule passe)
        res_m1 = discover_nearby(*monastir, providers=[prov])
        self.assertEqual(len(prov.calls), 1)
        self.assertTrue(all(s["secondary_text"] == "Monastir" for s in res_m1["suggestions"]))

        # 2) Deuxième appel très proche (même cellule 0.005°, +28 m) → hit cache, mais distances recalculées
        res_m2 = discover_nearby(35.7672, 10.8099, providers=[prov])
        self.assertEqual(len(prov.calls), 1)
        self.assertTrue(res_m2["cache_hit"])
        first_m2 = res_m2["suggestions"][0]
        self.assertLessEqual(
            abs(first_m2["distance_m"] - round(haversine_m(35.7672, 10.8099, first_m2["lat"], first_m2["lon"]))),
            1,
        )

        # 3) Déplacement à Sousse → cellule différente, cache Monastir ignoré, nouvelle requête Sousse !
        res_s = discover_nearby(*sousse, providers=[prov])
        self.assertEqual(len(prov.calls), 2)
        self.assertFalse(res_s["cache_hit"])
        self.assertTrue(all(s["secondary_text"] == "Sousse" for s in res_s["suggestions"]))
        self.assertFalse(any(s["secondary_text"] == "Monastir" for s in res_s["suggestions"]))

    # ── Expansion progressive de rayon (jamais nationale) ────────────────────

    def test_progressive_radius_expansion_stops_at_max_radius_never_nationwide(self):
        """2 km (< min_results) → élargit à 5 km → 12 km ; s'arrête au rayon max sans bascule nationale."""
        monastir = (35.7673, 10.8097)

        def sparse_handler(lat, lon, radius_m, lim, lang):
            # Seulement 2 lieux réels dans tout le secteur (1 à 1 km, 1 à 7 km) + 1 ville à 130 km
            out = [
                _cand("osm", "near1", "Pharmacie du Port", 35.7750, 10.8150, address="Monastir"),
            ]
            if radius_m >= 5000:
                out.append(_cand("osm", "mid1", "Aéroport Monastir", 35.7581, 10.7547, address="Skanes"))
            out.append(_cand("osm", "far_tunis", "Centre-ville de Tunis", 36.8065, 10.1815, address="Tunis"))
            return out

        prov = _FakeNearbyProvider("osm", sparse_handler, cacheable=False)
        res = discover_nearby(*monastir, providers=[prov], explain=True)

        self.assertEqual(res["radii_tried_m"], [2000, 5000, 12000])
        self.assertEqual(res["radius_used_m"], 12000)
        names = [s["main_text"] for s in res["suggestions"]]
        self.assertEqual(names, ["Pharmacie du Port", "Aéroport Monastir"])
        self.assertNotIn("Centre-ville de Tunis", names)

    def test_progressive_radius_stops_early_when_stage1_has_enough_results(self):
        """Si le rayon initial (2 km) fournit déjà >= 6 résultats valides, aucun élargissement supplémentaire n'est lancé."""
        monastir = (35.7673, 10.8097)
        stage1_places = [
            _cand("tomtom", "p1", "Clinique El Amel", 35.7695, 10.8132, address="Monastir"),
            _cand("tomtom", "p2", "Gare de Monastir", 35.7712, 10.8245, address="Monastir"),
            _cand("tomtom", "p3", "Faculté de Médecine", 35.7638, 10.8185, address="Monastir"),
            _cand("tomtom", "p4", "Stade Mustapha Ben Jannet", 35.7740, 10.8192, address="Monastir"),
            _cand("tomtom", "p5", "Pharmacie du Port", 35.7720, 10.8120, address="Monastir"),
            _cand("tomtom", "p6", "Lycée Bourguiba Monastir", 35.7652, 10.8152, address="Monastir"),
        ]
        prov = _FakeNearbyProvider(
            "tomtom",
            lambda lat, lon, r, lim, lang: stage1_places,
            cacheable=False,
        )
        res = discover_nearby(*monastir, providers=[prov])
        self.assertEqual(res["radii_tried_m"], [2000])
        self.assertEqual(res["radius_used_m"], 2000)
        self.assertEqual(len(prov.calls), 1)


class _AuthUser:
    id = "u_test_nearby"
    phone = "+21622000001"
    role = "passenger"
    status = "active"
    is_authenticated = True


class MapsEngineNearbyIntegrationTests(SimpleTestCase):
    """Tests d'intégration HTTP (/api/v1/geo/places/nearby-destinations, /autocomplete Mode B) et adaptateurs."""

    def setUp(self):
        django_cache.clear()
        health.reset()
        self.client = APIClient()
        self.user = _AuthUser()

    def tearDown(self):
        django_cache.clear()
        health.reset()

    def _authed(self):
        return patch(
            "apps.accounts.authentication.MongoSessionAuthentication.authenticate",
            return_value=(self.user, "test-token"),
        )

    def test_http_endpoint_requires_auth_and_validates_coords_and_radius(self):
        """Authentification requise ; coordonnées invalides → 400 ; rayon > max → 400."""
        resp_unauth = self.client.get("/api/v1/geo/places/nearby-destinations", {"lat": "35.7673", "lon": "10.8097"})
        self.assertIn(resp_unauth.status_code, (401, 403))

        with self._authed():
            r_zero = self.client.get("/api/v1/geo/places/nearby-destinations", {"lat": "0", "lon": "0"})
            self.assertEqual(r_zero.status_code, 400)

            r_nan = self.client.get("/api/v1/geo/places/nearby-destinations", {"lat": "nan", "lon": "10.8"})
            self.assertEqual(r_nan.status_code, 400)

            r_oob = self.client.get("/api/v1/geo/places/nearby-destinations", {"lat": "95", "lon": "10.8"})
            self.assertEqual(r_oob.status_code, 400)

            r_rad = self.client.get(
                "/api/v1/geo/places/nearby-destinations",
                {"lat": "35.7673", "lon": "10.8097", "radius_m": "500000"},
            )
            self.assertEqual(r_rad.status_code, 400)

    def test_http_endpoint_returns_nearby_schema_and_logs_without_secrets(self):
        """GET /api/v1/geo/places/nearby-destinations retourne le schéma unifié et journalise sans clé API."""
        fake_prov = _FakeNearbyProvider(
            "tomtom",
            lambda lat, lon, r, lim, lang: [
                _cand("tomtom", "p1", "Marina Cap Monastir", 35.7775, 10.8364, address="Corniche, Monastir", category="marina"),
                _cand("tomtom", "p2", "Gare de Monastir", 35.7712, 10.8245, address="Monastir", category="transit_station"),
            ],
        )
        with self._authed(), override_settings(TOMTOM_API_KEY="SUPER_SECRET_TOMTOM_KEY_999"):
            with patch("apps.geo.engine.nearby.get_providers", return_value=[fake_prov]):
                with self.assertLogs("apps.geo.engine.nearby", level=logging.INFO) as logs:
                    resp = self.client.get(
                        "/api/v1/geo/places/nearby-destinations",
                        {"lat": "35.7673", "lon": "10.8097", "source": "fresh_gps", "accuracy_m": "14", "limit": "10"},
                    )

        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["mode"], "nearby")
        self.assertEqual(body["distance_kind"], "straight_line")
        self.assertEqual(body["reference"]["source"], "fresh_gps")
        self.assertEqual(body["reference"]["accuracy_m"], 14.0)
        self.assertEqual(len(body["suggestions"]), 2)
        self.assertEqual(body["suggestions"][0]["main_text"], "Gare de Monastir")
        self.assertEqual(body["suggestions"][1]["main_text"], "Marina Cap Monastir")
        self.assertLess(body["suggestions"][0]["distance_m"], body["suggestions"][1]["distance_m"])

        joined_logs = "\n".join(logs.output)
        self.assertIn("maps_engine.nearby", joined_logs)
        self.assertNotIn("SUPER_SECRET_TOMTOM_KEY_999", joined_logs)

    def test_G_explicit_distant_destination_search_from_monastir_not_blocked_by_nearby_radius(self):
        """TEST G : depuis Monastir, une recherche explicite 'Aéroport Tunis-Carthage' reste pleinement accessible."""
        tunis_airport = _cand(
            "google",
            "g_tun_airport",
            "Aéroport International de Tunis-Carthage",
            36.8510,
            10.2272,
            address="Tunis, Tunisie",
            category="airport",
        )
        fake_resp = {
            "suggestions": [tunis_airport.to_suggestion(35.7673, 10.8097)],
            "provider": "maps_engine",
            "sources_used": ["google"],
            "providers_status": {"google": {"status": "ok", "count": 1}},
            "degraded_sources": [],
            "attributions": [],
        }
        with self._authed():
            with patch("apps.geo.engine.search.search", return_value=fake_resp) as mock_search:
                resp = self.client.get(
                    "/api/v1/geo/places/autocomplete",
                    {"q": "Aéroport Tunis-Carthage", "lat": "35.7673", "lon": "10.8097", "session": "sess-1234-abcd"},
                )

        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(len(body["suggestions"]), 1)
        self.assertIn("Tunis-Carthage", body["suggestions"][0]["main_text"])
        self.assertGreater(body["suggestions"][0]["distance_m"], 100_000)
        mock_search.assert_called_once()

    def test_provider_adapters_build_geographically_restricted_nearby_requests(self):
        """Vérifie la construction géographique des requêtes TomTom nearbySearch et OSM Overpass nearby."""
        # 1) OSM Overpass nearby query : bbox stricte autour des coordonnées demandées
        q_osm = build_nearby_query(48.8566, 2.3522, 2000, timeout=10, limit=10)
        self.assertIn("[out:json]", q_osm)
        self.assertIn("48.83", q_osm)
        self.assertIn("2.32", q_osm)
        self.assertNotIn("Monastir", q_osm)
        self.assertNotIn("Tunisie", q_osm)

        # 2) TomTom nearbySearch : paramètre lat/lon/radius exacts, aucun countrySet='TN' forcé
        captured = {}

        class _Resp:
            status_code = 200

            def json(self):
                return {
                    "results": [
                        {
                            "id": "tt_paris_1",
                            "type": "POI",
                            "poi": {"name": "Centre Pompidou", "categories": ["museum"]},
                            "address": {"freeformAddress": "Place Georges-Pompidou, 75004 Paris"},
                            "position": {"lat": 48.8606, "lon": 2.3522},
                        }
                    ]
                }

        def _fake_get(url, params=None, **kwargs):
            captured["url"] = url
            captured["params"] = dict(params or {})
            return _Resp()

        with override_settings(TOMTOM_API_KEY="test-tt-key"):
            with patch("apps.geo.engine.providers.tomtom.requests.get", side_effect=_fake_get):
                items = TomTomProvider().nearby(48.8566, 2.3522, 2000, limit=10, lang="fr")

        self.assertIn("/nearbySearch/.json", captured["url"])
        self.assertEqual(captured["params"]["lat"], "48.856600")
        self.assertEqual(captured["params"]["lon"], "2.352200")
        self.assertEqual(captured["params"]["radius"], 2000)
        self.assertNotIn("countrySet", captured["params"])
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].name, "Centre Pompidou")
