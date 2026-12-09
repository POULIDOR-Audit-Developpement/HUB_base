# POULIDOR Hub — Guide d'administration

Opérations courantes pour gérer le Hub et ses applications au quotidien.

---

## Gestion des utilisateurs

### Ajouter un utilisateur

1. **Administration → Utilisateurs → Ajouter**
2. Saisir identifiant, mot de passe, email
3. Choisir un rôle : **Admin**, **Manager**, **User**, **Viewer**
4. Optionnel : assigner à une ou plusieurs applications

**Opérations en masse :**
- **Importer CSV** : le bouton `⋮` → Importer depuis CSV permet de créer des dizaines d'utilisateurs d'un coup
- **Assigner des rôles** : sélectionner plusieurs utilisateurs → `⋮` → Assigner des rôles

### Profils d'accès

Un profil est un **modèle de rôles** applicable en un clic.

1. **Administration → Utilisateurs → Profils → Nouveau profil**
2. Définir un nom (ex : "Cadre", "Agent terrain")
3. Sélectionner les applications et rôles associés
4. Appliquer le profil aux utilisateurs dans leur fiche

### Groupes d'utilisateurs et droits

Les **droits** sont des préférences attribuées par les administrateurs et transmises aux applications au login — l'utilisateur ne les voit pas.

1. **Déclarer un droit** : Préférences → Catégories → Nouvelle préférence → Attribution « Droit (admin) ». Lier les applications concernées (renseignement pour les admins : le droit est envoyé à toutes les applications dans le jeton). Un droit est toujours cumulable.
2. **Créer un groupe** : Préférences → Groupes → Nouveau groupe. Le groupe porte un tag (son slug, envoyé aux applications dans le jeton) et un panier de droits. Après la création, la fenêtre « Membres » s'ouvre directement.
3. **Gérer les membres** : bouton « personne + » sur la ligne du groupe (cocher pour ajouter, décocher pour retirer).
4. **Attribuer un droit à une personne** : Préférences → Utilisateurs → Modifier → bloc « Droits attribués (admin) ». Les droits hérités d'un groupe y sont affichés mais verrouillés : on les change dans le groupe.

**Quand ça s'applique** : à la prochaine ouverture de l'application depuis le portail, ou au prochain renouvellement du jeton (8 h au plus). « Révoquer les sessions » (fiche utilisateur) empêche le renouvellement ; un jeton déjà émis reste valable jusqu'à expiration.

**Limites connues** : l'export/import d'environnement et le coffre `hubctl` n'emportent ni les préférences, ni les profils, ni les groupes — les snapshots PRA, oui. L'attribution d'une catégorie (Libre ↔ Droit) est figée dès qu'elle est utilisée.

### Supprimer / désactiver un utilisateur

1. Table des utilisateurs → bouton crayon sur la ligne → **Désactiver**
2. L'utilisateur ne peut plus se connecter mais ses données sont conservées

---

## Gestion des applications

### Ajouter une application

1. Déployez l'app sur le serveur (voir GUIDE_INSTALLATION.md)
2. L'app s'auto-enregistre → elle apparaît en **En attente** dans Admin → Applications
3. **Approuver** : bouton ✓ pour passer en Actif
4. **Rejeter** : bouton ✗ (avec motif)

### Application inactive (maintenance)

Si un conteneur Docker est arrêté, le Hub le détecte automatiquement (`DOCKER_SYNC_INTERVAL=300`) et passe l'app en **Inactive**. Elle réapparaît active dès que le conteneur redémarre.

### Supprimer une application

1. **Administration → Applications → bouton ✗**
2. ⚠️ Supprime aussi le service account associé
3. Les backups existants sont conservés

### Réparation automatique des identifiants M2M

Quand une application approuvée est en impasse M2M — refus répétés au jeton
(`M2M_AUTOHEAL_MIN_REFUSALS=3`), identifiants orphelins ou invalidés — le Hub peut
la réparer seul : il fait tourner le secret du **compte de service propriétaire** de
l'application, pousse les nouveaux identifiants **dans le conteneur** (transport
chiffré, jamais affichés ni journalisés), attend que l'application les adopte et,
si elle ne le fait pas dans le délai (`M2M_AUTOHEAL_ADOPT_TIMEOUT_S=420`), la
redémarre quand `M2M_AUTOHEAL_RESTART=true`. Une réparation interrompue reprend
sans seconde rotation ; au-delà de 3 réparations en 24 h, le Hub abandonne et
alerte jusqu'au réarmement.

