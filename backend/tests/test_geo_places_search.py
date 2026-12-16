"""Recherche de lieux = Google Places API (New) UNIQUEMENT (Photon retiré) — appels Google SIMULÉS, aucun coût."""
from unittest.mock import patch, MagicMock

from django.core.cache import cache
from django.test import SimpleTestCase, override_settings

from apps.geo.errors import GeoProviderDenied, GeoQuotaExceeded
from apps.geo.services import places

FAKE_KEY = "AIzaFAKE_TEST_KEY_NOT_REAL_0000000000000"
LAT, LON = 35.7673, 10.8097


def resp(data, status=200):
    r = MagicMock()
    r.status_code = status
    r.json.return_value = data
    return r


def pred(pid, main, secondary, dist=None):
    return {"placePrediction": {"placeId": pid, "text": {"text": f"{main}, {secondary}"}, "distanceMeters": dist,
                                "structuredFormat": {"mainText": {"text": main}, "secondaryText": {"text": secondary}}}}


@override_settings(GOOGLE_MAPS_SERVER_KEY=FAKE_KEY, GEO_PROVIDER="osm")   # mode OSM : la recherche reste Google
class GooglePlacesSearchTests(SimpleTestCase):
    def setUp(self):
        cache.clear()

    @patch("apps.geo.services.google_http.requests.request")
    def test_osm_mode_still_searches_with_google_places_new(self, rq):
        rq.return_value = resp({"suggestions": [pred("p1", "Cardio Gym", "Monastir", 120)]})
        out = places.autocomplete("cardio gym", LAT, LON, "sess-1234-abcd")
        self.assertEqual(out["provider"], "google")
        self.assertEqual(out["suggestions"][0]["main_text"], "Cardio Gym")
        self.assertEqual(rq.call_args.args[:2], ("POST", "https://places.googleapis.com/v1/places:autocomplete"))

    @patch("apps.geo.services.google_http.requests.request")
    def test_no_other_provider_is_called(self, rq):
        rq.return_value = resp({"suggestions": []})
        with patch("requests.get") as plain_get:
            places.autocomplete("ribat", LAT, LON)
            plain_get.assert_not_called()                       # ni Photon, ni Nominatim
        self.assertTrue(all("googleapis.com" in c.args[1] for c in rq.call_args_list))

    @patch("apps.geo.services.google_http.requests.request")
    def test_french_and_arabic_language_codes(self, rq):
        rq.return_value = resp({"suggestions": []})
        places.autocomplete("pharmacie", LAT, LON)
        self.assertEqual(rq.call_args.kwargs["json"]["languageCode"], "fr")
        places.autocomplete("مستشفى فطومة بورقيبة", LAT, LON)
        self.assertEqual(rq.call_args.kwargs["json"]["languageCode"], "ar")

    @patch("apps.geo.services.google_http.requests.request")
    def test_tunisia_restriction_position_bias_and_session_token(self, rq):
        rq.return_value = resp({"suggestions": []})
        places.autocomplete("skanes", LAT, LON, "sess-1234-abcd")
        body = rq.call_args_list[0].kwargs["json"]  # 1re requête : recherche nationale biaisée (la requête locale vient ensuite)
        self.assertEqual(body["includedRegionCodes"], ["tn"])
        self.assertEqual(body["locationBias"]["circle"]["center"], {"latitude": LAT, "longitude": LON})
        self.assertEqual(body["sessionToken"], "sess-1234-abcd")

    @patch("apps.geo.services.google_http.requests.request")
    def test_without_position_no_bias_and_no_default_coordinates(self, rq):
        rq.return_value = resp({"suggestions": []})
        places.autocomplete("skanes", None, None)
        body = rq.call_args.kwargs["json"]
        self.assertNotIn("locationBias", body)
        self.assertNotIn("origin", body)

    @patch("apps.geo.services.google_http.requests.request")
    def test_results_are_ranked_by_real_distance_and_coordinates_come_from_details(self, rq):
        rq.return_value = resp({"suggestions": [pred("far", "Pharmacie Loin", "Sousse", 9000), pred("near", "Pharmacie Proche", "Monastir", 150)]})
        out = places.autocomplete("pharmacie", LAT, LON)
        self.assertEqual([s["place_id"] for s in out["suggestions"]], ["near", "far"])  # le lieu le plus proche d'abord (avant : ordre de Google)
        self.assertIsNone(out["suggestions"][0]["lat"])           # coordonnées uniquement via Place Details

    @patch("apps.geo.services.google_http.requests.request")
    def test_place_details_returns_exact_google_coordinates(self, rq):
        rq.return_value = resp({"id": "p1", "displayName": {"text": "Cardio Gym"}, "formattedAddress": "Av. X, Monastir",
                                "location": {"latitude": 35.76912, "longitude": 10.81234}})
        d = places.details("p1", "sess-1234-abcd")
        self.assertEqual((d["lat"], d["lon"], d["name"]), (35.76912, 10.81234, "Cardio Gym"))
        self.assertEqual(rq.call_args.kwargs["headers"]["X-Goog-FieldMask"], "id,displayName,formattedAddress,location")
        self.assertEqual(rq.call_args.kwargs["params"]["sessionToken"], "sess-1234-abcd")

    @patch("apps.geo.services.google_http.requests.request")
    def test_billing_or_key_denied_is_an_explicit_error_with_no_fallback_and_no_key_leak(self, rq):
        rq.return_value = resp({"error": {"status": "PERMISSION_DENIED", "message": f"billing {FAKE_KEY}"}}, 403)
        with self.assertRaises(GeoProviderDenied) as ctx:
            places.autocomplete("ribat", LAT, LON)
        self.assertNotIn(FAKE_KEY, str(ctx.exception.message if hasattr(ctx.exception, "message") else ctx.exception))
        self.assertEqual(rq.call_count, 1)                         # aucun repli vers un autre fournisseur

    @patch("apps.geo.services.google_http.requests.request")
    def test_quota_error_is_explicit(self, rq):
        rq.return_value = resp({"error": {"status": "RESOURCE_EXHAUSTED"}}, 429)
        with self.assertRaises(GeoQuotaExceeded):
            places.autocomplete("ribat", LAT, LON)

    @patch("apps.geo.services.google_http.requests.request")
    def test_cache_without_session_avoids_a_second_google_call(self, rq):
        rq.return_value = resp({"suggestions": [pred("p1", "Le Ribat", "Monastir")]})
        places.autocomplete("ribat", LAT, LON)
        calls_after_first = rq.call_count          # recherche nationale + requête locale (aucun lieu proche à distance connue)
        places.autocomplete("ribat", LAT, LON)
        self.assertEqual(rq.call_count, calls_after_first)   # la seconde recherche vient du cache : aucun appel Google de plus


