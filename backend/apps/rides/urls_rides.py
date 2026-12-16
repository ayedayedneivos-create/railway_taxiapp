"""Routes des courses immédiates (/api/v1/rides/*)."""
from config.url_helpers import api_path
from apps.rides.views_rides import (
    RideListCreateView, RideActiveView, RideDetailView,
    RideCancelView, RideRatingView,
    RideArriveView, RideStartView, RideFinishView, RideNoShowView,
    RidePassengerLocationView,
)

urlpatterns = [
    api_path("", RideListCreateView.as_view()),
    api_path("active", RideActiveView.as_view()),
    api_path("<str:ride_id>", RideDetailView.as_view()),
    api_path("<str:ride_id>/cancel", RideCancelView.as_view()),
    api_path("<str:ride_id>/rating", RideRatingView.as_view()),
    api_path("<str:ride_id>/passenger-location", RidePassengerLocationView.as_view()),
    api_path("<str:ride_id>/arrive", RideArriveView.as_view()),
    api_path("<str:ride_id>/start", RideStartView.as_view()),
    api_path("<str:ride_id>/finish", RideFinishView.as_view()),
    api_path("<str:ride_id>/no-show", RideNoShowView.as_view()),
]
