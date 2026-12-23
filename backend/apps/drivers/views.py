"""Vues API chauffeur : disponibilité, GPS, état consolidé et dossier documentaire KYC."""
import logging
from datetime import datetime, timezone
from rest_framework.views import APIView
from rest_framework.response import Response
from apps.accounts.permissions import IsDriver, IsApprovedDriver
from domain.services.availability_service import set_driver_available, set_driver_offline
from domain.services.location_service import parse_driver_fix
from persistence.repositories.accounts_repo import find_driver_profile, update_driver_location
from apps.accounts.serializers import serialize_driver_profile

logger = logging.getLogger(__name__)


def _refuse_legacy_for_new_dossier(uid: str):
    """Les comptes du nouveau dossier (statut explicite) doivent téléverser de VRAIS fichiers : l'ancien dépôt par nom de fichier est refusé."""
    profile = find_driver_profile(uid)
    if profile is not None and profile.get("application_status") is not None:
        from domain.exceptions import DossierLocked
        raise DossierLocked("Utilisez le formulaire d'inscription chauffeur (/driver/application).")


class DriverStatusView(APIView):
    """POST /api/v1/driver/status — DEC-003 (chauffeurs APPROUVÉS uniquement)"""
    permission_classes = [IsApprovedDriver]

    def post(self, request):
        wanted = request.data.get("availability")
        if wanted is None and "available" in request.data:
            wanted = "DISPONIBLE" if request.data["available"] else "HORS_LIGNE"

        if wanted in ["DISPONIBLE", "available", True]:
            result = set_driver_available(request.user.id)
            logger.info("[DRIVER] status_online driver_id=%s", request.user.id)
            try:
                from domain.services.dispatch_service import maybe_redispatch_on_driver_event
                maybe_redispatch_on_driver_event(datetime.now(timezone.utc))
            except Exception:
                logger.exception("[DRIVER] redispatch_on_online_failed driver_id=%s", request.user.id)
        elif wanted in ["HORS_LIGNE", "unavailable", False]:
            result = set_driver_offline(request.user.id)
            logger.info("[DRIVER] status_offline driver_id=%s", request.user.id)
        else:
            return Response({"error": "INVALID_STATUS",
                             "message": "availability : DISPONIBLE ou HORS_LIGNE.",
                             "detail": {}}, status=422)
        return Response(result)


class DriverLocationView(APIView):
    """
    POST /api/v1/driver/location
    Body: {"lon": float, "lat": float, "precision_m": float,
           "captured_at": "ISO8601", "sequence": int, "device_session_id": str}
    F-012 : position envoyée toutes les 15s (disponible) ou 5s (sollicité/affecté).
    Chauffeurs APPROUVÉS uniquement : un dossier en attente / refusé ne peut pas apparaître sur la carte du service.
    """
    permission_classes = [IsApprovedDriver]

    def post(self, request):
        # Validation centralisée (domain/services/location_service.py) : rejette les positions
        # imprécises, anciennes, futures ou sans horodatage de mesure. Erreurs 422 via le handler.
        now = datetime.now(timezone.utc)
        fix = parse_driver_fix(request.data, now=now)

        # WGS84 : [longitude, latitude] — ne pas inverser
        accepted = update_driver_location(
            request.user.id, fix["lon"], fix["lat"], fix["precision_m"],
            fix["captured_at"], fix["sequence"], fix["device_session_id"],
        )
        if not accepted:
            logger.warning(
                "[DRIVER] location_ignored_out_of_order driver_id=%s sequence=%s captured_at=%s",
                request.user.id, fix["sequence"], fix["captured_at"].isoformat(),
            )
            # Position plus ancienne que la dernière enregistrée : ignorée, sans erreur côté client.
            return Response({"detail": "Position ignorée (hors d'ordre)."}, status=202)
        logger.info(
            "[DRIVER] location_saved driver_id=%s sequence=%s precision_m=%.1f",
            request.user.id, fix["sequence"], fix["precision_m"],
        )
        try:
            from domain.services.dispatch_service import maybe_redispatch_on_driver_event
            maybe_redispatch_on_driver_event(now)
        except Exception:
            logger.exception("[DRIVER] redispatch_on_location_failed driver_id=%s", request.user.id)
        return Response({"detail": "Position enregistrée."}, status=200)


class DriverStateView(APIView):
    """GET /api/v1/driver/state — lecture seule agrégée (disponibilité, offre active, course active) (PERF-05)."""
    permission_classes = [IsApprovedDriver]

    def get(self, request):
        from apps.rides.serializers import serialize_offer, serialize_ride
        from domain.services.offer_service import get_active_offer_for_driver
        from persistence.repositories.rides_repo import find_active_ride_for_driver

        profile = find_driver_profile(request.user.id)
        offer = get_active_offer_for_driver(request.user.id)
        ride = find_active_ride_for_driver(request.user.id)
        return Response({
            "availability": (profile or {}).get("availability") or "HORS_LIGNE",
            "enabled": bool((profile or {}).get("enabled", True)) if profile is not None else False,
            "offer": serialize_offer(offer) if offer else None,
            "active_ride": serialize_ride(ride) if ride else None,
        })


