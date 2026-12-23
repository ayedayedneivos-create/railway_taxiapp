"""Configuration Django principale du backend Koursa (MongoDB, DRF, sécurité, géo)."""
import importlib.util
import os
import sys
from pathlib import Path
from django.core.exceptions import ImproperlyConfigured
from dotenv import load_dotenv

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent.parent
PROJECT_ROOT = BASE_DIR.parent
ADMIN_FRONTEND_DIR = PROJECT_ROOT / "admin-web"
_IS_TESTING = ("test" in sys.argv) or (os.environ.get("DJANGO_TESTING", "").strip().lower() in ("1", "true", "yes"))

# ── Sécurité ──────────────────────────────────────────────────────────────────
_RAW_SECRET = os.environ.get("SECRET_KEY", "dev-insecure-key-change-in-prod").strip()
DEBUG = os.environ.get("DEBUG", "False") == "True"  # défaut sûr : désactivé (opusplan SEC-2)
if not DEBUG and not _IS_TESTING and (
    not _RAW_SECRET
    or _RAW_SECRET == "dev-insecure-key-change-in-prod"
    or _RAW_SECRET.startswith("changeme")
):
    raise ImproperlyConfigured("SECRET_KEY doit être défini et sécurisé hors mode DEBUG.")
SECRET_KEY = _RAW_SECRET

ALLOWED_HOSTS = [
    h.strip()
    for h in os.environ.get("ALLOWED_HOSTS", "localhost,127.0.0.1").split(",")
    if h.strip()
]
_RAILWAY_DOMAIN = os.environ.get("RAILWAY_PUBLIC_DOMAIN", "").strip()
if _RAILWAY_DOMAIN and _RAILWAY_DOMAIN not in ALLOWED_HOSTS:
    ALLOWED_HOSTS.append(_RAILWAY_DOMAIN)
if (_RAILWAY_DOMAIN or os.environ.get("RAILWAY_ENVIRONMENT") or os.environ.get("RAILWAY_PROJECT_ID")) and "healthcheck.railway.app" not in ALLOWED_HOSTS:
    ALLOWED_HOSTS.append("healthcheck.railway.app")
if not ALLOWED_HOSTS:
    ALLOWED_HOSTS = ["localhost", "127.0.0.1"]
if _IS_TESTING and "testserver" not in ALLOWED_HOSTS:
    ALLOWED_HOSTS.append("testserver")
if not DEBUG and not _IS_TESTING:
    SECURE_SSL_REDIRECT = os.environ.get("SECURE_SSL_REDIRECT", "True").strip().lower() not in ("false", "0", "no", "non")
    SECURE_REDIRECT_EXEMPT = [r"^health$"]
    SECURE_HSTS_SECONDS = int(os.environ.get("SECURE_HSTS_SECONDS", "31536000"))
    SECURE_HSTS_INCLUDE_SUBDOMAINS = True
    SECURE_CONTENT_TYPE_NOSNIFF = True
    CSRF_COOKIE_SECURE = True
    SESSION_COOKIE_SECURE = True
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    CSRF_TRUSTED_ORIGINS = [
        o.strip() for o in os.environ.get("CSRF_TRUSTED_ORIGINS", "").split(",") if o.strip()
    ]
    if _RAILWAY_DOMAIN:
        _railway_origin = f"https://{_RAILWAY_DOMAIN}"
        if _railway_origin not in CSRF_TRUSTED_ORIGINS:
            CSRF_TRUSTED_ORIGINS.append(_railway_origin)
APPEND_SLASH = False

