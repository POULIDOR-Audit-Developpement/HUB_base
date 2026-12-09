# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""État persistant des impasses M2M (spec 2026-12-06, § 6.2) : une ligne par app.

Alimentation : chaque refus « jeton absent » de la porte de ré-inscription
(`routes/apps.py`) appelle `record_refusal`. Évaluation : `assess_impasse`,
pure, lit la ligne d'état et l'app (ses comptes de service chargés) ;
`declared_impasses` la rapporte pour toutes les lignes. Aucune de ces fonctions
ne commite : la porte ou l'appelant en décide.

Tick : `run_tick` reprend d'abord les réparations interrompues
(`resume_pending`), efface les lignes d'état résolues ou sans app, déclenche
l'automatisme si `M2M_AUTOHEAL_ENABLED`, et commite ses effacements — chacun
journalisé avec son motif ; `periodic_m2m_heal_tick` l'exécute toutes les
`m2m_autoheal_tick_s` secondes, chaque tour dans une session neuve.

Réparation (§ 6.3) : `heal_app` enchaîne préconditions → garde propriétaire
(0/≥ 2 comptes canoniques : refus, aucune rotation — amendement du 08/12/2026)
→ cadence → localisation du conteneur (`find_api_container`, § 6.3.1) →
rotation UNE fois (`rotate_sa_secret`, § 6.3.2) → poussée
(`push_credentials` : `.hub_credentials` écrit sous le compte applicatif
(propriétaire du dossier de stockage), repli unique sous root limité à ouvrir
le dossier — § 6.3.3, annexe A) → attente d'adoption (`last_used_at`
postérieur à la rotation, § 6.3.4-5). Le secret ne voyage que par la variable
d'environnement de l'exec `HUB_M2M_PAYLOAD` (base64) : jamais en argument ni
sur une ligne de commande d'un processus ; il ne quitte jamais la mémoire du
processus, sa forme chiffrée attend la poussée dans la ligne d'état — une
réparation interrompue reprend à la poussée, sans seconde rotation.
"""

import asyncio
import base64
import json
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from sqlalchemy import delete, func, select
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.config import get_settings
from app.docker_scanner import docker_scanner
from app.models import ApprovalStatus, Application, M2MHealState, ServiceAccount, utcnow
from app.routes.audit import log_action
from app.routes.service_accounts import decrypt_secret, encrypt_secret, rotate_sa_secret
from app.sa_owner import _sa_matches_owner_name, is_owner_service_account

logger = logging.getLogger(__name__)

# Tâche du tick, détenue par start_m2m_heal_task / stop_m2m_heal_task.
_task: Optional[asyncio.Task] = None


@dataclass(frozen=True)
class ImpasseVerdict:
    """Verdict de l'évaluation d'une ligne d'état : `reason` vaut `None` si
    l'impasse est déclarée, sinon la première condition non remplie."""

    declared: bool
    reason: Optional[str]
    owner_sa: Optional[ServiceAccount]


def _as_utc_naive(now: Optional[datetime]) -> datetime:
    """Ramène l'instant à l'horloge du Hub, UTC naïf (`app.models.utcnow`) :
    un datetime « aware » est converti, `None` vaut maintenant."""
    if now is None:
        return utcnow()
    if now.tzinfo is not None:
        return now.astimezone(timezone.utc).replace(tzinfo=None)
    return now


async def record_refusal(db: AsyncSession, slug: str, ip: str, now: datetime | None = None) -> M2MHealState:
    """Crée la ligne d'état de l'app ou compte un refus de plus ; ne commite pas.

    Upsert atomique (`INSERT … ON CONFLICT`) : deux refus simultanés donnent une
    seule ligne et un compteur exact. `orphan_since` (premier refus non résolu)
    n'est posé qu'à l'insertion ; `last_refusal_at` et `last_refusal_ip`
    suivent le dernier refus. Rend la ligne relue.
    """
    at = _as_utc_naive(now)
    table = M2MHealState.__table__
    # PostgreSQL en production, SQLite dans la base de test.
    insert = postgresql.insert if db.get_bind().dialect.name == "postgresql" else sqlite.insert
    # `refusals` et `heal_times` sont toujours fournis : la table créée par
    # create_all au démarrage (avant la migration 073) n'a pas ses DEFAULT serveur.
    stmt = insert(table).values(
        app_slug=slug, refusals=1, orphan_since=at,
        last_refusal_at=at, last_refusal_ip=ip, heal_times="[]",
    )
    await db.execute(
        stmt.on_conflict_do_update(
            index_elements=[table.c.app_slug],
            set_={
                "refusals": table.c.refusals + 1,
                "orphan_since": func.coalesce(table.c.orphan_since, stmt.excluded.orphan_since),
                "last_refusal_at": stmt.excluded.last_refusal_at,
                "last_refusal_ip": stmt.excluded.last_refusal_ip,
            },
        )
    )
    return await load_state(db, slug)


async def load_state(db: AsyncSession, slug: str) -> Optional[M2MHealState]:
    """La ligne d'état de l'app, `None` si elle n'existe pas.

    L'écriture de `record_refusal` passe par le Core (upsert) : une ligne déjà
    présente dans l'identité map de la session n'y est pas rafraîchie, d'où la
    relecture forcée.
    """
    result = await db.execute(
        select(M2MHealState)
        .where(M2MHealState.app_slug == slug)
        .execution_options(populate_existing=True)
    )
    return result.scalar_one_or_none()


def _with_sas(stmt):
    """Charge les comptes de service de l'app : la relation est `lazy="raise"`,
    tout accès non chargé lève (aucune lecture paresseuse en async)."""
    return stmt.options(selectinload(Application.service_accounts))


async def load_app_with_sas(db: AsyncSession, slug: str) -> Optional[Application]:
    """L'app et ses comptes de service, `None` si elle n'existe pas."""
    result = await db.execute(_with_sas(select(Application).where(Application.slug == slug)))
    return result.scalar_one_or_none()


async def clear_state(db: AsyncSession, slug: str) -> bool:
    """Efface la ligne d'état de l'app ; ne commite pas. `True` si une ligne a été effacée."""
    result = await db.execute(delete(M2MHealState).where(M2MHealState.app_slug == slug))
    return result.rowcount > 0


def _owner_sa(app: Application) -> Optional[ServiceAccount]:
    """Le compte propriétaire de l'app (convention de nom), parmi ses comptes liés chargés."""
    return next(
        (sa for sa in app.service_accounts if is_owner_service_account(sa, app.slug, app.name)),
        None,
    )


