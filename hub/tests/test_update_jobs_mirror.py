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
- verdict terminal OU entrée dans blocked_host_step → UNE notification aux
  admins actifs par job (drapeau `notified`) : UserMessage système persisté
  (flush AVANT la diffusion SSE, pattern github_token_monitor) ; exceptions
  attrapées — la notification ne casse jamais le miroir ;
- restore_point / rollback_tags rendus par le moteur : miroirés (le retour
  manuel, tâche 3, les lit) ;
- jobs `kind=rollback` (retour manuel, tâche 1) : miroirés COMME LES
  AUTRES — subject = le composant, plan = le manifeste du point de
  restauration stocké tel quel, origin/triggered_by jamais écrasés, request
  lu sans en asserter la forme ; un rollback n'altère jamais
  `last_deployment` (routes/apps.py filtre kind="app") ;
- moteur injoignable ou hors contrat (EngineUnreachable / EngineError) →
  état inconnu : aucune ligne modifiée, {"unreachable": True}.
"""
from datetime import datetime, timedelta

import httpx
import respx
from sqlalchemy import select

from app import database as db_module
from app.models import AuditLog, UpdateJob, User, UserMessage
from app.update_engine import EngineClient
from app.update_jobs_mirror import (
    _notifying_transition,
    job_from_view,
    poll_delay,
    sync_once,
    verdict_notification,
)

ENGINE_HOST = "http://test-engine:8778"
TOKEN = "token-secret-123"

JOB_ID = "20261209-073000-app-exemple-app-ab12"

# Un retour manuel (livraison 4, tâche 3) : le job kind="rollback" soumis
# pour le sujet, avec le job d'origine en `restore_of`.
ROLLBACK_ID = "20261209-100000-rollback-exemple-app-rb01"

# Le manifeste du point de restauration : le `plan` rendu par le moteur
# pour un retour manuel (le contenu du manifest.json du point conservé).
MANIFEST = {
    "job": JOB_ID,
    "subject": "exemple-app",
    "version": "1.1.0",
    "images": ["exemple-app:1.0.0", "exemple-app:rollback-ab12"],
}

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


def _rollback_view(**overrides) -> dict:
    """La vue compacte d'un retour manuel de « exemple-app » (tâche 1) :
    `subject` reste le composant ; la demande stockée porte EN PLUS
    l'identité de l'origine (ajoutée par le démon) — sa forme exacte n'est
    JAMAIS assumée par le miroir, ici sans `mode`."""
    view = _view(
        id=ROLLBACK_ID, kind="rollback", subject="exemple-app",
        state="running", step="rollback",
        request={"restore_of": JOB_ID,
                 "origin": {"compose_project": "exemple-app"}},
        plan=MANIFEST,
        versions={"from": "1.1.0", "to": "1.0.0"},
    )
    view.update(overrides)
    return view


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


def test_job_from_view_maps_restore_point_and_rollback_tags():
    """Le chemin du manifeste du point de restauration et les étiquettes de
    retour arrière rendus par le moteur sont miroirés (le retour manuel,
    tâche 3, les lit dans la ligne) ; absents de la vue (moteur antérieur à
    la livraison 4) → None, jamais d'erreur."""
    row = job_from_view(_view(
        state="succeeded", step=None, verdict={"reason": "ok"},
        restore_point="/var/lib/hubctl/restore/"
                      "20261209-073000-app-exemple-app-ab12/manifest.json",
        rollback_tags=["exemple-app:1.0.0", "exemple-app:rollback-ab12"],
    ))
    assert row["restore_point"].endswith("manifest.json")
    assert row["rollback_tags"] == ["exemple-app:1.0.0", "exemple-app:rollback-ab12"]
    bare = job_from_view(_view())
    assert bare["restore_point"] is None
    assert bare["rollback_tags"] is None


# ── verdict_notification (pur) ──────────────────────────────────────────────


class _Row:
    """Une ligne du miroir minimale pour la fonction pure (aucune base)."""

    def __init__(self, **overrides):
        self.id = JOB_ID
        self.kind = "app"
        self.subject = "exemple-app"
        self.state = "succeeded"
        self.mode = "update"
        self.verdict = {"reason": "ok"}
        self.versions = {"from": "1.0.0", "to": "1.1.0"}
        self.__dict__.update(overrides)


