# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""
État persistant des impasses M2M (spec 2026-12-06, § 6.2) : table
`m2m_heal_state` et module `app/m2m_heal.py`.

Une ligne par app : compteur de refus « jeton absent » de la porte de
ré-inscription, horodatages de l'impasse et des réparations. Gardes sur la
migration 073 (idempotente, clé étrangère avec cascade, aucun point-virgule
en commentaire), aller-retour en base du modèle, alimentation au refus (upsert,
`orphan_since` posé une seule fois, horodatages « aware » normalisés),
évaluation pure de l'impasse, branchement dans la porte, puis tick d'une
minute : effacement des états résolus, boucle périodique et sa tâche.
"""
import asyncio
import functools
import logging
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

from app import m2m_heal
from app.auth import create_access_token, get_password_hash
from app.models import ApprovalStatus, Application, ErrorLog, M2MHealState, ServiceAccount, utcnow

MIGRATIONS = Path(__file__).resolve().parents[1] / "migrations"


def test_migration_073_is_idempotent():
    sql = (MIGRATIONS / "073_create_m2m_heal_state.sql").read_text(encoding="utf-8")
    assert "CREATE TABLE IF NOT EXISTS m2m_heal_state (" in sql
    assert "REFERENCES applications(slug) ON DELETE CASCADE" in sql
    assert ";" not in "".join(line for line in sql.splitlines() if line.strip().startswith("--"))


@pytest.mark.asyncio
async def test_state_row_round_trips(async_session):
    async_session.add(Application(name="Guard App", slug="guard-app", api_url="http://localhost:8000"))
    async_session.add(M2MHealState(app_slug="guard-app", refusals=3, last_error="push_denied"))
    await async_session.commit()
    row = (await async_session.execute(select(M2MHealState))).scalar_one()
    assert (row.refusals, row.heal_times, row.last_error) == (3, "[]", "push_denied")


# ===== Alimentation au refus et évaluation (app/m2m_heal.py) =====

OWNER_CLIENT_ID = "sa_guard000000000000000000001"


@functools.cache
def _owner_secret_hash() -> str:
    """Hachage du secret du compte propriétaire, calculé une seule fois (bcrypt : ~250 ms)."""
    return get_password_hash("guard-secret")


@pytest.fixture
async def guard_app(async_session) -> Application:
    """App « guard-app » approuvée et active, compte « SA - Guard App » actif et
    lié, `last_used_at` antérieur à `orphan_since` (à tout refus du test)."""
    return await _seed_guard_app(async_session)


async def _seed_guard_app(db) -> Application:
    """Sème l'app « guard-app » et son compte propriétaire « SA - Guard App », commités."""
    return await _seed_owned_app(db, name="Guard App", slug="guard-app", client_id=OWNER_CLIENT_ID)


async def _seed_owned_app(db, *, name: str, slug: str, client_id: str) -> Application:
    """Sème une app approuvée et active et son compte propriétaire (convention de
    nom : « SA - <nom de l'app> »), commités ; `last_used_at` antérieur à tout refus."""
    app = Application(
        name=name, slug=slug, api_url="http://localhost:8000",
        is_active=True, approval_status=ApprovalStatus.approved,
    )
    owner = ServiceAccount(
        name=f"SA - {name}", client_id=client_id,
        client_secret_hash=_owner_secret_hash(), is_active=True,
        last_used_at=utcnow() - timedelta(hours=1),
    )
    owner.applications.append(app)
    db.add(owner)
    await db.commit()
    return app


async def _owner_last_used(db, at) -> None:
    """Date du dernier jeton émis par le compte propriétaire (`None` : jamais utilisé)."""
    result = await db.execute(select(ServiceAccount).where(ServiceAccount.client_id == OWNER_CLIENT_ID))
    result.scalar_one().last_used_at = at
    await db.commit()


def _owner(app: Application) -> ServiceAccount:
    """Le compte propriétaire de l'app parmi ses comptes liés (nom canonique)."""
    return next(sa for sa in app.service_accounts if sa.name == "SA - Guard App")


async def _refusals(db, count: int, slug: str = "guard-app") -> M2MHealState:
    """`count` refus « jeton absent » espacés de 15 s, commités ; rend la ligne d'état."""
    t0 = utcnow()
    for rank in range(count):
        await m2m_heal.record_refusal(db, slug, "10.42.0.1", now=t0 + timedelta(seconds=15 * rank))
    await db.commit()
    return await m2m_heal.load_state(db, slug)


async def _three_refusals(db) -> M2MHealState:
    return await _refusals(db, 3)