# ── Applications ──────────────────────────────────────────────────────────────
# django.contrib.auth et django.contrib.sessions sont retirés :
# ils présupposent une base SQL. Les sessions et permissions sont gérées
# via MongoDB dans apps/accounts/.
INSTALLED_APPS = [
    "django.contrib.contenttypes",  # utilisé par DRF pour ContentType (optionnel, sans SQL si non migré)
    "django.contrib.staticfiles",
    "rest_framework",
    # "channels",  # activé par Agent9 (taxi-realtime) après pip install channels
    "apps.accounts",
    "apps.rides",
    "apps.drivers",
    "apps.reports",
    "apps.admin_api",  # commandes de gestion (create_admin), aucun modèle ORM
    "apps.service",
    "apps.geo",  # intégration Google Geocoding / Places (New) / Routes — serveur uniquement
    "backoffice",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    *(["whitenoise.middleware.WhiteNoiseMiddleware"] if importlib.util.find_spec("whitenoise") else []),
    "django.middleware.common.CommonMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    # Garde d'accès du back-office (opusplan SEC-1) : redirige vers la connexion sans session admin valide.
    "backoffice.middleware.BackofficeAuthMiddleware",
]

ROOT_URLCONF = "config.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [
            ADMIN_FRONTEND_DIR / "templates",
            BASE_DIR / "templates",
        ],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "backoffice.context_processors.admin_alerts",
            ]
        },
    }
]

WSGI_APPLICATION = "config.wsgi.application"
ASGI_APPLICATION = "config.asgi.application"

# ── PAS de base SQL ───────────────────────────────────────────────────────────
# Toute la persistance métier passe par PyMongo (voir persistence/).
# DATABASES intentionnellement absent : django check lève un warning
# si des apps installées attendent une DB SQL — nous utilisons uniquement
# des apps sans modèles ORM (ou avec modèles non migrés).
DATABASES = {}

# ── MongoDB ───────────────────────────────────────────────────────────────────
MONGO_URI = os.environ.get("MONGO_URI", "mongodb://localhost:27017/?replicaSet=rs0")
MONGO_DB = os.environ.get("MONGO_DB", "taxim")

# ── Redis (Celery/Channels uniquement) ────────────────────────────────────────
REDIS_URL = os.environ.get("REDIS_URL", "redis://localhost:6379/0")

# CHANNEL_LAYERS activé par Agent9 après installation de channels + channels_redis
# CHANNEL_LAYERS = {
#     "default": {
#         "BACKEND": "channels_redis.core.RedisChannelLayer",
#         "CONFIG": {"hosts": [REDIS_URL]},
#     }
# }

CELERY_BROKER_URL = REDIS_URL
CELERY_RESULT_BACKEND = REDIS_URL

# ── DRF ───────────────────────────────────────────────────────────────────────
REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": [
        "apps.accounts.authentication.MongoSessionAuthentication",
    ],
    "DEFAULT_PERMISSION_CLASSES": [
        "apps.accounts.permissions.IsAuthenticated",
    ],
    "DEFAULT_RENDERER_CLASSES": [
        "rest_framework.renderers.JSONRenderer",
    ],
    "EXCEPTION_HANDLER": "apps.accounts.exceptions.taxim_exception_handler",
    "UNAUTHENTICATED_USER": None,
    "UNAUTHENTICATED_TOKEN": None,
    # Limitation de débit des endpoints Google (apps.geo) : 60 requêtes/minute/utilisateur
    "DEFAULT_THROTTLE_RATES": {"geo": "60/min"},
}

# ── Google APIs (serveur) ─────────────────────────────────────────────────────
# Clé serveur : lue UNIQUEMENT depuis l'environnement (.env ignoré par git). Jamais renvoyée au mobile.
GOOGLE_MAPS_SERVER_KEY = os.environ.get("GOOGLE_MAPS_SERVER_KEY", "")
GEO_CONNECT_TIMEOUT_S = 3
GEO_READ_TIMEOUT_S = 5
# ── Fournisseurs géographiques (configuration centralisée) ───────────────────────────────────────────────
# "osm"    : Nominatim (adresse) + OSRM (itinéraire) — services publics GRATUITS, sans clé, pour les TESTS.
# "google" : Google Geocoding / Places / Routes (clé serveur), avec repli OpenStreetMap si Google refuse.
# La RECHERCHE DE LIEUX utilise toujours Google Places API (New) ; la carte (Google Maps SDK) et le GPS ne dépendent PAS de ce réglage.
BRAND_NAME = "Koursa"
BRAND_DISPLAY_NAME = "Koursa — Monastir"

