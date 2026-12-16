"""Accès MongoDB aux dossiers de conformité chauffeur et à l'examen des 10 pièces KYC."""
import re
from datetime import datetime, timedelta, timezone
from persistence.mongodb import get_db
from persistence.repositories.admin_repo import log_audit_event

DOCUMENT_DEFINITIONS = [
    {"id": 0, "name": "CIN - recto", "dated": False, "required": True},
    {"id": 1, "name": "CIN - verso", "dated": False, "required": True},
    {"id": 2, "name": "Permis de conduire", "dated": True, "required": True},
    {"id": 3, "name": "Carte professionnelle taxi", "dated": True, "required": True},
    {"id": 4, "name": "Autorisation d'exploitation", "dated": True, "required": True},
    {"id": 5, "name": "Carte grise", "dated": True, "required": True},
    {"id": 6, "name": "Assurance automobile", "dated": True, "required": True},
    {"id": 7, "name": "Visite technique", "dated": True, "required": True},
    {"id": 8, "name": "Photo du chauffeur", "dated": False, "required": True},
    {"id": 9, "name": "Photos du véhicule", "dated": False, "required": True},
]


def _default_docs(approved=False):
    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    next_year_str = (datetime.now(timezone.utc) + timedelta(days=365)).strftime("%Y-%m-%d")
    docs = []
    for d in DOCUMENT_DEFINITIONS:
        docs.append({
            "id": d["id"],
            "name": d["name"],
            "required": d["required"],
            "dated": d["dated"],
            "applicable": True,
            "submitted": bool(approved),
            "date": now_str if approved else None,
            "expires": next_year_str if (approved and d["dated"]) else None,
            "status": "APPROUVE" if approved else "MANQUANT",
            "version": 1 if approved else 0,
            "reason": "",
            "history": [f"Pièce initialisée le {now_str}"],
        })
    return docs


def get_driver_documents(driver_id: str) -> dict | None:
    """Lecture seule du dossier de conformité (ne crée jamais de dossier fictif)."""
    return get_db()["driver_compliance"].find_one({"driver_id": str(driver_id)})


def get_or_create_driver_documents(driver_id, driver_name="Chauffeur", driver_phone="", taxi_num="À vérifier"):
    """Initialise un dossier de conformité vierge uniquement si demandé explicitement (inscription/seed)."""
    db = get_db()
    col = db["driver_compliance"]
    dossier = col.find_one({"driver_id": str(driver_id)})
    if not dossier:
        now = datetime.now(timezone.utc)
        dossier = {
            "driver_id": str(driver_id),
            "name": driver_name,
            "phone": driver_phone,
            "taxi": taxi_num,
            "account": "ACTIF",
            "application": "EN_ATTENTE",
            "docs": _default_docs(approved=False),
            "history": ["Dossier créé"],
            "version": 1,
            "created_at": now,
            "updated_at": now,
        }
        col.insert_one(dossier)
    return dossier


def compute_compliance_from_dossier(dossier: dict | None, *, today_str: str | None = None) -> dict:
    """Calcule la conformité et les compteurs d'un dossier sans accès DB."""
    if not dossier:
        return {
            "exists": False,
            "eligible": False,
            "account": "INCONNU",
            "application": "MANQUANT",
            "approved_count": 0,
            "total_count": 0,
            "expired_count": 0,
            "missing_count": 0,
            "docs": [],
        }

    today = today_str or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    account_active = dossier.get("account") == "ACTIF"
    app_approved = dossier.get("application") == "APPROUVE"
    docs = dossier.get("docs", [])
    approved_count = 0
    expired_count = 0
    missing_count = 0
    all_valid = bool(docs)

    for doc in docs:
        if not doc.get("submitted", False):
            missing_count += 1
            all_valid = False
            continue

        is_expired = False
        if doc.get("dated") and doc.get("expires") and str(doc["expires"]) < today:
            is_expired = True
            expired_count += 1
            all_valid = False

        if doc.get("status") == "APPROUVE" and not is_expired:
            approved_count += 1
        else:
            all_valid = False

    return {
        "exists": True,
        "eligible": bool(account_active and app_approved and all_valid),
        "account": dossier.get("account", "ACTIF"),
        "application": dossier.get("application", "EN_ATTENTE"),
        "approved_count": approved_count,
        "total_count": len(docs),
        "expired_count": expired_count,
        "missing_count": missing_count,
        "docs": docs,
    }


