"""Accès MongoDB aux incidents techniques de supervision et alertes administrateur."""
from datetime import datetime, timezone
from persistence.mongodb import get_db
from persistence.repositories.admin_repo import log_audit_event

SERVICES = ["API et réservations", "Attribution", "Géolocalisation", "Notifications"]

def init_supervision_defaults():
    db = get_db()
    if db["technical_incidents"].count_documents({}) == 0:
        db["technical_incidents"].insert_one({
            "id": "INC-001",
            "name": "Échec de notifications push",
            "service": "Notifications",
            "severity": "Élevée",
            "status": "Ouvert",
            "detail": "Deux notifications non remises lors de la simulation de test.",
            "events": ["Détecté à 09:15 par la sonde d'arrière-plan"]
        })
        db["technical_incidents"].insert_one({
            "id": "INC-002",
            "name": "Position GPS ancienne",
            "service": "Géolocalisation",
            "severity": "Normale",
            "status": "En cours",
            "detail": "Délai de fraîcheur GPS supérieur à 45s sur un terminal de test.",
            "events": ["Détecté à 08:40", "Pris en charge à 08:45"]
        })
        
    if db["system_alerts"].count_documents({}) == 0:
        db["system_alerts"].insert_one({
            "id": "ALT-001",
            "kind": "document",
            "text": "Assurance de Nadia M. : expiration dans 7 jours",
            "target": "documents",
            "driver": "DRV-003",
            "read": False
        })
        db["system_alerts"].insert_one({
            "id": "ALT-002",
            "kind": "dossier",
            "text": "Dossier de Sami K. : pièce manquante (Assurance)",
            "target": "queue",
            "driver": "DRV-002",
            "read": False
        })
        db["system_alerts"].insert_one({
            "id": "ALT-003",
            "kind": "ticket",
            "text": "Nouvelle réclamation à traiter : REC-001",
            "target": "tickets",
            "ticket": "REC-001",
            "read": False
        })
        db["system_alerts"].insert_one({
            "id": "ALT-004",
            "kind": "incident",
            "text": "Échec de notifications push à examiner",
            "target": "supervision",
            "read": False
        })

def get_services_health():
    db = get_db()
    incidents = list(db["technical_incidents"].find({"status": {"$ne": "Résolu"}}))
    
    health = []
    for s in SERVICES:
        bad = any(i["service"] == s or (s == "API et réservations" and i["service"] == "Réservations") for i in incidents)
        health.append({
            "service": s,
            "status": "Dégradé" if bad else "Opérationnel",
            "active_incidents": sum(1 for i in incidents if i["service"] == s)
        })
    return health

def get_incidents(status_filter=None):
    db = get_db()
    q = {}
    if status_filter and status_filter != "Tous":
        q["status"] = status_filter
    items = list(db["technical_incidents"].find(q))
    for i in items:
        i["_id"] = str(i["_id"])
    return items

def get_incident_by_id(incident_id):
    db = get_db()
    item = db["technical_incidents"].find_one({"id": incident_id})
    if item:
        item["_id"] = str(item["_id"])
    return item

def create_incident(name, service, severity, detail):
    db = get_db()
    count = db["technical_incidents"].count_documents({}) + 1
    inc_id = f"INC-{count:03d}"
    now_str = datetime.now(timezone.utc).strftime("%d/%m/%Y à %H:%M")
    doc = {
        "id": inc_id,
        "name": name,
        "service": service,
        "severity": severity,
        "status": "Ouvert",
        "detail": detail,
        "events": [f"Détecté le {now_str}"]
    }
    db["technical_incidents"].insert_one(doc)
    add_system_alert("incident", f"Nouvel incident technique {inc_id} : {name}", "supervision")
    log_audit_event("Création incident technique", inc_id, f"{service} / {severity}")
    return doc

def update_incident_status(incident_id, new_status, reviewer="Admin"):
    db = get_db()
    inc = get_incident_by_id(incident_id)
    if not inc:
        return False, "Incident introuvable."
    now_str = datetime.now(timezone.utc).strftime("%d/%m/%Y à %H:%M")
    db["technical_incidents"].update_one(
        {"id": incident_id},
        {
            "$set": {"status": new_status},
            "$push": {"events": f"Statut passé à '{new_status}' par {reviewer} le {now_str}"}
        }
    )
    log_audit_event("Transition incident", incident_id, new_status, reviewer)
    return True, f"Incident {incident_id} passé à {new_status}."

def get_alerts(unread_only=False):
    db = get_db()
    q = {"read": False} if unread_only else {}
    items = list(db["system_alerts"].find(q))
    for a in items:
        a["_id"] = str(a["_id"])
    return items

def add_system_alert(kind, text, target="alerts", driver=None, ticket=None):
    db = get_db()
    count = db["system_alerts"].count_documents({}) + 1
    alert = {
        "id": f"ALT-{count:03d}",
        "kind": kind,
        "text": text,
        "target": target,
        "driver": driver,
        "ticket": ticket,
        "read": False
    }
    db["system_alerts"].insert_one(alert)
    return alert

def mark_alert_read(alert_id, is_read=True):
    db = get_db()
    db["system_alerts"].update_one({"id": alert_id}, {"$set": {"read": is_read}})

def mark_all_alerts_read():
    db = get_db()
    db["system_alerts"].update_many({}, {"$set": {"read": True}})
