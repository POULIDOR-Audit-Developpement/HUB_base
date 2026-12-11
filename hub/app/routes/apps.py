# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

from fastapi import APIRouter, Depends, HTTPException, status, Request, Query
from fastapi.responses import JSONResponse, StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import delete, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import selectinload
from typing import List, Optional, Union, Dict
from datetime import datetime, timezone
import re
import asyncio
import ipaddress
import json
import io

from pathlib import Path
import logging

from app.routes.events import notify_event, send_to_user
from app.routes.app_backups import reassociate_orphan_backups

from app.database import get_db
from app.direct_entry import require_direct_entry
from app.models import Application, User, ServiceAccount, UserAppRole, ApprovalStatus, service_account_app_access, DEFAULT_ROLES, UserFavorite, utcnow, AppDependency, AppGroup, UpdateJob, UserWorkshopAccess, get_apps_with_roles_and_workshops, GithubRepoCache
from app.m2m_scope import grant_shared_apps_to_sa
from app import m2m_heal
# Convention de propriété des comptes de service : elle vit dans app.sa_owner
# (aucun cycle d'import possible depuis là) ; ces noms restent ré-exportés ici
# pour les importations existantes.
from app.sa_owner import (
    _is_owner_service_account,
    _resolve_sa_owner_app,
    _sa_matches_owner_name,
    generate_slug,
    is_owner_service_account,
)
from app.routes.app_groups import group_to_brief
from app.schemas import (
    AppCreate, AppCreateSimplified, AppUpdate, AppResponse, AppWithUsers, AppWithUsersAndDocker,
    AppResponseWithMyRole,
    DockerScanResponse, DockerContainerInfo, DockerPortInfo, DockerInfoResponse,
    DockerAppGroup,
    AppRegisterRequest, AppRegisterResponse, AppCredentialsResponse,
    AppDiscoveryItem, DiscoverResponse,
    AppApprovalRequest, AppApprovalResponse, PendingAppsResponse,
    M2MHealResponse,
    BatchImportRequest, BatchImportResponse, BatchAppResult,
    AppOpenApiPush, AppOpenApiResponse,
    AllocatePortsRequest, AllocatePortsResponse,
    PortsStatusResponse, PortAllocationItem,
    DependencyEntry, DependenciesPush, DependenciesPushResponse,
    DependencyOut, DependenciesGraph,
    SyncReport,
)
from app.auth import get_admin_or_admin_sa, get_current_admin, get_current_user, get_password_hash, get_settings, verify_token_not_revoked, oauth2_scheme, optional_oauth2_scheme, get_current_entity
from app.routes.service_accounts import save_service_account_credentials, delete_service_account_credentials
from app.routes.audit import log_action
from app.docker_scanner import docker_scanner
from app.port_allocator import allocate_ports_for_app, docker_occupied_ports, release_ports_for_app, PortAllocationConflict, PortPoolExhausted, SubnetPoolExhausted
from app.m2m_catalog_export import build_m2m_catalog_export
from app.repo_access import check_repo_access
from app.github_client import load_db_token, normalize_github_url, parse_github_url, fetch_github_json
from app.hub_app_manifest import check_manifest, REASON_MISSING, REASON_UNVERIFIABLE
from app.health_checker import get_container_state, get_app_health_status

router = APIRouter(prefix="/api/apps", tags=["Applications"])
settings = get_settings()
logger = logging.getLogger(__name__)


async def _service_account_from_m2m_token(token: str, db: AsyncSession) -> ServiceAccount:
    """Résout un Bearer M2M valide en ServiceAccount chargé avec ses apps."""
    try:
        payload = await verify_token_not_revoked(token, db)
    except Exception as exc:
        logger.warning("Token M2M invalide pour auto-registration: %s", exc)
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Token M2M invalide ou expiré")
    if payload.get("type") != "service_account":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Token M2M requis")
    result = await db.execute(
        select(ServiceAccount)
        .options(selectinload(ServiceAccount.applications))
        .where(ServiceAccount.client_id == payload.get("sub"))
    )
    service_account = result.scalar_one_or_none()
    if service_account is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Service account non trouvé")
    return service_account


def normalize_frontend_url(url: str) -> str:
    """
    Normalise une URL frontend pour toujours utiliser HTTP.
    
    Les applications gèrent elles-mêmes la redirection HTTP→HTTPS,
    le Hub ne doit donc utiliser que le port HTTP pour les redirections utilisateur.
    """
    if url and url.startswith("https://"):
        return "http://" + url[len("https://"):]
    return url




# ===== Fonctions Helper pour Services Partagés M2M =====

async def add_shared_service_to_all_service_accounts(db: AsyncSession, app: Application) -> int:
    """
    Ajoute une application partagée (is_shared_service=True) aux permissions de tous les Service Accounts existants.
    
    Appelé automatiquement quand :
    - Une app est créée/enregistrée avec is_shared=True
    - Une app existante est mise à jour pour devenir is_shared=True
    
    Args:
        db: Session de base de données
        app: Application à ajouter (doit avoir is_shared_service=True)
        
    Returns:
        Nombre de Service Accounts mis à jour
    """
    if not app.is_shared_service:
        return 0
    
    # Récupérer tous les Service Accounts avec leurs applications
    result = await db.execute(
        select(ServiceAccount)
        .options(selectinload(ServiceAccount.applications))
    )
    service_accounts = result.scalars().all()
    
    updated_count = 0
    for sa in service_accounts:
        # Vérifier si l'app n'est pas déjà dans les permissions du SA
        if app in sa.applications:
            continue
        # Isolation atelier : ne propager qu'aux SAs du même contexte
        sa_is_workshop = any(getattr(sa_app, 'is_workshop', False) for sa_app in sa.applications) if sa.applications else False
        if sa_is_workshop != bool(getattr(app, 'is_workshop', False)):
            continue
        sa.applications.append(app)
        updated_count += 1
        logger.info(f"🔗 Service partagé '{app.slug}' ajouté aux permissions de SA '{sa.name}'")
    
    if updated_count > 0:
        logger.info(f"✅ Service partagé '{app.slug}' ajouté à {updated_count} Service Account(s)")
    
    return updated_count


async def remove_shared_service_from_all_service_accounts(db: AsyncSession, app: Application) -> int:
    """
    Retire une application des permissions de tous les Service Accounts (sauf son SA propriétaire).
    
    Appelé automatiquement quand :
    - Une app is_shared=True passe à is_shared=False
    
    Args:
        db: Session de base de données
        app: Application à retirer
        
    Returns:
        Nombre de Service Accounts mis à jour
    """
    # Récupérer tous les Service Accounts avec leurs applications
    result = await db.execute(
        select(ServiceAccount)
        .options(selectinload(ServiceAccount.applications))
    )
    service_accounts = result.scalars().all()
    
    updated_count = 0
    for sa in service_accounts:
        # Ne pas retirer l'app de son SA propriétaire (égalité exacte des
        # formes canoniques — cf. `_sa_matches_owner_name` ; les sous-chaînes
        # faisaient matcher les SA d'autres apps de la même famille nominale)
        is_owner_sa = _sa_matches_owner_name(sa.name, app.slug, app.name)
        
        if is_owner_sa:
            # C'est le SA propriétaire de cette app, on ne retire pas
            continue
        
        # Retirer l'app des permissions du SA si elle y est
        if app in sa.applications:
            sa.applications.remove(app)
            updated_count += 1
            logger.info(f"🔓 Service partagé '{app.slug}' retiré des permissions de SA '{sa.name}'")
    
    if updated_count > 0:
        logger.info(f"✅ Service partagé '{app.slug}' retiré de {updated_count} Service Account(s)")
    
    return updated_count


def _get_owner_service_account_for_app(app: Application) -> Optional[ServiceAccount]:
    """Retourne le SA propriétaire de l'application, si identifiable."""
    owner_sa = next(
        (sa for sa in app.service_accounts if _is_owner_service_account(app, sa)),
        None,
    )
    if owner_sa:
        return owner_sa
    return next(iter(app.service_accounts), None)


# ===== IP Whitelist pour auto-enregistrement =====
# Réseaux Docker autorisés par défaut pour l'auto-enregistrement (sans authentification)
# SÉCURITÉ : Restreint aux réseaux Docker internes uniquement
# Les réseaux 192.168.* et 10.0.* sont exclus par sécurité par défaut
DEFAULT_DOCKER_NETWORK_PREFIXES = [
    "172.17.",      # docker0 (bridge par défaut)
    "172.18.",      # Réseaux Docker custom
    "172.19.",
    "172.20.",
    "172.21.",
    "172.22.",
    "172.23.",
    "172.24.",
    "172.25.",
    "172.26.",
    "172.27.",
    "172.28.",
    "172.29.",
    "172.30.",
    "172.31.",
]


def get_whitelist_networks() -> list[str]:
    """
    Retourne la liste des préfixes de réseaux autorisés pour l'auto-enregistrement.
    
    Utilise APP_WHITELIST_NETWORKS depuis la config si défini,
    sinon utilise les réseaux Docker par défaut (172.17-31.*).
    
    Format de APP_WHITELIST_NETWORKS : préfixes séparés par des virgules
    Exemple : "172.17.,172.18.,192.168.50."
    """
    from app.config import get_settings
    settings = get_settings()
    
    if settings.app_whitelist_networks:
        # Parser la liste depuis la config (séparée par virgules)
        networks = [n.strip() for n in settings.app_whitelist_networks.split(",") if n.strip()]
        if networks:
            return networks
    
    # Par défaut : réseaux Docker uniquement
    return DEFAULT_DOCKER_NETWORK_PREFIXES


def is_docker_network_ip(ip: str) -> bool:
    """Vérifie si l'IP provient d'un réseau autorisé (whitelist) avec validation stricte."""
    if not ip:
        return False
    whitelist = get_whitelist_networks()
    try:
        addr = ipaddress.ip_address(ip)
        for prefix in whitelist:
            # Supporter la notation CIDR (ex: 172.17.0.0/16) et les préfixes simples
            try:
                network = ipaddress.ip_network(prefix, strict=False)
                if addr in network:
                    return True
            except ValueError:
                # Fallback pour les préfixes simples (ex: "172.17.")
                if ip.startswith(prefix):
                    return True
    except ValueError:
        return False
    return False


async def rename_owner_service_accounts(db: AsyncSession, app: Application, old_name: str) -> int:
    """Renomme les comptes propriétaires d'une application dont le nom vient de changer.

    L'identité du compte propriétaire repose sur son nom (convention
    « SA - <nom de l'application> », cf. is_owner_service_account) : renommer
    l'application sans son compte le déposséderait — plus reconnu comme
    propriétaire, il serait pris pour disparu, et la ré-inscription suivante
    recréerait un compte (secret renvoyé à l'appelant, adresses réécrites).
    À appeler APRÈS avoir changé `app.name`, avec le nom d'avant. Ne commit pas.
    """
    lies = await db.execute(
        select(ServiceAccount).join(ServiceAccount.applications).where(Application.id == app.id)
    )
    renommes = 0
    for sa in lies.scalars().all():
        if is_owner_service_account(sa, app.slug, old_name):
            sa.name = f"SA - {app.name}"
            renommes += 1
    return renommes


async def delete_app_cascade(
    db: AsyncSession,
    app: Application,
    delete_credentials_file: bool = True
) -> dict:
    """
    Supprime une application avec tous ses Service Accounts M2M associés.
    
    Cette fonction supprime :
    1. Les Service Accounts dont cette app est le "propriétaire" (SA créé lors de l'auto-registration)
    2. Les fichiers .env de credentials associés
    3. L'application elle-même (avec cascade sur user_roles, app_roles via ORM)
    4. Les lignes de dépendances déclarées (app_dependencies) où l'app est source ou cible
    
    Args:
        db: Session de base de données
        app: Application à supprimer (doit être chargée avec selectinload(service_accounts))
        delete_credentials_file: Si True, supprime aussi les fichiers sa_*.env
    
    Returns:
        dict avec les détails de la suppression (pour audit)
    """
    app_slug = app.slug
    app_name = app.name
    deleted_service_accounts = []
    
    # Identifier les Service Accounts "propriétaires" de cette app
    # Convention : le SA créé lors de l'auto-registration a un nom qui contient le slug de l'app
    for sa in list(app.service_accounts):
        # Vérifier si ce SA est le "principal" de cette app (créé lors de l'auto-registration)
        # Le nom du SA suit le pattern "SA - <App Name>" ou contient le slug
        if is_owner_service_account(sa, app_slug, app_name):
            logger.info(f"🗑️ Suppression du Service Account '{sa.name}' (id={sa.id}) de l'app '{app_slug}'")
            
            # Supprimer le fichier credentials si demandé
            if delete_credentials_file:
                delete_service_account_credentials(app_slug)
            
            # Supprimer le SA (cascade SQL supprimera les entrées dans la table d'association)
            await db.delete(sa)
            deleted_service_accounts.append({
                "id": sa.id,
                "name": sa.name,
                "client_id": sa.client_id
            })
        else:
            # Ce SA a accès à cette app mais n'est pas son "propriétaire"
            # On retire juste l'association
            logger.debug(f"Retrait de l'accès de SA '{sa.name}' à l'app '{app_slug}' (SA non supprimé)")
    
    # Vider les associations restantes (pour les SA non supprimés)
    app.service_accounts.clear()

    # Libérer les ports alloués (rendre au pool)
    released_ports = await release_ports_for_app(db, app_slug)

    # Purger les lignes de dépendances déclarées (source ou cible == ce slug).
    # Pas de FK sur app_dependencies (slug String) : sans purge explicite, la
    # suppression d'une fiche laisserait des liens orphelins dans le graphe.
    dep_result = await db.execute(
        delete(AppDependency).where(
            or_(AppDependency.source_slug == app_slug,
                AppDependency.target_slug == app_slug)
        )
    )
    # Sentinel rowcount : un driver pathologique peut renvoyer -1 (« inconnu »)
    # → jamais de compteur négatif dans le rapport d'audit.
    deleted_dependency_links = max(dep_result.rowcount or 0, 0)

    # Supprimer l'application (cascade ORM sur user_roles et available_roles)
    await db.delete(app)

    logger.info(f"✅ Application '{app_name}' (slug: {app_slug}) supprimée avec {len(deleted_service_accounts)} SA(s)")

    return {
        "app_slug": app_slug,
        "app_name": app_name,
        "deleted_service_accounts": deleted_service_accounts,
        "released_port_allocations": released_ports,
        "deleted_dependency_links": deleted_dependency_links,
    }


# ===== Découverte M2M =====
@router.get("/discover", response_model=DiscoverResponse)
async def discover_shared_services(
    token: str = Depends(oauth2_scheme),
    db: AsyncSession = Depends(get_db)
):
    """
    🆕 Découverte des APIs partagées pour la communication M2M.
    
    Retourne la liste des applications marquées comme services partagés
    (`is_shared_service=True`), accessibles par tous les Service Accounts.
    
    **Authentification requise** : Token M2M (Service Account) uniquement.
    
    **Usage** : Permet aux applications de découvrir dynamiquement les APIs
    de données disponibles (ex: API RH, API référentiels) sans
    configuration manuelle.
    
    **Exemple de réponse** :
    ```json
    {
        "shared_services": [
            {
                "slug": "exemple-app-10",
                "name": "API d'exemple",
                "description": "Données d'exemple",
                "api_url": "http://192.0.2.11:18087",
                "is_shared_service": true
            }
        ],
        "total_shared": 1
    }
    ```
    """
    # Vérifier le token et qu'il s'agit d'un service account
    payload = await verify_token_not_revoked(token, db)
    
    if payload.get("type") != "service_account":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Cet endpoint est réservé aux Service Accounts (authentification M2M)"
        )
    
    # Déterminer le contexte atelier du SA appelant
    caller_is_workshop = payload.get("is_workshop", False)
    
    # Récupérer toutes les apps partagées actives du même contexte atelier
    result = await db.execute(
        select(Application)
        .where(
            Application.is_shared_service == True,
            Application.is_active == True,
            Application.is_workshop == caller_is_workshop,
        )
        .order_by(Application.name)
    )
    shared_apps = result.scalars().all()
    
    # Construire la réponse
    shared_services = [
        AppDiscoveryItem(
            slug=app.slug,
            name=app.name,
            description=app.description,
            api_url=app.api_url,
            is_shared_service=True
        )
        for app in shared_apps
    ]
    
    logger.info(f"🔍 Découverte M2M par SA '{payload.get('sub')}': {len(shared_services)} services partagés")
    
    return DiscoverResponse(
        shared_services=shared_services,
        total_shared=len(shared_services)
    )


@router.get("/m2m-catalog/export")
async def export_m2m_catalog(
    db: AsyncSession = Depends(get_db),
    _admin: User = Depends(get_current_admin),
):
    """
    Exporte le catalogue M2M complet du parc (admin-only).

    Agrège la surface d'API de toutes les apps partagées (is_shared_service=True)
    en un fichier JSON auto-suffisant, destiné à être filé à une IA de dev pour
    générer/injecter des fausses données en environnement dev/test.

    Le fichier ne contient aucun secret.
    """
    catalog = await build_m2m_catalog_export(db)

    # Renseigner les métadonnées temporelles
    now = datetime.now(timezone.utc)
    catalog["export_metadata"]["generated_at"] = now.isoformat()
    try:
        from app.routes.docs import get_hub_version
        catalog["export_metadata"]["hub_version"] = get_hub_version()
    except Exception:
        catalog["export_metadata"]["hub_version"] = None

    payload = json.dumps(catalog, ensure_ascii=False, indent=2, default=str)
    date_tag = now.strftime("%Y%m%d")
    return StreamingResponse(
        io.BytesIO(payload.encode("utf-8")),
        media_type="application/json",
        headers={
            "Content-Disposition": f'attachment; filename="m2m-catalog-{date_tag}.json"'
        },
    )


@router.get("/status")
async def get_apps_status(
    db: AsyncSession = Depends(get_db),
    _admin: User = Depends(get_current_admin)
):
    """
    🔍 Vérifie le statut de connectivité de toutes les applications (admin uniquement).
    
    Retourne pour chaque application :
    - `status`: 'online', 'stopped', 'offline', 'error'
    - `response_time_ms`: temps de réponse en millisecondes
    - `last_check`: timestamp de la vérification
    """
    import httpx
    import asyncio
    from datetime import datetime, timezone
    
    result = await db.execute(
        select(Application).where(Application.is_system_app == False)
    )
    apps = result.scalars().all()
    
    loop = asyncio.get_running_loop()
    
    async def check_app(app: Application, client: httpx.AsyncClient) -> dict:
        """Vérifie la connectivité d'une application"""
        status_data = {
            "id": app.id,
            "slug": app.slug,
            "name": app.name,
            "api_url": app.api_url,
            "frontend_url": app.frontend_url,
            "is_active": app.is_active,
            "is_workshop": app.is_workshop,
            "status": "offline",
            "response_time_ms": None,
            "error": None,
            "last_check": utcnow().isoformat()
        }
        
        if not app.api_url:
            status_data["error"] = "Pas d'URL API configurée"
            return status_data
        
        try:
            start = loop.time()
            # Essayer /api/health d'abord, puis / en fallback
            for endpoint in ["/api/health", "/"]:
                try:
                    url = app.api_url.rstrip('/') + endpoint
                    response = await client.get(url)
                    elapsed = (loop.time() - start) * 1000
                    
                    if response.status_code < 500:
                        status_data["status"] = "online"
                        status_data["response_time_ms"] = round(elapsed, 2)
                        return status_data
                except Exception:
                    continue
            
            # Aucun endpoint n'a répondu correctement
            status_data["status"] = "offline"
            status_data["error"] = "Aucun endpoint accessible"
        except httpx.TimeoutException:
            status_data["status"] = "offline"
            status_data["error"] = "Timeout (5s)"
        except httpx.ConnectError as e:
            status_data["status"] = "offline"
            status_data["error"] = f"Connexion refusée"
        except Exception as e:
            status_data["status"] = "error"
            status_data["error"] = str(e)[:100]

        # Échec de ping : distinguer une app stoppée volontairement (conteneur
        # Docker off) d'une vraie panne (conteneur actif injoignable). Même
        # contrat que routes/apps_health.py : un seul appel Docker, seulement
        # sur ce chemin d'échec (le chemin sain retourne plus haut) ; Docker
        # indisponible (None) ou conteneur 'running' -> comportement inchangé,
        # JAMAIS 'stopped' sur incertitude. App distante : aucun conteneur
        # local, Docker ne peut rien dire de fiable.
        if status_data["status"] != "online" and not bool(getattr(app, "is_remote", False)):
            container_state = get_container_state(app.slug)
            if container_state is not None and container_state != "running":
                status_data["status"] = "stopped"
                status_data["error"] = (
                    "Conteneur absent"
                    if container_state == "absent"
                    else f"Conteneur {container_state}"
                )

        return status_data
    
    # Vérifier toutes les apps en parallèle avec un seul client httpx réutilisé
    # verify=False pour accepter les certificats auto-signés (PKI interne)
    async with httpx.AsyncClient(timeout=5.0, verify=False) as client:
        status_results = await asyncio.gather(*[check_app(app, client) for app in apps])
    
    # Statistiques globales — compteur de connectivité : apps de production
    # uniquement. Les ateliers (-ws, le plus souvent arrêtés) ne doivent pas
    # gonfler le dénominateur (« 14/20 applications en ligne » avec 6 ateliers
    # éteints — demande 2026-10-07). Les entrées par app restent dans apps[]
    # pour les icônes de la table admin (vue filtre « Atelier »).
    prod_results = [s for s in status_results if not s["is_workshop"]]
    online_count = sum(1 for s in prod_results if s["status"] == "online")
    offline_count = sum(1 for s in prod_results if s["status"] == "offline")
    error_count = sum(1 for s in prod_results if s["status"] == "error")
    stopped_count = sum(1 for s in prod_results if s["status"] == "stopped")

    return {
        "apps": status_results,
        "summary": {
            "total": len(prod_results),
            "online": online_count,
            "offline": offline_count,
            "error": error_count,
            "stopped": stopped_count
        },
        "timestamp": utcnow().isoformat()
    }


