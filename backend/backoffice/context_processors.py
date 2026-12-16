"""Contexte commun du back-office : menu actif, compteurs du menu, administrateur connecté et aide de chaque page."""

# Texte d'aide de chaque page : sous-titre + « À quoi sert cette page ? ». Écrit en langage simple, sans code technique.
PAGE_INFO = {
    "dashboard": {
        "section": "dashboard",
        "subtitle": "Ce qui demande votre attention aujourd'hui.",
        "help": [
            "Les 4 grandes cases du haut montrent ce qu'il y a à traiter : cliquez dessus pour y aller.",
            "Une case orange ou rouge signifie qu'une action vous attend ; une case grise signifie que tout est à jour.",
            "Plus bas : les chiffres du service, les dernières courses et l'état de l'application.",
        ],
    },
    "queue": {
        "section": "queue",
        "subtitle": "Les chauffeurs qui attendent une décision de votre part.",
        "help": [
            "Un chauffeur apparaît ici quand il a envoyé son dossier depuis l'application.",
            "Cliquez sur « Examiner » pour voir ses informations et ses photos, puis valider, refuser ou demander des compléments.",
            "Le chauffeur reçoit une notification dans l'application après chaque décision.",
        ],
    },
    "drivers": {
        "section": "drivers",
        "subtitle": "Tous les chauffeurs inscrits et l'état de leur dossier.",
        "help": [
            "« Dossier » indique où en est l'inscription du chauffeur (envoyé, validé, refusé…).",
            "« Courses » indique s'il peut recevoir des courses : il faut que le dossier soit validé et que le compte soit actif.",
            "« Suspendre » bloque temporairement le chauffeur ; « Réactiver » lui redonne l'accès.",
        ],
    },
    "driver_detail": {
        "section": "drivers",
        "subtitle": "Informations, véhicule, documents et décision pour ce chauffeur.",
        "help": [
            "Vérifiez les informations personnelles et le véhicule, puis ouvrez chaque document pour le contrôler.",
            "Pour valider le dossier, tous les documents doivent d'abord être approuvés.",
            "Si une information manque, utilisez « Demander des compléments » : le chauffeur pourra corriger et renvoyer.",
        ],
    },
    "documents": {
        "section": "documents",
        "subtitle": "Contrôlez les documents d'un chauffeur, un par un.",
        "help": [
            "Choisissez le chauffeur en haut, puis un document dans la liste de gauche.",
            "Regardez la photo ou le PDF, puis cliquez sur « Approuver » ou « Refuser » (un motif est alors obligatoire).",
            "Quand tous les documents sont approuvés, le bouton « Valider le dossier » devient disponible.",
        ],
    },
    "passengers": {
        "section": "passengers",
        "subtitle": "Les clients inscrits sur l'application.",
        "help": [
            "Cliquez sur un nom pour voir sa fiche.",
            "« Suspendre » demande un motif ; il est conservé dans le journal des actions.",
        ],
    },
    "passenger_detail": {
        "section": "passengers",
        "subtitle": "Informations du compte passager.",
        "help": [],
    },
    "rides": {
        "section": "rides",
        "subtitle": "Les 50 dernières courses, avec leur statut et leur montant.",
        "help": [
            "Utilisez les boutons du haut pour ne voir que les courses en cours, terminées ou annulées.",
            "« Exporter en CSV » (menu) télécharge toutes les courses pour Excel.",
        ],
    },
    "tickets": {
        "section": "tickets",
        "subtitle": "Les messages d'aide envoyés par les passagers et les chauffeurs.",
        "help": [
            "Chaque réclamation a une priorité et un statut (ouverte, en cours, résolue…).",
            "Cliquez sur « Traiter » pour répondre à la personne ou écrire une note interne que seule l'équipe voit.",
        ],
    },
    "ticket_detail": {
        "section": "tickets",
        "subtitle": "Répondez à la personne et mettez à jour le suivi.",
        "help": [
            "Une « note interne » n'est jamais visible par le passager ou le chauffeur.",
            "Changez le statut en « Résolue » quand le problème est réglé.",
        ],
    },
    "supervision": {
        "section": "supervision",
        "subtitle": "Vérifiez que l'application fonctionne et suivez les pannes.",
        "help": [
            "Chaque carte représente une partie de l'application (réservations, attribution, localisation, notifications).",
            "« Inconnu » veut dire qu'aucun contrôle n'a encore été reçu : ce n'est pas la même chose que « Opérationnel ».",
            "Un incident passe de « Ouvert » à « En cours » puis « Résolu ».",
        ],
    },
    "alerts": {
        "section": "alerts",
        "subtitle": "Les nouveautés à traiter : nouveaux chauffeurs, documents qui expirent, incidents.",
        "help": [
            "Les alertes non lues sont en jaune ; cliquez sur « Ouvrir » pour aller directement à la bonne page.",
            "« Tout marquer comme lu » vide le compteur du menu.",
        ],
    },
    "settings": {
        "section": "settings",
        "subtitle": "Sécurité du site, droits de chaque profil et historique des actions.",
        "help": [
            "Le journal enregistre qui a fait quoi et quand (validation d'un chauffeur, suspension, consultation d'un document…).",
            "Chaque profil (Accès complet, Support, Exploitation) ne voit et ne fait que ce qui lui est autorisé.",
        ],
    },
}


def admin_alerts(request):
    if not request.path.startswith("/backoffice/") or request.path.startswith("/backoffice/login"):
        return {}
    from persistence.repositories.notifications_repo import unread_admin_count
    match = getattr(request, "resolver_match", None)
    info = PAGE_INFO.get(getattr(match, "url_name", None) or "", {})
    session = getattr(request, "admin_session", None) or {}
    ctx = {
        "admin_unread_alerts": unread_admin_count(),
        "nav_section": info.get("section", ""),
        "page_subtitle": info.get("subtitle", ""),
        "page_help": info.get("help", []),
        "admin_user": {"name": session.get("name", "Administrateur"), "profile": session.get("profile", ""), "email": session.get("email", "")},
    }
    try:
        from persistence.mongodb import get_db
        ctx["nav_pending_dossiers"] = get_db().driver_profiles.count_documents({"application_status": "PENDING_REVIEW"})
    except Exception:
        ctx["nav_pending_dossiers"] = 0
    return ctx
