"""Vues d'authentification mobile (session, Google OAuth, renouvellement, déconnexion, FCM)."""
import logging
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.permissions import AllowAny
from django.conf import settings

from persistence.repositories.accounts_repo import (
    find_user_by_phone, create_session, revoke_session,
    register_fcm_token,
)
from apps.accounts.serializers import serialize_user
from domain.invariants import BRAND_NAME
from domain.exceptions import FirebaseTokenInvalid
from domain.services.rate_limit import client_ip, is_rate_limited, record_attempt
from datetime import datetime, timedelta, timezone
from domain.invariants import SESSION_TTL_DAYS


def _session_expiry_iso() -> str:
    """Expiration de la session renvoyée au client (NVplan C-10)."""
    return (datetime.now(timezone.utc) + timedelta(days=SESSION_TTL_DAYS)).isoformat()

logger = logging.getLogger(__name__)


def _verify_firebase_token(id_token: str) -> dict:
    """
    Vérifie le Firebase ID Token côté serveur (signature, expiration, révocation).
    Retourne {"phone": "+216XXXXXXXX", "uid": "..."}.
    Nécessite FIREBASE_CREDENTIALS_JSON ou FIREBASE_CREDENTIALS_PATH configuré.
    """
    try:
        import firebase_admin
        from firebase_admin import auth as fb_auth, credentials
        from apps.accounts.firebase_credentials import load_firebase_service_account_info

        if not firebase_admin._apps:
            info = load_firebase_service_account_info()
            if not info:
                raise RuntimeError("Firebase Admin credentials missing")
            cred = credentials.Certificate(info)
            firebase_admin.initialize_app(cred)

        decoded = fb_auth.verify_id_token(id_token, check_revoked=True)
        phone = decoded.get("phone_number")
        if not phone:
            raise FirebaseTokenInvalid("Token Firebase sans numéro de téléphone.")
        return {"phone": phone, "uid": decoded["uid"]}
    except FirebaseTokenInvalid:
        raise
    except Exception as exc:
        logger.warning("Vérification Firebase échouée: %s", type(exc).__name__)
        raise FirebaseTokenInvalid("Jeton d'authentification invalide ou révoqué.")


