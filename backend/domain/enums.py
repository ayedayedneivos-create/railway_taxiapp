"""Énumérations canoniques du domaine Koursa (rôles, statuts de comptes, dossiers et courses)."""
from enum import StrEnum


class UserRole(StrEnum):
    """Rôles métier exposés sur l'API mobile."""
    PASSENGER = "passenger"
    DRIVER = "driver"


class UserAccountStatus(StrEnum):
    """Statut canonique stocké dans la collection `users.status`."""
    ACTIVE = "active"
    SUSPENDED = "suspended"
    DELETED = "deleted"


class DriverComplianceStatus(StrEnum):
    """Statut administratif affiché dans le back-office (`driver_compliance.account`)."""
    ACTIF = "ACTIF"
    SUSPENDU = "SUSPENDU"
    DESACTIVE = "DESACTIVE"


class DriverApplicationStatus(StrEnum):
    """Statut canonique du dossier d'inscription chauffeur (`driver_profiles.application_status`)."""
    DRAFT = "DRAFT"
    PENDING_REVIEW = "PENDING_REVIEW"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    MORE_INFORMATION_REQUIRED = "MORE_INFORMATION_REQUIRED"
    SUSPENDED = "SUSPENDED"


class ComplianceApplicationStatus(StrEnum):
    """Statut résumé d'examen documentaire dans `driver_compliance.application`."""
    EN_EXAMEN = "EN_EXAMEN"
    APPROUVE = "APPROUVE"
    REFUSE = "REFUSE"


class RideStatus(StrEnum):
    """États d'une course immédiate (cycle métier validé)."""
    RECHERCHE = "RECHERCHE"
    ATTRIBUEE = "ATTRIBUEE"
    SUR_PLACE = "SUR_PLACE"
    EN_COURS = "EN_COURS"
    TERMINEE = "TERMINEE"
    EXPIREE = "EXPIREE"
    ANNULEE = "ANNULEE"


class OfferStatus(StrEnum):
    """États d'une offre temporaire envoyée à un chauffeur."""
    EN_ATTENTE = "EN_ATTENTE"
    ACCEPTEE = "ACCEPTEE"
    REFUSEE = "REFUSEE"
    EXPIREE = "EXPIREE"
    RETIREE = "RETIREE"


class DriverAvailability(StrEnum):
    """Disponibilité temps réel d'un chauffeur."""
    HORS_LIGNE = "HORS_LIGNE"
    DISPONIBLE = "DISPONIBLE"
    SOLLICITE = "SOLLICITE"
    EN_COURSE = "EN_COURSE"


class ScheduledRideStatus(StrEnum):
    """États d'une réservation programmée (« Planifier un taxi »)."""
    PENDING = "pending"
    CONFIRMED = "confirmed"
    ASSIGNED = "assigned"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    EXPIRED = "expired"


class ScheduledOfferStatus(StrEnum):
    """États d'une offre liée à une réservation programmée."""
    PENDING = "pending"
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    WITHDRAWN = "withdrawn"
    EXPIRED = "expired"


_ACTIVE_VALUES = frozenset({UserAccountStatus.ACTIVE.value, DriverComplianceStatus.ACTIF.value.lower()})
_BLOCKED_VALUES = frozenset({
    UserAccountStatus.SUSPENDED.value,
    UserAccountStatus.DELETED.value,
    DriverComplianceStatus.SUSPENDU.value.lower(),
    DriverComplianceStatus.DESACTIVE.value.lower(),
    "supprime",
})


def normalize_account_status(status: str | None) -> UserAccountStatus:
    """Convertit un statut de compte (ou libellé hérité) vers `UserAccountStatus`."""
    raw = (status or UserAccountStatus.ACTIVE.value).strip().lower()
    if raw in (UserAccountStatus.SUSPENDED.value, "suspendu", "desactive"):
        return UserAccountStatus.SUSPENDED
    if raw in (UserAccountStatus.DELETED.value, "supprime"):
        return UserAccountStatus.DELETED
    return UserAccountStatus.ACTIVE


def is_account_active(status: str | None) -> bool:
    """Retourne True uniquement si le compte est actif."""
    return (status or UserAccountStatus.ACTIVE.value).strip().lower() in _ACTIVE_VALUES


def is_account_blocked(status: str | None) -> bool:
    """Retourne True si le compte est suspendu, désactivé ou supprimé."""
    return (status or "").strip().lower() in _BLOCKED_VALUES


def account_status_to_compliance(status: str | None) -> DriverComplianceStatus:
    """Projette un statut de compte utilisateur vers le libellé back-office conformité."""
    norm = normalize_account_status(status)
    if norm == UserAccountStatus.SUSPENDED:
        return DriverComplianceStatus.SUSPENDU
    if norm == UserAccountStatus.DELETED:
        return DriverComplianceStatus.DESACTIVE
    return DriverComplianceStatus.ACTIF