def _sa_in_use(state: M2MHealState, owner_sa: ServiceAccount) -> bool:
    """Un jeton a été émis pour le compte depuis `orphan_since`. Un compte jamais
    utilisé (`last_used_at` nul) n'est pas en usage."""
    return (
        state.orphan_since is not None
        and owner_sa.last_used_at is not None
        and owner_sa.last_used_at >= state.orphan_since
    )


def _unmet_condition(
    state: M2MHealState, app: Application, owner_sa: Optional[ServiceAccount],
    now: datetime, settings,
) -> Optional[str]:
    """La première condition de l'impasse non remplie, `None` si toutes le sont."""
    if state.refusals < settings.m2m_autoheal_min_refusals:
        return "below_min_refusals"
    # Vivacité stricte : le dernier refus doit dater de MOINS de liveness_s.
    if state.last_refusal_at is None or (now - state.last_refusal_at).total_seconds() >= settings.m2m_autoheal_liveness_s:
        return "not_live"
    if owner_sa is None:
        return "owner_sa_missing"
    if not owner_sa.is_active:
        return "owner_sa_inactive"
    if app.approval_status != ApprovalStatus.approved:
        return "app_not_approved"
    if app.is_workshop:
        return "workshop"
    if app.is_remote:
        return "remote"
    if _sa_in_use(state, owner_sa):
        return "sa_in_use"
    return None


def assess_impasse(*, state: M2MHealState, app: Application, now: datetime, settings) -> ImpasseVerdict:
    """Décide si la ligne d'état décrit une impasse d'identifiants M2M ; pure.

    Conditions, dans l'ordre : `refusals` atteint `m2m_autoheal_min_refusals` ;
    le dernier refus date de moins de `m2m_autoheal_liveness_s` ; le compte
    propriétaire existe et est actif ; l'app est approuvée, ni atelier ni
    distante ; le compte n'a émis aucun jeton depuis `orphan_since`. Les
    garde-fous de cadence n'appartiennent pas à cette livraison.

    `app.service_accounts` doit être chargé (`load_app_with_sas`) : la relation
    est `lazy="raise"`, rien n'est lu en base ici. `now` est un datetime naïf,
    sur l'horloge du Hub (`utcnow()`).
    """
    owner_sa = _owner_sa(app)
    reason = _unmet_condition(state, app, owner_sa, now, settings)
    return ImpasseVerdict(declared=reason is None, reason=reason, owner_sa=owner_sa)


async def declared_impasses(db: AsyncSession, now: datetime | None = None) -> dict[str, float]:
    """Slug vers minutes depuis `orphan_since`, pour les lignes dont l'impasse est
    déclarée ; ne commite pas.

    Les lignes dont l'app n'existe plus sont ignorées : leur purge est le fait
    du tick, pas de cette lecture.
    """
    at = _as_utc_naive(now)
    settings = get_settings()
    states = (
        await db.execute(select(M2MHealState).where(M2MHealState.orphan_since.isnot(None)))
    ).scalars().all()
    if not states:
        return {}
    apps = (
        await db.execute(_with_sas(select(Application).where(Application.slug.in_([s.app_slug for s in states]))))
    ).scalars().all()
    apps_by_slug = {app.slug: app for app in apps}

    impasses: dict[str, float] = {}
    for state in states:
        app = apps_by_slug.get(state.app_slug)
        if app is not None and assess_impasse(state=state, app=app, now=at, settings=settings).declared:
            impasses[state.app_slug] = (at - state.orphan_since).total_seconds() / 60
    return impasses


# ---------------------------------------------------------------------------
# Tick d'une minute
# ---------------------------------------------------------------------------

async def run_tick(db: AsyncSession, *, now: datetime | None = None) -> list[str]:
    """Un tour du tick : reprend les réparations interrompues, efface les
    lignes d'état résolues ou sans app, rend les slugs de ces effacements ;
    déclenche ensuite l'automatisme si `m2m_autoheal_enabled`, puis commite
    ses effacements — et rien d'autre.

    Résolue : un jeton a été émis pour le compte propriétaire depuis `orphan_since`
    (`_sa_in_use`). Sans app : l'app n'existe plus — sa ligne disparaît à la
    cascade en production, la base de test n'applique pas la clé étrangère.
    Toute autre ligne est reprise (`resume_pending`) si une réparation y était
    en cours, ou laissée à l'évaluation de l'automatisme. Le commit fait du
    tick une unité de travail complète : la boucle ferme sa session juste
    après lui.

    `now` est l'instant d'évaluation, sur l'horloge du Hub. La résolution ne
    dépend que de `last_used_at` et d'`orphan_since` ; les reprises et le
    déclenchement automatique le lisent (§ 6.3, § 6.4).

    Chaque ligne effacée est journalisée avec son motif (slug et motif seulement :
    aucun secret, aucune IP) — sans cela, la résolution d'une impasse n'est
    observable qu'en base.
    """
    at = _as_utc_naive(now)
    states = (
        await db.execute(select(M2MHealState).order_by(M2MHealState.app_slug))
    ).scalars().all()
    cleared: list[str] = []
    motifs: list[str] = []
    for state in states:
        slug = state.app_slug
        app = await load_app_with_sas(db, slug)
        if app is not None:
            owner_sa = _owner_sa(app)
            if owner_sa is None or not _sa_in_use(state, owner_sa):
                continue
            motif = "jeton émis par le compte propriétaire"
        else:
            motif = "application supprimée"
        await clear_state(db, slug)
        cleared.append(slug)
        motifs.append(motif)
    # Reprises d'abord (§ 6.3.2) : une réparation interrompue se poursuit sans
    # nouvelle rotation — son slug est exclu du déclenchement ci-dessous (une
    # attente qui vient de se conclure n'est pas une impasse à relancer au
    # même tour ; la cadence de § 6.4 s'appliquera au prochain).
    resumed = await resume_pending(db, now=at)
    # Déclenchement automatique (§ 6.4) : interrupteur fermé → rien.
    if get_settings().m2m_autoheal_enabled:
        for slug in await declared_impasses(db, now=at):
            if slug in resumed:
                continue
            start_heal(slug, trigger="auto")
    if cleared:
        await db.commit()
    # Journalisé APRÈS le commit : un effacement qui ne tient pas en base n'a
    # pas eu lieu (un commit en échec remonte à la boucle, en avertissement).
    for slug, motif in zip(cleared, motifs):
        logger.info(f"🧹 État d'impasse M2M effacé pour '{slug}' ({motif})")
    return cleared


