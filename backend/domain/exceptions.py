"""Hiérarchie d'exceptions métier Koursa mappées vers des codes HTTP explicites."""


class TaxiMException(Exception):
    """Base de toutes les exceptions métier TaxiM."""
    http_status = 500
    error_code = "INTERNAL_ERROR"

    def __init__(self, message: str = "", detail: dict = None):
        super().__init__(message)
        self.message = message
        self.detail = detail or {}


# ── Accès et auth ─────────────────────────────────────────────────────────────
class AuthenticationRequired(TaxiMException):
    http_status = 401
    error_code = "AUTHENTICATION_REQUIRED"

class PermissionDenied(TaxiMException):
    http_status = 403
    error_code = "PERMISSION_DENIED"

class AccountSuspended(TaxiMException):
    http_status = 403
    error_code = "ACCOUNT_SUSPENDED"

class AccountNotFound(TaxiMException):
    http_status = 404
    error_code = "ACCOUNT_NOT_FOUND"

class SessionExpired(TaxiMException):
    http_status = 401
    error_code = "SESSION_EXPIRED"

class FirebaseTokenInvalid(TaxiMException):
    http_status = 401
    error_code = "FIREBASE_TOKEN_INVALID"

class GoogleTokenInvalid(TaxiMException):
    http_status = 401
    error_code = "GOOGLE_TOKEN_INVALID"

class GoogleAuthNotConfigured(TaxiMException):
    http_status = 503
    error_code = "GOOGLE_AUTH_NOT_CONFIGURED"

class DriverNotApproved(TaxiMException):
    """Chauffeur dont le dossier n'est pas validé : aucune fonction réservée aux chauffeurs approuvés."""
    http_status = 403
    error_code = "DRIVER_NOT_APPROVED"

class DossierIncomplete(TaxiMException):
    http_status = 422
    error_code = "DOSSIER_INCOMPLETE"

class DossierLocked(TaxiMException):
    http_status = 409
    error_code = "DOSSIER_LOCKED"

class InvalidDocument(TaxiMException):
    http_status = 422
    error_code = "INVALID_DOCUMENT"


# ── Service ───────────────────────────────────────────────────────────────────
class ServiceClosed(TaxiMException):
    http_status = 403
    error_code = "SERVICE_CLOSED"

class OutsideServiceZone(TaxiMException):
    http_status = 422
    error_code = "OUTSIDE_SERVICE_ZONE"


# ── Courses ───────────────────────────────────────────────────────────────────
class RideNotFound(TaxiMException):
    http_status = 404
    error_code = "RIDE_NOT_FOUND"

class RideAlreadyActive(TaxiMException):
    """Un passager a déjà une course active."""
    http_status = 409
    error_code = "RIDE_ALREADY_ACTIVE"

class InvalidRideTransition(TaxiMException):
    """Transition d'état non autorisée."""
    http_status = 409
    error_code = "INVALID_RIDE_TRANSITION"

class RideCancellationNotAllowed(TaxiMException):
    """Annulation impossible dans cet état (ex : EN_COURS)."""
    http_status = 409
    error_code = "CANCELLATION_NOT_ALLOWED"

class DepartureTooCloseToDestination(TaxiMException):
    http_status = 422
    error_code = "DEPARTURE_TOO_CLOSE_TO_DESTINATION"


class InvalidAmount(TaxiMException):
    http_status = 422
    error_code = "INVALID_AMOUNT"

class RideNotTrackable(TaxiMException):
    """Le partage de position du passager n'est possible que course acceptée et avant la prise en charge."""
    http_status = 409
    error_code = "RIDE_NOT_TRACKABLE"


# ── Offres ────────────────────────────────────────────────────────────────────
class OfferNotFound(TaxiMException):
    http_status = 404
    error_code = "OFFER_NOT_FOUND"

class OfferExpired(TaxiMException):
    http_status = 409
    error_code = "OFFER_EXPIRED"

class OfferNotForThisDriver(TaxiMException):
    http_status = 403
    error_code = "OFFER_NOT_FOR_THIS_DRIVER"

