"""
Dossier d'inscription Chauffeur — persistance (profil, pièces, décisions administratives, notifications).

Réutilise l'existant : `driver_profiles` (statut `application_status`) et `driver_compliance` (les 10 pièces et leur examen
par le back-office). Les fichiers sont stockés dans un dossier PRIVÉ (settings.DRIVER_DOCS_DIR), nommés par le serveur
(jamais par le client) et servis uniquement par des vues authentifiées (propriétaire ou administrateur).
"""
import hashlib
import logging
import uuid
from datetime import datetime, timezone
from pathlib import Path

from bson import ObjectId
from django.conf import settings

from domain import driver_application as da
from domain.exceptions import DossierLocked, InvalidDocument, TaxiMException
from persistence.mongodb import get_db, run_in_transaction
from persistence.repositories.admin_repo import log_audit_event
from persistence.repositories.compliance_repo import (
    DOCUMENT_DEFINITIONS, approve_driver_application, reject_driver_application,
)
from persistence.repositories.notifications_repo import notify_admin, notify_user

logger = logging.getLogger(__name__)


def _now():
    return datetime.now(timezone.utc)


def _fmt(dt=None):
    return (dt or _now()).strftime("%d/%m/%Y %H:%M")


def _oid(user_id):
    try:
        return ObjectId(user_id)
    except Exception:
        return None


# ── Création du dossier vierge (aucune pièce fictive) ──────────────────────────────────────────────────────────
def blank_documents() -> list:
    return [{
        "id": d["id"], "name": d["name"], "required": d["required"], "dated": d["dated"], "applicable": True,
        "submitted": False, "date": None, "expires": None, "status": "MANQUANT", "version": 0, "reason": "",
        "history": [], "file": None,
    } for d in DOCUMENT_DEFINITIONS]


def init_driver_dossier(
    user_id: str,
    name: str,
    email: str | None = None,
    *,
    is_staging_test: bool = False,
    is_staging_demo: bool = False,
    phone: str = "",
) -> dict:
    """Crée le dossier de conformité VIDE d'un nouveau chauffeur (si absent). Les 10 pièces sont « MANQUANT »."""
    col = get_db()["driver_compliance"]
    existing = col.find_one({"driver_id": user_id})
    if existing:
        return existing
    now = _now()
    history_msg = (
        f"Dossier de démonstration STAGING créé le {_fmt(now)}"
        if is_staging_demo
        else (f"Dossier de test STAGING créé le {_fmt(now)}" if is_staging_test else f"Dossier créé le {_fmt(now)}")
    )
    doc = {
        "driver_id": user_id,
        "name": name,
        "email": email,
        "phone": phone or "",
        "taxi": "À vérifier",
        "account": "ACTIF",
        "application": da.LEGACY_APPLICATION[da.DRAFT],
        "is_staging_test": bool(is_staging_test),
        "is_staging_demo": bool(is_staging_demo),
        "provisional_dossier": bool(is_staging_test),
        "docs": blank_documents(),
        "history": [history_msg],
        "created_at": now,
        "updated_at": now,
    }
    col.insert_one(doc)
    return doc


# ── Lecture ───────────────────────────────────────────────────────────────────────────────────────────────────
def _profile(user_id):
    oid = _oid(user_id)
    return get_db().driver_profiles.find_one({"user_id": oid}) if oid else None


def _dossier(user_id):
    return get_db()["driver_compliance"].find_one({"driver_id": user_id})


def _is_dated(entry: dict) -> bool:
    """Pièce à date d'expiration : d'après la définition actuelle (les dossiers créés avant l'ajout de la date pour la carte grise en profitent aussi)."""
    from persistence.repositories.compliance_repo import DOCUMENT_DEFINITIONS
    definition = next((x for x in DOCUMENT_DEFINITIONS if x["id"] == entry.get("id")), None)
    return bool(entry.get("dated") or (definition and definition["dated"]))


def public_document(d: dict) -> dict:
    """Pièce telle que vue par le chauffeur : jamais de chemin de fichier ni d'empreinte."""
    f = d.get("file") or {}
    return {
        "id": d["id"], "name": d["name"], "required": d.get("required", True), "dated": _is_dated(d),
        "submitted": bool(d.get("submitted")), "status": d.get("status"), "expires": d.get("expires"),
        "reason": d.get("reason") or "", "version": d.get("version", 0), "has_file": bool(f),
        "provisional": bool(d.get("provisional")),
        "provisional_label": d.get("provisional_label") or "",
        "content_type": f.get("content_type"), "size": f.get("size"),
        "uploaded_at": f.get("uploaded_at").isoformat() if f.get("uploaded_at") else None,
    }