def test_verdict_notification_wording_per_verdict():
    """Rédactions sobres par verdict (livraison 4 — présentées en revue) :
    réussite → info (le vocabulaire des messages n'a pas de « success » :
    VALID_PRIORITIES = info|warning|urgent, routes/messages.py) ; échec et
    retour arrière raté → urgent avec le remède rendu par la vue ; retour
    arrière et étape hôte → warning ; annulation → info. À défaut de remède
    dans la vue, le même secours que la vue atelier (« sudo ./install.sh »).
    Un état hors vocabulaire reste muet (None)."""
    ok = verdict_notification(_Row(), {})
    assert ok["priority"] == "info"
    assert ok["title"] == "Mise à jour de « exemple-app » réussie"
    assert "1.1.0" in ok["body"]

    installed = verdict_notification(_Row(mode="install"), {})
    assert installed["priority"] == "info"
    assert installed["title"] == "Installation de « exemple-app » réussie"

    failed = verdict_notification(
        _Row(state="failed", verdict={"reason": "échec du build"}),
        {"remedy": "relancez le job après correction"})
    assert failed["priority"] == "urgent"
    assert "échec du build" in failed["body"]
    assert "relancez le job après correction" in failed["body"]

    rollback_failed = verdict_notification(
        _Row(state="rollback_failed", verdict={"reason": "volume manquant"}),
        {"remedy": "restaurez le point manuellement"})
    assert rollback_failed["priority"] == "urgent"
    assert "volume manquant" in rollback_failed["body"]
    assert "restaurez le point manuellement" in rollback_failed["body"]

    rolled_back = verdict_notification(
        _Row(state="rolled_back", verdict={"reason": "santé ko"}), {})
    assert rolled_back["priority"] == "warning"

    # Un retour MANUEL du Hub (kind="rollback", subject="hub") se nomme
    # « du Hub » comme un job kind=hub — le libellé suit le SUJET, jamais
    # le kind (livraison 5) : le titre disait « pour « hub » » avec le
    # sujet brut, le body parlait de « l'application ».
    hub_rolled_back = verdict_notification(
        _Row(kind="rollback", subject="hub", state="rolled_back"), {})
    assert hub_rolled_back["priority"] == "warning"
    assert hub_rolled_back["title"] == "Retour arrière du Hub effectué"
    assert ("le Hub a été restauré dans son état précédent"
            in hub_rolled_back["body"])

    hub_rollback_failed = verdict_notification(
        _Row(kind="rollback", subject="hub", state="rollback_failed"), {})
    assert hub_rollback_failed["priority"] == "urgent"
    assert hub_rollback_failed["title"] == "Retour arrière du Hub en échec"

    cancelled = verdict_notification(_Row(state="cancelled", verdict={}), {})
    assert cancelled["priority"] == "info"

    blocked = verdict_notification(
        _Row(state="blocked_host_step", verdict=None),
        {"remedy": "sudo ./install.sh --unit exemple.service"})
    assert blocked["priority"] == "warning"
    assert "sudo ./install.sh --unit exemple.service" in blocked["body"]

    fallback = verdict_notification(
        _Row(state="blocked_host_step", verdict=None), {})
    assert fallback["priority"] == "warning"
    assert "sudo ./install.sh" in fallback["body"]

    assert verdict_notification(_Row(state="running", verdict=None), {}) is None


