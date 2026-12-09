# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Identité d'une app du parc, résolue côté Hub (livraison 3, tâche 5, spéc §16).

Le dossier d'une app diverge souvent de son slug (le ``.env`` déclare
``APP_SLUG``, le dossier porte un autre nom) et son projet compose ne se
déduit ni de l'un ni de l'autre : c'est celui sous lequel tournent ses
conteneurs. Le moteur de mise à jour ne devine jamais : l'identité — dossier
réel, projet compose, origine — est résolue par le Hub au moment de la
soumission, enregistrée sur la fiche (``record_identity``) et voyage dans la
requête du job (``identity_request``).

Lecture seule stricte : rien n'est écrit, ni sur le disque du parc ni dans le
dépôt. Un refus n'est jamais un accident : une identité non résoluble lève
``IdentityError`` (une raison close, une conduite à tenir), et les accès au
disque, à git et à Docker ne lèvent jamais. Disque, git et Docker sont
interrogés hors de la boucle d'événements (``asyncio.to_thread``) — c'est ce
qui fait de ``resolve_app_identity`` une coroutine.

Module autonome : la stdlib et les modules du parc listés au plan ; jamais
un module applicatif transverse ni des routes.
"""
import asyncio
import logging
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import func, not_, select

from app.config import get_settings
from app.docker_scanner import docker_scanner
from app.github_client import normalize_github_url
from app.models import Application, ApprovalStatus
from app.workshop_service import _app_dir, _read_env_file

logger = logging.getLogger("hub.update_identity")

# Fiches lues dans le dossier d'une app (mêmes noms que le moteur).
ENV_FILE = ".env"
APP_SLUG_KEY = "APP_SLUG"
COMPOSE_FILE = "docker-compose.yml"
WORKSHOP_MARKER = ".workshop.env"

# Labels que Docker Compose pose sur ses conteneurs.
_LABEL_PROJECT = "com.docker.compose.project"
_LABEL_WORKING_DIR = "com.docker.compose.project.working_dir"

COMPOSE_PROJECT_MAX = 100          # largeur de Application.compose_project
HOST_PATH_MAX = 512                # largeur de Application.host_path
_GIT_TIMEOUT_S = 20

# Les cinq clés de l'identité embarquée dans la requête d'un job d'app —
# celles de engine_identity.REQUEST_KEYS, dans son ordre.
REQUEST_KEYS = ("folder", "compose_project", "remote_url", "app_slug", "path")

# ── Refus ──

REASON_NOT_FOUND = "not_found"
REASON_DUPLICATE_SLUG = "duplicate_slug"
REASON_SLUG_MISMATCH = "slug_mismatch"
REASON_NO_REMOTE = "no_remote"
REASON_WORKSHOP_ACTIVE = "workshop_active"

REASONS = (
    REASON_NOT_FOUND,
    REASON_DUPLICATE_SLUG,
    REASON_SLUG_MISMATCH,
    REASON_NO_REMOTE,
    REASON_WORKSHOP_ACTIVE,
)

# Conduites à tenir, montrées telles quelles à l'admin (la route de soumission
# en fait le message de son refus).
REMEDIES = {
    REASON_NOT_FOUND: (
        "vérifiez la valeur APP_SLUG du fichier .env de l'app "
        "(APPS/<dossier>/.env), ou lancez « hubctl update apps-scan » sur "
        "l'hôte pour lister les apps reconnues"),
    REASON_DUPLICATE_SLUG: (
        "deux apps ne peuvent pas partager un slug : corrigez APP_SLUG de "
        "l'un des dossiers concernés"),
    REASON_SLUG_MISMATCH: (
        "le dossier APPS/<slug> est celui d'une autre app : lancez la mise à "
        "jour avec la valeur APP_SLUG déclarée dans son .env"),
    REASON_NO_REMOTE: (
        "l'app doit être un clone git de son dépôt, avec un remote origin, "
        "pour être mise à jour : déployez-la depuis son dépôt, ou ajoutez le "
        "remote origin dans son dossier"),
    REASON_WORKSHOP_ACTIVE: (
        "terminez ou supprimez l'atelier de cette app avant de la mettre à "
        "jour"),
}


class IdentityError(Exception):
    """Identité non résoluble : un refus, jamais un accident.

    ``reason`` est l'une de ``REASONS`` (la route en fait sa ``reason_key``),
    ``remedy`` la conduite à tenir, ``detail`` le constat — pour les journaux.
    """

    def __init__(self, reason: str, remedy: str, detail: str = "") -> None:
        super().__init__(f"{reason} : {detail}" if detail else reason)
        self.reason = reason
        self.remedy = remedy
        self.detail = detail


def _refusal(reason: str, detail: str) -> IdentityError:
    return IdentityError(reason, REMEDIES[reason], detail)


@dataclass(frozen=True)
class HubAppIdentity:
    """Identité résolue d'une app, telle que le Hub la voit.

    ``slug`` : celui de la fiche ; ``folder`` : nom réel du dossier sous
    ``APPS/`` ; ``path`` : chemin de ce dossier (monté au même chemin que sur
    l'hôte) ; ``compose_project`` : projet sous lequel tournent ses
    conteneurs ; ``remote_url`` : origine normée en HTTPS ; ``remote_scheme``:
    schéma de l'origine brute (``https``, ``ssh`` ; ``none`` pour toute autre
    forme).
    """

    slug: str
    folder: str
    path: str
    compose_project: str
    remote_url: str
    remote_scheme: str


def identity_request(ident: HubAppIdentity) -> dict:
    """Identité embarquée dans la requête d'un job d'app : les cinq clés de
    ``REQUEST_KEYS``, toutes chaînes — sérialisables en JSON telles quelles."""
    return {
        "folder": ident.folder,
        "compose_project": ident.compose_project,
        "remote_url": ident.remote_url,
        "app_slug": ident.slug,
        "path": ident.path,
    }


# ── Lectures du disque ──


def _is_dir(path: Path) -> bool:
    try:
        return path.is_dir()
    except OSError:
        return False


def _is_present(path: Path) -> bool:
    try:
        return path.exists()
    except OSError:
        return False


def _is_simple_name(value: str) -> bool:
    """Vrai pour un simple nom de dossier — jamais un chemin : l'identité ne
    sort pas de ``APPS/``."""
    return (bool(value) and value not in (".", "..")
            and Path(value).name == value)


def _declared_slug(folder: Path) -> str | None:
    """``APP_SLUG`` déclaré par le ``.env`` du dossier ; ``None`` si le
    fichier ou la clé manque, ou si le fichier est illisible."""
    try:
        return _read_env_file(folder / ENV_FILE).get(APP_SLUG_KEY)
    except (OSError, UnicodeDecodeError):
        return None


def _declaring_folders(root: Path, slug: str) -> list[str]:
    """Noms triés des dossiers visibles de ``root`` dont le ``.env`` déclare
    ``APP_SLUG=<slug>`` — ceux que parcourt ``_app_dir``, mêmes règles (les
    dossiers en pointillés ne sont pas des apps). Un ``.env`` illisible ne
    déclare rien et n'interrompt pas le scan."""
    try:
        children = sorted(root.iterdir())
    except OSError:
        return []
    found: list[str] = []
    for child in children:
        try:
            is_app_folder = child.is_dir() and not child.name.startswith(".")
        except OSError:
            continue
        if is_app_folder and _declared_slug(child) == slug:
            found.append(child.name)
    return found


