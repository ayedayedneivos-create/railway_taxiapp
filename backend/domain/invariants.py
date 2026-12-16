"""Invariants métier, constantes actives et identité de marque de la plateforme Koursa."""
from domain.enums import (
    DriverAvailability,
    OfferStatus,
    RideStatus,
    ScheduledOfferStatus,
    ScheduledRideStatus,
)

# ── Marque officielle ─────────────────────────────────────────────────────────
BRAND_NAME = "Koursa"
BRAND_DISPLAY_NAME = "Koursa — Monastir"

# ── États (alias rétrocompatibles adossés aux énumérations canoniques) ────────
RIDE_STATUS_RECHERCHE = RideStatus.RECHERCHE.value
RIDE_STATUS_ATTRIBUEE = RideStatus.ATTRIBUEE.value
RIDE_STATUS_SUR_PLACE = RideStatus.SUR_PLACE.value
RIDE_STATUS_EN_COURS = RideStatus.EN_COURS.value
RIDE_STATUS_TERMINEE = RideStatus.TERMINEE.value
RIDE_STATUS_EXPIREE = RideStatus.EXPIREE.value
RIDE_STATUS_ANNULEE = RideStatus.ANNULEE.value

RIDE_ACTIVE_STATUSES = [
    RIDE_STATUS_RECHERCHE,
    RIDE_STATUS_ATTRIBUEE,
    RIDE_STATUS_SUR_PLACE,
    RIDE_STATUS_EN_COURS,
]
RIDE_TERMINAL_STATUSES = [
    RIDE_STATUS_TERMINEE,
    RIDE_STATUS_EXPIREE,
    RIDE_STATUS_ANNULEE,
]
PASSENGER_LOCATION_STATUSES = [
    RIDE_STATUS_ATTRIBUEE,
    RIDE_STATUS_SUR_PLACE,
]

# Disponibilité chauffeur (DEC-003)
DRIVER_STATUS_HORS_LIGNE = DriverAvailability.HORS_LIGNE.value
DRIVER_STATUS_DISPONIBLE = DriverAvailability.DISPONIBLE.value
DRIVER_STATUS_SOLLICITE = DriverAvailability.SOLLICITE.value
DRIVER_STATUS_EN_COURSE = DriverAvailability.EN_COURSE.value

# Offre immédiate
OFFER_STATUS_EN_ATTENTE = OfferStatus.EN_ATTENTE.value
OFFER_STATUS_ACCEPTEE = OfferStatus.ACCEPTEE.value
OFFER_STATUS_REFUSEE = OfferStatus.REFUSEE.value
OFFER_STATUS_EXPIREE = OfferStatus.EXPIREE.value
OFFER_STATUS_RETIREE = OfferStatus.RETIREE.value  # DEC-004 : retrait par l'administration

# ── Délais et limites d'attribution (secondes / mètres) ───────────────────────
OFFER_DURATION_SECONDS = 15            # durée d'une offre (F-020)
RIDE_SEARCH_DURATION_SECONDS = 90      # délai global de recherche (F-022)
SELECTION_INTERVAL_SECONDS = 5         # cadence du worker de répartition
MAX_OFFERS_PER_SEARCH = 5              # 5e offre reste valable jusqu'à résolution/échéance
MAX_DRIVER_RADIUS_METERS = 3000        # rayon géospatial (F-019)

# ── GPS et fraîcheur ──────────────────────────────────────────────────────────
GPS_MAX_AGE_SECONDS = 45               # position capturée < 45 s (F-012)
GPS_MIN_PRECISION_METERS = 100         # précision <= 100 m (F-012)
GPS_OFFLINE_AFTER_SILENCE_MINUTES = 5  # hors ligne après 5 min sans signal (F-013)
MAX_CONSECUTIVE_EXPIRATIONS = 3        # 3 expirations consécutives -> HORS_LIGNE (DEC-003)

# ── Géographie (WGS84 [longitude, latitude]) ──────────────────────────────────
MIN_DEPARTURE_DESTINATION_DISTANCE_METERS = 300  # F-014 / F-015

# ── Montants (DEC-002 / DEC-006 — millimes entiers) ───────────────────────────
MIN_AMOUNT_MILLIMES = 900       # 0,900 DT
MAX_AMOUNT_MILLIMES = 100_000   # 100,000 DT

# ── Service (DEC-005 : ouvert 24h/24, 7j/7) ───────────────────────────────────
SERVICE_START_HOUR = 0
SERVICE_END_HOUR = 24
SERVICE_HOURS_DISPLAY = "24h/24, 7j/7"

# ── Note passager et signalement (F-033 / F-035) ──────────────────────────────
RATING_MIN = 1
RATING_MAX = 5
RATING_COMMENT_MAX_CHARS = 200
RATING_EDIT_WINDOW_HOURS = 24
REPORT_CONTENT_MAX_CHARS = 500

# ── Conservation des données techniques (F-051) ───────────────────────────────
LOCATION_TRACE_RETENTION_DAYS = 30
OUTBOX_RETENTION_DAYS = 7
SESSION_TTL_DAYS = 90

# ── Réservations programmées (« Planifier un taxi ») ──────────────────────────
SCHEDULED_STATUS_PENDING = ScheduledRideStatus.PENDING.value
SCHEDULED_STATUS_CONFIRMED = ScheduledRideStatus.CONFIRMED.value
SCHEDULED_STATUS_ASSIGNED = ScheduledRideStatus.ASSIGNED.value
SCHEDULED_STATUS_COMPLETED = ScheduledRideStatus.COMPLETED.value
SCHEDULED_STATUS_CANCELLED = ScheduledRideStatus.CANCELLED.value
SCHEDULED_STATUS_EXPIRED = ScheduledRideStatus.EXPIRED.value

SCHEDULED_ACTIVE_STATUSES = [
    SCHEDULED_STATUS_PENDING,
    SCHEDULED_STATUS_CONFIRMED,
    SCHEDULED_STATUS_ASSIGNED,
]
SCHEDULED_CONFIRMED_STATUSES = [
    SCHEDULED_STATUS_CONFIRMED,
    SCHEDULED_STATUS_ASSIGNED,
]
SCHEDULED_TERMINAL_STATUSES = [
    SCHEDULED_STATUS_COMPLETED,
    SCHEDULED_STATUS_CANCELLED,
    SCHEDULED_STATUS_EXPIRED,
]

SCHEDULED_OFFER_PENDING = ScheduledOfferStatus.PENDING.value
SCHEDULED_OFFER_ACCEPTED = ScheduledOfferStatus.ACCEPTED.value
SCHEDULED_OFFER_REJECTED = ScheduledOfferStatus.REJECTED.value
SCHEDULED_OFFER_WITHDRAWN = ScheduledOfferStatus.WITHDRAWN.value
SCHEDULED_OFFER_EXPIRED = ScheduledOfferStatus.EXPIRED.value

SCHEDULED_MIN_LEAD_MINUTES = 30
SCHEDULED_MAX_ADVANCE_DAYS = 30
SCHEDULED_CONFLICT_WINDOW_MINUTES = 60
SCHEDULED_DUPLICATE_WINDOW_MINUTES = 15
SCHEDULED_OFFER_TTL_MINUTES = 15
SCHEDULED_WAVE_SIZE = 5
SCHEDULED_MAX_WAVES = 2
SCHEDULED_REMINDER_MINUTES = 30
SCHEDULED_MAX_PASSENGERS = 4
SCHEDULED_MAX_NOTES_CHARS = 300