async def _assess(db, settings, mutate=None, refusals: int = 3) -> m2m_heal.ImpasseVerdict:
    """Squelette des cas de non-déclaration : refus, mutation, évaluation.

    `mutate(app, state, now)` dénature la situation sur les objets chargés (en
    mémoire, sans commit : l'évaluation est pure) ; elle peut aussi renvoyer
    l'heure d'évaluation à retenir — sinon `now` vaut l'instant du dernier refus.
    """
    state = await _refusals(db, refusals)
    app = await m2m_heal.load_app_with_sas(db, "guard-app")
    now = state.last_refusal_at
    if mutate is not None:
        now = mutate(app, state, now) or now
    return m2m_heal.assess_impasse(state=state, app=app, now=now, settings=settings)


def _owner_gone(app, state, now):
    """Compte propriétaire renommé : plus aucun compte lié ne répond à la convention de nom."""
    _owner(app).name = "SA - Autre"


def _owner_inactive(app, state, now):
    _owner(app).is_active = False


def _app_not_approved(app, state, now):
    app.approval_status = ApprovalStatus.pending


def _app_workshop(app, state, now):
    app.is_workshop = True


def _app_remote(app, state, now):
    app.is_remote = True


def _owner_in_use(app, state, now):
    """Un jeton a été émis pour le compte propriétaire après `orphan_since`."""
    _owner(app).last_used_at = state.orphan_since + timedelta(seconds=60)


def _refusal_stale(app, state, now):
    """Le dernier refus date de plus d'une heure (3 600 s de vivacité franchies)."""
    return now + timedelta(seconds=3601)


async def _mint(client: AsyncClient, client_id: str, client_secret: str) -> str:
    """Jeton M2M (client_credentials) du compte — la CHAÎNE du jeton, pas la réponse :
    un `Bearer <Response>` est refusé avant la porte (« jeton invalide ») et le
    test de la porte passerait sans l'avoir exercée."""
    mint = await client.post("/api/auth/token", data={
        "grant_type": "client_credentials",
        "client_id": client_id,
        "client_secret": client_secret,
    })
    assert mint.status_code == 200, f"{mint.status_code}: {mint.text}"
    return mint.json()["access_token"]


async def test_record_refusal_counts_and_sets_orphan_once(async_session, guard_app):
    t0 = utcnow()
    await m2m_heal.record_refusal(async_session, "guard-app", "10.42.0.1", now=t0)
    await m2m_heal.record_refusal(async_session, "guard-app", "10.42.0.1", now=t0 + timedelta(seconds=15))
    await m2m_heal.record_refusal(async_session, "guard-app", "10.42.0.1", now=t0 + timedelta(seconds=30))
    row = await m2m_heal.load_state(async_session, "guard-app")
    assert row.refusals == 3
    assert row.orphan_since == t0
    assert row.last_refusal_at == t0 + timedelta(seconds=30)
    assert row.last_refusal_ip == "10.42.0.1"


async def test_record_refusal_refreshes_a_row_already_loaded(async_session, guard_app):
    """L'upsert écrit par le Core : une ligne déjà chargée dans la session — et
    que l'appelant référence encore — est relue, jamais rendue périmée."""
    first = await m2m_heal.record_refusal(async_session, "guard-app", "10.42.0.1")
    assert first.refusals == 1
    assert (await m2m_heal.record_refusal(async_session, "guard-app", "10.42.0.1")).refusals == 2
    assert first.refusals == 2, "la ligne référencée par l'appelant ne doit pas rester périmée"


async def test_record_refusal_is_upsert(guard_app):
    """Trois refus, chacun depuis une session neuve (identity map vide) et commité :
    une seule ligne, compteur exact. La vraie concurrence ne se joue pas sur la
    base de test (une seule connexion) : elle est garantie par l'upsert atomique."""
    from app.database import async_session_maker  # local : la fabrique patchée, jamais la vraie

    for _ in range(3):
        async with async_session_maker() as writer:
            await m2m_heal.record_refusal(writer, "guard-app", "10.42.0.1")
            await writer.commit()
    async with async_session_maker() as reader:
        rows = list((await reader.execute(select(M2MHealState))).scalars().all())
    assert len(rows) == 1 and rows[0].refusals == 3


class _PostgresCaptureDb:
    """Session factice dont le bind se dit PostgreSQL : elle enregistre chaque
    statement que `record_refusal` lui fait exécuter, sans toucher à une base.
    La base de test est SQLite : la branche PostgreSQL ne s'y exécute jamais."""

    def __init__(self):
        self.statements: list = []
        self._bind = SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))

    def get_bind(self):
        return self._bind

    async def execute(self, stmt):
        self.statements.append(stmt)
        return SimpleNamespace(scalar_one_or_none=lambda: None)