async def _load_last_deployments(db: AsyncSession) -> dict[str, dict]:
    """Map {slug: {status, finished_at}} du dernier déploiement par app.

    Lu du MIROIR update_jobs (l'ancienne table de déploiements est retirée —
    les apps passent par le moteur de mise à jour de l'hôte) : dernier job
    kind="app" TERMINAL du sujet, hors `cancelled` (un job annulé ne dit ni
    réussite ni échec) — `succeeded` → success ; `failed`, `rolled_back`,
    `rollback_failed` → failed. Sans job terminal → absent de la map (le
    front montre « jamais déployée »). Champ et sémantique inchangés pour le
    front (dashboard, fiche app).
    """
    dep_result = await db.execute(
        select(UpdateJob.subject, UpdateJob.state, UpdateJob.finished_at)
        .where(UpdateJob.kind == "app")
        .where(UpdateJob.state.in_(("succeeded", "failed",
                                    "rolled_back", "rollback_failed")))
        .order_by(UpdateJob.created_at.desc().nulls_last(),
                  UpdateJob.id.desc())
    )
    last: dict[str, dict] = {}
    for dep_slug, dep_state, dep_finished in dep_result:
        if dep_slug not in last:
            last[dep_slug] = {
                "status": "success" if dep_state == "succeeded" else "failed",
                "finished_at": dep_finished,
            }
    return last


@router.get("/", response_model=List[AppResponseWithMyRole])
async def list_apps(
    db: AsyncSession = Depends(get_db),
    current_user = Depends(get_current_entity),
    workshop_filter: str = Query("false", description="Filtre atelier: 'false' (prod uniquement, défaut), 'true' (ateliers uniquement), 'all' (tout)"),
):
    """Liste les applications (admin voit tout, user voit les siennes)
    
    Retourne également le rôle de l'utilisateur courant sur chaque app (my_role)
    et l'état runtime health_status ('healthy'|'unhealthy'|'stopped', null si
    inconnu) lu depuis le cache du health checker — dict lookup pur, aucun ping
    ni appel Docker à la lecture (réponse instantanée).
    Les changements de statut arrivent en temps réel via SSE.
    
    Paramètre workshop_filter (admin uniquement, ignoré pour les users) :
    - false (défaut) : apps production uniquement
    - true : apps atelier uniquement  
    - all : toutes les apps
    """
    if isinstance(current_user, ServiceAccount) and not current_user.can_admin_read:
        raise HTTPException(status_code=403,
                            detail="Lecture admin requise pour ce service account")
    logger.debug(f"list_apps appelé par {current_user.username if isinstance(current_user, User) else f'sa:{current_user.client_id}'} (is_admin={current_user.is_admin if isinstance(current_user, User) else False})")
    
    # Charger les rôles et favoris de l'utilisateur courant (les SA n'en ont pas)
    if isinstance(current_user, User):
        user_result = await db.execute(
            select(User)
            .options(selectinload(User.app_roles).selectinload(UserAppRole.application))
            .where(User.id == current_user.id)
        )
        user = user_result.scalar_one()
        user_roles_map = {ar.application.slug: ar.role for ar in user.app_roles}
        if current_user.is_admin:
            # Admin Hub : rôle résolu — explicite > héritage atelier >
            # viewer par défaut (spec 2026-11-06). Même logique que le
            # claim JWT, pour un dashboard cohérent avec l'accès réel.
            user_roles_map = await get_apps_with_roles_and_workshops(current_user, db)

        # Charger les favoris de l'utilisateur courant
        fav_result = await db.execute(
            select(UserFavorite.app_id).where(UserFavorite.user_id == current_user.id)
        )
        favorite_app_ids = {row[0] for row in fav_result}
    else:
        user_roles_map = {}
        favorite_app_ids = set()

    # Map des groupes pour hydratation (une seule requête, pas de N+1)
    groups_result = await db.execute(select(AppGroup))
    groups_map = {g.id: g for g in groups_result.scalars().all()}

    def _group_brief(app_obj):
        if app_obj.group_id and app_obj.group_id in groups_map:
            return group_to_brief(groups_map[app_obj.group_id])
        return None

    # Dernier déploiement automatique (success/failed) par app — badge « Non déployée »
    last_deployments = await _load_last_deployments(db)
    
    # Appliquer le filtre atelier (admin uniquement ; pour les users, toujours prod)
    _apply_workshop_query = lambda query: (
        query.where(Application.is_workshop == True) if workshop_filter == "true"
        else query if workshop_filter == "all"
        else query.where(Application.is_workshop == False)
    )
    
    if isinstance(current_user, ServiceAccount) or current_user.is_admin:
        # Tri alphabétique par nom pour un ordre stable et prévisible
        query = select(Application).where(Application.is_system_app == False)
        query = _apply_workshop_query(query)
        result = await db.execute(query.order_by(Application.name))
        apps = result.scalars().all()
        logger.debug(f"Admin {current_user.username if isinstance(current_user, User) else f'sa:{current_user.client_id}'}: {len(apps)} applications trouvées (filter={workshop_filter})")
        return [
            AppResponseWithMyRole.from_app_with_role(
                app,
                user_roles_map.get(app.slug),
                app_version=app.version,
                is_favorite=app.id in favorite_app_ids,
                group=_group_brief(app),
                last_deployment=last_deployments.get(app.slug),
                health_status=get_app_health_status(app.slug)
            )
            for app in apps
        ]
    else:
        # Retourne uniquement les apps de l'utilisateur via app_roles
        apps_count = len(user.app_roles)
        logger.debug(f"User {current_user.username}: {apps_count} applications accessibles")
        visible_roles = [ar for ar in user.app_roles if not getattr(ar.application, "is_system_app", False)]
        # Les ateliers hors user_app_roles restent exclus ; les ateliers
        # autorisés (user_workshop_access) sont ajoutés ensuite avec my_role="user"
        visible_roles = [ar for ar in visible_roles
                         if not getattr(ar.application, "is_workshop", False)]
        sorted_roles = sorted(visible_roles, key=lambda ar: ar.application.name.lower())
        items = [
            AppResponseWithMyRole.from_app_with_role(
                ar.application,
                ar.role,
                app_version=ar.application.version,
                is_favorite=ar.application.id in favorite_app_ids,
                group=_group_brief(ar.application),
                last_deployment=last_deployments.get(ar.application.slug),
                health_status=get_app_health_status(ar.application.slug)
            )
            for ar in sorted_roles
        ]

        # Ateliers autorisés (règle à la lecture — spec 2026-09-06) :
        # activations user_workshop_access -> apps {slug}-ws actives
        links = await db.execute(
            select(Application.slug)
            .join(UserWorkshopAccess, UserWorkshopAccess.app_id == Application.id)
            .where(UserWorkshopAccess.user_id == current_user.id)
        )
        base_slugs = [row[0] for row in links.all()]
        if base_slugs:
            ws_result = await db.execute(
                select(Application).where(
                    Application.slug.in_([s + "-ws" for s in base_slugs]),
                    Application.is_workshop.is_(True),
                    Application.is_active.is_(True),
                )
            )
            ws_apps = sorted(ws_result.scalars().all(), key=lambda a: a.name.lower())
            items += [
                AppResponseWithMyRole.from_app_with_role(
                    ws_app,
                    # Héritage atelier (spec 2026-11-06) : rôle explicite sur
                    # l'atelier > rôle explicite sur la base > défaut 'user'.
                    user_roles_map.get(ws_app.slug)
                    or user_roles_map.get(ws_app.slug[:-3])
                    or "user",
                    app_version=ws_app.version,
                    is_favorite=ws_app.id in favorite_app_ids,
                    group=_group_brief(ws_app),
                    last_deployment=last_deployments.get(ws_app.slug),
                    health_status=get_app_health_status(ws_app.slug)
                )
                for ws_app in ws_apps
            ]
        return items