class SessionView(APIView):
    """
    POST /api/v1/auth/session
    Body: {"firebase_token": "...", "device_id": "...", "platform": "android|ios"}
    Mode dev: header X-Dev-Phone à la place de firebase_token (DEBUG uniquement).
    """
    permission_classes = [AllowAny]
    authentication_classes = []

    def post(self, request):
        ip = client_ip(request)
        if is_rate_limited("auth_session_ip", ip, 20, 60):
            return Response(
                {"error": "RATE_LIMITED", "message": "Trop de tentatives d'authentification. Réessayez plus tard.", "detail": {}},
                status=429,
            )
        record_attempt("auth_session_ip", ip, 60)

        device_id = str(request.data.get("device_id", "unknown"))[:100]
        platform  = str(request.data.get("platform", "android"))[:20]
        auth_mode = str(request.data.get("auth_mode") or "").strip().lower()

        # ── Mode test STAGING isolé (strictement opt-in serveur, liste blanche obligatoire) ──
        if auth_mode == "staging_otp":
            return self._handle_staging_otp(request, device_id=device_id, platform=platform)

        # ── Mode développement simulé ─────────────────────────────────────────
        if settings.DEV_OTP_ENABLED:
            dev_phone = (
                request.headers.get("X-Dev-Phone")
                or request.data.get("dev_phone")
                or request.data.get("phone")
            )
            dev_role = (
                request.headers.get("X-Dev-Role")
                or request.data.get("role")
                or request.data.get("dev_role")
            )
            if dev_phone:
                if is_rate_limited("auth_session_phone", str(dev_phone).strip(), 10, 300):
                    return Response(
                        {"error": "RATE_LIMITED", "message": "Trop de tentatives pour ce numéro.", "detail": {}},
                        status=429,
                    )
                record_attempt("auth_session_phone", str(dev_phone).strip(), 300)
                # Numéro masqué dans les journaux (NVplan M-05) : seuls les 2 derniers chiffres restent.
                masked = "*" * max(0, len(str(dev_phone)) - 2) + str(dev_phone)[-2:]
                logger.warning("[DEV] Authentification simulée pour %s (role=%s) — JAMAIS EN PROD", masked, dev_role)
                return self._open_session(dev_phone, device_id, platform, requested_role=dev_role)

        # ── Mode production Firebase ───────────────────────────────────────────
        firebase_token = request.data.get("firebase_token")
        if not firebase_token:
            return Response(
                {"error": "MISSING_TOKEN", "message": "firebase_token requis.", "detail": {}},
                status=400,
            )
        requested_role = request.data.get("role")
        verified = _verify_firebase_token(firebase_token)
        return self._open_session(verified["phone"], device_id, platform, requested_role=requested_role)

    def _handle_staging_otp(self, request, *, device_id: str, platform: str):
        """
        Parcours OTP simulé réservé EXCLUSIVEMENT au staging serveur :
        - Refusé si APP_ENV != 'staging' ou STAGING_OTP_ENABLED != True.
        - Valide un numéro tunisien normalisé appartenant à STAGING_OTP_ALLOWED_PHONES.
        - Accepte uniquement un code numérique exact de 6 chiffres.
        - Refuse tout compte réel préexistant (is_staging_test != True).
        - Ne fabrique jamais de faux jeton Firebase et préserve strictement les rôles.
        """
        from apps.accounts.staging_auth import (
            is_phone_allowed_for_staging,
            is_staging_otp_active,
            is_valid_staging_otp_code,
            mask_phone,
        )
        from domain.driver_application import normalize_phone
        from persistence.repositories.accounts_repo import (
            create_passenger,
            create_phone_driver,
            get_db,
            _utc_now,
        )
        from persistence.repositories.driver_application_repo import init_driver_dossier

        if not is_staging_otp_active():
            return Response(
                {
                    "error": "STAGING_AUTH_DISABLED",
                    "message": "L'authentification OTP simulée n'est pas autorisée sur cet environnement.",
                    "detail": {},
                },
                status=403,
            )

        raw_phone = request.data.get("phone")
        normalized_phone = normalize_phone(raw_phone)
        if not normalized_phone:
            return Response(
                {
                    "error": "INVALID_PHONE",
                    "message": "Numéro de téléphone tunisien invalide (+216 suivi de 8 chiffres).",
                    "detail": {},
                },
                status=400,
            )

        if not is_phone_allowed_for_staging(normalized_phone):
            return Response(
                {
                    "error": "STAGING_PHONE_NOT_ALLOWED",
                    "message": "Seul le numéro de test autorisé est accepté en mode staging.",
                    "detail": {},
                },
                status=403,
            )

        otp_code = request.data.get("otp_code")
        if not is_valid_staging_otp_code(otp_code):
            return Response(
                {
                    "error": "INVALID_OTP_CODE",
                    "message": "Code OTP de démonstration incorrect.",
                    "detail": {},
                },
                status=401,
            )

        if is_rate_limited("auth_session_phone", normalized_phone, 10, 300):
            return Response(
                {"error": "RATE_LIMITED", "message": "Trop de tentatives pour ce numéro.", "detail": {}},
                status=429,
            )
        record_attempt("auth_session_phone", normalized_phone, 300)

        raw_role = str(request.data.get("role") or "").strip().lower()
        explicit_role_requested = bool(raw_role)
        if raw_role in ("driver", "chauffeur"):
            target_role = "driver"
        elif raw_role in ("passenger", "passager", ""):
            target_role = "passenger"
        else:
            return Response(
                {"error": "INVALID_ROLE", "message": "Profil requis : passenger ou driver.", "detail": {}},
                status=400,
            )

        user = find_user_by_phone(normalized_phone)
        created = False
        if user is not None:
            # Protection absolue des comptes réels : aucun contournement possible sur un compte non-staging.
            if not user.get("is_staging_test"):
                return Response(
                    {
                        "error": "STAGING_REAL_ACCOUNT_FORBIDDEN",
                        "message": "Ce numéro appartient à un compte réel et ne peut pas utiliser le mode OTP simulé.",
                        "detail": {},
                    },
                    status=403,
                )
            # Protection stricte des rôles : ne JAMAIS modifier automatiquement le rôle d'un compte existant.
            if explicit_role_requested and user.get("role") != target_role:
                existing_label = "chauffeur" if user.get("role") == "driver" else "passager"
                requested_label = "chauffeur" if target_role == "driver" else "passager"
                return Response(
                    {
                        "error": "ROLE_CONFLICT",
                        "message": (
                            f"Ce numéro de test est déjà enregistré en tant que {existing_label}. "
                            f"Impossible de basculer automatiquement vers {requested_label}."
                        ),
                        "detail": {
                            "existing_role": user.get("role"),
                            "requested_role": target_role,
                        },
                    },
                    status=409,
                )
        else:
            if target_role == "driver":
                user, created = create_phone_driver(
                    phone=normalized_phone,
                    first_name="Chauffeur",
                    auth_provider="staging_otp",
                    is_staging_test=True,
                    is_staging_demo=True,
                )
                if created:
                    dossier = init_driver_dossier(
                        str(user["_id"]),
                        user.get("first_name") or "Chauffeur",
                        email=None,
                        is_staging_test=True,
                        is_staging_demo=True,
                        phone=normalized_phone,
                    )
                    if dossier and not dossier.get("phone"):
                        get_db()["driver_compliance"].update_one(
                            {"driver_id": str(user["_id"])},
                            {"$set": {"phone": normalized_phone, "updated_at": _utc_now()}},
                        )
            else:
                user = create_passenger(
                    phone=normalized_phone,
                    first_name="Passager",
                    consents={"terms": True},
                    auth_provider="staging_otp",
                    is_staging_test=True,
                    is_staging_demo=True,
                    role_locked=True,
                )
                created = True

        if user.get("status") in ("suspended", "deleted"):
            return Response(
                {"error": "ACCOUNT_SUSPENDED", "message": f"Compte {user['status']}.", "detail": {}},
                status=403,
            )

        logger.info(
            "[STAGING_OTP] session_opened phone=%s role=%s created=%s",
            mask_phone(normalized_phone),
            user.get("role"),
            created,
        )
        raw_token = create_session(str(user["_id"]), device_id, platform)
        return Response({
            "token": raw_token,
            "expires_at": _session_expiry_iso(),
            "user": serialize_user(user),
            "created": created,
            "auth_mode": "staging_otp",
            "is_staging_test": True,
            "is_staging_demo": True,
            "role_mismatch": False,
        }, status=200)

    def _open_session(self, phone: str, device_id: str, platform: str, requested_role: str = None):
        user = find_user_by_phone(phone)
        from persistence.repositories.accounts_repo import (
            create_passenger,
            create_phone_driver,
            get_db,
            _utc_now,
        )

        # Normaliser le rôle demandé
        target_role = None
        if requested_role:
            role_clean = str(requested_role).strip().lower()
            if role_clean in ("driver", "chauffeur"):
                target_role = "driver"
            elif role_clean in ("passenger", "passager"):
                target_role = "passenger"

        if not user:
            clean_phone = phone.replace(" ", "")
            is_driver = (target_role == "driver") or ("99" in clean_phone[:6])
            if settings.DEV_OTP_ENABLED and is_driver:
                doc = {
                    "phone": phone,
                    "role": "driver",
                    "first_name": "Chauffeur Monastir",
                    "status": "active",
                    "created_at": _utc_now(),
                    "updated_at": _utc_now(),
                    "schema_version": 1,
                }
                res = get_db().users.insert_one(doc)
                doc["_id"] = res.inserted_id
                user = doc
                # Créer le profil chauffeur complet
                get_db().driver_profiles.insert_one({
                    "user_id": user["_id"],
                    "display_name": "Chauffeur Monastir",
                    "vehicle_plate": "123 TUN 4567",
                    "vehicle_model": "Peugeot 301 Jaune",
                    "availability": "DISPONIBLE",
                    "enabled": True,
                    "docs_valid": True,
                    "rating_avg": 4.9,
                    "last_location": None,
                    "updated_at": _utc_now(),
                })
            elif target_role == "driver":
                from persistence.repositories.driver_application_repo import init_driver_dossier

                user, created = create_phone_driver(phone=phone, first_name="Chauffeur")
                if created:
                    dossier = init_driver_dossier(str(user["_id"]), user.get("first_name") or "Chauffeur", email=None)
                    if dossier and not dossier.get("phone"):
                        get_db()["driver_compliance"].update_one(
                            {"driver_id": str(user["_id"])},
                            {"$set": {"phone": phone, "updated_at": _utc_now()}},
                        )
            else:
                user = create_passenger(phone=phone, first_name="Passager", consents={"terms": True})
        elif target_role and user.get("role") != target_role and settings.DEV_OTP_ENABLED and not user.get("role_locked"):
            # Adaptation automatique du rôle si l'utilisateur demande explicitement à se connecter dans un autre rôle
            get_db().users.update_one({"_id": user["_id"]}, {"$set": {"role": target_role, "updated_at": _utc_now()}})
            user["role"] = target_role
            if target_role == "driver":
                # S'assurer que le profil chauffeur existe
                prof = get_db().driver_profiles.find_one({"user_id": user["_id"]})
                if not prof:
                    get_db().driver_profiles.insert_one({
                        "user_id": user["_id"],
                        "display_name": user.get("first_name", "Chauffeur Monastir"),
                        "vehicle_plate": "123 TUN 4567",
                        "vehicle_model": "Peugeot 301 Jaune",
                        "availability": "DISPONIBLE",
                        "enabled": True,
                        "docs_valid": True,
                        "rating_avg": 4.9,
                        "last_location": None,
                        "updated_at": _utc_now(),
                    })

        if user.get("status") in ("suspended", "deleted"):
            return Response(
                {"error": "ACCOUNT_SUSPENDED", "message": f"Compte {user['status']}.", "detail": {}},
                status=403,
            )

        raw_token = create_session(str(user["_id"]), device_id, platform)
        return Response({
            "token": raw_token,
            "expires_at": _session_expiry_iso(),
            "user": serialize_user(user),
        }, status=200)