**Déclenchement** : automatique quand `M2M_AUTOHEAL_ENABLED=true` (interrupteur,
`false` par défaut — une rotation de secret et une exécution dans un conteneur ne
s'activent pas sans décision de l'exploitant), ou manuel par un admin :

```bash
curl -X POST http://<IP_HUB>:8000/api/apps/<slug>/m2m-heal -H "Authorization: Bearer <jeton admin>"
curl -X POST http://<IP_HUB>:8000/api/apps/<slug>/m2m-heal-reset -H "Authorization: Bearer <jeton admin>"  # efface l'état et l'abandon
```

**Traçage** : entrées d'audit `m2m_heal_*`, alerte « Identifiants M2M orphelins »,
événement SSE vers les admins. Espacement global de 10 s entre réparations.

**Préconditions et limites** : l'app doit être `approved`, locale, hors atelier,
avec un compte propriétaire canonique unique et actif (deux comptes homonymes →
refus `owner_ambiguous` : dédoublonnez les comptes de service). Une app dont le
socle est antérieur à 2.46 ne relit le fichier d'identifiants qu'à sa tentative de
ré-inscription : activez `M2M_AUTOHEAL_RESTART` ou redémarrez son conteneur après
la poussée. Un ré-enregistrement réussi met à jour la fiche (version) mais ne
réarme pas le drapeau **Active** si le scanner l'avait désactivée — basculez-la
depuis **Administration → Applications**.

### Régénérer le secret d'un compte de service (secours manuel)

Une application ne peut réinscrire ou modifier sa fiche qu'avec le jeton de son
compte de service (M2M). Si elle a perdu ses identifiants M2M et que la
réparation automatique n'est pas disponible, le Hub lui répond
`401 — Token M2M requis pour réinscrire cette application` :

1. **Administration → Comptes de service** (outil « Service Accounts ») → bouton **Régénérer le secret** sur la ligne du compte de l'application
2. ⚠️ L'ancien secret est immédiatement invalidé ; le nouveau n'est affiché qu'une fois
3. Placer `M2M_CLIENT_ID` et `M2M_CLIENT_SECRET` dans l'environnement de l'application, **supprimer son cache d'identifiants** (`APPS/<slug>/backend/storage/.hub_credentials` : le socle le lit avant l'environnement), puis recréer son conteneur (`docker compose up -d`)

Parcours détaillé : « 401 — Token M2M requis pour réinscrire cette application »
dans `GUIDE_INSTALLATION.md` (Résolution de problèmes).

**Repérer l'app en cause** : dans **Audit & Suivi**, onglet **Erreurs**, le nom de
l'app (son slug) figure dans la colonne **App Source** des lignes d'erreur `401`
d'une ré-inscription refusée. Si les refus se répètent sans que l'app retrouve
ses identifiants, le Hub peut déclarer une impasse (à partir de
`M2M_AUTOHEAL_MIN_REFUSALS=3` refus). Une impasse non résolue 10 minutes après le
premier refus (`M2M_AUTOHEAL_ALERT_AFTER_S=600`) déclenche l'alerte
**« Identifiants M2M orphelins »** (priorité Warning, une par app). L'alerte n'est
émise qu'une fois par impasse, sans notification de résolution ; elle peut
re-sonner après un redémarrage du Hub ou pour une nouvelle impasse. Les
applications distantes et les ateliers (`{slug}-ws`) ne déclenchent pas cette
alerte : seule une app approuvée, ni distante ni atelier, peut être déclarée en
impasse.

**Vérifier d'abord l'échec au jeton** : l'alerte ne suffit pas à elle seule à
imposer la régénération. Dans **Audit & Suivi**, onglet **Erreurs**, filtrer le
chemin `/api/auth/token` : la colonne **Utilisateur** y indique l'identifiant
tenté (badge « M2M tenté »). L'impasse n'est avérée que si le compte de service
propriétaire de l'app échoue bien à obtenir un jeton — c'est alors, et seulement
alors, que la régénération ci-dessus s'impose. Un jeton M2M vit 60 minutes par
défaut (`M2M_ACCESS_TOKEN_EXPIRE_MINUTES`) : une app saine peut donc paraître
orpheline jusqu'à une heure si un tiers envoie des ré-inscriptions sans jeton
pour son slug (stack doublon, conteneur quelconque du réseau) — et régénérer son
secret casserait une app saine.

