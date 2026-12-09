# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Tests du client HTTP du moteur de mise à jour (app/update_engine.py).

hub-api parle au démon hôte `hubctl update --serve` (settings.
update_service_url, :8778) par ce client : un httpx.AsyncClient NEUF par
appel (patron routes/system_update.py), jeton X-Atelier-Token du fichier
atelier — réutilisé, cf. _read_atelier_token — sur tout sauf /health.
Contrat du démon (plan du 09/12, livraison 3, tâche 2) simulé sous respx,
sans moteur réel :

- lectures (santé, jobs, événements, journal, source) → 200 attendu, la vue
  du démon ; les enveloppes `{"jobs": […]}` et `{"events": […]}` sont
  déballées en listes ;
- actions (soumission, approbation, recheck/resume/cancel) → (status,
  body) TELS QUELS pour 200/202/400/409 (passthrough strict : la shape est
  décidée par le moteur, le Hub ne la déduit pas) ;
- moteur injoignable (connexion refusée, timeout) → EngineUnreachable ;
  tout autre code, réponse illisible → EngineError(status, body) ;
- AUCUNE ligne de journal ne contient un corps de requête : le PAT du
  réglage Source ne voyage que dans le corps de PUT /source (ni URL, ni
  en-tête, ni journal, même au niveau DEBUG).