@router.post("/access/{app_slug}")
async def log_app_access(
    app_slug: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Enregistre l'accès d'un utilisateur à une application.
    Appelé par le frontend avant de rediriger vers l'application.
    Met à jour current_app_slug dans la session pour le tracking.
    """
    # Vérifier que l'app existe
    result = await db.execute(select(Application).where(Application.slug == app_slug))
    app = result.scalar_one_or_none()
    
    if not app:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Application non trouvée"
        )
    
    # Vérifier que l'utilisateur a accès à cette app
    user_role = current_user.get_role_for_app(app_slug)
    if not current_user.is_admin and not user_role:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Accès non autorisé à cette application"
        )
    
    # Mettre à jour la session avec l'app courante
    from app.routes.audit import update_session_activity
    await update_session_activity(db, current_user.id, app_slug=app_slug)
    
    # Logger l'accès
    await log_action(
        db=db,
        user_id=current_user.id,
        action="access_app",
        target=app_slug,
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent", ""),
        details=f"Accès à {app.name} avec rôle: {user_role or 'admin'}"
    )
    
    await db.commit()
    
    return {
        "message": "Accès enregistré",
        "app_slug": app_slug,
        "app_name": app.name,
        "user_role": user_role or "admin"
    }


# Rôles disponibles pour les apps (— référence unique depuis models.py)
AVAILABLE_ROLES = DEFAULT_ROLES


@router.put("/me/role/{app_slug}")
async def update_my_role(
    app_slug: str,
    role: Optional[str] = None,
    request: Request = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_admin)
):
    """
    Permet à un admin de modifier son propre rôle sur une application.
    
    - Si role est fourni: définit/modifie le rôle
    - Si role est null ou vide: supprime le rôle (l'admin garde accès via is_admin)
    
    ⚠️ Admin uniquement - Les admins ont toujours accès à toutes les apps,
    ce rôle est pour définir leur rôle "officiel" dans l'application.
    """
    # Vérifier que l'app existe
    result = await db.execute(select(Application).where(Application.slug == app_slug))
    app = result.scalar_one_or_none()
    
    if not app:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Application non trouvée"
        )
    
    # Valider le rôle si fourni
    if role and role not in AVAILABLE_ROLES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Rôle invalide. Rôles disponibles: {', '.join(AVAILABLE_ROLES)}"
        )
    
    # Chercher le rôle existant
    role_result = await db.execute(
        select(UserAppRole).where(
            UserAppRole.user_id == current_user.id,
            UserAppRole.app_id == app.id
        )
    )
    existing_role = role_result.scalar_one_or_none()
    
    if role:
        # Définir/modifier le rôle
        # Ids + nom capturés AVANT le try : après un rollback/commit,
        # current_user/app sont expirés et tout accès attribut déclencherait
        # un lazy load interdit (MissingGreenlet).
        user_id_val = current_user.id
        app_id_val = app.id
        app_name_val = app.name
        if existing_role:
            existing_role.role = role
        else:
            new_role = UserAppRole(
                user_id=current_user.id,
                app_id=app.id,
                role=role
            )
            db.add(new_role)

        try:
            await db.commit()
        except IntegrityError:
            # Course check-then-insert : la ligne a été créée par une requête
            # concurrente entre notre SELECT et notre commit (ex. double-fire
            # du sélecteur « Mon rôle »). Idempotent : rollback, reprise de la
            # ligne existante, mise à jour du rôle, 200.
            await db.rollback()
            role_result = await db.execute(
                select(UserAppRole).where(
                    UserAppRole.user_id == user_id_val,
                    UserAppRole.app_id == app_id_val
                )
            )
            existing_role = role_result.scalar_one_or_none()
            if existing_role is None:
                raise
            existing_role.role = role
            await db.commit()
        
        await log_action(
            db=db,
            user_id=user_id_val,
            action="update_my_role",
            target=app_slug,
            ip_address=request.client.host if request and request.client else None,
            user_agent=request.headers.get("user-agent", "") if request else "",
            details=f"Rôle défini à '{role}' sur {app_name_val}"
        )
        
        await db.commit()
        
        return {
            "message": f"Rôle '{role}' défini sur {app_name_val}",
            "app_slug": app_slug,
            "app_name": app_name_val,
            "my_role": role
        }
    else:
        # Supprimer le rôle
        if existing_role:
            await db.delete(existing_role)
            
            await log_action(
                db=db,
                user_id=current_user.id,
                action="remove_my_role",
                target=app_slug,
                ip_address=request.client.host if request and request.client else None,
                user_agent=request.headers.get("user-agent", "") if request else "",
                details=f"Rôle supprimé sur {app.name}"
            )
            
            await db.commit()
            
            return {
                "message": f"Rôle supprimé sur {app.name}",
                "app_slug": app_slug,
                "app_name": app.name,
                "my_role": None
            }
        else:
            return {
                "message": f"Aucun rôle à supprimer sur {app.name}",
                "app_slug": app_slug,
                "app_name": app.name,
                "my_role": None
            }


@router.get("/all")
async def list_all_apps_with_users(
    db: AsyncSession = Depends(get_db),
    _: User = Depends(get_current_admin),
    workshop_filter: str = Query("false", description="Filtre atelier: 'false' (prod uniquement, défaut), 'true' (ateliers uniquement), 'all' (tout)"),
):
    """Liste toutes les applications avec leurs utilisateurs (admin uniquement)
    
    Les indicateurs Docker/health arrivent via SSE en temps réel.
    
    Paramètre workshop_filter :
    - false (défaut) : apps production uniquement
    - true : apps atelier uniquement  
    - all : toutes les apps
    """
    query = select(Application).options(
        selectinload(Application.user_roles).selectinload(UserAppRole.user)
    ).where(Application.is_system_app == False)
    
    if workshop_filter == "true":
        query = query.where(Application.is_workshop == True)
    elif workshop_filter != "all":
        query = query.where(Application.is_workshop == False)
    
    result = await db.execute(query)
    apps = result.scalars().all()
    # Dernier déploiement automatique par app (badge « Non déployée » + bouton Déployer)
    last_deployments = await _load_last_deployments(db)
    return [
        AppWithUsersAndDocker.from_orm_model_with_docker(
            app, last_deployment=last_deployments.get(app.slug)
        )
        for app in apps
    ]


async def _resolve_default_branch(db: AsyncSession, owner: str, repo: str) -> Optional[str]:
    """Résout la branche par défaut d'un dépôt : cache d'abord, API GitHub sinon.

    Cache : ligne GithubRepoCache dont le clone_url pointe vers (owner, repo)
    (match `parse_github_url`) — zéro appel réseau quand le dépôt est déjà
    dans le catalogue. Fallback : GET https://api.github.com/repos/{owner}/{repo}
    (PAT configuré, `fetch_github_json`). None = introuvable → certificat
    invérifiable (create_app refusera en 422 manifest_unverifiable).
    """
    rows = (await db.execute(select(GithubRepoCache))).scalars().all()
    for row in rows:
        if row.default_branch and parse_github_url(row.clone_url) == (owner, repo):
            return row.default_branch
    data, _status = await fetch_github_json(
        f"https://api.github.com/repos/{owner}/{repo}", db
    )
    if isinstance(data, dict):
        return data.get("default_branch") or None
    return None


@router.post("/", status_code=status.HTTP_201_CREATED)
async def create_app(
    app_data: AppCreateSimplified,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(get_current_admin)
):
    """
    Crée une nouvelle application (admin uniquement).
    
    Utilise les ports pour construire automatiquement les URLs.
    Par défaut, utilise le même host que le Hub.
    
    Si `create_service_account=true`, un service account M2M est créé
    et les credentials sont sauvegardés dans `secrets/service_accounts/`.
    """
    # Vérifier si le slug existe
    existing = await db.execute(
        select(Application).where(Application.slug == app_data.slug)
    )
    if existing.scalar_one_or_none():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Ce slug existe déjà"
        )

    # Préflight Git (défense serveur — spec 2026-09-17 §3.1) : refuser de créer
    # une app dont le dépôt n'est pas clonable avec le token configuré.
    # Aucune ligne en DB si l'accès est refusé — plus de cartes fantômes.
    # URL normalisée SSH→HTTPS : le PAT ne s'applique qu'au HTTPS et le clone
    # du déploiement s'exécute sans binaire ssh (bug 2026-10-03).
    git_repo_url = normalize_github_url(app_data.git_repo_url) if app_data.git_repo_url else None
    if git_repo_url:
        git_token = settings.github_token or await load_db_token(db)
        git_access = await check_repo_access(git_repo_url, git_token)
        if not git_access.ok:
            raise HTTPException(
                # littéral 422 : HTTP_422_UNPROCESSABLE_ENTITY est déprécié en
                # starlette >= 0.48 (image de test = DeprecationWarning -> erreur)
                status_code=422,
                detail=f"Dépôt Git inaccessible : {git_access.reason}",
            )

    # Porte de certification (spec 2026-11-16) : un dépôt GitHub doit porter
    # un manifeste hub-app.yaml valide sur sa branche par défaut. Le bypass
    # explicite (admin) reste possible mais est TOUJOURS loggué en WARNING.
    # URL non-GitHub : check sauté (comportement existant préservé).
    # Refus → aucune ligne en DB : la porte est AVANT toute réservation de
    # ports / insert (plus de cartes fantômes).
    parsed = parse_github_url(git_repo_url) if git_repo_url else None
    if parsed:
        owner, repo_name = parsed
        if app_data.bypass_manifest_check:
            # Journalisation avec l'identité de l'admin (spec §4.4-3) :
            # un ajout sans certificat doit rester attribuable.
            logger.warning(
                "Ajout d'app SANS certificat hub-app.yaml (bypass admin) : "
                "admin=%s slug=%s repo=%s/%s",
                admin.username, app_data.slug, owner, repo_name)
        else:
            default_branch = await _resolve_default_branch(db, owner, repo_name)
            if not default_branch:
                raise HTTPException(status_code=422, detail={
                    "message": "Branche par défaut du dépôt introuvable — certificat invérifiable.",
                    "reason_key": REASON_UNVERIFIABLE})
            result = await check_manifest(owner, repo_name, default_branch, db)
            if result.valid is None:
                # Inconnu ≠ non certifié (invariant fondateur, spec §3) :
                # panne raw GitHub → motif « invérifiable », jamais une
                # décertification avec reason_key null. Dépôt inaccessible
                # après 404 raw (sonde API 401/403/404) : message orienté
                # token, parité avec la porte /prepare du catalogue.
                if result.reason_key == REASON_UNVERIFIABLE:
                    message = (
                        "Certification impossible à vérifier : accès GitHub refusé "
                        "pour ce dépôt (token invalide ou dépôt inaccessible). "
                        "Renouvelez le token depuis la vue Apps GitHub puis réessayez."
                    )
                else:
                    message = (
                        "GitHub raw injoignable — certificat invérifiable, "
                        "réessayez ou resynchronisez."
                    )
                raise HTTPException(status_code=422, detail={
                    "message": message,
                    "reason_key": REASON_UNVERIFIABLE})
            elif result.valid is not True:
                raise HTTPException(status_code=422, detail={
                    "message": f"Dépôt non certifié app Hub (hub-app.yaml : {result.reason_key}).",
                    "reason_key": result.reason_key or REASON_MISSING})

    # Déterminer le host (custom ou celui du Hub via config)
    if app_data.custom_host:
        host = app_data.custom_host
    else:
        # Utiliser le host configuré ou auto-détecté
        host = settings.get_hub_host()

    # Chantier B (review I3) : le slug devient dns_name — refuse une collision
    # avec un routage existant (app ou service tiers) AVANT tout insert (400
    # clair au lieu d'un 500 par index unique).
    from app.routing_service import assert_dns_name_available, validate_dns_name
    from app.models import AppSetting  # chantier B : lecture de la zone de routage
    zone_row = await db.get(AppSetting, "hub_dns_zone")
    zone = (zone_row.value if zone_row else "") or ""
    try:
        validate_dns_name(app_data.slug)
        await assert_dns_name_available(db, app_data.slug, zone)
    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail=f"Slug non utilisable comme nom de routage : {exc}",
        )

    # Construire les URLs à partir des ports
    frontend_url = None
    callback_url = None
    frontend_https_port = getattr(app_data, 'frontend_https_port', None)

    # Chantier B : création SANS saisie de ports — allocation automatique
    # idempotente par (slug, host) ; dns_name = slug → publié dès le déploiement.
    api_port = app_data.api_port
    frontend_port = app_data.frontend_port
    if api_port is None:
        allocation, _reused = await allocate_ports_for_app(db, app_data.slug, host, settings)
        api_port = allocation.api_port
        frontend_port = allocation.frontend_port
        frontend_https_port = allocation.frontend_https_port

    if app_data.frontend_port or frontend_port:
        if frontend_https_port:
            frontend_url = f"https://{host}:{frontend_https_port}"
        else:
            frontend_url = f"http://{host}:{frontend_port}"
        callback_url = f"{frontend_url}/callback"
    
    # Créer l'application avec les URLs construites
    app = Application(
        name=app_data.name,
        slug=app_data.slug,
        description=app_data.description,
        icon=app_data.icon,
        color=app_data.color,
        category=app_data.category,
        api_url=f"http://{host}:{api_port}",
        frontend_url=frontend_url,
        callback_url=callback_url,
        frontend_https_port=frontend_https_port,
        dns_name=app_data.slug,
        requires_auth=app_data.requires_auth,
        is_shared_service=app_data.is_shared_service,
        is_unmanaged=getattr(app_data, "is_unmanaged", False),
        git_repo_url=git_repo_url,
    )
    # Groupe visuel (facultatif, validé)
    if getattr(app_data, "group_id", None) is not None:
        grp = await db.execute(select(AppGroup).where(AppGroup.id == app_data.group_id))
        group = grp.scalar_one_or_none()
        if not group:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Groupe introuvable"
            )
        app.group_id = group.id
    db.add(app)
    await db.flush()  # Pour obtenir l'ID de l'app
    
    # Créer un service account uniquement si demandé
    service_account_info = None
    if app_data.create_service_account:
        client_id = ServiceAccount.generate_client_id()
        client_secret = ServiceAccount.generate_client_secret()
        
        service_account = ServiceAccount(
            name=f"SA - {app.name}",
            description=f"Service account pour l'application {app.name}",
            client_id=client_id,
            client_secret_hash=get_password_hash(client_secret)
        )
        db.add(service_account)
        await db.flush()
        
        # Associer le service account à l'application
        result = await db.execute(
            select(ServiceAccount)
            .options(selectinload(ServiceAccount.applications))
            .where(ServiceAccount.id == service_account.id)
        )
        service_account = result.scalar_one()
        service_account.applications.append(app)

        # AN-2 : services partagés avec parité de contexte atelier (helper central)
        shared_slugs = await grant_shared_apps_to_sa(db, service_account)

        # Sauvegarder les credentials automatiquement
        all_app_slugs = [app_data.slug] + shared_slugs
        secrets_file = save_service_account_credentials(
            name=app_data.slug,
            client_id=client_id,
            client_secret=client_secret,
            app_slugs=all_app_slugs
        )
        
        service_account_info = {
            "id": service_account.id,
            "name": service_account.name,
            "client_id": client_id,
            "client_secret": client_secret,
            "secrets_file": secrets_file,
            "message": f"📋 Ajoutez ces credentials dans le .env de votre application {app_data.slug}:\n"
                      f"   CLIENT_ID={client_id}\n"
                      f"   CLIENT_SECRET={client_secret}\n"
                      f"   HUB_HOST={host}"
        }
    
    await db.commit()
    await db.refresh(app)
    
    # Réassocier les backups orphelins qui ont le même slug
    orphan_count = await reassociate_orphan_backups(db, app)
    if orphan_count > 0:
        logger.info(f"📦 {orphan_count} backup(s) orphelin(s) réassocié(s) à l'application '{app.slug}'")
    
    # Si l'app est un service partagé, l'ajouter à tous les SA existants
    shared_added_count = 0
    if app_data.is_shared_service:
        shared_added_count = await add_shared_service_to_all_service_accounts(db, app)
        await db.commit()
    
    # Notifier les clients SSE de la nouvelle application
    notify_event("apps_updated", {"action": "created", "app_slug": app.slug, "app_name": app.name})
    
    response = {
        "application": {
            "id": app.id,
            "name": app.name,
            "slug": app.slug,
            "description": app.description,
            "icon": app.icon,
            "color": app.color,
            "api_url": app.api_url,
            "frontend_url": app.frontend_url,
            "callback_url": app.callback_url,
            "dns_name": app.dns_name,
            "is_active": app.is_active,
            "requires_auth": app.requires_auth,
            "is_shared_service": app.is_shared_service,
            "created_at": app.created_at
        }
    }
    
    # Ajouter info sur le partage M2M si applicable
    if app_data.is_shared_service and shared_added_count > 0:
        response["shared_service_info"] = {
            "message": f"🔗 Service partagé ajouté aux permissions de {shared_added_count} Service Account(s)",
            "service_accounts_updated": shared_added_count
        }
    
    if service_account_info:
        response["service_account"] = service_account_info
    else:
        response["hint"] = "💡 Pour créer un service account M2M, ajoutez 'create_service_account: true' ou utilisez POST /api/service-accounts/"

    # Chantier B : publier immédiatement la nouvelle app dans la zone de routage
    try:
        from app.routing_service import regenerate as _regenerate_routing
        await _regenerate_routing()
    except Exception:
        pass

    return response


# ===== Auto-Registration Endpoints =====

@router.post("/allocate-ports", response_model=AllocatePortsResponse)
async def allocate_ports(
    request: Request,
    payload: AllocatePortsRequest,
    db: AsyncSession = Depends(get_db),
    _direct: None = Depends(require_direct_entry),
):
    """Attribue dynamiquement les ports d'une application (pré-vol).

    ⚠️ Accessible UNIQUEMENT depuis les réseaux Docker / whitelist (IP).
    Idempotent : un même (slug, host) reçoit toujours les mêmes ports.
    """
    client_ip = request.client.host if request.client else None
    if not is_docker_network_ip(client_ip):
        logger.warning(f"🚫 allocate-ports refusé depuis IP non autorisée: {client_ip}")
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Allocation autorisée uniquement depuis le réseau Docker (IP: {client_ip})",
        )

    host = payload.host or settings.get_hub_host()
    try:
        alloc, reused = await allocate_ports_for_app(
            db, payload.slug, host, settings,
            desired_api_port=payload.api_port,
            desired_frontend_port=payload.frontend_port,
        )
    except PortAllocationConflict as e:
        logger.warning(f"⚠️ allocate-ports : ports souhaités refusés pour '{payload.slug}': {e}")
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))
    except PortPoolExhausted as e:
        logger.error(f"❌ Pool de ports saturé pour '{payload.slug}': {e}")
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))
    except SubnetPoolExhausted as e:
        logger.error(f"❌ Pool de sous-réseaux saturé pour '{payload.slug}': {e}")
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))

    return AllocatePortsResponse(
        api_port=alloc.api_port,
        frontend_port=alloc.frontend_port,
        frontend_https_port=alloc.frontend_https_port,
        subnet=alloc.subnet,
        host=host,
        reused=reused,
    )


@router.get("/admin/ports/status", response_model=PortsStatusResponse)
async def ports_status(
    db: AsyncSession = Depends(get_db),
    current_admin: User = Depends(get_current_admin),
):
    """État du pool de ports d'applications (admin)."""
    from app.models import PortAllocation as _PA

    allocs = (await db.execute(select(_PA))).scalars().all()
    used_api = sorted({a.api_port for a in allocs})
    used_frontend = sorted(
        {a.frontend_port for a in allocs} | {a.frontend_https_port for a in allocs}
    )

    api_lo, api_hi = settings.app_port_api_start, settings.app_port_api_end
    fe_lo, fe_hi = settings.app_port_frontend_start, settings.app_port_frontend_end

    occupied = await docker_occupied_ports(settings, settings.get_hub_host())
    occupied_api = {p for p in occupied if api_lo <= p <= api_hi}
    occupied_fe = {p for p in occupied if fe_lo <= p <= fe_hi}
    host_occupied_ports = sorted(occupied_api | occupied_fe)

    api_total = api_hi - api_lo + 1
    frontend_slots = len(range(fe_lo, fe_hi, 2))

    fe_used = set(used_frontend) | occupied_fe
    blocked_slots = sum(
        1 for p in range(fe_lo, fe_hi, 2) if p in fe_used or (p + 1) in fe_used
    )

    return PortsStatusResponse(
        api_range=[api_lo, api_hi],
        frontend_range=[fe_lo, fe_hi],
        used_api_ports=used_api,
        used_frontend_ports=used_frontend,
        free_api_count=api_total - len(set(used_api) | occupied_api),
        free_frontend_count=frontend_slots - blocked_slots,
        host_occupied_ports=host_occupied_ports,
        allocations=[
            PortAllocationItem(
                id=a.id,
                app_slug=a.app_slug,
                host=a.host,
                api_port=a.api_port,
                frontend_port=a.frontend_port,
                frontend_https_port=a.frontend_https_port,
                subnet=a.subnet,
            )
            for a in allocs
        ],
    )


@router.delete("/admin/ports/allocations/{alloc_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_port_allocation(
    alloc_id: int,
    db: AsyncSession = Depends(get_db),
    current_admin: User = Depends(get_current_admin),
):
    """Supprime manuellement une allocation de ports (admin).

    Utile pour nettoyer une allocation orpheline (app supprimée hors HUB,
    ancien test, etc.) et rendre les ports au pool.
    """
    from app.models import PortAllocation as _PA

    alloc = (
        await db.execute(select(_PA).where(_PA.id == alloc_id))
    ).scalar_one_or_none()
    if not alloc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Allocation non trouvée")

    await db.delete(alloc)
    await db.commit()
    logger.info("🧹 Allocation de ports #%d (%s) supprimée par %s", alloc_id, alloc.app_slug, current_admin.username)


@router.delete("/workshop-registry/{ws_slug}")
async def purge_workshop_registry(
    ws_slug: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    _direct: None = Depends(require_direct_entry),
):
    """Purge interne de la fiche Hub d'un atelier ({slug}-ws) — appelé par hubctl.

    Design 28/11/2026 « cycle atelier sans fantôme » : hubctl (depuis l'hôte,
    localhost:{HUB_API_PORT}) purge la fiche à la suppression d'atelier
    (best-effort) et à la création (fail-hard), pour qu'un atelier recyclé
    obtienne toujours une inscription fraîche (credentials M2M neufs).
    Même modèle de sécurité que /register : réseau Docker uniquement
    (require_direct_entry + IP whitelist), pas de bearer.

    Idempotent : fiche absente → {"deleted": false} (jamais 404).
    Garde-fous : slug suffixé -ws (422) ET fiche is_workshop=True
    (403 « fiche non-atelier ») — jamais une fiche prod.
    """
    client_ip = request.client.host if request.client else None
    if not is_docker_network_ip(client_ip):
        logger.warning(f"🚫 Purge fiche atelier '{ws_slug}' refusée depuis IP non autorisée: {client_ip}")
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Purge de fiche atelier autorisée uniquement depuis le réseau Docker (IP: {client_ip})"
        )
    if not ws_slug.endswith("-ws"):
        # littéral 422 : HTTP_422_UNPROCESSABLE_ENTITY est déprécié (starlette)
        raise HTTPException(
            status_code=422,
            detail="Slug d'atelier attendu (suffixe -ws)",
        )
    result = await db.execute(
        select(Application)
        .options(selectinload(Application.service_accounts))
        .where(Application.slug == ws_slug)
    )
    app = result.scalar_one_or_none()
    if app is None:
        logger.info(f"🗑 Purge fiche atelier '{ws_slug}' depuis {client_ip} : absente (idempotent)")
        return {"deleted": False, "app_slug": ws_slug}
    if not app.is_workshop:
        logger.warning(
            f"🚫 Purge fiche '{ws_slug}' refusée depuis {client_ip} : "
            f"fiche non-atelier (is_workshop=False)"
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="fiche non-atelier, purge refusée",
        )
    details = await delete_app_cascade(db, app)
    await db.commit()
    logger.info(
        f"🗑 Purge fiche atelier '{ws_slug}' depuis {client_ip} : supprimée "
        f"({len(details.get('deleted_service_accounts', []))} SA owner)"
    )
    return {"deleted": True, "app_slug": ws_slug, "details": details}


@router.post("/register", response_model=AppRegisterResponse)
async def register_app(
    app_data: AppRegisterRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    token: Optional[str] = Depends(optional_oauth2_scheme),
    _direct: None = Depends(require_direct_entry),
):
    """
    Auto-enregistrement d'une application depuis le réseau Docker.

    🔶 LEGACY : l'authentification par IP Docker sera supprimée après migration
    complète des applications vers le mode M2M enforced. Les nouvelles apps
    doivent fournir un token service account (Bearer) pour bénéficier du mode
    renforcé et de l'audit complet.

    ⚠️ Accessible UNIQUEMENT depuis les réseaux Docker (IP whitelist).
    ⚠️ SÉCURITÉ : Les apps auto-enregistrées sont en statut "pending" et
       nécessitent une approbation admin via /api/apps/{slug}/approve
    
    L'application envoie son slug (défini dans son .env) et reçoit :
    - Ses credentials M2M (client_id, client_secret) si nouvelle app
    - L'app reste en statut "pending" jusqu'à approbation admin
    
    Flux :
    1. L'app démarre et appelle cet endpoint avec son slug
    2. Le Hub crée l'app en statut "pending" + service account (inactifs)
    3. L'app reçoit ses credentials (valides mais app inactive)
    4. Un admin doit approuver l'app via l'interface ou l'API
    5. Une fois approuvée, l'app et son SA deviennent actifs
    6. Si is_shared=true, l'app sera ajoutée à tous les SA lors de l'approbation
    """
    client_ip = request.client.host if request.client else None
    
    # Vérifier que l'IP provient d'un réseau Docker
    if not is_docker_network_ip(client_ip):
        logger.warning(f"🚫 Tentative d'auto-enregistrement depuis IP non autorisée: {client_ip}")
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Auto-enregistrement autorisé uniquement depuis le réseau Docker (IP: {client_ip})"
        )
    
    logger.info(f"📝 Demande d'auto-enregistrement pour '{app_data.slug}' depuis {client_ip}")
    
    # Vérifier si l'application existe déjà
    result = await db.execute(
        select(Application)
        .options(selectinload(Application.service_accounts))
        .where(Application.slug == app_data.slug)
    )
    existing_app = result.scalar_one_or_none()
    registration_sa = await _service_account_from_m2m_token(token, db) if token else None

    # Register idempotent (anti-course multi-instances au boot) : le marqueur
    # seul ne suffit pas — il exige la PREUVE M2M (token valide, résolu dans
    # registration_sa ci-dessus) ET que ce token soit celui du SA owner de
    # l'app (vérifié au moment de la rotation, via is_owner_service_account).
    # Preuve sans marqueur (socle avant 2.40) → rotation, comme avant. Sans
    # preuve du propriétaire → 401 si son compte existe encore (contrôle
    # ci-dessous) ; sinon self-healing.
    idempotent = request.headers.get("X-Hub-Register-Idempotent") == "1"

    replaced = False
    old_app_info = None
    
    if existing_app:
        if registration_sa and existing_app not in registration_sa.applications:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Le service account ne peut pas réinscrire cette application",
            )
        # Règle générale (25/11/2026, autrefois réservée au mode enforced) :
        # modifier une application existante exige le jeton de son compte de
        # service PROPRIÉTAIRE. Un jeton absent, invalide, ou celui d'un compte
        # simplement lié vaut absence de jeton.
        # Exception conservée — si le compte propriétaire a disparu, exiger un
        # jeton est impossible (aucun compte vivant ne peut en minter) : la
        # ré-inscription sans jeton, depuis un réseau autorisé (IP vérifiée plus
        # haut), reste la seule voie de réparation. Le flow T1 plus bas recrée
        # le compte, retourne des credentials frais et audite m2m_sa_recreated
        # (incident du 16/11/2026, serveur distant).
        owner_sa_present = any(
            is_owner_service_account(sa, app_data.slug, existing_app.name)
            for sa in existing_app.service_accounts
        )
        owner_authenticated = (
            registration_sa is not None
            and existing_app in registration_sa.applications
            and is_owner_service_account(registration_sa, app_data.slug, existing_app.name)
        )
        if owner_sa_present and not owner_authenticated:
            raison = "jeton absent" if registration_sa is None else "compte de service non propriétaire"
            logger.warning(
                f"🚫 Ré-inscription de '{app_data.slug}' refusée depuis {client_ip} ({raison}) : "
                f"token M2M du propriétaire requis"
            )
            if raison == "jeton absent":
                # État des impasses M2M (spec 2026-12-06, § 6.2) : seul un refus
                # SANS jeton est compté — le jeton d'un compte lié non
                # propriétaire n'atteste pas d'un secret perdu. Commit
                # explicite : la session de la porte ne commite pas d'elle-même,
                # la ligne serait perdue au 401.
                # Un échec ici ne remplace JAMAIS le refus de sécurité : le 401
                # est rendu quoi qu'il arrive, avec son slug (sans cette garde :
                # un 500, et une ligne d'erreur sans slug). Cas réel sous
                # PostgreSQL : app supprimée entre le SELECT et l'INSERT →
                # violation de clé étrangère. L'avertissement ne porte ni secret
                # ni jeton (slug et erreur de la base seulement).
                try:
                    await m2m_heal.record_refusal(db, app_data.slug, client_ip)
                    await db.commit()
                except Exception as e:
                    try:
                        await db.rollback()
                    except Exception as rollback_exc:
                        logger.warning(
                            f"⚠️ Rollback impossible après un échec d'écriture de l'état "
                            f"M2M de '{app_data.slug}' : {rollback_exc}"
                        )
                    logger.warning(
                        f"⚠️ État des impasses M2M non écrit pour '{app_data.slug}' "
                        f"(refus 401 conservé) : {e}"
                    )
            exc = HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Token M2M requis pour réinscrire cette application",
            )
            # L'app visée est connue ici, pas forcément côté appelant (en-tête
            # X-Slug absent ou divergent) : le handler global journalise ce slug
            # dans error_logs (cf. _log_error_to_db dans main.py).
            exc.source_app_slug = app_data.slug
            raise exc
        # Application existante - vérifier si on doit la remplacer ou mettre à jour
        if settings.force_replace_app:
            logger.info(f"🔄 Remplacement automatique de l'application '{app_data.slug}' (FORCE_REPLACE_APP=true)")
            
            # Sauvegarder les infos pour l'audit
            old_app_info = await delete_app_cascade(db, existing_app, delete_credentials_file=True)
            await db.flush()  # Flush pour libérer le slug
            replaced = True
            
            logger.info(f"✅ Ancienne application '{app_data.slug}' supprimée, recréation en cours...")
        else:
            # Mode sans remplacement - MAIS mettre à jour les URLs et infos si nécessaire
            logger.info(f"⚠️ Application '{app_data.slug}' déjà enregistrée, vérification des mises à jour...")

            # Le chemin idempotent (décidé plus bas, à la sélection du SA owner)
            # conserve le secret : résolu ICI tant que la relation service_accounts
            # est fraîche (les commit/refresh des mises à jour l'expirent), pour
            # rendre l'audit de réinscription discriminant (review 24/11/2026).
            idempotent_owner_path = (
                idempotent
                and registration_sa is not None
                and any(
                    sa.id == registration_sa.id
                    and is_owner_service_account(sa, app_data.slug, existing_app.name)
                    for sa in existing_app.service_accounts
                )
            )

            updated_fields = []
            if registration_sa and existing_app.m2m_enforcement_mode != "enforced":
                existing_app.m2m_enforcement_mode = "enforced"
                updated_fields.append("m2m_enforcement_mode: compat → enforced")
            # Utiliser custom_host si fourni (app distante), sinon le host du HUB
            if app_data.custom_host:
                host = app_data.custom_host
            else:
                host = settings.get_hub_host()
            
            # Mettre à jour les URLs si les ports ont changé
            new_api_url = f"http://{host}:{app_data.api_port}"
            if existing_app.api_url != new_api_url:
                old_value = existing_app.api_url
                existing_app.api_url = new_api_url
                updated_fields.append(f"api_url: {old_value} → {new_api_url}")
                logger.info(f"🔄 Mise à jour api_url: {old_value} → {new_api_url}")
            
            # Mettre à jour frontend URL si port fourni
            frontend_https_port = getattr(app_data, 'frontend_https_port', None)
            if app_data.frontend_port:
                if frontend_https_port:
                    new_frontend_url = f"https://{host}:{frontend_https_port}"
                else:
                    new_frontend_url = f"http://{host}:{app_data.frontend_port}"
            else:
                new_frontend_url = None
            
            if new_frontend_url and existing_app.frontend_url != new_frontend_url:
                old_value = existing_app.frontend_url
                existing_app.frontend_url = new_frontend_url
                existing_app.callback_url = f"{new_frontend_url}/callback"
                updated_fields.append(f"frontend_url: {old_value} → {new_frontend_url}")
                logger.info(f"🔄 Mise à jour frontend_url: {old_value} → {new_frontend_url}")
            
            # Mettre à jour frontend_https_port
            if existing_app.frontend_https_port != frontend_https_port:
                old_https_port = existing_app.frontend_https_port
                existing_app.frontend_https_port = frontend_https_port
                updated_fields.append(f"frontend_https_port: {old_https_port} → {frontend_https_port}")
                logger.info(f"🔄 Mise à jour frontend_https_port: {old_https_port} → {frontend_https_port}")
            
            # Mettre à jour is_shared_service si différent
            if existing_app.is_shared_service != app_data.is_shared:
                old_shared = existing_app.is_shared_service
                existing_app.is_shared_service = app_data.is_shared
                updated_fields.append(f"is_shared: {old_shared} → {app_data.is_shared}")
                logger.info(f"🔄 Mise à jour is_shared_service: {old_shared} → {app_data.is_shared}")
            
            # Mettre à jour is_remote (sur un serveur différent du Hub)
            is_now_remote = app_data.custom_host and app_data.custom_host != settings.get_hub_host()
            if existing_app.is_remote != is_now_remote:
                old_remote = existing_app.is_remote
                existing_app.is_remote = is_now_remote
                updated_fields.append(f"is_remote: {old_remote} → {is_now_remote}")
                logger.info(f"🔄 Mise à jour is_remote: {old_remote} → {is_now_remote}")
            
            # Recalculer is_workshop depuis le slug
            is_now_workshop = app_data.slug.endswith("-ws")
            if existing_app.is_workshop != is_now_workshop:
                old_workshop = existing_app.is_workshop
                existing_app.is_workshop = is_now_workshop
                updated_fields.append(f"is_workshop: {old_workshop} → {is_now_workshop}")
                logger.info(f"🔄 Mise à jour is_workshop: {old_workshop} → {is_now_workshop}")

            # WORKSHOP DEV AUTO-APPROVAL (ré-enregistrement) :
            # Si l'atelier était en pending et que l'app de base est approuvée
            # en prod, l'auto-approuver — pas besoin d'intervention admin en DEV.
            workshop_auto_approved = False
            if is_now_workshop and existing_app.approval_status == ApprovalStatus.pending:
                base_slug_rr = app_data.slug[:-3]  # retirer "-ws"
                base_app_rr = None
                if base_slug_rr:
                    result = await db.execute(
                        select(Application).where(
                            Application.slug == base_slug_rr,
                            Application.approval_status == ApprovalStatus.approved
                        )
                    )
                    base_app_rr = result.scalar_one_or_none()
                    if base_app_rr is None:
                        # Fallback par NOM (incident 09-10/11/2026) : le slug
                        # de l'app principale peut différer du préfixe du slug
                        # atelier (ex. `exemple-app-5-ws` vs `exemple-app-5-base`).
                        # Sans ce fallback l'atelier reste pending à vie et
                        # l'app martèle register/token (SA désactivé → 403).
                        lookup_name = app_data.name or existing_app.name
                        if lookup_name:
                            result = await db.execute(
                                select(Application).where(
                                    Application.name == lookup_name,
                                    Application.approval_status == ApprovalStatus.approved,
                                    Application.is_workshop.is_(False),
                                ).limit(2)
                            )
                            base_candidates_rr = result.scalars().all()
                            if len(base_candidates_rr) == 1:
                                base_app_rr = base_candidates_rr[0]
                                logger.info(
                                    f"🔁 Atelier '{app_data.slug}' : app de base "
                                    f"résolue par nom '{lookup_name}' → "
                                    f"'{base_app_rr.slug}' (slug dérivé "
                                    f"'{base_slug_rr}' sans correspondance)"
                                )
                if base_app_rr:
                    existing_app.approval_status = ApprovalStatus.approved
                    existing_app.is_active = True
                    existing_app.approved_at = utcnow()
                    existing_app.approved_by_id = None
                    workshop_auto_approved = True
                    updated_fields.append("approval_status: pending → approved (atelier auto-approuvé)")
                    logger.info(
                        f"🚀 Atelier '{app_data.slug}' auto-approuvé au ré-enregistrement "
                        f"(app de base '{base_app_rr.slug}' déjà approuvée)"
                    )

            # Mettre à jour le nom si fourni et différent
            if app_data.name and existing_app.name != app_data.name:
                old_value = existing_app.name
                existing_app.name = app_data.name
                # Le compte propriétaire (reconnu par son nom) suit le renommage.
                await rename_owner_service_accounts(db, existing_app, old_value)
                updated_fields.append(f"name: {old_value} → {app_data.name}")
            
            # Mettre à jour la description si fournie et différente
            if app_data.description and existing_app.description != app_data.description:
                existing_app.description = app_data.description
                updated_fields.append("description mise à jour")
            
            # Mettre à jour la version si fournie et différente
            if app_data.version and existing_app.version != app_data.version:
                old_value = existing_app.version
                existing_app.version = app_data.version
                updated_fields.append(f"version: {old_value} → {app_data.version}")

            # Backfill opportuniste de git_repo_url depuis le clone local
            # (hubctl install/update) — ne JAMAIS écraser une URL saisie
            # manuellement.
            if not existing_app.git_repo_url:
                from app.workshop_service import local_repo_origin_url
                origin = await local_repo_origin_url(app_data.slug)
                if origin:
                    existing_app.git_repo_url = origin
                    updated_fields.append("git_repo_url détectée depuis le dépôt local")
            
            # Mettre à jour la spec OpenAPI si fournie
            if app_data.api_endpoints:
                filtered_spec, total_ep, filtered_ep = filter_openapi_spec(app_data.api_endpoints)
                existing_app.api_endpoints = filtered_spec
                existing_app.api_endpoints_updated_at = utcnow()
                updated_fields.append(f"api_endpoints: {total_ep - filtered_ep} endpoints métier")
            
            # Commit les changements si nécessaire
            if updated_fields:
                await db.commit()
                await db.refresh(existing_app)
                
                # Logger l'action de mise à jour
                await log_action(
                    db=db,
                    user_id=None,  # Action système (auto-registration)
                    action="update_app_urls",
                    target=app_data.slug,
                    ip_address=client_ip,
                    user_agent=None,
                    details=f"Mise à jour automatique via auto-registration: {', '.join(updated_fields)}"
                )
                await db.commit()
                
                # Notifier les clients SSE de la mise à jour
                notify_event("apps_updated", {
                    "action": "updated", 
                    "app_slug": existing_app.slug, 
                    "app_name": existing_app.name, 
                    "source": "auto-register",
                    "updates": updated_fields
                })
                
                message = f"✅ Application '{app_data.slug}' mise à jour: {', '.join(updated_fields)}"
                logger.info(message)
            else:
                message = f"Application '{app_data.slug}' déjà enregistrée (aucune modification nécessaire). Utilisez /api/apps/me/credentials pour récupérer vos credentials."
                logger.info(f"✅ {message}")

            if registration_sa is None:
                await log_action(
                    db=db,
                    user_id=None,
                    service_account_id=None,
                    action="legacy_reregistration",
                    target=app_data.slug,
                    request=request,
                    response_status=status.HTTP_200_OK,
                    # Sans jeton, on n'arrive ici que si le compte propriétaire a
                    # disparu (sinon 401 plus haut) : l'audit en donne le motif.
                    details="Réinscription sans token : SA owner absent (self-healing)",
                )
                await db.commit()
            else:
                await log_action(
                    db=db,
                    user_id=None,
                    service_account_id=registration_sa.id,
                    action="m2m_reregistration_enforced",
                    target=app_data.slug,
                    request=request,
                    response_status=status.HTTP_200_OK,
                    details=(
                        "Réinscription authentifiée par service account — secret conservé (idempotent)"
                        if idempotent_owner_path
                        else "Réinscription authentifiée par service account"
                    ),
                )
                await db.commit()
            
            # Trouver le service account associé (rechargement explicite après refresh)
            result_sa = await db.execute(
                select(Application)
                .options(selectinload(Application.service_accounts))
                .where(Application.id == existing_app.id)
            )
            existing_app = result_sa.scalar_one()
            # Ne sélectionner que le SA "propriétaire" de cette app. Pour une
            # app partagée, la relation N-N contient aussi les SA des autres
            # apps (accès shared) : rotationner leur secret casserait leur M2M
            # (bug réel : SA de Philia Proxy livré à Exemple App 8).
            sa = next(
                (
                    sa
                    for sa in existing_app.service_accounts
                    if is_owner_service_account(sa, app_data.slug, existing_app.name)
                ),
                None,
            )
            
            # Régénérer le secret M2M : l'app a prouvé qu'elle est le
            # propriétaire (jeton valide) sans le marqueur idempotent — socle
            # avant 2.40 : rotation, comme avant. Un jeton absent ou non
            # propriétaire ne peut plus venir ici (401 plus haut, ou compte
            # propriétaire absent → recréation T1 plus bas).
            if sa:
                # Activer le SA si l'atelier vient d'être auto-approuvé au ré-enregistrement
                if workshop_auto_approved and not sa.is_active:
                    sa.is_active = True
                    logger.info(f"✅ SA activé pour atelier auto-approuvé '{app_data.slug}'")

                # Register idempotent : marqueur + preuve M2M valide ET le SA
                # du token EST le SA owner (sélectionné ci-dessus via
                # is_owner_service_account) → conserver le secret, AUCUNE
                # rotation. Au boot simultané de N instances, les registers
                # croisés ne s'invalident plus mutuellement : l'instance qui
                # détient encore le bon secret le prouve via son token.
                # Sinon (preuve du propriétaire sans marqueur : socle avant
                # 2.40) → rotation ci-dessous, comportement inchangé.
                if idempotent and registration_sa is not None and registration_sa.id == sa.id:
                    logger.info(f"register idempotent — secret conservé (slug={app_data.slug})")
                    return AppRegisterResponse(
                        message=message,
                        application=AppResponse.model_validate(existing_app),
                        credentials={"client_id": sa.client_id},
                        is_new=False,
                        secret_rotated=False,
                    )

                client_secret = ServiceAccount.generate_client_secret()
                sa.client_secret_hash = get_password_hash(client_secret)
                await db.commit()
                # Sync du fichier de credentials — parité avec le chemin T1
                # ci-dessus et regenerate-secret : sans cela le fichier garde
                # l'ancien secret tandis que la DB a le nouveau hash →
                # verify_password(fichier, hash) = False, mint M2M 401
                # (incident du 04/12/2026 : app « hors ligne » après un
                # ré-enregistrement rotatif, fichier jamais resynchronisé).
                save_service_account_credentials(
                    name=app_data.slug,
                    client_id=sa.client_id,
                    client_secret=client_secret,
                    app_slugs=[a.slug for a in sa.applications],
                )
                logger.info(f"🔑 Secret M2M régénéré pour '{app_data.slug}' (ré-enregistrement)")
            else:
                # T1 (self-healing) : app existante dont le SA a disparu
                # (ex: delete_app en cascade d'une inscription doublon, puis
                # ré-enregistrement). On recrée un SA dédié et on retourne des
                # credentials frais — même contrat que la rotation ci-dessus.
                new_client_id = ServiceAccount.generate_client_id()
                client_secret = ServiceAccount.generate_client_secret()
                sa = ServiceAccount(
                    name=f"SA - {existing_app.name}",
                    description=f"Service account M2M de '{existing_app.slug}' (recréé automatiquement au ré-enregistrement)",
                    client_id=new_client_id,
                    client_secret_hash=get_password_hash(client_secret),
                    is_active=True,
                )
                db.add(sa)
                sa.applications.append(existing_app)

                # Associer les shared services (AN-2 : helper central, parité
                # de contexte atelier)
                await grant_shared_apps_to_sa(db, sa)

                await db.commit()

                await log_action(
                    db=db,
                    user_id=None,
                    service_account_id=sa.id,
                    action="m2m_sa_recreated",
                    target=app_data.slug,
                    request=request,
                    response_status=status.HTTP_200_OK,
                    details=f"Service account recréé pour '{existing_app.slug}' (SA absent au ré-enregistrement, IP trusted {client_ip})",
                )
                await db.commit()

                save_service_account_credentials(
                    name=existing_app.slug,
                    client_id=new_client_id,
                    client_secret=client_secret,
                    app_slugs=[a.slug for a in sa.applications],
                )
                logger.info(f"🔧 SA recréé pour '{app_data.slug}' (ré-enregistrement sans SA)")
            
            return AppRegisterResponse(
                message=message,
                application=AppResponse.model_validate(existing_app),
                credentials={"client_id": sa.client_id, "client_secret": client_secret} if sa else None,
                is_new=False
            )
    
    # Nouvelle application (ou remplacement) - créer l'app et le service account
    # Utiliser custom_host si fourni, sinon le host du Hub
    if app_data.custom_host:
        host = app_data.custom_host
    else:
        host = settings.get_hub_host()
    
    # Déterminer si c'est une app distante (sur un serveur différent du Hub)
    is_remote = app_data.custom_host and app_data.custom_host != settings.get_hub_host()
    if is_remote:
        logger.info(f"🌐 Application DISTANTE détectée - host: {host} (IP source: {client_ip})")
    else:
        logger.info(f"📍 Application LOCALE détectée - host: {host} (IP source: {client_ip})")
    
    # Construire l'URL API
    api_url = f"http://{host}:{app_data.api_port}"
    
    # Construire l'URL frontend si port fourni
    frontend_https_port = getattr(app_data, 'frontend_https_port', None)
    if app_data.frontend_port:
        if frontend_https_port:
            frontend_url = f"https://{host}:{frontend_https_port}"
        else:
            frontend_url = f"http://{host}:{app_data.frontend_port}"
    else:
        frontend_url = None
    callback_url = f"{frontend_url}/callback" if frontend_url else None
    
    is_workshop = app_data.slug.endswith("-ws")

    # WORKSHOP DEV AUTO-APPROVAL :
    # En mode DEV (hubctl --dev), les apps atelier (slug-ws) sont des clones
    # d'une app de production déjà validée. Inutile de forcer l'admin à les
    # approuver une par une : si l'app de base (sans "-ws") est déjà approuvée,
    # l'atelier est auto-approuvé immédiatement.
    auto_approve_workshop = False
    base_slug = None
    if is_workshop:
        base_slug = app_data.slug[:-3]  # retirer le suffixe "-ws"
        if base_slug:
            result = await db.execute(
                select(Application).where(
                    Application.slug == base_slug,
                    Application.approval_status == ApprovalStatus.approved
                )
            )
            base_app = result.scalar_one_or_none()
            if base_app is None and app_data.name:
                # Fallback par NOM (incident 09-10/11/2026) : le slug de
                # l'app principale peut différer du préfixe du slug atelier
                # (ex. atelier `exemple-app-5-ws` vs app `exemple-app-5-base`).
                # L'atelier hérite du nom de l'app principale : si une app
                # approuvée NON-atelier porte ce nom, c'est la base.
                result = await db.execute(
                    select(Application).where(
                        Application.name == app_data.name,
                        Application.approval_status == ApprovalStatus.approved,
                        Application.is_workshop.is_(False),
                    ).limit(2)
                )
                base_candidates = result.scalars().all()
                if len(base_candidates) == 1:
                    base_app = base_candidates[0]
                    base_slug = base_app.slug
                    logger.info(
                        f"🔁 Atelier '{app_data.slug}' : app de base résolue "
                        f"par nom '{app_data.name}' → '{base_app.slug}' "
                        f"(slug dérivé '{app_data.slug[:-3]}' sans correspondance)"
                    )
            auto_approve_workshop = base_app is not None
            if auto_approve_workshop:
                logger.info(
                    f"🚀 Atelier '{app_data.slug}' auto-approuvé "
                    f"(app de base '{base_slug}' déjà approuvée en production)"
                )

    # Description enrichie pour les apps distantes et workshops
    description = app_data.description
    if not description:
        if auto_approve_workshop:
            description = f"Atelier de {base_slug} (auto-approuvé — clone DEV)"
        elif is_remote:
            description = f"Application {app_data.slug} (auto-enregistrée depuis serveur distant {client_ip}, en attente d'approbation)"
        else:
            description = f"Application {app_data.slug} (auto-enregistrée, en attente d'approbation)"

    now_ts = utcnow()

    app = Application(
        name=app_data.name or app_data.slug.replace("-", " ").title(),
        slug=app_data.slug,
        description=description,
        api_url=api_url,
        frontend_url=frontend_url,
        callback_url=callback_url,
        frontend_https_port=frontend_https_port,
        requires_auth=True,
        is_shared_service=app_data.is_shared,  # Permet l'accès M2M si True
        is_remote=is_remote,  # Marquer comme app distante si custom_host fourni
        registered_from_ip=client_ip,  # Enregistrer l'IP source
        version=app_data.version,  # Version de l'app, capturée à l'enregistrement
        approval_status=ApprovalStatus.approved if auto_approve_workshop else ApprovalStatus.pending,
        is_active=auto_approve_workshop,  # Actif immédiatement si auto-approuvé
        approved_at=now_ts if auto_approve_workshop else None,
        approved_by_id=None,  # Système (auto-approbation workshop DEV)
        is_workshop=is_workshop
    )

    # Backfill opportuniste de git_repo_url depuis le clone local
    if not app.git_repo_url:
        from app.workshop_service import local_repo_origin_url
        origin = await local_repo_origin_url(app_data.slug)
        if origin:
            app.git_repo_url = origin
            logger.info(f"🔗 git_repo_url détectée depuis le dépôt local pour '{app_data.slug}'")

    # Stocker la spec OpenAPI si fournie (avec filtrage automatique)
    if app_data.api_endpoints:
        filtered_spec, total_ep, filtered_ep = filter_openapi_spec(app_data.api_endpoints)
        app.api_endpoints = filtered_spec
        app.api_endpoints_updated_at = utcnow()
        logger.info(f"📋 Spec OpenAPI reçue à l'enregistrement de '{app_data.slug}': {total_ep - filtered_ep} endpoints métier, {filtered_ep} techniques exclus")
    
    db.add(app)
    await db.flush()
    
    if auto_approve_workshop:
        logger.info(f"🚀 Application atelier '{app_data.slug}' créée avec AUTO-APPROBATION (base: {base_slug})")
    elif is_remote:
        logger.info(f"🔒🌐 Application DISTANTE '{app_data.slug}' créée en statut PENDING (host: {host}, IP source: {client_ip})")
    else:
        logger.info(f"🔒 Application '{app_data.slug}' créée en statut PENDING (en attente d'approbation admin)")
    
    # Créer le service account automatiquement
    client_id = ServiceAccount.generate_client_id()
    client_secret = ServiceAccount.generate_client_secret()
    
    sa_desc = f"Service account auto-créé pour {app.name}"
    if not auto_approve_workshop:
        sa_desc += " (en attente d'approbation)"
    
    service_account = ServiceAccount(
        name=f"SA - {app.name}",
        description=sa_desc,
        client_id=client_id,
        client_secret_hash=get_password_hash(client_secret),
        is_active=auto_approve_workshop  # Actif immédiatement si auto-approuvé
    )
    db.add(service_account)
    await db.flush()
    
    # Associer le service account à l'application
    result = await db.execute(
        select(ServiceAccount)
        .options(selectinload(ServiceAccount.applications))
        .where(ServiceAccount.id == service_account.id)
    )
    service_account = result.scalar_one()
    service_account.applications.append(app)
    
    # NOTE: Les services partagés seront ajoutés lors de l'approbation
    # Pour l'instant, on note juste quels services sont disponibles
    shared_slugs = []
    
    # Logger l'audit si c'est un remplacement (action système sans user_id)
    if replaced:
        deleted_sa_names = [sa["name"] for sa in old_app_info.get("deleted_service_accounts", [])]
        await log_action(
            db=db,
            user_id=None,  # Action système (auto-registration)
            action="replace_app",
            target=app_data.slug,
            ip_address=client_ip,
            user_agent=None,
            details=f"Remplacement automatique de l'application '{app_data.slug}' via auto-registration. Anciens SA supprimés: {deleted_sa_names}"
        )
    
    await db.commit()
    await db.refresh(app)
    
    # Réassocier les backups orphelins qui ont le même slug
    # Cela permet de récupérer les sauvegardes d'une app précédemment supprimée
    orphan_count = await reassociate_orphan_backups(db, app)
    if orphan_count > 0:
        logger.info(f"📦 {orphan_count} backup(s) orphelin(s) réassocié(s) à l'application '{app.slug}'")
    
    # Si l'app est un service partagé (is_shared=True), l'ajouter à tous les SA existants
    shared_added_count = 0
    if app_data.is_shared:
        shared_added_count = await add_shared_service_to_all_service_accounts(db, app)
        if shared_added_count > 0:
            await db.commit()
            logger.info(f"🔗 Service partagé '{app.slug}' ajouté à {shared_added_count} Service Account(s) existants")
    
    # Notifier les clients SSE (auto-registration)
    action = "replaced" if replaced else "created"
    notify_event("apps_updated", {
        "action": action, 
        "app_slug": app.slug, 
        "app_name": app.name, 
        "source": "auto-register",
        "is_remote": is_remote
    })
    
    # Sauvegarder les credentials dans le fichier (backup)
    all_app_slugs = [app_data.slug] + shared_slugs
    save_service_account_credentials(
        name=app_data.slug,
        client_id=client_id,
        client_secret=client_secret,
        app_slugs=all_app_slugs
    )
    
    # Message adapté selon le statut d'approbation
    if auto_approve_workshop:
        message = f"🚀 Atelier '{app_data.slug}' enregistré et AUTO-APPROUVÉ (base: {base_slug})."
        message += " Credentials M2M actifs."
    elif is_remote:
        message = f"⏳🌐 Application DISTANTE '{app_data.slug}' enregistrée depuis {client_ip}. EN ATTENTE D'APPROBATION ADMIN."
        message += " Credentials M2M générés mais inactifs jusqu'à approbation."
    else:
        message = f"⏳ Application '{app_data.slug}' enregistrée avec succès. EN ATTENTE D'APPROBATION ADMIN."
        message += " Credentials M2M générés mais inactifs jusqu'à approbation."
    
    if app_data.is_shared and not auto_approve_workshop:
        message += " Le mode service partagé sera activé après approbation."
    
    if auto_approve_workshop:
        logger.info(f"📝 Atelier '{app_data.slug}' auto-enregistré depuis {client_ip} (AUTO-APPROVED)")
    else:
        logger.info(f"📝 Application '{app_data.slug}' auto-enregistrée depuis {client_ip} (PENDING, remote={is_remote})")
    
    return AppRegisterResponse(
        message=message,
        application=AppResponse.model_validate(app),
        credentials={
            "client_id": client_id,
            "client_secret": client_secret,
            "hub_host": settings.get_hub_host(),  # Toujours retourner le host du HUB pour la connexion
            "hub_api_port": settings.hub_api_port
        },
        is_new=True,
        pending_approval=not auto_approve_workshop,  # Pas d'attente si auto-approuvé
        secret_rotated=True,  # Chemin création : credentials fraîches émises (uniformité contrat register)
    )


