"""Accès MongoDB aux tickets de réclamation et à la messagerie support."""
from datetime import datetime, timezone
from persistence.mongodb import get_db
from persistence.repositories.admin_repo import log_audit_event

CATEGORIES = [
    "Montant déclaré",
    "Comportement",
    "Retard",
    "Trajet",
    "Notification",
    "Autre problème"
]

PRIORITIES = ["Faible", "Normale", "Élevée", "Urgente"]
STATUSES = ["Ouverte", "En cours", "En attente de réponse", "Résolue", "Clôturée"]

def init_support_defaults():
    db = get_db()
    col = db["complaints"]
    if col.count_documents({}) == 0:
        now_str = datetime.now(timezone.utc).strftime("%d/%m/%Y à %H:%M")
        col.insert_one({
            "id": "REC-001",
            "author": "Amira",
            "role": "Passager",
            "user_id": "P-001",
            "ride": "TM-001",
            "category": "Montant déclaré",
            "description": "Je souhaite vérifier le montant déclaré pour ma course.",
            "priority": "Normale",
            "status": "Ouverte",
            "owner": "Non attribué",
            "created": now_str,
            "resolved": None,
            "attachments": ["recu-fictif.txt"],
            "messages": [
                {
                    "author": "Amira · Passager",
                    "text": "Le montant déclaré au compteur ne correspond pas à ce qui a été convenu.",
                    "internal": False,
                    "time": now_str
                }
            ],
            "history": [f"Ticket ouvert le {now_str}"]
        })
        col.insert_one({
            "id": "REC-002",
            "author": "Hatem B.",
            "role": "Chauffeur",
            "user_id": "DRV-001",
            "ride": None,
            "category": "Notification",
            "description": "Je n'ai pas reçu une notification de nouvelle offre aux heures de pointe.",
            "priority": "Élevée",
            "status": "En cours",
            "owner": "Admin démo",
            "created": now_str,
            "resolved": None,
            "attachments": [],
            "messages": [],
            "history": [f"Ticket ouvert le {now_str}"]
        })

def create_ticket(author, role, description, category="Autre problème", ride=None, user_id=""):
    db = get_db()
    col = db["complaints"]
    count = col.count_documents({}) + 1
    ticket_id = f"REC-{count:03d}"
    now_str = datetime.now(timezone.utc).strftime("%d/%m/%Y à %H:%M")
    
    ticket = {
        "id": ticket_id,
        "author": author,
        "role": role,
        "user_id": user_id,
        "ride": ride,
        "category": category,
        "description": description,
        "priority": "Normale",
        "status": "Ouverte",
        "owner": "Non attribué",
        "created": now_str,
        "resolved": None,
        "attachments": [],
        "messages": [
            {
                "author": f"{author} · {role}",
                "text": description,
                "internal": False,
                "time": now_str
            }
        ],
        "history": [f"Signalement reçu le {now_str}"]
    }
    col.insert_one(ticket)
    log_audit_event("Ouverture de réclamation", ticket_id, description, author)
    return ticket

def get_all_tickets(filter_status=None, query=None):
    db = get_db()
    col = db["complaints"]
    q = {}
    if filter_status and filter_status != "Tous les statuts":
        q["status"] = filter_status
    tickets = list(col.find(q))
    for t in tickets:
        t["_id"] = str(t["_id"])
    if query:
        query_lower = query.lower()
        tickets = [t for t in tickets if query_lower in t["id"].lower() or query_lower in t.get("author", "").lower() or query_lower in t.get("category", "").lower() or query_lower in t.get("description", "").lower()]
    return tickets

def get_ticket_by_id(ticket_id):
    db = get_db()
    ticket = db["complaints"].find_one({"id": ticket_id})
    if ticket:
        ticket["_id"] = str(ticket["_id"])
    return ticket

def get_user_tickets(user_id=None, author_name=None):
    db = get_db()
    q = {}
    if user_id:
        q["user_id"] = user_id
    elif author_name:
        q["author"] = author_name
    tickets = list(db["complaints"].find(q))
    for t in tickets:
        t["_id"] = str(t["_id"])
        # Filtrer les notes internes pour l'utilisateur mobile !
        t["messages"] = [m for m in t.get("messages", []) if not m.get("internal", False)]
    return tickets

def add_ticket_message(ticket_id, author, text, internal=False):
    db = get_db()
    ticket = get_ticket_by_id(ticket_id)
    if not ticket:
        return False, "Ticket introuvable."
    if ticket["status"] == "Clôturée":
        return False, "Ce ticket est clôturé. Rouvrez-le pour répondre."
        
    now_str = datetime.now(timezone.utc).strftime("%d/%m/%Y à %H:%M")
    new_message = {
        "author": author,
        "text": text,
        "internal": bool(internal),
        "time": now_str
    }
    
    update_data = {
        "$push": {
            "messages": new_message,
            "history": f"{'Note interne' if internal else 'Réponse publique'} ajoutée par {author} le {now_str}"
        }
    }
    if not internal and ticket["status"] == "Ouverte":
        update_data["$set"] = {"status": "En cours"}
        
    db["complaints"].update_one({"id": ticket_id}, update_data)
    log_audit_event("Ajout message réclamation", ticket_id, "Note interne" if internal else "Réponse publique", author)
    return True, "Message ajouté."

def update_ticket_status(ticket_id, status=None, priority=None, owner=None, reviewer="Admin"):
    db = get_db()
    ticket = get_ticket_by_id(ticket_id)
    if not ticket:
        return False, "Ticket introuvable."
        
    now_str = datetime.now(timezone.utc).strftime("%d/%m/%Y à %H:%M")
    sets = {}
    if status:
        sets["status"] = status
        if status in ["Résolue", "Clôturée"]:
            sets["resolved"] = now_str
        else:
            sets["resolved"] = None
    if priority:
        sets["priority"] = priority
    if owner:
        sets["owner"] = owner
        
    history_entry = f"Mise à jour par {reviewer} : {status or ''} {priority or ''} {owner or ''}".strip()
    db["complaints"].update_one({"id": ticket_id}, {
        "$set": sets,
        "$push": {"history": history_entry}
    })
    log_audit_event("Mise à jour ticket", ticket_id, f"{status} - {owner}", reviewer)
    return True, "Ticket mis à jour."