class PhotonIsGoneTests(SimpleTestCase):
    def test_no_photon_code_or_setting_remains(self):
        from django.conf import settings
        from apps.geo.services import osm
        self.assertFalse(hasattr(settings, "PHOTON_URL"))
        self.assertFalse(hasattr(osm, "search"))


# ═══════════════════════════════════════════════════════════════════════════════════════════════════════════════════
# Classement géographique des résultats (correction : « Rond-point 3 Août » depuis Monastir renvoyait des rues de Djedeida / La
# Goulette). Les réponses ci-dessous reprennent les VRAIES réponses mesurées sur Google Places (noms, distances) ; les appels
# restent SIMULÉS dans ces tests. Un contrôle réel est fait à part, avec la clé du projet.
# ═══════════════════════════════════════════════════════════════════════════════════════════════════════════════════
MONASTIR = (35.7643, 10.8113)
ARIANA = (36.8625, 10.1956)

# « Rond-point 3 Août » : biais de position (réponse nationale) — identique depuis Monastir, Ariana ou Tunis.
A_ROND_POINT = [pred("dj", "Rue du 3 Aout 1903", "Djedeida, Tunisie"), pred("gl", "Rue du 3 août", "La Goulette, Tunisie")]
# Même recherche restreinte à 10 km autour de Monastir.
B_ROND_POINT_MONASTIR = [
    pred("m3", "3 Aout", "Monastir, Tunisie", 2736), pred("mcafe", "café 3 Aout", "Monastir, Tunisie", 2401),
    pred("mres", "Résidence 3 aout", "Monastir, Tunisie", 2409), pred("mks", "Rond Point", "Ksibet El Médiouni, Tunisie", 7949),
    pred("mfoyer", "Foyer 3 Aout", "Monastir, Tunisie", 2269),
]
# « pharmacie » depuis Monastir : le biais renvoie Sousse (17 à 21 km) ; la requête restreinte renvoie Monastir (1 à 2 km).
A_PHARMA_MONASTIR = [pred("s1", "Pharmacie de nuit", "Sousse, Tunisie", 17264), pred("s2", "Pharmacie", "Sousse, Tunisie", 21180),
                     pred("s3", "Pharmacie Zaoui", "Sousse, Tunisie", 17645)]