class GoogleSessionView(APIView):
    """
    POST /api/v1/auth/google
    Body : {"id_token": "<jeton d'identité Google>", "role": "passenger|driver", "device_id": "...", "platform": "android"}

    Le jeton est VÉRIFIÉ CÔTÉ SERVEUR (signature, émetteur, audience, expiration, e-mail vérifié). Ensuite :
    - compte existant (identifiant Google ou e-mail) → connexion avec SON rôle existant (le profil choisi n'a aucun effet) ;
    - compte inconnu → création du compte pour le profil choisi (jamais de doublon d'e-mail).
    Un Passager ne devient pas Chauffeur (et inversement) en choisissant un autre profil.
    """
    permission_classes = [AllowAny]
    authentication_classes = []

    def post(self, request):
        ip = client_ip(request)
        if is_rate_limited("auth_google_ip", ip, 20, 60):
            return Response(
                {"error": "RATE_LIMITED", "message": "Trop de tentatives Google. Réessayez plus tard.", "detail": {}},
                status=429,
            )
        record_attempt("auth_google_ip", ip, 60)

        from apps.accounts.google_auth import verify_google_id_token
        from persistence.repositories.accounts_repo import (
            find_user_by_email, find_user_by_google_sub, create_google_user, update_user,
        )
        from persistence.repositories.notifications_repo import notify_admin
        from persistence.repositories.driver_application_repo import init_driver_dossier

        role_in = str(request.data.get("role") or "").strip().lower()
        if role_in in ("driver", "chauffeur"):
            requested = "driver"
        elif role_in in ("passenger", "passager"):
            requested = "passenger"
        else:
            return Response({"error": "INVALID_ROLE", "message": "Profil requis : passenger ou driver.", "detail": {}}, status=400)
        device_id = str(request.data.get("device_id", "unknown"))[:100]
        platform = str(request.data.get("platform", "android"))[:20]

        claims = verify_google_id_token(request.data.get("id_token"))

        # Un compte par identité Google ET par profil : le même Gmail peut être Passager et Chauffeur (deux comptes distincts).
        # Le rôle d'un compte existant ne change jamais ; choisir « Chauffeur » ouvre (ou crée) le compte Chauffeur.
        user = find_user_by_google_sub(claims["sub"], requested) or find_user_by_email(claims["email"], requested)
        created = False
        if user is None:
            first = claims["given_name"] or (claims["name"].split(" ")[0] if claims["name"] else "") or "Utilisateur"
            user, created = create_google_user(
                role=requested, email=claims["email"], google_sub=claims["sub"],
                first_name=first, last_name=claims["family_name"], picture_url=claims["picture"],
            )
            if created and user["role"] == "driver":
                init_driver_dossier(str(user["_id"]), f"{first} {claims['family_name']}".strip(), claims["email"])
            if created and user["role"] == "passenger":
                notify_admin("inscription", f"Nouveau Passager inscrit sur {BRAND_NAME}.", f"/backoffice/passengers/{user['_id']}/", user_id=str(user["_id"]))
        elif not user.get("google_sub"):
            # Compte existant (même e-mail vérifié) : on rattache l'identifiant Google, le rôle ne change pas.
            update_user(str(user["_id"]), {"google_sub": claims["sub"], "auth_provider": user.get("auth_provider") or "google"})

        if user.get("status") in ("suspended", "deleted"):
            return Response({"error": "ACCOUNT_SUSPENDED", "message": f"Compte {user['status']}.", "detail": {}}, status=403)

        if claims["picture"] and user.get("picture_url") != claims["picture"]:
            update_user(str(user["_id"]), {"picture_url": claims["picture"]})
            user["picture_url"] = claims["picture"]

        raw_token = create_session(str(user["_id"]), device_id, platform)
        return Response({
            "token": raw_token,
            "expires_at": _session_expiry_iso(),
            "user": serialize_user(user),
            "created": created,
            # Vrai si le profil choisi diffère du rôle réel du compte : l'application doit afficher le VRAI rôle.
            "role_mismatch": (user.get("role") != requested),
        }, status=200)


