"""Vues API des courses immédiates (création, suivi, transitions, annulation et notation)."""
import logging
import math
from datetime import datetime, timedelta, timezone
from bson import ObjectId

from rest_framework.views import APIView
from rest_framework.response import Response

from apps.accounts.permissions import IsPassenger, IsPassengerOrDriver
from apps.accounts.permissions import IsApprovedDriver as IsDriver  # actions de course : chauffeurs APPROUVÉS uniquement
from persistence.repositories.rides_repo import (
    find_ride_by_id, find_active_ride_for_passenger,
    get_ride_history, add_rating, set_passenger_location, PASSENGER_LOCATION_STATUSES,
)
from domain.services.ride_service import (
    cancel_ride, declare_arrival,
    start_ride, finish_ride, declare_no_show,
)
from domain.invariants import (
    RATING_MIN,
    RATING_MAX,
    RATING_COMMENT_MAX_CHARS,
    RATING_EDIT_WINDOW_HOURS,
)
from domain.exceptions import RideNotFound, PermissionDenied, RideNotTrackable
from datetime import timedelta
from domain.services.dispatch_service import run_cycle_if_due
from domain.services.idempotency import run_idempotent
from domain.services.location_service import parse_driver_fix
from apps.rides.serializers import serialize_ride, serialize_rides_batch

logger = logging.getLogger(__name__)


def _parse_proposed_amount_millimes(data) -> int | None:
    """Extrait un montant proposé (>= 0) en millimes sans effacer 0 ; lève ValueError si invalide."""
    raw_m = None
    if data.get("proposed_amount_millimes") is not None:
        raw_m = data.get("proposed_amount_millimes")
    elif data.get("amount_millimes") is not None:
        raw_m = data.get("amount_millimes")

    if raw_m is not None:
        if isinstance(raw_m, bool) or raw_m == "":
            raise ValueError("Tarif proposé invalide (nombre >= 0 attendu).")
        try:
            val = float(raw_m)
        except (TypeError, ValueError) as exc:
            raise ValueError("Tarif proposé invalide (nombre >= 0 attendu).") from exc
        if not math.isfinite(val) or val < 0 or val > 500_000:
            raise ValueError("Tarif proposé invalide (0 à 500 000 millimes maximum).")
        return int(round(val))

    raw_tnd = data.get("proposed_price_tnd")
    if raw_tnd is not None and raw_tnd != "":
        if isinstance(raw_tnd, bool):
            raise ValueError("Tarif proposé invalide (nombre >= 0 attendu).")
        try:
            val = float(raw_tnd)
        except (TypeError, ValueError) as exc:
            raise ValueError("Tarif proposé invalide (nombre >= 0 attendu).") from exc
        if not math.isfinite(val) or val < 0:
            raise ValueError("Tarif proposé invalide (nombre >= 0 attendu).")
        millimes = int(round(val * 1000))
        if millimes > 500_000:
            raise ValueError("Tarif proposé invalide (0 à 500 000 millimes maximum).")
        return millimes

    return None


class RideListCreateView(APIView):
    """GET /api/v1/rides  |  POST /api/v1/rides"""
    permission_classes = [IsPassengerOrDriver]

    def get(self, request):
        try:
            raw_limit = request.query_params.get("limit", 20)
            raw_skip = request.query_params.get("skip", 0)
            limit_val = int(raw_limit)
            skip_val = int(raw_skip)
        except (TypeError, ValueError):
            return Response({"error": "VALIDATION_ERROR",
                             "message": "limit et skip doivent être des entiers positifs.", "detail": {}}, status=422)
        if limit_val < 1 or skip_val < 0:
            return Response({"error": "VALIDATION_ERROR",
                             "message": "limit (>= 1) et skip (>= 0) invalides.", "detail": {}}, status=422)
        before_id = (request.query_params.get("before_id") or request.query_params.get("cursor") or "").strip() or None
        if before_id is not None and not ObjectId.is_valid(before_id):
            return Response({"error": "VALIDATION_ERROR",
                             "message": "before_id invalide.", "detail": {}}, status=422)
        limit = min(limit_val, 100)
        skip = 0 if before_id else skip_val
        rides = get_ride_history(request.user.id, request.user.role, limit, skip, before_id=before_id)
        resp = Response(serialize_rides_batch(rides))
        if len(rides) == limit and rides:
            resp["X-Next-Cursor"] = str(rides[-1]["_id"])
        return resp

    def post(self, request):
        cmd_id = request.data.get("command_id")
        logger.info("[RIDE] request_received user_id=%s role=%s command_id=%s", request.user.id, request.user.role, cmd_id)
        if request.user.role != "passenger":
            return Response({"error": "PERMISSION_DENIED",
                             "message": "Seul un passager peut créer une course.", "detail": {}}, status=403)
        origin      = request.data.get("origin")
        destination = request.data.get("destination")
        if not isinstance(origin, dict) or not isinstance(destination, dict):
            return Response({"error": "MISSING_FIELD",
                             "message": "origin et destination requis.", "detail": {}}, status=400)
        try:
            proposed_millimes = _parse_proposed_amount_millimes(request.data)
        except ValueError as exc:
            return Response({"error": "VALIDATION_ERROR",
                             "message": str(exc), "detail": {}}, status=422)

        def _create():
            city_id = str(request.data.get("city_id") or "monastir").strip().lower() or "monastir"
            logger.info("[RIDE] payload_validated passenger_id=%s command_id=%s amount_millimes=%s",
                        request.user.id, cmd_id, proposed_millimes)
            from domain.services.ride_service import create_and_dispatch_ride
            ride = create_and_dispatch_ride(
                request.user.id,
                origin,
                destination,
                proposed_millimes,
                route_distance_m=request.data.get("route_distance_m"),
                route_duration_s=request.data.get("route_duration_s"),
                city_id=city_id,
            )
            serialized = serialize_ride(ride)
            logger.info("[RIDE] response_ready ride_id=%s status=%s driver_id=%s",
                        serialized.get("id"), serialized.get("status"), serialized.get("driver_id"))
            return serialized, 201

        body, status = run_idempotent(request.user.id, cmd_id, "ride.create", _create)
        return Response(body, status=status)