@router.post("/auto-register", response_model=AppRegisterResponse)
async def admin_auto_register_app(
    app_data: AppRegisterRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(get_current_admin)
):
    """
    Auto-enregistrement d'une application déclenché par un admin.
    
    Permet à un administrateur de pré-créer une application avec ses
    credentials M2M, comme si l'application s'était auto-enregistrée.
    
    L'admin fournit juste le slug et les ports, le Hub génère le reste.
    Les credentials sont sauvegardés dans `secrets/service_accounts/`.
    
    **Si l'application existe déjà** :
    - Met à jour le statut `is_shared_service` si différent
    - Met à jour les URLs si les ports ont changé
    - Retourne les infos existantes (sans régénérer les credentials)
    """
    logger.info(f"📝 Auto-enregistrement admin pour '{app_data.slug}'")
    
    # Vérifier si l'application existe déjà
    result = await db.execute(
        select(Application)
        .options(selectinload(Application.service_accounts))
        .where(Application.slug == app_data.slug)
    )
    existing_app = result.scalar_one_or_none()
    
    if existing_app:
        # Application existante - mettre à jour si nécessaire
        logger.info(f"⚠️ Application '{app_data.slug}' déjà enregistrée, vérification des mises à jour...")
        
        updated_fields = []
        host = settings.get_hub_host()
        shared_changed = False
        old_shared_value = existing_app.is_shared_service
        
        # Mettre à jour is_shared_service si différent
        if existing_app.is_shared_service != app_data.is_shared:
            existing_app.is_shared_service = app_data.is_shared
            updated_fields.append(f"is_shared: {old_shared_value} → {app_data.is_shared}")
            shared_changed = True
            logger.info(f"🔄 Mise à jour is_shared_service: {old_shared_value} → {app_data.is_shared}")
        
        # Mettre à jour les URLs si les ports ont changé
        new_api_url = f"http://{host}:{app_data.api_port}"
        if existing_app.api_url != new_api_url:
            old_value = existing_app.api_url
            existing_app.api_url = new_api_url
            updated_fields.append(f"api_url: {old_value} → {new_api_url}")
        
        # Mettre à jour frontend URL si port fourni
        frontend_https_port = getattr(app_data, 'frontend_https_port', None)
        if app_data.frontend_port:
            if frontend_https_port:
                new_frontend_url = f"https://{host}:{frontend_https_port}"
            else:
                new_frontend_url = f"http://{host}:{app_data.frontend_port}"
        else:
            new_frontend_url = None
        
        if new_frontend_url and existing_app.frontend_url != new_frontend_url:
            old_value = existing_app.frontend_url
            existing_app.frontend_url = new_frontend_url
            existing_app.callback_url = f"{new_frontend_url}/callback"
            updated_fields.append(f"frontend_url: {old_value} → {new_frontend_url}")
        
        # Mettre à jour frontend_https_port
        if existing_app.frontend_https_port != frontend_https_port:
            old_https_port = existing_app.frontend_https_port
            existing_app.frontend_https_port = frontend_https_port
            updated_fields.append(f"frontend_https_port: {old_https_port} → {frontend_https_port}")
        
        # Mettre à jour le nom si fourni et différent
        if app_data.name and existing_app.name != app_data.name:
            old_value = existing_app.name
            existing_app.name = app_data.name
            # Le compte propriétaire (reconnu par son nom) suit le renommage.
            await rename_owner_service_accounts(db, existing_app, old_value)
            updated_fields.append(f"name: {old_value} → {app_data.name}")
        
        # Mettre à jour la description si fournie et différente
        if app_data.description and existing_app.description != app_data.description:
            existing_app.description = app_data.description
            updated_fields.append("description mise à jour")
        
        # Commit les changements si nécessaire
        if updated_fields:
            await db.commit()
            await db.refresh(existing_app)
            
            # Gérer les permissions M2M si is_shared a changé
            if shared_changed:
                if app_data.is_shared:
                    # Passé à True → Ajouter aux permissions de tous les SA
                    sa_count = await add_shared_service_to_all_service_accounts(db, existing_app)
                    if sa_count > 0:
                        await db.commit()
                        updated_fields.append(f"ajouté à {sa_count} SA")
                else:
                    # Passé à False → Retirer des permissions des SA (sauf propriétaire)
                    sa_count = await remove_shared_service_from_all_service_accounts(db, existing_app)
                    if sa_count > 0:
                        await db.commit()
                        updated_fields.append(f"retiré de {sa_count} SA")
            
            # Notifier les clients SSE de la mise à jour
            notify_event("apps_updated", {
                "action": "updated", 
                "app_slug": existing_app.slug, 
                "app_name": existing_app.name, 
                "source": "auto-register",
                "updates": updated_fields
            })
            
            message = f"Application '{app_data.slug}' mise à jour: {', '.join(updated_fields)}"
            logger.info(f"✅ {message}")
        else:
            message = f"Application '{app_data.slug}' existe déjà (aucune modification nécessaire)."
        
        # Trouver le service account associé
        sa = next((sa for sa in existing_app.service_accounts), None)
        
        return AppRegisterResponse(
            message=message,
            application=AppResponse.model_validate(existing_app),
            credentials={"client_id": sa.client_id, "is_shared": existing_app.is_shared_service} if sa else None,
            is_new=False
        )
    
    # Nouvelle application - créer l'app et le service account
    host = settings.get_hub_host()
    
    # Construire l'URL API
    api_url = f"http://{host}:{app_data.api_port}"
    
    # Construire l'URL frontend si port fourni
    frontend_https_port = getattr(app_data, 'frontend_https_port', None)
    if app_data.frontend_port:
        if frontend_https_port:
            frontend_url = f"https://{host}:{frontend_https_port}"
        else:
            frontend_url = f"http://{host}:{app_data.frontend_port}"
    else:
        frontend_url = None
    callback_url = f"{frontend_url}/callback" if frontend_url else None
    
    app = Application(
        name=app_data.name or app_data.slug.replace("-", " ").title(),
        slug=app_data.slug,
        description=app_data.description or f"Application {app_data.slug} (pré-enregistrée)",
        api_url=api_url,
        frontend_url=frontend_url,
        callback_url=callback_url,
        frontend_https_port=frontend_https_port,
        requires_auth=True,
        is_shared_service=app_data.is_shared  # Permet l'accès M2M si True
    )
    db.add(app)
    await db.flush()
    
    # Créer le service account automatiquement
    client_id = ServiceAccount.generate_client_id()
    client_secret = ServiceAccount.generate_client_secret()
    
    service_account = ServiceAccount(
        name=f"SA - {app.name}",
        description=f"Service account auto-créé pour {app.name}",
        client_id=client_id,
        client_secret_hash=get_password_hash(client_secret)
    )
    db.add(service_account)
    await db.flush()
    
    # Associer le service account à l'application
    result = await db.execute(
        select(ServiceAccount)
        .options(selectinload(ServiceAccount.applications))
        .where(ServiceAccount.id == service_account.id)
    )
    service_account = result.scalar_one()
    service_account.applications.append(app)
    
    # AN-2 : services partagés avec parité de contexte atelier (helper central)
    shared_slugs = await grant_shared_apps_to_sa(db, service_account)
    
    await db.commit()
    await db.refresh(app)
    
    # Réassocier les backups orphelins qui ont le même slug
    orphan_count = await reassociate_orphan_backups(db, app)
    if orphan_count > 0:
        logger.info(f"📦 {orphan_count} backup(s) orphelin(s) réassocié(s) à l'application '{app.slug}'")
    
    # Si l'app est un service partagé, l'ajouter à tous les SA existants
    shared_added_count = 0
    if app_data.is_shared:
        shared_added_count = await add_shared_service_to_all_service_accounts(db, app)
        if shared_added_count > 0:
            await db.commit()
            logger.info(f"🔗 Service partagé '{app.slug}' ajouté à {shared_added_count} Service Account(s) existants")
    
    # Notifier les clients SSE (admin auto-register)
    notify_event("apps_updated", {"action": "created", "app_slug": app.slug, "app_name": app.name, "source": "admin-register"})
    
    # Sauvegarder les credentials dans le fichier
    all_app_slugs = [app_data.slug] + shared_slugs
    secrets_file = save_service_account_credentials(
        name=app_data.slug,
        client_id=client_id,
        client_secret=client_secret,
        app_slugs=all_app_slugs
    )
    
    logger.info(f"✅ Application '{app_data.slug}' pré-enregistrée par admin, credentials sauvés dans {secrets_file}")
    
    # Message avec info sur le partage M2M si applicable
    message = f"Application '{app_data.slug}' créée avec succès. Credentials M2M générés et sauvegardés."
    if app_data.is_shared and shared_added_count > 0:
        message += f" Service partagé ajouté à {shared_added_count} SA existant(s)."
    
    return AppRegisterResponse(
        message=message,
        application=AppResponse.model_validate(app),
        credentials={
            "client_id": client_id,
            "client_secret": client_secret,
            "hub_host": host,
            "hub_api_port": settings.hub_api_port,
            "secrets_file": secrets_file
        },
        is_new=True
    )