def get_application(user_id: str) -> dict:
    from apps.accounts.staging_auth import is_staging_demo_driver_active

    profile = _profile(user_id)
    user_doc = get_db().users.find_one({"_id": profile["user_id"]}) if profile else None
    status = da.effective_status(profile)
    dossier = _dossier(user_id) or {}
    docs = [public_document(d) for d in dossier.get("docs", [])]
    problems = da.missing_for_submission(
        (profile or {}).get("personal", {}), (profile or {}).get("vehicle_info", {}), dossier.get("docs", []),
    ) if status in da.EDITABLE_STATUSES else {}
    return {
        "status": status,
        "message": da.STATUS_MESSAGES.get(status),
        "reason": (profile or {}).get("application_reason") or "",
        "editable": status in da.EDITABLE_STATUSES,
        "is_staging_test": bool((profile or {}).get("is_staging_test") or dossier.get("is_staging_test")),
        "is_staging_demo": bool((profile or {}).get("is_staging_demo") or dossier.get("is_staging_demo")),
        "staging_demo_access": is_staging_demo_driver_active(profile, user_doc),
        "provisional_dossier": bool((profile or {}).get("provisional_dossier") or dossier.get("provisional_dossier")),
        "provisional_photo": bool((profile or {}).get("provisional_photo")),
        "submitted_at": _iso((profile or {}).get("submitted_at")),
        "reviewed_at": _iso((profile or {}).get("reviewed_at")),
        "personal": (profile or {}).get("personal", {}),
        "vehicle": (profile or {}).get("vehicle_info", {}),
        "documents": docs,
        # L'envoi est possible même si des champs ou des pièces manquent : l'administration examine et décide
        # (valider, refuser, ou demander des compléments). « missing » reste fourni à titre d'information.
        "can_submit": status in da.EDITABLE_STATUSES,
        "missing": problems,
        "required": {"personal": da.PERSONAL_FIELDS, "vehicle": da.VEHICLE_FIELDS, "vehicle_types": list(da.VEHICLE_TYPES)},
    }


def _iso(dt):
    return dt.isoformat() if hasattr(dt, "isoformat") else None


# ── Saisie du dossier ─────────────────────────────────────────────────────────────────────────────────────────
def _assert_editable(profile):
    status = da.effective_status(profile)
    if status not in da.EDITABLE_STATUSES:
        raise DossierLocked(
            "Le dossier ne peut plus être modifié : " + ("il est en attente de validation." if status == da.PENDING_REVIEW else "il est déjà validé."),
            {"status": status},
        )


