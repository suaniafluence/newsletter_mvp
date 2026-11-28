# Newsletter Studio — application multi-utilisateurs

Application web (FastAPI + PostgreSQL) qui transforme un dossier d'actualités Google Drive
en newsletter illustrée par l'IA, toujours **en brouillon** avant l'envoi définitif.

```
Drive (dossier actus) ─┐
Recherche web (Serper) ┼─► LLM (ChatGPT Business via Codex | API | LLM local) ─► Brouillon (texte + images IA)
                       │                                                            │ relecture / édition / test
HubSpot (prospects) ───┴────────────────────────────► Contacts ──► Envoi : SMTP perso ou Mailchimp
```

## Fonctionnalités

| Besoin | Implémentation |
|---|---|
| Comptes multi-utilisateurs | Inscription, vérification d'e-mail, mot de passe oublié via le **SMTP du serveur** (`SYSTEM_SMTP_*`) |
| Isolation | Toutes les tables portent `user_id`, chaque requête filtre dessus ; secrets chiffrés (Fernet) ; un `CODEX_HOME` par utilisateur |
| Dossier d'actualités | Dossier Google Drive partagé avec le compte de service ; Docs, PDF, TXT, MD lus. Export du brouillon vers Drive possible |
| LLM | `codex` (compte ChatGPT de l'utilisateur), `api` (toute API compatible OpenAI), `instance` (votre LLM local, réservé aux e-mails de `DEFAULT_LLM_ALLOWED_EMAILS`) |
| Images IA | Codex `$imagegen` (abonnement ChatGPT) ou API Images OpenAI (`gpt-image-1`) |
| Liaison ChatGPT Business | Bouton « Associer » → `codex login --device-auth` → code à 8 caractères à saisir sur auth.openai.com |
| SDK Codex | `codex_bridge/` (`@openai/codex-sdk` 0.172.0, qui embarque la CLI), installé dans l'image Docker |
| Prospects ciblés | Import HubSpot par liste ou étape du cycle de vie (opt-out exclus) ; trace de l'envoi dans la timeline du contact |
| Envoi | SMTP personnel (Gmail/Workspace, OVH…) ou Mailchimp ; confirmation « ENVOYER » obligatoire ; lien de désinscription + `List-Unsubscribe` |
| Automatisation | 1 à 7 fois par semaine, à l'heure choisie ; crée un **brouillon** et prévient par e-mail, n'envoie jamais seul |
| Main laissée à l'utilisateur | Création manuelle (page blanche ou IA), édition section par section, régénération d'images, e-mail de test |

## Lancer en local

```powershell
python -m venv .venv-app
.\.venv-app\Scripts\pip install -e ".[app,dev]"
cd codex_bridge; npm ci; cd ..
$env:DATABASE_URL="sqlite:///./var/dev.db"; $env:REQUIRE_EMAIL_VERIFICATION="false"; $env:DATA_DIR="./var"
.\.venv-app\Scripts\uvicorn newsletter_app.web:app --reload
```

Tests : `python -m unittest discover tests`.

## Déploiement Kubernetes (serveur de prod)

1. **Base PostgreSQL** (sur votre instance existante) :
   ```sql
   CREATE USER newsletter WITH PASSWORD '...';
   CREATE DATABASE newsletter OWNER newsletter;
   ```
   Les tables sont créées au démarrage de l'application.
2. **Image** : `docker build -t <registre>/newsletter-studio:1.0.0 . && docker push <registre>/newsletter-studio:1.0.0`
   (sur k3s sans registre : `docker save … | sudo k3s ctr images import -`).
3. **Secrets** : copier `k8s/secret.example.yaml` en `k8s/secret.yaml`, remplir (`DATABASE_URL`, `APP_SECRET_KEY`,
   SMTP, Serper, JSON du compte de service Google), puis `kubectl apply -f k8s/secret.yaml`.
4. **Configuration** : adapter `k8s/configmap.yaml` (domaine, SMTP, URL Ollama), `k8s/ingress.yaml`
   (classe d'ingress, cert-manager) et le registre dans `k8s/kustomization.yaml`.
5. `kubectl apply -k k8s/`

> `APP_SECRET_KEY` chiffre les clés des utilisateurs : ne la changez pas après la mise en service.

## Google Drive

1. Console Google Cloud → activer **Google Drive API** → créer un compte de service → clé JSON.
2. Chaque utilisateur partage son dossier « Actualités » avec l'e-mail du compte de service (droit Éditeur
   pour l'export des brouillons) et colle l'ID du dossier dans Réglages → Sources.

## ChatGPT Business

* L'administrateur de l'espace ChatGPT Business doit autoriser Codex et la **connexion par code d'appareil**.
* Chaque utilisateur associe **son propre** compte ; les identifiants restent dans `/data/codex/<id>`.
* Les **Projets ChatGPT** n'ont pas d'API publique : impossible d'y lire ou d'y déposer des fichiers
  depuis l'application. Le dossier Drive joue ce rôle (et peut aussi être connecté à ChatGPT côté utilisateur).

## Conformité (prospection B2B)

Adresse postale obligatoire dans le pied de page, lien et en-tête de désinscription, contacts désinscrits
ou en opt-out HubSpot exclus automatiquement.