@router.post("/batch-import", response_model=BatchImportResponse)
async def batch_import_apps(
    data: BatchImportRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_admin)
):
    """
    Import lot d'applications détectées par le scanner Docker.
    
    Crée plusieurs applications avec leurs Service Accounts en une seule opération.
    Utilise la même logique que l'auto-register individuel.
    
    ⚠️ Admin uniquement.
    """
    logger.info(f"📦 Import lot de {len(data.apps)} application(s) par {current_user.username}")
    
    results = []
    created = 0
    updated = 0
    errors = 0
    host = settings.get_hub_host()
    
    for app_item in data.apps:
        try:
            # Vérifier si l'application existe déjà
            result = await db.execute(
                select(Application)
                .options(selectinload(Application.service_accounts))
                .where(Application.slug == app_item.base_slug)
            )
            existing_app = result.scalar_one_or_none()
            
            if existing_app:
                # Application existante - mettre à jour si nécessaire
                updated_fields = []
                shared_changed = False
                old_shared = existing_app.is_shared_service
                
                if existing_app.is_shared_service != app_item.is_shared:
                    existing_app.is_shared_service = app_item.is_shared
                    updated_fields.append(f"is_shared: {old_shared} → {app_item.is_shared}")
                    shared_changed = True
                
                new_api_url = f"http://{host}:{app_item.api_port}"
                if existing_app.api_url != new_api_url:
                    existing_app.api_url = new_api_url
                    updated_fields.append(f"api_url → {new_api_url}")
                
                if app_item.frontend_port:
                    new_frontend_url = f"http://{host}:{app_item.frontend_port}"
                    if existing_app.frontend_url != new_frontend_url:
                        existing_app.frontend_url = new_frontend_url
                        existing_app.callback_url = f"{new_frontend_url}/callback"
                        updated_fields.append(f"frontend_url → {new_frontend_url}")
                
                if app_item.name and existing_app.name != app_item.name:
                    ancien_nom = existing_app.name
                    existing_app.name = app_item.name
                    # Le compte propriétaire (reconnu par son nom) suit le renommage.
                    await rename_owner_service_accounts(db, existing_app, ancien_nom)
                    updated_fields.append(f"name → {app_item.name}")
                
                if updated_fields:
                    await db.commit()
                    await db.refresh(existing_app)
                    if shared_changed:
                        if app_item.is_shared:
                            await add_shared_service_to_all_service_accounts(db, existing_app)
                        else:
                            await remove_shared_service_from_all_service_accounts(db, existing_app)
                        await db.commit()
                
                sa = next((sa for sa in existing_app.service_accounts), None)
                results.append(BatchAppResult(
                    slug=app_item.base_slug,
                    name=existing_app.name,
                    success=True,
                    is_new=False,
                    message=f"Mise à jour: {', '.join(updated_fields)}" if updated_fields else "Déjà enregistrée, aucun changement",
                    credentials={"client_id": sa.client_id} if sa else None
                ))
                updated += 1
                continue
            
            # Nouvelle application
            api_url = f"http://{host}:{app_item.api_port}"
            frontend_url = f"http://{host}:{app_item.frontend_port}" if app_item.frontend_port else None
            callback_url = f"{frontend_url}/callback" if frontend_url else None
            
            app_name = app_item.name or app_item.base_slug.replace("-", " ").title()
            app = Application(
                name=app_name,
                slug=app_item.base_slug,
                description=app_item.description or f"Application {app_item.base_slug} (import lot)",
                icon="bi-box-seam",
                color="#0db7ed",
                api_url=api_url,
                frontend_url=frontend_url,
                callback_url=callback_url,
                requires_auth=True,
                is_shared_service=app_item.is_shared
            )
            db.add(app)
            await db.flush()
            
            # Créer le service account
            client_id = ServiceAccount.generate_client_id()
            client_secret = ServiceAccount.generate_client_secret()
            
            service_account = ServiceAccount(
                name=f"SA - {app_name}",
                description=f"Service account auto-créé pour {app_name}",
                client_id=client_id,
                client_secret_hash=get_password_hash(client_secret)
            )
            db.add(service_account)
            await db.flush()
            
            # Associer le SA à l'app
            sa_result = await db.execute(
                select(ServiceAccount)
                .options(selectinload(ServiceAccount.applications))
                .where(ServiceAccount.id == service_account.id)
            )
            service_account = sa_result.scalar_one()
            service_account.applications.append(app)
            
            # AN-2 : services partagés avec parité de contexte atelier (helper central)
            shared_slugs = await grant_shared_apps_to_sa(db, service_account)
            
            await db.commit()
            await db.refresh(app)
            
            # Réassocier les backups orphelins
            await reassociate_orphan_backups(db, app)
            
            # Si service partagé, l'ajouter à tous les SA
            if app_item.is_shared:
                count = await add_shared_service_to_all_service_accounts(db, app)
                if count > 0:
                    await db.commit()
            
            # Sauvegarder les credentials
            all_slugs = [app_item.base_slug] + shared_slugs
            secrets_file = save_service_account_credentials(
                name=app_item.base_slug,
                client_id=client_id,
                client_secret=client_secret,
                app_slugs=all_slugs
            )
            
            results.append(BatchAppResult(
                slug=app_item.base_slug,
                name=app_name,
                success=True,
                is_new=True,
                message=f"Créée avec succès. Credentials dans {secrets_file}",
                credentials={
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "secrets_file": secrets_file
                }
            ))
            created += 1
            
        except Exception as e:
            logger.error(f"❌ Erreur import '{app_item.base_slug}': {e}")
            results.append(BatchAppResult(
                slug=app_item.base_slug,
                name=app_item.name or app_item.base_slug,
                success=False,
                message=str(e)
            ))
            errors += 1
            # Rollback pour cette app uniquement
            await db.rollback()
    
    # Notifier les clients SSE
    if created > 0 or updated > 0:
        notify_event("apps_updated", {
            "action": "batch_import",
            "created": created,
            "updated": updated,
            "source": "batch-import"
        })
    
    logger.info(f"✅ Import lot terminé: {created} créées, {updated} mises à jour, {errors} erreur(s)")
    
    return BatchImportResponse(
        total=len(data.apps),
        created=created,
        updated=updated,
        errors=errors,
        results=results
    )


@router.patch("/{app_id}/toggle-active")
async def toggle_app_active(
    app_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_admin)
):
    """
    Bascule l'état actif/inactif d'une application en un clic.
    
    ⚠️ Admin uniquement.
    """
    result = await db.execute(select(Application).where(Application.id == app_id))
    app = result.scalar_one_or_none()
    
    if not app:
        raise HTTPException(status_code=404, detail="Application non trouvée")

    if getattr(app, "is_system_app", False):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="L'application système Hub ne peut pas être activée/désactivée depuis cette vue"
        )
    
    app.is_active = not app.is_active
    await db.commit()
    await db.refresh(app)

    # Chantier B : le statut actif apparaît dans la vue routage (publication conservée)
    try:
        from app.routing_service import regenerate as _regenerate_routing
        await _regenerate_routing()
    except Exception:  # la publication ne casse jamais le toggle
        pass

    status_label = "activée" if app.is_active else "désactivée"
    logger.info(f"🔄 Application '{app.slug}' {status_label} par {current_user.username}")
    
    # Log audit
    await log_action(
        db=db,
        action="app_toggled",
        user_id=current_user.id,
        details=f"Application '{app.name}' {status_label}",
        target=app.slug
    )
    
    notify_event("apps_updated", {
        "action": "toggled",
        "app_slug": app.slug,
        "app_name": app.name,
        "is_active": app.is_active
    })
    
    return {
        "message": f"Application '{app.name}' {status_label}",
        "app_id": app.id,
        "is_active": app.is_active
    }


@router.get("/me/credentials", response_model=AppCredentialsResponse)
async def get_app_credentials(
    request: Request,
    db: AsyncSession = Depends(get_db),
    token: Optional[str] = Depends(optional_oauth2_scheme),
    _direct: None = Depends(require_direct_entry),
):
    """
    Récupère les credentials M2M d'une application.

    Authentification (par priorité) :
    1. Token M2M valide (recommandé)
    2. IP whitelist + X-Slug/X-Client-ID (déprécié)

    Le client_secret n'est PAS retourné (sécurité).
    """
    client_ip = request.client.host if request.client else None
    client_id = request.headers.get("X-Client-ID")
    app_slug = request.headers.get("X-Slug")

    if token:
        try:
            payload = await verify_token_not_revoked(token, db)
            if payload.get("type") != "service_account":
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Seuls les tokens M2M sont acceptés"
                )
            client_id_from_token = payload.get("sub")
            result = await db.execute(
                select(ServiceAccount)
                .options(selectinload(ServiceAccount.applications))
                .where(ServiceAccount.client_id == client_id_from_token)
            )
            sa = result.scalar_one_or_none()
        except HTTPException:
            raise
        except Exception as e:
            logger.warning(f"Token M2M invalide pour /me/credentials: {e}")
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Token M2M invalide ou expiré"
            )

        # AN-1 : résolution déterministe par le client_id du token (jamais
        # `applications[0]`, arbitraire sur une relation N-N non ordonnée)
        app = _resolve_sa_owner_app(sa) if sa else None
        if sa and app is None and sa.applications:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    "Service account lié à plusieurs applications sans propriétaire "
                    "identifiable ; impossible de déterminer les credentials à livrer"
                ),
            )
        if not sa:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Service account non trouvé"
            )
        if not app:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Aucune application associée à ce service account"
            )
    else:
        if not is_docker_network_ip(client_ip):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Accès autorisé uniquement depuis le réseau Docker ou avec un token M2M (IP: {client_ip})"
            )

        if not client_id and not app_slug:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Header X-Client-ID ou X-Slug requis"
            )

        logger.warning(
            "⏳ DEPRECATION: /me/credentials appelé sans token M2M (IP=%s, X-Slug=%s, X-Client-ID=%s). "
            "Cette application doit migrer vers l'authentification par token M2M.",
            client_ip, app_slug or "N/A", client_id or "N/A"
        )

        if client_id:
            result = await db.execute(
                select(ServiceAccount)
                .options(selectinload(ServiceAccount.applications))
                .where(ServiceAccount.client_id == client_id)
            )
            sa = result.scalar_one_or_none()
            # AN-1 : même contrat que le path token (jamais `applications[0]`)
            app = _resolve_sa_owner_app(sa) if sa else None
        else:
            result = await db.execute(
                select(Application)
                .options(
                    selectinload(Application.service_accounts)
                    .selectinload(ServiceAccount.applications)
                )
                .where(Application.slug == app_slug)
            )
            app = result.scalar_one_or_none()
            if not app:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Application '{app_slug}' non trouvée"
                )
            sa = _get_owner_service_account_for_app(app)

        if not sa:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Service account non trouvé"
            )

        if not app:
            if sa.applications:
                # SA multi-apps sans propriétaire identifiable : refus plutôt
                # que livraison d'une app arbitraire (AN-1)
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=(
                        "Service account lié à plusieurs applications sans "
                        "propriétaire identifiable ; impossible de déterminer "
                        "les credentials à livrer"
                    ),
                )
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Aucune application associée à ce service account"
            )

    if not sa or not app:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Application ou service account non trouvé"
        )

    host = settings.get_hub_host()

    return AppCredentialsResponse(
        app_slug=app.slug,
        app_name=app.name,
        client_id=sa.client_id,
        client_secret=None,
        hub_host=host,
        hub_api_port=settings.hub_api_port,
        message="Credentials récupérés. Le client_secret n'est pas retourné pour des raisons de sécurité."
    )


