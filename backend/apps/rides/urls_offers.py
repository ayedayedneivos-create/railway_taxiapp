"""Routes des offres temporaires chauffeur (/api/v1/offers/*)."""
from config.url_helpers import api_path
from apps.rides.views_offers import OffersActiveView, OfferAcceptView, OfferRefuseView

urlpatterns = [
    api_path("active", OffersActiveView.as_view()),
    api_path("<str:offer_id>/accept", OfferAcceptView.as_view()),
    api_path("<str:offer_id>/refuse", OfferRefuseView.as_view()),
]
