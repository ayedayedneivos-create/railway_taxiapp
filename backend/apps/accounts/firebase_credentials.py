"""
Chargement sécurisé du compte de service Firebase Admin SDK.

Priorité des sources :
1. `settings.FIREBASE_CREDENTIALS_JSON` (JSON brut ou JSON encodé en Base64 — recommandé sur Railway).
2. `settings.FIREBASE_CREDENTIALS_PATH` (chemin d'un fichier JSON local ou monté sur volume).

Sécurité :
- Aucun secret, aucune clé privée et aucun contenu JSON brut ne sont jamais journalisés.
- Aucun fallback fictif : si aucune source valide n'est configurée, retourne `None`.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
from django.conf import settings


def _parse_service_account_json(raw: str) -> dict:
    """Parse une chaîne JSON brute ou Base64 contenant un compte de service Firebase."""
    text = (raw or "").strip()
    if not text:
        raise ValueError("FIREBASE_CREDENTIALS_JSON vide.")

    # Si l'interface Railway ou un shell a entouré la chaîne de guillemets simples/doubles externes.
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"') and not text.startswith('{"'):
        text = text[1:-1].strip()

    parsed = None
    if text.startswith("{"):
        parsed = json.loads(text)
    else:
        try:
            decoded = base64.b64decode(text, validate=True).decode("utf-8").strip()
            parsed = json.loads(decoded)
        except Exception as exc:
            raise ValueError("FIREBASE_CREDENTIALS_JSON invalide (JSON ou Base64 attendu).") from exc

    return _validate_service_account_dict(parsed)


def _validate_service_account_dict(info: object) -> dict:
    """Vérifie la structure minimale d'un véritable compte de service Firebase Admin."""
    if not isinstance(info, dict):
        raise ValueError("Compte de service Firebase invalide (objet JSON attendu).")

    if str(info.get("type") or "").strip() != "service_account":
        raise ValueError("Compte de service Firebase invalide (type='service_account' requis).")

    project_id = str(info.get("project_id") or "").strip()
    client_email = str(info.get("client_email") or "").strip()
    private_key = str(info.get("private_key") or "")

    if not project_id or not client_email or not private_key.strip():
        raise ValueError("Champs requis manquants dans le compte de service Firebase (project_id, client_email, private_key).")

    # Certains panneaux de variables (dont Railway) échappent parfois les retours ligne en '\\n'.
    if "\\n" in private_key and "\n" not in private_key:
        private_key = private_key.replace("\\n", "\n")

    normalized = dict(info)
    normalized["project_id"] = project_id
    normalized["client_email"] = client_email
    normalized["private_key"] = private_key
    return normalized


def has_firebase_credentials() -> bool:
    """Indique si une source de credentials Firebase (JSON env ou fichier existant) est présente."""
    raw_json = str(getattr(settings, "FIREBASE_CREDENTIALS_JSON", "") or "").strip()
    if raw_json:
        return True
    cred_path = str(getattr(settings, "FIREBASE_CREDENTIALS_PATH", "") or "").strip()
    return bool(cred_path and os.path.isfile(cred_path))


def firebase_credentials_cache_key() -> tuple[str, str] | None:
    """Clé de cache non sensible (empreinte SHA-256 ou chemin+mtime) pour détecter un changement."""
    raw_json = str(getattr(settings, "FIREBASE_CREDENTIALS_JSON", "") or "").strip()
    if raw_json:
        digest = hashlib.sha256(raw_json.encode("utf-8")).hexdigest()
        return ("json", digest)
    cred_path = str(getattr(settings, "FIREBASE_CREDENTIALS_PATH", "") or "").strip()
    if cred_path and os.path.isfile(cred_path):
        return ("path", f"{cred_path}:{os.path.getmtime(cred_path)}")
    return None


def load_firebase_service_account_info() -> dict | None:
    """
    Charge et valide le dictionnaire de compte de service Firebase Admin.
    Retourne `None` si aucune source n'est configurée ; lève `ValueError` si la source est malformée.
    """
    raw_json = str(getattr(settings, "FIREBASE_CREDENTIALS_JSON", "") or "").strip()
    if raw_json:
        return _parse_service_account_json(raw_json)

    cred_path = str(getattr(settings, "FIREBASE_CREDENTIALS_PATH", "") or "").strip()
    if not cred_path or not os.path.isfile(cred_path):
        return None

    with open(cred_path, "r", encoding="utf-8") as fh:
        info = json.load(fh)
    return _validate_service_account_dict(info)
