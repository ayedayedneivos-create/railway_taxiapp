"""Connexion PyMongo et gestion des transactions MongoDB pour Koursa."""
import logging
from urllib.parse import urlsplit
from pymongo import MongoClient
from django.conf import settings

logger = logging.getLogger(__name__)

_client = None
_db = None


def _safe_mongo_target(uri: str) -> str:
    """Retourne la cible MongoDB sans identifiants ni paramètres sensibles."""
    try:
        parts = urlsplit(uri)
        host = parts.hostname or "localhost"
        port = f":{parts.port}" if parts.port else ""
        scheme = parts.scheme or "mongodb"
        return f"{scheme}://{host}{port}/{settings.MONGO_DB}"
    except Exception as exc:
        logger.debug("Impossible d'analyser l'URI MongoDB : %s", type(exc).__name__)
        return f"mongodb://<masked>/{settings.MONGO_DB}"


def get_client():
    global _client
    if _client is None:
        try:
            client = MongoClient(settings.MONGO_URI, serverSelectionTimeoutMS=1500)
            client.admin.command("ping")
            _client = client
            logger.info("Connexion MongoDB établie : %s", _safe_mongo_target(settings.MONGO_URI))
        except Exception as exc:
            if getattr(settings, "ALLOW_MONGOMOCK_FALLBACK", False):
                import mongomock
                logger.warning(
                    "Serveur MongoDB non accessible (%s). Mode fallback mongomock explicite actif.",
                    type(exc).__name__,
                )
                _client = mongomock.MongoClient()
            else:
                raise
    return _client


def get_db():
    global _db
    if _db is None:
        _db = get_client()[settings.MONGO_DB]
    return _db


def check_replica_set(client=None) -> bool:
    try:
        cli = client if client is not None else get_client()
        info = cli.admin.command("replSetGetStatus")
        return info.get("ok") == 1.0
    except Exception as exc:
        logger.debug("Vérification replica set indisponible : %s", type(exc).__name__)
        return False


def _client_supports_transactions(client) -> bool:
    if client is None or not hasattr(client, "start_session"):
        return False
    mod = getattr(type(client), "__module__", "")
    if mod.startswith("mongomock"):
        return False
    return check_replica_set(client)


def run_in_transaction(fn, db=None):
    """
    Exécute `fn(db, session)` dans une transaction PyMongo sur replica set réel.
    Sous mongomock ou serveur autonome sans replica set, exécute directement `fn(db, None)`.
    """
    database = db if db is not None else get_db()
    client = getattr(database, "client", None)
    if _client_supports_transactions(client):
        with client.start_session() as session:
            return session.with_transaction(lambda s: fn(database, s))
    return fn(database, None)