def _resolve_app_dir(slug: str) -> Path:
    """Dossier réel de l'app ``slug`` sous ``APPS/`` — l'heuristique de
    ``workshop_service._app_dir``, sans ses angles morts. Bloquant (disque).

    Ordre : un seul dossier déclare le slug → c'est lui ; plusieurs →
    ``duplicate_slug``, aucun n'est choisi (``_app_dir`` prendrait le dossier
    ``<slug>`` sans voir le doublon) ; aucun → repli sur ``APPS/<slug>``, qui
    doit exister (``not_found``) et ne pas déclarer un autre slug
    (``slug_mismatch``). Un marqueur d'atelier dans le dossier résolu refuse
    (``workshop_active``) : l'atelier partage l'arbre de travail de la prod.
    """
    root = Path(get_settings().apps_host_path)
    if not _is_simple_name(slug):
        raise _refusal(REASON_NOT_FOUND, f"« {slug} » n'est pas un slug d'app")
    declaring = _declaring_folders(root, slug)
    if len(declaring) > 1:
        raise _refusal(
            REASON_DUPLICATE_SLUG,
            f"{len(declaring)} dossiers de APPS/ déclarent "
            f"APP_SLUG={slug} : {', '.join(declaring)}")
    try:
        app_dir = _app_dir(slug)
    except (OSError, UnicodeDecodeError):
        # Un .env illisible arrête le scan de _app_dir : le repli le remplace.
        app_dir = root / slug
    if declaring and app_dir.name != declaring[0]:
        app_dir = root / declaring[0]
    if not _is_dir(app_dir):
        raise _refusal(
            REASON_NOT_FOUND,
            f"aucun dossier de APPS/ ne déclare APP_SLUG={slug} et "
            f"APPS/{slug} est absent")
    if not declaring:
        declared = _declared_slug(app_dir)
        if declared:
            raise _refusal(
                REASON_SLUG_MISMATCH,
                f"le .env de APPS/{slug} déclare APP_SLUG={declared}")
    if _is_present(app_dir / WORKSHOP_MARKER):
        raise _refusal(
            REASON_WORKSHOP_ACTIVE,
            f"marqueur {WORKSHOP_MARKER} présent dans APPS/{app_dir.name}")
    return app_dir


