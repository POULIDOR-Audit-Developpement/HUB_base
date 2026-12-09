# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Tests du miroir des jobs du moteur de mise à jour (app/update_jobs_mirror.py).

La source de vérité d'un job est le journal de l'hôte ; le miroir en recopie
chaque vue (GET /jobs?compact=1, démon simulé sous respx — patron
test_update_engine.py) dans la table `update_jobs`, que l'UI relit sans
jamais parler au moteur :

- upsert : première vue d'un job inconnu → ligne `origin="cli"` ; la ligne
  d'un job soumis depuis l'UI (origin="ui", tâche 7) garde son origine ;
- horodatages ISO *aware* du moteur (`datetime.now(timezone.utc)
  .isoformat()`, suffixe +00:00) → datetime naïf UTC (asyncpg refuse un
  aware sur TIMESTAMP WITHOUT TIME ZONE) ;
- started_at / finished_at ne sont pas dans la vue : déduits de updated_at
  à la première vue hors file et à celle du verdict, jamais écrasés ;
- verdict terminal → audit `update_job_finished` UNE fois par job ;
- moteur injoignable ou hors contrat (EngineUnreachable / EngineError) →
  état inconnu : aucune ligne modifiée, {"unreachable": True}.
"""
from datetime import datetime

import httpx
import respx
from sqlalchemy import select

from app.models import AuditLog, UpdateJob
from app.update_engine import EngineClient
from app.update_jobs_mirror import job_from_view, poll_delay, sync_once

ENGINE_HOST = "http://test-engine:8778"
TOKEN = "token-secret-123"

JOB_ID = "20261209-073000-app-exemple-app-ab12"

# Horodatages : à gauche l'ISO *aware* que le moteur écrit, à droite
# l'équivalent naïf UTC attendu dans le miroir (l'horloge du Hub).
ISO_T0 = "2026-12-09T07:30:00+00:00"
ISO_T1 = "2026-12-09T07:31:00+00:00"
ISO_T2 = "2026-12-09T07:32:00+00:00"
T0 = datetime(2026, 12, 9, 7, 30, 0)
T1 = datetime(2026, 12, 9, 7, 31, 0)
T2 = datetime(2026, 12, 9, 7, 32, 0)


def _client() -> EngineClient:
    return EngineClient(ENGINE_HOST, TOKEN)


def _view(**overrides) -> dict:
    """Une vue compacte du moteur (GET /jobs?compact=1, sans log_tail ni
    started_at/finished_at : la vue n'en porte pas)."""
    view = {
        "id": JOB_ID,
        "kind": "app",
        "subject": "exemple-app",
        "state": "running",
        "step": "switch",
        "request": {"mode": "update"},
        "plan": None,
        "verdict": None,
        "versions": {"from": "1.0.0", "to": "1.1.0"},
        "timings": {},
        "switch_started": True,
        "created_at": ISO_T0,
        "updated_at": ISO_T1,
    }
    view.update(overrides)
    return view


def _mock_jobs(mock, views: list[dict]):
    return mock.get(f"{ENGINE_HOST}/jobs").respond(200, json={"jobs": views})


async def _audits(async_session) -> list:
    result = await async_session.execute(
        select(AuditLog).where(AuditLog.action == "update_job_finished")
        .order_by(AuditLog.id))
    return list(result.scalars().all())


# ── job_from_view (pur) ─────────────────────────────────────────────────────


def test_job_from_view_converts_aware_timestamps():
    """Horodatages ISO *aware* du moteur → datetime naïf UTC : asyncpg
    refuse un aware sur une colonne TIMESTAMP (DataError). started_at et
    finished_at sont déduits de updated_at, absents de la vue."""
    row = job_from_view(_view(
        created_at="2026-12-09T09:30:00+02:00",   # décalage non UTC : 07:30 UTC
        updated_at="2026-12-09T07:31:00Z",        # suffixe Z : 07:31 UTC
        state="succeeded",
        verdict={"reason": "ok"},
    ))
    assert row["created_at"] == T0
    assert row["updated_at"] == T1
    assert row["created_at"].tzinfo is None
    assert row["updated_at"].tzinfo is None
    # Vue dans un état terminal : début et fin datés des vues correspondantes.
    assert row["started_at"] == T1
    assert row["finished_at"] == T1
    assert row["mode"] == "update"  # request.mode de la vue
    # Vue sans `request` : mode inconnu, pas d'erreur.
    bare = job_from_view({"id": JOB_ID, "kind": "hub", "subject": "hub",
                          "state": "queued"})
    assert bare["mode"] is None
    assert bare["started_at"] is None  # encore en file : pas de début
    assert bare["finished_at"] is None


# ── sync_once ───────────────────────────────────────────────────────────────


async def test_mirror_skips_a_stateless_view_without_losing_the_pass(
        async_session, caplog):
    """Vue moteur sans `state` (hors contrat — le moteur n'écrit jamais ça) :
    IGNORÉE explicitement (warning, aucune ligne à état vide — la colonne est
    NOT NULL et un état vide ne serait ni actif ni terminal), le tour reste
    intact : pas d'exception, les vues saines du même passage sont miroirées,
    le commit a lieu. (Fix mineurs 09/12 : l'INSERT échouait et perdait le
    tour.)"""
    with respx.mock(assert_all_called=False) as mock:
        _mock_jobs(mock, [{"id": "20261209-090000-app-sansetat-e01c"},   # sans state ni kind
                          _view()])
        result = await sync_once(_client(), async_session)
    assert result == {"upserted": 1, "finished": []}, "seule la vue saine compte"
    assert await async_session.get(
        UpdateJob, "20261209-090000-app-sansetat-e01c") is None, \
        "aucune ligne à état vide dans le miroir"
    assert await async_session.get(UpdateJob, JOB_ID) is not None
    assert any("hors contrat" in record.getMessage()
               for record in caplog.records), "l'écart est journalisé"


async def test_mirror_upserts_views(async_session):
    """Création puis mise à jour d'état : la vue est recopiée colonne par
    colonne, horodatages convertis, started_at posé à la première vue hors
    file, finished_at à celle du verdict."""
    with respx.mock(assert_all_called=False) as mock:
        route = _mock_jobs(mock, [_view()])
        result = await sync_once(_client(), async_session)
    assert route.calls.last.request.url.params["compact"] == "1"
    assert result == {"upserted": 1, "finished": []}

    row = await async_session.get(UpdateJob, JOB_ID)
    assert row.kind == "app"
    assert row.subject == "exemple-app"
    assert row.state == "running"
    assert row.step == "switch"
    assert row.mode == "update"
    assert row.switch_started is True
    assert row.versions == {"from": "1.0.0", "to": "1.1.0"}
    assert row.created_at == T0
    assert row.updated_at == T1
    assert row.started_at == T1   # première vue dans un état ≠ queued
    assert row.finished_at is None

    with respx.mock(assert_all_called=False) as mock:
        _mock_jobs(mock, [_view(state="failed", verdict={"reason": "échec du step switch"},
                                updated_at=ISO_T2)])
        result = await sync_once(_client(), async_session)
    assert result == {"upserted": 1, "finished": [JOB_ID]}
    row = await async_session.get(UpdateJob, JOB_ID)
    assert row.state == "failed"
    assert row.verdict == {"reason": "échec du step switch"}
    assert row.started_at == T1   # ne bouge jamais une fois posé
    assert row.finished_at == T2


async def test_mirror_discovers_cli_job(async_session):
    """Première vue d'un job inconnu du miroir : ligne créée, origin="cli"
    (soumis hors UI — hubctl direct sur l'hôte)."""
    with respx.mock(assert_all_called=False) as mock:
        _mock_jobs(mock, [_view(state="queued", step=None, switch_started=False)])
        result = await sync_once(_client(), async_session)
    assert result == {"upserted": 1, "finished": []}
    row = await async_session.get(UpdateJob, JOB_ID)
    assert row.origin == "cli"
    assert row.state == "queued"
    assert row.started_at is None


async def test_mirror_keeps_ui_origin_for_submitted_job(async_session):
    """Job soumis depuis l'UI (proxy, tâche 7) : la ligne origin="ui" existe
    déjà, le miroir ne l'écrase pas — ni son triggered_by."""
    async_session.add(UpdateJob(
        id=JOB_ID, kind="app", subject="exemple-app", state="queued",
        origin="ui", triggered_by="admin"))
    await async_session.commit()

    with respx.mock(assert_all_called=False) as mock:
        _mock_jobs(mock, [_view()])
        result = await sync_once(_client(), async_session)
    assert result == {"upserted": 1, "finished": []}
    row = await async_session.get(UpdateJob, JOB_ID)
    assert row.origin == "ui"
    assert row.triggered_by == "admin"
    # Le reste de la vue est bien appliqué.
    assert row.state == "running"


async def test_mirror_audits_verdict_once(async_session):
    """Une seule ligne d'audit `update_job_finished` par job : émise à la
    transition vers l'état terminal, jamais re-émise au poll suivant."""
    with respx.mock(assert_all_called=False) as mock:
        _mock_jobs(mock, [_view()])
        await sync_once(_client(), async_session)
    assert await _audits(async_session) == []

    with respx.mock(assert_all_called=False) as mock:
        _mock_jobs(mock, [_view(state="failed", verdict={"reason": "échec du step switch"},
                                updated_at=ISO_T2)])
        result = await sync_once(_client(), async_session)
    assert result["finished"] == [JOB_ID]
    audits = await _audits(async_session)
    assert len(audits) == 1
    assert audits[0].target == "exemple-app"
    assert audits[0].details == "app failed échec du step switch"
    assert audits[0].user_id is None  # action système, pas un admin

    # Poll suivant, même vue terminale : verdict déjà reflété, pas de
    # seconde ligne.
    with respx.mock(assert_all_called=False) as mock:
        _mock_jobs(mock, [_view(state="failed", verdict={"reason": "échec du step switch"},
                                updated_at=ISO_T2)])
        result = await sync_once(_client(), async_session)
    assert result["finished"] == []
    assert len(await _audits(async_session)) == 1


async def test_mirror_keeps_rows_when_engine_unreachable(async_session):
    """Moteur injoignable (ou réponse hors contrat) : l'état du moteur est
    inconnu — aucune ligne modifiée, aucun audit, {"unreachable": True}."""
    async_session.add(UpdateJob(
        id=JOB_ID, kind="app", subject="exemple-app", state="running",
        origin="ui", triggered_by="admin"))
    await async_session.commit()

    with respx.mock(assert_all_called=False) as mock:
        mock.route(host="test-engine").mock(
            side_effect=httpx.ConnectError("Connection refused"))
        result = await sync_once(_client(), async_session)
    assert result == {"unreachable": True}
    row = await async_session.get(UpdateJob, JOB_ID)
    assert row.state == "running"   # inchangée
    assert await _audits(async_session) == []

    # Réponse hors contrat (502) : EngineError — même renonciation.
    with respx.mock(assert_all_called=False) as mock:
        mock.get(f"{ENGINE_HOST}/jobs").respond(502, json={"detail": "boom"})
        result = await sync_once(_client(), async_session)
    assert result == {"unreachable": True}
    row = await async_session.get(UpdateJob, JOB_ID)
    assert row.state == "running"
    assert await _audits(async_session) == []


async def test_mirror_resumes_after_restart_and_audits_verdict(async_session):
    """Reprise après redémarrage : des lignes actives en base (le Hub était
    arrêté pendant la bascule), un nouveau processus relance le miroir, le
    moteur rend le verdict — la transition est détectée et auditée une fois."""
    # Avant l'arrêt : le miroir connaissait la bascule en cours.
    async_session.add(UpdateJob(
        id=JOB_ID, kind="app", subject="exemple-app", state="running",
        step="switch", origin="cli", started_at=T1))
    await async_session.commit()

    # Nouveau processus : sessions neuves, le moteur a rendu le verdict
    # pendant l'indisponibilité du Hub.
    with respx.mock(assert_all_called=False) as mock:
        _mock_jobs(mock, [_view(state="succeeded", verdict={"reason": "bascule réussie"},
                                step=None, updated_at=ISO_T2)])
        result = await sync_once(_client(), async_session)
    assert result == {"upserted": 1, "finished": [JOB_ID]}
    row = await async_session.get(UpdateJob, JOB_ID)
    assert row.state == "succeeded"
    assert row.started_at == T1   # conservé : posé avant le redémarrage
    assert row.finished_at == T2
    audits = await _audits(async_session)
    assert len(audits) == 1
    assert audits[0].details == "app succeeded bascule réussie"


# ── Cadence ─────────────────────────────────────────────────────────────────


def test_poll_delay_active_and_idle(settings):
    """Cadence : rapprochée tant qu'un job miroiré est non terminal
    (suivi d'une bascule en cours), distendue sinon (découverte d'un job
    soumis au CLI)."""
    assert poll_delay(True, settings) == settings.update_engine_poll_active_s
    assert poll_delay(False, settings) == settings.update_engine_poll_idle_s