async def periodic_m2m_heal_tick():
    """Boucle du tick — démarre via le lifespan (`start_m2m_heal_task`)."""
    # Import local : la fabrique de sessions est résolue à l'exécution, jamais
    # liée à l'import du module (même motif que alert_checker.collect_metrics).
    from app.database import async_session_maker

    tick_s = get_settings().m2m_autoheal_tick_s
    if tick_s <= 0:
        # Garde du modèle (alert_checker.periodic_alert_check) : un intervalle
        # nul ferait tourner la boucle à vide, un tour de base par itération.
        logger.info("⏸️ Tick M2M désactivé (M2M_AUTOHEAL_TICK_S=0)")
        return
    logger.info(f"🔁 Tick M2M activé (évaluation des impasses toutes les {tick_s}s)")
    while True:
        try:
            await asyncio.sleep(tick_s)
            async with async_session_maker() as db:
                await run_tick(db)
        except asyncio.CancelledError:
            logger.info("🛑 Tick M2M arrêté")
            break
        except Exception as e:
            logger.warning(f"⚠️ Erreur tick M2M : {e}")
            await asyncio.sleep(60)


def start_m2m_heal_task() -> Optional[asyncio.Task]:
    """Démarre le tick et rend sa tâche, que le lifespan garde pour l'annuler à
    l'extinction ; une tâche vivante n'est jamais doublée.

    Rend `None` si le tick est désactivé (`m2m_autoheal_tick_s` <= 0) : aucune
    tâche n'est créée. Hors boucle d'événements, rien n'est créé non plus."""
    global _task
    if get_settings().m2m_autoheal_tick_s <= 0:
        logger.info("⏸️ Tick M2M désactivé (M2M_AUTOHEAL_TICK_S=0)")
        return None
    if _task is None or _task.done():
        try:
            loop = asyncio.get_running_loop()
            _task = loop.create_task(periodic_m2m_heal_tick())
        except RuntimeError:
            pass
    return _task


def stop_m2m_heal_task():
    """Annule la tâche du tick. Sa référence est conservée : l'annulation ne
    termine la tâche qu'au tour de boucle suivant."""
    if _task is not None and not _task.done():
        _task.cancel()


# ---------------------------------------------------------------------------
# Localisation du conteneur API d'une app (spec § 6.3.1)
# ---------------------------------------------------------------------------

class HealError(Exception):
    """Échec d'une étape de réparation M2M : `reason` est le code stable du
    motif (ex. `container_not_found`), `detail` le contexte journalisable —
    noms de conteneurs, jamais de secret."""

    def __init__(self, reason: str, detail: str = ""):
        super().__init__(f"{reason} ({detail})" if detail else reason)
        self.reason = reason
        self.detail = detail


def _container_env(container) -> list[str]:
    """L'environnement déclaré du conteneur (`attrs.Config.Env`), `[]` à défaut."""
    attrs = getattr(container, "attrs", None) or {}
    return (attrs.get("Config") or {}).get("Env") or []


def find_api_containers(containers: list, slug: str) -> list:
    """Les conteneurs API de l'app `slug`, parmi `containers` ; pur, sans Docker.

    Candidat (§ 6.3.1) : statut `running` ; `APP_SLUG=<slug>` dans
    l'environnement ; service compose `api` — à défaut, sans labels compose,
    nom exact `<slug>-api` — ; projet compose n'étant pas un atelier (ne
    finissant pas par `-ws`). `docker_scanner` ne liste que les conteneurs
    running, le filtre de statut garde la fonction vraie sur n'importe quelle
    liste (c'est elle que les tests exercent, jamais le démon réel).
    """
    found = []
    for container in containers:
        if getattr(container, "status", None) != "running":
            continue
        if f"APP_SLUG={slug}" not in _container_env(container):
            continue
        labels = getattr(container, "labels", None) or {}
        project = labels.get("com.docker.compose.project") or ""
        if project.endswith("-ws"):
            continue
        service = labels.get("com.docker.compose.service")
        if service is not None:
            if service != "api":
                continue
        elif container.name != f"{slug}-api":
            continue
        found.append(container)
    return found


def _list_containers() -> list:
    """Les conteneurs running, via le client partagé de `docker_scanner`.

    Point d'injection des tests : ils remplacent toujours cette fonction, le
    démon Docker n'est jamais contacté. Hors Docker, une liste vide — la
    réparation conclura `container_not_found`, motifs consignés ailleurs.
    """
    if not docker_scanner.is_available:
        return []
    return docker_scanner.client.containers.list(all=False) or []


async def find_api_container(slug: str) -> Any:
    """Le conteneur API de l'app `slug` : exactement un candidat, sinon
    `HealError` — `container_not_found` si aucun, `container_ambiguous` si
    plusieurs (`detail` : leurs noms, pour lever le doute).

    Le listing passe par `asyncio.to_thread` : un appel docker SDK est bloquant
    et n'appartient pas à la boucle d'événements.
    """
    containers = await asyncio.to_thread(_list_containers)
    found = find_api_containers(containers, slug)
    if not found:
        raise HealError("container_not_found")
    if len(found) > 1:
        raise HealError("container_ambiguous", detail=", ".join(sorted(c.name for c in found)))
    return found[0]


# ---------------------------------------------------------------------------
# Poussée des identifiants dans le conteneur (spec § 6.3.3, annexe A)
# ---------------------------------------------------------------------------

def storage_dir(container) -> str:
    """Le dossier de stockage des identifiants dans le conteneur (§ 6.3.3b) :
    `HUB_CLIENT_STORAGE_DIR` de son environnement déclaré s'il est non vide,
    sinon `/app/storage`."""
    for entry in _container_env(container):
        if entry.startswith("HUB_CLIENT_STORAGE_DIR="):
            value = entry.split("=", 1)[1]
            if value:
                return value
    return "/app/storage"


def _denied(output: str) -> bool:
    """La sortie d'exec signale-t-elle un refus de permission ? (annexe A :
    dossier appartenant à root, fichiers intégrés à l'image)."""
    return "Permission denied" in output or "Operation not permitted" in output


def _truncated(output: str, limit: int = 200) -> str:
    """Sortie d'exec réduite pour un `detail` d'`HealError` journalisable."""
    return output.strip()[:limit]


# Scripts `sh -c` exécutés dans le conteneur, `{dir}` à formater. Le prototype
# de l'annexe A est conservé tel quel ; l'implémentation fixe en plus le compte
# de l'exec (§ 6.3.3a — le prototype tournait sous le compte par défaut, qui
# était déjà le compte applicatif sur les deux apps essayées).

