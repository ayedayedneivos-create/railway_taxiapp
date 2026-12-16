"""Routes des réservations programmées (/api/v1/scheduled-rides/*)."""
from config.url_helpers import api_path
from apps.rides.views_scheduled import (
    DriverScheduledRequestsView,
    ScheduledOfferAcceptView,
    ScheduledOfferRefuseView,
    ScheduledRideCancelView,
    ScheduledRideCompleteView,
    ScheduledRideDetailView,
    ScheduledRideListCreateView,
)

urlpatterns = [
    api_path("", ScheduledRideListCreateView.as_view()),
    api_path("driver/requests", DriverScheduledRequestsView.as_view()),
    api_path("offers/<str:offer_id>/accept", ScheduledOfferAcceptView.as_view()),
    api_path("offers/<str:offer_id>/refuse", ScheduledOfferRefuseView.as_view()),
    api_path("<str:ride_id>", ScheduledRideDetailView.as_view()),
    api_path("<str:ride_id>/cancel", ScheduledRideCancelView.as_view()),
    api_path("<str:ride_id>/complete", ScheduledRideCompleteView.as_view()),
]