def _same_dir(left: Path, right: Path) -> bool:
    """Vrai si deux chemins désignent le même dossier, liens symboliques
    compris — le label ``working_dir`` est le chemin vu par Docker ; repli sur
    la forme normalisée si la résolution échoue."""
    try:
        return left.resolve() == right.resolve()
    except (OSError, RuntimeError):
        return os.path.normpath(left) == os.path.normpath(right)


def _compose_scalar(text: str) -> str | None:
    """Valeur d'un scalaire YAML écrit sur une ligne : guillemets englobants
    et commentaire retirés ; ``None`` si vide ou incohérente (guillemet non
    refermé, autre chose qu'un commentaire après la valeur)."""
    text = text.strip()
    if not text:
        return None
    if text[0] in "\"'":
        end = text.find(text[0], 1)
        if end < 0:
            return None
        tail = text[end + 1:].lstrip()
        if tail and not tail.startswith("#"):
            return None
        text = text[1:end]
    else:
        text = text.split(" #", 1)[0]
    return text.strip() or None


# Ligne `name:` à la racine d'un document compose : pas d'indentation, et une
# vraie clé (un blanc après « name: ») — pas `name:mon-projet`.
_NAME_KEY_RE = re.compile(r"^(?P<key>name:)(?:[ \t].*)?$")
_PROJECT_NAME_RE = re.compile(r"[A-Za-z0-9_.-]+")


def _declared_compose_name(app_dir: Path) -> str | None:
    """Champ ``name:`` à la racine du ``docker-compose.yml`` — lecture simple,
    sans YAML ; ``None`` si le fichier ou le champ manque, ou si la valeur
    n'est pas un nom de projet lu en entier (interpolation `${…}`, blancs,
    plus large que la colonne qui le recevra)."""
    try:
        text = (app_dir / COMPOSE_FILE).read_text(
            encoding="utf-8", errors="replace")
    except OSError:
        return None
    for line in text.splitlines():
        match = _NAME_KEY_RE.match(line)     # ancré en colonne 0 : la racine
        if match is None:
            continue
        value = _compose_scalar(line[match.end("key"):])
        if (value and len(value) <= COMPOSE_PROJECT_MAX
                and _PROJECT_NAME_RE.fullmatch(value)):
            return value
        return None     # première clé `name:` : il n'y en a pas d'autre
    return None


# ── Projet compose ──


def _running_containers() -> list:
    """Conteneurs vivants vus par ``docker_scanner`` ; ``[]`` si Docker est
    indisponible ou ne répond pas. Bloquant : la propriété ``is_available``
    se connecte et ping le démon."""
    if not docker_scanner.is_available:
        return []
    client = docker_scanner.client
    if client is None:
        return []
    try:
        return client.containers.list(all=False)
    except Exception as exc:
        logger.warning(f"conteneurs vivants illisibles ({exc})")
        return []