# uid:gid du propriétaire du dossier de stockage, à défaut du fichier
# d'identifiants existant — sous le compte par défaut, un `stat` ne demande
# aucune capacité.
SCRIPT_UID = (
    'stat -c "%u:%g" "{dir}" 2>/dev/null'
    ' || stat -c "%u:%g" "{dir}/.hub_credentials" 2>/dev/null'
)

# Troisième ligne du fichier existant (version), lue sous le compte applicatif ;
# vide si le fichier est absent ou sans troisième ligne — l'appelant la remplace
# alors par la version du conteneur (§ 6.3.3b).
SCRIPT_READ_VERSION = 'sed -n "3p" "{dir}/.hub_credentials" 2>/dev/null || true'

# Écriture atomique de `.hub_credentials` (mode 600) sous le compte applicatif.
# Le contenu décode `HUB_M2M_PAYLOAD` (base64 de « client_id », « secret »,
# « version » séparés par des sauts de ligne)
# : jamais en argument ni sur une ligne de commande. Temporaire nettoyé par le
# trap (piège annexe A : un échec à mi-course ne doit pas laisser un fichier
# en clair), taille vérifiée contre le contenu envoyé.
SCRIPT_PUSH = """set -e; umask 077; f="{dir}/.hub_credentials"; t="$f.tmp.$$"
trap 'rm -f "$t"' EXIT
printf %s "$HUB_M2M_PAYLOAD" | base64 -d > "$t"; chmod 600 "$t"; mv -f "$t" "$f"
if [ "$(stat -c %s "$f")" != "$(printf %s "$HUB_M2M_PAYLOAD" | base64 -d | wc -c)" ]; then
  printf 'unexpected size %s\\n' "$(stat -c %s "$f")"; exit 3
fi
stat -c "%s %a %U" "$f\""""

# Repli, une seule fois par réparation, sous root : retirer le fichier périmé
# et les temporaires, ouvrir le dossier, rouvrir les locks. Jamais de `chown`
# (piège annexe A : `docker exec -u root` n'a ni CAP_CHOWN ni
# CAP_DAC_OVERRIDE) — la seconde poussée sous le compte applicatif devient
# propriétaire du fichier.
SCRIPT_OPEN = """set -e; d="{dir}"
rm -f "$d"/.hub_credentials.tmp.* "$d/.hub_credentials"
chmod 777 "$d"
chmod 666 "$d/.hub_register.lock" "$d/hub_jwks_cache.json" 2>/dev/null || true"""


async def exec_sh(container, script: str, *, user: str = "", environment: dict | None = None) -> tuple[int, str]:
    """Un `sh -c` dans le conteneur via le SDK Docker (`exec_run` bloquant,
    relégué à un fil : n'appartient pas à la boucle d'événements). Rend le
    couple (code de sortie, sortie stdout+stderr décodée)."""
    result = await asyncio.to_thread(
        container.exec_run, ["sh", "-c", script], user=user, environment=environment,
    )
    output = result[1]
    if isinstance(output, bytes):
        output = output.decode(errors="replace")
    return result[0], output


async def push_credentials(container, *, client_id: str, secret: str, version: str) -> dict:
    """Écrit `.hub_credentials` dans le conteneur (§ 6.3.3b-d, annexe A) et
    rend `{"uid", "gid", "mode", "owner"}` d'après le `stat` de la poussée.

    Ordre : compte applicatif (uid:gid du propriétaire du dossier de stockage,
    trouvé sous le compte par défaut) ; lecture de la troisième ligne du
    fichier existant — vide, elle est remplacée par `version` (la version du
    conteneur, à défaut vide) ; poussée sous ce compte, contenu transporté par
    l'environnement d'exec `HUB_M2M_PAYLOAD` (base64) — le secret n'apparaît
    ni en argument ni sur une ligne de commande. Refus de permission : un seul
    repli sous root (`SCRIPT_OPEN`, limité à ouvrir le dossier) puis une
    seconde poussée sous le compte applicatif ; si elle échoue encore, la
    cause est dans l'app (§ 6.3.3d).

    Lève `HealError("push_denied")` si la seconde poussée échoue encore,
    `HealError("push_error", detail=<sortie tronquée>)` sinon (stat
    illisible, taille rendue différente du contenu envoyé, etc.).
    """
    directory = storage_dir(container)

    code, out = await exec_sh(container, SCRIPT_UID.format(dir=directory))
    uid, _, gid = out.strip().partition(":")
    if code != 0 or not uid or not gid:
        raise HealError("push_error", detail=f"compte applicatif introuvable ({_truncated(out)})")
    account = f"{uid}:{gid}"

    code, out = await exec_sh(
        container, SCRIPT_READ_VERSION.format(dir=directory), user=account,
    )
    third_line = out.strip()
    content = f"{client_id}\n{secret}\n{third_line or version}"
    payload = base64.b64encode(content.encode()).decode()

    async def push_once() -> tuple[int, str]:
        return await exec_sh(
            container, SCRIPT_PUSH.format(dir=directory),
            user=account, environment={"HUB_M2M_PAYLOAD": payload},
        )

    code, out = await push_once()
    if code != 0 and _denied(out):
        # Repli unique (§ 6.3.3c) : l'ouverture est best effort, c'est la
        # seconde poussée qui décide ; le traçage (§ 6.3.6) appartient à
        # l'orchestration (`heal_app`).
        await exec_sh(container, SCRIPT_OPEN.format(dir=directory), user="root")
        code, out = await push_once()
        if code != 0:
            raise HealError("push_denied")
    elif code != 0:
        raise HealError("push_error", detail=_truncated(out))

    # `stat -c "%s %a %U"` : taille, mode, propriétaire — une taille différente
    # du contenu envoyé est déjà rejetée par SCRIPT_PUSH (exit 3) ; ici seule
    # la ligne attendue fait foi.
    parts = out.strip().split()
    if len(parts) != 3:
        raise HealError("push_error", detail=_truncated(out))
    return {"uid": uid, "gid": gid, "mode": parts[1], "owner": parts[2]}


# ---------------------------------------------------------------------------
# Orchestration de la réparation (spec § 6.3, § 6.4)
# ---------------------------------------------------------------------------

# Raisons des échecs et refus — codes stables portés par l'audit, les
# notifications SSE et `last_error`, jamais un secret. owner_missing /
# owner_ambiguous : amendement du 08/12/2026 (garde propriétaire, miroir de
# container_ambiguous).
HEAL_REASONS = (
    "container_not_found", "container_ambiguous", "push_denied", "push_error",
    "not_adopted", "sa_in_use", "precondition_failed", "rate_limited",
    "already_running", "interrupted", "owner_missing", "owner_ambiguous",
)