B_PHARMA_MONASTIR = [pred("p1", "Pharmacie de NUIT Debbabi", "Monastir, Tunisie", 1233), pred("p2", "Pharmacie Chedia", "Monastir, Tunisie", 1939),
                     pred("p3", "Pharmacie de Nuit - Sihem", "Monastir, Tunisie", 1339), pred("p4", "Pharmacie de nuit", "Sahline, Tunisie", 9075)]
A_PHARMA_ARIANA = [pred("a1", "Pharmacie de nuit", "Ariana, Tunisie", 641), pred("a2", "Pharmacie du Centre Kobbi", "Ariana, Tunisie", 1838),
                   pred("a3", "Pharmacie de nuit", "Avenue Hédi Nouira, Ariana", 3565), pred("a4", "Pharmacie Centrale", "Ben Arous, Tunisie", 13080)]
# « Technopole Ghazela Ariana » depuis Monastir : destination volontairement lointaine (aucun lieu local ne correspond).
A_TECHNOPOLE = [pred("t1", "Technopôle El Gazala", "Ariana, Tunisie", 137558), pred("t2", "Centre Facturation Ariana", "Cebalat Ben Ammar", 137810),
                pred("t3", "Maison Ariana", "Tunisie", 137558), pred("t4", "CFRT ARIANA TUNISIE TELECOM", "Tunisie", 137812),
                pred("t5", "La Poste Parc Technologique", "Cebalat Ben Ammar, Ariana", 137361)]


def _google(a=None, b=None, b_error=False, calls=None):
    """Faux Google : répond selon le type de requête (biais = recherche nationale, restriction = requête locale)."""
    def fake(method, url, **kw):
        body = kw.get("json") or {}
        local = "locationRestriction" in body
        if calls is not None:
            calls.append(("restriction" if local else "biais" if "locationBias" in body else "sans-position", body))
        if local:
            if b_error:
                return resp({"error": {"status": "RESOURCE_EXHAUSTED"}}, 429)
            return resp({"suggestions": b or []})
        return resp({"suggestions": a or []})
    return fake


def ids(out):
    return [s["place_id"] for s in out["suggestions"]]