def _live_projects(app_dir: Path, slug: str) -> list[str]:
    """Projets compose DISTINCTS des conteneurs vivants lancés depuis
    ``app_dir``, dans l'ordre de Docker — hors projet d'atelier ``<slug>-ws``.

    L'atelier d'une app est lancé depuis le MÊME dossier que la prod (même
    label ``working_dir``), sous ``<slug>-ws`` : le prendre pour elle, c'est
    mettre à jour les conteneurs de l'atelier en croyant toucher la prod.
    Exception (fix mineurs 09/12) : le dossier résolu S'APPELLE lui-même
    ``<slug>-ws`` — une prod littéralement nommée ainsi (sans marqueur, sinon
    la résolution aurait refusé) — et son projet n'est PAS écarté : c'est lui
    le projet de prod vivant.
    """
    workshop_project = f"{slug}-ws"
    projects: list[str] = []
    for container in _running_containers():
        labels = getattr(container, "labels", None) or {}
        working_dir = labels.get(_LABEL_WORKING_DIR)
        project = (labels.get(_LABEL_PROJECT) or "").strip()
        if not working_dir or not project:
            continue
        if len(project) > COMPOSE_PROJECT_MAX:
            continue
        if project == workshop_project and app_dir.name != workshop_project:
            continue
        if _same_dir(Path(working_dir), app_dir) and project not in projects:
            projects.append(project)
    return projects


def _pick_compose_project(app_dir: Path, slug: str) -> str:
    """Projet compose de l'app : celui du conteneur vivant lancé depuis son
    dossier ; sinon le ``name:`` du compose ; sinon le dossier en
    minuscules. Bloquant (Docker, disque).

    Le repli (dossier en minuscules) est borné à la largeur de la colonne
    ``compose_project`` (VARCHAR 100, fix mineurs 09/12) : un dossier plus
    long est tronqué ET signalé — jamais un ``DataError`` à l'écriture qui
    ferait perdre la résolution entière."""
    live = _live_projects(app_dir, slug)
    if len(live) == 1:
        return live[0]
    if len(live) > 1:
        logger.warning(
            f"{len(live)} projets compose vivants lancés depuis {app_dir} "
            f"({', '.join(live)}) : aucun choisi — repli sur le fichier "
            "compose, puis le dossier")
    fallback = _declared_compose_name(app_dir) or app_dir.name.lower()
    if len(fallback) > COMPOSE_PROJECT_MAX:
        logger.warning(
            f"projet compose « {fallback} » plus large que la colonne "
            f"({COMPOSE_PROJECT_MAX}) : tronqué")
        fallback = fallback[:COMPOSE_PROJECT_MAX]
    return fallback


# ── Origine git ──


