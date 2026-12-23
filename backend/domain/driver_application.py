"""
Dossier d'inscription Chauffeur — règles pures (aucun accès base de données), testées unitairement.

Statuts (profil chauffeur, champ `application_status`) :
  DRAFT                     compte créé, dossier en cours de saisie (pas d'accès aux fonctions chauffeur) ;
  PENDING_REVIEW            dossier envoyé, en attente de validation par l'administration ;
  APPROVED                  dossier validé : accès complet ;
  REJECTED                  dossier refusé (motif consultable, corrections possibles) ;
  MORE_INFORMATION_REQUIRED documents ou informations complémentaires demandés.

Compatibilité : les profils de TEST existants n'ont pas ce champ. Ils sont lus comme APPROVED (aucune donnée modifiée) ;
tout nouveau compte Google reçoit explicitement DRAFT.
"""
import re
from datetime import date, datetime, timezone
from domain.enums import DriverApplicationStatus
from domain.invariants import BRAND_NAME

DRAFT = DriverApplicationStatus.DRAFT.value
PENDING_REVIEW = DriverApplicationStatus.PENDING_REVIEW.value
APPROVED = DriverApplicationStatus.APPROVED.value
REJECTED = DriverApplicationStatus.REJECTED.value
MORE_INFORMATION_REQUIRED = DriverApplicationStatus.MORE_INFORMATION_REQUIRED.value
ALL_STATUSES = (DRAFT, PENDING_REVIEW, APPROVED, REJECTED, MORE_INFORMATION_REQUIRED)
# États dans lesquels le chauffeur peut modifier son dossier et téléverser des pièces.
EDITABLE_STATUSES = (DRAFT, REJECTED, MORE_INFORMATION_REQUIRED)

# Statut équivalent côté repository de conformité (ancien vocabulaire du back-office).
LEGACY_APPLICATION = {
    DRAFT: "EN_ATTENTE", PENDING_REVIEW: "EN_EXAMEN", APPROVED: "APPROUVE",
    REJECTED: "REFUSE", MORE_INFORMATION_REQUIRED: "INCOMPLET",
}

STATUS_MESSAGES = {
    DRAFT: "Complétez votre dossier puis envoyez-le pour validation.",
    PENDING_REVIEW: "Votre dossier a été envoyé avec succès. Il est actuellement en attente de validation par l'administration. "
                    "Vous recevrez une notification dès que votre dossier sera examiné.",
    APPROVED: f"Félicitations ! Votre dossier a été validé par l'administration {BRAND_NAME}. "
              "Votre compte Chauffeur est maintenant activé. Vous pouvez accéder à votre espace Chauffeur.",
    REJECTED: "Votre dossier a été refusé. Consultez le motif, corrigez les éléments concernés puis renvoyez votre dossier.",
    MORE_INFORMATION_REQUIRED: "L'administration demande des informations ou documents complémentaires. "
                               "Consultez le message, complétez votre dossier puis renvoyez-le.",
}

SUBMITTED_MESSAGE = STATUS_MESSAGES[PENDING_REVIEW]
APPROVED_MESSAGE = STATUS_MESSAGES[APPROVED]

# ── Champs obligatoires ──────────────────────────────────────────────────────────────────────────────────────
PERSONAL_FIELDS = {
    "first_name": "Prénom",
    "last_name": "Nom",
    "phone": "Numéro de téléphone",
    "address": "Adresse",
    "birth_date": "Date de naissance",
    "id_number": "Numéro de pièce d'identité (CIN)",
}
VEHICLE_FIELDS = {
    "brand": "Marque du véhicule",
    "model": "Modèle",
    "year": "Année",
    "color": "Couleur",
    "plate": "Immatriculation",
    "vehicle_type": "Type de véhicule",
    "seats": "Nombre de places",
}
VEHICLE_TYPES = ("standard", "van", "premium")

_CTRL = re.compile(r"[\x00-\x1f\x7f]")
_PHONE_RE = re.compile(r"^\+216\d{8}$")


def effective_status(profile) -> str | None:
    """Statut du dossier d'un profil chauffeur. Profil de test sans champ → APPROVED (rétrocompatibilité)."""
    if not profile:
        return None
    return profile.get("application_status") or APPROVED


def is_approved(profile) -> bool:
    return effective_status(profile) == APPROVED


def clean_text(value, max_len=120) -> str:
    """Texte saisi : sans caractères de contrôle, espaces normalisés, longueur bornée."""
    if value is None:
        return ""
    text = " ".join(_CTRL.sub(" ", str(value)).split())
    return text[:max_len]


def normalize_phone(value) -> str | None:
    """+216XXXXXXXX (8 chiffres) ou None si invalide."""
    digits = re.sub(r"[^\d+]", "", str(value or ""))
    if digits.startswith("00216"):
        digits = "+" + digits[2:]
    if re.fullmatch(r"\d{8}", digits):
        digits = "+216" + digits
    elif re.fullmatch(r"216\d{8}", digits):
        digits = "+" + digits
    return digits if _PHONE_RE.match(digits) else None


def parse_date(value) -> date | None:
    raw = str(value or "").strip()
    for fmt in ("%Y-%m-%d", "%d/%m/%Y"):
        try:
            return datetime.strptime(raw, fmt).date()
        except (TypeError, ValueError):
            continue
    return None


