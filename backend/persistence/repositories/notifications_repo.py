"""
Notifications — Projet TaxiM.

1) Administration : réutilise les alertes EXISTANTES du back-office (collection `system_alerts`, page ADM-011 « Alertes »),
   enrichies d'un lien direct vers la fiche concernée. Pas de deuxième panneau d'administration.
2) Utilisateurs (ex. chauffeur dont le dossier est examiné) : collection `user_notifications`, lue par l'application.

L'envoi de push FCM n'est PAS réalisé ici (aucune clé/compte Firebase configuré) : les notifications sont enregistrées
côté serveur et récupérées par l'application (GET /api/v1/me/notifications). Voir le rapport.
"""
import logging
from datetime import datetime, timezone
from bson import ObjectId
from pymongo.errors import DuplicateKeyError
from persistence.mongodb import get_db
from persistence.repositories.supervision_repo import add_system_alert

logger = logging.getLogger(__name__)


def _now():
    return datetime.now(timezone.utc)


# ── Administration ────────────────────────────────────────────────────────────────────────────────────────────
def notify_admin(kind: str, text: str, link: str, user_id: str | None = None,
                 driver: str | None = None, dedup_key: str | None = None) -> dict:
    """Crée une alerte visible dans le site d'administration (cloche + page Alertes), avec déduplication optionnelle."""
    if dedup_key:
        existing = get_db()["system_alerts"].find_one({"dedup_key": dedup_key})
        if existing:
            return existing
    alert = add_system_alert(kind, text, target="link", driver=driver)
    fields = {"link": link, "user_id": user_id, "created_at": _now()}
    if dedup_key:
        fields["dedup_key"] = dedup_key
    get_db()["system_alerts"].update_one({"id": alert["id"]}, {"$set": fields})
    alert.update(fields)
    logger.info("notification admin créée (%s)", kind)   # ni nom, ni e-mail dans les journaux
    return alert


def unread_admin_count() -> int:
    try:
        return get_db()["system_alerts"].count_documents({"read": False})
    except Exception:
        return 0


# ── Utilisateurs ──────────────────────────────────────────────────────────────────────────────────────────────
def notify_user(user_id: str, kind: str, title: str, message: str,
                data: dict | None = None, dedup_key: str | None = None, db=None) -> dict:
    database = db if db is not None else get_db()
    uid = ObjectId(user_id)
    if dedup_key:
        existing = database.user_notifications.find_one({"user_id": uid, "dedup_key": dedup_key})
        if existing:
            return existing
    doc = {
        "user_id": uid,
        "kind": kind,
        "title": title,
        "message": message,
        "data": data or {},
        "created_at": _now(),
        "read_at": None,
    }
    if dedup_key:
        doc["dedup_key"] = dedup_key
    try:
        res = database.user_notifications.insert_one(doc)
        doc["_id"] = res.inserted_id
        return doc
    except DuplicateKeyError:
        if dedup_key:
            existing = database.user_notifications.find_one({"user_id": uid, "dedup_key": dedup_key})
            if existing:
                return existing
        raise


def list_user_notifications(user_id: str, unread_only: bool = False, limit: int = 50) -> list:
    q = {"user_id": ObjectId(user_id)}
    if unread_only:
        q["read_at"] = None
    out = []
    for n in get_db().user_notifications.find(q).sort("created_at", -1).limit(limit):
        out.append({
            "id": str(n["_id"]),
            "kind": n.get("kind"),
            "title": n.get("title"),
            "message": n.get("message"),
            "data": n.get("data") or {},
            "created_at": n["created_at"].isoformat() if n.get("created_at") else None,
            "read": n.get("read_at") is not None,
        })
    return out


def mark_user_notifications_read(user_id: str, ids: list | None = None) -> int:
    q = {"user_id": ObjectId(user_id), "read_at": None}
    if ids:
        try:
            q["_id"] = {"$in": [ObjectId(i) for i in ids]}
        except Exception:
            return 0
    return get_db().user_notifications.update_many(q, {"$set": {"read_at": _now()}}).modified_count