def _enrich_compliance_docs(docs: list[dict]) -> list[dict]:
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    for d in docs:
        d["_id"] = str(d["_id"])
        comp = compute_compliance_from_dossier(d, today_str=today)
        d["eligible"] = comp["eligible"]
        d["approved_count"] = comp["approved_count"]
        d["total_count"] = comp["total_count"]
        d["expired_count"] = comp["expired_count"]
    return docs


def get_all_drivers_compliance():
    """Retourne les dossiers réellement présents en base sans charger l'historique détaillé."""
    col = get_db()["driver_compliance"]
    docs = list(col.find({}, {"history": 0, "docs.history": 0}))
    return _enrich_compliance_docs(docs)


def query_drivers_compliance(
    *,
    status_filter: str | None = None,
    query: str | None = None,
    pending_driver_ids: list[str] | None = None,
    prioritize_driver_ids: list[str] | None = None,
    exclude_approved: bool = False,
    page: int = 1,
    page_size: int = 25,
) -> tuple[list[dict], int]:
    """Filtre, projette et pagine `driver_compliance` en MongoDB sans charger l'historique."""
    col = get_db()["driver_compliance"]
    mongo_q: dict = {}
    if exclude_approved:
        mongo_q["application"] = {"$ne": "APPROUVE"}
    elif status_filter and status_filter != "Tous":
        if status_filter == "Approuvé":
            mongo_q["application"] = "APPROUVE"
        elif status_filter == "Incomplet":
            mongo_q["application"] = "INCOMPLET"
        elif status_filter == "Suspendu":
            mongo_q["account"] = "SUSPENDU"
        elif status_filter == "En attente":
            mongo_q["driver_id"] = {"$in": list(pending_driver_ids or [])}

    q_clean = (query or "").strip()
    if q_clean:
        rx = re.escape(q_clean)
        mongo_q["$or"] = [
            {"name": {"$regex": rx, "$options": "i"}},
            {"phone": {"$regex": rx, "$options": "i"}},
            {"driver_id": {"$regex": rx, "$options": "i"}},
            {"taxi": {"$regex": rx, "$options": "i"}},
        ]

    projection = {"history": 0, "docs.history": 0}
    total_count = col.count_documents(mongo_q)
    safe_page = max(1, int(page or 1))
    safe_size = max(1, int(page_size or 25))
    offset = (safe_page - 1) * safe_size

    prio_ids = [str(x) for x in (prioritize_driver_ids or []) if x]
    if prio_ids and "driver_id" not in mongo_q:
        prio_q = {**mongo_q, "driver_id": {"$in": prio_ids}}
        prio_total = col.count_documents(prio_q)
        docs: list[dict] = []
        if offset < prio_total:
            docs.extend(
                list(
                    col.find(prio_q, projection)
                    .sort("updated_at", -1)
                    .skip(offset)
                    .limit(safe_size)
                )
            )
        remaining = safe_size - len(docs)
        if remaining > 0:
            rest_q = {**mongo_q, "driver_id": {"$nin": prio_ids}}
            rest_skip = max(0, offset - prio_total)
            docs.extend(
                list(
                    col.find(rest_q, projection)
                    .sort("updated_at", -1)
                    .skip(rest_skip)
                    .limit(remaining)
                )
            )
        return _enrich_compliance_docs(docs), total_count

    docs = list(
        col.find(mongo_q, projection)
        .sort("updated_at", -1)
        .skip(offset)
        .limit(safe_size)
    )
    return _enrich_compliance_docs(docs), total_count


def check_driver_compliance(driver_id):
    return compute_compliance_from_dossier(get_driver_documents(driver_id))