class RefreshView(APIView):
    """POST /api/v1/auth/refresh — renouvellement session."""

    def post(self, request):
        # La session courante est déjà validée par MongoSessionAuthentication
        # On crée une nouvelle session et on révoque l'ancienne
        old_token = request.user.raw_token
        device_id = request.data.get("device_id", "unknown")
        platform  = request.data.get("platform", "android")
        new_token = create_session(request.user.id, device_id, platform)
        revoke_session(old_token)
        return Response({"token": new_token, "expires_at": _session_expiry_iso()}, status=200)


class LogoutView(APIView):
    """POST /api/v1/auth/logout — révocation session."""

    def post(self, request):
        revoke_session(request.user.raw_token)
        return Response({"detail": "Déconnecté."}, status=200)


class DevicesView(APIView):
    """POST /api/v1/devices — enregistrement FCM token."""

    def post(self, request):
        raw_fcm = request.data.get("fcm_token")
        device_id = str(request.data.get("device_id") or "unknown").strip()[:100] or "unknown"
        if raw_fcm is None or raw_fcm == "":
            return Response({"error": "MISSING_FIELD", "message": "fcm_token requis.", "detail": {}}, status=400)
        if not isinstance(raw_fcm, str):
            return Response({"error": "VALIDATION_ERROR", "message": "fcm_token invalide.", "detail": {}}, status=422)
        fcm_token = raw_fcm.strip()
        if not (1 <= len(fcm_token) <= 4096) or any(ch.isspace() or ord(ch) < 32 for ch in fcm_token):
            return Response({"error": "VALIDATION_ERROR", "message": "fcm_token invalide.", "detail": {}}, status=422)

        raw_session_token = getattr(request.user, "raw_token", None)
        if raw_session_token == "dev-token":
            raw_session_token = None
        matched = register_fcm_token(
            request.user.id, device_id, fcm_token, raw_token=raw_session_token,
        )
        logger.info("[FCM] token_register user_id=%s matched=%s token_len=%d", request.user.id, matched, len(fcm_token))
        if not matched:
            return Response(
                {"error": "SESSION_NOT_FOUND", "message": "Aucune session active trouvée pour enregistrer le token.", "detail": {}},
                status=404,
            )
        return Response({"detail": "Token FCM enregistré."}, status=200)
