"""Endpoints géographiques (serveur uniquement). Réponses reconstruites champ par champ : aucune clé, aucun champ brut."""
import logging
from django.conf import settings
from rest_framework.views import APIView
from rest_framework.response import Response
from apps.admin_api.permissions import IsAdminSession
from apps.geo import validation as v
from apps.geo.engine import discovery as engine_discovery
from apps.geo.engine import nearby as engine_nearby
from apps.geo.engine import search as engine_search
from apps.geo.engine import store as engine_store
from apps.geo.errors import GeoInvalidParams
from apps.geo.throttles import GeoUserRateThrottle
from apps.geo.services import geocoding, places, routes, locate as locate_service


logger = logging.getLogger("apps.geo.diag")


def _diag(msg, *args):
    """Journal de diagnostic TEMPORAIRE (GEO_DIAGNOSTIC_LOGS) : coordonnées et résultats, jamais de clé."""
    if settings.GEO_DIAGNOSTIC_LOGS:
        logger.info("[GEO-DIAG] " + msg, *args)


class _GeoView(APIView):
    throttle_classes = [GeoUserRateThrottle]


class ReverseGeocodeView(_GeoView):
    """GET /api/v1/geo/reverse?lat=&lon="""

    def get(self, request):
        return Response(geocoding.reverse_geocode(request.query_params.get("lat"), request.query_params.get("lon")))


class AutocompleteView(_GeoView):
    """GET /api/v1/geo/places/autocomplete?q=&lat=&lon=&session=&country=&limit="""

    def get(self, request):
        q = v.clean_query(request.query_params.get("q"))
        raw_lat, raw_lon = request.query_params.get("lat"), request.query_params.get("lon")
        session = v.clean_session(request.query_params.get("session"))
        if getattr(settings, "MAPS_ENGINE_ENABLED", True):
            # Position facultative et internationale : aucune coordonnée par défaut n'est inventée (pas de biais artificiel).
            lat, lon = v.clean_global_coords(raw_lat, raw_lon)
            country = v.clean_country(request.query_params.get("country"))
            limit = v.clean_limit(request.query_params.get("limit"))
            out = engine_search.search(q, lat, lon, session, country=country, limit=limit)
            _diag("autocomplete q=%r origine=%s fournisseur=%s sources=%s resultats=%d",
                  q, (lat, lon), out.get("provider"), out.get("sources_used"), len(out.get("suggestions", [])))
            return Response(out)
        lat, lon = geocoding.validate_coords(raw_lat, raw_lon) if raw_lat not in (None, "") and raw_lon not in (None, "") else (None, None)
        out = places.autocomplete(q, lat, lon, session)
        _diag("autocomplete q=%r origine=%s fournisseur=%s resultats=%d", q, (lat, lon), out.get("provider"), len(out.get("suggestions", [])))
        return Response(out)


class NearbyView(_GeoView):
    """GET /api/v1/geo/places/nearby?lat=&lon=&radius="""

    def get(self, request):
        lat, lon = geocoding.validate_coords(request.query_params.get("lat"), request.query_params.get("lon"))
        return Response(places.nearby(lat, lon, v.clean_radius(request.query_params.get("radius", 100))))


class NearbyDestinationsView(_GeoView):
    """GET /api/v1/geo/places/nearby-destinations?lat=&lon=&radius=&limit=&lang=&source=&accuracy=

    Mode A (champ destination vide) : découverte GPS locale multi-sources internationale (Maps Engine).
    """

    def get(self, request):
        lat, lon = v.clean_global_coords(request.query_params.get("lat"), request.query_params.get("lon"))
        if lat is None or lon is None:
            raise GeoInvalidParams("Coordonnées lat et lon requises pour la découverte locale.")
        raw_radius = request.query_params.get("radius_m")
        if raw_radius in (None, ""):
            raw_radius = request.query_params.get("radius")
        radius = v.clean_nearby_discovery_radius(raw_radius)
        limit = v.clean_limit(request.query_params.get("limit"), default=10, maximum=20)
        lang = v.clean_lang(request.query_params.get("lang"))
        source = v.clean_location_source(request.query_params.get("source"))
        raw_acc = request.query_params.get("accuracy_m")
        if raw_acc in (None, ""):
            raw_acc = request.query_params.get("accuracy")
        accuracy_m = None
        if raw_acc not in (None, ""):
            try:
                acc = float(raw_acc)
                if 0 <= acc <= 10_000:
                    accuracy_m = round(acc, 1)
            except ValueError:
                accuracy_m = None
        out = engine_nearby.discover_nearby(
            lat, lon,
            radius_m=radius,
            limit=limit,
            lang=lang,
            source=source,
            accuracy_m=accuracy_m,
        )
        _diag(
            "nearby-destinations origine=(%.5f,%.5f) src=%s acc=%s rayon=%sm sources=%s resultats=%d",
            lat, lon, source, accuracy_m, out.get("radius_used_m"), out.get("sources_used"), len(out.get("suggestions", [])),
        )
        return Response(out)