def review_driver_document(driver_id, doc_id, decision, reason="", reviewer="Admin"):
    db = get_db()
    col = db["driver_compliance"]
    dossier = get_driver_documents(driver_id)
    if not dossier:
        return False, "Dossier chauffeur introuvable."
    try:
        doc_id = int(doc_id)
    except (TypeError, ValueError):
        return False, "Document introuvable."

    idx, found_doc = next(
        ((i, d) for i, d in enumerate(dossier.get("docs", [])) if d.get("id") == doc_id),
        (None, None),
    )
    if found_doc is None:
        return False, "Document introuvable."

    now = datetime.now(timezone.utc)
    time_str = now.strftime("%d/%m/%Y %H:%M")
    sets: dict = {"updated_at": now}
    pushes: dict = {}

    if decision == "APPROUVE":
        sets[f"docs.{idx}.status"] = "APPROUVE"
        sets[f"docs.{idx}.reason"] = ""
        pushes[f"docs.{idx}.history"] = f"v{found_doc.get('version', 1)} approuvée le {time_str} par {reviewer}"
        pushes["history"] = f"Pièce {found_doc['name']} approuvée."
        log_audit_event("Approbation de pièce", f"{driver_id} / {found_doc['name']}", "", reviewer)
    elif decision in ("REFUSE", "REMPLACE"):
        if not reason:
            return False, "Un motif est obligatoire pour refuser ou demander un remplacement."
        sets[f"docs.{idx}.status"] = "REFUSE"
        sets[f"docs.{idx}.reason"] = reason
        action_name = "Refus" if decision == "REFUSE" else "Remplacement demandé"
        pushes[f"docs.{idx}.history"] = f"{action_name} v{found_doc.get('version', 1)} ({reason}) le {time_str}"
        sets["application"] = "INCOMPLET"
        pushes["history"] = f"Pièce {found_doc['name']} : {action_name} ({reason})"
        log_audit_event(f"{action_name} pièce", f"{driver_id} / {found_doc['name']}", reason, reviewer)
    else:
        return False, "Décision invalide."

    col.update_one(
        {"driver_id": str(driver_id), f"docs.{idx}.id": doc_id},
        {"$set": sets, "$push": pushes, "$inc": {"version": 1}},
    )
    return True, "Décision enregistrée."


def submit_driver_document(driver_id, doc_id, file_name="", expires_at=None):
    db = get_db()
    col = db["driver_compliance"]
    dossier = get_driver_documents(driver_id)
    if not dossier:
        return False, "Dossier chauffeur introuvable."
    try:
        doc_id = int(doc_id)
    except (TypeError, ValueError):
        return False, "Document introuvable."

    idx, found_doc = next(
        ((i, d) for i, d in enumerate(dossier.get("docs", [])) if d.get("id") == doc_id),
        (None, None),
    )
    if found_doc is None:
        return False, "Document introuvable."

    now = datetime.now(timezone.utc)
    new_ver = int(found_doc.get("version") or 0) + 1
    time_str = now.strftime("%d/%m/%Y %H:%M")
    sets = {
        f"docs.{idx}.version": new_ver,
        f"docs.{idx}.submitted": True,
        f"docs.{idx}.date": now.strftime("%Y-%m-%d"),
        f"docs.{idx}.status": "EN_EXAMEN",
        f"docs.{idx}.reason": "",
        "application": "EN_EXAMEN",
        "updated_at": now,
    }
    if expires_at and found_doc.get("dated"):
        sets[f"docs.{idx}.expires"] = expires_at
    pushes = {
        f"docs.{idx}.history": f"Nouvelle version v{new_ver} déposée le {time_str}",
        "history": f"Dépôt de la pièce {found_doc['name']} (v{new_ver})",
    }
    col.update_one(
        {"driver_id": str(driver_id), f"docs.{idx}.id": doc_id},
        {"$set": sets, "$push": pushes, "$inc": {"version": 1}},
    )
    log_audit_event("Dépôt document chauffeur", f"{driver_id} / {found_doc['name']}", f"v{new_ver}")
    return True, f"Version {new_ver} déposée avec succès."


