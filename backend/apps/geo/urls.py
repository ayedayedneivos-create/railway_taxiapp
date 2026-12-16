"""Routes géographiques et moteur de recherche de lieux (/api/v1/geo/*)."""
from config.url_helpers import api_path
from apps.geo import views

urlpatterns = [
    api_path("reverse", views.ReverseGeocodeView.as_view()),
    api_path("locate", views.LocateView.as_view()),
    api_path("places/autocomplete", views.AutocompleteView.as_view()),
    api_path("places/nearby", views.NearbyView.as_view()),
    api_path("places/nearby-destinations", views.NearbyDestinationsView.as_view()),
    api_path("places/<str:place_id>", views.PlaceDetailsView.as_view()),
    api_path("route", views.RouteView.as_view()),
    api_path("engine/status", views.MapsEngineStatusView.as_view()),
    api_path("engine/places/<str:place_id>/status", views.MapsEnginePlaceReviewView.as_view()),
]
