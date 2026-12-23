"""Routage principal du backend Django Koursa (back-office web et API REST v1)."""
from django.http import JsonResponse
from django.shortcuts import redirect
from django.urls import include, path
from config.url_helpers import api_include

urlpatterns = [
    path("health", lambda request: JsonResponse({"status": "ok"})),
    path("", lambda request: redirect("backoffice:dashboard", permanent=False)),
    path("admin/", lambda request: redirect("backoffice:dashboard", permanent=False)),
    path("backoffice/", include("backoffice.urls")),
    path("api/v1/", include([
        api_include("auth", "apps.accounts.urls_auth"),
        api_include("", "apps.accounts.urls_me"),
        api_include("service", "apps.service.urls"),
        api_include("geo", "apps.geo.urls"),
        api_include("rides", "apps.rides.urls_rides"),
        api_include("scheduled-rides", "apps.rides.urls_scheduled"),
        api_include("offers", "apps.rides.urls_offers"),
        api_include("commands", "apps.rides.urls_commands"),
        api_include("driver", "apps.drivers.urls"),
        api_include("reports", "apps.reports.urls"),
        api_include("admin", "apps.admin_api.urls"),
    ])),
]