**Cas des ateliers** (`{slug}-ws`) : si la fiche Hub d'un atelier est devenue
fantôme (fiche restée en place après un teardown raté, atelier recréé sans
cache d'identifiants → 401 en boucle), **recréer l'atelier suffit** : la
création purge automatiquement toute fiche `{slug}-ws` résiduelle au registre
avant le démarrage (via hubctl ou l'UI Hub) et l'atelier obtient une
inscription M2M fraîche avec des credentials neufs — plus aucune action admin
nécessaire. Symétriquement, la suppression d'un atelier purge la fiche ;
si elle a été dégradée, elle le sera à la recréation.

### Pool de ports

Le Hub alloue automatiquement les ports des nouvelles apps (frontend + API) depuis des plages définies :

```env
APP_PORT_API_START=9000    APP_PORT_API_END=9499
APP_PORT_FRONTEND_START=4200  APP_PORT_FRONTEND_END=4699
```

Voir l'état du pool : **Administration → Pool de ports**

---

## Sauvegardes

### Sauvegarde automatique (planifiée)

1. **Administration → Sauvegardes**
2. Par application : cliquer sur le bouton de configuration
3. Définir :
   - **Mode** : `scheduled` (planifié) ou `manual` (à la demande)
   - **Cron** : expression cron (ex : `0 2 * * *` = tous les jours à 2h)
   - **Rétention** : nombre de backups à conserver

### Sauvegarde manuelle

Depuis l'application distante (M2M) :

```bash
curl -X POST http://<IP_HUB>:8000/api/apps/mon-app/backup \
  -H "Authorization: Bearer <M2M_TOKEN>" \
  -F "file=@backup.zip"
```

### Restaurer

1. **Administration → Sauvegardes → bouton ↺ sur l'app**
2. Sélectionner le backup à restaurer
3. ⚠️ La restauration avec `clear_existing=true` **efface toutes les données existantes**

### Exporter un backup (chiffré)

1. **Administration → Sauvegardes → Export**
2. Le fichier `.encrypted` ne peut être déchiffré qu'avec la clé RSA du Hub

### Snapshot système

Un snapshot sauvegarde la configuration du Hub (applications, service accounts, utilisateurs) :

1. **Administration → Sauvegardes → Snapshots → Créer maintenant**
2. Configurer la rétention et le cron pour automatiser

---

## Audit et monitoring

### Tableau de bord audit

**Hub → Audit & Suivi** offre une vue complète :

| Onglet | Contenu |
|---|---|
| Vue d'ensemble | KPIs (accès, utilisateurs), alertes, sessions actives |
| Par application | Stats par app, top utilisateurs, accès récents |
| Logs détaillés | Recherche par action, app, utilisateur, IP |
| Sessions | Historique des connexions/déconnexions |
| Erreurs | Erreurs HTTP (401, 403, 500...) avec filtres |

### Alertes

Les alertes remontent :
- Tentatives d'accès non authentifiées (401)
- Accès refusés (403)
- Erreurs serveur (500)

Configurer la rétention :

```env
AUDIT_RETENTION_DAYS=90    # logs d'audit
ERROR_RETENTION_DAYS=30    # logs d'erreurs
```

### Santé des applications

**Hub → Apps (icône cœur)** : état de toutes les apps, bouton rafraîchir.

---

## Messagerie interne

### Envoyer un message global

1. **Messages → Nouveau**
2. Cible : **Tous les utilisateurs** ou utilisateurs spécifiques
3. Priorité : Info / Warning / Urgent
4. Expiration : définir une date ou "Sans expiration"

Les messages apparaissent dans le Hub (cloche de notification) et dans chaque application.

### Messages depuis une application

Les apps peuvent envoyer des messages via leur service account M2M. Voir la doc `HUB_MESSAGES.md` pour l'intégration développeur.

---

## VPN WireGuard — Serveur (accès distant)

Le HUB agit comme **serveur WireGuard**, permettant aux utilisateurs HUB
de se connecter au HUB et à ses applications à distance via un tunnel VPN
chiffré (split tunnel : seul le trafic local au HUB passe par le VPN).

### 1. Initialisation du serveur

1. **Administration → VPN**
2. Saisir l'**endpoint public** du serveur (IP publique ou nom de domaine)
3. Cliquer **Initialiser**
4. La clé privée du serveur est générée automatiquement, la config
   `wg0.conf` est créée.

### 2. Ajout de peers (utilisateurs)

1. Dans l'onglet VPN, cliquer **Ajouter un peer**
2. Sélectionner un **utilisateur HUB** dans la liste déroulante
3. Saisir un **nom de device** (ex : « iPhone de Paul », « PC maison »)
4. Valider — le peer est créé avec une paire de clés WireGuard

### 3. Distribution de la configuration

Pour chaque peer créé :
- **Télécharger le .conf** : bouton 📥 — fichier prêt à importer dans
  l'application WireGuard du device
- **Scanner le QR code** : bouton 📱 — affiche un QR code importable
  directement depuis l'app mobile WireGuard

### 4. Activation du serveur

1. Basculer le **toggle VPN** sur ON dans l'interface admin
2. Exécuter la synchronisation côté hôte :
   ```bash
   hubctl vpn sync
   ```
   Cette commande applique la configuration et démarre le conteneur
   `wireguard-server`.

Cycle OFF/ON et réparation (≥ 3.62.4) :

- La **désactivation** (toggle OFF) supprime `wg0.conf` du serveur ; les
  clés et les peers restent intacts en base.
- La **réactivation** (toggle ON) régénère automatiquement `wg0.conf`
  si elle est absente. En état résiduel (activé + conf absente), la page
  VPN affiche une alerte avec un bouton **Réparer**.
- Après un **redémarrage du poste hôte**, le conteneur ne redémarre pas
  seul (choix de design : pas de conteneur qui tourne à vide) — exécuter
  `hubctl vpn sync`.

### 5. Ouverture du port firewall

Le serveur WireGuard écoute sur le port **51820/udp**. Ouvrir ce port
dans le firewall/pare-feu du serveur HUB :

```bash
# Exemple avec ufw
sudo ufw allow 51820/udp
```

> ⚠️ Le port 51820/udp est le seul port exposé sur Internet.
> L'accès aux apps et au dashboard HUB se fait exclusivement via le tunnel VPN.

---

## Commandes utiles (terminal)

```bash
# État des services
docker compose ps

# Logs en direct
docker compose logs -f hub-api

# Logs d'un service spécifique
docker compose logs hub-frontend
docker compose logs db

# Redémarrer après modification du .env
docker compose down && docker compose up -d

# Arrêter proprement
docker compose down

# Mise à jour
git pull && docker compose up -d --build

# Accéder au shell du conteneur
docker compose exec hub-api bash

# Sauvegarde manuelle de la DB
docker compose exec db pg_dump -U hubadmin hub_auth > backup_$(date +%Y%m%d).sql
```

---

## Mettre à jour une application depuis le Hub

Depuis la fiche d'une application (ou la liste des apps), le bouton **« Mettre à
jour »** déclenche une mise à jour pilotée par le **moteur de mise à jour** de la
station (`hubctl-update.service`) :

1. **Plan** : le Hub affiche ce que le moteur va faire — version actuelle →
   version cible, clés du `.env` ajoutées / retirées / à saisir
   (`missing_required`), socle requis, avertissements (ex. base non postgres),
   éventuelles étapes hôte requises.
2. **Confirmation** : boutons **Approuver** (muni des valeurs demandées le cas
   échéant) ou **Annuler**. La modale de plan ne se ferme pas sans décision.
3. **Exécution** : les étapes défilent en direct (identité, contrôles,
   récupération, socle, configuration, construction, images, étapes hôte, point
   de restauration, bascule), journal consultable à la volée.
4. **Porte de santé** : le verdict (`updated` / `failed` / `rolled_back` — la
   base de l'app est restaurée automatiquement en cas d'échec post-bascule)
   s'affiche avec le remède éventuel.

**Étape hôte requise** (`blocked_host_step`) : le moteur exige une action à la
main sur la station (ex. `sudo ./install.sh` pour reposer une unité système).
Rien n'est touché tant que ce n'est pas fait — bouton **Recontrôler** après
l'action, ou **Annuler**.

**Ajout depuis le catalogue** : la création en une transaction — la fiche est
créée, approuvée, et le **job d'installation** soumis au moteur (clone,
`.env` aux secrets générés, certificat de la CA du Hub, construction,
démarrage, porte de santé, certificat en service). Suivi identique.

**Règles** :
- L'atelier refuse de démarrer sur une app pendant qu'un job est actif (et le
  moteur refuse un job quand un atelier est actif sur la même app).
- Le service de mise à jour doit être joignable (`hubctl-update.service`) :
  sinon l'opération d'atelier est refusée avec la consigne de le démarrer.
- Un job n'est jamais approuvé automatiquement depuis l'interface : le plan est
  toujours confirmé par un admin.
- `depends.yaml` : les dépendances sont résolues à l'installation ; l'ordre de
  mise à jour reste manuel.

**API admin (scripting)** : `POST /api/admin/updates/apps/{slug}` (mise à jour),
`POST /api/admin/updates/apps/{slug}/install`, `GET /api/admin/updates/jobs`,
`POST /api/admin/updates/jobs/{id}/approve|recheck|resume|cancel`,
`GET|PUT /api/admin/updates/source`. Miroir et historique :
`GET /api/admin/updates/jobs`.

---

## Le centre de mises à jour

L'onglet **« Mises à jour »** du Hub est le point d'entrée unique :

- **Carte Hub** : version courante → cible du parc, badge « étapes hôte
  requises » le cas échéant, bouton **« Mettre à jour le Hub »** (même flux
  plan → approbation → suivi que les apps — le suivi continue pendant que
  `hub-api` est recréé par la mise à jour elle-même) et bouton **« Retour
  arrière »** quand un point de restauration existe.
- **Liste des apps** : version → cible par app, badges d'état (à jour / à
  mettre à jour / en atelier / non gérée / distante / étape hôte requise /
  en cours), boutons **Mettre à jour** et **Retour arrière**.