@router.post("/me/regenerate-secret", response_model=AppCredentialsResponse)
async def regenerate_app_secret(
    request: Request,
    db: AsyncSession = Depends(get_db),
    token: Optional[str] = Depends(optional_oauth2_scheme),
):
    """
    Regénère le client_secret d'une application.

    Authentification : Token M2M valide obligatoire — header Authorization: Bearer <token>

    ⚠️ L'ancien secret sera IMMÉDIATEMENT invalidé !

    Le nouveau secret est retourné UNE SEULE FOIS dans cette réponse.
    """
    client_ip = request.client.host if request.client else None
    client_id = request.headers.get("X-Client-ID")
    app_slug = request.headers.get("X-Slug")

    if token:
        try:
            payload = await verify_token_not_revoked(token, db)
            if payload.get("type") != "service_account":
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Seuls les tokens M2M (service accounts) sont acceptés"
                )
            client_id_from_token = payload.get("sub")

            result = await db.execute(
                select(ServiceAccount)
                .options(selectinload(ServiceAccount.applications))
                .where(ServiceAccount.client_id == client_id_from_token)
            )
            sa = result.scalar_one_or_none()
            if not sa:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Service account non trouvé"
                )
            app = sa.applications[0] if sa.applications else None
            if not app:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Aucune application associée à ce service account"
                )
        except HTTPException:
            raise
        except Exception as e:
            logger.warning(f"Token M2M invalide pour regenerate-secret: {e}")
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Token M2M invalide ou expiré"
            )
    else:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token M2M (Authorization: Bearer) requis pour régénérer le secret. "
                   "L'authentification par IP+header est supprimée."
        )

    new_secret = ServiceAccount.generate_client_secret()
    sa.client_secret_hash = get_password_hash(new_secret)

    # AN-2 : resync des services partagés avec parité de contexte atelier
    synced_slugs = await grant_shared_apps_to_sa(db, sa)

    await db.commit()

    all_app_slugs = [a.slug for a in sa.applications]
    save_service_account_credentials(
        name=app.slug,
        client_id=sa.client_id,
        client_secret=new_secret,
        app_slugs=all_app_slugs
    )

    host = settings.get_hub_host()
    auth_method = "token M2M" if token else "IP whitelist (déprécié)"
    if synced_slugs:
        logger.info(f"Secret régénéré pour '{app.slug}' ({auth_method}) - Apps partagées resync: {synced_slugs}")
    else:
        logger.info(f"Secret régénéré pour '{app.slug}' ({auth_method})")

    return AppCredentialsResponse(
        app_slug=app.slug,
        app_name=app.name,
        client_id=sa.client_id,
        client_secret=new_secret,
        hub_host=host,
        hub_api_port=settings.hub_api_port,
        message="NOUVEAU SECRET GÉNÉRÉ ! L'ancien secret est maintenant invalide. Stockez ce secret en mémoire, il ne sera plus affiché."
    )



@router.put("/me/shared")
async def update_app_shared(
    request: Request,
    is_shared: bool,
    db: AsyncSession = Depends(get_db),
    token: Optional[str] = Depends(optional_oauth2_scheme),
    _direct: None = Depends(require_direct_entry),
):
    """
    Met à jour le flag is_shared_service d'une application.

    Authentification (par priorité) :
    1. Token M2M valide (recommandé)

    Si is_shared=True, l'application sera automatiquement accessible
    par tous les nouveaux service accounts créés.
    """
    app_slug = request.headers.get("X-Slug")

    if token:
        try:
            payload = await verify_token_not_revoked(token, db)
            if payload.get("type") != "service_account":
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Seuls les tokens M2M sont acceptés"
                )
            client_id_from_token = payload.get("sub")
            result = await db.execute(
                select(ServiceAccount)
                .options(selectinload(ServiceAccount.applications))
                .where(ServiceAccount.client_id == client_id_from_token)
            )
            sa = result.scalar_one_or_none()
            if not sa or not sa.applications:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Service account ou application non trouvé"
                )
            from app.m2m_authorization import authorize_service_account_slug
            app_slug = await authorize_service_account_slug(
                request=request,
                service_account=sa,
                requested_slug=app_slug,
                db=db,
            )
        except HTTPException:
            raise
        except Exception as e:
            logger.warning(f"Token M2M invalide pour /me/shared: {e}")
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Token M2M invalide ou expiré"
            )
    else:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token M2M (Authorization: Bearer) requis pour modifier le partage d'une application. "
                   "L'authentification par IP+header est supprimée."
        )

    if not app_slug:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Header X-Slug requis"
        )

    result = await db.execute(
        select(Application).where(Application.slug == app_slug)
    )
    app = result.scalar_one_or_none()

    if not app:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Application '{app_slug}' non trouvée"
        )

    old_shared = app.is_shared_service
    app.is_shared_service = is_shared

    # Durcissement #6 (audit 10/2026) : devenir service partagé n'auto-approuve
    # PLUS l'application. Une app pending le reste jusqu'à validation admin ;
    # sa propagation aux SA (bloc suivant) ne concerne que les apps déjà
    # approuvées, donc une app pending ne devient jamais active via ce endpoint.
    auto_approved = False

    db.add(app)
    await db.commit()

    shared_added_count = 0
    if is_shared and app.approval_status == ApprovalStatus.approved:
        shared_added_count = await add_shared_service_to_all_service_accounts(db, app)
        if shared_added_count > 0:
            await db.commit()

    auth_method = "token M2M"
    logger.info(f"Application '{app_slug}' is_shared_service={is_shared} ({auth_method})")

    message = f"Application '{app_slug}' mise à jour"
    if auto_approved:
        message += " et auto-approuvée (service partagé M2M)"
    if shared_added_count > 0:
        message += f". Ajoutée à {shared_added_count} service account(s)."

    notify_event("apps_updated", {
        "action": "updated" if not auto_approved else "auto_approved",
        "app_slug": app_slug,
        "is_shared_service": is_shared,
        "auto_approved": auto_approved
    })

    return {
        "message": message,
        "slug": app_slug,
        "is_shared_service": is_shared,
        "auto_approved": auto_approved,
        "shared_added_to_sa_count": shared_added_count
    }


# ===== Filtrage des endpoints techniques =====

# Patterns d'endpoints techniques à exclure automatiquement
_FILTERED_PATH_PATTERNS = [
    r"^/health$",
    r"^/healthz$",
    r"^/ready$",
    r"^/readyz$",
    r"^/live$",
    r"^/livez$",
    r"^/ping$",
    r"^/status$",
    r"^/metrics$",
    r"^/openapi\.json$",
    r"^/docs$",
    r"^/docs/",
    r"^/redoc$",
    r"^/redoc/",
    r"^/swagger",
    r"^/api/health$",
    r"^/api/ping$",
    r"^/api/status$",
    r"^/api/docs",
    r"^/api/openapi\.json$",
    r"^/api/redoc",
    r".*/_debug",
    r".*/__test",
]

# Tags OpenAPI à exclure
_FILTERED_TAGS = {"health", "healthcheck", "debug", "internal", "test", "monitoring", "default"}


def filter_openapi_spec(spec: dict) -> tuple:
    """
    Filtre une spec OpenAPI pour ne garder que les endpoints métier.
    
    Exclut :
    - Les paths correspondant aux patterns techniques (health, docs, openapi, etc.)
    - Les endpoints tagués avec des tags techniques (health, debug, internal, etc.)
    
    Returns:
        (filtered_spec, total_endpoints, filtered_count)
    """
    if not spec or "paths" not in spec:
        return spec, 0, 0

    filtered_paths = {}
    total_endpoints = 0
    filtered_count = 0

    for path, methods in spec.get("paths", {}).items():
        # Vérifier si le path match un pattern technique
        is_technical_path = any(
            re.match(pattern, path, re.IGNORECASE)
            for pattern in _FILTERED_PATH_PATTERNS
        )

        if is_technical_path:
            # Compter les endpoints dans ce path
            for method in methods:
                if method.lower() in ("get", "post", "put", "patch", "delete", "head", "options"):
                    total_endpoints += 1
                    filtered_count += 1
            continue

        # Filtrer par tag au niveau de chaque méthode
        filtered_methods = {}
        for method, details in methods.items():
            if method.lower() not in ("get", "post", "put", "patch", "delete", "head", "options"):
                filtered_methods[method] = details  # Conserver parameters, etc.
                continue

            total_endpoints += 1
            tags = {t.lower() for t in (details.get("tags") or [])}
            if tags & _FILTERED_TAGS:
                filtered_count += 1
                continue

            filtered_methods[method] = details

        if filtered_methods:
            filtered_paths[path] = filtered_methods

    filtered_spec = {**spec, "paths": filtered_paths}
    return filtered_spec, total_endpoints, filtered_count


# ===== Push spec OpenAPI =====

@router.post("/me/openapi")
async def push_openapi_spec(
    request: Request,
    body: AppOpenApiPush,
    db: AsyncSession = Depends(get_db),
    token: Optional[str] = Depends(optional_oauth2_scheme),
    _direct: None = Depends(require_direct_entry),
):
    """
    Permet à une application de pousser sa spécification OpenAPI au Hub.

    Authentification (par priorité) :
    1. Token M2M valide (recommandé)

    La spec est automatiquement filtrée pour ne conserver que les
    endpoints métier (les endpoints techniques comme /health, /docs,
    /openapi.json sont exclus).
    """
    client_ip = request.client.host if request.client else None
    app_slug = request.headers.get("X-Slug")
    app = None

    if token:
        try:
            payload = await verify_token_not_revoked(token, db)
            if payload.get("type") != "service_account":
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Seuls les tokens M2M sont acceptés"
                )
            client_id_from_token = payload.get("sub")
            result = await db.execute(
                select(ServiceAccount)
                .options(selectinload(ServiceAccount.applications))
                .where(ServiceAccount.client_id == client_id_from_token)
            )
            sa = result.scalar_one_or_none()
            if not sa or not sa.applications:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Service account ou application non trouvé"
                )
            from app.m2m_authorization import authorize_service_account_slug
            app_slug = await authorize_service_account_slug(
                request=request,
                service_account=sa,
                requested_slug=app_slug,
                db=db,
            )
            # Ne pas présélectionner app ici : le bloc commun plus bas recharge
            # l'application correspondant au slug résolu/validé par le garde.
        except HTTPException:
            raise
        except Exception as e:
            logger.warning(f"Token M2M invalide pour /me/openapi: {e}")
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Token M2M invalide ou expiré"
            )
    else:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token M2M (Authorization: Bearer) requis pour pousser une spécification OpenAPI. "
                   "L'authentification par IP+header est supprimée."
        )

    if not app_slug:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Header X-Slug requis"
        )

    if app is None:
        result = await db.execute(
            select(Application).where(Application.slug == app_slug)
        )
        app = result.scalar_one_or_none()

    if not app:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Application '{app_slug}' non trouvée"
        )

    filtered_spec, total_endpoints, filtered_count = filter_openapi_spec(body.openapi_spec)
    business_count = total_endpoints - filtered_count

    app.api_endpoints = filtered_spec
    app.api_endpoints_updated_at = utcnow()

    await db.commit()

    auth_method = "token M2M"
    logger.info(
        f"Spec OpenAPI reçue pour '{app_slug}' ({auth_method}): "
        f"{business_count} endpoints métier, {filtered_count} techniques exclus"
    )

    await log_action(
        db=db,
        user_id=None,
        action="push_openapi",
        target=app_slug,
        ip_address=client_ip,
        user_agent=None,
        details=f"Spec OpenAPI poussée ({auth_method}): {business_count} endpoints métier, {filtered_count} exclus"
    )
    await db.commit()

    notify_event("apps_updated", {
        "action": "openapi_updated",
        "app_slug": app_slug,
        "endpoints_count": business_count,
    })

    return AppOpenApiResponse(
        message=f"Spécification OpenAPI enregistrée pour '{app_slug}'",
        app_slug=app_slug,
        endpoints_count=business_count,
        filtered_count=filtered_count,
        updated_at=app.api_endpoints_updated_at,
    )


# ===== Endpoints d'Approbation Admin =====
# NOTE: Ces routes DOIVENT être avant /{app_id} pour éviter les conflits de routage

@router.get("/pending", response_model=PendingAppsResponse)
async def list_pending_apps(
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(get_current_admin)
):
    """
    🔒 Liste les applications en attente d'approbation (admin uniquement).
    
    Retourne toutes les applications avec approval_status='pending'.
    """
    result = await db.execute(
        select(Application)
        .where(Application.approval_status == ApprovalStatus.pending)
        .order_by(Application.created_at.desc())
    )
    pending_apps = result.scalars().all()
    
    return PendingAppsResponse(
        pending_apps=[AppResponse.model_validate(app) for app in pending_apps],
        total=len(pending_apps)
    )


@router.post("/{slug}/approve", response_model=AppApprovalResponse)
async def approve_or_reject_app(
    slug: str,
    approval: AppApprovalRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(get_current_admin)
):
    """
    🔒 Approuve ou rejette une application en attente (admin uniquement).
    
    - **approve=true** : Active l'application et son Service Account
      - Si is_shared_service=true, ajoute l'app à tous les SA existants
      - Ajoute les services partagés existants au SA de l'app
    - **approve=false** : Rejette l'application (reste inactive)
      - Nécessite une raison de rejet
    """
    from datetime import datetime, timezone
    
    # Récupérer l'application avec ses relations
    result = await db.execute(
        select(Application)
        .options(selectinload(Application.service_accounts))
        .where(Application.slug == slug)
    )
    app = result.scalar_one_or_none()
    
    if not app:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Application '{slug}' non trouvée"
        )
    
    if app.approval_status != ApprovalStatus.pending:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"L'application '{slug}' n'est pas en attente d'approbation (statut: {app.approval_status.value})"
        )
    
    client_ip = request.client.host if request.client else None
    
    if approval.approve:
        # APPROBATION
        app.approval_status = ApprovalStatus.approved
        app.approved_by_id = admin.id
        app.approved_at = utcnow()
        app.is_active = True
        app.description = app.description.replace(" (en attente d'approbation)", "") if app.description else None
        
        # Activer le Service Account associé
        for sa in app.service_accounts:
            sa.is_active = True
            sa.description = sa.description.replace(" (en attente d'approbation)", "") if sa.description else None

            # Charger les applications du SA
            sa_result = await db.execute(
                select(ServiceAccount)
                .options(selectinload(ServiceAccount.applications))
                .where(ServiceAccount.id == sa.id)
            )
            sa_loaded = sa_result.scalar_one()

            # AN-2 : services partagés avec parité de contexte atelier
            # (helper central — l'ancienne copie sans filtre était la source
            # du banc : un SA prod héritait d'ateliers partagés)
            added_slugs = await grant_shared_apps_to_sa(db, sa_loaded)
            for slug_added in added_slugs:
                logger.info(f"🔗 Service partagé '{slug_added}' ajouté au SA de '{app.slug}'")
        
        # Si l'app est un service partagé, l'ajouter à tous les SA existants
        shared_added_count = 0
        if app.is_shared_service:
            shared_added_count = await add_shared_service_to_all_service_accounts(db, app)
        
        # Stocker les infos avant commit (évite le lazy loading après refresh)
        is_shared = app.is_shared_service
        sa_count = len(app.service_accounts)
        
        await db.commit()
        await db.refresh(app)
        
        # Log audit
        await log_action(
            db=db,
            user_id=admin.id,
            action="approve_app",
            target=slug,
            ip_address=client_ip,
            details=f"Application '{slug}' approuvée par {admin.username}. Shared: {is_shared}, SA activés: {sa_count}"
        )
        
        # Notifier SSE
        notify_event("apps_updated", {"action": "approved", "app_slug": slug})
        
        # Notifier les utilisateurs ayant déjà des rôles sur cette app
        # (rôles assignés avant l'approbation → ils doivent voir l'app apparaître)
        affected_users = await db.execute(
            select(UserAppRole.user_id)
            .where(UserAppRole.app_id == app.id)
        )
        for (uid,) in affected_users.all():
            await send_to_user(uid, "user_permissions_changed", {
                "user_id": uid,
                "app_slug": slug,
                "action": "app_approved"
            })
        
        message = f"✅ Application '{slug}' approuvée et activée."
        if app.is_shared_service and shared_added_count > 0:
            message += f" Service partagé ajouté à {shared_added_count} SA existant(s)."
        
        logger.info(f"✅ Application '{slug}' approuvée par {admin.username}")
        
    else:
        # REJET
        if not approval.reason:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Une raison de rejet est obligatoire"
            )
        
        app.approval_status = ApprovalStatus.rejected
        app.approved_by_id = admin.id
        app.approved_at = utcnow()
        app.rejection_reason = approval.reason
        app.is_active = False
        
        await db.commit()
        await db.refresh(app)
        
        # Log audit
        await log_action(
            db=db,
            user_id=admin.id,
            action="reject_app",
            target=slug,
            ip_address=client_ip,
            details=f"Application '{slug}' rejetée par {admin.username}. Raison: {approval.reason}"
        )
        
        # Notifier SSE
        notify_event("apps_updated", {"action": "rejected", "app_slug": slug})
        
        message = f"❌ Application '{slug}' rejetée. Raison: {approval.reason}"
        logger.info(f"❌ Application '{slug}' rejetée par {admin.username}: {approval.reason}")
    
    # Chantier B : republier le routage — une application approuvée entre dans
    # la zone DNS et les hôtes virtuels, une application rejetée en sort.
    # Non bloquant : l'approbation reste acquise si la publication échoue.
    try:
        from app.routing_service import regenerate as _regenerate_routing
        await _regenerate_routing()
    except Exception:
        pass

    return AppApprovalResponse(
        message=message,
        application=AppResponse.model_validate(app),
        approved_by=admin.username,
        approved_at=app.approved_at
    )


@router.post("/{slug}/m2m-heal", response_model=M2MHealResponse, status_code=status.HTTP_202_ACCEPTED)
async def request_m2m_heal(
    slug: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(get_current_admin)
):
    """
    🔒 Déclenche manuellement la réparation des identifiants M2M d'une
    application (admin uniquement).

    La réparation part en tâche de fond : 202 « started » signifie lancée,
    pas terminée — le suivi arrive par SSE et l'audit (`m2m_heal_started`,
    `m2m_heal_pushed`, `m2m_heal_adopted`, `m2m_heal_failed`...). Un refus
    SYNchrone répond 409 « refused » avec sa raison (`already_running` :
    une réparation du même slug est déjà en cours).

    Non soumis à `M2M_AUTOHEAL_ENABLED` : c'est l'automatisme (`trigger=auto`)
    que l'interrupteur ferme, pas la demande d'un admin — `start_heal`
    garde ses propres préconditions.
    """
    result = await db.execute(
        select(Application)
        .where(Application.slug == slug)
    )
    app = result.scalar_one_or_none()

    if not app:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Application '{slug}' non trouvée"
        )

    client_ip = request.client.host if request.client else None
    refusal = m2m_heal.start_heal(slug, trigger="manual")

    # Audit : `source_app_slug` posé AVANT le commit (même transaction que
    # l'entrée — cf. m2m_heal._audit).
    entry = await log_action(
        db=db,
        user_id=admin.id,
        action="m2m_heal_requested",
        target=slug,
        ip_address=client_ip,
        details=(
            f"Demande de réparation M2M par {admin.username} : démarrée" if refusal is None
            else f"Demande de réparation M2M par {admin.username} refusée : {refusal}"
        ),
    )
    entry.source_app_slug = slug
    await db.commit()

    if refusal is None:
        logger.info(f"🔧 Réparation M2M '{slug}' demandée par {admin.username}")
        return M2MHealResponse(status="started", reason=None)

    logger.info(f"⏳ Réparation M2M '{slug}' refusée pour {admin.username} : {refusal}")
    return JSONResponse(
        status_code=status.HTTP_409_CONFLICT,
        content={"status": "refused", "reason": refusal},
    )


@router.post("/{slug}/m2m-heal-reset", response_model=M2MHealResponse)
async def reset_m2m_heal_state(
    slug: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(get_current_admin)
):
    """
    🔒 Efface l'état d'impasse M2M d'une application (admin uniquement) :
    refus comptés, attente d'adoption, abandon (`gave_up_at`) — la ligne
    d'état disparaît, la prochaine impasse repart de zéro. Aucune réparation
    n'est lancée ici ; pour cela, appeler `/m2m-heal`.
    """
    result = await db.execute(
        select(Application)
        .where(Application.slug == slug)
    )
    app = result.scalar_one_or_none()

    if not app:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Application '{slug}' non trouvée"
        )

    client_ip = request.client.host if request.client else None
    cleared = await m2m_heal.clear_state(db, slug)

    # Audit : `source_app_slug` posé AVANT le commit (même transaction que
    # l'entrée — cf. m2m_heal._audit).
    entry = await log_action(
        db=db,
        user_id=admin.id,
        action="m2m_heal_reset",
        target=slug,
        ip_address=client_ip,
        details=f"État de réparation M2M effacé par {admin.username}",
    )
    entry.source_app_slug = slug
    await db.commit()

    logger.info(f"♻️ État M2M de '{slug}' effacé par {admin.username} (ligne effacée : {cleared})")
    return M2MHealResponse(status="reset", reason=None)