def test_verdict_notification_titles_truncated_and_hub_named():
    """Titre tronqué à 200 (pattern alert_checker) ; un job du Hub se nomme
    « Hub » et pointe la vue Hub, une app la vue des applications."""
    assert len(verdict_notification(_Row(subject="x" * 300), {})["title"]) == 200

    hub = verdict_notification(_Row(kind="hub", subject="hub"), {})
    assert "Hub" in hub["title"]
    assert hub["action_url"] == "/admin-hub"
    app_notification = verdict_notification(_Row(), {})
    assert app_notification["action_url"] == "/admin-apps"
    # Un retour manuel de sujet hub (kind=rollback) pointe la vue Hub —
    # le lien suit le sujet, jamais le kind (revue finale) : le fixer sur
    # /admin-apps (« Voir l'application ») pour un sujet sans fiche était
    # un cul-de-sac de plus du retour hub.
    hub_rollback = verdict_notification(_Row(kind="rollback", subject="hub",
                                             verdict={"reason": "ok"}), {})
    assert hub_rollback["action_url"] == "/admin-hub"
    assert hub_rollback["action_label"] == "Voir le Hub"
    # Un retour manuel d'app reste sur la vue des applications.
    app_rollback = verdict_notification(_Row(kind="rollback", verdict=None),
                                        {})
    assert app_rollback["action_url"] == "/admin-apps"


def test_notifying_transitions():
    """Les transitions qui qualifient une notification : tout verdict
    terminal depuis un état non terminal, et l'entrée dans
    blocked_host_step (état ACTIF, détectée contre l'état en base — même
    mécanique que l'audit). Le séjour dans blocked_host_step, sa sortie et
    les transitions entre états actifs ne notifient pas ; une ligne déjà
    terminale (relue au poll suivant) non plus."""
    assert _notifying_transition("running", "succeeded")
    assert _notifying_transition("queued", "failed")
    assert _notifying_transition(None, "succeeded")   # job découvert déjà verdicté
    assert _notifying_transition("running", "blocked_host_step")
    assert _notifying_transition("awaiting_approval", "blocked_host_step")
    assert not _notifying_transition("blocked_host_step", "blocked_host_step")  # séjour
    assert not _notifying_transition("blocked_host_step", "running")  # sortie
    assert not _notifying_transition("running", "rolling_back")
    assert not _notifying_transition("succeeded", "failed")  # déjà terminal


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


async def test_rollback_job_mirrored(async_session):
    """Un job kind="rollback" (retour manuel, tâche 1) est miroiré COMME
    LES AUTRES — aucune distinction : `subject` reste le composant, le
    `plan` (le manifeste du point de restauration rendu par le moteur) est
    stocké tel quel, `origin`/`triggered_by` posés à la soumission (202 du
    proxy, tâche 3) ne sont jamais écrasés, et l'audit et la notification
    de verdict suivent le chemin commun. La demande d'un rollback d'app
    porte en plus l'identité de l'origine (ajoutée par le démon) : la vue
    est lue sans JAMAIS asserter la forme de `request` — `mode` absent →
    colonne vide, rien n'est inventé."""
    await _admin(async_session, "admin")
    # Le 202 de POST /apps/{slug}/rollback a déjà posé la ligne miroir.
    async_session.add(UpdateJob(
        id=ROLLBACK_ID, kind="rollback", subject="exemple-app",
        state="queued", origin="ui", triggered_by="admin"))
    await async_session.commit()

    with respx.mock(assert_all_called=False) as mock:
        route = _mock_jobs(mock, [_rollback_view()])
        result = await sync_once(_client(), async_session)
    assert route.calls.last.request.url.params["compact"] == "1"
    assert result == {"upserted": 1, "finished": []}
    row = await async_session.get(UpdateJob, ROLLBACK_ID)
    assert row.kind == "rollback"
    assert row.subject == "exemple-app"  # le composant, conservé tel quel
    assert row.plan == MANIFEST          # le manifeste, stocké tel quel
    assert row.origin == "ui"            # jamais écrasé par le miroir
    assert row.triggered_by == "admin"
    assert row.mode is None              # request lu sans en asserter la forme
    assert row.versions == {"from": "1.1.0", "to": "1.0.0"}
    assert row.started_at == T1          # déductions communes (vue ≠ queued)

    # Verdict du chemin manuel (tâche 1) : les états terminaux existants.
    final = _rollback_view(
        state="rolled_back", step=None,
        verdict={"reason": "rolled_back",
                 "detail": "retour manuel depuis la mise à jour " + JOB_ID,
                 "from_version": "1.1.0", "to_version": "1.0.0"},
        restore_point=f"/var/lib/hubctl/restore/{JOB_ID}/manifest.json",
        rollback_tags=["exemple-app:1.0.0", "exemple-app:rollback-ab12"],
        updated_at=ISO_T2,
    )
    with respx.mock(assert_all_called=False) as mock:
        _mock_jobs(mock, [final])
        result = await sync_once(_client(), async_session)
    assert result == {"upserted": 1, "finished": [ROLLBACK_ID]}
    row = await async_session.get(UpdateJob, ROLLBACK_ID)
    assert row.state == "rolled_back"
    assert row.restore_point.endswith("manifest.json")
    assert row.rollback_tags == ["exemple-app:1.0.0", "exemple-app:rollback-ab12"]
    assert row.finished_at == T2

    # Le chemin commun : l'audit une fois, la notification « comme les
    # autres » (rolled_back → warning, la vue des applications en lien).
    audits = await _audits(async_session)
    assert len(audits) == 1
    assert audits[0].target == "exemple-app"
    # Format commun <kind> <state> <reason> : kind="rollback" et
    # state=reason="rolled_back" — redondant à lire, jamais spécialisé.
    assert audits[0].details == "rollback rolled_back rolled_back"
    msgs = await _messages(async_session)
    assert len(msgs) == 1
    assert msgs[0].priority == "warning"
    assert "Retour arrière" in msgs[0].title
    assert msgs[0].action_url == "/admin-apps"