async def test_record_refusal_upsert_shape_on_postgresql():
    """Épingle la forme atomique de l'upsert TELLE QUE RENDUE pour PostgreSQL.
    L'incrément est calculé PAR LA BASE, sur la valeur courante de la ligne :
    `refusals = (m2m_heal_state.refusals + 1)` — en SQL réel le `1` est un
    paramètre lié, d'où la lecture des paramètres compilés ; il peut porter un
    cast de type SQL selon la version de SQLAlchemy. `orphan_since` n'est posé
    qu'à l'insertion (COALESCE). L'INSERT fournit toujours `refusals` et
    `heal_times` : la table créée par create_all n'a pas leurs DEFAULT serveur."""
    db = _PostgresCaptureDb()
    await m2m_heal.record_refusal(db, "guard-app", "10.42.0.1", now=datetime(2026, 12, 6, 12, 0))
    [upsert, _relecture] = db.statements

    compiled = upsert.compile(dialect=postgresql.dialect())
    sql = str(compiled)
    assert compiled.params["refusals"] == 1 and compiled.params["heal_times"] == "[]"
    assert "ON CONFLICT (app_slug) DO UPDATE" in sql
    # Le paramètre lié est rendu avec ou sans cast de type SQL selon la version
    # de SQLAlchemy : `%(refusals_1)s` (2.0), `%(refusals_1)s::INTEGER` (2.1, en
    # production comme dans l'image de test).
    increment = re.search(
        r"refusals = \(m2m_heal_state\.refusals \+ %\((\w+)\)s(?:::[A-Za-z_][\w. ]*(?:\([^()]*\))?)?\)",
        sql,
    )
    assert increment, sql
    assert compiled.params[increment.group(1)] == 1
    assert "orphan_since = coalesce(m2m_heal_state.orphan_since, excluded.orphan_since)" in sql


async def test_record_refusal_normalizes_aware_datetime(async_session, guard_app):
    aware = datetime(2026, 12, 6, 1, 0, tzinfo=timezone.utc)
    await m2m_heal.record_refusal(async_session, "guard-app", "10.42.0.1", now=aware)
    row = await m2m_heal.load_state(async_session, "guard-app")
    assert row.orphan_since == datetime(2026, 12, 6, 1, 0) and row.orphan_since.tzinfo is None


async def test_record_refusal_converts_non_utc_aware_datetime(async_session, guard_app):
    """L'instant est converti en UTC, pas seulement dépouillé de son fuseau : la
    base de test (SQLite) ignore un `tzinfo` sans échouer, un fuseau non UTC
    est le seul cas qui distingue les deux."""
    aware = datetime(2026, 12, 6, 3, 0, tzinfo=timezone(timedelta(hours=2)))
    await m2m_heal.record_refusal(async_session, "guard-app", "10.42.0.1", now=aware)
    row = await m2m_heal.load_state(async_session, "guard-app")
    assert row.orphan_since == datetime(2026, 12, 6, 1, 0)


async def test_impasse_declared_after_three_refusals(async_session, settings, guard_app):
    state = await _three_refusals(async_session)
    app = await m2m_heal.load_app_with_sas(async_session, "guard-app")
    verdict = m2m_heal.assess_impasse(state=state, app=app, now=utcnow(), settings=settings)
    assert verdict.declared is True and verdict.reason is None
    assert verdict.owner_sa.name == "SA - Guard App"


async def test_impasse_declared_when_owner_never_minted(async_session, settings, guard_app):
    """`last_used_at` nul (compte jamais utilisé) ne veut pas dire « compte en usage »."""
    await _owner_last_used(async_session, None)
    state = await _three_refusals(async_session)
    app = await m2m_heal.load_app_with_sas(async_session, "guard-app")
    verdict = m2m_heal.assess_impasse(state=state, app=app, now=utcnow(), settings=settings)
    assert verdict.declared is True and verdict.reason is None


async def test_impasse_thresholds_come_from_settings(async_session, settings, guard_app):
    """Les seuils sont lus dans les réglages (`M2M_AUTOHEAL_MIN_REFUSALS`,
    `M2M_AUTOHEAL_LIVENESS_S`), jamais codés dans l'évaluation."""
    state = await _three_refusals(async_session)
    app = await m2m_heal.load_app_with_sas(async_session, "guard-app")

    def assess():
        now = state.last_refusal_at + timedelta(seconds=61)
        return m2m_heal.assess_impasse(state=state, app=app, now=now, settings=settings)

    assert assess().declared is True
    settings.m2m_autoheal_min_refusals = 4
    assert assess().reason == "below_min_refusals"
    settings.m2m_autoheal_min_refusals = 3
    settings.m2m_autoheal_liveness_s = 60
    assert assess().reason == "not_live"


async def test_impasse_reason_below_min_refusals(async_session, settings, guard_app):
    verdict = await _assess(async_session, settings, refusals=2)
    assert verdict.declared is False and verdict.reason == "below_min_refusals"