def _git_origin(app_dir: Path) -> str | None:
    """URL brute du remote ``origin`` du dossier, telle que git la rend.
    ``None`` sans dépôt ni remote, git absent, muet ou en échec — jamais
    d'exception : l'absence n'est pas une panne. Bloquant ; lecture seule
    (aucune écriture, même dans ``.git``)."""
    cmd = ("git", "-c", "safe.directory=*", "-C", str(app_dir),
           "remote", "get-url", "origin")
    try:
        proc = subprocess.run(cmd, capture_output=True,
                              timeout=_GIT_TIMEOUT_S, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.warning(f"origine de {app_dir} illisible "
                       f"({type(exc).__name__})")
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout.decode("utf-8", errors="replace").strip() or None


_SCP_LIKE_RE = re.compile(r"^[^@/]+@[^:/]+:.+$")


def _remote_scheme(origin: str) -> str:
    """Schéma de l'origine brute : ``https``, ``ssh`` (forme scp-like
    ``user@hôte:chemin`` ou ``ssh://``), ``none`` pour toute autre forme
    (chemin local, ``http://``, ``git://``…)."""
    lowered = origin.lower()
    if lowered.startswith("https://"):
        return "https"
    if lowered.startswith("ssh://") or _SCP_LIKE_RE.match(origin):
        return "ssh"
    return "none"


# ── Résolution et enregistrement ──


async def resolve_app_identity(slug: str) -> HubAppIdentity:
    """Résout l'identité de l'app ``slug`` — en lecture seule.

    Dossier par l'heuristique de ``workshop_service._app_dir`` (cf.
    ``_resolve_app_dir``) ; projet compose = label ``com.docker.compose.
    project`` du conteneur vivant lancé depuis ce dossier, sinon ``name:`` du
    ``docker-compose.yml``, sinon le dossier en minuscules ; origine = remote
    ``origin`` du clone, normée en HTTPS.

    Lève ``IdentityError`` (``not_found``, ``duplicate_slug``,
    ``slug_mismatch``, ``workshop_active``, ``no_remote``) et rien d'autre.
    Coroutine : disque, git et Docker sont interrogés hors de la boucle.
    """
    app_dir = await asyncio.to_thread(_resolve_app_dir, slug)
    origin = await asyncio.to_thread(_git_origin, app_dir)
    if origin is None:
        raise _refusal(
            REASON_NO_REMOTE,
            f"ni dépôt git ni remote origin dans APPS/{app_dir.name}")
    compose_project = await asyncio.to_thread(_pick_compose_project, app_dir,
                                              slug)
    # Borné à la largeur de la colonne host_path (VARCHAR 512, fix mineurs
    # 09/12) : un chemin plus long est tronqué ET signalé — jamais un
    # ``DataError`` à l'écriture qui ferait perdre la résolution entière.
    path = str(app_dir)
    if len(path) > HOST_PATH_MAX:
        logger.warning(
            f"chemin d'app de {len(path)} caractères, plus large que la "
            f"colonne host_path ({HOST_PATH_MAX}) : tronqué")
        path = path[:HOST_PATH_MAX]
    return HubAppIdentity(
        slug=slug,
        folder=app_dir.name,
        path=path,
        compose_project=compose_project,
        remote_url=normalize_github_url(origin),
        remote_scheme=_remote_scheme(origin),
    )


async def record_identity(db, app: Application, ident: HubAppIdentity) -> None:
    """Écrit l'identité sur la fiche : ``host_path``, ``compose_project``,
    ``remote_scheme``. La transaction appartient à l'appelant — ni add, ni
    flush, ni commit ici."""
    app.host_path = ident.path
    app.compose_project = ident.compose_project
    app.remote_scheme = ident.remote_scheme


async def adoption_scan(db) -> dict:
    """Adoption du parc existant : pour chaque fiche approuvée, locale, gérée
    et ayant un dépôt déclaré, résout l'identité et l'enregistre.

    Rend ``{"adopted": [slug…], "unresolved": [{"slug", "reason",
    "remedy"}…]}`` — les fiches dans l'ordre des slugs. Une fiche non résoluble
    figure au rapport et n'interrompt pas le scan. Ne commit pas.
    """
    result = await db.execute(
        select(Application)
        .where(
            Application.approval_status == ApprovalStatus.approved,
            Application.is_workshop.is_(False),
            Application.is_unmanaged.is_(False),
            # NULL (ligne plus ancienne que la colonne) compte pour local,
            # comme l'évalue la route sur la fiche.
            not_(Application.is_remote.is_(True)),
            # dépôt déclaré : absent (NULL), vide ou réduit à des blancs
            # sont écartés de la même comparaison
            func.trim(Application.git_repo_url) != "",
        )
        .order_by(Application.slug)
    )
    adopted: list[str] = []
    unresolved: list[dict] = []
    for app in result.scalars().all():
        try:
            ident = await resolve_app_identity(app.slug)
        except IdentityError as error:
            unresolved.append({"slug": app.slug, "reason": error.reason,
                               "remedy": error.remedy})
            continue
        await record_identity(db, app, ident)
        adopted.append(app.slug)
    logger.info(f"adoption du parc : {len(adopted)} app(s) adoptée(s), "
                f"{len(unresolved)} non résoluble(s)")
    return {"adopted": adopted, "unresolved": unresolved}
