# Koursa — Frontend Site Admin (`admin-web/`)

Couche d'interface web du back-office Koursa, **strictement séparée** du backend API (`backend/`) et des applications mobiles (`mobile/`).

## Contenu

- `templates/backoffice/` : gabarits HTML Django du portail d'exploitation (connexion 2FA, tableau de bord, file KYC, chauffeurs, passagers, courses & détail, réclamations, tickets, supervision, alertes, paramètres).
- `static/backoffice/` : feuille de styles `koursa-admin.css` (synchronisée depuis `design-tokens/tokens.json`) et ressources visuelles officielles Koursa (`branding/`).

## Intégration

Le backend Django (`backend/config/settings.py`) pointe vers ce dossier via :
- `ADMIN_FRONTEND_DIR = PROJECT_ROOT / "admin-web"`
- `TEMPLATES[0]["DIRS"]` → `admin-web/templates`
- `STATICFILES_DIRS` → `admin-web/static`

## Synchronisation Design Tokens

```bash
python design-tokens/sync_tokens.py --check
```
