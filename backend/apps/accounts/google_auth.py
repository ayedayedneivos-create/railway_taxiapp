"""
Vérification SERVEUR des jetons d'identité Google (Sign-In). Le mobile n'est jamais cru sur parole :
signature, émetteur, expiration, audience (nos ID client OAuth) et e-mail vérifié sont contrôlés ici.

Configuration : GOOGLE_OAUTH_CLIENT_IDS (ID client OAuth « Web », public — aucun secret). Voir config/settings.py.
"""
import logging
from django.conf import settings
from domain.exceptions import GoogleAuthNotConfigured, GoogleTokenInvalid

logger = logging.getLogger(__name__)
VALID_ISSUERS = ("accounts.google.com", "https://accounts.google.com")


def _verify_signature(id_token: str) -> dict:
    """Signature + expiration via google-auth (certificats publics de Google). Isolé pour être simulé dans les tests."""
    from google.auth.transport import requests as g_requests
    from google.oauth2 import id_token as g_id_token
    return g_id_token.verify_oauth2_token(id_token, g_requests.Request(), audience=None)


def verify_google_id_token(id_token: str) -> dict:
    """Renvoie {sub, email, name, given_name, family_name, picture} d'un jeton valide ; sinon lève GoogleTokenInvalid."""
    allowed = settings.GOOGLE_OAUTH_CLIENT_IDS
    if not allowed:
        raise GoogleAuthNotConfigured("Connexion Google non configurée sur le serveur (GOOGLE_OAUTH_CLIENT_IDS).")
    if not isinstance(id_token, str) or not (20 <= len(id_token) <= 4096):
        raise GoogleTokenInvalid("Jeton Google manquant ou invalide.")
    try:
        claims = _verify_signature(id_token)
    except Exception:
        # Le détail (signature, expiration…) n'est pas renvoyé au client ; jamais le jeton dans les journaux.
        logger.warning("google_auth: jeton refusé (signature ou expiration)")
        raise GoogleTokenInvalid("Jeton Google invalide ou expiré.")
    if claims.get("iss") not in VALID_ISSUERS:
        raise GoogleTokenInvalid("Émetteur du jeton Google invalide.")
    aud = claims.get("aud")
    auds = aud if isinstance(aud, (list, tuple)) else [aud]
    if not any(a in allowed for a in auds):
        logger.warning("google_auth: audience inattendue")
        raise GoogleTokenInvalid("Jeton Google destiné à une autre application.")
    if not claims.get("sub"):
        raise GoogleTokenInvalid("Jeton Google sans identifiant.")
    email = (claims.get("email") or "").strip()
    if not email or claims.get("email_verified") not in (True, "true", "True"):
        raise GoogleTokenInvalid("L'adresse e-mail du compte Google n'est pas vérifiée.")
    return {
        "sub": str(claims["sub"]),
        "email": email,
        "name": claims.get("name") or "",
        "given_name": claims.get("given_name") or "",
        "family_name": claims.get("family_name") or "",
        "picture": claims.get("picture") or None,
    }
