# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""
Apps Health Dashboard — monitoring et actions admin sur les apps enregistrees.
"""
import time
import logging
import re
import anyio
from datetime import datetime, timezone
from typing import Optional, List

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import get_current_admin
from app.database import get_db
from app.models import Application, User
from app.docker_scanner import docker_scanner
from app.github_client import (
    github_headers, load_db_token, invalidate_token_cache,
    fetch_github_json, fetch_github_raw, parse_github_url,
)
from app.health_checker import (
    get_container_states_batch, find_containers_for_app, count_containers_batch,
)
from app.workshop_service import get_workshop_state, _app_dir, _git_state
from app.update_engine import EngineError, EngineUnreachable
from app.update_cache import TTLCache
from app.routes.updates import _engine_for_request

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/apps", tags=["apps-health"])

# /api/health est le standard du parc (template + applications) → testé en premier.
# On ne break que sur un 2xx (vrai health endpoint) ou un 5xx (degraded) ;
# un 4xx (ex: 404 sur /health nu) indique juste que le serveur est joignable
# et qu'on doit essayer le path suivant.
HEALTH_PATHS = ["/api/health", "/health", "/"]
DETAILED_PATH = "/api/health/detailed"
PROBE_TIMEOUT = 5


# ─── Schemas ──────────────────────────────────────────────────────────

class AppHealthItem(BaseModel):
    id: int
    slug: str
    name: str
    icon: Optional[str] = None
    color: Optional[str] = None
    api_url: str
    status: str  # "online" | "offline" | "degraded" | "stopped"
    latency_ms: int = 0
    version: Optional[str] = None
    error: Optional[str] = None
    checked_at: str = ""
    # Champs enrichis (issus de /api/health/detailed quand disponible)
    uptime_seconds: Optional[float] = None
    hub_connected: Optional[bool] = None
    services_count: Optional[int] = None
    m2m_token_available: Optional[bool] = None
    # Nombre de conteneurs du groupe compose de l'app (None si app distante
    # ou Docker indisponible) — affiché « N cont. » côté dashboard
    containers_count: Optional[int] = None
    # État atelier agrégé (chargement unifié) : {exists, ws_ref, ws_commit,
    # git_ok} pour les apps gérées locales ; None pour les apps système,
    # distantes ou si la lecture échoue (le front rend alors son placeholder
    # caché). Remplace les N x GET /apps/{slug}/workshop d'après-rendu.
    workshop: Optional[dict] = None
    # App système (HUB lui-même) — traité différemment côté UI
    is_system_app: bool = False

class HealthSummary(BaseModel):
    online: int = 0
    offline: int = 0
    degraded: int = 0
    stopped: int = 0
    total: int = 0

class AppsHealthResponse(BaseModel):
    apps: List[AppHealthItem]
    summary: HealthSummary

class ContainerActionResult(BaseModel):
    """Résultat de l'action sur UN conteneur du groupe compose."""
    name: str
    ok: bool
    state: str  # état docker-py après action (ou avant, si échec)
    detail: Optional[str] = None


class RestartResponse(BaseModel):
    ok: bool
    container_name: Optional[str] = None  # rétrocompat : 1er conteneur du groupe
    status: Optional[str] = None          # rétrocompat : état de ce conteneur
    detail: Optional[str] = None
    containers: List[ContainerActionResult] = []


class HubctlActionResponse(BaseModel):
    ok: bool
    action: str  # "start", "stop", "restart"
    message: str
    detail: Optional[str] = None
    containers: List[ContainerActionResult] = []


class AppLogsResponse(BaseModel):
    ok: bool
    lines: str
    service: str = "api"


class UpdateCheckResponse(BaseModel):
    # None = indéterminé : échec du passthrough moteur (ruling 1 — état
    # inconnu assumé, jamais une retombée tags qui dirait ce que
    # origin/main appliquera) ; le front affiche « état inconnu ».
    update_available: Optional[bool] = None
    current_version: Optional[str] = None
    latest_version: Optional[str] = None
    release_url: Optional[str] = None
    published_at: Optional[str] = None
    repo_configured: bool = False
    # Provenance de latest_version : "engine" (cible origin/main via le
    # démon hubctl), "release" (releases/latest), "tag"
    # (retombée sur le dernier tag semver du repo) ou None (aucun des
    # deux / échec du passthrough moteur).
    source: Optional[str] = None
    # Instance atelier : pas une candidate MAJ (elle suit la branche du
    # parent via updateWorkshop) — réponse immédiate, aucun appel GitHub.
    is_workshop: bool = False
    # Horodatage iso UTC du check (rempli sur TOUTES les réponses) : le
    # front juge la péremption d'un check en cache contre le dernier job
    # réussi du sujet (miroir) et ignore un check fabriqué avant cette
    # mise à jour.
    fetched_at: Optional[str] = None