def save_application(
    user_id: str,
    personal_in: dict,
    vehicle_in: dict,
    *,
    provisional: dict | None = None,
    email: str | None = None,
) -> dict:
    """Enregistre le brouillon : les champs valides sont conservés, les invalides renvoyés (le dossier peut rester incomplet)."""
    from apps.accounts.staging_auth import is_staging_provisional_dossier_active

    profile = _profile(user_id)
    if not profile:
        raise TaxiMException("Profil chauffeur introuvable.")
    _assert_editable(profile)
    personal = dict(profile.get("personal") or {})
    vehicle = dict(profile.get("vehicle_info") or {})
    personal.update({k: v for k, v in (personal_in or {}).items() if k in da.PERSONAL_FIELDS})
    vehicle.update({k: v for k, v in (vehicle_in or {}).items() if k in da.VEHICLE_FIELDS})
    p_ok, p_err = da.validate_personal(personal)
    v_ok, v_err = da.validate_vehicle(vehicle)
    provided_p = {k for k, v in (personal_in or {}).items() if str(v or "").strip()}
    provided_v = {k for k, v in (vehicle_in or {}).items() if str(v or "").strip()}
    errors = {"personal": {k: m for k, m in p_err.items() if k in provided_p}, "vehicle": {k: m for k, m in v_err.items() if k in provided_v}}
    # Numéro de téléphone déjà utilisé par un autre compte : refusé.
    phone = p_ok.get("phone")
    if phone and get_db().users.find_one({"phone": phone, "_id": {"$ne": profile["user_id"]}}):
        errors["personal"]["phone"] = "Ce numéro de téléphone est déjà utilisé par un autre compte."
        p_ok.pop("phone", None)

    now = _now()
    clean_email = da.clean_text(email, 120) if email else ""
    if clean_email and "@" not in clean_email:
        clean_email = ""
    full_name = f"{p_ok.get('first_name', '')} {p_ok.get('last_name', '')}".strip() or profile.get("display_name") or "Chauffeur"
    plate = v_ok.get("plate") or profile.get("vehicle_plate") or ""
    model_label = f"{v_ok.get('brand', '')} {v_ok.get('model', '')}".strip() or profile.get("vehicle_model") or ""

    profile_sets = {
        "personal": p_ok,
        "vehicle_info": v_ok,
        "display_name": full_name,
        "vehicle_plate": plate,
        "vehicle_model": model_label,
        "updated_at": now,
    }
    if clean_email:
        profile_sets["personal_email"] = clean_email

    # Données provisoires autorisées UNIQUEMENT côté serveur en mode STAGING explicite.
    apply_provisional = bool(provisional) and is_staging_provisional_dossier_active()
    if apply_provisional:
        profile_sets["is_staging_test"] = True
        profile_sets["provisional_dossier"] = True
        if provisional.get("profile_photo"):
            profile_sets["provisional_photo"] = True

    get_db().driver_profiles.update_one(
        {"user_id": profile["user_id"]},
        {"$set": profile_sets},
    )

    # Synchroniser les informations saisies vers driver_compliance pour consultation immédiate en Admin Web.
    dossier = _dossier(user_id) or init_driver_dossier(
        user_id,
        full_name,
        email=clean_email or None,
        is_staging_test=bool(profile.get("is_staging_test") or apply_provisional),
        phone=p_ok.get("phone") or "",
    )
    comp_sets = {
        "name": full_name,
        "updated_at": now,
    }
    if p_ok.get("phone"):
        comp_sets["phone"] = p_ok["phone"]
    if clean_email:
        comp_sets["email"] = clean_email
    if plate:
        comp_sets["taxi"] = plate

    comp_pushes = {}
    if apply_provisional:
        comp_sets["is_staging_test"] = True
        comp_sets["provisional_dossier"] = True
        raw_doc_ids = provisional.get("documents") if isinstance(provisional.get("documents"), list) else []
        valid_ids = {d["id"] for d in DOCUMENT_DEFINITIONS}
        target_doc_ids = {int(x) for x in raw_doc_ids if isinstance(x, int) or (isinstance(x, str) and x.isdigit())} & valid_ids
        if provisional.get("profile_photo"):
            target_doc_ids.add(8)  # Photo du chauffeur
        date_str = now.strftime("%Y-%m-%d")
        recorded = []
        for idx, entry in enumerate(dossier.get("docs", [])):
            if entry.get("id") in target_doc_ids and not entry.get("file") and entry.get("status") != "APPROUVE":
                # JAMAIS APPROUVE : les pièces provisoires restent EN_EXAMEN et explicitement marquées provisoires.
                comp_sets[f"docs.{idx}.submitted"] = True
                comp_sets[f"docs.{idx}.provisional"] = True
                comp_sets[f"docs.{idx}.provisional_label"] = "Donnée provisoire de test (STAGING)"
                comp_sets[f"docs.{idx}.date"] = date_str
                comp_sets[f"docs.{idx}.status"] = "EN_EXAMEN"
                comp_sets[f"docs.{idx}.version"] = max(1, int(entry.get("version") or 0))
                comp_sets[f"docs.{idx}.reason"] = ""
                recorded.append(entry["name"])
        if recorded:
            comp_pushes["history"] = (
                f"Pièces provisoires STAGING enregistrées ({', '.join(recorded)}) le {_fmt(now)} — non validées administrativement"
            )

    comp_update: dict = {"$set": comp_sets}
    if comp_pushes:
        comp_update["$push"] = comp_pushes
    get_db()["driver_compliance"].update_one({"driver_id": user_id}, comp_update)

    return {"errors": {k: v for k, v in errors.items() if v}, "application": get_application(user_id)}