@router.delete("/{slug}/pending")
async def delete_pending_app(
    slug: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(get_current_admin)
):
    """
    🔒 Supprime une application en attente ou rejetée (admin uniquement).
    
    Permet de nettoyer les applications non approuvées.
    Les applications approuvées ne peuvent pas être supprimées via cet endpoint.
    """
    result = await db.execute(
        select(Application)
        .options(selectinload(Application.service_accounts))
        .where(Application.slug == slug)
    )
    app = result.scalar_one_or_none()
    
    if not app:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Application '{slug}' non trouvée"
        )
    
    if app.approval_status == ApprovalStatus.approved:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Impossible de supprimer une application approuvée via cet endpoint. Utilisez DELETE /api/apps/{slug}"
        )

    if getattr(app, "is_system_app", False):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="L'application système Hub ne peut pas être supprimée"
        )
    
    client_ip = request.client.host if request.client else None
    
    # Supprimer l'application et ses dépendances
    app_info = await delete_app_cascade(db, app, delete_credentials_file=True)
    await db.commit()
    
    # Log audit
    await log_action(
        db=db,
        user_id=admin.id,
        action="delete_pending_app",
        target=slug,
        ip_address=client_ip,
        details=f"Application en attente '{slug}' supprimée par {admin.username}"
    )
    
    notify_event("apps_updated", {"action": "deleted", "app_slug": slug})
    
    logger.info(f"🗑️ Application en attente '{slug}' supprimée par {admin.username}")
    
    return {"message": f"Application '{slug}' supprimée", "details": app_info}


# ===== Endpoints avec {app_id} =====

@router.get("/dependencies", response_model=DependenciesGraph)
async def get_app_dependencies(
    db: AsyncSession = Depends(get_db),
    current_admin: User = Depends(get_current_admin),
):
    """Retourne le graphe complet des dépendances inter-apps (admin)."""
    rows = (await db.execute(select(AppDependency))).scalars().all()

    # Graphe prod-only : jamais d'atelier. Une ligne est masquée si
    # source_slug ou target_slug (a) joint une fiche Application.is_workshop=True,
    # ou (b) finit par '-ws' (fallback lignes orphelines historiques dont la
    # fiche a disparu). Sémantique left-join : une ligne dont un slug ne joint
    # AUCUNE fiche reste visible si elle ne finit pas par '-ws'.
    ws_slugs = set((await db.execute(
        select(Application.slug).where(Application.is_workshop == True)  # noqa: E712
    )).scalars().all())

    def _is_ws_slug(slug: str) -> bool:
        return slug in ws_slugs or slug.endswith("-ws")

    rows = [
        r for r in rows
        if not _is_ws_slug(r.source_slug) and not _is_ws_slug(r.target_slug)
    ]

    return DependenciesGraph(dependencies=[
        DependencyOut(
            source=r.source_slug,
            target=r.target_slug,
            note=r.note,
            declared_at=r.declared_at.isoformat() if r.declared_at else None,
            last_sync_at=r.last_sync_at.isoformat() if r.last_sync_at else None,
        )
        for r in rows
    ])


@router.get("/{app_id}", response_model=AppWithUsers)
async def get_app(
    app_id: int,
    db: AsyncSession = Depends(get_db),
    _ = Depends(get_admin_or_admin_sa)
):
    """Récupère une application par ID (admin uniquement)"""
    result = await db.execute(
        select(Application)
        .options(selectinload(Application.user_roles).selectinload(UserAppRole.user))
        .where(Application.id == app_id)
    )
    app = result.scalar_one_or_none()
    
    if not app:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Application non trouvée"
        )
    
    return AppWithUsers.from_orm_model(app)


@router.patch("/{app_id}", response_model=AppResponse)
async def update_app(
    app_id: int,
    app_data: AppUpdate,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(get_current_admin)
):
    """Met à jour une application (admin uniquement)"""
    result = await db.execute(
        select(Application).where(Application.id == app_id)
    )
    app = result.scalar_one_or_none()
    
    if not app:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Application non trouvée"
        )

    if getattr(app, "is_system_app", False):
        # Pour les apps systeme (HUB), autoriser UNIQUEMENT la modification
        # du git_repo_url (utile pour l'update-check et le changelog).
        update_data = app_data.model_dump(exclude_unset=True)
        allowed_system_fields = {"git_repo_url"}
        system_updates = {k: v for k, v in update_data.items() if k in allowed_system_fields}
        if not system_updates:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="L'application système Hub n'est pas modifiable via cette vue"
            )
        for field, value in system_updates.items():
            setattr(app, field, value)
        await db.commit()
        await db.refresh(app)
        notify_event("apps_updated", {"action": "updated", "app_slug": app.slug, "app_name": app.name})
        return app
    
    update_data = app_data.model_dump(exclude_unset=True)

    # Valider le groupe visuel si fourni (404 s'il n'existe pas)
    if update_data.get("group_id") is not None:
        grp = await db.execute(select(AppGroup).where(AppGroup.id == update_data["group_id"]))
        if not grp.scalar_one_or_none():
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Groupe introuvable"
            )

    # Normaliser les URLs frontend en HTTP
    # (les apps gèrent elles-mêmes la redirection HTTPS)
    if "frontend_url" in update_data and update_data["frontend_url"]:
        update_data["frontend_url"] = normalize_frontend_url(update_data["frontend_url"])
    
    # Vérifier si is_shared_service change
    old_shared = app.is_shared_service
    new_shared = update_data.get("is_shared_service")
    shared_changed = new_shared is not None and old_shared != new_shared
    
    ancien_nom = app.name
    for field, value in update_data.items():
        setattr(app, field, value)

    # Le compte propriétaire (reconnu par son nom) suit le renommage.
    if app.name != ancien_nom:
        await rename_owner_service_accounts(db, app, ancien_nom)

    await db.commit()
    await db.refresh(app)
    
    # Gérer les permissions M2M si is_shared_service a changé
    sa_updated_count = 0
    if shared_changed:
        if new_shared:
            # Passé à True → Ajouter aux permissions de tous les SA
            sa_updated_count = await add_shared_service_to_all_service_accounts(db, app)
            logger.info(f"🔗 Service partagé '{app.slug}' activé - ajouté à {sa_updated_count} SA")
        else:
            # Passé à False → Retirer des permissions des SA (sauf propriétaire)
            sa_updated_count = await remove_shared_service_from_all_service_accounts(db, app)
            logger.info(f"🔓 Service partagé '{app.slug}' désactivé - retiré de {sa_updated_count} SA")
        
        if sa_updated_count > 0:
            await db.commit()
    
    # Notifier les clients SSE de la modification
    notify_event("apps_updated", {"action": "updated", "app_slug": app.slug, "app_name": app.name})

    # Sync best-effort du remote local quand git_repo_url est fourni dans le
    # PATCH (modale git-config / atelier) — jamais bloquant.
    if app.git_repo_url and "git_repo_url" in update_data:
        try:
            from app.workshop_service import _configure_remote, get_apps_dir
            await _configure_remote(get_apps_dir() / app.slug, app.git_repo_url)
            app.git_sync = "ok"
        except Exception as e:
            app.git_sync = f"warning: {str(e).splitlines()[0][:200]}"

    # Chantier B : republished (dns_name/URLs peuvent avoir changé) — non bloquant
    try:
        from app.routing_service import regenerate as _regenerate_routing
        await _regenerate_routing()
    except Exception:
        pass

    return app


@router.post("/sync-git-urls")
async def sync_git_repo_urls(
    db: AsyncSession = Depends(get_db),
    _admin: User = Depends(get_current_admin),
):
    """Backfill git_repo_url des apps SANS URL, depuis leur clone local.

    Complément de l'auto-détection au register/déploiement : remplit le parc
    existant d'un coup. Jamais d'écrasement : seules les apps sans
    git_repo_url sont traitées.
    """
    from app.workshop_service import local_repo_origin_url

    result = await db.execute(
        select(Application).where(Application.git_repo_url.is_(None))
    )
    apps = result.scalars().all()
    filled: list[str] = []
    for app_row in apps:
        origin = await local_repo_origin_url(app_row.slug)
        if origin:
            app_row.git_repo_url = origin
            filled.append(app_row.slug)
    if filled:
        await db.commit()
    return {"checked": len(apps), "filled": len(filled), "slugs": filled}


@router.delete("/{app_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_app(
    app_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_admin)
):
    """
    Supprime une application avec ses Service Accounts M2M associés (admin uniquement).
    
    Cette suppression inclut :
    - L'application elle-même
    - Le Service Account M2M créé lors de l'auto-registration
    - Le fichier de credentials (.env) associé
    - Les rôles utilisateurs et rôles applicatifs (cascade ORM)
    
    Les Service Accounts qui ont simplement accès à cette app (mais ne lui appartiennent pas)
    conservent leurs accès aux autres applications.
    """
    # Charger l'app avec ses relations pour pouvoir les nettoyer
    result = await db.execute(
        select(Application)
        .options(selectinload(Application.service_accounts))
        .where(Application.id == app_id)
    )
    app = result.scalar_one_or_none()
    
    if not app:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Application non trouvée"
        )

    if getattr(app, "is_system_app", False):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="L'application système Hub ne peut pas être supprimée"
        )
    
    app_name = app.name
    app_slug = app.slug
    
    # Supprimer l'application avec cascade (SA + fichiers credentials)
    deletion_info = await delete_app_cascade(db, app, delete_credentials_file=True)
    
    # Logger l'action avant le commit
    deleted_sa_names = [sa["name"] for sa in deletion_info.get("deleted_service_accounts", [])]
    await log_action(
        db=db,
        user_id=current_user.id,
        action="delete_app",
        target=app_slug,
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent", ""),
        details=f"Suppression de l'application {app_name} (slug: {app_slug}) avec {len(deleted_sa_names)} SA(s): {deleted_sa_names}"
    )
    
    await db.commit()
    
    # Notifier les clients SSE de la suppression
    notify_event("apps_updated", {"action": "deleted", "app_slug": app_slug, "app_name": app_name})

    # Chantier B : retirer l'app de la zone de routage (publication automatique)
    try:
        from app.routing_service import regenerate as _regenerate_routing
        await _regenerate_routing()
    except Exception:
        pass

    logger.info(f"Application supprimée: {app_name} (slug: {app_slug}) par {current_user.username}")


@router.post("/{app_id}/users")
async def set_app_users(
    app_id: int,
    user_ids: List[int],
    db: AsyncSession = Depends(get_db),
    _: User = Depends(get_current_admin)
):
    """Définit les utilisateurs ayant accès à une application"""
    result = await db.execute(
        select(Application)
        .options(selectinload(Application.user_roles))
        .where(Application.id == app_id)
    )
    app = result.scalar_one_or_none()
    
    if not app:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Application non trouvée"
        )
    
    # Supprimer les anciens rôles
    for ur in app.user_roles:
        await db.delete(ur)
    
    # Récupérer les users et créer les nouveaux rôles
    if user_ids:
        users_result = await db.execute(
            select(User).where(User.id.in_(user_ids))
        )
        users = users_result.scalars().all()
        
        for user in users:
            new_role = UserAppRole(
                user_id=user.id,
                app_id=app.id,
                role="user"  # Rôle par défaut
            )
            db.add(new_role)
    else:
        users = []
    
    await db.commit()
    
    return {"message": f"Utilisateurs mis à jour pour {app.name}", "users": [u.username for u in users]}


# ===== Docker Scanner =====

@router.get("/docker/scan", response_model=DockerScanResponse)
async def scan_docker_containers(
    include_stopped: bool = False,
    show_all: bool = False,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_admin)
):
    """
    Scanne les conteneurs Docker en cours d'exécution sur le serveur.
    
    Retourne la liste des conteneurs avec leurs ports exposés,
    permettant d'ajouter facilement des applications au Hub.
    
    ⚠️ Admin uniquement - Nécessite l'accès au socket Docker.
    
    Args:
        include_stopped: Inclure les conteneurs arrêtés (défaut: False)
        show_all: Afficher tous les conteneurs, même ceux déjà enregistrés (défaut: False)
    """
    try:
        from app.docker_scanner import docker_scanner
    except ImportError as e:
        logger.warning(f"Module docker_scanner non disponible: {e}")
        return DockerScanResponse(
            available=False,
            error="Module Docker Scanner non disponible"
        )
    
    # Récupérer les slugs et URLs des applications déjà enregistrées
    result = await db.execute(select(Application.slug, Application.api_url, Application.frontend_url))
    existing_slugs = set()
    existing_ports = set()
    for row in result.fetchall():
        existing_slugs.add(row[0])
        # Extraire les ports depuis api_url et frontend_url (format: http://host:port)
        from urllib.parse import urlparse
        for url in [row[1], row[2]]:  # api_url et frontend_url
            if url:
                try:
                    parsed = urlparse(url)
                    if parsed.port:
                        existing_ports.add(parsed.port)
                except Exception:
                    pass
    
    # Scanner Docker
    try:
        loop = asyncio.get_running_loop()
        docker_info = await loop.run_in_executor(None, docker_scanner.get_docker_info)
        
        if not docker_info.get("available"):
            return DockerScanResponse(
                available=False,
                error=docker_info.get("error", "Docker non accessible")
            )
        
        containers = await loop.run_in_executor(None, lambda: docker_scanner.scan_containers(include_stopped=include_stopped))

        # Filtrer les conteneurs (sauf si show_all=True)
        filtered_containers = []
        for container in containers:
            # Vérifier par slug (label ou suggéré)
            container_slug = container.labels.get("hub.app_slug") or container.suggested_slug
            is_registered = container_slug in existing_slugs
            
            # Vérifier par ports - si un des ports hôte du conteneur est déjà utilisé par une app
            container_ports = {p.host_port for p in container.ports if p.host_port}
            has_registered_port = bool(container_ports & existing_ports)
            
            # Si show_all=False, exclure les conteneurs déjà enregistrés
            if not show_all and (is_registered or has_registered_port):
                logger.debug("Conteneur filtré (déjà enregistré): %s", container.name)
                continue
            
            # Marquer le conteneur comme déjà enregistré (pour l'affichage)
            container.is_registered = is_registered or has_registered_port
            filtered_containers.append(container)

        containers = filtered_containers
        
        # Convertir en schémas Pydantic
        discovered = []
        for container in containers:
            # Marquer si le slug suggéré est déjà utilisé
            suggested_slug = container.suggested_slug
            if suggested_slug in existing_slugs:
                # Ajouter un suffixe pour éviter les conflits
                i = 2
                while f"{suggested_slug}-{i}" in existing_slugs:
                    i += 1
                suggested_slug = f"{suggested_slug}-{i}"
            
            discovered.append(DockerContainerInfo(
                container_id=container.container_id,
                name=container.name,
                image=container.image,
                status=container.status,
                ports=[
                    DockerPortInfo(
                        container_port=p.container_port,
                        host_port=p.host_port,
                        protocol=p.protocol
                    )
                    for p in container.ports
                ],
                suggested_slug=suggested_slug,
                suggested_name=container.suggested_name,
                labels=container.labels,
                is_registered=getattr(container, 'is_registered', False),
                # Labels Hub spécifiques pour pré-remplir le formulaire
                hub_name=container.hub_name,
                hub_description=container.hub_description,
                hub_shared=container.hub_shared,
                # Auto-pairing
                container_type=container.container_type,
                base_slug=container.base_slug,
            ))
        
        # === Regroupement par base_slug ===
        from collections import defaultdict
        groups_map = defaultdict(lambda: {"api": None, "frontend": None, "ungrouped": [], "is_registered": False, "description": None, "is_shared": False, "suggested_name": None})
        
        for ci in discovered:
            base = ci.base_slug or ci.suggested_slug
            group = groups_map[base]
            
            # Agréger les informations
            if ci.is_registered:
                group["is_registered"] = True
            if ci.hub_description and not group["description"]:
                group["description"] = ci.hub_description
            if ci.hub_shared:
                group["is_shared"] = True
            
            # Placer le conteneur dans le bon slot
            if ci.container_type == 'api':
                if group["api"] is None:
                    group["api"] = ci
                else:
                    group["ungrouped"].append(ci)
            elif ci.container_type == 'frontend':
                if group["frontend"] is None:
                    group["frontend"] = ci
                else:
                    group["ungrouped"].append(ci)
            else:
                group["ungrouped"].append(ci)
            
            # Nom suggéré : priorité au hub_name API, puis au nom formaté du base_slug
            if not group["suggested_name"]:
                if ci.hub_name:
                    group["suggested_name"] = ci.hub_name
                else:
                    group["suggested_name"] = base.replace("-", " ").title()
        
        # Construire la liste de groupes
        groups = []
        for base, g in groups_map.items():
            # Déterminer le port API
            api_port = None
            if g["api"]:
                api_port = next((p.host_port for p in g["api"].ports if p.host_port), None)
            
            # Déterminer le port frontend
            frontend_port = None
            if g["frontend"]:
                frontend_port = next((p.host_port for p in g["frontend"].ports if p.host_port), None)
            
            # Vérifier si le base_slug est déjà pris
            final_base = base
            if final_base in existing_slugs:
                i = 2
                while f"{final_base}-{i}" in existing_slugs:
                    i += 1
                final_base = f"{final_base}-{i}"
            
            groups.append(DockerAppGroup(
                base_slug=final_base,
                suggested_name=g["suggested_name"] or final_base.replace("-", " ").title(),
                description=g["description"],
                is_shared=g["is_shared"],
                is_registered=g["is_registered"],
                api_container=g["api"],
                frontend_container=g["frontend"],
                api_port=api_port,
                frontend_port=frontend_port,
                ungrouped_containers=g["ungrouped"],
            ))
        
        # Trier : non-enregistrés d'abord, puis par nom
        groups.sort(key=lambda g: (g.is_registered, g.suggested_name.lower()))
        
        logger.info(f"Scan Docker: {len(discovered)} conteneurs, {len(groups)} groupe(s) par {current_user.username} (show_all={show_all})")
        
        return DockerScanResponse(
            available=True,
            docker_version=docker_info.get("version"),
            containers_running=docker_info.get("containers_running", 0),
            containers_total=docker_info.get("containers_total", 0),
            discovered=discovered,
            groups=groups,
        )
        
    except Exception as e:
        logger.error(f"Erreur lors du scan Docker: {e}")
        return DockerScanResponse(
            available=False,
            error=str(e)
        )


@router.post("/docker/reconnect")
async def reconnect_docker(
    current_user: User = Depends(get_current_admin)
):
    """
    Réinitialise la connexion Docker.
    
    Utile si la connexion a échoué au démarrage à cause de permissions
    ou si le socket Docker a été redémarré.
    
    ⚠️ Admin uniquement.
    """
    try:
        from app.docker_scanner import docker_scanner
        
        # Réinitialiser
        docker_scanner.reset()
        
        # Tenter une nouvelle connexion
        if docker_scanner.is_available:
            loop = asyncio.get_running_loop()
            docker_info = await loop.run_in_executor(None, docker_scanner.get_docker_info)
            logger.info(f"✅ Docker reconnecté par {current_user.username}")
            return {
                "success": True,
                "message": "Docker reconnecté avec succès",
                "docker_version": docker_info.get("version"),
                "containers_running": docker_info.get("containers_running", 0)
            }
        else:
            return {
                "success": False,
                "message": "Impossible de se connecter à Docker",
                "error": docker_scanner.last_error
            }
    except Exception as e:
        logger.error(f"Erreur reconnexion Docker: {e}")
        return {
            "success": False,
            "message": "Erreur lors de la reconnexion",
            "error": str(e)
        }


def _network_bytes_from_stats(raw_stats: dict) -> tuple:
    """Somme des compteurs réseau cumulés du conteneur (toutes interfaces).

    Retourne (rx_bytes, tx_bytes). Valeurs manquantes/non numériques ignorées
    (compte à 0) — les débits ↓/↑ sont calculés côté fiche par delta entre ticks.
    """
    networks = raw_stats.get('networks', {}) if isinstance(raw_stats, dict) else {}
    rx_total = 0
    tx_total = 0
    for net_config in networks.values() if isinstance(networks, dict) else []:
        if not isinstance(net_config, dict):
            continue
        try:
            rx_total += int(net_config.get('rx_bytes', 0))
        except (TypeError, ValueError):
            pass
        try:
            tx_total += int(net_config.get('tx_bytes', 0))
        except (TypeError, ValueError):
            pass
    return rx_total, tx_total