GEO_PROVIDER = os.environ.get("GEO_PROVIDER", "osm").lower()
GEO_USER_AGENT = os.environ.get("GEO_USER_AGENT", "Koursa/1.0")  # identifiable ; ajouter un contact si besoin
NOMINATIM_URL = os.environ.get("NOMINATIM_URL", "https://nominatim.openstreetmap.org/reverse")
OSRM_URL = os.environ.get("OSRM_URL", "https://router.project-osrm.org")
# Intervalles minimaux entre deux appels sortants, pour TOUTE l'application (politique Nominatim : 1 requête/s maximum).
NOMINATIM_MIN_INTERVAL_S = float(os.environ.get("NOMINATIM_MIN_INTERVAL_S", "1.0"))
OSRM_MIN_INTERVAL_S = float(os.environ.get("OSRM_MIN_INTERVAL_S", "0.2"))
GEO_MAX_QUEUE_WAIT_S = float(os.environ.get("GEO_MAX_QUEUE_WAIT_S", "3.0"))  # au-delà : « service occupé » (pas d'attente infinie)
def _env_millimes(millimes_key: str, legacy_dt_key: str, default_millimes: int) -> int:
    raw_m = os.environ.get(millimes_key, "").strip()
    if raw_m:
        return int(round(float(raw_m)))
    raw_dt = os.environ.get(legacy_dt_key, "").strip()
    if raw_dt:
        return int(round(float(raw_dt) * 1000))
    return default_millimes


# Tarif suggéré en entiers de millimes (ARC-17) + équivalents DT dérivés pour rétrocompatibilité.
PRICING_BASE_FARE_MILLIMES = _env_millimes("PRICING_BASE_FARE_MILLIMES", "PRICING_BASE_FARE_DT", 1500)
PRICING_KM_FARE_MILLIMES = _env_millimes("PRICING_KM_FARE_MILLIMES", "PRICING_KM_FARE_DT", 900)
PRICING_BASE_FARE_DT = PRICING_BASE_FARE_MILLIMES / 1000.0
PRICING_KM_FARE_DT = PRICING_KM_FARE_MILLIMES / 1000.0
# Journaux de diagnostic TEMPORAIRES (coordonnées, adresse, trajet) : actifs par défaut en développement seulement.
GEO_DIAGNOSTIC_LOGS = os.environ.get("GEO_DIAGNOSTIC_LOGS", "True" if DEBUG else "False") == "True"

# Cache mémoire local par défaut ; passe sur Redis uniquement sur opt-in explicite REDIS_CACHE_ENABLED=True.
_REDIS_CACHE_ACTIVE = (not _IS_TESTING) and (
    os.environ.get("REDIS_CACHE_ENABLED", "").strip().lower() in ("true", "1", "yes")
) and bool(str(REDIS_URL or "").strip())
if _REDIS_CACHE_ACTIVE:
    CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.redis.RedisCache",
            "LOCATION": REDIS_URL,
        }
    }
else:
    CACHES = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "taxim-geo"}}

# ── Maps Engine (recherche de lieux multi-sources : Google Places, TomTom, OpenStreetMap, Overture, base interne) ──────────
# Les clés ne sont lues que depuis l'environnement (.env ignoré par git) et ne sont JAMAIS renvoyées au mobile ni journalisées.
# Les réglages fins (poids de classement, seuils, délais) sont dans apps/geo/engine/config.py et surchargeables via MAPS_ENGINE_OVERRIDES.
def _env_flag(name, default=True):
    return os.environ.get(name, "True" if default else "False").strip().lower() not in ("false", "0", "no", "non", "")