"""
import inspect
import json
import logging
import secrets
import traceback
from pathlib import Path

import httpx
import pytest
import respx
import yaml

from app.update_engine import (
    EngineClient,
    EngineError,
    EngineUnreachable,
    get_engine,
)
from app import update_engine
from app.config import Settings, get_settings

ENGINE_HOST = "http://test-engine:8778"
TOKEN = "token-secret-123"
# Marqueurs lisibles : la moindre fuite dans un journal saute aux yeux.
PAT = "ghp_PAT-MARQUEUR-jamais-dans-un-journal-0123456789abcdef"
CORPS_MARQUEUR = "CORPS-REQUETE-MARQUEUR-0123456789abcdef"

HUB_BASE = Path(__file__).resolve().parents[2]

_ENGINE_VARS = ("UPDATE_ENGINE_POLL_ACTIVE_S",
                "UPDATE_ENGINE_POLL_IDLE_S",
                "UPDATE_ENGINE_TIMEOUT")


def _engine() -> EngineClient:
    return EngineClient(ENGINE_HOST, TOKEN)


def _sent_body(request: httpx.Request) -> dict:
    return json.loads(request.content)


def _spy_client(monkeypatch, captured: list) -> None:
    """Capture le kwarg `timeout` de chaque httpx.AsyncClient construit
    (patron test_proxy_timeout_follows_setting : respx ne simule pas les
    timeouts sur transport mocké)."""
    real_client = httpx.AsyncClient

    class SpyAsyncClient(real_client):
        def __init__(self, *args, **kwargs):
            captured.append(kwargs.get("timeout"))
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", SpyAsyncClient)


def _no_marker_in_logs(caplog, marker: str) -> None:
    """Le marqueur n'est dans aucune ligne de journal — texte formaté ni
    état brut des enregistrements (un corps peut rester caché dans les
    args d'un enregistrement sans apparaître au format du Hub)."""
    assert caplog.records, "le test ne capture aucun journal : preuve nulle"
    assert marker not in caplog.text
    assert all(marker not in repr(record.__dict__)
               for record in caplog.records)


# ── Soumission ──────────────────────────────────────────────────────────────

async def test_create_job_sends_token_and_body():
    """POST /jobs : jeton transmis, corps = drapeaux + demande de
    transaction ; 202 rend (202, corps du moteur) tel quel."""
    submitted = {"job": {"id": "20261209-073000-app-demo-ab12",
                         "state": "queued"}}
    with respx.mock(assert_all_called=False) as mock:
        route = mock.post(f"{ENGINE_HOST}/jobs").respond(202, json=submitted)
        status, body = await _engine().create_job(
            "app", "demo",
            request={"mode": "update", "identity": {"folder": "Demo"}})
    assert (status, body) == (202, submitted)
    sent = route.calls.last.request
    assert sent.headers["X-Atelier-Token"] == TOKEN
    assert sent.headers["content-type"] == "application/json"
    assert _sent_body(sent) == {
        "kind": "app", "subject": "demo",
        "dry_run": False, "auto_approve": False,
        "mode": "update", "identity": {"folder": "Demo"}}


async def test_create_job_explicit_flags_win_over_request():
    """Les arguments font foi sur toute clé homonyme de `request`.

    Même règle que le démon (les drapeaux sont rangés au premier niveau de
    la demande) : une demande qui porterait `dry_run`/`auto_approve` ne
    peut pas contourner la valeur décidée par la route (pas d'auto-
    approbation depuis l'UI)."""
    with respx.mock(assert_all_called=False) as mock:
        route = mock.post(f"{ENGINE_HOST}/jobs").respond(
            202, json={"job": {"state": "queued"}})
        await _engine().create_job(
            "app", "demo", dry_run=True,
            request={"mode": "install", "dry_run": False,
                     "auto_approve": True, "kind": "hub",
                     "subject": "piraté"})
    assert _sent_body(route.calls.last.request) == {
        "kind": "app", "subject": "demo",
        "dry_run": True, "auto_approve": False, "mode": "install"}


async def test_create_job_409_returns_status_and_body():
    """409 (un job est déjà en cours) → (409, corps) sans exception : la
    route proxy le rend tel quel (jamais de 500 masqué)."""
    conflict = {"detail": "un job est déjà en cours",
                "job": {"id": "j0", "state": "running"}}
    with respx.mock(assert_all_called=False) as mock:
        mock.post(f"{ENGINE_HOST}/jobs").respond(409, json=conflict)
        status, body = await _engine().create_job("app", "demo")
    assert status == 409
    assert body == conflict


async def test_create_job_400_returns_status_and_body():
    """400 (demande invalide, secret refusé) → (400, corps)."""
    refused = {"erreur": "valeurs refusées : clé secrète"}
    with respx.mock(assert_all_called=False) as mock:
        mock.post(f"{ENGINE_HOST}/jobs").respond(400, json=refused)
        status, body = await _engine().create_job("app", "demo")
    assert (status, body) == (400, refused)


# ── Transitions d'attente ───────────────────────────────────────────────────

async def test_approve_sends_values_body():
    """POST /jobs/<id>/approve : corps exactement {"values": {…}}."""
    approved = {"id": "j1", "state": "awaiting_approval",
                "request": {"approved": True}}
    with respx.mock(assert_all_called=False) as mock:
        route = mock.post(f"{ENGINE_HOST}/jobs/j1/approve").respond(
            200, json=approved)
        status, body = await _engine().approve("j1", {"API_PORT": "8100"})
    assert (status, body) == (200, approved)
    sent = route.calls.last.request
    assert sent.headers["X-Atelier-Token"] == TOKEN
    assert _sent_body(sent) == {"values": {"API_PORT": "8100"}}


@pytest.mark.parametrize("action", ["recheck", "resume", "cancel"])
async def test_transitions_post_to_their_path(action):
    """recheck/resume/cancel : POST sans paramètre sur leur chemin propre
    (objet JSON vide) ; le corps du moteur rendu tel quel."""
    view = {"id": "j1", "state": "blocked_host_step"}
    with respx.mock(assert_all_called=False) as mock:
        route = mock.post(f"{ENGINE_HOST}/jobs/j1/{action}").respond(
            200, json=view)
        status, body = await getattr(_engine(), action)("j1")
    assert (status, body) == (200, view)
    sent = route.calls.last.request
    assert sent.method == "POST"
    assert sent.url.path == f"/jobs/j1/{action}"
    assert sent.url.query == b""
    assert sent.headers["X-Atelier-Token"] == TOKEN
    assert _sent_body(sent) == {}


async def test_cancel_409_returns_status_and_body():
    """409 (job en cours : annulation impossible) → (409, corps)."""
    refused = {"detail": "job en cours : annulation impossible"}
    with respx.mock(assert_all_called=False) as mock:
        mock.post(f"{ENGINE_HOST}/jobs/j1/cancel").respond(409, json=refused)
        assert await _engine().cancel("j1") == (409, refused)


# ── Lectures ────────────────────────────────────────────────────────────────

async def test_health_omits_token_header():
    """GET /health est SANS auth (liveness publique) : aucun jeton envoyé."""
    with respx.mock(assert_all_called=False) as mock:
        route = mock.get(f"{ENGINE_HOST}/health").respond(
            200, json={"service": "update-agent", "ok": True,
                       "engine": "0.31.0", "job_active": False})
        health = await _engine().health()
    assert health["ok"] is True
    assert "X-Atelier-Token" not in route.calls.last.request.headers


async def test_list_jobs_compact_query():
    """GET /jobs?compact=1 par défaut (vues sans log_tail) ; la liste est
    déballée ; un filtre faux n'est pas envoyé."""
    views = [{"id": "j1", "state": "running"}, {"id": "j0", "state": "queued"}]
    with respx.mock(assert_all_called=False) as mock:
        route = mock.get(f"{ENGINE_HOST}/jobs").respond(
            200, json={"jobs": views})
        engine = _engine()
        assert await engine.list_jobs() == views
        assert await engine.list_jobs(active=True, compact=True) == views
        assert await engine.list_jobs(active=True, compact=False) == views
        assert await engine.list_jobs(compact=False) == views
    queries = [dict(call.request.url.params) for call in route.calls]
    assert queries == [{"compact": "1"},
                       {"active": "1", "compact": "1"},
                       {"active": "1"},
                       {}]
    assert all(c.request.headers["X-Atelier-Token"] == TOKEN
               for c in route.calls)


async def test_get_job_reads_view():
    view = {"id": "j1", "state": "succeeded", "log_tail": ["ok"]}
    with respx.mock(assert_all_called=False) as mock:
        route = mock.get(f"{ENGINE_HOST}/jobs/j1").respond(200, json=view)
        assert await _engine().get_job("j1") == view
    assert route.calls.last.request.url.query == b""


async def test_events_unwraps_list_and_sends_after():
    """GET /jobs/<id>/events?after=<seq> → la liste « events » seule."""
    events = [{"seq": 4, "step": "build"}, {"seq": 5, "step": "switch"}]
    with respx.mock(assert_all_called=False) as mock:
        route = mock.get(f"{ENGINE_HOST}/jobs/j1/events").respond(
            200, json={"events": events})
        assert await _engine().events("j1", after=3) == events
        assert await _engine().events("j1") == events
    assert [dict(c.request.url.params) for c in route.calls] == [
        {"after": "3"}, {"after": "0"}]


async def test_log_tail_sends_step_and_offset():
    """GET /jobs/<id>/log?step=&offset= : `step` est omis quand il n'est
    pas demandé (le moteur lit alors l'étape courante), `offset` toujours
    envoyé."""
    page = {"step": "build", "offset": 40, "next_offset": 55,
            "lines": ["…"]}
    with respx.mock(assert_all_called=False) as mock:
        route = mock.get(f"{ENGINE_HOST}/jobs/j1/log").respond(200, json=page)
        assert await _engine().log_tail("j1", step="build", offset=40) == page
        assert await _engine().log_tail("j1") == page
    assert [dict(c.request.url.params) for c in route.calls] == [
        {"step": "build", "offset": "40"}, {"offset": "0"}]


async def test_job_id_stays_one_path_segment():
    """Un identifiant hostile ne déforme ni le chemin ni la requête."""
    with respx.mock(assert_all_called=False) as mock:
        route = mock.route(host="test-engine")
        route.respond(200, json={})
        await _engine().get_job("j1/../source?x=1#z")
    assert (route.calls.last.request.url.raw_path
            == b"/jobs/j1%2F..%2Fsource%3Fx%3D1%23z")


async def test_real_job_id_is_left_untouched():
    """L'identifiant réel d'un job (YYYYMMDD-HHMMSS-<kind>-<subject>-<hex>)
    n'est pas altéré par l'encodage du segment."""
    job_id = "20261209-073000-app-demo_app-1.ab12"
    with respx.mock(assert_all_called=False) as mock:
        route = mock.get(f"{ENGINE_HOST}/jobs/{job_id}/events").respond(
            200, json={"events": []})
        assert await _engine().events(job_id) == []
    assert route.calls.last.request.url.path == f"/jobs/{job_id}/events"


async def test_get_source_returns_view():
    view = {"url": "https://github.com/org/repo.git", "pat_set": True}
    with respx.mock(assert_all_called=False) as mock:
        route = mock.get(f"{ENGINE_HOST}/source").respond(200, json=view)
        assert await _engine().get_source() == view
    assert route.calls.last.request.headers["X-Atelier-Token"] == TOKEN


# ── Réglage « Source » : le PAT ne voyage que dans le corps ─────────────────

async def test_set_source_sends_pat_only_in_body(caplog):
    """PUT /source : le PAT est dans le corps — et NULLE PART ailleurs.

    Ni dans l'URL, ni dans un en-tête, ni dans AUCUNE ligne de journal
    (capturée au niveau DEBUG, état brut des enregistrements compris).
    """
    caplog.set_level(logging.DEBUG)
    url = "https://github.com/org/repo.git"
    view = {"url": url, "pat_set": True}
    with respx.mock(assert_all_called=False) as mock:
        route = mock.put(f"{ENGINE_HOST}/source").respond(200, json=view)
        result = await _engine().set_source(url=url, pat=PAT)
    assert result == view
    sent = route.calls.last.request
    assert sent.method == "PUT"
    assert _sent_body(sent) == {"url": url, "pat": PAT}
    assert PAT not in str(sent.url)
    assert all(PAT not in value for value in sent.headers.values())
    _no_marker_in_logs(caplog, PAT)


async def test_set_source_omits_unchanged_fields():
    """`None` = inchangé : la clé est OMISE (jamais de null explicite) ;
    `pat=""` (suppression du fichier hôte) est bien envoyé."""
    view = {"url": "", "pat_set": False}
    url = "https://github.com/org/repo.git"
    with respx.mock(assert_all_called=False) as mock:
        route = mock.put(f"{ENGINE_HOST}/source").respond(200, json=view)
        engine = _engine()
        await engine.set_source(url=url, pat=PAT)
        await engine.set_source(url=url, pat=None)
        await engine.set_source(url=None, pat="")
        await engine.set_source(url=None, pat=None)
    assert [_sent_body(c.request) for c in route.calls] == [
        {"url": url, "pat": PAT}, {"url": url}, {"pat": ""}, {}]


async def test_set_source_400_keeps_status_and_body():
    """400 du moteur (URL invalide, PAT mal formé) → EngineError(400,
    corps) : code et corps restent disponibles pour le passthrough."""
    refused = {"erreur": "url invalide : HTTPS sans identifiants attendu"}
    with respx.mock(assert_all_called=False) as mock:
        mock.put(f"{ENGINE_HOST}/source").respond(400, json=refused)
        with pytest.raises(EngineError) as exc:
            await _engine().set_source(url="ftp://x/y.git", pat=None)
    assert (exc.value.status, exc.value.body) == (400, refused)


@pytest.mark.parametrize("status, body", [
    pytest.param(404, {"erreur": "route inconnue"}, id="404-moteur-ancien"),
    pytest.param(500, {"erreur": "OSError"}, id="500"),
])
async def test_set_source_unexpected_status_raises_engine_error(status, body):
    with respx.mock(assert_all_called=False) as mock:
        mock.put(f"{ENGINE_HOST}/source").respond(status, json=body)
        with pytest.raises(EngineError) as exc:
            await _engine().set_source(url=None, pat=PAT)
    assert (exc.value.status, exc.value.body) == (status, body)


# ── Moteur injoignable ──────────────────────────────────────────────────────

_READ_CALLS = [
    pytest.param(lambda c: c.health(), id="health"),
    pytest.param(lambda c: c.list_jobs(), id="list_jobs"),
    pytest.param(lambda c: c.get_job("j1"), id="get_job"),
    pytest.param(lambda c: c.events("j1"), id="events"),
    pytest.param(lambda c: c.log_tail("j1"), id="log_tail"),
    pytest.param(lambda c: c.get_source(), id="get_source"),
]
_ACTION_CALLS = [
    pytest.param(lambda c: c.create_job("app", "demo"), id="create_job"),
    pytest.param(lambda c: c.approve("j1", {"A": "1"}), id="approve"),
    pytest.param(lambda c: c.recheck("j1"), id="recheck"),
    pytest.param(lambda c: c.resume("j1"), id="resume"),
    pytest.param(lambda c: c.cancel("j1"), id="cancel"),
    pytest.param(lambda c: c.set_source(url=None, pat=PAT), id="set_source"),
]
_ALL_CALLS = _READ_CALLS + _ACTION_CALLS


@pytest.mark.parametrize("call", _ALL_CALLS)
async def test_connect_error_raises_unreachable(call):
    """Connexion refusée (démon arrêté) → EngineUnreachable, jamais un
    code ni un corps inventé — sur les 12 méthodes."""
    with respx.mock(assert_all_called=False) as mock:
        mock.route(host="test-engine").mock(
            side_effect=httpx.ConnectError("Connection refused"))
        with pytest.raises(EngineUnreachable):
            await call(_engine())


@pytest.mark.parametrize("error", [
    pytest.param(httpx.ReadTimeout("timed out"), id="read"),
    pytest.param(httpx.ConnectTimeout("timed out"), id="connect"),
    pytest.param(httpx.PoolTimeout("Timed out waiting for pool"), id="pool"),
])
@pytest.mark.parametrize("call", [
    pytest.param(lambda c: c.list_jobs(), id="list_jobs"),
    pytest.param(lambda c: c.create_job("app", "demo"), id="create_job"),
])
async def test_timeout_raises_unreachable(call, error):
    with respx.mock(assert_all_called=False) as mock:
        mock.route(host="test-engine").mock(side_effect=error)
        with pytest.raises(EngineUnreachable):
            await call(_engine())


@pytest.mark.parametrize("error", [
    pytest.param(httpx.ReadError("connection closed"), id="read"),
    pytest.param(httpx.RemoteProtocolError("server disconnected"),
                 id="protocol"),
])
async def test_broken_connection_raises_unreachable(error, caplog):
    """Connexion coupée en cours d'échange : l'état du moteur est INCONNU,
    exactement comme sur un refus de connexion → EngineUnreachable (le
    garde-fou atelier et le miroir ne dépendent que de cette exception).
    L'anomalie est journalisée par sa CLASSE et son contexte."""
    caplog.set_level(logging.WARNING)
    with respx.mock(assert_all_called=False) as mock:
        mock.post(f"{ENGINE_HOST}/jobs").mock(side_effect=error)
        with pytest.raises(EngineUnreachable):
            await _engine().create_job("app", "demo")
    logged = [r.getMessage() for r in caplog.records
              if r.name == update_engine.logger.name]
    assert len(logged) == 1
    assert type(error).__name__ in logged[0]
    assert "POST /jobs" in logged[0]


async def test_transport_error_logs_class_never_message(caplog):
    """Une erreur de protocole locale cite la VALEUR de l'en-tête dans son
    message — donc le jeton. Seuls la classe de l'exception et le contexte
    sont journalisés, et la cause n'est pas chaînée : sa traceback dirait
    la même chose.

    Classe et message sont ceux que produit la pile httpx → httpcore →
    h11 pour un en-tête contenant un retour à la ligne (reproduit sur
    httpx réel, revue du 09/12/2026) ; respx ne passe pas par h11, on
    l'injecte donc telle quelle.
    """
    caplog.set_level(logging.DEBUG)
    illegal = httpx.LocalProtocolError(f"Illegal header value b'{PAT}'")
    with respx.mock(assert_all_called=False) as mock:
        mock.get(f"{ENGINE_HOST}/jobs").mock(side_effect=illegal)
        with pytest.raises(EngineUnreachable) as exc:
            await _engine().list_jobs()
    err = exc.value
    assert PAT not in "".join(traceback.format_exception(err))
    assert PAT not in f"{err!r} {err!s}"
    _no_marker_in_logs(caplog, PAT)
    logged = [r.getMessage() for r in caplog.records
              if r.name == update_engine.logger.name]
    assert len(logged) == 1
    assert "LocalProtocolError" in logged[0]
    assert "GET /jobs" in logged[0]


async def test_unreachable_keeps_cause_without_leaking_request(caplog):
    """La cause httpx est chaînée (diagnostic) ; ni le message de
    l'exception, ni sa représentation, ni la traceback formatée ne
    portent le corps de la requête (un journal d'erreur en aval ne fuit
    pas)."""
    caplog.set_level(logging.DEBUG)
    with respx.mock(assert_all_called=False) as mock:
        mock.put(f"{ENGINE_HOST}/source").mock(
            side_effect=httpx.ConnectError("Connection refused"))
        with pytest.raises(EngineUnreachable) as exc:
            await _engine().set_source(url=None, pat=PAT)
    err = exc.value
    assert isinstance(err.__cause__, httpx.ConnectError)
    assert PAT not in "".join(traceback.format_exception(err))
    assert PAT not in f"{err!r} {err!s}"
    _no_marker_in_logs(caplog, PAT)


# ── Réponses inattendues ────────────────────────────────────────────────────

@pytest.mark.parametrize("status, body", [
    pytest.param(401, {"erreur": "header X-Atelier-Token manquant"},
                 id="401-jeton-absent"),
    pytest.param(403, {"erreur": "token invalide"}, id="403-jeton-invalide"),
    pytest.param(404, {"erreur": "job inconnu"}, id="404-job-inconnu"),
    pytest.param(500, {"erreur": "OSError: disque plein"}, id="500"),
])
@pytest.mark.parametrize("call", _ACTION_CALLS)
async def test_actions_raise_engine_error_outside_passthrough(call, status,
                                                              body):
    """200/202/400/409 rendus tels quels ; TOUT autre code → EngineError
    (status et corps du moteur préservés), sur les 6 méthodes d'action."""
    with respx.mock(assert_all_called=False) as mock:
        mock.route(host="test-engine").respond(status, json=body)
        with pytest.raises(EngineError) as exc:
            await call(_engine())
    assert (exc.value.status, exc.value.body) == (status, body)


@pytest.mark.parametrize("call", _READ_CALLS)
async def test_reads_raise_engine_error_on_unexpected_status(call):
    """Lectures : 200 attendu ; autre code → EngineError(status, corps du
    moteur) — code et corps restent disponibles pour un passthrough."""
    body = {"erreur": "route inconnue"}
    with respx.mock(assert_all_called=False) as mock:
        mock.route(host="test-engine").respond(404, json=body)
        with pytest.raises(EngineError) as exc:
            await call(_engine())
    assert (exc.value.status, exc.value.body) == (404, body)


async def test_log_tail_absent_journal_is_not_logged_as_anomaly(caplog):
    """404 « journal absent » est NOMINAL (étape pas encore écrite) :
    EngineError(404, corps) pour le passthrough, sans avertissement — le
    suivi interroge le journal toutes les 2 s."""
    caplog.set_level(logging.DEBUG)
    absent = {"erreur": "journal absent"}
    with respx.mock(assert_all_called=False) as mock:
        mock.get(f"{ENGINE_HOST}/jobs/j1/log").respond(404, json=absent)
        with pytest.raises(EngineError) as exc:
            await _engine().log_tail("j1")
    assert (exc.value.status, exc.value.body) == (404, absent)
    assert not [r for r in caplog.records
                if r.name == update_engine.logger.name]


async def test_unexpected_status_is_logged_without_body(caplog):
    """Les anomalies sont journalisées (méthode, chemin, code) — jamais le
    corps échangé, ni le jeton."""
    caplog.set_level(logging.WARNING)
    with respx.mock(assert_all_called=False) as mock:
        mock.post(f"{ENGINE_HOST}/jobs").respond(
            403, json={"erreur": "CORPS-REPONSE-MARQUEUR"})
        with pytest.raises(EngineError):
            await _engine().create_job("app", "demo",
                                       request={"x": CORPS_MARQUEUR})
    assert "403" in caplog.text
    assert "/jobs" in caplog.text
    assert "CORPS-REPONSE-MARQUEUR" not in caplog.text
    assert CORPS_MARQUEUR not in caplog.text
    assert TOKEN not in caplog.text


@pytest.mark.parametrize("call", _READ_CALLS)
async def test_non_json_response_raises_engine_error(call):
    """200 non JSON (reverse proxy, page HTML) → EngineError 502
    verbalisé, sur les 6 lectures."""
    with respx.mock(assert_all_called=False) as mock:
        mock.route(host="test-engine").respond(
            200, text="<html>maintenance</html>")
        with pytest.raises(EngineError) as exc:
            await call(_engine())
    assert exc.value.status == 502
    assert exc.value.body["detail"]


async def test_error_status_with_unreadable_body_keeps_status():
    """Code non recevable et corps illisible : le code du moteur est
    conservé, le corps est verbalisé."""
    with respx.mock(assert_all_called=False) as mock:
        mock.post(f"{ENGINE_HOST}/jobs").respond(502, text="<html/>")
        with pytest.raises(EngineError) as exc:
            await _engine().create_job("app", "demo")
    assert exc.value.status == 502
    assert exc.value.body["detail"]


async def test_action_with_unreadable_body_raises_engine_error():
    """Code recevable mais corps illisible : on ne peut pas rendre un
    corps — 502 plutôt qu'un couple (409, {}) inventé."""
    with respx.mock(assert_all_called=False) as mock:
        mock.post(f"{ENGINE_HOST}/jobs").respond(409, text="")
        with pytest.raises(EngineError) as exc:
            await _engine().create_job("app", "demo")
    assert exc.value.status == 502


async def test_decoding_error_raises_engine_error():
    """Erreur HTTP hors transport (encodage de la réponse) → EngineError
    502 verbalisé, comme « erreur de communication » du patron."""
    with respx.mock(assert_all_called=False) as mock:
        mock.get(f"{ENGINE_HOST}/source").mock(
            side_effect=httpx.DecodingError("réponse illisible"))
        with pytest.raises(EngineError) as exc:
            await _engine().get_source()
    assert exc.value.status == 502


@pytest.mark.parametrize("payload", [
    pytest.param([], id="liste-nue"),
    pytest.param({"detail": "objet sans clé jobs"}, id="sans-cle"),
    pytest.param({"jobs": "pas-une-liste"}, id="pas-une-liste"),
    pytest.param({"jobs": [{"id": "j1"}, "pas-une-vue"]}, id="vue-invalide"),
])
async def test_list_jobs_rejects_unexpected_shape(payload):
    """Le Hub ne déduit RIEN d'une forme inattendue : 502, pas une liste
    vide qui ferait croire à un parc sans job."""
    with respx.mock(assert_all_called=False) as mock:
        mock.get(f"{ENGINE_HOST}/jobs").respond(200, json=payload)
        with pytest.raises(EngineError) as exc:
            await _engine().list_jobs()
    assert exc.value.status == 502


@pytest.mark.parametrize("payload", [
    pytest.param({"events": "pirate"}, id="pas-une-liste"),
    pytest.param({"events": [{"seq": 1}, "pirate"]}, id="event-invalide"),
    pytest.param([{"seq": 1}], id="liste-nue"),
])
async def test_events_rejects_unexpected_shape(payload):
    with respx.mock(assert_all_called=False) as mock:
        mock.get(f"{ENGINE_HOST}/jobs/j1/events").respond(200, json=payload)
        with pytest.raises(EngineError) as exc:
            await _engine().events("j1")
    assert exc.value.status == 502


def test_engine_error_attributes():
    """EngineError porte le code et le corps ; son message ne reprend JAMAIS
    le corps (un moteur qui l'échoïterait ne passerait pas le journal)."""
    body = {"erreur": "CORPS-MARQUEUR"}
    err = EngineError(409, body)
    assert (err.status, err.body) == (409, body)
    assert err.args == ("moteur de mise à jour : HTTP 409",)
    assert "CORPS-MARQUEUR" not in f"{err!r} {err!s}"


# ── Aucun journal ne contient un corps de requête ───────────────────────────

@pytest.mark.parametrize("call", [
    pytest.param(lambda c: c.create_job(
        "app", "demo", request={"mode": "install",
                                "identity": {"path": CORPS_MARQUEUR}}),
        id="create_job"),
    pytest.param(lambda c: c.approve(
        "j1", {"POSTGRES_PASSWORD": CORPS_MARQUEUR}), id="approve"),
    pytest.param(lambda c: c.set_source(url=CORPS_MARQUEUR, pat=PAT),
                 id="set_source"),
])
@pytest.mark.parametrize("outcome", ["202", "400", "403", "html"])
async def test_no_log_line_contains_a_request_body(call, outcome, caplog):
    """Règle générale (spec §17) : sur les échanges qui portent un corps,
    aucune ligne de journal — DEBUG compris — ne le contient, que
    l'échange réussisse, soit refusé ou échoue."""
    caplog.set_level(logging.DEBUG)
    with respx.mock(assert_all_called=False) as mock:
        route = mock.route(host="test-engine")
        if outcome == "html":
            route.respond(502, text="<html/>")
        else:
            route.respond(int(outcome), json={"detail": "réponse"})
        try:
            await call(_engine())
        except EngineError:
            pass
    assert route.called
    _no_marker_in_logs(caplog, CORPS_MARQUEUR)
    _no_marker_in_logs(caplog, PAT)


async def test_success_and_nominal_codes_are_not_logged(caplog):
    """Ni le succès ni les refus nominaux du moteur ne journalisent : le
    miroir relit les jobs toutes les 2 s."""
    caplog.set_level(logging.INFO)
    engine = _engine()
    with respx.mock(assert_all_called=False) as mock:
        mock.get(f"{ENGINE_HOST}/jobs").respond(200, json={"jobs": []})
        mock.get(f"{ENGINE_HOST}/health").respond(200, json={"ok": True})
        mock.post(f"{ENGINE_HOST}/jobs").respond(
            409, json={"detail": "un job est déjà en cours"})
        mock.put(f"{ENGINE_HOST}/source").respond(
            200, json={"url": "", "pat_set": False})
        await engine.list_jobs()
        await engine.health()
        await engine.create_job("app", "demo")
        await engine.set_source(url=None, pat=PAT)
    assert not [r for r in caplog.records
                if r.name == update_engine.logger.name]


# ── Client par appel, réglages ──────────────────────────────────────────────

async def test_one_client_per_call(monkeypatch):
    """Patron system_update.py : un httpx.AsyncClient NEUF par appel,
    fermé en sortie — deux appels, deux clients, aucun reste ouvert."""
    created = []
    real_client = httpx.AsyncClient

    class SpyAsyncClient(real_client):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            created.append(self)

    monkeypatch.setattr(httpx, "AsyncClient", SpyAsyncClient)
    with respx.mock(assert_all_called=False) as mock:
        mock.get(f"{ENGINE_HOST}/jobs").respond(200, json={"jobs": []})
        engine = _engine()
        await engine.list_jobs()
        await engine.list_jobs()
    assert len(created) == 2
    assert created[0] is not created[1]
    assert all(client.is_closed for client in created)


async def test_client_timeout_default_and_override(monkeypatch):
    """timeout=30.0 par défaut, passé tel quel au httpx.AsyncClient."""
    captured: list = []
    _spy_client(monkeypatch, captured)
    with respx.mock(assert_all_called=False) as mock:
        mock.get(f"{ENGINE_HOST}/jobs").respond(200, json={"jobs": []})
        await EngineClient(ENGINE_HOST, TOKEN).list_jobs()
        await EngineClient(ENGINE_HOST, TOKEN, timeout=7.5).list_jobs()
    assert captured == [30.0, 7.5]


@pytest.mark.parametrize("content", [None, "", "  \n"],
                         ids=["absent", "vide", "blanc"])
def test_get_engine_without_token_raises(tmp_path, monkeypatch, content):
    """Jeton absent, vide ou blanc → EngineUnreachable AVANT tout appel
    réseau (le garde-fou atelier refuse alors l'opération : jamais un
    parc dont on ne connaît pas l'état)."""
    token_file = tmp_path / "atelier_token"
    if content is not None:
        token_file.write_text(content)
    monkeypatch.setattr(get_settings(), "update_service_url", ENGINE_HOST)
    monkeypatch.setattr(get_settings(), "atelier_service_token_file",
                        str(token_file))
    with respx.mock(assert_all_called=False) as mock:
        route = mock.route(host="test-engine").respond(200, json={})
        with pytest.raises(EngineUnreachable):
            get_engine()
    assert not route.called


@pytest.mark.parametrize("content", [
    pytest.param("jeton-\u00e9", id="non-ascii"),
    pytest.param("abc\ndef", id="retour-a-la-ligne"),
    pytest.param("abc\x00def", id="caractere-nul"),
])
def test_get_engine_refuses_token_unusable_as_header(tmp_path, monkeypatch,
                                                     content):
    """Jeton inutilisable comme valeur d'en-tête HTTP → EngineUnreachable
    AVANT tout échange, comme un jeton absent : l'état du moteur est
    inconnu.

    Un jeton non ASCII lève UnicodeEncodeError — aucune des deux
    exceptions du contrat ; un retour à la ligne (interne : `strip()` ne
    le retire pas) ou un caractère nul rend l'en-tête illégal (revue du
    09/12/2026, reproduit sur httpx réel). La valeur du jeton n'est jamais
    reprise dans le message.
    """
    token_file = tmp_path / "atelier_token"
    token_file.write_text(content)
    monkeypatch.setattr(get_settings(), "update_service_url", ENGINE_HOST)
    monkeypatch.setattr(get_settings(), "atelier_service_token_file",
                        str(token_file))
    with respx.mock(assert_all_called=False) as mock:
        route = mock.route(host="test-engine").respond(200, json={})
        with pytest.raises(EngineUnreachable) as exc:
            get_engine()
    assert not route.called
    assert content.strip() not in f"{exc.value!r} {exc.value}"


async def test_get_engine_accepts_token_generated_by_hubctl(tmp_path,
                                                           monkeypatch):
    """Le filtre ne refuse aucun jeton légitime : celui que hubctl génère
    (secrets.token_hex — ASCII hexadécimal) est transmis tel quel."""
    token = secrets.token_hex(32)
    token_file = tmp_path / "atelier_token"
    token_file.write_text(f"{token}\n")
    monkeypatch.setattr(get_settings(), "update_service_url", ENGINE_HOST)
    monkeypatch.setattr(get_settings(), "atelier_service_token_file",
                        str(token_file))
    view = {"url": "", "pat_set": False}
    with respx.mock(assert_all_called=False) as mock:
        route = mock.get(f"{ENGINE_HOST}/source").respond(200, json=view)
        assert await get_engine().get_source() == view
    assert route.calls.last.request.headers["X-Atelier-Token"] == token


async def test_get_engine_reads_settings(tmp_path, monkeypatch):
    """get_engine lit l'URL, le jeton (dépouillé de sa fin de ligne) et le
    timeout de settings.update_engine_timeout ; le slash final de l'URL
    est absorbé."""
    token_file = tmp_path / "atelier_token"
    token_file.write_text(f"{TOKEN}\n")
    monkeypatch.setattr(get_settings(), "update_service_url",
                        ENGINE_HOST + "/")
    monkeypatch.setattr(get_settings(), "atelier_service_token_file",
                        str(token_file))
    monkeypatch.setattr(get_settings(), "update_engine_timeout", 12.34)
    captured: list = []
    _spy_client(monkeypatch, captured)
    view = {"url": "", "pat_set": False}
    with respx.mock(assert_all_called=False) as mock:
        route = mock.get(f"{ENGINE_HOST}/source").respond(200, json=view)
        assert await get_engine().get_source() == view
    sent = route.calls.last.request
    assert str(sent.url) == f"{ENGINE_HOST}/source"
    assert sent.headers["X-Atelier-Token"] == TOKEN
    assert captured == [12.34]


def test_public_interface_matches_plan():
    """Le contrat « Produces » de la tâche 3, tel que le plan le fige et
    que les tâches 6 à 11 l'appellent : noms, paramètres, types de
    retour. Toute divergence est une régression d'interface."""
    expected = {
        "health": ("self", "dict"),
        "list_jobs": ("self, *, active: bool = False, "
                      "compact: bool = True", "list[dict]"),
        "get_job": ("self, job_id: str", "dict"),
        "events": ("self, job_id: str, *, after: int = 0", "list[dict]"),
        "log_tail": ("self, job_id: str, *, step: str | None = None, "
                     "offset: int = 0", "dict"),
        "create_job": ("self, kind: str, subject: str, *, "
                       "dry_run: bool = False, auto_approve: bool = False, "
                       "request: dict | None = None", "tuple[int, dict]"),
        "approve": ("self, job_id: str, values: dict[str, str]",
                    "tuple[int, dict]"),
        "recheck": ("self, job_id: str", "tuple[int, dict]"),
        "resume": ("self, job_id: str", "tuple[int, dict]"),
        "cancel": ("self, job_id: str", "tuple[int, dict]"),
        "get_source": ("self", "dict"),
        "set_source": ("self, *, url: str | None, pat: str | None", "dict"),
    }
    public = {name for name in vars(EngineClient)
              if not name.startswith("_")}
    assert public == set(expected)
    for name, (parameters, returns) in expected.items():
        signature = inspect.signature(getattr(EngineClient, name))
        assert str(signature) == f"({parameters}) -> {returns}", name
    assert str(inspect.signature(EngineClient.__init__)) == (
        "(self, base_url: str, token: str, *, timeout: float = 30.0) -> None")
    get_engine_signature = inspect.signature(get_engine)
    assert list(get_engine_signature.parameters) == []
    assert get_engine_signature.return_annotation is EngineClient
    err = EngineError(418, {})
    assert (type(err.status).__name__,
            type(err.body).__name__) == ("int", "dict")
    # Deux exceptions SŒURS : un `except EngineError` de la route proxy ne
    # doit jamais attraper l'injoignable (503), ni l'inverse.
    assert not issubclass(EngineUnreachable, EngineError)
    assert not issubclass(EngineError, EngineUnreachable)


def test_engine_settings_defaults(monkeypatch):
    """Les DÉFAUTS, quel que soit l'environnement qui lance la suite
    (patron test_m2m_heal_settings) : cadence du miroir 2 s / 30 s et
    timeout client 30 s."""
    for variable in _ENGINE_VARS:
        monkeypatch.delenv(variable, raising=False)
    settings = Settings(_env_file=None)
    assert settings.update_engine_poll_active_s == 2.0
    assert settings.update_engine_poll_idle_s == 30.0
    assert settings.update_engine_timeout == 30.0


def test_engine_settings_read_environment(monkeypatch):
    """Les variables homonymes surchargent les défauts : ce sont bien
    celles que passe le bloc `environment` de hub-api."""
    monkeypatch.setenv("UPDATE_ENGINE_POLL_ACTIVE_S", "1.5")
    monkeypatch.setenv("UPDATE_ENGINE_POLL_IDLE_S", "45")
    monkeypatch.setenv("UPDATE_ENGINE_TIMEOUT", "12.5")
    settings = Settings(_env_file=None)
    assert settings.update_engine_poll_active_s == 1.5
    assert settings.update_engine_poll_idle_s == 45.0
    assert settings.update_engine_timeout == 12.5


def test_engine_settings_wired_in_compose_and_env_example(monkeypatch):
    """Chaque réglage est réglable en production : passé au conteneur
    hub-api par le compose (défaut identique à config.py) et documenté
    dans .env.example. Le compose n'est pas dans l'image : run hôte."""
    compose_path = HUB_BASE / "docker-compose.yml"
    if not compose_path.exists():
        pytest.skip("fichiers checkout hors image — run hôte")
    for variable in _ENGINE_VARS:
        monkeypatch.delenv(variable, raising=False)
    settings = Settings(_env_file=None)
    compose = yaml.safe_load(compose_path.read_text(encoding="utf-8"))
    environment = compose["services"]["hub-api"]["environment"]
    example = (HUB_BASE / ".env.example").read_text(encoding="utf-8")
    attributes = ("update_engine_poll_active_s", "update_engine_poll_idle_s",
                  "update_engine_timeout")
    for variable, attribute in zip(_ENGINE_VARS, attributes):
        default = getattr(settings, attribute)
        entry = f"{variable}=${{{variable}:-{default}}}"
        assert entry in environment, variable
        assert f"# {variable}={default}" in example, variable