@router.get("/{slug}/docker-info", response_model=DockerInfoResponse)
async def get_app_docker_info(
    slug: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_admin)
):
    """
    Récupère les informations Docker détaillées d'une application.
    
    Recherche le conteneur Docker correspondant à l'application via :
    1. Le slug dans les variables d'environnement APP_SLUG
    2. Le slug dans les labels hub.slug
    3. Les ports correspondant aux URLs de l'application
    
    ⚠️ Admin uniquement - Utile pour les développeurs cherchant à intégrer l'API.
    
    Retourne :
    - Informations du conteneur (ID, image, status, created_at)
    - Ports exposés et mappings
    - Labels hub.* configurés
    - Variables d'environnement APP_*
    - Réseaux Docker et adresses IP
    - Infos pour développeurs (comment joindre l'API)
    """
    # Récupérer l'application
    result = await db.execute(select(Application).where(Application.slug == slug))
    app = result.scalar_one_or_none()
    
    if not app:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Application non trouvée"
        )
    
    # Préparer la réponse de base
    response = DockerInfoResponse(
        app_slug=app.slug,
        app_name=app.name,
        app_api_url=app.api_url,
        app_frontend_url=app.frontend_url,
        container_found=False
    )
    
    # Vérifier si Docker est disponible
    if not docker_scanner.is_available:
        response.docker_available = False
        response.developer_info = {
            "warning": "Scan Docker désactivé sur ce serveur",
            "api_url": app.api_url,
            "tip": "Comportement normal en production durcie : le socket Docker n'est pas monté dans le Hub. Utilisez l'URL API directement pour joindre ce service."
        }
        return response
    
    # Extraire le port de l'URL API pour identifier le conteneur
    import re
    from urllib.parse import urlparse
    
    target_ports = set()
    for url in [app.api_url, app.frontend_url]:
        if url:
            try:
                parsed = urlparse(url)
                if parsed.port:
                    target_ports.add(parsed.port)
            except Exception:
                pass
    
    # Scanner tous les conteneurs (y compris arrêtés)
    try:
        client = docker_scanner.client
        if not client:
            response.docker_available = False
            response.developer_info = {
                "warning": "Client Docker non initialisé",
                "api_url": app.api_url,
                "tip": "Comportement normal en production durcie : le socket Docker n'est pas monté dans le Hub. Utilisez l'URL API directement pour joindre ce service."
            }
            return response
        
        loop = asyncio.get_running_loop()
        containers = await loop.run_in_executor(None, lambda: client.containers.list(all=True))
        matching_container = None
        
        for container in containers:
            # Méthode 1: Chercher par APP_SLUG dans les variables d'environnement
            env_vars = {}
            try:
                env_list = container.attrs.get('Config', {}).get('Env', [])
                for env in env_list:
                    if '=' in env:
                        key, value = env.split('=', 1)
                        if key.startswith('APP_'):
                            env_vars[key] = value
            except Exception:
                pass
            
            if env_vars.get('APP_SLUG') == slug:
                matching_container = container
                break
            
            # Méthode 2: Chercher par label hub.slug
            labels = container.labels or {}
            if labels.get('hub.slug') == slug:
                matching_container = container
                break
            
            # Méthode 3: Chercher par ports correspondants
            container_ports = set()
            try:
                for port_str, bindings in (container.ports or {}).items():
                    if bindings:
                        for binding in bindings:
                            host_port = binding.get('HostPort')
                            if host_port:
                                container_ports.add(int(host_port))
            except Exception:
                pass
            
            if target_ports and container_ports and target_ports & container_ports:
                matching_container = container
                break
        
        if not matching_container:
            response.developer_info = {
                "warning": "Conteneur Docker non trouvé pour cette application",
                "api_url": app.api_url,
                "tip": f"Le conteneur pourrait être arrêté ou ne pas avoir APP_SLUG={slug}",
                "searched_ports": list(target_ports)
            }
            return response
        
        # Conteneur trouvé - extraire toutes les infos
        response.container_found = True
        response.container_id = matching_container.short_id
        response.container_name = matching_container.name
        response.container_status = matching_container.status
        
        # Image
        try:
            response.container_image = matching_container.image.tags[0] if matching_container.image.tags else "unknown"
        except Exception:
            response.container_image = matching_container.attrs.get('Config', {}).get('Image', 'unknown')
        
        # Dates
        attrs = matching_container.attrs
        response.container_created = attrs.get('Created', '')[:19]  # Format ISO sans timezone
        state = attrs.get('State', {})
        if state.get('StartedAt'):
            response.container_started_at = state['StartedAt'][:19]
        
        # Ports
        ports = []
        try:
            for port_str, bindings in (matching_container.ports or {}).items():
                parts = port_str.split('/')
                container_port = int(parts[0])
                protocol = parts[1] if len(parts) > 1 else "tcp"
                host_port = None
                if bindings:
                    for binding in bindings:
                        if binding.get('HostPort'):
                            host_port = int(binding['HostPort'])
                            break
                ports.append(DockerPortInfo(
                    container_port=container_port,
                    host_port=host_port,
                    protocol=protocol
                ))
        except Exception as e:
            logger.warning(f"Erreur extraction ports: {e}")
        response.ports = ports
        
        # Labels hub.*
        labels = matching_container.labels or {}
        hub_labels = {k: v for k, v in labels.items() if k.startswith('hub.')}
        response.hub_labels = hub_labels
        
        # Variables APP_*
        env_vars = {}
        try:
            env_list = attrs.get('Config', {}).get('Env', [])
            for env in env_list:
                if '=' in env and env.startswith('APP_'):
                    key, value = env.split('=', 1)
                    env_vars[key] = value
        except Exception:
            pass
        response.app_env_vars = env_vars
        
        # Réseaux
        networks = []
        ip_addresses = {}
        try:
            network_settings = attrs.get('NetworkSettings', {}).get('Networks', {})
            for net_name, net_config in network_settings.items():
                networks.append(net_name)
                if net_config.get('IPAddress'):
                    ip_addresses[net_name] = net_config['IPAddress']
        except Exception:
            pass
        response.networks = networks
        response.ip_addresses = ip_addresses
        
        # Informations pour développeurs
        host_ports = [p.host_port for p in ports if p.host_port]
        response.developer_info = {
            "api_url": app.api_url,
            "status": "running" if matching_container.status == "running" else "stopped",
            "how_to_connect": f"Utilisez {app.api_url} pour joindre l'API",
            "internal_ips": ip_addresses,
            "exposed_ports": host_ports,
            "container_command": f"docker exec -it {matching_container.name} /bin/bash",
            "logs_command": f"docker logs {matching_container.name} --tail 100 -f",
            "tip": "Utilisez le header X-Slug: " + slug + " pour vous identifier auprès du Hub"
        }
        
        if app.frontend_url:
            response.developer_info["frontend_url"] = app.frontend_url
        
        # Récupérer les stats CPU/RAM si le conteneur est running
        if matching_container.status == 'running':
            try:
                from datetime import datetime, timezone
                raw_stats = await asyncio.wait_for(
                    loop.run_in_executor(
                        None, lambda c=matching_container: c.stats(stream=False)
                    ),
                    timeout=5.0
                )
                
                # Calcul CPU %
                cpu_stats = raw_stats.get('cpu_stats', {})
                precpu_stats = raw_stats.get('precpu_stats', {})
                cpu_usage = cpu_stats.get('cpu_usage', {})
                precpu_usage = precpu_stats.get('cpu_usage', {})
                
                cpu_delta = cpu_usage.get('total_usage', 0) - precpu_usage.get('total_usage', 0)
                system_delta = cpu_stats.get('system_cpu_usage', 0) - precpu_stats.get('system_cpu_usage', 0)
                num_cpus = cpu_stats.get('online_cpus', 1)
                cpu_percent = 0.0
                if system_delta > 0:
                    cpu_percent = round((cpu_delta / system_delta) * num_cpus * 100, 1)
                
                # RAM
                mem_stats = raw_stats.get('memory_stats', {})
                mem_usage = mem_stats.get('usage', 0) - mem_stats.get('stats', {}).get('cache', 0)
                mem_limit = mem_stats.get('limit', 0)
                
                # Uptime
                uptime_seconds = None
                try:
                    started_at = matching_container.attrs.get('State', {}).get('StartedAt', '')
                    if started_at:
                        clean_ts = started_at.split('.')[0]
                        if clean_ts.endswith('Z'):
                            clean_ts = clean_ts[:-1]
                        start_time = datetime.fromisoformat(clean_ts).replace(tzinfo=timezone.utc)
                        now = datetime.now(timezone.utc)
                        uptime_seconds = int((now - start_time).total_seconds())
                except Exception:
                    pass

                # Réseau cumulé (toutes interfaces)
                net_rx_bytes, net_tx_bytes = _network_bytes_from_stats(raw_stats)

                response.container_stats = {
                    "cpu_percent": cpu_percent,
                    "memory_usage_mb": round(mem_usage / (1024 * 1024), 1),
                    "memory_limit_mb": round(mem_limit / (1024 * 1024), 1),
                    "uptime_seconds": uptime_seconds,
                    # Compteurs réseau cumulés (mini-cockpit fiche : débit = delta
                    # entre deux ticks consécutifs côté front)
                    "net_rx_bytes": net_rx_bytes,
                    "net_tx_bytes": net_tx_bytes,
                }
            except asyncio.TimeoutError:
                logger.debug(f"Timeout stats pour {matching_container.name}")
            except Exception as e:
                logger.debug(f"Stats indisponibles pour {matching_container.name}: {e}")
        
        logger.info(f"🔍 Docker info pour '{slug}' consulté par {current_user.username}")
        return response
        
    except Exception as e:
        logger.error(f"Erreur récupération info Docker pour {slug}: {e}")
        response.developer_info = {
            "error": str(e),
            "api_url": app.api_url
        }
        return response


@router.put("/{app_id}/shared")
async def set_app_shared(
    app_id: int,
    is_shared: bool,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_admin),
):
    """
    Marque une application comme service partagé (admin uniquement).
    
    Si is_shared=True :
    - Cette application sera automatiquement accessible par tous les nouveaux service accounts créés
    - L'application est ajoutée aux permissions de tous les service accounts EXISTANTS
    
    Si is_shared=False :
    - L'application est retirée des permissions de tous les service accounts (sauf son SA propriétaire)
    """
    result = await db.execute(
        select(Application).where(Application.id == app_id)
    )
    app = result.scalar_one_or_none()
    
    if not app:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Application non trouvée"
        )
    
    # Vérifier si le statut change vraiment
    old_shared = app.is_shared_service
    if old_shared == is_shared:
        return {
            "message": f"Application '{app.slug}' déjà en mode is_shared_service={is_shared}",
            "app_id": app.id,
            "slug": app.slug,
            "is_shared_service": is_shared,
            "service_accounts_updated": 0
        }
    
    app.is_shared_service = is_shared
    db.add(app)
    await db.commit()
    await db.refresh(app)
    
    # Gérer les permissions M2M automatiquement
    sa_updated_count = 0
    if is_shared:
        # Passé à True → Ajouter aux permissions de tous les SA
        sa_updated_count = await add_shared_service_to_all_service_accounts(db, app)
    else:
        # Passé à False → Retirer des permissions des SA (sauf propriétaire)
        sa_updated_count = await remove_shared_service_from_all_service_accounts(db, app)
    
    if sa_updated_count > 0:
        await db.commit()
    
    action = "ajoutée à" if is_shared else "retirée de"
    logger.info(f"🔧 Application '{app.slug}' is_shared_service={is_shared} par {current_user.username} - {action} {sa_updated_count} SA")
    
    return {
        "message": f"Application '{app.slug}' mise à jour - {action} {sa_updated_count} Service Account(s)",
        "app_id": app.id,
        "slug": app.slug,
        "is_shared_service": is_shared,
        "service_accounts_updated": sa_updated_count
    }


# ===== Docker Sync =====

@router.post("/docker/sync")
async def sync_docker_applications(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_admin)
):
    """
    Synchronise l'état des applications avec les conteneurs Docker.
    
    - Désactive (is_active=False) les applications dont le conteneur est arrêté
    - Réactive (is_active=True) les applications dont le conteneur est en cours d'exécution
    
    ⚠️ Admin uniquement - Nécessite l'accès au socket Docker.
    
    Returns:
        Rapport de synchronisation avec les apps activées/désactivées
    """
    try:
        from app.docker_scanner import docker_scanner
    except ImportError as e:
        logger.warning(f"Module docker_scanner non disponible: {e}")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Module Docker Scanner non disponible"
        )
    
    if not docker_scanner.is_available:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Docker non accessible: {docker_scanner.last_error}"
        )
    
    # Récupérer toutes les applications en base
    result = await db.execute(
        select(Application)
        .where(Application.is_unmanaged == False)
    )
    apps = result.scalars().all()
    
    if not apps:
        return {
            "message": "Aucune application à synchroniser",
            "activated": [],
            "deactivated": [],
            "unchanged": []
        }
    
    # Scanner tous les conteneurs Docker (y compris arrêtés) — appel bloquant → executor
    loop = asyncio.get_running_loop()
    containers = await loop.run_in_executor(None, lambda: docker_scanner.scan_containers(include_stopped=True))
    
    # Extraire les ports hôte des conteneurs en cours d'exécution
    running_ports = set()
    stopped_ports = set()
    
    for container in containers:
        for port in container.ports:
            if port.host_port:
                if container.status == "running":
                    running_ports.add(port.host_port)
                else:
                    stopped_ports.add(port.host_port)
    
    activated = []
    deactivated = []
    unchanged = []
    
    for app in apps:
        # Extraire le port depuis l'api_url de l'application
        from urllib.parse import urlparse
        app_port = None
        if app.api_url:
            try:
                parsed = urlparse(app.api_url)
                app_port = parsed.port
            except Exception:
                pass
        
        if not app_port:
            # Pas de port identifiable, on ne touche pas à l'app
            unchanged.append({
                "slug": app.slug,
                "reason": "Port non identifiable"
            })
            continue
        
        # Vérifier si le port est dans les conteneurs en cours d'exécution
        if app_port in running_ports:
            if not app.is_active:
                # Réactiver l'application
                app.is_active = True
                activated.append(app.slug)
                logger.info(f"✅ Application '{app.slug}' réactivée (conteneur en cours d'exécution sur port {app_port})")
            else:
                unchanged.append({
                    "slug": app.slug,
                    "reason": "Déjà active"
                })
        elif app_port in stopped_ports:
            if app.is_active:
                # Désactiver l'application
                app.is_active = False
                deactivated.append(app.slug)
                logger.info(f"⏸️ Application '{app.slug}' désactivée (conteneur arrêté sur port {app_port})")
            else:
                unchanged.append({
                    "slug": app.slug,
                    "reason": "Déjà inactive"
                })
        else:
            # Port non trouvé dans les conteneurs Docker
            # On considère que l'app n'est plus disponible
            if app.is_active:
                app.is_active = False
                deactivated.append(app.slug)
                logger.info(f"⏸️ Application '{app.slug}' désactivée (aucun conteneur sur port {app_port})")
            else:
                unchanged.append({
                    "slug": app.slug,
                    "reason": "Conteneur introuvable, déjà inactive"
                })
    
    await db.commit()
    
    # Log si des changements
    if activated or deactivated:
        await log_action(
            db=db,
            user_id=current_user.id if current_user else None,
            action="docker_sync",
            target="applications",
            ip_address=None,
            user_agent=None,
            details=f"Sync Docker: {len(activated)} activées, {len(deactivated)} désactivées"
        )
    
    return {
        "message": f"Synchronisation terminée",
        "activated": activated,
        "deactivated": deactivated,
        "unchanged_count": len(unchanged),
        "docker_info": await loop.run_in_executor(None, docker_scanner.get_docker_info)
    }


async def auto_sync_docker_applications(db: AsyncSession) -> dict:
    """
    Version interne de la synchronisation Docker (pour la tâche périodique).
    
    Ne nécessite pas d'authentification, utilisé uniquement en interne.
    """
    try:
        from app.docker_scanner import docker_scanner
    except ImportError:
        return {"error": "Module Docker Scanner non disponible"}
    
    if not docker_scanner.is_available:
        return {"error": f"Docker non accessible: {docker_scanner.last_error}"}
    
    # Récupérer toutes les applications en base
    result = await db.execute(
        select(Application)
        .where(Application.is_system_app == False)
        .where(Application.is_unmanaged == False)
    )
    apps = result.scalars().all()
    
    if not apps:
        return {"message": "Aucune application", "changes": 0}
    
    # Scanner tous les conteneurs Docker — appel bloquant → executor
    loop = asyncio.get_running_loop()
    containers = await loop.run_in_executor(None, lambda: docker_scanner.scan_containers(include_stopped=True))
    
    # Extraire les ports hôte des conteneurs en cours d'exécution
    running_ports = set()
    for container in containers:
        if container.status == "running":
            for port in container.ports:
                if port.host_port:
                    running_ports.add(port.host_port)
    
    changes = 0
    
    for app in apps:
        from urllib.parse import urlparse
        app_port = None
        if app.api_url:
            try:
                parsed = urlparse(app.api_url)
                app_port = parsed.port
            except Exception:
                pass
        
        if not app_port:
            continue
        
        should_be_active = app_port in running_ports
        
        if should_be_active and not app.is_active:
            app.is_active = True
            changes += 1
            logger.info(f"✅ [Auto-Sync] Application '{app.slug}' réactivée")
        elif not should_be_active and app.is_active:
            app.is_active = False
            changes += 1
            logger.info(f"⏸️ [Auto-Sync] Application '{app.slug}' désactivée")
    
    if changes > 0:
        await db.commit()
    
    return {"message": "Sync auto terminée", "changes": changes}


# ===== Favoris =====

@router.post("/{app_id}/favorite", status_code=status.HTTP_204_NO_CONTENT)
async def add_favorite(
    app_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Ajoute une application aux favoris de l'utilisateur courant"""
    result = await db.execute(select(Application).where(Application.id == app_id))
    app = result.scalar_one_or_none()
    if not app:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Application non trouvée")

    existing = await db.execute(
        select(UserFavorite).where(
            UserFavorite.user_id == current_user.id,
            UserFavorite.app_id == app_id
        )
    )
    if existing.scalar_one_or_none():
        return  # Déjà en favori

    db.add(UserFavorite(user_id=current_user.id, app_id=app_id))
    await db.commit()


@router.delete("/{app_id}/favorite", status_code=status.HTTP_204_NO_CONTENT)
async def remove_favorite(
    app_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Retire une application des favoris de l'utilisateur courant"""
    result = await db.execute(
        select(UserFavorite).where(
            UserFavorite.user_id == current_user.id,
            UserFavorite.app_id == app_id
        )
    )
    fav = result.scalar_one_or_none()
    if not fav:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Favori non trouvé")

    await db.delete(fav)
    await db.commit()


@router.post("/dependencies", response_model=DependenciesPushResponse)
async def push_app_dependencies(
    body: DependenciesPush,
    request: Request,
    db: AsyncSession = Depends(get_db),
    entity: Union[User, ServiceAccount] = Depends(get_current_entity),
):
    """Une app pousse son graphe de dépendances (contenu de son depends.yaml).

    Remplace toutes les lignes ``source_slug = <caller>`` par les nouvelles.
    Préserve ``last_sync_at`` pour les paires (source, target) qui existaient déjà.
    """
    if not isinstance(entity, ServiceAccount):
        raise HTTPException(status_code=403, detail="Cet endpoint est réservé aux service accounts (M2M)")

    from app.m2m_authorization import authorize_service_account_slug
    source_slug = await authorize_service_account_slug(
        request=request,
        service_account=entity,
        requested_slug=request.headers.get("x-slug"),
        db=db,
    )
    if not source_slug:
        raise HTTPException(status_code=400, detail="X-Slug header requis (ou app associée au SA)")

    # Capturer les last_sync_at existants pour préservation
    existing = (await db.execute(
        select(AppDependency).where(AppDependency.source_slug == source_slug)
    )).scalars().all()
    sync_map = {row.target_slug: row.last_sync_at for row in existing}

    # Supprimer les anciennes lignes
    for row in existing:
        await db.delete(row)
    await db.flush()

    # Insérer les nouvelles (préserver last_sync_at si la paire existait)
    now = utcnow()
    for entry in body.depends_on:
        if entry.slug == source_slug:
            continue  # pas d'auto-dépendance
        dep = AppDependency(
            source_slug=source_slug,
            target_slug=entry.slug,
            note=entry.note,
            declared_at=now,
            last_sync_at=sync_map.get(entry.slug),  # None si nouvelle
        )
        db.add(dep)

    await db.commit()
    return DependenciesPushResponse(stored=len(body.depends_on), source_slug=source_slug)


@router.post("/sync-report")
async def report_app_sync(
    body: SyncReport,
    request: Request,
    db: AsyncSession = Depends(get_db),
    entity: Union[User, ServiceAccount] = Depends(get_current_entity),
):
    """Une app signale qu'elle vient de synchro avec ``target``.

    Met à jour ``last_sync_at``. Si la paire (source, target) n'existe pas,
    crée une ligne orpheline (cas où le depends.yaml n'a pas encore été reçu).
    Best-effort : ne lève jamais côté appelant (cf. hub_client.report_sync).
    """
    if not isinstance(entity, ServiceAccount):
        raise HTTPException(status_code=403, detail="Cet endpoint est réservé aux service accounts (M2M)")

    from app.m2m_authorization import authorize_service_account_slug
    source_slug = await authorize_service_account_slug(
        request=request,
        service_account=entity,
        requested_slug=request.headers.get("x-slug"),
        db=db,
    )
    if not source_slug:
        raise HTTPException(status_code=400, detail="X-Slug header requis")

    existing = (await db.execute(
        select(AppDependency).where(
            AppDependency.source_slug == source_slug,
            AppDependency.target_slug == body.target,
        )
    )).scalar_one_or_none()

    now = utcnow()
    if existing:
        existing.last_sync_at = now
    else:
        db.add(AppDependency(
            source_slug=source_slug,
            target_slug=body.target,
            last_sync_at=now,
        ))
    await db.commit()
    return {"ok": True, "source": source_slug, "target": body.target, "last_sync_at": now.isoformat()}