async def test_rollback_does_not_alter_last_deployment(async_session):
    """Un retour manuel (kind="rollback") est HORS `last_deployment` :
    `_load_last_deployments` (routes/apps.py) ne retient que le dernier job
    kind="app" TERMINAL du sujet — le champ reflète la dernière MISE À
    JOUR, jamais un rollback (contrat front inchangé). Le filtre `kind`
    est le garant : les mêmes lignes soumises kind="app" DEVIENDRAIENT le
    dernier déploiement affiché « failed » — le test épingle le filtre
    lui-même."""
    from app.routes.apps import _load_last_deployments

    base = datetime(2026, 12, 9, 8, 0, 0)

    async def _job(subject, kind, state, offset, jid):
        async_session.add(UpdateJob(
            id=jid, kind=kind, subject=subject, state=state,
            created_at=base + offset, updated_at=base + offset,
            finished_at=base + offset))

    # appf : mise à jour réussie (08h) puis retour manuel réussi (09h,
    # PLUS RÉCENT — état rolled_back du chemin manuel, tâche 1) : le
    # dernier déploiement reste la mise à jour réussie.
    await _job("appf", "app", "succeeded", timedelta(0),
               "20261209-080000-app-appf-af01")
    await _job("appf", "rollback", "rolled_back", timedelta(hours=1),
               "20261209-090000-rollback-appf-af02")
    # apph : retour manuel EN ÉCHEC (rollback_failed) — hors filtre aussi.
    await _job("apph", "app", "succeeded", timedelta(0),
               "20261209-080000-app-apph-ah01")
    await _job("apph", "rollback", "rollback_failed", timedelta(hours=1),
               "20261209-090000-rollback-apph-ah02")
    # appg : les MÊMES lignes qu'appf, le retour soumis kind="app" — il
    # DEVIENDRAIT le dernier déploiement affiché « failed » : seul le
    # filtre `kind` tient le rollback hors du champ.
    await _job("appg", "app", "succeeded", timedelta(0),
               "20261209-080000-app-appg-ag01")
    await _job("appg", "app", "rolled_back", timedelta(hours=1),
               "20261209-090000-app-appg-ag02")
    await async_session.commit()

    last = await _load_last_deployments(async_session)
    assert last["appf"] == {"status": "success", "finished_at": base}
    assert last["apph"] == {"status": "success", "finished_at": base}
    assert last["appg"] == {"status": "failed",
                            "finished_at": base + timedelta(hours=1)}


# ── Notifications de verdict (livraison 4, tâche 2) ─────────────────────────