async def test_impasse_reason_not_live(async_session, settings, guard_app):
    verdict = await _assess(async_session, settings, _refusal_stale)
    assert verdict.declared is False and verdict.reason == "not_live"


async def test_impasse_liveness_is_strict(async_session, settings, guard_app):
    """La vivacité est stricte (spec : le dernier refus date de MOINS de
    `m2m_autoheal_liveness_s`) : un refus vieux d'exactement ce délai n'est plus
    vivant, une seconde de moins l'est encore."""
    state = await _three_refusals(async_session)
    app = await m2m_heal.load_app_with_sas(async_session, "guard-app")

    def verdict(secondes_apres_le_dernier_refus):
        now = state.last_refusal_at + timedelta(seconds=secondes_apres_le_dernier_refus)
        return m2m_heal.assess_impasse(state=state, app=app, now=now, settings=settings)

    assert verdict(settings.m2m_autoheal_liveness_s - 1).declared is True
    assert verdict(settings.m2m_autoheal_liveness_s).reason == "not_live"


async def test_impasse_reason_owner_sa_missing(async_session, settings, guard_app):
    verdict = await _assess(async_session, settings, _owner_gone)
    assert verdict.declared is False and verdict.reason == "owner_sa_missing"


async def test_impasse_reason_owner_sa_inactive(async_session, settings, guard_app):
    verdict = await _assess(async_session, settings, _owner_inactive)
    assert verdict.declared is False and verdict.reason == "owner_sa_inactive"


async def test_impasse_reason_app_not_approved(async_session, settings, guard_app):
    verdict = await _assess(async_session, settings, _app_not_approved)
    assert verdict.declared is False and verdict.reason == "app_not_approved"


async def test_impasse_reason_workshop(async_session, settings, guard_app):
    verdict = await _assess(async_session, settings, _app_workshop)
    assert verdict.declared is False and verdict.reason == "workshop"


async def test_impasse_reason_remote(async_session, settings, guard_app):
    verdict = await _assess(async_session, settings, _app_remote)
    assert verdict.declared is False and verdict.reason == "remote"


async def test_impasse_reason_sa_in_use(async_session, settings, guard_app):
    verdict = await _assess(async_session, settings, _owner_in_use)
    assert verdict.declared is False and verdict.reason == "sa_in_use"


async def test_impasse_reason_is_the_first_unmet_condition(async_session, settings, guard_app):
    """Tout défaille à la fois, puis chaque condition se rétablit à son tour : la
    raison est la PREMIÈRE condition non remplie, dans l'ordre du brief."""
    state = await _refusals(async_session, 2)
    app = await m2m_heal.load_app_with_sas(async_session, "guard-app")
    owner = _owner(app)
    owner.name = "SA - Autre"
    owner.is_active = False
    owner.last_used_at = state.orphan_since + timedelta(seconds=60)
    app.approval_status = ApprovalStatus.pending
    app.is_workshop = True
    app.is_remote = True

    def reason():
        return m2m_heal.assess_impasse(state=state, app=app, now=now, settings=settings).reason

    now = state.last_refusal_at + timedelta(seconds=3601)
    assert reason() == "below_min_refusals"
    state.refusals = 3
    assert reason() == "not_live"
    now = state.last_refusal_at
    assert reason() == "owner_sa_missing"
    owner.name = "SA - Guard App"
    assert reason() == "owner_sa_inactive"
    owner.is_active = True
    assert reason() == "app_not_approved"
    app.approval_status = ApprovalStatus.approved
    assert reason() == "workshop"
    app.is_workshop = False
    assert reason() == "remote"
    app.is_remote = False
    assert reason() == "sa_in_use"
    owner.last_used_at = None
    assert reason() is None


async def test_sparse_refusals_stay_declared(async_session, settings, guard_app):
    t0 = utcnow()
    for offset in (0, 1800, 3600):
        await m2m_heal.record_refusal(async_session, "guard-app", "10.42.0.1", now=t0 + timedelta(seconds=offset))
    app = await m2m_heal.load_app_with_sas(async_session, "guard-app")
    state = await m2m_heal.load_state(async_session, "guard-app")
    verdict = m2m_heal.assess_impasse(state=state, app=app, now=t0 + timedelta(seconds=3660), settings=settings)
    assert verdict.declared is True, "des refus espacés de 30 min doivent encore déclarer l'impasse"


async def test_state_survives_new_session(async_session, guard_app):
    from app.database import async_session_maker  # local : la fabrique patchée, jamais la vraie

    await _three_refusals(async_session)
    async with async_session_maker() as other:
        assert (await m2m_heal.load_state(other, "guard-app")).refusals == 3