@override_settings(GOOGLE_MAPS_SERVER_KEY=FAKE_KEY, GEO_PROVIDER="osm")
class ProximityRankingTests(SimpleTestCase):
    def setUp(self):
        cache.clear()

    def _run(self, q, pos, a, b=None, b_error=False, session=None):
        calls = []
        with patch("apps.geo.services.google_http.requests.request", side_effect=_google(a, b, b_error, calls)):
            out = places.autocomplete(q, pos[0] if pos else None, pos[1] if pos else None, session)
        return out, calls

    # TEST A : Monastir, « Rond-point 3 Août » → le lieu correspondant le plus proche à Monastir en premier.
    def test_A_monastir_nearest_matching_place_first_then_by_proximity(self):
        out, calls = self._run("Rond-point 3 Août", MONASTIR, A_ROND_POINT, B_ROND_POINT_MONASTIR)
        self.assertEqual(ids(out), ["mfoyer", "mcafe", "mres", "m3", "mks", "dj", "gl"])
        self.assertEqual(out["suggestions"][0]["main_text"], "Foyer 3 Aout")      # 2 269 m : le plus proche
        self.assertEqual([c[0] for c in calls], ["biais", "restriction"])

    # TEST B / C : le classement dépend de la position (ici : pharmacies ; Monastir puis Ariana).
    def test_B_C_ranking_follows_the_users_position(self):
        monastir, _ = self._run("pharmacie", MONASTIR, A_PHARMA_MONASTIR, B_PHARMA_MONASTIR)
        ariana, _ = self._run("pharmacie", ARIANA, A_PHARMA_ARIANA)
        self.assertEqual(ids(monastir)[:4], ["p1", "p3", "p2", "p4"])              # Monastir d'abord (1,2 → 9 km)
        self.assertEqual(ids(monastir)[4:], ["s1", "s2", "s3"])                    # puis Sousse (17 à 21 km, même tranche : ordre de Google)
        self.assertEqual(ids(ariana), ["a1", "a2", "a3", "a4"])                    # depuis Ariana : les pharmacies d'Ariana
        self.assertNotEqual(ids(monastir)[0], ids(ariana)[0])

    def test_local_query_uses_a_restriction_zone_and_same_session_and_position_origin(self):
        out, calls = self._run("pharmacie", MONASTIR, A_PHARMA_MONASTIR, B_PHARMA_MONASTIR, session="sess-1234-abcd")
        (kind_a, body_a), (kind_b, body_b) = calls
        self.assertEqual((kind_a, kind_b), ("biais", "restriction"))
        self.assertEqual(body_a["locationBias"]["circle"]["radius"], places.BIAS_RADIUS_M)
        self.assertEqual(body_b["locationRestriction"]["circle"]["radius"], places.LOCAL_RADIUS_M)
        self.assertNotIn("locationBias", body_b)                                  # Google refuse biais + restriction ensemble
        for body in (body_a, body_b):
            self.assertEqual(body["origin"], {"latitude": MONASTIR[0], "longitude": MONASTIR[1]})
            self.assertEqual(body["sessionToken"], "sess-1234-abcd")
            self.assertEqual(body["includedRegionCodes"], ["tn"])

    # TEST D : Monastir, destination volontairement lointaine → toujours trouvable, meilleur résultat toujours en tête.
    def test_D_far_destination_is_still_found_and_best_match_stays_first(self):
        out, calls = self._run("Technopole Ghazela Ariana", MONASTIR, A_TECHNOPOLE, b=[])
        self.assertEqual(ids(out)[0], "t1")                                         # « Technopôle El Gazala » reste premier
        self.assertEqual(set(ids(out)), {"t1", "t2", "t3", "t4", "t5"})            # aucun résultat éloigné supprimé
        self.assertEqual(ids(out), ["t1", "t2", "t3", "t4", "t5"])                 # écarts de quelques centaines de mètres : ordre de pertinence conservé
        self.assertEqual(out["suggestions"][0]["distance_m"], 137558)

    def test_far_results_are_ordered_by_distance_band_but_never_dropped(self):
        a = [pred("x135", "Lieu A", "Ariana", 135_000), pred("x100", "Lieu B", "Nasr Allah", 99_000), pred("x137", "Lieu C", "Regueb", 137_000)]
        out, _ = self._run("lieu", MONASTIR, a, b=[])
        self.assertEqual(ids(out), ["x100", "x135", "x137"])                        # 99 km devant 135/137 km (tranche plus proche) ; 135/137 : ordre Google

    # TEST E : GPS indisponible → recherche normale, aucune coordonnée inventée, un seul appel.
    def test_E_without_gps_normal_search_single_call_google_order(self):
        out, calls = self._run("Rond-point 3 Août", None, A_ROND_POINT, B_ROND_POINT_MONASTIR)
        self.assertEqual(ids(out), ["dj", "gl"])                                    # ordre de Google, rien d'ajouté
        self.assertEqual([c[0] for c in calls], ["sans-position"])
        body = calls[0][1]
        for k in ("locationBias", "locationRestriction", "origin"):
            self.assertNotIn(k, body)

    def test_no_local_query_when_google_already_returns_enough_nearby_places(self):
        out, calls = self._run("pharmacie", ARIANA, A_PHARMA_ARIANA, b=B_PHARMA_MONASTIR)
        self.assertEqual([c[0] for c in calls], ["biais"])                          # pas d'appel Google supplémentaire
        self.assertNotIn("p1", ids(out))

    def test_local_query_failure_keeps_the_national_results(self):
        out, calls = self._run("Rond-point 3 Août", MONASTIR, A_ROND_POINT, b=None, b_error=True)
        self.assertEqual([c[0] for c in calls], ["biais", "restriction"])
        self.assertEqual(ids(out), ["dj", "gl"])                                    # la recherche ne tombe pas en erreur

    def test_national_query_failure_is_still_an_explicit_error(self):
        with patch("apps.geo.services.google_http.requests.request", return_value=resp({"error": {"status": "PERMISSION_DENIED"}}, 403)):
            with self.assertRaises(GeoProviderDenied):
                places.autocomplete("ribat", MONASTIR[0], MONASTIR[1])

    def test_duplicates_between_both_queries_are_removed(self):
        a = [pred("dup", "3 Aout", "Monastir, Tunisie", 2736), pred("only_a", "Rue 3 Aout", "Sousse", 20_000)]
        b = [pred("dup", "3 Aout", "Monastir, Tunisie", 2736), pred("only_b", "Foyer 3 Aout", "Monastir, Tunisie", 2269)]
        out, _ = self._run("3 aout", MONASTIR, a, b)
        self.assertEqual(sorted(ids(out)), ["dup", "only_a", "only_b"])
        self.assertEqual(ids(out), ["only_b", "dup", "only_a"])

    def test_unknown_distance_is_never_invented_and_ranks_after_known_places(self):
        out, _ = self._run("3 août", MONASTIR, [pred("st", "Rue du 3 Aout 1903", "Djedeida", None), pred("p", "3 Aout", "Monastir", 2736)],
                           b=[pred("p", "3 Aout", "Monastir", 2736)])
        self.assertEqual(ids(out), ["p", "st"])
        self.assertIsNone(out["suggestions"][1]["distance_m"])                      # jamais de distance fabriquée
        self.assertTrue(all(s["lat"] is None and s["lon"] is None for s in out["suggestions"]))

    def test_unknown_distance_inside_the_local_zone_ranks_before_far_known_places(self):
        a = [pred("far", "3 Aout", "Monastir", 134_498), pred("street", "Avenue du 3 Août 1903", "Tunis", None)]
        b = [pred("street", "Avenue du 3 Août 1903", "Tunis", None)]               # renvoyée par la requête restreinte : dans la zone
        out, _ = self._run("3 août", ARIANA, a, b)
        self.assertEqual(ids(out), ["street", "far"])

    def test_distance_shown_is_still_the_one_given_by_google(self):
        out, _ = self._run("pharmacie", MONASTIR, A_PHARMA_MONASTIR, B_PHARMA_MONASTIR)
        by_id = {s["place_id"]: s["distance_m"] for s in out["suggestions"]}
        self.assertEqual(by_id["p1"], 1233)
        self.assertEqual(by_id["s1"], 17264)

    def test_distance_band_is_a_doubling_scale(self):
        self.assertEqual([places._distance_band(m) for m in (500, 1000, 1500, 3000, 7000, 15000, 40000, 137000)], [0, 0, 1, 2, 3, 4, 6, 8])

    def test_ranking_changes_with_a_new_position(self):
        with patch("apps.geo.services.google_http.requests.request", side_effect=_google(A_PHARMA_MONASTIR, B_PHARMA_MONASTIR)):
            first = places.autocomplete("pharmacie", *MONASTIR)
        with patch("apps.geo.services.google_http.requests.request", side_effect=_google(A_PHARMA_ARIANA)):
            second = places.autocomplete("pharmacie", *ARIANA)
        self.assertEqual(ids(first)[0], "p1")
        self.assertEqual(ids(second)[0], "a1")


