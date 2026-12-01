# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Ateliers (workshops) — liste native pour l'admin Hub et l'agent d'administration.

Découverte par marqueurs : tout dossier de apps_host_path contenant un
.workshop.env (contrat hubctl v0.6.1, cf. workshop_service.WS_ENV_KEYS) est un
atelier. L'état des conteneurs (projet compose = ws_slug, suffixe -ws) est lu
via le client Docker socket :ro de docker_scanner — Docker injoignable ⇒
containers_state="inconnu", la route ne lève jamais 500.

Shape de sortie (contrat, consommé par l'agent d'administration et l'UI admin) :
    {"ateliers": [{"app", "ws_slug", "api_port", "frontend_port",
                   "containers_state", "missing_deps"}, ...],
     "ghosts":   [{"slug", "name", "created_at"}, ...],
     "orphans":  [{"project", "containers", "running"}, ...],
     "groups":   [{"root", "mounted", "reused", "edges", "ghost_root"}, ...],
     "warnings": ["<messages>"]}

containers_state ∈ {"running", "partiel", "stopped", "absent", "inconnu"}.
ghosts : fiches Hub is_workshop=True dont le slug n'a plus de marqueur disque
(ex. unlink en échec sur fs read-only) — purgeables via POST /reconcile.
orphans : projets compose -ws actifs sans marqueur disque. Les clés ghosts/
orphans sont des listes vides en cas d'indisponibilité DB/Docker : la route
ne lève jamais 500. La clé "ateliers" reste inchangée (rétro-compat), hors
"missing_deps" (additif : slugs des deps déclarées sans atelier actif).
Groupes atelier groupés (bulle ws) : manifeste APPS/.workshop-groups.json
ÉCRIT PAR hubctl — le Hub ne fait que le LIRE (lecture seule stricte, jamais
d'écriture du manifeste ni des .workshop.env/depends.yaml). Manifeste absent
→ groups=[] sans warning (cas nominal) ; corrompu → groups=[] + warnings,
la route reste en 200 (états dégradés = valeurs par défaut, jamais 500).
"""
import json
import logging
from pathlib import Path
from typing import Optional

import httpx
import yaml
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import get_current_admin
from app.config import get_settings
from app.database import get_db
from app.docker_scanner import docker_scanner
from app.models import User

logger = logging.getLogger("hub.atelier")

router = APIRouter(prefix="/api/admin/atelier", tags=["atelier"])

COMPOSE_PROJECT_LABEL = "com.docker.compose.project"
WS_GROUPS_MANIFEST = ".workshop-groups.json"


def _read_env_file(path: Path) -> dict[str, str]:
    """Parse KEY=VALUE (lignes vides/commentaires ignorés) — même sémantique
    que workshop_service._read_env_file (contrat .workshop.env)."""
    result: dict[str, str] = {}
    if not path.exists():
        return result
    try:
        lines = path.read_text().splitlines()
    except OSError:
        return result
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        result[key.strip()] = value.strip()
    return result


def _int_or_none(value: Optional[str]) -> Optional[int]:
    try:
        return int(value) if value else None
    except (TypeError, ValueError):
        return None


def _containers_state(docker_client, ws_slug: str) -> str:
    """État des conteneurs du projet compose ws_slug — ne lève jamais."""
    if docker_client is None:
        return "inconnu"
    try:
        containers = docker_client.containers.list(all=True)
        matching = [c for c in containers
                    if (c.labels or {}).get(COMPOSE_PROJECT_LABEL) == ws_slug]
    except Exception as e:  # socket down, permission, … → jamais 500
        logger.warning(f"état conteneurs atelier « {ws_slug} » indisponible : {e}")
        return "inconnu"
    if not matching:
        return "absent"
    running = sum(1 for c in matching if c.status == "running")
    if running == len(matching):
        return "running"
    if running == 0:
        return "stopped"
    return "partiel"


def scan_workshops(apps_path: Path, docker_client) -> list[dict]:
    """Liste les ateliers détectés par marqueurs .workshop.env sous apps_path.

    app = nom du dossier porteur du marqueur ; ws_slug = APP_SLUG du marqueur
    (repli <app>-ws, parité workshop_service) ; ports entiers lus depuis le
    marqueur (None si absents/non numériques). Trié par app pour un contrat
    stable. Ne lève jamais.
    """
    ateliers: list[dict] = []
    try:
        candidates = sorted(
            p for p in apps_path.iterdir()
            if p.is_dir() and not p.name.startswith(".")
            and (p / ".workshop.env").exists())
    except OSError as e:
        logger.warning(f"scan ateliers impossible dans {apps_path} : {e}")
        return ateliers
    for app_dir in candidates:
        env = _read_env_file(app_dir / ".workshop.env")
        app = app_dir.name
        ws_slug = env.get("APP_SLUG") or f"{app}-ws"
        ateliers.append({
            "app": app,
            "ws_slug": ws_slug,
            "api_port": _int_or_none(env.get("API_PORT")),
            "frontend_port": _int_or_none(env.get("FRONTEND_PORT")),
            "containers_state": _containers_state(docker_client, ws_slug),
        })
    return ateliers


async def _scan_ghosts(known_ws_slugs: set[str]) -> list[dict]:
    """Fiches Hub is_workshop=True sans marqueur .workshop.env disque.

    Fantôme = ligne Application {slug}-ws survivant à la suppression de
    l'atelier (ex. unlink en échec sur fs read-only) : ses URLs pointent sur
    des ports possiblement réattribués → purgeable via POST /reconcile.
    Tolérant aux pannes DB : DB injoignable ⇒ [] + warning (la liste des
    ateliers doit rester consultable pour diagnostiquer, jamais 500)."""
    from sqlalchemy import select

    from app.database import async_session_maker
    from app.models import Application

    ghosts: list[dict] = []
    try:
        async with async_session_maker() as db:
            result = await db.execute(
                select(Application)
                .where(Application.is_workshop.is_(True))
                .order_by(Application.slug))
            for app in result.scalars().all():
                if app.slug in known_ws_slugs:
                    continue  # marqueur disque présent → atelier vivant
                ghosts.append({
                    "slug": app.slug,
                    "name": app.name,
                    "created_at": (app.created_at.isoformat()
                                   if app.created_at else None),
                })
    except Exception as e:
        logger.warning(f"scan ateliers fantômes indisponible (DB) : {e}")
        return []
    return ghosts


def _scan_orphans(docker_client, known_ws_slugs: set[str]) -> list[dict]:
    """Projets compose -ws actifs sans marqueur disque (conteneurs orphelins).

    Réutilise le client Docker de _containers_state (socket :ro) : Docker
    injoignable ⇒ [] — la route ne lève jamais 500. Trié par projet pour un
    contrat stable ; noms de conteneurs best-effort (getattr)."""
    if docker_client is None:
        return []
    try:
        containers = docker_client.containers.list(all=True)
    except Exception as e:
        logger.warning(f"scan ateliers orphelins indisponible : {e}")
        return []
    projects: dict[str, list] = {}
    for c in containers:
        project = (c.labels or {}).get(COMPOSE_PROJECT_LABEL)
        if not project or not project.endswith("-ws"):
            continue  # hors périmètre atelier (projets prod, hub, …)
        if project in known_ws_slugs:
            continue  # marqueur disque présent → atelier vivant
        projects.setdefault(project, []).append(c)
    return [{
        "project": project,
        "containers": [getattr(c, "name", "") or "?" for c in cs],
        "running": sum(1 for c in cs if c.status == "running"),
    } for project, cs in sorted(projects.items())]


def _str_list(value) -> list[str]:
    """Coerce un champ du manifeste en liste de chaînes (hors str ignorés)."""
    if not isinstance(value, list):
        return []
    return [v for v in value if isinstance(v, str)]


def _edge_list(value) -> list[list[str]]:
    """Coerce le champ edges du manifeste en liste de paires [str, str]
    (entrées malformées ignorées — état dégradé, jamais d'erreur)."""
    if not isinstance(value, list):
        return []
    edges: list[list[str]] = []
    for edge in value:
        if (isinstance(edge, (list, tuple)) and len(edge) == 2
                and all(isinstance(v, str) for v in edge)):
            edges.append([edge[0], edge[1]])
    return edges


def _read_ws_groups(apps_path: Path) -> tuple[list[dict], str | None]:
    """Lit le manifeste des groupes atelier (APPS/.workshop-groups.json,
    écrit par hubctl) — LECTURE SEULE : le Hub ne l'écrit jamais.

    Retourne (groups, warning) : fichier absent → ([], None), cas nominal
    d'un parc sans groupe ; JSON illisible ou shape inattendue → ([],
    warning) : la vue reste consultable, la route ne lève jamais 500.
    Chaque groupe expose ghost_root=True ⇔ son dossier racine n'a plus de
    .workshop.env (fermé par la voie UI) — le groupe survit au manifeste
    pour diagnostic. Trié par root pour un contrat stable.
    """
    manifest = apps_path / WS_GROUPS_MANIFEST
    try:
        if not manifest.exists():
            return [], None
        raw = json.loads(manifest.read_text())
    except (OSError, UnicodeDecodeError, ValueError) as e:
        logger.warning(f"manifeste ateliers groupés illisible ({manifest}) "
                       f": {e}")
        return [], (f"manifeste des groupes atelier illisible "
                    f"({WS_GROUPS_MANIFEST}) : {e}")
    entries = raw.get("groups") if isinstance(raw, dict) else None
    if not isinstance(entries, list):
        logger.warning("manifeste ateliers groupés invalide : clé "
                       f"« groups » absente ou non liste ({manifest})")
        return [], (f"manifeste des groupes atelier invalide : clé "
                    f"« groups » absente ou non liste ({WS_GROUPS_MANIFEST})")
    groups: list[dict] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue  # entrée malformée → ignorée (état dégradé)
        root = entry.get("root")
        if not isinstance(root, str) or not root:
            continue
        groups.append({
            "root": root,
            "mounted": _str_list(entry.get("mounted")),
            "reused": _str_list(entry.get("reused")),
            "edges": _edge_list(entry.get("edges")),
            "ghost_root": not (apps_path / root / ".workshop.env").exists(),
        })
    return sorted(groups, key=lambda g: g["root"]), None


def _dep_slugs(app_dir: Path) -> list[str]:
    """Slugs déclarés dans le depends.yaml de l'app (racine, puis backend/
    — premier fichier existant, parité hub_client._find_depends_file).

    [] si absent ou illisible (corrompu ⇒ warning, jamais d'erreur) : une
    app sans depends.yaml déclarée n'a simplement aucune dépendance.
    """
    for candidate in (app_dir / "depends.yaml",
                      app_dir / "backend" / "depends.yaml"):
        if not candidate.is_file():
            continue
        try:
            data = yaml.safe_load(candidate.read_text()) or {}
        except Exception as e:
            logger.warning(f"depends.yaml illisible ({candidate}) : {e}")
            return []
        entries = data.get("depends_on") if isinstance(data, dict) else None
        if not isinstance(entries, list):
            return []
        return [e["slug"] for e in entries
                if isinstance(e, dict) and isinstance(e.get("slug"), str)
                and e["slug"]]
    return []


def _missing_deps_for(apps_path: Path, folder: str,
                      ws_base_slugs: set[str]) -> list[str]:
    """Slugs des deps déclarées (depends.yaml racine/backend de
    APPS/<folder>) absents de ws_base_slugs — trié, dédoublonné.

    Un atelier groupé (bulle) n'est complet que si chaque app dont il
    dépend a AUSSI un atelier actif : un slug sans atelier actif est
    « manquant » (l'app restée en prod n'est pas joignable depuis la
    bulle). Lecture seule ; trié pour un contrat stable.
    """
    declared = _dep_slugs(apps_path / folder)
    return sorted({slug for slug in declared if slug not in ws_base_slugs})


@router.get("")
async def list_ateliers(_: User = Depends(get_current_admin)):
    """Liste native des ateliers (marqueurs .workshop.env + état conteneurs),
    enrichie du diagnostic incohérences : ghosts (fiches DB is_workshop=True
    sans marqueur), orphans (projets compose -ws sans marqueur), groupes
    atelier groupés (manifeste hubctl, lu en lecture seule) et missing_deps
    (slugs des deps déclarées sans atelier actif — hors bulle).

    Read-only : lecture du disque apps_host_path, du socket Docker :ro et de
    la table applications ; Docker ou DB indisponible ⇒ état "inconnu"/liste
    vide, jamais d'erreur 500. Les clés "ateliers"/"ghosts"/"orphans" sont
    inchangées (rétro-compat agent d'administration / UI admin), hors
    "missing_deps" ajouté à chaque atelier (additif).
    """
    docker_client = None
    try:
        if docker_scanner.is_available:
            docker_client = docker_scanner.client
    except Exception as e:
        logger.warning(f"client Docker indisponible : {e}")
        docker_client = None
    apps_path = Path(get_settings().apps_host_path)
    ateliers = scan_workshops(apps_path, docker_client)
    known_ws_slugs = {a["ws_slug"] for a in ateliers}
    # Slugs « base » (prod) des apps ayant un atelier actif : APP_SLUG du
    # .env de l'app, repli nom de dossier (parité workshop_service._app_dir).
    ws_base_slugs = {
        _read_env_file(apps_path / a["app"] / ".env").get("APP_SLUG")
        or a["app"] for a in ateliers}
    groups, warning = _read_ws_groups(apps_path)
    warnings = [warning] if warning else []
    for atelier in ateliers:
        atelier["missing_deps"] = _missing_deps_for(apps_path, atelier["app"],
                                                    ws_base_slugs)
    return {
        "ateliers": ateliers,
        "ghosts": await _scan_ghosts(known_ws_slugs),
        "orphans": _scan_orphans(docker_client, known_ws_slugs),
        "groups": groups,
        "warnings": warnings,
    }


@router.post("/reconcile")
async def reconcile_ateliers(
    request: Request,
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    """Purge les fiches atelier fantômes (is_workshop=True sans marqueur).

    Body JSON optionnel {"slugs": [...]} : cible explicite ; absent/vide ⇒
    tous les ghosts courants. Un slug redevenu porteur d'un marqueur est
    skip (l'atelier existe encore — jamais purgé à tort). La purge passe
    toujours par _delete_workshop_app_row : garde is_workshop=True, une
    fiche prod n'est JAMAIS visée. Réponse :
    {"purged": [...], "skipped": [{"slug", "reason"}], "errors": [{"slug", "error"}]}
    """
    try:
        body = await request.json()
    except ValueError:
        body = {}
    slugs = body.get("slugs") if isinstance(body, dict) else None

    apps_path = Path(get_settings().apps_host_path)
    known_ws_slugs = {a["ws_slug"] for a in scan_workshops(apps_path, None)}
    if slugs:
        targets = [str(s) for s in slugs]
    else:
        targets = [g["slug"] for g in await _scan_ghosts(known_ws_slugs)]

    from app.workshop_service import _delete_workshop_app_row

    purged: list[str] = []
    skipped: list[dict] = []
    errors: list[dict] = []
    for slug in targets:
        if slug in known_ws_slugs:
            skipped.append({"slug": slug,
                            "reason": "marqueur .workshop.env présent"})
            continue
        try:
            if await _delete_workshop_app_row(slug):
                purged.append(slug)
            else:
                skipped.append({"slug": slug,
                                "reason": "aucune fiche is_workshop=True"})
        except Exception as e:
            logger.warning(f"purge fiche atelier « {slug} » échouée : {e}")
            errors.append({"slug": slug, "error": str(e)})

    # Audit Hub standard (action destructive, comme les routes admin).
    try:
        from app.routes.audit import log_action
        await log_action(
            db, current_admin.id, "ATELIER_RECONCILE", target="atelier",
            details=f"purge fantômes ateliers (purged={len(purged)}, "
                    f"skipped={len(skipped)}, errors={len(errors)})",
            request=request)
        await db.commit()
    except Exception as e:
        logger.warning(f"audit reconcile impossible : {e}")

    return {"purged": purged, "skipped": skipped, "errors": errors}


def _read_atelier_token(token_file: str) -> str:
    """Lit le token partagé du service atelier hôte (fichier monté :ro).

    Fichier absent/illisible ⇒ chaîne vide : la route close-all répond
    alors 503 dédié (token à resynchroniser, pas un 401 du service).
    """
    try:
        return Path(token_file).read_text().strip()
    except OSError as e:
        logger.warning(f"lecture du token atelier impossible "
                       f"({token_file}) : {e}")
        return ""


@router.post("/close-all")
async def close_all_ateliers(
    request: Request,
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    """Ferme TOUS les ateliers — proxy vers le service hôte `hubctl atelier
    serve` (127.0.0.1:8777, cf. settings.atelier_service_url).

    Passthrough strict de la réponse du service (200 « tout fermé » ou 207
    « échec partiel » — la shape est décidée par hubctl, on ne la déduit pas).
    Service injoignable (ConnectError/timeout) ⇒ 503 verbalisable : un
    `down -v` peut être long, le timeout est réglé par
    settings.atelier_close_timeout (600 s par défaut).
    """
    settings = get_settings()
    base_url = settings.atelier_service_url.rstrip("/")
    headers = {}
    token = _read_atelier_token(settings.atelier_service_token_file)
    if not token:
        raise HTTPException(
            status_code=503,
            detail=("Token atelier absent/illisible côté Hub "
                    "(secrets/atelier_token) — resynchronisez-le depuis "
                    "~/.config/hubctl/atelier_token"))
    headers["X-Atelier-Token"] = token
    try:
        async with httpx.AsyncClient(
                timeout=settings.atelier_close_timeout) as http:
            resp = await http.post(f"{base_url}/atelier/close-all",
                                   headers=headers)
    except httpx.TimeoutException as e:
        logger.warning(f"fermeture ateliers toujours en cours côté hôte : {e}")
        raise HTTPException(
            status_code=503,
            detail=("Fermeture toujours en cours côté hôte — consultez "
                    "journalctl -u hubctl-atelier avant de relancer"))
    except httpx.ConnectError as e:
        logger.warning(f"service atelier hôte injoignable : {e}")
        raise HTTPException(
            status_code=503,
            detail=("Service atelier hôte injoignable — "
                    "hubctl atelier serve est-il actif ?"))
    except httpx.HTTPError as e:
        logger.warning(f"erreur HTTP vers le service atelier hôte : {e}")
        raise HTTPException(
            status_code=502,
            detail="Erreur de communication avec le service atelier hôte.")
    try:
        payload = resp.json()
    except ValueError:
        logger.warning(f"réponse non JSON du service atelier "
                       f"(HTTP {resp.status_code})")
        raise HTTPException(
            status_code=502,
            detail="Réponse invalide du service atelier hôte.")

    # Audit Hub standard (action destructive, comme les routes admin).
    try:
        closed = failed = None
        if isinstance(payload, dict):
            closed = len(payload.get("closed") or [])
            failed = len(payload.get("failed") or [])
        from app.routes.audit import log_action
        await log_action(
            db, current_admin.id, "ATELIER_CLOSE_ALL", target="atelier",
            details=f"fermeture ateliers via service hôte "
                    f"(closed={closed}, failed={failed})",
            request=request,
            response_status=resp.status_code)
        await db.commit()
    except Exception as e:
        logger.warning(f"audit close-all impossible : {e}")

    # Passthrough code + corps (bytes) — y compris 207 et codes d'erreur.
    return Response(content=resp.content, status_code=resp.status_code,
                    media_type=resp.headers.get(
                        "content-type", "application/json"))