- **Suivi partagé** : les étapes du moteur avec durées, journal en direct
  (rafraîchi toutes les 2 s, en pause quand l'onglet est caché), verdict et
  remède.
- **Historique** : les derniers jobs (verdict, durée, journal consultable).

**Retour arrière manuel** : le bouton n'apparaît que si un point de
restauration existe (la dernière mise à jour réussie du composant). La
confirmation est explicite — *« la base et la configuration reviennent à
l'état d'avant la mise à jour X ; ce qui a été écrit depuis est perdu ;
indisponibilité ~1-2 min »* — et l'opération est **audité** avec le point
choisi. La base est restaurée automatiquement (DROP/replay du dump) ; les
volumes de fichiers ne sont pas touchés. Un seul point de restauration par
composant : il est remplacé à chaque mise à jour réussie et conservé après
un retour arrière (jusqu'à la prochaine mise à jour réussie) — mais un
retour arrière ne peut pas être « annulé » : après un rollback réussi, il
faut refaire une mise à jour pour revenir en avant.

**Notifications** : chaque verdict (`réussie`, `échec`, `retour arrière`,
annulation) et chaque « étape hôte requise » notifie **une fois** les
administrateurs actifs (message + cloche temps réel), avec un lien vers la
vue concernée. Un job passé par « étape hôte requise » ne notifie que cette
étape ; le verdict final reste visible dans le centre.

**API admin (scripting)** : `POST /api/admin/updates/hub` (mise à jour du
Hub), `POST /api/admin/updates/apps/{slug}/rollback` (corps
`{"confirm": true}`), `GET /api/admin/updates/apps/{slug}`
(`can_rollback`/`rollback_target`), `GET /api/admin/updates/status`
(passthrough du statut du parc).

---

## Sécurité — checklist

- [ ] Mot de passe admin changé au premier login
- [ ] `SECRETS_ENCRYPTION_KEY` définie (clé Fernet unique)
- [ ] `ALLOWED_ORIGINS` restreint aux domaines connus
- [ ] `APP_WHITELIST_NETWORKS` limité aux CIDR Docker + LAN/VPN
- [ ] `ACCESS_TOKEN_EXPIRE_MINUTES=480` (8h, aligné cookie OIDC — valable uniquement en LAN ; si exposition externe, revenir à 30)
- [ ] Clés JWT présentes dans `secrets/jwt_private_key.pem` (+ `.env` en `chmod 600`)
- [ ] `.env` non versionné (pas dans Git)
- [ ] Ports non exposés sur Internet (LAN/VPN seulement)

---

## Support

- **Documentation développeur** : `INTEGRATION.md` (contrat d'intégration Hub ↔ Apps)
- **Sécurité** : `SECURITY_AUDIT.md` (audit complet)
- **Messages** : documentation du système de notifications (fichier local, non distribué)
