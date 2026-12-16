"""ASGI — TaxiM (Channels WebSocket)"""
import os
from django.core.asgi import get_asgi_application
from channels.routing import ProtocolTypeRouter
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

django_asgi_app = get_asgi_application()

application = ProtocolTypeRouter({
    "http": django_asgi_app,
    # Routage WebSocket à câbler ultérieurement (voir DEC-PROP-NV-003)
    # "websocket": AuthMiddlewareStack(URLRouter(ws_urlpatterns)),
})