class DriverAlreadyAssigned(TaxiMException):
    http_status = 409
    error_code = "DRIVER_ALREADY_ASSIGNED"

class DriverNotAvailable(TaxiMException):
    """Le chauffeur s'est mis hors ligne : il ne peut plus accepter l'offre."""
    http_status = 409
    error_code = "DRIVER_NOT_AVAILABLE"


# ── Disponibilité chauffeur ───────────────────────────────────────────────────
class DriverNotEnabled(TaxiMException):
    """Chauffeur non habilité par l'administrateur."""
    http_status = 403
    error_code = "DRIVER_NOT_ENABLED"

class DriverGpsStale(TaxiMException):
    """GPS chauffeur trop ancien ou imprécis."""
    http_status = 422
    error_code = "DRIVER_GPS_STALE"

class DriverTooManyExpirations(TaxiMException):
    """DEC-003 : seuil d'expirations consécutives atteint."""
    http_status = 403
    error_code = "DRIVER_TOO_MANY_EXPIRATIONS"


# ── Idempotence (F-058) ───────────────────────────────────────────────────────
class CommandConflict(TaxiMException):
    """Même command_id, contenu différent — acteur tiers refusé."""
    http_status = 409
    error_code = "COMMAND_CONFLICT"


# ── MongoDB ───────────────────────────────────────────────────────────────────
class MongoReplicaSetRequired(TaxiMException):
    """Transactions PyMongo nécessitent un replica set."""
    http_status = 503
    error_code = "MONGO_REPLICA_SET_REQUIRED"

class StorageUnavailable(TaxiMException):
    """MongoDB ne peut pas confirmer le résultat — F-058 : retourner 503."""
    http_status = 503
    error_code = "STORAGE_UNAVAILABLE"


# ── Positions chauffeur (opusplan A5, BE-1) ───────────────────────────────────
class InvalidLocationPayload(TaxiMException):
    """Charge utile de position absente ou invalide (coordonnées, précision, horodatage)."""
    http_status = 422
    error_code = "INVALID_LOCATION"

class StaleLocationFix(TaxiMException):
    """Position mesurée trop longtemps avant réception (GPS_MAX_AGE_SECONDS)."""
    http_status = 422
    error_code = "LOCATION_FIX_STALE"

class ImpreciseLocationFix(TaxiMException):
    """Précision supérieure au maximum accepté (GPS_MIN_PRECISION_METERS)."""
    http_status = 422
    error_code = "LOCATION_FIX_IMPRECISE"

class FutureLocationFix(TaxiMException):
    """Horodatage postérieur à l'heure serveur au-delà de la tolérance d'horloge."""
    http_status = 422
    error_code = "LOCATION_FIX_FUTURE"


class InvalidRideLocation(TaxiMException):
    """Départ ou destination sans coordonnées valides : jamais de position inventée (GPS.md / coding.md)."""
    http_status = 400
    error_code = "INVALID_RIDE_LOCATION"


# ── Réservations programmées (« Planifier un taxi ») ──────────────────────────
class ScheduledRideNotFound(TaxiMException):
    http_status = 404
    error_code = "SCHEDULED_RIDE_NOT_FOUND"


class InvalidScheduledTime(TaxiMException):
    http_status = 422
    error_code = "INVALID_SCHEDULED_TIME"


class InvalidScheduledPayload(TaxiMException):
    http_status = 422
    error_code = "INVALID_SCHEDULED_PAYLOAD"


class ScheduledTimeTooSoon(TaxiMException):
    http_status = 422
    error_code = "SCHEDULED_TIME_TOO_SOON"


class ScheduledTimeTooFar(TaxiMException):
    http_status = 422
    error_code = "SCHEDULED_TIME_TOO_FAR"


class DuplicateScheduledRide(TaxiMException):
    http_status = 409
    error_code = "DUPLICATE_SCHEDULED_RIDE"


class DriverScheduleConflict(TaxiMException):
    http_status = 409
    error_code = "SCHEDULE_CONFLICT"


class ScheduledRideInvalidTransition(TaxiMException):
    http_status = 409
    error_code = "INVALID_SCHEDULED_TRANSITION"
