"""Idempotence des commandes API identifiées par la paire (command_id, actor_id)."""
from datetime import datetime, timezone
import logging
import threading

from bson import ObjectId
from pymongo.errors import DuplicateKeyError

from domain.exceptions import CommandConflict
from persistence.mongodb import get_db

_logger = logging.getLogger(__name__)
_reservation_lock = threading.Lock()


def run_idempotent(actor_id: str, command_id, action: str, fn):
    """
    Exécute `fn()` (qui renvoie (corps, statut HTTP)) au plus une fois pour (command_id, actor_id).
    Réserve d'abord l'enregistrement en base (state=PENDING) avant d'exécuter `fn` (EX-13).
    """
    if not command_id:
        return fn()
    command_id = str(command_id)
    actor_oid = ObjectId(actor_id)
    db = get_db()
    key = {"command_id": command_id, "actor_id": actor_oid}

    # Verrouillage préalable en base (l'index unique MongoDB et _reservation_lock protègent la section critique).
    with _reservation_lock:
        stored = db.commands.find_one(key)
        if stored:
            if stored.get("action") != action:
                raise CommandConflict("Ce command_id a déjà été utilisé pour une autre action.")
            if stored.get("state") == "PENDING":
                raise CommandConflict("Cette commande est déjà en cours de traitement.")
            return stored["result_body"], stored["result_status"]
        try:
            db.commands.insert_one({
                "command_id": command_id,
                "actor_id": actor_oid,
                "action": action,
                "state": "PENDING",
                "created_at": datetime.now(timezone.utc),
            })
        except DuplicateKeyError:
            stored = db.commands.find_one(key)
            if stored:
                if stored.get("action") != action:
                    raise CommandConflict("Ce command_id a déjà été utilisé pour une autre action.")
                if stored.get("state") == "PENDING":
                    raise CommandConflict("Cette commande est déjà en cours de traitement.")
                return stored["result_body"], stored["result_status"]
            raise

    try:
        body, status = fn()
    except Exception:
        # Libérer la réservation PENDING si l'action métier a échoué avant résultat.
        try:
            db.commands.delete_one({**key, "state": "PENDING"})
        except Exception as cleanup_exc:
            _logger.warning("Nettoyage de la réservation idempotente PENDING en échec (%s) : %s", command_id, cleanup_exc)
        raise

    db.commands.update_one(
        key,
        {
            "$set": {
                "state": "DONE",
                "result_status": status,
                "result_body": body,
                "completed_at": datetime.now(timezone.utc),
            }
        },
    )
    return body, status
