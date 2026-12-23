"""Authentification DRF par jeton de session Bearer stocké dans MongoDB."""
import logging
from rest_framework.authentication import BaseAuthentication
from rest_framework.exceptions import AuthenticationFailed
from persistence.repositories.accounts_repo import find_session_by_token, find_user_by_id

logger = logging.getLogger(__name__)


class MongoSessionAuthentication(BaseAuthentication):
    """Authentifie l'utilisateur via un token Bearer stocké dans MongoDB."""

    def authenticate(self, request):
        auth_header = request.headers.get("Authorization", "")
        if not auth_header.startswith("Bearer "):
            return None  # DRF essaiera les autres classes d'auth

        raw_token = auth_header[len("Bearer "):]
        session = find_session_by_token(raw_token)
        if not session:
            raise AuthenticationFailed("Session invalide ou expirée.")

        user_doc = find_user_by_id(str(session["user_id"]))
        if not user_doc:
            raise AuthenticationFailed("Utilisateur introuvable.")

        if user_doc.get("status") in ("suspended", "deleted"):
            raise AuthenticationFailed(f"Compte {user_doc['status']}.")

        from apps.accounts.staging_auth import is_staging_demo_account, is_staging_env
        if is_staging_demo_account(user_doc) and not is_staging_env():
            raise AuthenticationFailed("Compte de démonstration staging non autorisé sur cet environnement.")

        # Attacher le document user et la session à la request
        user_obj = _MongoUser(user_doc, raw_token)
        return (user_obj, session)

    def authenticate_header(self, request):
        return "Bearer"


class _MongoUser:
    """Objet utilisateur minimal compatible DRF (pas de Django ORM)."""

    def __init__(self, doc: dict, raw_token: str):
        self._doc = doc
        self._token = raw_token
        self.is_authenticated = True

    @property
    def id(self) -> str:
        return str(self._doc["_id"])

    @property
    def role(self) -> str:
        return self._doc.get("role", "")

    @property
    def status(self) -> str:
        return self._doc.get("status", "")

    @property
    def raw_token(self) -> str:
        return self._token

    def __str__(self):
        return f"{self.role}:{self.id}"