@override_settings(GOOGLE_MAPS_SERVER_KEY=FAKE_KEY, GEO_PROVIDER="osm")
class QuotaSavingCacheTests(SimpleTestCase):
    """Le quota Google d'autocomplétion est limité (100 requêtes/jour constaté) : le cache sert aussi avec un jeton de session."""

    def setUp(self):
        cache.clear()

    def test_cache_is_used_even_with_a_session_token(self):
        with patch("apps.geo.services.google_http.requests.request", side_effect=_google(A_PHARMA_ARIANA)) as rq:
            first = places.autocomplete("pharmacie", ARIANA[0], ARIANA[1], "sess-aaaa-1111")
            calls = rq.call_count
            second = places.autocomplete("pharmacie", ARIANA[0], ARIANA[1], "sess-bbbb-2222")   # autre session, même recherche
        self.assertEqual(rq.call_count, calls)                       # aucun appel Google de plus
        self.assertEqual(ids(first), ids(second))

    def test_cache_cell_is_about_110_m_so_cached_distances_stay_accurate(self):
        with patch("apps.geo.services.google_http.requests.request", side_effect=_google(A_PHARMA_ARIANA)) as rq:
            places.autocomplete("pharmacie", 36.8621, 10.1956, "sess-aaaa-1111")
            calls = rq.call_count
            places.autocomplete("pharmacie", 36.86214, 10.19561, "sess-aaaa-1111")                # quelques mètres : même cellule
            self.assertEqual(rq.call_count, calls)
            places.autocomplete("pharmacie", 36.8645, 10.1956, "sess-aaaa-1111")                  # ~200 m : nouvelle cellule → nouvelle recherche
            self.assertGreater(rq.call_count, calls)

    def test_a_failed_search_is_never_cached(self):
        with patch("apps.geo.services.google_http.requests.request", return_value=resp({"error": {"status": "RESOURCE_EXHAUSTED"}}, 429)) as rq:
            for _ in range(2):
                with self.assertRaises(GeoQuotaExceeded):
                    places.autocomplete("esprim", MONASTIR[0], MONASTIR[1], "sess-aaaa-1111")
        self.assertEqual(rq.call_count, 2)                           # chaque essai retente Google (rien de faux n'est mémorisé)
        with patch("apps.geo.services.google_http.requests.request", side_effect=_google([pred("e1", "ESPRIM", "Monastir, Tunisie", 1900)], b=[])):
            out = places.autocomplete("esprim", MONASTIR[0], MONASTIR[1], "sess-aaaa-1111")
        self.assertEqual(ids(out), ["e1"])                           # le quota revenu, la recherche fonctionne
