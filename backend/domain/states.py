"""Machines d'états et transitions autorisées pour les courses, offres et chauffeurs."""
from domain.invariants import (
    RIDE_STATUS_RECHERCHE, RIDE_STATUS_ATTRIBUEE, RIDE_STATUS_SUR_PLACE,
    RIDE_STATUS_EN_COURS, RIDE_STATUS_TERMINEE, RIDE_STATUS_EXPIREE,
    RIDE_STATUS_ANNULEE,
    DRIVER_STATUS_HORS_LIGNE, DRIVER_STATUS_DISPONIBLE,
    DRIVER_STATUS_SOLLICITE, DRIVER_STATUS_EN_COURSE,
    OFFER_STATUS_EN_ATTENTE, OFFER_STATUS_ACCEPTEE, OFFER_STATUS_REFUSEE,
    OFFER_STATUS_EXPIREE, OFFER_STATUS_RETIREE,
)

# Format : {état_source: {acteur: [états_cibles]}}
RIDE_TRANSITIONS = {
    RIDE_STATUS_RECHERCHE: {
        "system":    [RIDE_STATUS_ATTRIBUEE, RIDE_STATUS_EXPIREE],
        "passenger": [RIDE_STATUS_ANNULEE],
    },
    RIDE_STATUS_ATTRIBUEE: {
        "driver":    [RIDE_STATUS_SUR_PLACE, RIDE_STATUS_ANNULEE],
        "passenger": [RIDE_STATUS_ANNULEE],
        "system":    [RIDE_STATUS_RECHERCHE],
    },
    RIDE_STATUS_SUR_PLACE: {
        "driver":    [RIDE_STATUS_EN_COURS, RIDE_STATUS_ANNULEE],
        "passenger": [RIDE_STATUS_ANNULEE],
        "system":    [RIDE_STATUS_ANNULEE],
    },
    RIDE_STATUS_EN_COURS: {
        "driver":    [RIDE_STATUS_TERMINEE],
        "admin":     [RIDE_STATUS_TERMINEE],
    },
    RIDE_STATUS_TERMINEE:  {},
    RIDE_STATUS_EXPIREE:   {},
    RIDE_STATUS_ANNULEE:   {},
}

DRIVER_AVAILABILITY_TRANSITIONS = {
    DRIVER_STATUS_HORS_LIGNE: {
        "driver": [DRIVER_STATUS_DISPONIBLE],
    },
    DRIVER_STATUS_DISPONIBLE: {
        "driver":  [DRIVER_STATUS_HORS_LIGNE],
        "system":  [DRIVER_STATUS_SOLLICITE, DRIVER_STATUS_HORS_LIGNE],
    },
    DRIVER_STATUS_SOLLICITE: {
        "driver":  [DRIVER_STATUS_HORS_LIGNE],
        "system":  [DRIVER_STATUS_DISPONIBLE, DRIVER_STATUS_EN_COURSE, DRIVER_STATUS_HORS_LIGNE],
    },
    DRIVER_STATUS_EN_COURSE: {
        "system":  [DRIVER_STATUS_DISPONIBLE, DRIVER_STATUS_HORS_LIGNE],
    },
}

OFFER_TRANSITIONS = {
    OFFER_STATUS_EN_ATTENTE: {
        "driver": [OFFER_STATUS_ACCEPTEE, OFFER_STATUS_REFUSEE],
        "system": [OFFER_STATUS_EXPIREE],
        "admin":  [OFFER_STATUS_RETIREE],
    },
    OFFER_STATUS_ACCEPTEE:  {},
    OFFER_STATUS_REFUSEE:   {},
    OFFER_STATUS_EXPIREE:   {},
    OFFER_STATUS_RETIREE:   {},
}


def is_ride_transition_allowed(from_status: str, to_status: str, actor: str) -> bool:
    """Vérifie qu'une transition de course est autorisée pour l'acteur donné."""
    return to_status in RIDE_TRANSITIONS.get(from_status, {}).get(actor, [])


def is_driver_availability_transition_allowed(from_status: str, to_status: str, actor: str) -> bool:
    """Vérifie qu'une transition de disponibilité chauffeur est autorisée pour l'acteur donné."""
    return to_status in DRIVER_AVAILABILITY_TRANSITIONS.get(from_status, {}).get(actor, [])


def is_offer_transition_allowed(from_status: str, to_status: str, actor: str) -> bool:
    """Vérifie qu'une transition d'offre est autorisée pour l'acteur donné."""
    return to_status in OFFER_TRANSITIONS.get(from_status, {}).get(actor, [])
