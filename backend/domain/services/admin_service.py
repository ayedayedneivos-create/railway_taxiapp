"""
Service unifié d'administration et de conformité — Projet TaxiM (ARC-07 / ARC-08 / ARC-12).

Partagé par l'API REST (`/api/v1/admin/*`) et le Back-Office Web (`/backoffice/*`).
"""
from datetime import datetime, timezone

from bson import ObjectId

from domain import driver_application as da
from domain.services.availability_service import release_solicited_drivers
from persistence.mongodb import get_db as _orig_get_db
from persistence.repositories.admin_repo import log_audit_event
from persistence.repositories.compliance_repo import (
    approve_driver_application,
    get_all_drivers_compliance,
    set_driver_account_status,
)
from persistence.repositories.driver_application_repo import (
    application_statuses,
    decide_application,
)
from persistence.repositories.rides_repo import list_all_rides
from persistence.repositories.supervision_repo import (
    get_alerts,
    get_incidents,
    get_services_health,
)
from persistence.repositories.support_repo import get_all_tickets


def get_db():
    return _orig_get_db()


def get_dashboard_metrics(*, recent_rides_limit: int = 8) -> dict:
    """Agrège les indicateurs du tableau de bord via compteurs/agrégations MongoDB complets (PERF-12)."""
    db = get_db()
    drivers = get_all_drivers_compliance()
    tickets = get_all_tickets()
    incidents = get_incidents()
    alerts = get_alerts()
    recent_rides = list_all_rides(limit=recent_rides_limit)

    total_drivers = len(drivers)
    eligible_drivers = sum(1 for d in drivers if d.get("eligible"))
    dossiers_to_examine = sum(1 for d in drivers if d.get("application") != "APPROUVE")
    open_tickets = sum(1 for t in tickets if t.get("status") not in ["Résolue", "Clôturée"])

    rides_total = db.rides.count_documents({})
    rides_completed = db.rides.count_documents({"status": "TERMINEE"})
    rides_active = db.rides.count_documents({"status": {"$in": ["ATTRIBUEE", "SUR_PLACE", "EN_COURS"]}})
    agg_amount = list(db.rides.aggregate([
        {"$match": {"status": "TERMINEE", "amount_millimes": {"$gt": 0}}},
        {"$group": {"_id": None, "total": {"$sum": "$amount_millimes"}}},
    ]))
    total_amount_millimes = int((agg_amount[0].get("total") if agg_amount else 0) or 0)

    active_incidents = sum(1 for i in incidents if i.get("status") != "Résolu")
    unread_alerts = sum(1 for a in alerts if not a.get("read"))

    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    expired_docs = 0
    for d in drivers:
        for p in d.get("docs", []):
            if p.get("dated") and p.get("expires") and str(p["expires"]) < today_str:
                expired_docs += 1

    pending_validation = sum(1 for s in application_statuses().values() if s == da.PENDING_REVIEW)

    return {
        "drivers_total": total_drivers,
        "drivers_eligible": eligible_drivers,
        "dossiers_pending": dossiers_to_examine,
        "pending_validation": pending_validation,
        "tickets_open": open_tickets,
        "incidents_active": active_incidents,
        "alerts_unread": unread_alerts,
        "rides_total": rides_total,
        "rides_completed": rides_completed,
        "rides_active": rides_active,
        "expired_docs": expired_docs,
        "total_amount_millimes": total_amount_millimes,
        "total_turnover_dt": round(total_amount_millimes / 1000.0, 3),
        "services_health": get_services_health(),
        "priority_alerts": alerts[:4],
        "recent_rides": recent_rides,
    }


def decide_driver_action(
    driver_id: str,
    action: str,
    *,
    reason: str = "",
    reviewer: str = "Admin",
) -> tuple[bool, str]:
    """Point d'entrée unique des décisions admin sur un chauffeur (`approve`, `reject`, `more_info`, `suspend`, `reactivate`)."""
    act = str(action or "").strip().lower()
    if act in ("approve", "reject", "more_info"):
        return decide_application(driver_id, act, reason, reviewer)
    if act == "approve_legacy":
        return approve_driver_application(driver_id, reviewer=reviewer)
    if act == "suspend":
        return set_driver_account_status(
            driver_id,
            "SUSPENDU",
            reason=reason or "Suspension d'exploitation",
            reviewer=reviewer,
        )
    if act == "reactivate":
        return set_driver_account_status(
            driver_id,
            "ACTIF",
            reason=reason or "Réactivation après examen",
            reviewer=reviewer,
        )
    return False, f"Action {action} inconnue."


def sync_expired_driver_documents(now: datetime | None = None, *, db=None) -> dict:
    """
    Synchronise l'expiration des pièces datées de `driver_compliance` vers `driver_profiles` (ARC-12).
    Désactive tout chauffeur ayant au moins une pièce soumise expirée avant aujourd'hui.
    """
    now = now or datetime.now(timezone.utc)
    today_str = now.strftime("%Y-%m-%d")
    database = db if db is not None else get_db()

    checked = 0
    expired_docs_count = 0
    disabled_drivers = 0

    for dossier in list(database["driver_compliance"].find()):
        checked += 1
        driver_id = str(dossier.get("driver_id") or "")
        docs = dossier.get("docs") or []
        expired_indices = []
        for idx, doc in enumerate(docs):
            if doc.get("submitted") and doc.get("dated") and doc.get("expires"):
                if str(doc["expires"]) < today_str:
                    expired_indices.append(idx)

        if not expired_indices:
            continue

        expired_docs_count += len(expired_indices)
        sets: dict = {"updated_at": now}
        if dossier.get("application") == "APPROUVE":
            sets["application"] = "INCOMPLET"
        for idx in expired_indices:
            if docs[idx].get("status") == "APPROUVE":
                sets[f"docs.{idx}.status"] = "REFUSE"
                sets[f"docs.{idx}.reason"] = "Document expiré"

        database["driver_compliance"].update_one(
            {"driver_id": driver_id},
            {
                "$set": sets,
                "$push": {"history": f"Synchronisation échéance ({today_str}) : pièce(s) expirée(s)"},
                "$inc": {"version": 1},
            },
        )

        if ObjectId.is_valid(driver_id):
            uid = ObjectId(driver_id)
            prof_res = database.driver_profiles.update_one(
                {"user_id": uid},
                {
                    "$set": {
                        "docs_valid": False,
                        "enabled": False,
                        "availability": "HORS_LIGNE",
                        "dossier_status": "INCOMPLET",
                        "application_status": da.MORE_INFORMATION_REQUIRED,
                        "application_reason": "Pièce expirée à renouveler.",
                        "updated_at": now,
                    }
                },
            )
            pending_res = database.offers.update_many(
                {"driver_id": uid, "status": "EN_ATTENTE"},
                {"$set": {"status": "RETIREE", "responded_at": now}},
            )
            if getattr(pending_res, "modified_count", 0) > 0:
                release_solicited_drivers(database, [uid], now=now)
            if prof_res.modified_count > 0 or len(sets) > 1:
                disabled_drivers += 1
                log_audit_event(
                    "Désactivation automatique (pièce expirée)",
                    driver_id,
                    f"{len(expired_indices)} pièce(s) expirée(s) au {today_str}",
                    "Système",
                )

    return {
        "checked": checked,
        "expired_docs": expired_docs_count,
        "disabled_drivers": disabled_drivers,
    }