async def _admin(async_session, username, *, is_admin=True, is_active=True) -> User:
    """Un utilisateur de test (même forme que la fixture admin_user)."""
    user = User(username=username, email=f"{username}@hub.test",
                hashed_password="test", is_active=is_active, is_admin=is_admin)
    async_session.add(user)
    await async_session.commit()
    await async_session.refresh(user)
    return user


async def _messages(async_session) -> list[UserMessage]:
    result = await async_session.execute(select(UserMessage).order_by(UserMessage.id))
    return list(result.scalars().all())


async def test_verdict_notification_emitted_once(async_session):
    """Verdict terminal : UNE notification par admin actif — jamais re-émise
    au poll suivant (drapeau `notified` posé à la transition, comme l'audit)."""
    admin = await _admin(async_session, "admin")
    with respx.mock(assert_all_called=False) as mock:
        _mock_jobs(mock, [_view()])
        await sync_once(_client(), async_session)
    assert await _messages(async_session) == []

    with respx.mock(assert_all_called=False) as mock:
        _mock_jobs(mock, [_view(state="failed", verdict={"reason": "échec du step switch"},
                                updated_at=ISO_T2)])
        result = await sync_once(_client(), async_session)
    assert result == {"upserted": 1, "finished": [JOB_ID]}
    msgs = await _messages(async_session)
    assert len(msgs) == 1
    assert msgs[0].target_user_id == admin.id
    assert msgs[0].priority == "urgent"
    row = await async_session.get(UpdateJob, JOB_ID)
    assert row.notified is True

    # Poll suivant, même vue terminale : aucune notification de plus.
    with respx.mock(assert_all_called=False) as mock:
        _mock_jobs(mock, [_view(state="failed", verdict={"reason": "échec du step switch"},
                                updated_at=ISO_T2)])
        await sync_once(_client(), async_session)
    assert len(await _messages(async_session)) == 1


async def test_notification_payload_and_admins(async_session, monkeypatch):
    """Un UserMessage système par admin ACTIF uniquement (ni les simples
    utilisateurs, ni les admins désactivés), aux champs conformes au payload
    pur de `verdict_notification` — et l'id PERSISTÉ qui part dans le SSE
    (pattern github_token_monitor : db.add + flush AVANT la diffusion,
    incident 09/11/2026 : sans id persisté le front retombe sur un id
    inventé et rappelle /read avec)."""
    admin = await _admin(async_session, "admin")
    await _admin(async_session, "lecteur", is_admin=False)
    await _admin(async_session, "fantome", is_active=False)

    sse: list[tuple[int, dict]] = []

    async def _capture(user_id, message_data):
        sse.append((user_id, message_data))

    monkeypatch.setattr("app.routes.messages._send_user_message_sse", _capture)

    with respx.mock(assert_all_called=False) as mock:
        _mock_jobs(mock, [_view()])
        await sync_once(_client(), async_session)

    final_view = _view(state="succeeded", step=None,
                       verdict={"reason": "bascule réussie"}, updated_at=ISO_T2)
    with respx.mock(assert_all_called=False) as mock:
        _mock_jobs(mock, [final_view])
        await sync_once(_client(), async_session)

    msgs = await _messages(async_session)
    assert [m.target_user_id for m in msgs] == [admin.id]
    msg = msgs[0]
    row = await async_session.get(UpdateJob, JOB_ID)
    payload = verdict_notification(row, final_view)
    assert msg.sender_type == "system"
    assert (msg.priority, msg.title, msg.body) == \
        (payload["priority"], payload["title"], payload["body"])
    assert (msg.action_url, msg.action_label) == \
        (payload["action_url"], payload["action_label"])
    # SSE : une seule diffusion, à l'admin, avec l'id du message persisté.
    assert len(sse) == 1
    assert sse[0][0] == admin.id
    assert sse[0][1]["id"] == msg.id