class PlaceDetailsView(_GeoView):
    """GET /api/v1/geo/places/<place_id>?session="""

    def get(self, request, place_id):
        pid = v.clean_place_id(place_id)
        if pid.startswith("mp_"):
            doc = engine_store.get_by_id(pid)
            if doc is None:
                return Response({"error": "place_not_found", "message": "Lieu interne introuvable."}, status=404)
            return Response(doc)
        return Response(places.details(pid, v.clean_session(request.query_params.get("session"))))


class RouteView(_GeoView):
    """POST /api/v1/geo/route  { origin:{lat,lon}, destination:{lat,lon} }"""

    def post(self, request):
        origin, destination = v.clean_route(request.data)
        out = routes.compute_route(origin, destination)
        _diag("route depart=(%.6f,%.6f) arrivee=(%.6f,%.6f) fournisseur=%s distance_m=%s duree_s=%s tarif=%s accroche_m=%s",
              origin[0], origin[1], destination[0], destination[1], out.get("provider"), out.get("distance_m"),
              out.get("duration_s"), out.get("fare"), out.get("snap_m"))
        return Response(out)


class LocateView(_GeoView):
    """GET /api/v1/geo/locate?lat=&lon=&accuracy= — libellé fiable de la position actuelle (établissement > rue > quartier > ville)."""

    def get(self, request):
        accuracy = request.query_params.get("accuracy")
        try:
            accuracy = float(accuracy) if accuracy not in (None, "") else None
        except ValueError:
            accuracy = None
        if accuracy is not None and not (0 <= accuracy <= 10000):
            accuracy = None
        out = locate_service.locate(request.query_params.get("lat"), request.query_params.get("lon"), accuracy)
        _diag("locate gps=(%s,%s) precision_m=%s -> kind=%s label=%r approx=%s", request.query_params.get("lat"),
              request.query_params.get("lon"), accuracy, out.get("kind"), out.get("label"), out.get("approximate"))
        return Response(out)


class MapsEngineStatusView(APIView):
    """GET /api/v1/geo/engine/status — Surveillance admin du Maps Engine (fournisseurs, santé, quotas, base interne, qualité)."""
    permission_classes = [IsAdminSession]

    def get(self, request):
        data = engine_search.engine_status()
        if request.query_params.get("audit") in ("1", "true", "True"):
            data["quality_audit"] = engine_discovery.audit_quality(limit=30)
        return Response(data)


class MapsEnginePlaceReviewView(APIView):
    """POST /api/v1/geo/engine/places/<place_id>/status — Décision manuelle admin (verified / rejected / candidate)."""
    permission_classes = [IsAdminSession]

    def post(self, request, place_id):
        pid = v.clean_place_id(place_id)
        raw_id = pid[3:] if pid.startswith("mp_") else pid
        status_val = (request.data or {}).get("status")
        if status_val not in ("verified", "rejected", "candidate"):
            return Response({"error": "invalid_status", "message": "Statut attendu : verified, rejected ou candidate."}, status=400)
        admin_email = (getattr(request, "admin_session", None) or {}).get("email", "admin")
        try:
            ok = engine_store.set_status(raw_id, status_val, by=admin_email)
        except Exception:
            return Response({"error": "invalid_place_id", "message": "Identifiant de lieu interne invalide."}, status=400)
        if not ok:
            return Response({"error": "place_not_found", "message": "Lieu interne introuvable."}, status=404)
        return Response({"place_id": f"mp_{raw_id}", "status": status_val})
