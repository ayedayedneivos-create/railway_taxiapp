"""Sérialiseurs de comptes utilisateurs et profils chauffeurs pour l'API Koursa."""


def serialize_user(doc: dict) -> dict:
    if not doc:
        return {}
    return {
        "id": str(doc["_id"]),
        "phone": doc.get("phone"),
        "role": doc.get("role"),
        "first_name": doc.get("first_name"),
        "status": doc.get("status"),
        "email": doc.get("email"),
        "last_name": doc.get("last_name"),
        # Nom complet affiché par l'application (profil, tableau de bord chauffeur).
        "display_name": " ".join(p for p in (doc.get("first_name"), doc.get("last_name")) if p).strip() or None,
        "picture_url": doc.get("picture_url"),
        "auth_provider": doc.get("auth_provider", "phone"),
        "is_staging_test": bool(doc.get("is_staging_test", False)),
        "is_staging_demo": bool(doc.get("is_staging_demo", False)),
        "created_at": _iso(doc.get("created_at")),
        "deletion_requested_at": _iso(doc.get("deletion_requested_at")),
        **_driver_application(doc),
    }


def _driver_application(doc: dict) -> dict:
    """Statut du dossier chauffeur (le mobile s'en sert pour orienter l'écran ; le BACKEND reste l'autorité)."""
    if doc.get("role") != "driver":
        return {}
    from persistence.repositories.accounts_repo import find_driver_profile
    from domain.driver_application import effective_status, STATUS_MESSAGES
    from apps.accounts.staging_auth import is_staging_demo_driver_active
    profile = find_driver_profile(str(doc["_id"]))
    status = effective_status(profile)
    return {
        "application_status": status,
        "application_message": STATUS_MESSAGES.get(status),
        "application_reason": (profile or {}).get("application_reason") or "",
        "staging_demo_access": is_staging_demo_driver_active(profile, doc),
    }


def serialize_driver_profile(doc: dict) -> dict:
    if not doc:
        return {}
    loc = doc.get("last_location")
    v = doc.get("vehicle") or {}
    return {
        "enabled": doc.get("enabled", False),
        "availability": doc.get("availability"),
        "dossier_status": doc.get("dossier_status", "VALIDE" if doc.get("enabled") else "EN_ATTENTE"),
        "rejection_reason": doc.get("rejection_reason", ""),
        "cin": doc.get("cin", "08123456"),
        "permis_number": doc.get("permis_number", "TN-98765432"),
        "permis_expiry": _iso(doc.get("permis_expiry")),
        "permis_recto": doc.get("permis_recto", "permis_recto_verified.jpg"),
        "permis_verso": doc.get("permis_verso", "permis_verso_verified.jpg"),
        "taxi_license": doc.get("taxi_license", "TX-MN-1042"),
        "taxi_license_expiry": _iso(doc.get("taxi_license_expiry")),
        "taxi_card_photo": doc.get("taxi_card_photo", "carte_professionnelle.jpg"),
        "vehicle": {
            "model": v.get("model") or doc.get("vehicle_model", "Peugeot 301 Jaune"),
            "plate": v.get("plate") or doc.get("vehicle_plate", "123 TUN 4567"),
            "year": v.get("year") or doc.get("vehicle_year", "2021"),
            "photo": v.get("photo") or doc.get("vehicle_photo", "taxi_vehicule.jpg"),
        },
        "docs_expiry": _iso(doc.get("docs_expiry")),
        "consecutive_expirations": doc.get("consecutive_expirations", 0),
        "last_location": {
            "coordinates": loc["coordinates"],  # [lon, lat]
            "captured_at": _iso(loc.get("captured_at")),
            "precision_m": loc.get("precision_m"),
        } if loc else None,
    }


def _iso(dt) -> str | None:
    if dt is None:
        return None
    if hasattr(dt, "isoformat"):
        return dt.isoformat() + ("Z" if not dt.tzinfo else "")
    return str(dt)
