"""Registre des connecteurs indépendants du Maps Engine."""
from apps.geo.engine.providers.base import Provider
from apps.geo.engine.providers.google import GoogleProvider
from apps.geo.engine.providers.internal import InternalProvider
from apps.geo.engine.providers.osm import OsmProvider
from apps.geo.engine.providers.overture import OvertureProvider
from apps.geo.engine.providers.tomtom import TomTomProvider

ALL_PROVIDERS = (InternalProvider, OvertureProvider, GoogleProvider, TomTomProvider, OsmProvider)


def get_providers() -> list:
    return [cls() for cls in ALL_PROVIDERS]


__all__ = ["Provider", "InternalProvider", "OvertureProvider", "GoogleProvider", "TomTomProvider", "OsmProvider", "ALL_PROVIDERS", "get_providers"]