class ChangelogResponse(BaseModel):
    ok: bool
    markdown: Optional[str] = None
    repo_configured: bool = False


class ReleaseItem(BaseModel):
    tag: str
    name: str = ""
    published_at: str = ""
    body: str = ""
    html_url: str = ""


class ReleasesResponse(BaseModel):
    ok: bool
    releases: List[ReleaseItem] = []
    repo_configured: bool = False


class FileChange(BaseModel):
    filename: str
    status: str  # added, modified, removed, renamed
    additions: int = 0
    deletions: int = 0
    patch: Optional[str] = None


class DiffResponse(BaseModel):
    ok: bool
    from_tag: str
    to_tag: str
    total_commits: int = 0
    files: List[FileChange] = []
    html_url: Optional[str] = None

# ─── Helpers ──────────────────────────────────────────────────────────

def _get_httpx_client():
    import httpx
    return httpx.AsyncClient(
        timeout=httpx.Timeout(PROBE_TIMEOUT),
        verify=False,
        follow_redirects=False,
    )


# ─── Actions multi-conteneurs ─────────────────────────────────────────

# Une app = 2-3 conteneurs (api, frontend, postgres) partageant APP_SLUG /
# projet compose. L'action s'applique à CHAQUE conteneur du groupe (anciennement
# _find_container_for_app n'en retournait qu'un : « Arrêter » coupait parfois
# le frontend seul, laissant l'app en ligne). Grouping partagé dans
# app/health_checker.py (find_containers_for_app).

ACTION_LABELS = {"start": "Demarrage", "stop": "Arret", "restart": "Redemarrage"}


def _apply_container_action(containers, action: str, admin_username: str, slug: str):
    """Applique l'action Docker à CHAQUE conteneur du groupe.

    Un échec sur un conteneur n'interrompt pas les autres : l'erreur est
    portée par le detail du ContainerActionResult concerné.
    """
    results = []
    for container in containers:
        ok = True
        detail = None
        try:
            if action == "stop":
                container.stop(timeout=10)
            elif action == "start":
                container.start()
            else:  # restart
                container.restart(timeout=10)
            container.reload()
            state = container.status
            logger.info(
                f"{ACTION_LABELS[action]} {container.name} (app: {slug}) "
                f"par {admin_username}"
            )
        except Exception as e:
            ok = False
            detail = str(e)[:300]
            state = getattr(container, "status", "") or ""
            logger.error(f"Echec {action} {container.name} (app: {slug}): {e}")
        results.append(ContainerActionResult(
            name=container.name, ok=ok, state=state, detail=detail,
        ))
    return results


def _action_message(action: str, app_name: str, results) -> str:
    """Message résumé : reussi (n/n conteneurs), partiel (k/n) ou echec."""
    total = len(results)
    succeeded = sum(1 for r in results if r.ok)
    noun = ACTION_LABELS[action]
    if succeeded == total:
        return f"{noun} de {app_name} reussi ({total}/{total} conteneurs)"
    if succeeded == 0:
        return f"Echec du {noun.lower()} de {app_name} (0/{total})"
    return f"{noun} partiel de {app_name} ({succeeded}/{total})"


# ─── Routes ───────────────────────────────────────────────────────────

async def _workshop_state_for_app(slug: str) -> Optional[dict]:
    """État atelier lite pour le payload /apps/health (chargement unifié).

    Lecture disque (get_workshop_state, en thread — I/O fichiers) + git_ok
    (subprocess async). Échec silencieux -> None : le front rend son
    placeholder caché, jamais un 500 pour un badge. Les champs lourds du
    détail (active_operation, git_repo_url, ports…) ne sont pas chargés :
    le chip du dashboard n'en a pas besoin, la modal atelier appelle la
    route dédiée GET /{slug}/workshop à l'ouverture.
    """
    try:
        state = await anyio.to_thread.run_sync(get_workshop_state, slug)
        st = await _git_state(_app_dir(slug))
        state["git_ok"] = bool(st.get("ok"))
    except Exception as e:
        logger.warning(f"Atelier {slug}: lecture impossible ({e})")
        return None
    return {
        "exists": bool(state.get("exists")),
        "ws_ref": state.get("ws_ref"),
        "ws_commit": state.get("ws_commit"),
        "git_ok": bool(state.get("git_ok")),
    }