class RideActiveView(APIView):
    """GET /api/v1/rides/active"""
    permission_classes = [IsPassengerOrDriver]

    def get(self, request):
        run_cycle_if_due()  # expiration / répartition au chauffeur suivant sans processus séparé
        if request.user.role == "passenger":
            ride = find_active_ride_for_passenger(request.user.id)
        else:
            from persistence.repositories.rides_repo import find_active_ride_for_driver
            ride = find_active_ride_for_driver(request.user.id)
        if not ride:
            return Response({"detail": "Aucune course active."}, status=404)
        return Response(serialize_ride(ride))


class RideDetailView(APIView):
    """GET /api/v1/rides/{id}"""
    permission_classes = [IsPassengerOrDriver]

    def get(self, request, ride_id):
        run_cycle_if_due()  # expiration / répartition au chauffeur suivant sans processus séparé
        ride = find_ride_by_id(ride_id)
        if not ride:
            raise RideNotFound()
        # Vérifier propriété
        uid = request.user.id
        if str(ride.get("passenger_id")) != uid and str(ride.get("driver_id")) != uid:
            raise PermissionDenied()
        return Response(serialize_ride(ride))


class RideCancelView(APIView):
    """POST /api/v1/rides/{id}/cancel"""
    permission_classes = [IsPassengerOrDriver]

    def post(self, request, ride_id):
        ride = find_ride_by_id(ride_id)
        if not ride:
            raise RideNotFound()
        uid = request.user.id
        actor = request.user.role
        # Vérifier propriété
        if actor == "passenger" and str(ride.get("passenger_id")) != uid:
            raise PermissionDenied()
        if actor == "driver" and str(ride.get("driver_id")) != uid:
            raise PermissionDenied()
        raw_reason = request.data.get("reason", "")
        if raw_reason is None:
            raw_reason = ""
        if not isinstance(raw_reason, str) or len(raw_reason.strip()) > 300:
            return Response(
                {
                    "error": "VALIDATION_ERROR",
                    "message": "Motif d'annulation invalide (300 caractères maximum).",
                    "detail": {},
                },
                status=422,
            )
        reason = raw_reason.strip()

        def _cancel():
            result = cancel_ride(ride_id, actor, reason)
            logger.info("[RIDE] cancelled ride_id=%s actor=%s user_id=%s", ride_id, actor, uid)
            return result, 200

        body, status = run_idempotent(uid, request.data.get("command_id"), "ride.cancel", _cancel)
        return Response(body, status=status)


class RidePassengerLocationView(APIView):
    """
    POST /api/v1/rides/{id}/passenger-location
    Body : {"lon", "lat", "precision_m", "captured_at": ISO8601, "sequence"?}
    Position RÉELLE du passager, transmise au chauffeur de la course tant qu'il vient le chercher (ATTRIBUEE, SUR_PLACE).
    Mêmes contrôles que la position chauffeur : précision, fraîcheur, horodatage de mesure, ordre.
    """
    permission_classes = [IsPassenger]

    def post(self, request, ride_id):
        ride = find_ride_by_id(ride_id)
        if not ride:
            raise RideNotFound()
        if str(ride.get("passenger_id")) != request.user.id:
            raise PermissionDenied()
        if ride.get("status") not in PASSENGER_LOCATION_STATUSES:
            raise RideNotTrackable("Le partage de position n'est possible qu'une fois un chauffeur en route vers vous.")
        fix = parse_driver_fix(request.data, now=datetime.now(timezone.utc))
        if not set_passenger_location(ride_id, request.user.id, fix):
            return Response({"detail": "Position ignorée (hors d'ordre ou course terminée)."}, status=202)
        return Response({"detail": "Position enregistrée."})