ADOPT_POLL_S = 5       # § 6.3.4 : `last_used_at` interrogé toutes les 5 s
RESTART_GRACE_S = 120  # § 6.3.5 : après redémarrage, 2 minutes de plus


@dataclass(frozen=True)
class HealOutcome:
    """Résultat d'une tentative de réparation : `status` ∈ `adopted`, `failed`,
    `gave_up`, `refused` ; `reason` précise un échec ou un refus (l'une des
    `HEAL_REASONS`), `None` quand l'app a adopté."""

    status: str
    reason: Optional[str] = None


# Slugs dont une réparation est en cours (garde `already_running`, par slug).
_running: set = set()

# Dernier démarrage de réparation, toutes apps confondues (espacement global
# § 6.4 : absorber une restauration de base sans tourner trente secrets à la
# seconde).
_last_heal_start: Optional[datetime] = None


# ----- Points d'injection des tests : aucun Docker, aucune attente réelle ----


async def _find_container(slug: str) -> Any:
    """Le conteneur API de l'app (§ 6.3.1). Point d'injection : les tests le
    remplacent, le démon n'est jamais contacté par l'orchestration testée."""
    return await find_api_container(slug)


async def _push(container, **kwargs) -> dict:
    """La poussée des identifiants (§ 6.3.3). Point d'injection des tests."""
    return await push_credentials(container, **kwargs)


async def _restart(container) -> None:
    """Le redémarrage du conteneur (§ 6.3.5, `M2M_AUTOHEAL_RESTART=true`).
    Point d'injection des tests ; `restart()` du SDK est bloquant → fil."""
    await asyncio.to_thread(container.restart)


async def _sleep(seconds: float) -> None:
    """L'attente réelle. Point d'injection des tests (horloge factice)."""
    await asyncio.sleep(seconds)


def _utcnow() -> datetime:
    """L'horloge du Hub. Point d'injection des tests."""
    return utcnow()


# ----- Traçage (§ 6.3.6) : audit et SSE aux admins -----


async def _audit(db: AsyncSession, action: str, slug: str, details: str = "") -> None:
    """Une ligne d'audit de réparation, commitée : `target` et
    `source_app_slug` portent le slug, `details` un motif journalisable —
    jamais de secret."""
    entry = await log_action(db=db, user_id=None, action=action, target=slug[:100], details=details or None)
    entry.source_app_slug = slug[:50]
    await db.commit()


async def _notify_admins(slug: str, status: str, reason: Optional[str] = None, remedy: str = "",
                         detail: str = "") -> None:
    """SSE aux admins à chaque changement d'état (§ 6.3.6) : slug, statut,
    raison, remède éventuel — aucun secret. `detail` porte la cause d'un
    échec (ex. motif d'une relance impossible), journalisable lui aussi.
    Import paresseux : `m2m_heal` est importé par `routes/apps.py` et
    `alert_checker.py` (cycle). La notification ne fait jamais échouer la
    réparation."""
    try:
        from app.routes.events import send_to_admins  # import paresseux (cycle d'import)

        data: dict = {"slug": slug, "status": status, "reason": reason}
        if remedy:
            data["remedy"] = remedy
        if detail:
            data["detail"] = detail
        await send_to_admins("m2m_heal", data)
    except Exception as e:  # noqa: BLE001 — la notification est best effort
        logger.warning(f"⚠️ Notification M2M non délivrée pour '{slug}' : {type(e).__name__}")


# ----- Garde propriétaire (amendement du 08/12/2026) -----


def _owner_candidates(app: Application) -> list:
    """Les comptes de service propriétaires DISTINCTS liés à l'app
    (`_sa_matches_owner_name`), dédoublonnés par `sa.id` : la table de liens
    `service_account_app_access` n'a pas de contrainte d'unicité (anomalie de
    données réelle du parc) et un doublon de lien vers le MÊME compte n'est
    pas une ambiguïté — un seul secret à tourner. 0 compte → `owner_missing`,
    ≥ 2 comptes distincts → `owner_ambiguous` — miroir de
    `container_ambiguous`, aucune rotation dans les deux cas (amendement du
    08/12/2026). `_owner_sa` ne voit que le PREMIER candidat : l'ambiguïté
    ne serait pas détectée par l'évaluation seule."""
    seen: set = set()
    owners: list = []
    for sa in app.service_accounts:
        if sa.id in seen:
            continue
        if _sa_matches_owner_name(sa.name, app.slug, app.name):
            seen.add(sa.id)
            owners.append(sa)
    return owners


# ----- Cadence (§ 6.4) -----


def _heal_times(state: M2MHealState) -> list:
    """Les horodatages de réparations de la ligne, déchiffrés du JSON — une
    ligne corrompue ne bloque pas la réparation."""
    try:
        times = json.loads(state.heal_times or "[]")
    except ValueError:
        return []
    return [t for t in times if isinstance(t, str)]


def _count_recent(times: list, at: datetime, seconds: float) -> int:
    """Les horodatages (JSON : chaînes ISO) dans la fenêtre glissante.

    La fenêtre porte sur l'instant : un horodatage « aware » (un décalage
    dans l'ISO — `Z`, `+02:00` : une édition manuelle de la ligne) est
    ramené en UTC naïf à la lecture, sur l'horloge du Hub (`_as_utc_naive`)
    — la comparaison naïf − aware lèverait hors de tout garde. Une valeur
    illisible est ignorée : une ligne corrompue ne bloque pas la réparation.
    Un horodatage postérieur à `at` (horloge d'évaluation en retard sur les
    écritures) compte : mieux vaut refuser trop tôt que réparer trop souvent."""
    count = 0
    for raw in times:
        try:
            moment = raw if isinstance(raw, datetime) else datetime.fromisoformat(raw)
            moment = _as_utc_naive(moment)
        except (TypeError, ValueError):
            continue
        if (at - moment).total_seconds() < seconds:
            count += 1
    return count


def _is_in_flight(state: Optional[M2MHealState]) -> bool:
    """La ligne porte une réparation EN COURS (à reprendre, pas à relancer) :
    un secret en attente de poussée, ou une attente d'adoption non conclue —
    dans les deux cas sans erreur conclue. `resume_pending` la reprend,
    l'espacement global la laisse passer : repousser un secret en attente
    continue la MÊME réparation, ce n'est pas un nouveau démarrage."""
    return state is not None and state.last_error is None and (
        state.pending_secret_enc is not None or state.last_heal_at is not None
    )


# ----- La réparation -----


