"""Vues DRF pour les réservations programmées (« Planifier un taxi »)."""
from datetime import datetime, timezone

from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.permissions import (
    IsApprovedDriver as IsDriver,
    IsPassenger,
    IsPassengerOrDriver,
)
from domain.exceptions import PermissionDenied, ScheduledRideNotFound
from domain.services.dispatch_service import run_cycle_if_due
from domain.services.idempotency import run_idempotent
from domain.services.scheduled_ride_service import (
    accept_scheduled_offer,
    cancel_scheduled_ride,
    complete_scheduled_ride,
    create_and_dispatch_scheduled_ride,
    refuse_scheduled_offer,
    serialize_scheduled_offer,
    serialize_scheduled_ride,
)
from persistence.repositories.scheduled_rides_repo import (
    find_scheduled_ride_by_id,
    list_offers_for_scheduled_ride,
    list_pending_offers_for_driver,
    list_scheduled_rides_for_driver,
    list_scheduled_rides_for_passenger,
)


def _now() -> datetime:
    return datetime.now(timezone.utc)


class ScheduledRideListCreateView(APIView):
    """GET /api/v1/scheduled-rides  |  POST /api/v1/scheduled-rides"""
    permission_classes = [IsPassenger]

    def get(self, request):
        run_cycle_if_due()
        status_filter = request.query_params.get("status", "all")
        try:
            raw_limit = int(request.query_params.get("limit", 50))
        except (TypeError, ValueError):
            raw_limit = 50
        limit = max(1, min(raw_limit, 100))
        rides = list_scheduled_rides_for_passenger(request.user.id, status_filter=status_filter, limit=limit)
        now = _now()
        return Response([serialize_scheduled_ride(r, viewer_role="passenger", now=now) for r in rides])

    def post(self, request):
        origin = request.data.get("origin")
        destination = request.data.get("destination")
        scheduled_at = request.data.get("scheduled_at")
        if not origin or not destination or not scheduled_at:
            return Response(
                {"error": "MISSING_FIELD", "message": "origin, destination et scheduled_at sont requis.", "detail": {}},
                status=400,
            )

        raw_pax = request.data.get("passengers_count")
        pax = 1 if raw_pax is None else raw_pax

        def _create():
            ride = create_and_dispatch_scheduled_ride(
                request.user.id,
                origin,
                destination,
                scheduled_at,
                passengers_count=pax,
                has_luggage=bool(request.data.get("has_luggage", False)),
                notes=request.data.get("notes") if request.data.get("notes") is not None else "",
                route_distance_m=request.data.get("route_distance_m"),
                route_duration_s=request.data.get("route_duration_s"),
                estimated_amount_millimes=request.data.get("estimated_amount_millimes"),
            )
            return serialize_scheduled_ride(ride, viewer_role="passenger"), 201

        body, status = run_idempotent(request.user.id, request.data.get("command_id"), "scheduled_ride.create", _create)
        return Response(body, status=status)


class ScheduledRideDetailView(APIView):
    """GET /api/v1/scheduled-rides/{id}"""
    permission_classes = [IsPassengerOrDriver]

    def get(self, request, ride_id):
        run_cycle_if_due()
        ride = find_scheduled_ride_by_id(ride_id)
        if not ride:
            raise ScheduledRideNotFound("Réservation introuvable.")
        uid = request.user.id
        is_owner = str(ride.get("passenger_id")) == uid or str(ride.get("driver_id")) == uid
        is_offered = False
        if not is_owner and request.user.role == "driver":
            is_offered = any(str(o["driver_id"]) == uid for o in list_offers_for_scheduled_ride(ride_id))
        if not (is_owner or is_offered):
            raise PermissionDenied("Accès refusé à cette réservation.")
        viewer_role = request.user.role if is_owner else "driver_offer"
        return Response(serialize_scheduled_ride(ride, viewer_role=viewer_role))


class ScheduledRideCancelView(APIView):
    """POST /api/v1/scheduled-rides/{id}/cancel"""
    permission_classes = [IsPassengerOrDriver]

    def post(self, request, ride_id):
        reason = request.data.get("reason", "")
        updated = cancel_scheduled_ride(ride_id, request.user.id, request.user.role, reason=reason)
        return Response(serialize_scheduled_ride(updated, viewer_role=request.user.role))


class ScheduledRideCompleteView(APIView):
    """POST /api/v1/scheduled-rides/{id}/complete"""
    permission_classes = [IsDriver]

    def post(self, request, ride_id):
        updated = complete_scheduled_ride(ride_id, request.user.id)
        return Response(serialize_scheduled_ride(updated, viewer_role="driver"))


class DriverScheduledRequestsView(APIView):
    """GET /api/v1/scheduled-rides/driver/requests"""
    permission_classes = [IsDriver]

    def get(self, request):
        run_cycle_if_due()
        now = _now()
        offers = list_pending_offers_for_driver(request.user.id, now=now)
        driver_rides = list_scheduled_rides_for_driver(request.user.id)
        upcoming = [
            serialize_scheduled_ride(r, viewer_role="driver", now=now)
            for r in driver_rides
            if r.get("status") in ("confirmed", "assigned")
        ]
        history = [
            serialize_scheduled_ride(r, viewer_role="driver", now=now)
            for r in driver_rides
            if r.get("status") in ("completed", "cancelled", "expired")
        ]
        return Response({
            "offers": [serialize_scheduled_offer(o, now=now) for o in offers],
            "upcoming": upcoming,
            "history": history,
        })


class ScheduledOfferAcceptView(APIView):
    """POST /api/v1/scheduled-rides/offers/{id}/accept"""
    permission_classes = [IsDriver]

    def post(self, request, offer_id):
        def _accept():
            ride = accept_scheduled_offer(offer_id, request.user.id)
            return serialize_scheduled_ride(ride, viewer_role="driver"), 200

        body, status = run_idempotent(request.user.id, request.data.get("command_id"), "scheduled_offer.accept", _accept)
        return Response(body, status=status)


class ScheduledOfferRefuseView(APIView):
    """POST /api/v1/scheduled-rides/offers/{id}/refuse"""
    permission_classes = [IsDriver]

    def post(self, request, offer_id):
        reason = request.data.get("reason", "")

        def _refuse():
            res = refuse_scheduled_offer(offer_id, request.user.id, reason=reason)
            return res, 200

        body, status = run_idempotent(request.user.id, request.data.get("command_id"), "scheduled_offer.refuse", _refuse)
        return Response(body, status=status)