async def test_blocked_host_step_notifies_with_remedy(async_session):
    """Entrée dans blocked_host_step (état ACTIF — détection contre l'état
    en base, même mécanique que l'audit) : les admins sont alertés avec le
    remède rendu par la vue. Le séjour dans l'état et le verdict ultérieur
    ne notifient pas une seconde fois : une seule notification par job
    (drapeau `notified`, cf. plan)."""
    await _admin(async_session, "admin")
    blocked = _view(state="blocked_host_step", step="host_steps",
                    switch_started=False, verdict=None,
                    remedy="sudo ./install.sh --unit exemple.service")
    with respx.mock(assert_all_called=False) as mock:
        _mock_jobs(mock, [blocked])
        await sync_once(_client(), async_session)

    msgs = await _messages(async_session)
    assert len(msgs) == 1
    assert msgs[0].priority == "warning"
    assert "sudo ./install.sh --unit exemple.service" in msgs[0].body
    assert "Recontrôler" in msgs[0].body
    row = await async_session.get(UpdateJob, JOB_ID)
    assert row.state == "blocked_host_step"
    assert row.notified is True

    # Séjour dans l'état : aucun doublon au poll suivant.
    with respx.mock(assert_all_called=False) as mock:
        _mock_jobs(mock, [blocked])
        await sync_once(_client(), async_session)
    assert len(await _messages(async_session)) == 1

    # Verdict ensuite : le drapeau est déjà posé — une seule notification
    # par job (conséquence du plan, présentée en revue).
    with respx.mock(assert_all_called=False) as mock:
        _mock_jobs(mock, [_view(state="succeeded", step=None, verdict=None,
                                updated_at=ISO_T2)])
        await sync_once(_client(), async_session)
    assert len(await _messages(async_session)) == 1


async def test_notification_failure_does_not_break_mirror(async_session, monkeypatch):
    """La notification ne casse JAMAIS le miroir : une erreur au cœur de la
    notification (SSE, base — ici le helper lui-même explose) laisse
    sync_once se terminer, la ligne à jour et le commit entier."""
    await _admin(async_session, "admin")

    async def boom(db, notification):
        raise RuntimeError("diffusion impossible")

    monkeypatch.setattr("app.update_jobs_mirror._notify_update_job_status", boom)

    with respx.mock(assert_all_called=False) as mock:
        _mock_jobs(mock, [_view()])
        await sync_once(_client(), async_session)

    with respx.mock(assert_all_called=False) as mock:
        _mock_jobs(mock, [_view(state="failed", verdict={"reason": "échec du step switch"},
                                updated_at=ISO_T2)])
        result = await sync_once(_client(), async_session)  # ne lève PAS

    assert result == {"upserted": 1, "finished": [JOB_ID]}
    row = await async_session.get(UpdateJob, JOB_ID)
    assert row.state == "failed"
    assert row.notified is True  # marquée tentée : jamais de double envoi
    assert await _messages(async_session) == []
    # Le commit est passé : la ligne est relue par une session neuve.
    async with db_module.async_session_maker() as reader:
        reread = await reader.get(UpdateJob, JOB_ID)
        assert reread.state == "failed"
        assert reread.notified is True


async def test_sse_failure_keeps_messages_persisted(async_session, monkeypatch):
    """Une diffusion SSE perdue n'entame ni les messages déjà persistés ni
    le miroir (exceptions SSE avalées dans le helper, comme chez le
    moniteur du token GitHub)."""
    await _admin(async_session, "admin")

    async def boom(user_id, message_data):
        raise RuntimeError("SSE down")

    monkeypatch.setattr("app.routes.messages._send_user_message_sse", boom)
    with respx.mock(assert_all_called=False) as mock:
        _mock_jobs(mock, [_view(state="failed", verdict={"reason": "échec"},
                                updated_at=ISO_T2)])
        result = await sync_once(_client(), async_session)
    assert result == {"upserted": 1, "finished": [JOB_ID]}
    assert len(await _messages(async_session)) == 1


# ── Cadence ─────────────────────────────────────────────────────────────────


def test_poll_delay_active_and_idle(settings):
    """Cadence : rapprochée tant qu'un job miroiré est non terminal
    (suivi d'une bascule en cours), distendue sinon (découverte d'un job
    soumis au CLI)."""
    assert poll_delay(True, settings) == settings.update_engine_poll_active_s
    assert poll_delay(False, settings) == settings.update_engine_poll_idle_s