@router.get("/health", response_model=AppsHealthResponse)
async def get_apps_health(
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(Application)
        .where(Application.is_active == True)
        .where(Application.is_unmanaged == False)
        .order_by(Application.name)
    )
    apps = result.scalars().all()

    # Comptage batch des conteneurs : UNE SEULE liste Docker pour tout le
    # dashboard (jamais un list() par app). Apps distantes : aucun conteneur
    # local fiable → pas comptées (champ None). Docker indisponible → None.
    local_slugs = [
        a.slug for a in apps if not bool(getattr(a, "is_remote", False))
    ]
    containers_count_map = count_containers_batch(local_slugs) if local_slugs else {}

    # États Docker batchés : UNE SEULE liste Docker pour toutes les apps,
    # exécutée EN THREAD (jamais dans l'event loop). Le Docker-first v1
    # appelait get_container_state (synchrone, docker-py) au début de CHAQUE
    # probe : les N appels séquentiels bloquaient la boucle au démarrage des
    # sondes parallèles, les réponses HTTP des premières apps étaient traitées
    # en retard -> latences mesurées gonflées en cascade (gradient 1277 -> 36 ms
    # dans l'ordre alphabétique).
    container_states_map = (
        await anyio.to_thread.run_sync(get_container_states_batch, local_slugs)
        if local_slugs else {}
    )

    async def probe_app(app: Application) -> AppHealthItem:
        base_url = app.api_url.rstrip("/")
        now = time.time()
        status = "offline"
        latency_ms = 0
        version = None
        error = None
        uptime_seconds = None
        hub_connected = None
        services_count = None
        m2m_token_available = None
        is_system = bool(getattr(app, "is_system_app", False))
        is_hub = is_system and app.slug == "hub"
        is_remote = bool(getattr(app, "is_remote", False))

        # Docker-first : une app dont le conteneur est off n'est pas sondée en
        # HTTP — elle paierait PROBE_TIMEOUT x len(HEALTH_PATHS) (jusqu'à 15 s)
        # pour aboutir à la même conclusion « stopped » (classification qui
        # n'arrivait qu'en fin de probe). Running, ou Docker indisponible
        # (None) : sonde HTTP normale, classification existante conservée.
        # État lu depuis le batch pré-calculé (aucun appel Docker ici : tout
        # appel synchrone dans l'event loop bloque le traitement des réponses
        # HTTP des autres sondes et gonfle les latences mesurées).
        container_state_early = container_states_map.get(app.slug)
        if container_state_early is not None and container_state_early != "running":
            return AppHealthItem(
                id=app.id,
                slug=app.slug,
                name=app.name,
                icon=app.icon,
                color=app.color,
                api_url=app.api_url,
                status="stopped",
                latency_ms=0,
                version=None,
                error=(
                    "Conteneur absent"
                    if container_state_early == "absent"
                    else f"Conteneur {container_state_early}"
                ),
                checked_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
                containers_count=containers_count_map.get(app.slug),
                is_system_app=is_system,
            )

        # Pour le HUB lui-meme : sonde normale + version lue localement
        async with _get_httpx_client() as client:
            # Phase 1 : trouver un endpoint sante joignable.
            # On ne s'arrete que sur un 2xx (vrai health endpoint) ou un 5xx
            # (degraded). Un 4xx (ex: 404 sur /health nu) = serveur joignable,
            # on continue avec le path suivant.
            for path in HEALTH_PATHS:
                try:
                    start = time.time()
                    resp = await client.get(base_url + path)
                    latency_ms = int((time.time() - start) * 1000)

                    if 200 <= resp.status_code < 300:
                        status = "online"
                        try:
                            body = resp.json()
                            if isinstance(body, dict):
                                version = body.get("version")
                        except Exception:
                            pass
                        break
                    elif resp.status_code >= 500:
                        status = "degraded"
                        error = f"HTTP {resp.status_code} {resp.reason_phrase or ''}".strip()
                        break
                    else:
                        # 3xx/4xx = serveur joignable mais pas d'endpoint sante
                        # standard sur ce path. On marque joignable et on tente
                        # le path suivant (ne pas break).
                        if status == "offline":
                            status = "online"
                except Exception as e:
                    error = str(e)[:200]
                    continue

            # Phase 2 : si l'app est joignable, sonder /api/health/detailed
            # pour recuperer les donnees riches (uptime, hub, services, version).
            # Endpoint optionnel : echec silencieux.
            # Sauf pour le HUB lui-meme : il n'expose pas /api/health/detailed
            # (enrichissement local dans le bloc is_hub ci-dessous) — le sonder
            # genere un 404 auto-inflige journalise dans l'audit a chaque check.
            if status == "online" and not is_hub:
                try:
                    resp = await client.get(base_url + DETAILED_PATH)
                    if 200 <= resp.status_code < 300:
                        body = resp.json()
                        if isinstance(body, dict):
                            if not version:
                                app_info = body.get("app")
                                if isinstance(app_info, dict):
                                    version = app_info.get("version")
                            uptime_seconds = body.get("uptime_seconds")
                            hub_info = body.get("hub")
                            if isinstance(hub_info, dict):
                                hub_connected = hub_info.get("connected")
                                m2m_token_available = hub_info.get("m2m_token_available")
                            services_info = body.get("services")
                            if isinstance(services_info, dict):
                                services_count = services_info.get("discovered_count")
                except Exception:
                    pass

        # Classification offline : distinguer une app stoppée volontairement
        # (conteneur Docker off) d'une vraie panne (conteneur actif
        # injoignable). Appel Docker unique, seulement sur cette branche.
        if status == "offline":
            if bool(getattr(app, "is_remote", False)):
                # App distante : aucun conteneur local, Docker ne peut rien
                # dire de fiable -> offline, pas de classification stopped.
                if not error:
                    error = "Aucune reponse sur /health, /api/health, /"
            else:
                container_state = container_states_map.get(app.slug)
                if container_state is not None and container_state != "running":
                    # Docker joignable et conteneur non-actif : arrêt volontaire.
                    status = "stopped"
                    error = (
                        "Conteneur absent"
                        if container_state == "absent"
                        else f"Conteneur {container_state}"
                    )
                elif not error:
                    error = "Aucune reponse sur /health, /api/health, /"

        # Pour le HUB : enrichir avec la version lue localement
        # et les metriques internes (pas de /api/health/detailed expose)
        if is_hub:
            if not version:
                from app.routes.docs import get_hub_version as _get_hub_version
                version = _get_hub_version()
            # Uptime processus calcule depuis /proc/self/stat (Linux)
            if uptime_seconds is None:
                try:
                    with open("/proc/self/stat") as f:
                        # Le champ 22 est starttime en ticks depuis le boot
                        fields = f.read().split()
                        if len(fields) > 21:
                            uptime_ticks = int(fields[21])
                            with open("/proc/uptime") as fu:
                                system_uptime_s = float(fu.read().split()[0])
                            CLK_TCK = 100  # sysconf(_SC_CLK_TCK) typique
                            process_start_s = uptime_ticks / CLK_TCK
                            uptime_seconds = max(0, system_uptime_s - process_start_s)
                except Exception:
                    pass

        return AppHealthItem(
            id=app.id,
            slug=app.slug,
            name=app.name,
            icon=app.icon,
            color=app.color,
            api_url=app.api_url,
            status=status,
            latency_ms=latency_ms,
            version=version,
            error=error,
            checked_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
            uptime_seconds=uptime_seconds,
            hub_connected=hub_connected,
            services_count=services_count,
            m2m_token_available=m2m_token_available,
            containers_count=containers_count_map.get(app.slug),
            is_system_app=is_system,
        )

    import asyncio
    items = await asyncio.gather(*[probe_app(app) for app in apps])

    # États atelier agrégés (chargement unifié) : le front n'appelle plus
    # N x GET /{slug}/workshop après le rendu — lecture disque + git en
    # parallèle, hors apps système et distantes (hors périmètre atelier).
    managed_apps = [
        a for a in apps
        if not bool(getattr(a, "is_system_app", False))
        and not bool(getattr(a, "is_remote", False))
    ]
    workshop_map: dict = {}
    if managed_apps:
        ws_results = await asyncio.gather(
            *[_workshop_state_for_app(a.slug) for a in managed_apps]
        )
        workshop_map = {
            a.slug: st for a, st in zip(managed_apps, ws_results) if st is not None
        }
    for item in items:
        item.workshop = workshop_map.get(item.slug)

    summary = HealthSummary(
        total=len(items),
        online=sum(1 for i in items if i.status == "online"),
        offline=sum(1 for i in items if i.status == "offline"),
        degraded=sum(1 for i in items if i.status == "degraded"),
        stopped=sum(1 for i in items if i.status == "stopped"),
    )

    return AppsHealthResponse(apps=list(items), summary=summary)


