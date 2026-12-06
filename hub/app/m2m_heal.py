# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""État persistant des impasses M2M (spec 2026-12-06, § 6.2) : une ligne par app.

Alimentation : chaque refus « jeton absent » de la porte de ré-inscription
(`routes/apps.py`) appelle `record_refusal`. Évaluation : `assess_impasse`,
pure, lit la ligne d'état et l'app (ses comptes de service chargés) ;
`declared_impasses` la rapporte pour toutes les lignes. Aucune fonction ne
commite : la porte, le tick ou l'appelant en décide.
"""

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import delete, func, select
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.config import get_settings
from app.models import ApprovalStatus, Application, M2MHealState, ServiceAccount, utcnow
from app.sa_owner import is_owner_service_account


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
    if state.last_refusal_at is None or (now - state.last_refusal_at).total_seconds() > settings.m2m_autoheal_liveness_s:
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