def store_document(user_id: str, doc_id, content: bytes, expires=None) -> dict:
    """Valide (format, taille, contenu, validité) puis enregistre une pièce dans le stockage privé."""
    profile = _profile(user_id)
    if not profile:
        raise TaxiMException("Profil chauffeur introuvable.")
    _assert_editable(profile)
    try:
        doc_id = int(doc_id)
    except (TypeError, ValueError):
        raise InvalidDocument("Pièce inconnue.")
    col = get_db()["driver_compliance"]
    dossier = _dossier(user_id) or init_driver_dossier(user_id, profile.get("display_name", "Chauffeur"))
    idx, entry = next(((i, d) for i, d in enumerate(dossier["docs"]) if d["id"] == doc_id), (None, None))
    if entry is None:
        raise InvalidDocument("Pièce inconnue.")
    kind, err = da.validate_document_file(content)
    if err:
        raise InvalidDocument(err)
    expiry = None
    dated = _is_dated(entry)
    if dated:
        # Date obligatoire et lisible ; le CONTRÔLE du papier (validité, authenticité) est fait par l'administrateur, pas par le système.
        expiry, err = da.validate_expiry(expires, allow_past=True)
        if err:
            raise InvalidDocument(err)
    mime, ext = kind
    folder = Path(settings.DRIVER_DOCS_DIR) / user_id
    folder.mkdir(parents=True, exist_ok=True)
    now = _now()
    prev_stored = (entry.get("file") or {}).get("stored_name")
    version = entry.get("version", 0) + 1
    stored = f"{doc_id}_v{version}_{uuid.uuid4().hex}.{ext}"      # nom choisi par le serveur : aucune injection de chemin
    (folder / stored).write_bytes(content)
    file_meta = {"stored_name": stored, "content_type": mime, "size": len(content), "sha256": hashlib.sha256(content).hexdigest(), "uploaded_at": now}
    date_str = now.strftime("%Y-%m-%d")
    entry.update({
        "dated": dated,
        "submitted": True, "date": date_str, "expires": expiry, "status": "EN_EXAMEN", "version": version, "reason": "",
        "file": file_meta,
    })
    hist_entry = f"v{version} déposée le {_fmt(now)}"
    col.update_one(
        {"driver_id": user_id, f"docs.{idx}.id": doc_id},
        {
            "$set": {
                f"docs.{idx}.dated": dated,
                f"docs.{idx}.submitted": True,
                f"docs.{idx}.date": date_str,
                f"docs.{idx}.expires": expiry,
                f"docs.{idx}.status": "EN_EXAMEN",
                f"docs.{idx}.version": version,
                f"docs.{idx}.reason": "",
                f"docs.{idx}.file": file_meta,
                "updated_at": now,
            },
            "$push": {
                f"docs.{idx}.history": hist_entry,
                "history": f"Dépôt de la pièce {entry['name']} (v{version})",
            },
            "$inc": {"version": 1},
        },
    )
    if prev_stored and prev_stored != stored:
        try:
            base_dir = folder.resolve()
            old_path = (base_dir / prev_stored).resolve()
            if base_dir in old_path.parents and old_path.is_file():
                old_path.unlink(missing_ok=True)
        except OSError:
            pass
    return public_document(entry)


def document_file_meta(driver_id: str, doc_id) -> tuple[Path, str, str] | None:
    """(chemin, type MIME, hash ETag) du fichier de la pièce, ou None (contrôle anti-traversée)."""
    dossier = _dossier(driver_id)
    if not dossier:
        return None
    try:
        doc_id = int(doc_id)
    except (TypeError, ValueError):
        return None
    entry = next((d for d in dossier.get("docs", []) if d["id"] == doc_id), None)
    f = (entry or {}).get("file")
    if not f:
        return None
    base = (Path(settings.DRIVER_DOCS_DIR) / driver_id).resolve()
    path = (base / f["stored_name"]).resolve()
    if base not in path.parents or not path.is_file():
        return None
    etag_hash = str(f.get("sha256") or "").strip()
    if not etag_hash:
        st = path.stat()
        etag_hash = f"{st.st_mtime_ns}-{st.st_size}"
    return path, f["content_type"], etag_hash


def document_file_path(driver_id: str, doc_id) -> tuple[Path, str] | None:
    """(chemin, type MIME) du fichier de la pièce, ou None. Le chemin est reconstruit côté serveur (contrôle anti-traversée)."""
    meta = document_file_meta(driver_id, doc_id)
    return (meta[0], meta[1]) if meta else None