class DriverProfileView(APIView):
    """GET /api/v1/driver/profile — consultation dossier (F-009)"""
    permission_classes = [IsDriver]

    def get(self, request):
        profile = find_driver_profile(request.user.id)
        if not profile:
            return Response({"error": "PROFILE_NOT_FOUND",
                             "message": "Profil chauffeur introuvable.", "detail": {}}, status=404)
        return Response(serialize_driver_profile(profile))


class DriverDossierView(APIView):
    """POST /api/v1/driver/dossier — soumission / mise à jour des pièces de vérification (F-007, F-008)"""
    permission_classes = [IsDriver]

    def post(self, request):
        data = request.data
        uid = request.user.id
        from bson import ObjectId
        from persistence.mongodb import get_db
        _refuse_legacy_for_new_dossier(uid)

        fields = {
            "cin": data.get("cin", "").strip(),
            "permis_number": data.get("permis_number", "").strip(),
            "permis_expiry": data.get("permis_expiry"),
            "permis_recto": data.get("permis_recto") or "permis_recto_verified.jpg",
            "permis_verso": data.get("permis_verso") or "permis_verso_verified.jpg",
            "taxi_license": data.get("taxi_license", "").strip(),
            "taxi_license_expiry": data.get("taxi_license_expiry"),
            "taxi_card_photo": data.get("taxi_card_photo") or "carte_pro_verified.jpg",
            "vehicle_model": data.get("vehicle_model", "").strip(),
            "vehicle_plate": data.get("vehicle_plate", "").strip(),
            "vehicle_year": data.get("vehicle_year", "").strip(),
            "vehicle_photo": data.get("vehicle_photo") or "vehicule_verified.jpg",
            "vehicle": {
                "model": data.get("vehicle_model", "").strip(),
                "plate": data.get("vehicle_plate", "").strip(),
                "year": data.get("vehicle_year", "").strip(),
                "photo": data.get("vehicle_photo") or "vehicule_verified.jpg",
            },
            # Le statut du dossier n'est JAMAIS fixé par le client (seule l'administration valide).
            "dossier_status": (find_driver_profile(uid) or {}).get("dossier_status", "EN_ATTENTE"),
            "updated_at": datetime.now(timezone.utc),
        }
        get_db().driver_profiles.update_one(
            {"user_id": ObjectId(uid)},
            {"$set": fields},
            upsert=True
        )
        profile = find_driver_profile(uid)
        return Response(serialize_driver_profile(profile), status=200)


class DriverDocumentsView(APIView):
    """GET /api/v1/driver/documents — Liste des 10 pièces et statuts
       POST /api/v1/driver/documents — Téléversement / renouvellement d'une pièce
    """
    permission_classes = [IsDriver]

    def get(self, request):
        from persistence.repositories.compliance_repo import get_or_create_driver_documents, check_driver_compliance
        uid = request.user.id
        dossier = get_or_create_driver_documents(uid, driver_name=getattr(request.user, "name", "Chauffeur"))
        comp = check_driver_compliance(uid)
        return Response({
            "documents": comp["docs"],
            "eligible": comp["eligible"],
            "account": comp["account"],
            "application": comp["application"],
            "approved_count": comp["approved_count"],
            "total_count": comp["total_count"],
        }, status=200)

    def post(self, request):
        from persistence.repositories.compliance_repo import submit_driver_document
        uid = request.user.id
        _refuse_legacy_for_new_dossier(uid)
        doc_id = request.data.get("doc_id")
        file_name = request.data.get("file_name", "piece_jointe.jpg")
        expires = request.data.get("expires")
        if doc_id is None:
            return Response({"error": "MISSING_FIELD", "message": "doc_id requis."}, status=400)
        ok, msg = submit_driver_document(uid, doc_id, file_name=file_name, expires_at=expires)
        return Response({"success": ok, "message": msg}, status=200 if ok else 422)


class DriverComplianceView(APIView):
    """GET /api/v1/driver/compliance — Éligibilité synchrone aux offres"""
    permission_classes = [IsDriver]

    def get(self, request):
        from persistence.repositories.compliance_repo import check_driver_compliance
        comp = check_driver_compliance(request.user.id)
        return Response(comp, status=200)


# ── Dossier d'inscription Chauffeur (inscription Google) ────────────────────────────────────────────────────────
from rest_framework.parsers import MultiPartParser, FormParser, JSONParser  # noqa: E402
from django.http import FileResponse, HttpResponseNotModified  # noqa: E402


