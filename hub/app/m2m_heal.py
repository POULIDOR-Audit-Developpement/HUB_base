# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""État persistant des impasses M2M (spec 2026-12-06, § 6.2) : une ligne par app.

Alimentation : chaque refus « jeton absent » de la porte de ré-inscription
(`routes/apps.py`) appelle `record_refusal`. Évaluation : `assess_impasse`,
pure, lit la ligne d'état et l'app (ses comptes de service chargés) ;
`declared_impasses` la rapporte pour toutes les lignes. Aucune de ces fonctions
ne commite : la porte ou l'appelant en décide.

Tick : `run_tick` efface les lignes d'état résolues ou sans app, et commite
ses effacements — chacun journalisé avec son motif ;
`periodic_m2m_heal_tick` l'exécute toutes les
`m2m_autoheal_tick_s` secondes, chaque tour dans une session neuve. Aucune
réparation dans cette livraison.
"""

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Optional

from sqlalchemy import delete, func, select
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.config import get_settings
from app.docker_scanner import docker_scanner
from app.models import ApprovalStatus, Application, M2MHealState, ServiceAccount, utcnow
from app.sa_owner import is_owner_service_account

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
    """Un tour du tick : efface les lignes d'état résolues ou sans app, rend leurs
    slugs ; commite ces effacements en fin de tour, et rien d'autre.

    Résolue : un jeton a été émis pour le compte propriétaire depuis `orphan_since`
    (`_sa_in_use`). Sans app : l'app n'existe plus — sa ligne disparaît à la
    cascade en production, la base de test n'applique pas la clé étrangère.
    Toute autre ligne est laissée telle quelle : les réparations appartiennent à
    la livraison 3. Le commit fait du tick une unité de travail complète : la
    boucle ferme sa session juste après lui.

    `now` est l'instant d'évaluation, sur l'horloge du Hub. Il n'entre pas dans
    la résolution, qui ne dépend que de `last_used_at` et d'`orphan_since` ; les
    réparations et leurs garde-fous de cadence le liront (§ 6.3, § 6.4).

    Chaque ligne effacée est journalisée avec son motif (slug et motif seulement :
    aucun secret, aucune IP) — sans cela, la résolution d'une impasse n'est
    observable qu'en base.
    """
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