def approve_driver_application(driver_id, reviewer="Admin", *, session=None):
    dossier = get_driver_documents(driver_id)
    if not dossier:
        return False, "Dossier chauffeur introuvable."
    comp = compute_compliance_from_dossier(dossier)
    if comp["total_count"] == 0 or comp["approved_count"] < comp["total_count"]:
        return False, "Impossible d'approuver : certaines pièces ne sont pas approuvées ou sont expirées."
    if comp["account"] != "ACTIF":
        return False, "Le compte du chauffeur doit être actif pour valider le dossier."

    now = datetime.now(timezone.utc)
    get_db()["driver_compliance"].update_one(
        {"driver_id": str(driver_id)},
        {
            "$set": {"application": "APPROUVE", "updated_at": now},
            "$push": {"history": f"Dossier complet approuvé par {reviewer} le {now.strftime('%d/%m/%Y %H:%M')}"},
            "$inc": {"version": 1},
        },
        session=session,
    )
    log_audit_event("Validation globale dossier", str(driver_id), "Dossier approuvé et éligible", reviewer)
    return True, "Dossier validé avec succès."


def reject_driver_application(driver_id, reason, reviewer="Admin", *, session=None):
    if not reason:
        return False, "Un motif est obligatoire."
    dossier = get_driver_documents(driver_id)
    if not dossier:
        return False, "Dossier chauffeur introuvable."
    now = datetime.now(timezone.utc)
    get_db()["driver_compliance"].update_one(
        {"driver_id": str(driver_id)},
        {
            "$set": {"application": "REFUSE", "updated_at": now},
            "$push": {"history": f"Dossier refusé ({reason}) par {reviewer}"},
            "$inc": {"version": 1},
        },
        session=session,
    )
    log_audit_event("Refus dossier chauffeur", str(driver_id), reason, reviewer)
    return True, "Dossier refusé."


def set_driver_account_status(driver_id, status, reason="", reviewer="Admin"):
    if status in ["SUSPENDU", "DESACTIVE"] and not reason:
        return False, "Un motif est obligatoire pour suspendre ou désactiver un compte."

    from bson import ObjectId
    db = get_db()
    col = db["driver_compliance"]
    dossier = get_driver_documents(driver_id)
    uid = ObjectId(str(driver_id)) if ObjectId.is_valid(str(driver_id)) else None
    profile = db.driver_profiles.find_one({"user_id": uid}) if uid else None
    if not dossier and not profile:
        return False, "Chauffeur introuvable."

    now = datetime.now(timezone.utc)
    if dossier:
        old = dossier.get("account", "ACTIF")
        col.update_one(
            {"driver_id": str(driver_id)},
            {
                "$set": {"account": status, "updated_at": now},
                "$push": {"history": f"Compte {old} -> {status} ({reason}) par {reviewer}"},
                "$inc": {"version": 1},
            },
        )

    if uid:
        if status in ("SUSPENDU", "DESACTIVE"):
            db.users.update_one({"_id": uid}, {"$set": {"status": "suspended", "updated_at": now}})
            db.driver_profiles.update_one(
                {"user_id": uid},
                {"$set": {"enabled": False, "availability": "HORS_LIGNE", "updated_at": now}},
            )
            db.sessions.update_many(
                {"user_id": uid, "revoked_at": None},
                {"$set": {"revoked_at": now}},
            )
            pending = list(db.offers.find({"driver_id": uid, "status": "EN_ATTENTE"}, {"_id": 1, "ride_id": 1}))
            if pending:
                db.offers.update_many(
                    {"driver_id": uid, "status": "EN_ATTENTE"},
                    {"$set": {"status": "RETIREE", "responded_at": now}},
                )
                from domain.services.dispatch_service import dispatch_next
                for o in pending:
                    try:
                        dispatch_next(str(o["ride_id"]), now)
                    except Exception:
                        pass
        elif status == "ACTIF":
            db.users.update_one({"_id": uid}, {"$set": {"status": "active", "updated_at": now}})
            db.driver_profiles.update_one(
                {"user_id": uid},
                {"$set": {"enabled": True, "updated_at": now}},
            )

    log_audit_event(f"Changement statut chauffeur ({status})", str(driver_id), reason, reviewer)
    return True, f"Statut du chauffeur mis à jour : {status}."