class DriverApplicationView(APIView):
    """
    GET  /api/v1/driver/application — statut, motif, champs, pièces, ce qu'il manque pour envoyer.
    POST /api/v1/driver/application — enregistre le brouillon {personal:{...}, vehicle:{...}} (champs valides conservés).
    Accessible à tout chauffeur connecté, même NON validé (c'est là qu'il complète puis suit son dossier).
    """
    permission_classes = [IsDriver]
    parser_classes = [JSONParser]

    def get(self, request):
        from persistence.repositories.driver_application_repo import get_application
        return Response(get_application(request.user.id))

    def post(self, request):
        from apps.accounts.staging_auth import is_staging_provisional_dossier_active
        from persistence.repositories.driver_application_repo import save_application

        personal = request.data.get("personal") if isinstance(request.data.get("personal"), dict) else {}
        vehicle = request.data.get("vehicle") if isinstance(request.data.get("vehicle"), dict) else {}
        email = request.data.get("email") if isinstance(request.data.get("email"), str) else None
        provisional = request.data.get("provisional") if isinstance(request.data.get("provisional"), dict) else None
        if provisional and not is_staging_provisional_dossier_active():
            return Response(
                {
                    "error": "STAGING_PROVISIONAL_DISABLED",
                    "message": "Les données provisoires de test ne sont pas autorisées sur cet environnement.",
                    "detail": {},
                },
                status=403,
            )
        result = save_application(
            request.user.id,
            personal,
            vehicle,
            provisional=provisional,
            email=email,
        )
        return Response(result, status=200)


class DriverApplicationDocumentView(APIView):
    """POST /api/v1/driver/application/documents (multipart : doc_id, file, expires?) — téléverse UNE pièce."""
    permission_classes = [IsDriver]
    parser_classes = [MultiPartParser, FormParser]

    def post(self, request):
        from domain.exceptions import InvalidDocument
        from domain.driver_application import MAX_DOCUMENT_BYTES
        from domain.services.rate_limit import client_ip, is_rate_limited, record_attempt
        from persistence.repositories.driver_application_repo import store_document
        rl_id = f"{request.user.id}:{client_ip(request)}"
        if is_rate_limited("driver_doc_upload", rl_id, limit=30, window_s=600):
            return Response(
                {
                    "error": "RATE_LIMITED",
                    "message": "Trop d'envois de pièces en peu de temps. Réessayez dans quelques minutes.",
                    "detail": {},
                },
                status=429,
            )
        record_attempt("driver_doc_upload", rl_id, window_s=600)
        upload = request.FILES.get("file")
        if upload is None:
            raise InvalidDocument("Aucun fichier reçu.")
        if upload.size > MAX_DOCUMENT_BYTES:
            raise InvalidDocument(f"Fichier trop volumineux (maximum {MAX_DOCUMENT_BYTES // (1024 * 1024)} Mo).")
        content = upload.read(MAX_DOCUMENT_BYTES + 1)
        doc = store_document(request.user.id, request.data.get("doc_id"), content, request.data.get("expires"))
        return Response({"document": doc}, status=201)


class DriverApplicationDocumentFileView(APIView):
    """GET /api/v1/driver/application/documents/<doc_id>/file — le chauffeur relit SA propre pièce (jamais celle d'un autre)."""
    permission_classes = [IsDriver]

    def get(self, request, doc_id):
        from persistence.repositories.driver_application_repo import document_file_meta
        found = document_file_meta(request.user.id, doc_id)
        if not found:
            return Response({"error": "NOT_FOUND", "message": "Pièce introuvable.", "detail": {}}, status=404)
        path, mime, etag_hash = found
        etag = f'"{etag_hash}"'
        if_none_match = (request.headers.get("If-None-Match") or "").strip()
        if if_none_match and etag in {tag.strip() for tag in if_none_match.split(",")}:
            resp_304 = HttpResponseNotModified()
            resp_304["ETag"] = etag
            resp_304["Cache-Control"] = "private, no-cache"
            return resp_304
        resp = FileResponse(open(path, "rb"), content_type=mime)
        resp["ETag"] = etag
        resp["X-Content-Type-Options"] = "nosniff"
        resp["Cache-Control"] = "private, no-cache"
        return resp


class DriverApplicationSubmitView(APIView):
    """POST /api/v1/driver/application/submit — envoie le dossier pour validation administrative."""
    permission_classes = [IsDriver]

    def post(self, request):
        from apps.accounts.staging_auth import is_staging_provisional_dossier_active
        from persistence.repositories.driver_application_repo import submit_application

        provisional_staging = bool(request.data.get("provisional_staging"))
        if provisional_staging and not is_staging_provisional_dossier_active():
            return Response(
                {
                    "error": "STAGING_PROVISIONAL_DISABLED",
                    "message": "La soumission provisoire de test n'est pas autorisée sur cet environnement.",
                    "detail": {},
                },
                status=403,
            )
        app = submit_application(request.user.id, provisional_staging=provisional_staging)
        return Response({"message": app["message"], "application": app}, status=200)