async def heal_app(slug: str, *, trigger: str, now: datetime | None = None) -> HealOutcome:
    """Répare l'impasse d'identifiants M2M d'une app (spec § 6.3), dans une
    session propre — la boucle du tick et les endpoints n'en prêtent aucune.

    `trigger` :
      - `auto` (tick) : exige l'impasse déclarée ET `M2M_AUTOHEAL_ENABLED` ;
      - `manual` (endpoint admin) : préconditions structurelles seulement,
        hors garde-fous de cadence ; depuis l'amendement du 08/12/2026, une
        impasse déclarée n'est PAS requise ;
      - `resume` (reprise interne d'une réparation interrompue, § 6.3.2) :
        ni évaluation ni cadence — la rotation ne se répète jamais.

    Étapes : préconditions → garde propriétaire (0/≥ 2 comptes canoniques →
    refus avec remède, aucune rotation) → cadence → déjà-en-cours +
    espacement global (réservation atomique du créneau ; un démarrage dans
    la fenêtre est refusé `rate_limited`) → localisation du conteneur →
    rotation UNE fois (ou secret en attente déchiffré) → poussée → attente
    d'adoption toutes les `ADOPT_POLL_S` s (`last_used_at` postérieur au
    début de la rotation), délai `m2m_autoheal_adopt_timeout_s`, redémarrage
    puis `RESTART_GRACE_S` de plus si `m2m_autoheal_restart`. Le secret en
    clair ne vit qu'en mémoire du processus ; la ligne d'état ne porte que
    sa forme chiffrée, effacée dès la poussée réussie. Toute fin est tracée
    (audit + SSE), sans secret.
    """
    # Local : la fabrique est résolue à l'exécution (patchée en test), jamais
    # liée à l'import du module (même motif que periodic_m2m_heal_tick).
    from app.database import async_session_maker

    async with async_session_maker() as db:
        return await _heal(db, slug, trigger=trigger, now=now)


async def _heal(db: AsyncSession, slug: str, *, trigger: str, now: datetime | None) -> HealOutcome:
    """`heal_app` sur la session donnée : garde-fous, puis mécanique."""
    settings = get_settings()
    at = _as_utc_naive(now) if now is not None else _as_utc_naive(_utcnow())
    resume = trigger == "resume"

    state = await load_state(db, slug)
    app = await load_app_with_sas(db, slug)
    if app is None:
        logger.warning(f"🚫 Réparation M2M '{slug}' : application introuvable")
        return HealOutcome("refused", "precondition_failed")

    # -- Préconditions (§ 6.2) ------------------------------------------
    if resume and state is None:
        return HealOutcome("refused", "precondition_failed")
    verdict = (
        assess_impasse(state=state, app=app, now=at, settings=settings)
        if state is not None else None
    )
    if trigger == "auto":
        if not settings.m2m_autoheal_enabled or verdict is None or not verdict.declared:
            # Interrupteur fermé ou impasse non déclarée : même refus.
            return HealOutcome("refused", "precondition_failed")
    elif not resume:
        # Manuel (amendement A du 08/12/2026) : pas d'impasse déclarée
        # requise, mais la cible reste approuvée, ni atelier ni distante ;
        # le compte propriétaire est couvert par la garde qui suit.
        if app.approval_status != ApprovalStatus.approved or app.is_workshop or app.is_remote:
            return HealOutcome("refused", "precondition_failed")

    # -- Garde propriétaire (amendement B : entre préconditions et cadence) --
    owners = _owner_candidates(app)
    if not owners:
        remedy = f"recréez ou renomez le compte propriétaire (convention « SA - {app.name} »)"
        logger.warning(f"🚫 Réparation M2M '{slug}' refusée : aucun compte propriétaire — {remedy}")
        if trigger == "manual":
            await _notify_admins(slug, "refused", "owner_missing", remedy=remedy)
        return HealOutcome("refused", "owner_missing")
    if len(owners) > 1:
        remedy = "dédoublonnez les comptes homonymes"
        logger.warning(
            f"🚫 Réparation M2M '{slug}' refusée : {len(owners)} comptes propriétaires homonymes — {remedy}"
        )
        if trigger == "manual":
            await _notify_admins(slug, "refused", "owner_ambiguous", remedy=remedy)
        return HealOutcome("refused", "owner_ambiguous")
    owner_sa = owners[0]
    if not resume:
        if not owner_sa.is_active:
            # En auto, l'évaluation l'a déjà refusé (owner_sa_inactive) : ce
            # garde ne parle qu'au manuel.
            return HealOutcome("refused", "precondition_failed")
        if state is not None and _sa_in_use(state, owner_sa):
            return HealOutcome("refused", "sa_in_use")

    # -- Cadence (§ 6.4) — le manuel ignore ces deux refus ---------------
    if not resume and trigger != "manual" and state is not None:
        times = _heal_times(state)
        if _count_recent(times, at, 24 * 3600) >= settings.m2m_autoheal_per_day:
            if state.gave_up_at is None:
                # Abandon tracé UNE fois : le refus se répétera à chaque
                # tick, l'audit et l'alerte non.
                state.gave_up_at = at
                await db.commit()
                await _audit(db, "m2m_heal_gave_up", slug,
                             details=f"plafond de {settings.m2m_autoheal_per_day} réparations / 24 h atteint")
                await _notify_admins(slug, "refused", "gave_up")
            logger.warning(
                f"🛑 Réparation M2M '{slug}' : plafond de {settings.m2m_autoheal_per_day} "
                f"réparations / 24 h atteint — abandon jusqu'au réarmement"
            )
            return HealOutcome("refused", "gave_up")
        if _count_recent(times, at, 3600) >= settings.m2m_autoheal_per_hour:
            return HealOutcome("refused", "rate_limited")

    # -- Déjà en cours + espacement global (§ 6.4) -----------------------
    global _last_heal_start
    if slug in _running:
        logger.info(f"⏳ Réparation M2M '{slug}' déjà en cours")
        return HealOutcome("refused", "already_running")
    if not resume and not _is_in_flight(state):
        # Réservation ATOMIQUE du créneau global (fix revue finale B1) :
        # lecture du dernier démarrage, décision, écriture du nouveau — SANS
        # aucun await entre les trois. Sinon deux tâches concurrentes (le
        # tick lançant N heals d'un coup après une restauration de base,
        # deux clics admin rapprochés) lisaient le même horodatage et
        # démarraient à moins de `m2m_autoheal_spacing_s` d'intervalle. Un
        # démarrage dans la fenêtre est refusé ; le tick le relancera au
        # tour suivant. Une réparation EN COURS (secret en attente, attente
        # d'adoption) continue la même réparation : pas un nouveau démarrage.
        started_at = _as_utc_naive(_utcnow())
        if (_last_heal_start is not None
                and (started_at - _last_heal_start).total_seconds() < settings.m2m_autoheal_spacing_s):
            logger.info(
                f"⏳ Réparation M2M '{slug}' : espacement global de "
                f"{settings.m2m_autoheal_spacing_s} s non écoulé depuis le dernier démarrage"
            )
            return HealOutcome("refused", "rate_limited")
        _last_heal_start = started_at
    _running.add(slug)
    try:
        return await _run_repair(
            db, slug, app=app, state=state, owner_sa=owner_sa,
            trigger=trigger, at=at, settings=settings, resume=resume,
        )
    except Exception as e:  # noqa: BLE001 — une erreur inattendue conclut, ne tue pas le tick
        logger.exception(f"⚠️ Réparation M2M '{slug}' : erreur inattendue ({type(e).__name__})")
        await db.rollback()  # la transaction peut être avortée : on repart propre
        return await _conclude_failure(db, slug, state, "interrupted")
    finally:
        _running.discard(slug)