# ── Envoi du dossier ──────────────────────────────────────────────────────────────────────────────────────────
def submit_application(user_id: str, *, provisional_staging: bool = False) -> dict:
    from apps.accounts.staging_auth import (
        is_phone_allowed_for_staging,
        is_staging_demo_account,
        is_staging_otp_active,
        is_staging_provisional_dossier_active,
    )

    profile = _profile(user_id)
    if not profile:
        raise TaxiMException("Profil chauffeur introuvable.")
    _assert_editable(profile)
    user_doc = get_db().users.find_one({"_id": profile["user_id"]})
    is_staging_submit = bool(provisional_staging and is_staging_provisional_dossier_active())
    # Activation opérationnelle limitée EXCLUSIVEMENT à l'unique compte de démonstration (+21628254235) en STAGING.
    # Aucun véritable chauffeur ne bénéficie jamais de cette activation, et les pièces provisoires ne sont JAMAIS APPROUVE.
    activate_staging_demo = bool(
        is_staging_submit
        and is_staging_otp_active()
        and is_staging_demo_account(user_doc)
        and is_phone_allowed_for_staging((user_doc or {}).get("phone"))
    )
    dossier = _dossier(user_id) or init_driver_dossier(
        user_id,
        profile.get("display_name", "Chauffeur"),
        email=profile.get("personal_email"),
        is_staging_test=bool(profile.get("is_staging_test") or is_staging_submit),
        is_staging_demo=bool(profile.get("is_staging_demo") or activate_staging_demo),
    )
    # Un dossier INCOMPLET peut être envoyé : l'administration voit ce qui manque et décide. Aucun champ n'est supposé présent.
    first_time = profile.get("submitted_at") is None
    now = _now()
    personal, vehicle = profile.get("personal") or {}, profile.get("vehicle_info") or {}
    full_name = f"{personal.get('first_name', '')} {personal.get('last_name', '')}".strip() or profile.get("display_name") or "Chauffeur"
    users = get_db().users
    names = {k: personal[k] for k in ("first_name", "last_name") if personal.get(k)}
    if names:
        users.update_one({"_id": profile["user_id"]}, {"$set": {**names, "updated_at": now}})
    plate = vehicle.get("plate", "")
    model_label = f"{vehicle.get('brand', '')} {vehicle.get('model', '')}".strip()
    profile_sets = {
        "application_status": da.PENDING_REVIEW, "application_reason": "", "submitted_at": now, "updated_at": now,
        "enabled": bool(activate_staging_demo),
        "availability": "HORS_LIGNE",
        "display_name": full_name,
        "vehicle_plate": plate, "vehicle_model": model_label, "vehicle_year": str(vehicle.get("year", "")),
        "dossier_status": "EN_ATTENTE",
    }
    if is_staging_submit:
        profile_sets["is_staging_test"] = True
        profile_sets["provisional_dossier"] = True
    if activate_staging_demo:
        profile_sets["is_staging_demo"] = True
        profile_sets["staging_demo_access"] = True
    get_db().driver_profiles.update_one({"user_id": profile["user_id"]}, {"$set": profile_sets})
    # Pièces envoyées et non encore décidées : « en examen ». Pièces approuvées conservées ; pièces absentes ou refusées inchangées.
    doc_sets = {
        "name": full_name,
        "phone": personal.get("phone") or dossier.get("phone"),
        "email": profile.get("personal_email") or dossier.get("email"),
        "taxi": plate or dossier.get("taxi"),
        "application": da.LEGACY_APPLICATION[da.PENDING_REVIEW],
        "updated_at": now,
    }
    if is_staging_submit:
        doc_sets["is_staging_test"] = True
        doc_sets["provisional_dossier"] = True
    if activate_staging_demo:
        doc_sets["is_staging_demo"] = True
        doc_sets["staging_demo_access"] = True
    for idx, d in enumerate(dossier["docs"]):
        if d.get("submitted") and d.get("status") not in ("APPROUVE", "REFUSE"):
            doc_sets[f"docs.{idx}.status"] = "EN_EXAMEN"
    hist_label = (
        f"Dossier de démonstration STAGING finalisé (données provisoires non vérifiées — accès démo staging activé) le {_fmt(now)}"
        if activate_staging_demo
        else (
            f"Dossier de test STAGING envoyé avec données provisoires le {_fmt(now)}"
            if is_staging_submit or profile.get("provisional_dossier")
            else f"Dossier envoyé pour validation le {_fmt(now)}"
        )
    )
    get_db()["driver_compliance"].update_one(
        {"driver_id": user_id},
        {
            "$set": doc_sets,
            "$push": {"history": hist_label},
            "$inc": {"version": 1},
        },
    )
    text = ("Nouveau Chauffeur de démonstration (STAGING). Dossier provisoire consultable."
            if (first_time and (is_staging_submit or profile.get("is_staging_test")))
            else ("Nouveau Chauffeur inscrit. Son dossier est en attente de validation." if first_time
                  else "Chauffeur : dossier corrigé et renvoyé, en attente de validation."))
    notify_admin("dossier", text, f"/backoffice/drivers/{user_id}/", user_id=user_id, driver=user_id)
    log_audit_event("Dossier chauffeur envoyé", user_id, "inscription_staging_demo" if activate_staging_demo else ("inscription_staging" if is_staging_submit else ("inscription" if first_time else "renvoi après correction")), "Chauffeur")
    return get_application(user_id)


