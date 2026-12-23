"""Classes de permissions DRF par rôle (passager, chauffeur, chauffeur approuvé)."""
from rest_framework.permissions import BasePermission as DRFBasePermission


class IsAuthenticated(DRFBasePermission):
    """L'utilisateur doit avoir une session MongoDB valide."""
    def has_permission(self, request, view):
        return bool(request.user and getattr(request.user, "is_authenticated", False))


class IsPassenger(IsAuthenticated):
    """L'utilisateur doit être un passager."""
    def has_permission(self, request, view):
        return super().has_permission(request, view) and request.user.role == "passenger"


class IsDriver(IsAuthenticated):
    """L'utilisateur doit être un chauffeur."""
    def has_permission(self, request, view):
        return super().has_permission(request, view) and request.user.role == "driver"


class IsPassengerOrDriver(IsAuthenticated):
    def has_permission(self, request, view):
        return super().has_permission(request, view) and request.user.role in ("passenger", "driver")


class IsApprovedDriver(IsDriver):
    """
    Chauffeur DONT LE DOSSIER EST VALIDÉ (contrôle côté BACKEND, indépendant de l'application mobile).
    Un chauffeur en attente, refusé ou à compléter ne peut ni se mettre disponible, ni envoyer sa position de service,
    ni recevoir / accepter des offres de course. Les comptes de test existants (sans champ de statut) restent approuvés.
    """
    def has_permission(self, request, view):
        if not super().has_permission(request, view):
            return False
        from persistence.repositories.accounts_repo import find_driver_profile
        from domain.driver_application import is_approved, effective_status
        from domain.exceptions import DriverNotApproved
        from apps.accounts.staging_auth import is_staging_demo_driver_active
        profile = find_driver_profile(request.user.id)
        user_doc = getattr(request.user, "_doc", None)
        if profile is not None and not is_approved(profile) and not is_staging_demo_driver_active(profile, user_doc):
            raise DriverNotApproved(
                "Votre dossier chauffeur n'est pas encore validé : fonctionnalité réservée aux chauffeurs approuvés.",
                {"application_status": effective_status(profile)},
            )
        return True
