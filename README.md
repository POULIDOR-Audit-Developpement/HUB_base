# HUB — Hub central POULIDOR

![version](https://img.shields.io/badge/version-3.133.1-blue)

Portail central du parc POULIDOR : **authentification SSO**, registre des applications,
messagerie, sauvegardes et administration. Toutes les applications du parc s'y
authentifient et y trouvent leurs services communs — l'alternative légère et maîtrisée
à Keycloak/Authentik.

**Stack :** FastAPI (async, SQLAlchemy 2) · PostgreSQL 16 · Frontend vanilla JS
(Bootstrap 5, ECharts — servi tel quel, sans build) · Docker Compose

---

## Ce que fait le Hub

- **Authentification SSO** — tokens JWT signés **RS256** (clés asymétriques RSA), JWKS
  public que les apps vérifient sans couplage. Trousseau multi-clés avec **rotation sans
  rupture** et révocation (overlap 24 h), TOTP self-service pour la récupération de mot
  de passe.
- **Provider OIDC complet** — discovery (`/.well-known/openid-configuration`), authorize /
  token / userinfo / refresh, back-channel logout, SLO poste partagé : le Hub sert de
  fournisseur d'identité pour des apps externes (Vikunja, Grafana…).
- **Registre des applications** — enregistrement des apps, rôles par app (Viewer →
  Admin), catégories, favoris, sync avec Docker.
- **Interop M2M** — service accounts scopés par app, découverte de services, catalogue
  d'endpoints, outbox avec retry (livraison garantie des messages inter-apps).
- **Messagerie & notifications** — messages ciblés ou broadcast, templates,
  planification + flux **SSE** temps réel par utilisateur.
- **Sauvegardes** — backup ZIP par application (planification cron, mot de passe,
  quiesce DB) et **snapshots complets chiffrés du Hub** (pg_dump + secrets + config),
  export S3/MinIO optionnel, restauration bare-metal.
- **Santé & pilotage** — health checks des apps, vérification de compatibilité socle,
  scan du socket Docker, audit (logs, sessions actives, KPIs d'usage), **centre de
  mises à jour** : Hub, socle et applications mis à jour par le moteur de la station,
  avec plan confirmé, journal en direct et retours arrière.
- **Atelier & déploiement** — cycle atelier (workshop) pilotable depuis l'UI, déploiement
  d'apps depuis un repo Git, installation depuis le catalogue GitHub en une transaction
  serveur.
- **Réseau & sécurité** — PKI interne auto-générée (HTTPS dual-stack :80/:443), serveur
  **WireGuard VPN** intégré, whitelist réseaux, allocation de ports et sous-réseaux apps.

## Place dans le parc

```mermaid
flowchart LR
    hubctl["hubctl<br/>(pilotage)"] -->|"init · update · vault"| API["Hub API"]
    APP["Applications<br/>(APPS/)"] -->|"JWT · JWKS<br/>M2M · SSE"| API
    OIDC["Apps externes"] -->|"OIDC"| API
    API --- DB[("PostgreSQL")]
    UI["Portail web<br/>(vanilla JS)"] --> API
```

- Les apps vérifient les tokens avec le JWKS public (`/api/auth/.well-known/jwks.json`)
  — zéro secret partagé, une app compromise ne peut pas forger de tokens.
- Le parc se pilote via [`Hubctl`](https://github.com/poulidor-hub/hubctl)
  ; le design system servi aux apps vient de
  [`HUBCSS`](https://github.com/poulidor-hub/HUBCSS).
- Dépôts voisins : [HUBsocle](https://github.com/poulidor-hub/HUBsocle) ·
  [HUBapp-template](https://github.com/poulidor-hub/HUBapp-template) ·
  [hub-mcp](https://github.com/POULIDOR-Audit-Developpement/hub-mcp)

## Démarrage

### Installation tout-en-un (recommandée)

```bash
sudo ./install.sh                 # auto : secrets générés, .env chmod 600, compose up + healthcheck
# variantes : --interactive | --profile client.json (voir docs/hub-profile.example.json)
```

Le script affiche l'URL du Hub et le mot de passe admin auto-généré. Depuis la racine du
parc, l'équivalent est `./hubctl init`.

### Opérations courantes

```bash
make build        # construire les images
make up-prod      # démarrer (compose + override si présent)
make up-dev       # démarrer en mode dev (reload, logs verbeux)
make logs         # suivre les logs
make test         # suite de tests (parallèle, SQLite en mémoire)
make test-docker  # tests sur stack compose isolée (-p pouly-test)
make db-pgss-enable # créer l'extension pg_stat_statements (1 fois, idempotent)
```

### Observabilité PostgreSQL (`pg_stat_statements`)

La bibliothèque est préchargée par le service `db` (`shared_preload_libraries`,
profil mémoire du compose). L'extension doit être créée une fois par base :
`make db-pgss-enable` — à exécuter une fois sur les déploiements existants après
mise à jour (aucun dossier initdb n'est monté : il ne tourne que sur volume neuf).
Analyse : `SELECT query, calls, total_exec_time FROM pg_stat_statements ORDER BY total_exec_time DESC LIMIT 10;`

> Le Hub doit être démarré **avant** les applications. Prérequis : Docker ≥ 24, 2 Go RAM
> (détail dans `docs/GUIDE_INSTALLATION.md`).

## Configuration

Toute la configuration passe par `.env` (voir `.env.example`) : PostgreSQL, admin,
ports, JWT, PKI, OIDC, rétentions, réseau Docker (pool sous-réseaux apps), sync Docker…
Les secrets runtime vivent dans `secrets/` (gitignoré) ; la PKI est générée au premier
boot (`hub/pki.py`).

## Structure

```
HUB_base/
├── hub/            ← Backend FastAPI : app/, routes/ (33 routeurs), migrations/, tests/
├── frontend/       ← SPA vanilla JS servie par nginx (public/, js/modules/)
├── docs/           ← Guides : installation, admin, architecture, HTTPS, cahier des charges
├── scripts/        ← gen-secrets.sh, migration secrets legacy
├── secrets/        ← clés JWT + service accounts (gitignoré)
├── certs/          ← PKI interne (CA + cert serveur, générés au 1er boot)
└── storage/        ← backups applicatifs + snapshots du Hub
```

## Pour aller plus loin

| Document | Contenu |
|----------|---------|
| [`INTEGRATION.md`](INTEGRATION.md) | **Guide d'intégration des apps** (JWT, M2M, OIDC) — servi aussi via `/api/docs/integration` |
| [`docs/GUIDE_ADMIN.md`](docs/GUIDE_ADMIN.md) | Opérations courantes : utilisateurs, rôles, apps |
| [`docs/GUIDE_INSTALLATION.md`](docs/GUIDE_INSTALLATION.md) | Installation détaillée sur serveur client |
| [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) | Architecture interne (nginx, API, DB) |
| [`docs/HTTPS.md`](docs/HTTPS.md) | HTTPS dual-stack, CA interne, permissions clés |
| [`docs/CAHIER_DES_CHARGES.md`](docs/CAHIER_DES_CHARGES.md) | Spécification fonctionnelle complète |
| [`BACKUP.md`](BACKUP.md) | Système de snapshots complets (contenu, S3, restauration) |
| [`SECURITY_AUDIT.md`](SECURITY_AUDIT.md) | Audit de sécurité HUB + template |
| [`how2endpoint.md`](how2endpoint.md) | Déclarer ses endpoints métier au Discovery Explorer |

## Mise à jour

Ce dépôt est publié en open source sur [poulidor-hub](https://github.com/poulidor-hub/HUB) ;
l'organisation `POULIDOR-Audit-Developpement` (privée) reste la source de vérité du parc.

Un déploiement client (clone du méta-repo
[POULIDOR](https://github.com/poulidor-hub/POULIDOR) avec ses sous-modules) se met à
jour à sa racine :

```bash
git fetch upstream
git merge --ff-only upstream/main
git submodule update --init --recursive
```

— et ne pousse jamais vers le public : il est en lecture seule pour les clients
(GitHub le garantit). Un déploiement standalone de ce dépôt seul fait de même, avec
`origin` renommé `upstream`.

## Versionnage

`VERSION` fait foi (actuellement 3.133.1), synchronisée dans le frontend par
`sync_version.py`. Historique : [`CHANGELOG.md`](CHANGELOG.md).

---

Distribué sous licence **GNU AGPLv3** — voir [`LICENSE`](LICENSE). Le nom « HUB » et les logos ne sont pas couverts par la licence (politique de marque du méta-repo POULIDOR).