# ── Décisions de l'administration ─────────────────────────────────────────────────────────────────────────────
def decide_application(user_id: str, decision: str, reason: str, reviewer: str) -> tuple[bool, str]:
    """
    decision : 'approve' | 'reject' | 'more_info'. Enregistre l'identité de l'administrateur et la date, notifie le chauffeur.
    Les écritures driver_compliance + driver_profiles sont regroupées dans `run_in_transaction` (ARC-04 / ARC-08).
    """
    profile = _profile(user_id)
    dossier = _dossier(user_id)
    if profile is None and dossier is None:
        return False, "Chauffeur introuvable."
    if profile is None:
        if decision == "approve":
            return approve_driver_application(user_id, reviewer=reviewer)
        if decision == "reject":
            return reject_driver_application(user_id, reason or "Dossier non recevable", reviewer=reviewer)
        return False, "Action impossible pour ce chauffeur."
    status = da.effective_status(profile)
    if status != da.PENDING_REVIEW and decision in ("approve", "reject", "more_info") and status in (da.DRAFT,):
        return False, "Le chauffeur n'a pas encore envoyé son dossier."
    reason = (reason or "").strip()
    now = _now()

    if decision not in ("approve", "reject", "more_info"):
        return False, "Décision inconnue."
    if decision == "reject" and not reason:
        return False, "Un motif est obligatoire pour refuser un dossier."
    if decision == "more_info" and not reason:
        return False, "Précisez les documents ou informations complémentaires demandés."

    def _tx_decide(db, session):
        if decision == "approve":
            ok, msg = approve_driver_application(user_id, reviewer=reviewer, session=session)
            if not ok:
                return False, msg, None
            new_status = da.APPROVED
            fields = {
                "enabled": True,
                "docs_valid": True,
                "dossier_status": "VALIDE",
                "availability": profile.get("availability") or "HORS_LIGNE",
            }
            notif = ("Dossier validé", da.APPROVED_MESSAGE)
        elif decision == "reject":
            ok, msg = reject_driver_application(user_id, reason, reviewer=reviewer, session=session)
            if not ok:
                return False, msg, None
            new_status = da.REJECTED
            fields = {"enabled": False, "docs_valid": False, "dossier_status": "REJETE"}
            notif = ("Dossier refusé", f"Votre dossier a été refusé. Motif : {reason}. Vous pouvez corriger votre dossier et le renvoyer.")
        else:
            new_status = da.MORE_INFORMATION_REQUIRED
            fields = {"enabled": False, "docs_valid": False, "dossier_status": "INCOMPLET"}
            db["driver_compliance"].update_one(
                {"driver_id": user_id},
                {
                    "$set": {"application": da.LEGACY_APPLICATION[new_status], "updated_at": now},
                    "$push": {"history": f"Compléments demandés ({reason}) par {reviewer} le {_fmt(now)}"},
                    "$inc": {"version": 1},
                },
                session=session,
            )
            notif = ("Informations complémentaires requises", f"L'administration demande des compléments : {reason}")

        db.driver_profiles.update_one(
            {"user_id": profile["user_id"]},
            {
                "$set": {
                    "application_status": new_status,
                    "application_reason": "" if new_status == da.APPROVED else reason,
                    "reviewed_at": now,
                    "reviewed_by": reviewer,
                    "updated_at": now,
                    **fields,
                }
            },
            session=session,
        )
        return True, new_status, notif

    ok, result_or_msg, notif = run_in_transaction(_tx_decide, db=get_db())
    if not ok:
        return False, result_or_msg

    new_status = result_or_msg
    title, message = notif
    notify_user(user_id, f"dossier_{new_status.lower()}", title, message, {"application_status": new_status})
    log_audit_event(f"Décision dossier chauffeur ({new_status})", user_id, reason, reviewer)
    return True, {
        da.APPROVED: "Dossier validé : le chauffeur est activé et notifié.",
        da.REJECTED: "Dossier refusé : le chauffeur est notifié du motif.",
        da.MORE_INFORMATION_REQUIRED: "Compléments demandés : le chauffeur est notifié.",
    }[new_status]