async def test_clear_state_removes_row_and_reports(async_session, guard_app):
    await _three_refusals(async_session)
    assert await m2m_heal.clear_state(async_session, "guard-app") is True
    assert await m2m_heal.load_state(async_session, "guard-app") is None
    assert await m2m_heal.clear_state(async_session, "guard-app") is False


@pytest.mark.asyncio
async def test_register_gate_records_refusal_and_commits(client, async_session):
    from app.database import async_session_maker  # local : la fabrique patchée, jamais la vraie

    await _seed_guard_app(async_session)
    with patch("app.routes.apps.is_docker_network_ip", return_value=True):
        response = await client.post("/api/apps/register",
                                     json={"slug": "guard-app", "api_port": 8080, "frontend_port": 3000})
    assert response.status_code == 401
    # Base de test = une seule connexion (StaticPool) : une lecture « d'une autre
    # session » y voit aussi ce qui n'est pas commité. La preuve du commit tient
    # ici : la transaction ouverte par la porte est fermée.
    assert not async_session.in_transaction(), "la porte doit committer avant de lever le 401"
    async with async_session_maker() as other:
        assert (await m2m_heal.load_state(other, "guard-app")).refusals == 1


@pytest.mark.parametrize("echec", ["record_refusal", "commit"])
@pytest.mark.asyncio
async def test_register_gate_keeps_401_when_state_cannot_be_written(
    client, async_session, caplog, echec
):
    """Un refus de sécurité ne dépend pas de la tenue de l'état : `record_refusal`
    ou son commit en échec rend quand même le 401, avec le slug de l'app dans
    `error_logs`. Sans cette garde, l'exception traversait la porte : un 500 à
    la place du 401, et une ligne d'erreur sans slug (la pile part dans
    `error_logs`). Cas réel sous PostgreSQL : app supprimée entre le SELECT et
    l'INSERT → violation de clé étrangère."""
    await _seed_guard_app(async_session)
    erreur = RuntimeError("base indisponible")
    casser = (
        patch.object(m2m_heal, "record_refusal", AsyncMock(side_effect=erreur))
        if echec == "record_refusal"
        else patch.object(async_session, "commit", AsyncMock(side_effect=erreur))
    )
    with patch("app.routes.apps.is_docker_network_ip", return_value=True), casser, \
            caplog.at_level(logging.WARNING, logger="app.routes.apps"):
        response = await client.post("/api/apps/register",
                                     json={"slug": "guard-app", "api_port": 8080, "frontend_port": 3000})

    assert response.status_code == 401
    assert response.json()["detail"] == "Token M2M requis pour réinscrire cette application"
    # Lu AVANT toute autre requête de ce test : chacune rouvre une transaction
    # sur la session partagée. La preuve du rollback tient ici : la transaction
    # avortée par la porte est fermée.
    assert not async_session.in_transaction(), "la transaction avortée doit être fermée"
    logs = list((await async_session.execute(select(ErrorLog))).scalars().all())
    assert [(log.error_code, log.source_app_slug) for log in logs] == [(401, "guard-app")]
    assert await m2m_heal.load_state(async_session, "guard-app") is None
    avertissements = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("guard-app" in message and "base indisponible" in message for message in avertissements), (
        "l'échec d'écriture de l'état doit être journalisé, avec le slug"
    )


@pytest.mark.asyncio
async def test_register_gate_keeps_401_even_when_rollback_fails(client, async_session, caplog):
    """Le rollback est dans son propre `try` : lui aussi en échec, il ne remplace
    pas davantage le 401. La transaction reste alors ouverte sur la session de la
    porte — `get_db` la ferme en fin de requête ; les deux échecs sont journalisés."""
    await _seed_guard_app(async_session)

    async def rollback_impossible(self):
        raise RuntimeError("rollback impossible")

    with patch("app.routes.apps.is_docker_network_ip", return_value=True), \
            patch.object(m2m_heal, "record_refusal", AsyncMock(side_effect=RuntimeError("base indisponible"))), \
            patch.object(AsyncSession, "rollback", rollback_impossible), \
            caplog.at_level(logging.WARNING, logger="app.routes.apps"):
        response = await client.post("/api/apps/register",
                                     json={"slug": "guard-app", "api_port": 8080, "frontend_port": 3000})

    assert response.status_code == 401
    logs = list((await async_session.execute(select(ErrorLog))).scalars().all())
    assert [(log.error_code, log.source_app_slug) for log in logs] == [(401, "guard-app")]
    assert await m2m_heal.load_state(async_session, "guard-app") is None
    avertissements = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("rollback impossible" in message for message in avertissements)
    assert any("base indisponible" in message for message in avertissements)