MAPS_ENGINE_ENABLED = _env_flag("MAPS_ENGINE_ENABLED")          # False : retour à la recherche Google seule (comportement d'origine)
GOOGLE_PLACES_ENABLED = _env_flag("GOOGLE_PLACES_ENABLED")
TOMTOM_ENABLED = _env_flag("TOMTOM_ENABLED")
OSM_ENABLED = _env_flag("OSM_ENABLED")
OVERTURE_ENABLED = _env_flag("OVERTURE_ENABLED")
INTERNAL_PLACES_ENABLED = _env_flag("INTERNAL_PLACES_ENABLED")
TOMTOM_API_KEY = os.environ.get("TOMTOM_API_KEY", "").strip()    # absente/invalide : TomTom est désactivé proprement, les autres sources continuent
TOMTOM_BASE_URL = os.environ.get("TOMTOM_BASE_URL", "https://api.tomtom.com").rstrip("/")
# Serveurs Overpass essayés dans l'ordre (aucune dépendance exclusive à un serveur public) ; surchargeable pour un serveur privé/dédié.
OVERPASS_URLS = [u.strip() for u in os.environ.get(
    "OVERPASS_URLS",
    "https://overpass.openstreetmap.fr/api/interpreter,https://overpass-api.de/api/interpreter,https://overpass.kumi.systems/api/interpreter",
).split(",") if u.strip()]
# Pays (ISO-3166 alpha-2) servant de contexte aux recherches. Biais seulement : une recherche hors de ces pays reste possible via la position/le texte.
MAPS_REGION_CODES = [c.strip().upper() for c in os.environ.get("MAPS_REGION_CODES", "TN").split(",") if c.strip()]
MAPS_ENGINE_OVERRIDES = {}

# ── Firebase & Sécurité Dev / Staging / Fallback / Rate-limit ────────────────
FIREBASE_CREDENTIALS_PATH = os.environ.get("FIREBASE_CREDENTIALS_PATH", "").strip()
FIREBASE_CREDENTIALS_JSON = os.environ.get("FIREBASE_CREDENTIALS_JSON", "").strip()
_RAW_DEV_OTP = os.environ.get("DEV_OTP_ENABLED", "False").strip().lower() in ("true", "1", "yes")
if _RAW_DEV_OTP and not DEBUG and not _IS_TESTING:
    raise ImproperlyConfigured("DEV_OTP_ENABLED ne peut jamais être actif hors mode DEBUG.")
# Mode dev simulé : désactivé par défaut (SEC-01), activable uniquement en DEBUG sans Firebase.
DEV_OTP_ENABLED = DEBUG and _RAW_DEV_OTP and not FIREBASE_CREDENTIALS_PATH and not FIREBASE_CREDENTIALS_JSON

# Mode STAGING isolé : désactivé par défaut (APP_ENV=production), strictement opt-in en staging.
APP_ENV = (os.environ.get("APP_ENV", "production") or "production").strip().lower()
if APP_ENV not in ("development", "staging", "production"):
    APP_ENV = "production"

_RAW_STAGING_OTP = os.environ.get("STAGING_OTP_ENABLED", "False").strip().lower() in ("true", "1", "yes")
_RAW_STAGING_PROVISIONAL_DOSSIER = os.environ.get(
    "STAGING_PROVISIONAL_DOSSIER_ENABLED", "False"
).strip().lower() in ("true", "1", "yes")

# Fail-closed strict : actif UNIQUEMENT si APP_ENV == "staging" (jamais en production, sans casser le démarrage).
STAGING_OTP_ENABLED = (APP_ENV == "staging") and _RAW_STAGING_OTP
STAGING_PROVISIONAL_DOSSIER_ENABLED = (APP_ENV == "staging") and (
    _RAW_STAGING_PROVISIONAL_DOSSIER or _RAW_STAGING_OTP
)
# Identifiants uniques autorisés en mode démonstration staging (strictement refusés hors staging).
STAGING_DEMO_PHONE = os.environ.get("STAGING_DEMO_PHONE", "+21628254235").strip() or "+21628254235"
STAGING_DEMO_OTP = os.environ.get("STAGING_DEMO_OTP", "123456").strip() or "123456"

ALLOW_MONGOMOCK_FALLBACK = DEBUG and (
    os.environ.get("ALLOW_MONGOMOCK_FALLBACK", "False").strip().lower() in ("true", "1", "yes")
)
AUTH_RATE_LIMIT_ENABLED = (not _IS_TESTING) and (
    os.environ.get("AUTH_RATE_LIMIT_ENABLED", "True").strip().lower() not in ("false", "0", "no", "non")
)
ADMIN_TOTP_ENCRYPTION_KEY = os.environ.get("ADMIN_TOTP_ENCRYPTION_KEY", "").strip()