async def _run_repair(
    db: AsyncSession, slug: str, *, app: Application, state: M2MHealState,
    owner_sa: ServiceAccount, trigger: str, at: datetime, settings, resume: bool,
) -> HealOutcome:
    """La mécanique : rotation unique → poussée → attente d'adoption. Trois
    points d'entrée selon la ligne d'état :
      - neuve : conteneur, rotation, poussée, attente ;
      - secret en attente (§ 6.3.2) : conteneur, poussée du secret déchiffré,
        attente — JAMAIS de seconde rotation ;
      - poussée sans verdict (le Hub a redémarré en cours d'attente) :
        la seule attente, reprise jusqu'au délai — puis, si
        `m2m_autoheal_restart`, conteneur re-localisé et redémarré
        (§ 6.3.5) et 120 s de plus, comme sur le chemin nominal."""
    resume_wait = False
    rotation_start = at
    secret: Optional[str] = None
    container = None

    if state is None:
        # Réparation sans ligne d'état (appel manuel hors impasse — amendement
        # A du 08/12/2026) : la ligne naît ici, les suivantes la réutilisent.
        state = M2MHealState(app_slug=slug, refusals=0, heal_times="[]")
        db.add(state)

    if state.pending_secret_enc:
        # La rotation a déjà eu lieu : le secret en attente est déchiffré,
        # la forme chiffrée reste en ligne jusqu'à la poussée réussie.
        secret = decrypt_secret(state.pending_secret_enc)
        rotation_start = state.pending_since or at
    elif state.last_error is None and state.last_heal_at is not None:
        # Poussée réussie (`pending_secret_enc` vidé) dont l'attente n'a pas
        # conclue : on reprend l'attente seule, sans toucher au conteneur
        # avant le délai (il y est re-localisé si un redémarrage est demandé).
        resume_wait = True
        rotation_start = state.pending_since or state.last_heal_at

    if not resume_wait:
        if not resume:
            # Nouvelle tentative : elle commence ici et compte UNE fois dans
            # `heal_times` — les garde-fous de § 6.4 bornent TOUTES les
            # tentatives (rotation ou repoussée du secret en attente). Une
            # reprise (`resume`) continue la même réparation : elle ne compte
            # pas et ne ré-audite pas son démarrage.
            await _audit(db, "m2m_heal_started", slug, details=f"trigger={trigger}")
            state.last_heal_at = at
            times = _heal_times(state)
            times.append(at.isoformat())
            state.heal_times = json.dumps(times)
            await db.commit()
        try:
            container = await _find_container(slug)
        except HealError as e:
            return await _conclude_failure(db, slug, state, e.reason)
        if secret is None:
            # Rotation — une seule par réparation (A4). `sa.applications` doit
            # être chargée (lazy="raise") : la copie du fichier de secrets la
            # lit pour nommer le fichier d'après l'app propriétaire.
            result = await db.execute(
                select(ServiceAccount)
                .options(selectinload(ServiceAccount.applications))
                .where(ServiceAccount.id == owner_sa.id)
            )
            owner_sa = result.scalar_one()
            secret = await rotate_sa_secret(
                db, owner_sa, details="Réparation M2M (identifiants orphelins)",
            )
            # Le secret en clair disparaît de cette fonction dès la poussée ;
            # seule sa forme chiffrée rejoint la ligne d'état, avec l'instant
            # de la rotation (date la reprise et l'attente d'adoption).
            state.pending_secret_enc = encrypt_secret(secret)
            state.pending_since = at
            await db.commit()

    if not resume_wait:
        try:
            pushed = await _push(
                container, client_id=owner_sa.client_id, secret=secret,
                version=app.version or "",
            )
        except HealError as e:
            # Échec de poussée : le secret tourné reste en attente chiffrée,
            # la reprise repoussera sans nouvelle rotation (§ 6.3.2).
            return await _conclude_failure(db, slug, state, e.reason)
        except Exception as e:  # noqa: BLE001 — motif stable, détail journalisé hors secret
            logger.warning(f"⚠️ Poussée M2M '{slug}' en échec : {type(e).__name__}")
            return await _conclude_failure(db, slug, state, "push_error")
        # Poussée réussie : la forme chiffrée quitte la ligne (le
        # `pending_since` reste : il date la rotation pour la reprise).
        state.pending_secret_enc = None
        await db.commit()
        await _audit(db, "m2m_heal_pushed", slug, details=f"uid={pushed.get('uid', '?')}")
        await _notify_admins(slug, "pushed")

    # -- Attente d'adoption (§ 6.3.4-5) ----------------------------------
    deadline = rotation_start + timedelta(seconds=settings.m2m_autoheal_adopt_timeout_s)
    restarted = False
    while True:
        # L'instant d'évaluation : l'horloge du Hub, OU l'instant passé par
        # l'appelant quand il déplace lui-même les aiguilles (reprise où le
        # délai est déjà dépassé — le Hub a pu rester éteint pendant l'attente).
        current = max(_as_utc_naive(_utcnow()), at)
        # Fin de la transaction de lecture : SQLite l'a ouverte à l'entrée de
        # la boucle, ses lectures garderaient l'instantané du départ et ne
        # verraient jamais le jeton émis par l'app. Tout est commité ici :
        # l'rollback ne perd rien, il rouvre l'œil de la session.
        await db.rollback()
        await db.refresh(owner_sa, ["last_used_at"])
        if owner_sa.last_used_at is not None and owner_sa.last_used_at >= rotation_start:
            await _audit(db, "m2m_heal_adopted", slug)
            await clear_state(db, slug)
            await db.commit()
            await _notify_admins(slug, "adopted")
            logger.info(f"✅ Réparation M2M '{slug}' : identifiants adoptés par l'app")
            return HealOutcome("adopted", None)
        if current >= deadline:
            if settings.m2m_autoheal_restart and not restarted:
                if container is None:
                    # Reprise d'attente : la poussée a eu lieu dans un autre
                    # processus (le Hub a redémarré pendant l'attente), le
                    # conteneur n'est pas connu d'ici. Il est re-localisé AU
                    # DÉLAI, et seulement pour le redémarrer (§ 6.3.5) :
                    # l'attente reprise n'y touche pas avant. Introuvable ou
                    # ambigu (app retirée, démon Docker indisponible) : le
                    # redémarrage ne peut pas avoir lieu, la réparation
                    # conclut sur ce qui a échoué — l'adoption.
                    try:
                        container = await _find_container(slug)
                    except HealError as e:
                        logger.warning(
                            f"⚠️ Réparation M2M '{slug}' non adoptée : redémarrage impossible ({e})"
                        )
                        return await _conclude_failure(
                            db, slug, state, "not_adopted",
                            details=f"redémarrage impossible : {e}",
                        )
                restarted = True
                logger.warning(f"🔁 Réparation M2M '{slug}' non adoptée : redémarrage du conteneur")
                try:
                    restart_done = await _restart(container)
                except Exception as e:  # noqa: BLE001 — l'échec de relance est tracé, il ne tue pas le tick
                    logger.warning(
                        f"⚠️ Réparation M2M '{slug}' non adoptée : relance impossible "
                        f"({type(e).__name__})"
                    )
                    return await _conclude_failure(
                        db, slug, state, "not_adopted",
                        details=f"relance impossible : {type(e).__name__}",
                    )
                if restart_done is False:
                    # Le point d'injection peut refuser la relance (retour
                    # faux) : la cause rejoint l'audit et la SSE comme pour
                    # une exception.
                    logger.warning(
                        f"⚠️ Réparation M2M '{slug}' non adoptée : relance refusée"
                    )
                    return await _conclude_failure(
                        db, slug, state, "not_adopted",
                        details="relance refusée : le redémarrage n'a pas eu lieu",
                    )
                deadline = _as_utc_naive(_utcnow()) + timedelta(seconds=RESTART_GRACE_S)
                continue
            return await _conclude_failure(db, slug, state, "not_adopted")
        await _sleep(ADOPT_POLL_S)