@pytest.mark.asyncio
async def test_gate_ignores_non_owner_token_refusal(client, async_session):
    await _seed_guard_app(async_session)
    deputy = ServiceAccount(name="SA - Deputy", client_id="sa_deputy0000000000000000000001",
                            client_secret_hash=get_password_hash("deputy-secret"), is_active=True)
    deputy.applications.append(await m2m_heal.load_app_with_sas(async_session, "guard-app"))
    async_session.add(deputy)
    await async_session.commit()
    token = await _mint(client, deputy.client_id, "deputy-secret")      # POST /api/auth/token (client_credentials)
    with patch("app.routes.apps.is_docker_network_ip", return_value=True):
        response = await client.post("/api/apps/register",
                                     json={"slug": "guard-app", "api_port": 8080, "frontend_port": 3000},
                                     headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 401
    # 401 de la PORTE (jeton valide, compte non propriétaire), pas celui du helper « jeton invalide »
    assert response.json()["detail"] == "Token M2M requis pour réinscrire cette application"
    assert await m2m_heal.load_state(async_session, "guard-app") is None


@pytest.mark.parametrize("jeton", ["invalide", "expire"])
@pytest.mark.asyncio
async def test_gate_ignores_invalid_token_refusal(client, async_session, jeton):
    """Garde : le refus « Token M2M invalide ou expiré » — jeton présent mais
    invalide (helper `_service_account_from_m2m_token`, avant la porte) —
    n'alimente pas l'état. La spec (§ 6.2) ne compte que les refus « jeton
    absent » : une requête qui présente un jeton, même invalide ou périmé,
    n'atteste pas un secret perdu."""
    await _seed_guard_app(async_session)
    if jeton == "expire":
        bearer, _, _ = create_access_token(OWNER_CLIENT_ID, apps={},
                                           expires_delta=timedelta(seconds=-60), is_service_account=True)
    else:
        bearer = "ce-jeton-est-invalide"

    with patch("app.routes.apps.is_docker_network_ip", return_value=True):
        response = await client.post("/api/apps/register",
                                     json={"slug": "guard-app", "api_port": 8080, "frontend_port": 3000},
                                     headers={"Authorization": f"Bearer {bearer}"})

    assert response.status_code == 401
    # Le 401 du HELPER, pas celui de la porte (« jeton absent » ou « non propriétaire »)
    assert response.json()["detail"] == "Token M2M invalide ou expiré"
    assert await m2m_heal.load_state(async_session, "guard-app") is None


async def test_declared_impasses_returns_minutes(async_session, settings, guard_app):
    await _three_refusals(async_session)
    minutes = await m2m_heal.declared_impasses(async_session, now=utcnow() + timedelta(minutes=12))
    assert set(minutes) == {"guard-app"} and 11.9 < minutes["guard-app"] < 12.1


async def test_declared_impasses_ignores_existing_app_that_is_not_in_impasse(async_session, settings, guard_app):
    """Le filtre « lignes dont l'impasse est déclarée » : une app qui existe
    mais n'est pas en impasse (2 refus, sous le seuil de 3) est absente du
    résultat — à côté d'une app déclarée, pour prouver que c'est le filtre qui
    l'écarte et non un résultat vide."""
    await _seed_owned_app(async_session, name="Quiet App", slug="quiet-app",
                          client_id="sa_quiet0000000000000000000001")
    await _refusals(async_session, 2, slug="quiet-app")
    await _three_refusals(async_session)
    assert set(await m2m_heal.declared_impasses(async_session)) == {"guard-app"}


async def test_declared_impasses_ignores_rows_of_missing_apps(async_session):
    """Ligne d'état d'une app qui n'existe plus (la base de test n'applique pas
    la clé étrangère) : ignorée, jamais comptée comme impasse."""
    await _three_refusals(async_session)
    assert await m2m_heal.declared_impasses(async_session) == {}


# ===== Tick d'une minute (app/m2m_heal.py) =====
# Les tests du tick sèment l'app « guard-app » et son compte propriétaire
# (`guard_app`) : sans eux la base de test n'a ni app ni compte, et le tick
# traiterait la ligne d'état comme celle d'une app supprimée.

async def test_tick_clears_resolved_state(async_session, guard_app):
    await _three_refusals(async_session)
    await _owner_last_used(async_session, utcnow() + timedelta(seconds=60))
    assert await m2m_heal.run_tick(async_session, now=utcnow() + timedelta(seconds=120)) == ["guard-app"]
    assert await m2m_heal.load_state(async_session, "guard-app") is None


async def test_tick_keeps_unresolved_state(async_session, guard_app):
    await _three_refusals(async_session)
    assert await m2m_heal.run_tick(async_session, now=utcnow() + timedelta(seconds=120)) == []
    assert (await m2m_heal.load_state(async_session, "guard-app")).refusals == 3


async def test_tick_deletes_rows_of_deleted_apps(async_session, guard_app):
    await _three_refusals(async_session)
    app = await m2m_heal.load_app_with_sas(async_session, "guard-app")
    await async_session.delete(app)
    await async_session.commit()
    assert await m2m_heal.run_tick(async_session) == ["guard-app"]
    assert await m2m_heal.load_state(async_session, "guard-app") is None


# ----- Tâche du tick : start_m2m_heal_task / stop_m2m_heal_task -----
# `stop_m2m_heal_task()` conserve la référence de la tâche annulée. La fixture
# autouse ci-dessous remet donc le module au repos autour de CHAQUE test de ce
# fichier : son résultat ne dépend ni de l'ordre d'exécution ni du worker xdist
# sur lequel il tombe.

async def _reset_m2m_heal_task():
    """Remet le module du tick au repos : annule et attend toute tâche vivante
    — aucune ne survit au test, la boucle d'événements est de portée session —
    puis remet la référence `m2m_heal._task` à `None`."""
    task, m2m_heal._task = m2m_heal._task, None
    if task is not None and not task.done():
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


@pytest.fixture(autouse=True)
async def _isolated_m2m_heal_task():
    """Isole l'état du module du tick, test par test, dans les deux sens."""
    await _reset_m2m_heal_task()
    yield
    await _reset_m2m_heal_task()


@pytest.mark.asyncio
async def test_start_task_disabled_when_interval_is_zero(settings):
    settings.m2m_autoheal_tick_s = 0
    m2m_heal.start_m2m_heal_task()
    assert m2m_heal._task is None


@pytest.mark.asyncio
async def test_start_task_creates_and_stop_cancels(settings):
    settings.m2m_autoheal_tick_s = 60
    m2m_heal.start_m2m_heal_task()
    try:
        assert m2m_heal._task is not None and not m2m_heal._task.done()
    finally:
        m2m_heal.stop_m2m_heal_task()
    # Task.cancel() ne termine la tâche qu'au tour de boucle suivant : on rend
    # la main à la boucle (portée session) avant de lire `done()`.
    await asyncio.sleep(0)
    assert m2m_heal._task.done()


async def test_tick_keeps_state_when_owner_never_minted(async_session, guard_app):
    """`last_used_at` nul (compte propriétaire jamais utilisé) n'est pas une
    résolution : un jeton doit avoir été émis depuis `orphan_since`."""
    await _owner_last_used(async_session, None)
    await _three_refusals(async_session)
    assert await m2m_heal.run_tick(async_session) == []
    assert (await m2m_heal.load_state(async_session, "guard-app")).refusals == 3


async def test_tick_keeps_state_when_owner_sa_is_missing(async_session, guard_app):
    """App existante sans compte propriétaire (renommé : plus aucun compte lié ne
    répond à la convention de nom) : on ne peut plus dire si un jeton l'a délivré,
    la ligne d'état est conservée — elle n'est effacée que sur résolution avérée
    ou app supprimée."""
    app = await m2m_heal.load_app_with_sas(async_session, "guard-app")
    _owner(app).name = "SA - Autre"
    await async_session.commit()
    await _three_refusals(async_session)
    assert await m2m_heal.run_tick(async_session) == []
    assert (await m2m_heal.load_state(async_session, "guard-app")).refusals == 3


async def test_tick_commits_the_rows_it_clears(async_session, guard_app):
    """Le tick est l'unité de travail : la boucle ferme sa session juste après
    lui, un effacement non commité serait perdu — et l'alerte jamais ré-armée.
    Preuve par la transaction fermée en sortie de tour : la base de test n'a
    qu'une connexion partagée, une relecture « d'une autre session » y verrait
    aussi ce qui n'est pas commité."""
    await _three_refusals(async_session)
    await _owner_last_used(async_session, utcnow() + timedelta(seconds=60))
    assert await m2m_heal.run_tick(async_session) == ["guard-app"]
    assert not async_session.in_transaction(), "le tick doit committer ses effacements"


async def test_tick_logs_each_cleared_row_with_its_reason(async_session, guard_app, caplog):
    """Chaque ligne effacée laisse une trace dans le journal — le slug et son
    motif : « jeton émis par le compte propriétaire » ou « application supprimée ».
    Sans elle, la résolution d'une impasse n'est observable qu'en base. Ni secret
    ni IP (l'adresse du dernier refus ne figure pas dans le journal) ; une ligne
    conservée ne produit rien."""
    await _seed_owned_app(async_session, name="Gone App", slug="gone-app",
                          client_id="sa_gone0000000000000000000001")
    await _refusals(async_session, 2, slug="gone-app")
    await _seed_owned_app(async_session, name="Quiet App", slug="quiet-app",
                          client_id="sa_quiet0000000000000000000001")
    await _refusals(async_session, 2, slug="quiet-app")
    await _three_refusals(async_session)
    await _owner_last_used(async_session, utcnow() + timedelta(seconds=60))
    gone = await m2m_heal.load_app_with_sas(async_session, "gone-app")
    await async_session.delete(gone)
    await async_session.commit()

    with caplog.at_level(logging.INFO, logger="app.m2m_heal"):
        assert await m2m_heal.run_tick(async_session) == ["gone-app", "guard-app"]

    assert await m2m_heal.load_state(async_session, "quiet-app") is not None
    traces = [r.getMessage() for r in caplog.records
              if r.name == "app.m2m_heal" and r.levelno == logging.INFO]
    assert len(traces) == 2, "une ligne de journal par ligne d'état effacée"
    assert any("'guard-app'" in t and "jeton émis par le compte propriétaire" in t for t in traces), traces
    assert any("'gone-app'" in t and "application supprimée" in t for t in traces), traces
    assert not any("quiet-app" in t for t in traces), "une ligne conservée ne se journalise pas"
    messages = [r.getMessage() for r in caplog.records]
    assert not any("10.42.0.1" in m or "guard-secret" in m for m in messages), "ni IP ni secret dans le journal"


def _cancel_tick_after(monkeypatch, calls: int) -> list:
    """Remplace `asyncio.sleep` : n'attend pas, note chaque délai demandé et
    lève `CancelledError` — l'annulation du lifespan — au `calls`-ième appel."""
    sleeps: list = []

    async def sleep(delay):
        sleeps.append(delay)
        if len(sleeps) >= calls:
            raise asyncio.CancelledError

    monkeypatch.setattr(asyncio, "sleep", sleep)
    return sleeps


async def test_periodic_tick_clears_resolved_state_through_its_own_sessions(monkeypatch, async_session, guard_app):
    """La boucle attend `m2m_autoheal_tick_s` secondes entre deux tours et ouvre
    à chacun une session neuve — `async_session_maker` résolu à l'exécution,
    jamais la fabrique de production liée à l'import. L'annulation pendant
    l'attente l'arrête proprement."""
    await _three_refusals(async_session)
    await _owner_last_used(async_session, utcnow() + timedelta(seconds=60))
    sleeps = _cancel_tick_after(monkeypatch, calls=3)
    await m2m_heal.periodic_m2m_heal_tick()
    assert sleeps == [60, 60, 60]
    assert await m2m_heal.load_state(async_session, "guard-app") is None


async def test_periodic_tick_warns_then_slows_down_on_error(monkeypatch, settings, caplog):
    """Un tour en échec ne tue pas la boucle : warning, attente de 60 s, reprise
    au rythme du tick. `run_tick` est remplacé par un tour qui échoue une fois."""
    settings.m2m_autoheal_tick_s = 5
    rounds = []

    async def failing_once(db, *, now=None):
        rounds.append(db)
        if len(rounds) == 1:
            raise RuntimeError("base indisponible")
        return []

    monkeypatch.setattr(m2m_heal, "run_tick", failing_once)
    sleeps = _cancel_tick_after(monkeypatch, calls=5)
    with caplog.at_level(logging.WARNING, logger="app.m2m_heal"):
        await m2m_heal.periodic_m2m_heal_tick()
    assert len(rounds) == 3, "la boucle a repris après l'échec du premier tour"
    assert len({id(db) for db in rounds}) == 3, "un tour, une session"
    assert sleeps == [5, 60, 5, 5, 5]
    assert any(
        "base indisponible" in r.getMessage() for r in caplog.records if r.levelno == logging.WARNING
    )


@pytest.mark.asyncio
async def test_start_task_disabled_returns_nothing(settings):
    """Tick désactivé : aucune tâche à annuler à l'extinction — un démarrage ne
    crée rien et `stop_m2m_heal_task()` est sans effet, même sur la référence à
    une tâche déjà terminée qu'on aurait laissée dans le module."""
    finished = asyncio.get_running_loop().create_task(asyncio.sleep(0))
    await finished
    m2m_heal._task = finished
    settings.m2m_autoheal_tick_s = 0
    assert m2m_heal.start_m2m_heal_task() is None
    m2m_heal.stop_m2m_heal_task()
    assert m2m_heal._task is finished


@pytest.mark.asyncio
async def test_start_task_returns_the_task_and_starts_once(settings):
    """Le lifespan garde la tâche rendue pour l'annuler à l'extinction ; un
    second démarrage ne crée rien tant que la tâche vivante est la même."""
    settings.m2m_autoheal_tick_s = 60
    try:
        task = m2m_heal.start_m2m_heal_task()
        assert task is m2m_heal._task and not task.done()
        assert m2m_heal.start_m2m_heal_task() is task
    finally:
        m2m_heal.stop_m2m_heal_task()
    await asyncio.sleep(0)
    assert m2m_heal._task.done()