def validate_personal(data: dict, today: date | None = None) -> tuple[dict, dict]:
    """Renvoie (valeurs nettoyées, erreurs par champ). Les champs absents sont signalés « obligatoire »."""
    today = today or datetime.now(timezone.utc).date()
    out, errors = {}, {}
    for key, label in PERSONAL_FIELDS.items():
        raw = data.get(key)
        if key == "phone":
            phone = normalize_phone(raw)
            if phone:
                out[key] = phone
            else:
                errors[key] = f"{label} : numéro tunisien invalide (+216 puis 8 chiffres)." if raw else f"{label} obligatoire."
        elif key == "birth_date":
            d = parse_date(raw)
            if d is None:
                errors[key] = f"{label} obligatoire (AAAA-MM-JJ)."
            else:
                age = (today - d).days / 365.25
                if age < 18 or age > 90:
                    errors[key] = "Le chauffeur doit avoir entre 18 et 90 ans."
                else:
                    out[key] = d.isoformat()
        else:
            text = clean_text(raw, 200 if key == "address" else 80)
            if len(text) < 2:
                errors[key] = f"{label} obligatoire."
            else:
                out[key] = text
    return out, errors


def validate_vehicle(data: dict, today: date | None = None) -> tuple[dict, dict]:
    today = today or datetime.now(timezone.utc).date()
    out, errors = {}, {}
    for key, label in VEHICLE_FIELDS.items():
        raw = data.get(key)
        if key == "year":
            try:
                year = int(str(raw).strip())
            except (TypeError, ValueError):
                year = None
            if year is None or not (1990 <= year <= today.year + 1):
                errors[key] = f"{label} invalide (1990 à {today.year + 1})."
            else:
                out[key] = year
        elif key == "seats":
            try:
                seats = int(str(raw).strip())
            except (TypeError, ValueError):
                seats = None
            if seats is None or not (1 <= seats <= 9):
                errors[key] = f"{label} invalide (1 à 9)."
            else:
                out[key] = seats
        elif key == "vehicle_type":
            vt = clean_text(raw, 20).lower()
            if vt not in VEHICLE_TYPES:
                errors[key] = f"{label} invalide ({', '.join(VEHICLE_TYPES)})."
            else:
                out[key] = vt
        else:
            text = clean_text(raw, 30 if key == "plate" else 60)
            if len(text) < 2:
                errors[key] = f"{label} obligatoire."
            else:
                out[key] = text.upper() if key == "plate" else text
    return out, errors


# ── Fichiers (pièces justificatives) ──────────────────────────────────────────────────────────────────────────
MAX_DOCUMENT_BYTES = 5 * 1024 * 1024
MIN_DOCUMENT_BYTES = 1024
_SIGNATURES = (
    (b"\xff\xd8\xff", "image/jpeg", "jpg"),
    (b"\x89PNG\r\n\x1a\n", "image/png", "png"),
    (b"%PDF-", "application/pdf", "pdf"),
)


def sniff_document(content: bytes) -> tuple[str, str] | None:
    """(type MIME, extension) d'après les premiers octets du fichier — jamais d'après le nom ou le type annoncé par le client."""
    for sig, mime, ext in _SIGNATURES:
        if content.startswith(sig):
            return mime, ext
    return None


def validate_document_file(content: bytes) -> tuple[tuple[str, str] | None, str | None]:
    """Renvoie ((mime, ext), None) si le fichier est acceptable, sinon (None, message d'erreur)."""
    if not content or len(content) < MIN_DOCUMENT_BYTES:
        return None, "Fichier vide ou trop petit."
    if len(content) > MAX_DOCUMENT_BYTES:
        return None, f"Fichier trop volumineux (maximum {MAX_DOCUMENT_BYTES // (1024 * 1024)} Mo)."
    kind = sniff_document(content)
    if kind is None:
        return None, "Format non accepté : JPEG, PNG ou PDF uniquement."
    if kind[0] in ("image/jpeg", "image/png"):
        try:
            import io
            from PIL import Image
            with Image.open(io.BytesIO(content)) as img:
                img.verify()   # image réellement décodable (pas un en-tête seul)
        except Exception:
            return None, "Image illisible ou corrompue."
    elif not content.rstrip().endswith(b"%%EOF") and b"%%EOF" not in content[-2048:]:
        return None, "PDF incomplet ou corrompu."
    return kind, None


def validate_expiry(value, today: date | None = None, allow_past: bool = False) -> tuple[str | None, str | None]:
    """Date d'expiration d'une pièce datée : AAAA-MM-JJ. Non échue sauf si allow_past (l'administrateur juge alors la pièce)."""
    today = today or datetime.now(timezone.utc).date()
    d = parse_date(value)
    if d is None:
        return None, "Date d'expiration obligatoire pour cette pièce (AAAA-MM-JJ)."
    if d < today and not allow_past:
        return None, "Cette pièce est expirée."
    if d.year > today.year + 30:
        return None, "Date d'expiration invraisemblable."
    return d.isoformat(), None


def missing_for_submission(personal: dict, vehicle: dict, docs: list) -> dict:
    """Ce qui empêche l'envoi : {'personal': {...}, 'vehicle': {...}, 'documents': [noms]}. Vide = dossier complet."""
    _, p_err = validate_personal(personal or {})
    _, v_err = validate_vehicle(vehicle or {})
    missing_docs = [d["name"] for d in docs if d.get("required") and (not d.get("submitted") or d.get("status") in ("MANQUANT", "REFUSE"))]
    problems = {}
    if p_err:
        problems["personal"] = p_err
    if v_err:
        problems["vehicle"] = v_err
    if missing_docs:
        problems["documents"] = missing_docs
    return problems