async def _conclude_failure(
    db: AsyncSession, slug: str, state: M2MHealState, reason: str,
    details: str = "",
) -> HealOutcome:
    """Fin en échec : `last_error` (colonne 64, code stable), audit
    `m2m_heal_failed` et SSE aux admins — `details` porte la cause quand elle
    est connue (ex. motif d'une relance impossible), sinon la raison. Le motif
    est journalisable, jamais un secret. La ligne d'état reste : un secret en
    attente permettra la reprise sans rotation, et l'impasse reste alertable
    tant qu'elle n'est pas résolue."""
    state.last_error = reason[:64]
    await db.commit()
    await _audit(db, "m2m_heal_failed", slug, details=details or reason)
    await _notify_admins(slug, "failed", reason, detail=details)
    logger.warning(f"❌ Réparation M2M '{slug}' en échec : {reason}")
    return HealOutcome("failed", reason)


# ----- Démarrage et reprise -----


def start_heal(slug: str, *, trigger: str) -> Optional[str]:
    """Démarre une réparation en tâche de fond ; rend `None` si elle est
    partie, sinon la raison du refus SYNCHrone : `already_running` (une
    réparation du même slug est en cours) ou `precondition_failed`
    (`trigger="auto"` alors que l'interrupteur est fermé). Les refus qui
    demandent la base sont rendus par la tâche elle-même (`heal_app`), tracés
    à part. À appeler depuis une boucle d'événements qui tourne ; hors
    boucle, rien n'est créé."""
    if slug in _running:
        logger.info(f"⏳ Réparation M2M '{slug}' déjà en cours")
        return "already_running"
    if trigger == "auto" and not get_settings().m2m_autoheal_enabled:
        logger.info(f"⏸️ Réparation M2M automatique fermée : '{slug}' non lancée")
        return "precondition_failed"
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        logger.warning(f"⚠️ Réparation M2M '{slug}' : aucune boucle d'événements, non lancée")
        return None
    loop.create_task(_heal_in_background(slug, trigger))
    return None


async def _heal_in_background(slug: str, trigger: str) -> None:
    """Le corps de la tâche de `start_heal` : la réparation, puis sa trace."""
    try:
        outcome = await heal_app(slug, trigger=trigger)
        logger.info(f"🔧 Réparation M2M '{slug}' ({trigger}) : {outcome.status} ({outcome.reason})")
    except Exception:  # noqa: BLE001 — une tâche de fond ne remonte jamais
        logger.exception(f"⚠️ Réparation M2M '{slug}' ({trigger}) : erreur inattendue")


async def resume_pending(db: AsyncSession, now: datetime | None = None) -> list[str]:
    """Reprend les réparations INTERROMPUES (§ 6.3.2) : lignes sans erreur
    conclue portant un secret en attente de poussée (le Hub a pu redémarrer
    entre la rotation et la poussée), ou une attente d'adoption non conclue
    (`last_heal_at` posé, `last_error` vide). Les lignes en échec CONCLU
    (`last_error` posé) ne sont pas reprises ici : elles retentent par la
    fenêtre de cadence au prochain `heal_app`, sans nouvelle rotation (le
    secret en attente y est déchiffré). Rend les slugs repris, conclus ou
    non : le tick ne doit pas relancer au même tour ce qu'il vient de
    reprendre. Une reprise en échec est journalisée et retentée au tick
    suivant ; chaque `heal_app` commite les siens."""
    at = _as_utc_naive(now)
    states = (
        await db.execute(select(M2MHealState).order_by(M2MHealState.app_slug))
    ).scalars().all()
    resumed: list[str] = []
    for state in states:
        if not _is_in_flight(state):
            continue
        slug = state.app_slug
        try:
            outcome = await heal_app(slug, trigger="resume", now=at)
            logger.info(f"🔄 Réparation M2M '{slug}' reprise : {outcome.status} ({outcome.reason})")
        except Exception as e:  # noqa: BLE001 — retentée au tick suivant
            logger.warning(f"⚠️ Reprise M2M '{slug}' impossible : {type(e).__name__}")
        resumed.append(slug)
    return resumed
