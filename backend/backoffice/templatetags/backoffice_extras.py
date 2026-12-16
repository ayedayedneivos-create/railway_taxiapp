"""Filtres d'affichage du back-office : transforment les codes techniques (PENDING_REVIEW, APPROUVE, TERMINEE…) en mots clairs
et en couleur de badge. Aucun effet sur les données : affichage uniquement."""
from django import template

register = template.Library()

# Libellés lisibles (clés en MAJUSCULES pour ignorer la casse des données).
LABELS = {
    # Dossier d'inscription du chauffeur
    "DRAFT": "Dossier non envoyé",
    "PENDING_REVIEW": "En attente de validation",
    "APPROVED": "Validé",
    "REJECTED": "Refusé",
    "MORE_INFORMATION_REQUIRED": "Compléments demandés",
    # Pièces justificatives / conformité
    "APPROUVE": "Approuvé",
    "REFUSE": "Refusé",
    "MANQUANT": "Manquant",
    "EN_EXAMEN": "À examiner",
    "EN_ATTENTE": "En attente",
    "INCOMPLET": "Incomplet",
    "EXPIRE": "Expiré",
    # Comptes
    "ACTIF": "Actif",
    "ACTIVE": "Actif",
    "SUSPENDU": "Suspendu",
    "SUSPENDED": "Suspendu",
    "DELETED": "Supprimé",
    # Courses
    "TERMINEE": "Terminée",
    "EN_COURS": "En cours",
    "ANNULEE": "Annulée",
    "EXPIREE": "Expirée",
    "RECHERCHE": "Recherche d'un chauffeur",
    "ATTRIBUEE": "Chauffeur attribué",
    "SUR_PLACE": "Chauffeur sur place",
    # Réservations programmées
    "PENDING": "En attente chauffeur",
    "CONFIRMED": "Confirmée (chauffeur)",
    "ASSIGNED": "Affectée (admin)",
    "COMPLETED": "Terminée",
    "CANCELLED": "Annulée",
    "EXPIRED": "Expirée",
}

# Couleur du badge : success (vert), warning (orange), danger (rouge), info (bleu), neutral (gris).
TONES = {
    "APPROVED": "success", "APPROUVE": "success", "ACTIF": "success", "ACTIVE": "success", "TERMINEE": "success",
    "OPÉRATIONNEL": "success", "RÉSOLU": "success", "RÉSOLUE": "success", "CLÔTURÉE": "success",
    "PENDING_REVIEW": "warning", "EN_EXAMEN": "warning", "EN_ATTENTE": "warning", "RECHERCHE": "warning", "ATTRIBUEE": "warning",
    "OUVERTE": "warning", "DÉGRADÉ": "warning", "INCONNU": "warning", "EN ATTENTE DE RÉPONSE": "warning",
    "MORE_INFORMATION_REQUIRED": "warning", "INCOMPLET": "warning", "NORMALE": "neutral", "FAIBLE": "neutral",
    "REJECTED": "danger", "REFUSE": "danger", "MANQUANT": "danger", "EXPIRE": "danger", "SUSPENDU": "danger", "SUSPENDED": "danger",
    "ANNULEE": "danger", "EXPIREE": "danger", "ÉLEVÉE": "danger", "URGENTE": "danger", "DELETED": "danger",
    "EN_COURS": "info", "EN COURS": "info", "SUR_PLACE": "info",
    "PENDING": "warning", "CONFIRMED": "success", "ASSIGNED": "info",
    "COMPLETED": "success", "CANCELLED": "danger", "EXPIRED": "neutral",
    "DRAFT": "neutral",
}

KINDS = {
    "dossier": "Dossier chauffeur",
    "inscription": "Nouvelle inscription",
    "document": "Document à renouveler",
    "incident": "Incident technique",
    "ticket": "Réclamation",
    "scheduled_ride_unassigned": "Réservation sans chauffeur",
    "scheduled_ride_driver_cancelled": "Annulation chauffeur (programmée)",
    "scheduled_ride_expired": "Réservation programmée expirée",
}

PROFILES = {"Complet": "Accès complet", "Support": "Support", "Exploitation": "Exploitation"}


def _key(value):
    return str(value).strip().upper() if value is not None else ""


@register.filter
def fr(value):
    """Code technique → libellé clair (inchangé s'il n'est pas connu)."""
    if value in (None, ""):
        return "—"
    return LABELS.get(_key(value), value)


@register.filter
def tone(value):
    """Code technique → couleur du badge."""
    return TONES.get(_key(value), "neutral")


@register.filter
def kind_fr(value):
    return KINDS.get(str(value), str(value or "Information"))


@register.filter
def profile_fr(value):
    return PROFILES.get(value, value or "")