class RideRatingView(APIView):
    """POST /api/v1/rides/{id}/rating"""
    permission_classes = [IsPassenger]

    def post(self, request, ride_id):
        ride = find_ride_by_id(ride_id)
        if not ride:
            raise RideNotFound()
        if str(ride.get("passenger_id")) != request.user.id:
            raise PermissionDenied()
        rating = request.data.get("rating")
        raw_comment = request.data.get("comment")
        if isinstance(rating, bool) or not isinstance(rating, int) or not (RATING_MIN <= rating <= RATING_MAX):
            return Response({"error": "VALIDATION_ERROR",
                             "message": f"rating : entier {RATING_MIN}–{RATING_MAX}.", "detail": {}}, status=422)
        if raw_comment is not None:
            if not isinstance(raw_comment, str):
                return Response({"error": "VALIDATION_ERROR",
                                 "message": "commentaire : texte attendu.", "detail": {}}, status=422)
            comment = raw_comment.strip()
            if len(comment) > RATING_COMMENT_MAX_CHARS:
                return Response({"error": "VALIDATION_ERROR",
                                 "message": f"commentaire : {RATING_COMMENT_MAX_CHARS} caractères maximum.", "detail": {}}, status=422)
        else:
            comment = None

        if ride.get("rating") is not None:
            anchor = ride.get("finished_at") or ride.get("rating_updated_at") or ride.get("updated_at")
            if anchor is not None:
                anchor_utc = anchor if anchor.tzinfo else anchor.replace(tzinfo=timezone.utc)
                if datetime.now(timezone.utc) - anchor_utc > timedelta(hours=RATING_EDIT_WINDOW_HOURS):
                    return Response({"error": "RATING_WINDOW_EXPIRED",
                                     "message": "Délai de modification de la note dépassé (24 h).", "detail": {}}, status=409)

        ok = add_rating(ride_id, rating, comment)
        if not ok:
            return Response({"error": "RATING_FAILED",
                             "message": "Note non enregistrée (course non TERMINEE ?).", "detail": {}}, status=409)
        return Response({"detail": "Note enregistrée."})


class RideArriveView(APIView):
    """POST /api/v1/rides/{id}/arrive"""
    permission_classes = [IsDriver]

    def post(self, request, ride_id):
        def _arrive():
            declare_arrival(ride_id, request.user.id)
            logger.info("[RIDE] arrived ride_id=%s driver_id=%s", ride_id, request.user.id)
            updated = find_ride_by_id(ride_id)
            return (serialize_ride(updated) if updated else {"status": "SUR_PLACE"}), 200

        body, status = run_idempotent(request.user.id, request.data.get("command_id"), "ride.arrive", _arrive)
        return Response(body, status=status)


class RideStartView(APIView):
    """POST /api/v1/rides/{id}/start"""
    permission_classes = [IsDriver]

    def post(self, request, ride_id):
        def _start():
            start_ride(ride_id, request.user.id)
            logger.info("[RIDE] started ride_id=%s driver_id=%s", ride_id, request.user.id)
            updated = find_ride_by_id(ride_id)
            return (serialize_ride(updated) if updated else {"status": "EN_COURS"}), 200

        body, status = run_idempotent(request.user.id, request.data.get("command_id"), "ride.start", _start)
        return Response(body, status=status)


class RideFinishView(APIView):
    """POST /api/v1/rides/{id}/finish — DEC-002 : montant compteur + espèces"""
    permission_classes = [IsDriver]

    def post(self, request, ride_id):
        def _finish():
            amount = request.data.get("amount_millimes")
            if isinstance(amount, bool) or not isinstance(amount, int):
                ride = find_ride_by_id(ride_id)
                if ride and ride.get("amount_millimes") is not None:
                    amount = int(ride["amount_millimes"])
                else:
                    return {"error": "VALIDATION_ERROR",
                            "message": "amount_millimes : entier en millimes requis.", "detail": {}}, 422
            if amount < 0 or amount > 500_000:
                return {"error": "VALIDATION_ERROR",
                        "message": "amount_millimes doit être compris entre 0 et 500 000 millimes.", "detail": {}}, 422
            finish_ride(ride_id, request.user.id, amount)
            logger.info("[RIDE] finished ride_id=%s driver_id=%s amount_millimes=%s", ride_id, request.user.id, amount)
            updated = find_ride_by_id(ride_id)
            return (serialize_ride(updated) if updated else {"status": "TERMINEE"}), 200

        body, status = run_idempotent(request.user.id, request.data.get("command_id"), "ride.finish", _finish)
        return Response(body, status=status)


class RideNoShowView(APIView):
    """POST /api/v1/rides/{id}/no-show"""
    permission_classes = [IsDriver]

    def post(self, request, ride_id):
        def _no_show():
            declare_no_show(ride_id, request.user.id)
            updated = find_ride_by_id(ride_id)
            return (serialize_ride(updated) if updated else {"status": "ANNULEE"}), 200

        body, status = run_idempotent(request.user.id, request.data.get("command_id"), "ride.no_show", _no_show)
        return Response(body, status=status)