@router.post("/{slug}/restart", response_model=RestartResponse)
async def restart_app(
    slug: str,
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(Application).where(Application.slug == slug, Application.is_active == True)
    )
    app = result.scalar_one_or_none()
    if not app:
        raise HTTPException(status_code=404, detail=f"Application '{slug}' non trouvee")

    containers = find_containers_for_app(slug)

    if not containers:
        raise HTTPException(
            status_code=404,
            detail=f"Aucun conteneur Docker trouve pour '{slug}'. "
                   f"Verifiez que le conteneur a APP_SLUG={slug} ou le label hub.slug={slug}."
        )

    results = _apply_container_action(
        containers, "restart", current_admin.username, slug
    )
    ok = all(r.ok for r in results)
    logger.info(
        f"Restart {slug}: {sum(1 for r in results if r.ok)}/{len(results)} "
        f"conteneurs par {current_admin.username}"
    )
    return RestartResponse(
        ok=ok,
        # Rétrocompat : premier conteneur du groupe (ordre trié par nom)
        container_name=results[0].name,
        status=results[0].state,
        detail=next((r.detail for r in results if r.detail), None),
        containers=results,
    )


# ─── Pilotage hubctl ──────────────────────────────────────────────────

@router.post("/{slug}/start", response_model=HubctlActionResponse)
async def start_app(
    slug: str,
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    app = await _get_app_or_404(db, slug)
    containers = find_containers_for_app(slug)
    if not containers:
        raise HTTPException(
            status_code=404,
            detail=f"Aucun conteneur Docker trouve pour '{slug}'. "
                   f"Verifiez que le conteneur a APP_SLUG={slug}.",
        )
    results = _apply_container_action(
        containers, "start", current_admin.username, slug
    )
    ok = all(r.ok for r in results)
    return HubctlActionResponse(
        ok=ok,
        action="start",
        message=_action_message("start", app.name, results),
        detail=next((r.detail for r in results if r.detail), None),
        containers=results,
    )


@router.post("/{slug}/stop", response_model=HubctlActionResponse)
async def stop_app(
    slug: str,
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    app = await _get_app_or_404(db, slug)
    containers = find_containers_for_app(slug)
    if not containers:
        raise HTTPException(
            status_code=404,
            detail=f"Aucun conteneur Docker trouve pour '{slug}'. "
                   f"Verifiez que le conteneur a APP_SLUG={slug}.",
        )
    results = _apply_container_action(
        containers, "stop", current_admin.username, slug
    )
    ok = all(r.ok for r in results)
    return HubctlActionResponse(
        ok=ok,
        action="stop",
        message=_action_message("stop", app.name, results),
        detail=next((r.detail for r in results if r.detail), None),
        containers=results,
    )


@router.get("/{slug}/logs", response_model=AppLogsResponse)
async def get_app_logs(
    slug: str,
    tail: int = Query(default=100, ge=10, le=2000),
    service: str = Query(default="api", description="api, frontend, postgres, db, ou empty pour tous"),
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    app = await _get_app_or_404(db, slug)

    # Trouver le conteneur cible via l'API Docker (docker-py, pas CLI)
    container = None
    if service:
        # Chercher un conteneur dont le nom contient {slug}-{service}
        try:
            if docker_scanner.is_available:
                all_containers = docker_scanner.client.containers.list(all=True)
                for c in all_containers:
                    if c.name and (slug + "-" + service) in c.name:
                        container = c
                        break
        except Exception:
            pass

    # Fallback : premier conteneur du groupe compose de l'app (tri par nom —
    # l'api remonte en général en premier ; group-aware, pas un seul match)
    if not container:
        group = find_containers_for_app(slug)
        container = group[0] if group else None

    if not container:
        svc_label = service or "tous"
        raise HTTPException(
            status_code=404,
            detail=f"Aucun conteneur trouve pour '{slug}' (service={svc_label}). "
                   f"Verifiez que le conteneur a APP_SLUG={slug}.",
        )

    try:
        logs_bytes = container.logs(tail=tail, stdout=True, stderr=True)
        lines = logs_bytes.decode("utf-8", errors="replace")
        return AppLogsResponse(
            ok=True,
            lines=lines[-10000:],
            service=service or container.name,
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Erreur logs: {e}")


# ─── GitHub update check + changelog ──────────────────────────────────

_SEMVER_TAG_RE = re.compile(r"^\d+\.\d+\.\d+([\-+.].*)?$")


def latest_semver_tag(tag_names: List[str]) -> Optional[str]:
    """Dernier tag semver d'une liste de noms de tags GitHub (pur, sans I/O).

    Les repos du parc publient des TAGS, pas des releases — parfois non
    semantiques (ex. backup/pre-rollback-mcp-20261025). Filtre apres strip
    du prefixe « v » par ^\\d+\\.\\d+\\.\\d+([\\-+.].*)?$, maximum par
    packaging.version.parse. Un tag matchant la regex mais non parseable
    (ex. 1.2.3+) est ecarte : jamais propose comme latest_version.
    Retourne None si aucun tag semver exploitable.
    """
    from packaging.version import parse as vparse

    candidates = []
    for name in tag_names:
        tag = (name or "").lstrip("v")
        if not tag or not _SEMVER_TAG_RE.match(tag):
            continue
        try:
            candidates.append((vparse(tag), tag))
        except Exception:
            continue
    if not candidates:
        return None
    return max(candidates, key=lambda pair: pair[0])[1]


def _engine_eligible(app: Application) -> bool:
    """L'app est-elle éligible au passthrough moteur ? Même critère que la
    route install (updates.py — refus no_repo_url / workshop_app /
    remote_app / unmanaged) : git_repo_url présent, ni atelier, ni non
    gérée, ni distante. Le sweep front du centre (updates-center.js)
    applique ce même socle EN PLUS des filtres is_active /
    approval_status — le backend, lui, ne les exige pas (un check de
    l'admin sur une app inactive reste légitime). Les apps hors critère
    gardent le flux GitHub inchangé.
    """
    return bool(app.git_repo_url) \
        and not bool(app.is_workshop) \
        and not bool(app.is_unmanaged) \
        and not bool(getattr(app, "is_remote", False))


def _entry_for_fiche(cached: dict, app: Application) -> bool:
    """L'entrée en cache concerne-t-elle CETTE génération de fiche ?
    Une fiche recréée sur le même slug (réinstallation, réadoption,
    slug recyclé sur une autre app) invalide le check en cache : un
    slug réattribué ne doit jamais hériter du verdict de son
    prédécesseur."""
    return (cached.get("app_id") == app.id
            and cached.get("fiche_created_at") == app.created_at)


# Cache mémoire des checks par app (TTL 900 s, patron tags.py) : le
# sweep du centre paie le git fetch du démon (~1,7 s/app) une fois par
# TTL au lieu d'à chaque page (spec 2026-12-10). La fraîcheur voyage
# par le header ``X-Updates-Cache: hit|miss|refresh`` — le corps reste
# le passthrough strict. ``?refresh=1`` est consommé par le Hub (purge
# + refetch local), JAMAIS forwardé au démon (params ``{"slug": …}``
# inchangés) ; les erreurs moteur (état inconnu, ruling 1) restent
# calculées en direct et ne sont JAMAIS stockées. Entrées scopées par
# génération de fiche (cf. _entry_for_fiche).
_CHECKS_CACHE = TTLCache(900)


@router.get("/{slug}/update-check", response_model=UpdateCheckResponse)
async def check_update(
    slug: str,
    refresh: bool = False,
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    app = await _get_app_or_404(db, slug)

    # Horodatage iso UTC du check, rempli sur TOUTES les réponses : le
    # front juge la péremption d'un check en cache contre le dernier job
    # réussi du sujet (miroir).
    fetched_at = datetime.now(timezone.utc).isoformat()

    # Atelier : pas une candidate MAJ (elle suit la branche du parent via
    # updateWorkshop, pas les versions GitHub) -> reponse immediate, aucun
    # appel GitHub (ni probe).
    if app.is_workshop:
        return UpdateCheckResponse(
            update_available=False,
            repo_configured=False,
            is_workshop=True,
            fetched_at=fetched_at,
        )

    # App gérée : la cible est ce que le moteur applique RÉELLEMENT
    # (VERSION sur origin/main), consulté via le démon hubctl
    # (GET /update/app-status). TOUT échec du passthrough — 404 app non
    # clonée sur l'hôte, 400, démon ancien sans la route, moteur
    # injoignable, jeton atelier absent — reste un état INCONNU assumé :
    # JAMAIS de retombée sur les tags GitHub (ruling 1 — les tags ne
    # disent pas ce qu'origin/main appliquera, et un badge fabriqué d'un
    # check périmé affiche un downgrade). Le flux GitHub reste réservé
    # aux apps NON éligibles moteur (unmanaged/remote/sans git_repo_url).
    if _engine_eligible(app):
        key = slug
        if refresh:
            # Bypass local : purge puis refetch pour CE slug — le param
            # est consommé par le Hub, JAMAIS forwardé au démon.
            _CHECKS_CACHE.invalidate(key)
            header = "refresh"
        else:
            found, cached = _CHECKS_CACHE.get(key)
            if found and _entry_for_fiche(cached, app):
                return JSONResponse(content=cached["payload"],
                                    headers={"X-Updates-Cache": "hit"})
            if found:
                # Génération de fiche différente (slug recyclé) : le
                # verdict d'un autre déploiement est caduque — purge
                # avant refetch.
                _CHECKS_CACHE.invalidate(key)
            header = "miss"

        async def _fetch_engine_check() -> dict:
            # Le flux moteur actuel, inchangé, encapsulé pour le
            # TTLCache (params ``{"slug": slug}`` — le refresh du Hub
            # n'arrive jamais au démon). Lève EngineUnreachable /
            # EngineError / HTTPException : rien n'est stocké, la
            # réponse « état inconnu » est produite en direct.
            engine = _engine_for_request()
            entry = await engine._view("/update/app-status",
                                       params={"slug": slug})
            engine_update = entry.get("update_available")
            # Dépôt CASSÉ côté moteur (« not initialized », « fetch failed:
            # … » — refs locales potentiellement PÉRIMÉES, « origin/main
            # introuvable ») : _component_status rend update_available=False
            # avec error NON NULL. Ce False n'est PAS un verdict — le moteur
            # n'a pas pu lire un état git fiable ; le traiter comme « à jour »
            # inventerait une réponse (ruling 1) sur des refs peut-être
            # obsolètes. État INCONNU assumé. Le cas honnête « deployment »
            # (HEAD détaché sur le gitlink, réponse fiable) a error=None et
            # n'entre jamais ici.
            if entry.get("error"):
                logger.info(f"update-check {slug} : moteur OK mais dépôt en "
                            f"erreur ({entry.get('error')!r}) — état inconnu, "
                            f"jamais un « à jour »")
                payload = UpdateCheckResponse(
                    update_available=None,
                    current_version=await _quick_probe_version(app),
                    latest_version=None,
                    source=None,
                    fetched_at=entry.get("checked_at") or fetched_at,
                    repo_configured=True,
                )
            else:
                payload = UpdateCheckResponse(
                    # Booléen hors contrat (moteur fantaisiste) → None : on ne
                    # déduit jamais un verdict d'un corps inattendu.
                    update_available=(engine_update
                                      if isinstance(engine_update, bool) else None),
                    # VERSION locale du dépôt (plus fiable que la sonde HTTP de
                    # l'app qui tourne — la fiche peut mentir, git non).
                    current_version=entry.get("version"),
                    latest_version=entry.get("version_target"),
                    source="engine",
                    fetched_at=entry.get("checked_at") or fetched_at,
                    repo_configured=True,
                )
            return {"app_id": app.id,
                    "fiche_created_at": app.created_at,
                    "payload": payload.model_dump(mode="json")}

        try:
            stored = await _CHECKS_CACHE.get_or_set(key, _fetch_engine_check)
        except (EngineError, EngineUnreachable, HTTPException) as e:
            logger.info(f"update-check {slug} : moteur indisponible "
                        f"({type(e).__name__}) — état inconnu, pas de "
                        f"retombée tags")
            return UpdateCheckResponse(
                update_available=None,
                current_version=await _quick_probe_version(app),
                latest_version=None,
                source=None,
                fetched_at=fetched_at,
                repo_configured=True,
            )
        return JSONResponse(content=stored["payload"],
                            headers={"X-Updates-Cache": header})

    parsed = parse_github_url(app.git_repo_url)
    if not parsed:
        return UpdateCheckResponse(update_available=False, repo_configured=False,
                                   fetched_at=fetched_at)

    owner, repo = parsed

    # Recuperer la version actuelle via un probe rapide
    current_version = await _quick_probe_version(app)

    release_url: Optional[str] = None
    published_at: Optional[str] = None
    release, _ = await fetch_github_json(
        f"https://api.github.com/repos/{owner}/{repo}/releases/latest", db
    )
    if release:
        latest_version = (release.get("tag_name") or "").lstrip("v") \
            or release.get("name", "").lstrip("v") or None
        source = "release"
        release_url = release.get("html_url")
        published_at = release.get("published_at")
    else:
        # Pas de release GitHub (cas du parc : les repos publient des tags).
        # Retombee sur le dernier tag semver du repo. Un 403 rate-limit ou
        # une erreur reseau ne sont PAS traites comme « repo non configure » :
        # repo_configured reste True, latest_version/source a None.
        data, _ = await fetch_github_json(
            f"https://api.github.com/repos/{owner}/{repo}/tags?per_page=100", db
        )
        tag_names = [t.get("name", "") for t in data] if isinstance(data, list) else []
        latest_version = latest_semver_tag(tag_names)
        source = "tag" if latest_version else None

    update_available = False
    if current_version and latest_version:
        try:
            from packaging.version import parse as vparse
            update_available = vparse(latest_version) > vparse(current_version)
        except Exception:
            update_available = latest_version != current_version

    return UpdateCheckResponse(
        update_available=update_available,
        current_version=current_version,
        latest_version=latest_version,
        release_url=release_url,
        published_at=published_at,
        repo_configured=True,
        source=source,
        fetched_at=fetched_at,
    )


@router.get("/{slug}/changelog", response_model=ChangelogResponse)
async def get_changelog(
    slug: str,
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    app = await _get_app_or_404(db, slug)
    parsed = parse_github_url(app.git_repo_url)
    if not parsed:
        return ChangelogResponse(ok=False, repo_configured=False)

    owner, repo = parsed
    markdown = await fetch_github_raw(
        f"https://raw.githubusercontent.com/{owner}/{repo}/main/CHANGELOG.md", db
    )
    if not markdown:
        markdown = await fetch_github_raw(
            f"https://raw.githubusercontent.com/{owner}/{repo}/master/CHANGELOG.md", db
        )

    return ChangelogResponse(
        ok=markdown is not None,
        markdown=markdown,
        repo_configured=True,
    )


@router.get("/{slug}/releases", response_model=ReleasesResponse)
async def get_releases(
    slug: str,
    per_page: int = Query(default=30, ge=1, le=100),
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    """Liste l'historique des releases GitHub (tag, date, notes)."""
    app = await _get_app_or_404(db, slug)
    parsed = parse_github_url(app.git_repo_url)
    if not parsed:
        return ReleasesResponse(ok=False, repo_configured=False)

    owner, repo = parsed
    data, _ = await fetch_github_json(
        f"https://api.github.com/repos/{owner}/{repo}/releases?per_page={per_page}", db
    )
    if data is None or not isinstance(data, list):
        return ReleasesResponse(ok=False, repo_configured=True)

    releases = [
        ReleaseItem(
            tag=(r.get("tag_name") or "").lstrip("v"),
            name=r.get("name") or r.get("tag_name") or "",
            published_at=r.get("published_at") or r.get("created_at") or "",
            body=r.get("body") or "",
            html_url=r.get("html_url") or "",
        )
        for r in data
    ]
    return ReleasesResponse(ok=True, releases=releases, repo_configured=True)


@router.get("/{slug}/diff", response_model=DiffResponse)
async def get_diff(
    slug: str,
    from_tag: str = Query(..., alias="from", description="Tag de base (ex: v1.21.2)"),
    to_tag: str = Query(..., alias="to", description="Tag cible (ex: v1.21.3)"),
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    """Compare deux tags via GitHub et retourne les fichiers modifies + patches."""
    app = await _get_app_or_404(db, slug)
    parsed = parse_github_url(app.git_repo_url)
    if not parsed:
        return DiffResponse(ok=False, from_tag=from_tag, to_tag=to_tag)

    owner, repo = parsed
    # Normaliser les tags avec un prefix v si absent
    base = from_tag if from_tag.startswith("v") else "v" + from_tag
    head = to_tag if to_tag.startswith("v") else "v" + to_tag

    data, _ = await fetch_github_json(
        f"https://api.github.com/repos/{owner}/{repo}/compare/{base}...{head}", db
    )
    if data is None:
        return DiffResponse(ok=False, from_tag=from_tag, to_tag=to_tag)

    files = [
        FileChange(
            filename=f.get("filename") or "?",
            status=f.get("status") or "modified",
            additions=f.get("additions") or 0,
            deletions=f.get("deletions") or 0,
            patch=f.get("patch"),  # None si diff trop grand (GitHub tronque)
        )
        for f in (data.get("files") or [])[:50]  # plafonner a 50 fichiers
    ]
    return DiffResponse(
        ok=True,
        from_tag=from_tag,
        to_tag=to_tag,
        total_commits=data.get("total_commits") or 0,
        files=files,
        html_url=data.get("html_url"),
    )


# ─── Helpers internes ─────────────────────────────────────────────────

async def _get_app_or_404(db: AsyncSession, slug: str) -> Application:
    result = await db.execute(
        select(Application).where(
            Application.slug == slug,
            Application.is_active == True,
        )
    )
    app = result.scalar_one_or_none()
    if not app:
        raise HTTPException(status_code=404, detail=f"Application '{slug}' non trouvee")
    return app


async def _quick_probe_version(app: Application) -> Optional[str]:
    """Sonde rapide de /api/health pour recuperer la version actuelle."""
    import httpx
    base_url = app.api_url.rstrip("/")
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(5), verify=False) as client:
            for path in HEALTH_PATHS:
                try:
                    resp = await client.get(base_url + path)
                    if 200 <= resp.status_code < 300:
                        body = resp.json()
                        if isinstance(body, dict):
                            return body.get("version")
                except Exception:
                    continue
    except Exception:
        pass
    return None