# Orchestration & réattribution (ARC-03 / ARC-06 / PERF-02 / PERF-13)
DISPATCH_OPPORTUNISTIC_IN_REQUESTS = (
    _env_flag("DISPATCH_OPPORTUNISTIC_IN_REQUESTS", default=False)
    if "DISPATCH_OPPORTUNISTIC_IN_REQUESTS" in os.environ
    else (DEBUG or _IS_TESTING)
)
DISPATCH_REDISPATCH_ON_LOCATION_MIN_INTERVAL_S = float(
    os.environ.get("DISPATCH_REDISPATCH_ON_LOCATION_MIN_INTERVAL_S", "2.0")
)
FCM_ASYNC_VIA_OUTBOX = (
    _env_flag("FCM_ASYNC_VIA_OUTBOX", default=False)
    if "FCM_ASYNC_VIA_OUTBOX" in os.environ
    else (not DEBUG and not _IS_TESTING)
)
ALLOW_SINGLE_REASSIGNMENT_ON_DRIVER_CANCEL = (
    os.environ.get("ALLOW_SINGLE_REASSIGNMENT_ON_DRIVER_CANCEL", "False").strip().lower()
    in ("true", "1", "yes")
)

# ── Localisation ──────────────────────────────────────────────────────────────
LANGUAGE_CODE = "fr-fr"
TIME_ZONE = os.environ.get("TIME_ZONE", "Africa/Tunis")
USE_I18N = True
USE_TZ = True

# ── Journalisation (NVplan M-05) ──────────────────────────────────────────────
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {"simple": {"format": "%(asctime)s %(levelname)s %(name)s %(message)s"}},
    "handlers": {"console": {"class": "logging.StreamHandler", "formatter": "simple"}},
    "root": {"handlers": ["console"], "level": os.environ.get("LOG_LEVEL", "INFO")},
}

# ── Static ────────────────────────────────────────────────────────────────────
STATIC_URL = "/static/"
STATICFILES_DIRS = [
    ADMIN_FRONTEND_DIR / "static",
]
STATIC_ROOT = BASE_DIR / "staticfiles"


# ── Authentification Google (inscription / connexion) ───────────────────────────────────────────────────────
# ID(s) client OAuth « Web » autorisés comme audience des jetons Google (séparés par des virgules). AUCUN secret : ce sont des
# identifiants publics, à créer dans Google Cloud (voir le rapport). Sans eux, la connexion Google répond « non configurée ».
GOOGLE_OAUTH_CLIENT_IDS = [c.strip() for c in os.environ.get("GOOGLE_OAUTH_CLIENT_IDS", "").split(",") if c.strip()]
# Variable simple pour l'ID client Web (audience du jeton Google) : ajoutée à la liste ci-dessus si elle est renseignée.
_web_client_id = os.environ.get("GOOGLE_WEB_CLIENT_ID", "").strip()
if _web_client_id and _web_client_id not in GOOGLE_OAUTH_CLIENT_IDS:
    GOOGLE_OAUTH_CLIENT_IDS.append(_web_client_id)

# ── Back-office : double authentification (code à 6 chiffres) ─────────────────────────────────────────────────
# Activée par défaut. Mettre ADMIN_2FA_ENABLED=False dans backend/.env pour des TESTS LOCAUX uniquement (le mot de passe suffit alors).
ADMIN_2FA_ENABLED = os.environ.get("ADMIN_2FA_ENABLED", "True").strip().lower() not in ("false", "0", "no", "non")

# ── Documents chauffeur : stockage PRIVÉ (hors dossier statique, jamais servi directement) ───────────────────
_docs_dir = os.environ.get("DRIVER_DOCS_DIR", "").strip()
DRIVER_DOCS_DIR = Path(_docs_dir) if _docs_dir else BASE_DIR / "private_media" / "driver_docs"