# ── Vues d'administration ─────────────────────────────────────────────────────────────────────────────────────
def admin_dossier(driver_id: str) -> dict | None:
    """Fiche complète d'un chauffeur pour le back-office : None si ni profil ni dossier n'existent."""
    profile = _profile(driver_id)
    raw_dossier = _dossier(driver_id)
    if profile is None and raw_dossier is None:
        return None
    dossier = raw_dossier or {}
    user = get_db().users.find_one({"_id": profile["user_id"]}) if profile else None
    docs = []
    for d in dossier.get("docs", []):
        f = d.get("file") or {}
        docs.append({**{k: d.get(k) for k in ("id", "name", "required", "dated", "submitted", "status", "expires", "reason", "version", "date")},
                     "has_file": bool(f), "provisional": bool(d.get("provisional")), "provisional_label": d.get("provisional_label") or "",
                     "content_type": f.get("content_type"), "size_kb": round(f.get("size", 0) / 1024) if f else None,
                     "is_image": (f.get("content_type") or "").startswith("image/"), "history": d.get("history", []),
                     "dated": _is_dated(d), "expired": bool(_is_dated(d) and d.get("expires") and str(d["expires"]) < _now().strftime("%Y-%m-%d"))})
    return {
        "driver_id": driver_id,
        "is_real_account": profile is not None,
        "is_staging_test": bool((user or {}).get("is_staging_test") or (profile or {}).get("is_staging_test") or dossier.get("is_staging_test")),
        "is_staging_demo": bool((user or {}).get("is_staging_demo") or (profile or {}).get("is_staging_demo") or dossier.get("is_staging_demo")),
        "staging_demo_access": bool((profile or {}).get("staging_demo_access")),
        "provisional_dossier": bool((profile or {}).get("provisional_dossier") or dossier.get("provisional_dossier")),
        "provisional_photo": bool((profile or {}).get("provisional_photo")),
        "name": dossier.get("name") or (profile or {}).get("display_name") or driver_id,
        "email": (user or {}).get("email") or dossier.get("email") or (profile or {}).get("personal_email"),
        "auth_provider": (user or {}).get("auth_provider", "phone"),
        "picture_url": (user or {}).get("picture_url"),
        "phone": (user or {}).get("phone") or dossier.get("phone"),
        "created_at": (user or {}).get("created_at"),
        "status": da.effective_status(profile) if profile else None,
        "status_legacy": dossier.get("application"),
        "account": dossier.get("account"),
        "reason": (profile or {}).get("application_reason") or "",
        "submitted_at": (profile or {}).get("submitted_at"),
        "reviewed_at": (profile or {}).get("reviewed_at"),
        "reviewed_by": (profile or {}).get("reviewed_by"),
        "personal": (profile or {}).get("personal", {}),
        "vehicle": (profile or {}).get("vehicle_info", {}),
        "docs": docs,
        "approved_count": sum(1 for d in docs if d["status"] == "APPROUVE"),
        "total_count": len(docs),
        "history": dossier.get("history", []),
    }


def application_statuses() -> dict:
    """{driver_id: application_status} pour les chauffeurs ayant un profil (liste et file d'attente du back-office)."""
    out = {}
    for p in get_db().driver_profiles.find({}, {"user_id": 1, "application_status": 1}):
        out[str(p["user_id"])] = da.effective_status(p)
    return out
