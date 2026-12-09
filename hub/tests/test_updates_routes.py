# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Tests des routes admin du proxy de mise à jour (routes/updates.py).

Lectures d'historique (GET /jobs, GET /jobs/{id}) servies du MIROIR
(base en mémoire) ; suivi temps réel et actions en passthrough moteur
(respx, patrons test_update_engine / test_system_update_routes) :

- passthrough strict : le (code, corps) du moteur arrive tel quel
  (202 job soumis, 409 refus nominal, 404 « journal absent » restitué
  tel quel — ruling de revue du client) ; seul un code HORS contrat
  devient un 502 verbalisable, jamais un 500 masqué ;
- audits après action (update_job_approved, update_job_recheck,
  update_job_resume, update_job_cancelled, update_source_changed,
  update_apps_adopted) : response_status du POST, cible = sujet, le PAT
  du réglage Source n'apparaît NI dans la réponse NI dans l'audit ;
- 503 distingués : jeton atelier absent (TOKEN_MISSING_DETAIL) vs
  moteur injoignable (hint systemctl status hubctl-update) ;
- admin only (403 non-admin).
"""
import json
from datetime import datetime, timedelta

import httpx
import respx
from sqlalchemy import select

from app.config import get_server_ip, get_settings
from app.host_commands import get_apps_dir
from app.models import Application, ApprovalStatus, AuditLog, \
    PortAllocation, UpdateJob
from app.update_identity import REMEDIES, HubAppIdentity, IdentityError
from tests.conftest import get_auth_header

ENGINE_HOST = "http://test-engine:8778"
PREFIX = "/api/admin/updates"
TOKEN = "token-secret-123"
JOB_ID = "20261209-073000-app-exemple-app-ab12"
SUBMIT_PATH = f"{PREFIX}/apps/exemple-app"
SUBMITTED_ID = "20261209-080000-app-exemple-app-be21"
INSTALL_PATH = f"{SUBMIT_PATH}/install"
# Marqueur lisible : la moindre fuite du PAT dans la réponse ou l'audit
# saute aux yeux.
PAT = "ghp_PAT-MARQUEUR-jamais-echo-0123456789abcdef"
SOURCE_URL = "https://github.com/acme/parc.git"

# Hint verbatim des 503 moteur injoignable (contrat front).
UNREACHABLE_HINT = "systemctl status hubctl-update"

# Les DIX routes qui parlent au moteur (pas /adopt — scan local) : les
# deux 503 (jeton absent, moteur injoignable) sont éprouvés sur TOUTES,
# avec des corps valides pour les POST/PUT qui en exigent un (sinon la
# validation 422 précède le handler) et le chemin moteur réel de chacune
# (les soumissions — mise à jour POST /apps/{slug}, installation
# POST /apps/{slug}/install — parlent à POST /jobs).
ENGINE_CALLS = (
    ("get", f"{PREFIX}/jobs/{JOB_ID}/events?after=0", None,
     f"/jobs/{JOB_ID}/events"),
    ("get", f"{PREFIX}/jobs/{JOB_ID}/log?offset=0", None,
     f"/jobs/{JOB_ID}/log"),
    ("post", f"{PREFIX}/jobs/{JOB_ID}/approve", {"values": {}},
     f"/jobs/{JOB_ID}/approve"),
    ("post", f"{PREFIX}/jobs/{JOB_ID}/recheck", None, f"/jobs/{JOB_ID}/recheck"),
    ("post", f"{PREFIX}/jobs/{JOB_ID}/resume", None, f"/jobs/{JOB_ID}/resume"),
    ("post", f"{PREFIX}/jobs/{JOB_ID}/cancel", None, f"/jobs/{JOB_ID}/cancel"),
    ("get", f"{PREFIX}/source", None, "/source"),
    ("put", f"{PREFIX}/source", {"url": SOURCE_URL, "pat": PAT}, "/source"),
    ("post", SUBMIT_PATH, None, "/jobs"),
    ("post", INSTALL_PATH, None, "/jobs"),
)


def _use_engine(monkeypatch, tmp_path, token=TOKEN):
    """Pointe settings vers un moteur fictif + un fichier token (patron
    test_system_update_routes)."""
    token_file = tmp_path / "atelier_token"
    token_file.write_text(f"{token}\n")
    monkeypatch.setattr(get_settings(), "update_service_url", ENGINE_HOST)
    monkeypatch.setattr(get_settings(), "atelier_service_token_file",
                        str(token_file))


def _no_token(monkeypatch, tmp_path):
    """Pointe le jeton partagé vers un fichier inexistant."""
    monkeypatch.setattr(get_settings(), "update_service_url", ENGINE_HOST)
    monkeypatch.setattr(get_settings(), "atelier_service_token_file",
                        str(tmp_path / "absent_token"))


async def _seed_job(async_session, job_id=JOB_ID, **overrides) -> UpdateJob:
    """Une ligne du miroir (patron test_update_jobs_mirror)."""
    values = dict(
        id=job_id, kind="app", subject="exemple-app", state="running",
        step="switch", plan={"target": "1.1.0"}, verdict=None,
        versions={"from": "1.0.0", "to": "1.1.0"}, mode="update",
        origin="ui", triggered_by="admin", switch_started=True,
        created_at=datetime(2026, 12, 9, 7, 30, 0),
        updated_at=datetime(2026, 12, 9, 7, 31, 0),
    )
    values.update(overrides)
    row = UpdateJob(**values)
    async_session.add(row)
    await async_session.commit()
    return row


async def _audits(async_session, action: str) -> list:
    result = await async_session.execute(
        select(AuditLog).where(AuditLog.action == action)
        .order_by(AuditLog.id))
    return list(result.scalars().all())


# ── Soumission d'une mise à jour d'app (helpers) ────────────────────────────


async def _seed_fiche(async_session, **overrides) -> Application:
    """Une fiche app (locale, gérée, distante : faux par défaut) — dépôt
    déclaré (les soumissions, mise à jour comme installation, en exigent
    un)."""
    values = dict(name="Exemple App", slug="exemple-app",
                  api_url="http://exemple-app:8000", is_active=True,
                  git_repo_url="https://github.com/acme/exemple.git")
    values.update(overrides)
    app_row = Application(**values)
    async_session.add(app_row)
    await async_session.commit()
    await async_session.refresh(app_row)
    return app_row


def _ident() -> HubAppIdentity:
    """L'identité que « résoudrait » resolve_app_identity (disque, git et
    Docker sont absents en test : la résolution réelle est remplacée)."""
    return HubAppIdentity(
        slug="exemple-app", folder="ExempleApp",
        path="/srv/hub/APPS/ExempleApp", compose_project="exemple-app",
        remote_url="https://github.com/acme/exemple.git",
        remote_scheme="https")


def _ok_identity(monkeypatch):
    """resolve_app_identity simulée : résout."""
    async def fake_resolve(slug):
        return _ident()

    monkeypatch.setattr("app.routes.updates.resolve_app_identity",
                        fake_resolve)


def _failing_identity(monkeypatch, reason: str):
    """resolve_app_identity simulée : lève IdentityError (raison du T5)."""
    async def fake_resolve(slug):
        raise IdentityError(reason, REMEDIES[reason], "constat de test")

    monkeypatch.setattr("app.routes.updates.resolve_app_identity",
                        fake_resolve)


def _submitted_view(**overrides) -> dict:
    """La vue du job que le moteur rend dans son 202 (POST /jobs)."""
    view = {
        "id": SUBMITTED_ID,
        "kind": "app", "subject": "exemple-app", "state": "queued",
        "step": None, "request": {"mode": "update"}, "plan": None,
        "verdict": None, "versions": None, "timings": {},
        "switch_started": False,
        "created_at": "2026-12-09T08:00:00+00:00",
        "updated_at": "2026-12-09T08:00:00+00:00",
    }
    view.update(overrides)
    return view


# ── Lectures du miroir ──────────────────────────────────────────────────────


async def test_list_jobs_reads_mirror(client, admin_token, async_session):
    """GET /jobs lit le MIROIR (jamais le moteur) : ordre created_at
    décroissant, filtres active/subject/limit, vue complète (remedy par
    la règle du moteur, terminal)."""
    await _seed_job(async_session)  # exemple-app, running, 07:31
    await _seed_job(async_session, job_id="20261209-073200-hub-hub-cd34",
                    kind="hub", subject="hub", state="succeeded",
                    verdict={"reason": "ok", "remedy": None},
                    created_at=datetime(2026, 12, 9, 7, 32, 0),
                    updated_at=datetime(2026, 12, 9, 7, 33, 0))
    await _seed_job(async_session, job_id="20261209-072900-app-autre-ef56",
                    subject="autre-app", state="failed",
                    verdict={"reason": "ko", "remedy": "vérifier les logs"},
                    created_at=datetime(2026, 12, 9, 7, 29, 0))
    await _seed_job(async_session, job_id="20261209-070000-app-ancien-aa11",
                    subject="ancien-app", state="blocked_host_step",
                    verdict=None,
                    created_at=datetime(2026, 12, 9, 7, 0, 0))
    headers = get_auth_header(admin_token)
    r = await client.get(f"{PREFIX}/jobs", headers=headers)
    assert r.status_code == 200
    jobs = r.json()["jobs"]
    # Le plus récent d'abord (created_at décroissant).
    assert [j["id"] for j in jobs] == [
        "20261209-073200-hub-hub-cd34", JOB_ID,
        "20261209-072900-app-autre-ef56", "20261209-070000-app-ancien-aa11"]
    # Champs de la vue.
    view = jobs[1]
    assert view["kind"] == "app" and view["subject"] == "exemple-app"
    assert view["state"] == "running" and view["step"] == "switch"
    assert view["mode"] == "update" and view["origin"] == "ui"
    assert view["triggered_by"] == "admin"
    assert view["switch_started"] is True
    assert view["terminal"] is False and view["remedy"] is None
    assert view["plan"] == {"target": "1.1.0"}
    assert view["created_at"] == "2026-12-09T07:30:00"
    # Verdict terminal : terminal=True, remedy = celui du verdict.
    assert jobs[0]["terminal"] is True and jobs[0]["remedy"] is None
    failed = jobs[2]
    assert failed["terminal"] is True
    assert failed["remedy"] == "vérifier les logs"
    # blocked_host_step sans verdict : LE remède unique du moteur.
    assert jobs[3]["remedy"] == "sudo ./install.sh"
    assert jobs[3]["terminal"] is False

    # ?active=true : seuls les états non terminaux.
    r_active = await client.get(f"{PREFIX}/jobs?active=true", headers=headers)
    assert r_active.status_code == 200
    assert {j["id"] for j in r_active.json()["jobs"]} == {JOB_ID,
                                                          "20261209-070000-app-ancien-aa11"}
    # ?subject : un seul sujet.
    r_subject = await client.get(f"{PREFIX}/jobs?subject=exemple-app",
                                 headers=headers)
    assert [j["id"] for j in r_subject.json()["jobs"]] == [JOB_ID]
    # ?limit borne la page (les plus récents d'abord).
    r_limit = await client.get(f"{PREFIX}/jobs?limit=2", headers=headers)
    assert [j["id"] for j in r_limit.json()["jobs"]] == [
        "20261209-073200-hub-hub-cd34", JOB_ID]


async def test_get_job_detail_reads_mirror(client, admin_token,
                                           async_session):
    """GET /jobs/{id} : la vue du miroir ; 404 si absent du miroir (sans
    parler au moteur)."""
    await _seed_job(async_session)
    headers = get_auth_header(admin_token)
    r = await client.get(f"{PREFIX}/jobs/{JOB_ID}", headers=headers)
    assert r.status_code == 200
    assert r.json()["id"] == JOB_ID
    assert r.json()["state"] == "running"
    with respx.mock(assert_all_called=False) as mock:
        r404 = await client.get(f"{PREFIX}/jobs/job-inconnu", headers=headers)
    assert r404.status_code == 404
    assert not mock.routes  # aucun appel moteur pour une lecture miroir


# ── Passthrough moteur (suivi temps réel) ───────────────────────────────────


async def test_job_events_passthrough(client, admin_token, tmp_path,
                                      monkeypatch):
    """GET /jobs/{id}/events : passthrough du moteur (code et corps), le
    jeton partagé transmis, ?after relayé."""
    _use_engine(monkeypatch, tmp_path)
    events = [{"seq": 6, "step": "switch", "message": "bascule"}]
    with respx.mock(assert_all_called=False) as mock:
        route = mock.get(
            f"{ENGINE_HOST}/jobs/{JOB_ID}/events").respond(
            200, json={"events": events})
        r = await client.get(f"{PREFIX}/jobs/{JOB_ID}/events?after=5",
                             headers=get_auth_header(admin_token))
    assert r.status_code == 200
    assert r.json() == {"events": events}
    sent = route.calls.last.request
    assert dict(sent.url.params) == {"after": "5"}
    assert sent.headers["X-Atelier-Token"] == TOKEN


async def test_job_log_passthrough_and_404(client, admin_token, tmp_path,
                                           monkeypatch):
    """GET /jobs/{id}/log : passthrough 200 ; « journal absent » (404 du
    moteur) restitué TEL QUEL — état nominal du suivi, pas un 502
    (ruling de revue du client)."""
    _use_engine(monkeypatch, tmp_path)
    headers = get_auth_header(admin_token)
    payload = {"step": "switch", "offset": 0, "next_offset": 12,
               "lines": ["==> préparation de la bascule"]}
    with respx.mock(assert_all_called=False) as mock:
        route = mock.get(f"{ENGINE_HOST}/jobs/{JOB_ID}/log").respond(
            200, json=payload)
        r = await client.get(f"{PREFIX}/jobs/{JOB_ID}/log?step=switch&offset=0",
                             headers=headers)
    assert r.status_code == 200
    assert r.json() == payload
    assert dict(route.calls.last.request.url.params) == {
        "step": "switch", "offset": "0"}
    with respx.mock(assert_all_called=False) as mock:
        mock.get(f"{ENGINE_HOST}/jobs/{JOB_ID}/log").respond(
            404, json={"erreur": "journal absent"})
        r404 = await client.get(f"{PREFIX}/jobs/{JOB_ID}/log?offset=0",
                                headers=headers)
    assert r404.status_code == 404
    assert r404.json() == {"erreur": "journal absent"}


# ── Actions : passthrough + audit ───────────────────────────────────────────


async def test_approve_audits_and_passes_through(client, admin_token,
                                                 admin_user, async_session,
                                                 tmp_path, monkeypatch):
    """POST /jobs/{id}/approve : corps {values} transmis au moteur, 202
    (corps) tel quel, audit update_job_approved portant le résultat
    (response_status=202, cible=sujet, l'identifiant du job)."""
    _use_engine(monkeypatch, tmp_path)
    await _seed_job(async_session)
    engine_body = {"job": {"id": JOB_ID, "state": "running"}}
    with respx.mock(assert_all_called=False) as mock:
        route = mock.post(
            f"{ENGINE_HOST}/jobs/{JOB_ID}/approve").respond(
            202, json=engine_body)
        r = await client.post(f"{PREFIX}/jobs/{JOB_ID}/approve",
                              json={"values": {"CONFIRM": "oui"}},
                              headers=get_auth_header(admin_token))
    assert r.status_code == 202
    assert r.json() == engine_body
    sent = route.calls.last.request
    assert json.loads(sent.content) == {"values": {"CONFIRM": "oui"}}
    assert sent.headers["X-Atelier-Token"] == TOKEN
    audits = await _audits(async_session, "update_job_approved")
    assert len(audits) == 1
    audit = audits[0]
    assert audit.response_status == 202
    assert audit.user_id == admin_user.id
    assert audit.target == "exemple-app"  # le sujet (app), pas l'id brut
    assert JOB_ID in audit.details
    # Le sujet est une app : le slug est AUSSI posé sur source_app_slug
    # (pattern du parc, apps.py m2m_heal).
    assert audit.source_app_slug == "exemple-app"


async def test_job_action_audit_source_app_slug_only_for_apps(
        client, admin_token, async_session, tmp_path, monkeypatch):
    """Job « hub » : l'audit porte target=hub mais PAS de source_app_slug
    (le slug n'est posé que quand le sujet est une app)."""
    _use_engine(monkeypatch, tmp_path)
    hub_id = "20261209-073200-hub-hub-cd34"
    await _seed_job(async_session, job_id=hub_id, kind="hub", subject="hub")
    with respx.mock(assert_all_called=False) as mock:
        mock.post(f"{ENGINE_HOST}/jobs/{hub_id}/cancel").respond(
            200, json={"job": {"id": hub_id, "state": "cancelled"}})
        r = await client.post(f"{PREFIX}/jobs/{hub_id}/cancel",
                              headers=get_auth_header(admin_token))
    assert r.status_code == 200
    audits = await _audits(async_session, "update_job_cancelled")
    assert len(audits) == 1
    assert audits[0].target == "hub"
    assert audits[0].source_app_slug is None


async def test_cancel_409_passthrough(client, admin_token, async_session,
                                      tmp_path, monkeypatch):
    """POST /jobs/{id}/cancel : le 409 du moteur (job en cours) est rendu
    TEL QUEL (jamais un 500 masqué) et l'audit porte le refus
    (response_status=409)."""
    _use_engine(monkeypatch, tmp_path)
    await _seed_job(async_session)
    conflict = {"detail": "impossible : job en cours"}
    with respx.mock(assert_all_called=False) as mock:
        route = mock.post(f"{ENGINE_HOST}/jobs/{JOB_ID}/cancel").respond(
            409, json=conflict)
        r = await client.post(f"{PREFIX}/jobs/{JOB_ID}/cancel",
                              headers=get_auth_header(admin_token))
    assert r.status_code == 409
    assert r.json() == conflict
    assert route.called
    audits = await _audits(async_session, "update_job_cancelled")
    assert len(audits) == 1
    assert audits[0].response_status == 409


async def test_engine_off_contract_502_not_audited(client, admin_token,
                                                   async_session, tmp_path,
                                                   monkeypatch):
    """Code HORS contrat du moteur (500 sur une action) → 502 verbalisable
    (le corps du moteur n'est PAS présenté tel quel) et pas d'audit : seul
    ce que le contrat du client comprend est restitué ou audité."""
    _use_engine(monkeypatch, tmp_path)
    with respx.mock(assert_all_called=False) as mock:
        mock.post(f"{ENGINE_HOST}/jobs/{JOB_ID}/approve").respond(
            500, json={"detail": "boom interne"})
        r = await client.post(f"{PREFIX}/jobs/{JOB_ID}/approve",
                              json={"values": {}},
                              headers=get_auth_header(admin_token))
    assert r.status_code == 502
    assert "boom interne" not in r.text
    assert await _audits(async_session, "update_job_approved") == []


async def test_engine_unreachable_503(client, admin_token, admin_user,
                                      async_session, tmp_path, monkeypatch):
    """Moteur injoignable (ConnectError) → 503 avec le hint verbatim sur
    TOUTES les routes qui lui parlent (suivi temps réel, actions,
    réglage Source, soumission d'app)."""
    _use_engine(monkeypatch, tmp_path)
    # Les soumissions passent les refus de fiche (dépôt déclaré) et, pour
    # la mise à jour, résolvent l'identité (disque/Docker absents en test :
    # identité simulée) avant de parler au moteur — c'est le moteur qui est
    # en panne ici.
    await _seed_fiche(async_session)
    _ok_identity(monkeypatch)
    admin = get_auth_header(admin_token)
    assert len(ENGINE_CALLS) == 10  # garde : aucune route moteur oubliée
    for verb, path, body, engine_path in ENGINE_CALLS:
        with respx.mock(assert_all_called=False) as mock:
            getattr(mock, verb)(f"{ENGINE_HOST}{engine_path}").mock(
                side_effect=httpx.ConnectError("Connection refused"))
            kwargs = {"json": body} if body is not None else {}
            r = await getattr(client, verb)(path, headers=admin, **kwargs)
        assert r.status_code == 503, path
        assert UNREACHABLE_HINT in r.json()["detail"], path


async def test_token_missing_503(client, admin_token, admin_user,
                                 async_session, tmp_path, monkeypatch):
    """Jeton atelier absent → 503 TOKEN_MISSING_DETAIL (« jeton d'atelier
    absent »), DISTINCT du 503 moteur injoignable : la route lit le jeton
    elle-même avant tout échange — sur TOUTES les routes qui lui
    parlent."""
    _no_token(monkeypatch, tmp_path)
    await _seed_fiche(async_session)
    _ok_identity(monkeypatch)
    admin = get_auth_header(admin_token)
    assert len(ENGINE_CALLS) == 10  # garde : aucune route moteur oubliée
    for verb, path, body, _engine_path in ENGINE_CALLS:
        kwargs = {"json": body} if body is not None else {}
        r = await getattr(client, verb)(path, headers=admin, **kwargs)
        assert r.status_code == 503, path
        detail = r.json()["detail"]
        assert "atelier_token" in detail, path
        assert UNREACHABLE_HINT not in detail, path


# ── Réglage Source : le PAT ne fuit jamais ──────────────────────────────────


async def test_put_source_never_echoes_pat(client, admin_token, admin_user,
                                           async_session, tmp_path,
                                           monkeypatch):
    """PUT /source : le PAT voyage dans le CORPS vers le moteur (jamais
    l'URL ni un en-tête), la réponse du moteur ({url, pat_set}) ne
    l'échoïte pas, l'audit ne cite que l'url."""
    _use_engine(monkeypatch, tmp_path)
    engine_body = {"url": SOURCE_URL, "pat_set": True}
    with respx.mock(assert_all_called=False) as mock:
        route = mock.put(f"{ENGINE_HOST}/source").respond(200,
                                                          json=engine_body)
        r = await client.put(f"{PREFIX}/source",
                             json={"url": SOURCE_URL, "pat": PAT},
                             headers=get_auth_header(admin_token))
    assert r.status_code == 200
    assert r.json() == engine_body
    assert PAT not in r.text  # la réponse n'échoïte jamais le PAT
    sent = route.calls.last.request
    assert not sent.url.params  # pas de query string
    assert "X-Atelier-Token" in sent.headers
    assert PAT not in sent.headers.get("x-atelier-token", TOKEN)
    assert json.loads(sent.content) == {"url": SOURCE_URL, "pat": PAT}
    # Audit : l'url, jamais le PAT.
    audits = await _audits(async_session, "update_source_changed")
    assert len(audits) == 1
    audit = audits[0]
    assert audit.user_id == admin_user.id
    assert audit.response_status == 200
    assert SOURCE_URL in audit.details
    assert PAT not in (audit.details or "")
    assert PAT not in (audit.request_path or "")


async def test_put_source_noop_not_audited(client, admin_token,
                                           async_session, tmp_path,
                                           monkeypatch):
    """PUT /source sans url ni pat : rien n'a changé — le réglage est
    rendu (passthrough du moteur) mais AUCUN audit update_source_changed ;
    un changement suivant est bien audité."""
    _use_engine(monkeypatch, tmp_path)
    headers = get_auth_header(admin_token)
    current = {"url": SOURCE_URL, "pat_set": False}
    with respx.mock(assert_all_called=False) as mock:
        route = mock.put(f"{ENGINE_HOST}/source").mock(side_effect=[
            httpx.Response(200, json=current),
            httpx.Response(200, json={"url": SOURCE_URL, "pat_set": True}),
        ])
        r_noop = await client.put(f"{PREFIX}/source", json={}, headers=headers)
        r_change = await client.put(f"{PREFIX}/source",
                                    json={"url": SOURCE_URL}, headers=headers)
    assert r_noop.status_code == 200
    assert r_noop.json() == current
    assert r_change.status_code == 200
    assert route.call_count == 2  # le no-op parle quand même au moteur
    audits = await _audits(async_session, "update_source_changed")
    assert len(audits) == 1  # seul le changement
    assert audits[0].response_status == 200
    assert SOURCE_URL in audits[0].details


# ── Soumission d'une mise à jour d'app ──────────────────────────────────────


async def test_submit_app_update_creates_job_and_audits(
        client, admin_token, admin_user, async_session, tmp_path,
        monkeypatch):
    """POST /apps/{slug} : fiche OK → identité résolue puis enregistrée,
    job soumis au moteur (mode update, SANS auto-approbation), 202 rendu
    en vue de miroir (origin=ui, triggered_by), audit
    update_job_triggered portant la soumission."""
    await _seed_fiche(async_session)
    _ok_identity(monkeypatch)
    _use_engine(monkeypatch, tmp_path)
    with respx.mock(assert_all_called=False) as mock:
        route = mock.post(f"{ENGINE_HOST}/jobs").respond(
            202, json={"job": _submitted_view()})
        r = await client.post(SUBMIT_PATH,
                              headers=get_auth_header(admin_token))
    assert r.status_code == 202
    # La vue rendue est celle du miroir (même shape que GET /jobs/{id}).
    body = r.json()
    assert body["id"] == SUBMITTED_ID
    assert body["state"] == "queued" and body["mode"] == "update"
    assert body["origin"] == "ui" and body["triggered_by"] == "admin"
    assert body["terminal"] is False and body["remedy"] is None
    assert body["created_at"] == "2026-12-09T08:00:00"
    # La requête du job : drapeaux au premier niveau + identité 5 clés,
    # SANS auto-approbation (le job attendra awaiting_approval).
    sent = route.calls.last.request
    assert json.loads(sent.content) == {
        "kind": "app", "subject": "exemple-app",
        "dry_run": False, "auto_approve": False,
        "mode": "update",
        "identity": {"folder": "ExempleApp",
                     "compose_project": "exemple-app",
                     "remote_url": "https://github.com/acme/exemple.git",
                     "app_slug": "exemple-app",
                     "path": "/srv/hub/APPS/ExempleApp"}}
    assert sent.headers["X-Atelier-Token"] == TOKEN
    # Ligne miroir immédiate : origine UI et l'admin déclencheur posés.
    row = await async_session.get(UpdateJob, SUBMITTED_ID)
    assert row is not None
    assert row.origin == "ui" and row.triggered_by == "admin"
    assert row.state == "queued" and row.mode == "update"
    # Audit : cible = slug, slug AUSSI dans source_app_slug (pattern du
    # parc), résultat 202, détails kind subject dry_run + job.
    audits = await _audits(async_session, "update_job_triggered")
    assert len(audits) == 1
    audit = audits[0]
    assert audit.target == "exemple-app"
    assert audit.source_app_slug == "exemple-app"
    assert audit.response_status == 202
    assert audit.user_id == admin_user.id
    assert "app exemple-app" in audit.details
    assert "dry_run=False" in audit.details
    assert SUBMITTED_ID in audit.details


async def test_submit_refuses_unresolvable_identity_without_side_effect(
        client, admin_token, admin_user, async_session, tmp_path,
        monkeypatch):
    """Identité non résoluble (IdentityError no_remote) → 422
    {message = remède, reason_key = raison}, AUCUN create_job appelé,
    fiche inchangée (l'identité ne s'enregistre qu'après résolution)."""
    await _seed_fiche(async_session)
    _failing_identity(monkeypatch, "no_remote")
    _use_engine(monkeypatch, tmp_path)
    fiche = await async_session.get(Application, 1)
    with respx.mock(assert_all_called=False) as mock:
        engine_route = mock.post(f"{ENGINE_HOST}/jobs").respond(
            202, json={"job": _submitted_view()})
        r = await client.post(SUBMIT_PATH,
                              headers=get_auth_header(admin_token))
    assert r.status_code == 422
    body = r.json()
    assert body["reason_key"] == "no_remote"
    assert body["message"] == REMEDIES["no_remote"]
    assert not engine_route.called  # aucun create_job
    # La fiche n'a pas bougé (identité non enregistrée).
    assert fiche.host_path is None
    assert fiche.compose_project is None
    assert fiche.remote_scheme is None
    assert await async_session.get(UpdateJob, SUBMITTED_ID) is None
    assert await _audits(async_session, "update_job_triggered") == []


async def test_submit_refuses_fiche_kinds(client, admin_token,
                                          async_session, monkeypatch):
    """Fiche atelier / distante / non gérée → 422 reason_key dédié,
    refusée AVANT toute résolution d'identité (aucun travail disque/git)."""
    def _forbidden_resolution(slug):
        raise AssertionError("la fiche doit être refusée sans résolution")

    monkeypatch.setattr("app.routes.updates.resolve_app_identity",
                        _forbidden_resolution)
    cases = (
        ({"is_workshop": True}, "workshop_app"),
        ({"is_remote": True}, "remote_app"),
        ({"is_unmanaged": True}, "unmanaged"),
    )
    for overrides, reason_key in cases:
        fiche = await _seed_fiche(async_session, slug="a-exemple",
                                  **overrides)
        r = await client.post(f"{PREFIX}/apps/a-exemple",
                              headers=get_auth_header(admin_token))
        assert r.status_code == 422, reason_key
        assert r.json()["reason_key"] == reason_key, reason_key
        assert r.json()["message"], reason_key
        # Nettoyage pour le cas suivant (slug unique).
        await async_session.delete(fiche)
        await async_session.commit()


async def test_submit_unknown_app_404(client, admin_token):
    """Slug inconnu du Hub → 404, sans parler au moteur."""
    with respx.mock(assert_all_called=False) as mock:
        r = await client.post(f"{PREFIX}/apps/inconnue",
                              headers=get_auth_header(admin_token))
    assert r.status_code == 404
    assert not mock.routes


async def test_submit_passes_through_409(client, admin_token, admin_user,
                                         async_session, tmp_path,
                                         monkeypatch):
    """409 du moteur (un job est déjà en cours) rendu TEL QUEL : pas de
    ligne miroir, pas d'audit de déclenchement (l'audit porte les 202) —
    MAIS l'identité reste enregistrée : fait du parc, résolue et commitée
    AVANT la soumission, un refus du moteur ne la défait pas (comportement
    assumé de la tâche 8, épinglé par les mineurs du 09/12)."""
    fiche = await _seed_fiche(async_session)
    _ok_identity(monkeypatch)
    _use_engine(monkeypatch, tmp_path)
    conflict = {"detail": "un job est deja en cours pour cette app",
                "job": _submitted_view(state="running")}
    with respx.mock(assert_all_called=False) as mock:
        route = mock.post(f"{ENGINE_HOST}/jobs").respond(409, json=conflict)
        r = await client.post(SUBMIT_PATH,
                              headers=get_auth_header(admin_token))
    assert r.status_code == 409
    assert r.json() == conflict
    assert route.called
    assert await async_session.get(UpdateJob, SUBMITTED_ID) is None
    assert await _audits(async_session, "update_job_triggered") == []
    ident = _ident()
    assert fiche.host_path == ident.path, \
        "host_path enregistré malgré le 409"
    assert fiche.compose_project == ident.compose_project, \
        "compose_project enregistré malgré le 409"
    assert fiche.remote_scheme == ident.remote_scheme, \
        "remote_scheme enregistré malgré le 409"


async def test_submit_records_identity_on_fiche(client, admin_token,
                                                async_session, tmp_path,
                                                monkeypatch):
    """Après un 202, les trois colonnes d'identité portent l'identité
    résolue (lues en base après commit)."""
    await _seed_fiche(async_session)
    _ok_identity(monkeypatch)
    _use_engine(monkeypatch, tmp_path)
    fiche = await async_session.get(Application, 1)
    with respx.mock(assert_all_called=False) as mock:
        mock.post(f"{ENGINE_HOST}/jobs").respond(
            202, json={"job": _submitted_view()})
        r = await client.post(SUBMIT_PATH,
                              headers=get_auth_header(admin_token))
    assert r.status_code == 202
    ident = _ident()
    assert fiche.host_path == ident.path
    assert fiche.compose_project == ident.compose_project
    assert fiche.remote_scheme == ident.remote_scheme


async def test_last_deployment_from_update_jobs(client, admin_token,
                                                async_session):
    """`last_deployment` des réponses d'apps (badge « Non déployée » /
    bouton « Déployer » — contrat front inchangé), lu du MIROIR update_jobs
    depuis le retrait de l'ancienne table de déploiements : dernier job
    kind="app" TERMINAL du sujet — succeeded → success ; failed, rolled_back,
    rollback_failed → failed ; cancelled ignoré (un job annulé ne dit ni
    réussite ni échec) ; sans job terminal → absent de la map."""
    from app.routes.apps import _load_last_deployments

    base = datetime(2026, 12, 9, 8, 0, 0)

    async def _job(subject, state, offset, jid):
        async_session.add(UpdateJob(
            id=jid, kind="app", subject=subject, state=state,
            created_at=base + offset, updated_at=base + offset,
            finished_at=base + offset))

    # appa : succès puis échec PLUS RÉCENT → le dernier gagne.
    await _job("appa", "succeeded", timedelta(0),
               "20261209-080000-app-appa-aa01")
    await _job("appa", "failed", timedelta(hours=1),
               "20261209-090000-app-appa-aa02")
    await _job("appb", "rolled_back", timedelta(0),
               "20261209-080000-app-appb-ab01")
    await _job("appc", "rollback_failed", timedelta(0),
               "20261209-080000-app-appc-ac01")
    # appd : job non terminal puis annulé → rien ne compte, absent.
    await _job("appd", "queued", timedelta(0),
               "20261209-080000-app-appd-ad01")
    await _job("appd", "cancelled", timedelta(minutes=30),
               "20261209-083000-app-appd-ad02")
    await async_session.commit()

    last = await _load_last_deployments(async_session)
    assert last["appa"]["status"] == "failed"
    assert last["appa"]["finished_at"] == base + timedelta(hours=1)
    assert last["appb"]["status"] == "failed"
    assert last["appc"]["status"] == "failed"
    assert "appd" not in last      # annulé ignoré, en cours pas un déploiement
    assert "appe" not in last      # sans job → « jamais déployée » (None)


# ── Installation d'une app du catalogue ─────────────────────────────────────


async def _seed_catalog_fiche(async_session, **overrides) -> Application:
    """Une fiche du catalogue : dépôt déclaré, EN ATTENTE d'approbation."""
    values = dict(name="Exemple App", slug="exemple-app",
                  api_url="http://exemple-app:8000", is_active=True,
                  git_repo_url="https://github.com/acme/exemple.git",
                  approval_status=ApprovalStatus.pending)
    values.update(overrides)
    row = Application(**values)
    async_session.add(row)
    await async_session.commit()
    await async_session.refresh(row)
    return row


async def _seed_allocation(async_session, **overrides) -> PortAllocation:
    """L'allocation de ports (slug, host du Hub) liée à la fiche — les
    ports que la transaction d'installation transmet au moteur."""
    values = dict(app_slug="exemple-app",
                  host=get_settings().get_hub_host(),
                  api_port=9021, frontend_port=4300,
                  frontend_https_port=4301, subnet="10.50.7.0/24")
    values.update(overrides)
    row = PortAllocation(**values)
    async_session.add(row)
    await async_session.commit()
    await async_session.refresh(row)
    return row


async def test_install_submits_job_with_hub_values_first(
        client, admin_token, admin_user, async_session, tmp_path,
        monkeypatch):
    """POST /apps/{slug}/install : la transaction est SERVEUR — la fiche est
    approuvée AVANT l'appel au moteur (vérifié DANS l'intercepteur, sur une
    session ouverte pendant la requête), les values transmises sont celles
    du Hub (ports alloués, HTTPS = FRONTEND_PORT + 1, APP_SUBNET car alloué)
    sans un seul secret ni HOST_UID (le moteur les fournit), l'identité est
    déduite de la fiche (l'app n'est pas encore sur le disque)."""
    fiche = await _seed_catalog_fiche(async_session)
    await _seed_allocation(async_session)
    _use_engine(monkeypatch, tmp_path)
    settings = get_settings()
    hub_host = settings.get_hub_host()

    seen = {}

    async def _spy(request):
        seen["body"] = json.loads(request.content)
        seen["token"] = request.headers["X-Atelier-Token"]
        # L'ORDRE : au moment où le moteur est appelé, la fiche doit DÉJÀ
        # être approuvée en base (session séparée sur la même DB de test).
        from app.database import async_session_maker
        async with async_session_maker() as db:
            row = await db.get(Application, fiche.id)
            seen["approved_at_call"] = (
                row.approval_status == ApprovalStatus.approved)
        return httpx.Response(202, json={"job": _submitted_view(
            request={"mode": "install"})})

    with respx.mock(assert_all_called=False) as mock:
        route = mock.post(f"{ENGINE_HOST}/jobs").mock(side_effect=_spy)
        r = await client.post(INSTALL_PATH,
                              headers=get_auth_header(admin_token))
    assert r.status_code == 202
    assert route.called
    # L'ordre : fiche approuvée AVANT l'appel au moteur.
    assert seen["approved_at_call"] is True
    body = seen["body"]
    assert body["kind"] == "app" and body["subject"] == "exemple-app"
    assert body["dry_run"] is False and body["auto_approve"] is False
    assert body["mode"] == "install"
    # L'identité : déduite de la fiche, rien à résoudre sur le disque.
    assert body["identity"] == {
        "folder": "exemple-app", "compose_project": "exemple-app",
        "remote_url": "https://github.com/acme/exemple.git",
        "app_slug": "exemple-app",
        "path": str(get_apps_dir() / "exemple-app")}
    # Les valeurs du Hub : EXACTEMENT les neuf clés (+ subnet alloué) —
    # API_PORT est le port alloué, pas un port deviné.
    assert body["values"] == {
        "APP_SLUG": "exemple-app", "APP_NAME": "Exemple App",
        "API_PORT": "9021", "FRONTEND_PORT": "4300",
        "FRONTEND_HTTPS_PORT": "4301",
        "HUB_HOST": hub_host,
        "HUB_URL": f"http://{hub_host}:{settings.hub_api_port}",
        "HOST_IP": get_server_ip(),
        "HUB_API_PORT": str(settings.hub_api_port),
        "APP_SUBNET": "10.50.7.0/24",
    }
    # Ni HOST_UID ni secret : le moteur les fournit (tâche 1).
    for forbidden in ("HOST_UID", "POSTGRES_PASSWORD",
                      "SECRETS_ENCRYPTION_KEY"):
        assert forbidden not in body["values"]
    assert seen["token"] == TOKEN
    # La fiche est restée approuvée après coup (horodatée).
    fiche_after = await async_session.get(Application, fiche.id)
    assert fiche_after.approval_status == ApprovalStatus.approved
    assert fiche_after.approved_at is not None
    # Audits : l'approbation (app_approved_install) puis la soumission.
    approvals = await _audits(async_session, "app_approved_install")
    assert len(approvals) == 1
    assert approvals[0].target == "exemple-app"
    assert approvals[0].source_app_slug == "exemple-app"
    assert approvals[0].user_id == admin_user.id
    audits = await _audits(async_session, "update_job_triggered")
    assert len(audits) == 1
    assert audits[0].target == "exemple-app"
    assert audits[0].response_status == 202
    assert SUBMITTED_ID in audits[0].details


async def test_install_refuses_existing_folder(client, admin_token,
                                               async_session, tmp_path,
                                               monkeypatch):
    """Dossier APPS/<slug> déjà présent → 422 ``folder_exists``, refusé
    AVANT d'approuver la fiche et de parler au moteur : une installation ne
    reprend jamais un dossier existant (c'est une mise à jour, alors)."""
    fiche = await _seed_catalog_fiche(async_session)
    apps_dir = tmp_path / "APPS"
    apps_dir.mkdir()
    (apps_dir / "exemple-app").mkdir()
    monkeypatch.setattr(get_settings(), "apps_host_path", str(apps_dir))
    _use_engine(monkeypatch, tmp_path)
    with respx.mock(assert_all_called=False) as mock:
        route = mock.post(f"{ENGINE_HOST}/jobs").respond(
            202, json={"job": _submitted_view()})
        r = await client.post(INSTALL_PATH,
                              headers=get_auth_header(admin_token))
    assert r.status_code == 422
    assert r.json()["reason_key"] == "folder_exists"
    assert r.json()["message"]
    assert not route.called
    # Aucun effet de bord : la fiche attend toujours, rien de miroiré ni
    # d'audité.
    fiche_after = await async_session.get(Application, fiche.id)
    assert fiche_after.approval_status == ApprovalStatus.pending
    assert fiche_after.approved_at is None
    assert await _audits(async_session, "app_approved_install") == []
    assert await _audits(async_session, "update_job_triggered") == []
    assert await async_session.get(UpdateJob, SUBMITTED_ID) is None


async def test_install_without_repo_url_422(client, admin_token,
                                            async_session, tmp_path,
                                            monkeypatch):
    """Dépôt absent de la fiche → 422 ``no_repo_url``, sans parler au
    moteur ni toucher à la fiche."""
    fiche = await _seed_catalog_fiche(async_session, git_repo_url=None)
    _use_engine(monkeypatch, tmp_path)
    with respx.mock(assert_all_called=False) as mock:
        route = mock.post(f"{ENGINE_HOST}/jobs").respond(
            202, json={"job": _submitted_view()})
        r = await client.post(INSTALL_PATH,
                              headers=get_auth_header(admin_token))
    assert r.status_code == 422
    assert r.json()["reason_key"] == "no_repo_url"
    assert r.json()["message"]
    assert not route.called
    fiche_after = await async_session.get(Application, fiche.id)
    assert fiche_after.approval_status == ApprovalStatus.pending
    assert fiche_after.approved_at is None
    assert await _audits(async_session, "app_approved_install") == []


async def test_install_passes_through_409(client, admin_token, admin_user,
                                          async_session, tmp_path,
                                          monkeypatch):
    """409 du moteur (un job est déjà en cours pour cette app) rendu TEL
    QUEL : pas de ligne miroir, pas d'audit de déclenchement (la fiche,
    elle, est restée approuvée — la transaction a tenu son premier engagement)."""
    await _seed_catalog_fiche(async_session)
    await _seed_allocation(async_session)
    _use_engine(monkeypatch, tmp_path)
    conflict = {"detail": "un job est deja en cours pour cette app",
                "job": _submitted_view(state="running")}
    with respx.mock(assert_all_called=False) as mock:
        route = mock.post(f"{ENGINE_HOST}/jobs").respond(409, json=conflict)
        r = await client.post(INSTALL_PATH,
                              headers=get_auth_header(admin_token))
    assert r.status_code == 409
    assert r.json() == conflict
    assert route.called
    assert await async_session.get(UpdateJob, SUBMITTED_ID) is None
    assert await _audits(async_session, "update_job_triggered") == []


async def test_install_line_mirror_origin_ui(client, admin_token, admin_user,
                                             async_session, tmp_path,
                                             monkeypatch):
    """Sur 202 : ligne miroir immédiate — origin="ui",
    triggered_by = l'admin, mode install (le request.mode du job) — et la
    vue rendue est celle du miroir, même shape que GET /jobs/{id}."""
    await _seed_catalog_fiche(async_session)
    await _seed_allocation(async_session)
    _use_engine(monkeypatch, tmp_path)
    with respx.mock(assert_all_called=False) as mock:
        mock.post(f"{ENGINE_HOST}/jobs").respond(
            202, json={"job": _submitted_view(request={"mode": "install"})})
        r = await client.post(INSTALL_PATH,
                              headers=get_auth_header(admin_token))
    assert r.status_code == 202
    body = r.json()
    assert body["id"] == SUBMITTED_ID
    assert body["origin"] == "ui" and body["triggered_by"] == "admin"
    assert body["mode"] == "install" and body["state"] == "queued"
    row = await async_session.get(UpdateJob, SUBMITTED_ID)
    assert row is not None
    assert row.origin == "ui" and row.triggered_by == "admin"
    assert row.mode == "install"
    assert await _audits(async_session, "update_job_triggered") != []


# ── Adoption du parc ────────────────────────────────────────────────────────


async def test_adopt_audits_counts(client, admin_token, admin_user,
                                   async_session, monkeypatch):
    """POST /adopt : rend {adopted, unresolved} du scan d'identité
    (adoption_scan remplacé — le scan réel touche le disque et Docker,
    hors sujet ici) et audite update_apps_adopted avec les comptes."""
    async def adoption_scan(db):
        return {"adopted": ["app-a", "app-b"],
                "unresolved": [{"slug": "app-c", "reason": "no_remote",
                                "remedy": "déclarer un dépôt"}]}

    monkeypatch.setattr("app.routes.updates.adoption_scan", adoption_scan)
    r = await client.post(f"{PREFIX}/adopt",
                          headers=get_auth_header(admin_token))
    assert r.status_code == 200
    body = r.json()
    assert body["adopted"] == ["app-a", "app-b"]
    assert body["unresolved"][0]["slug"] == "app-c"
    audits = await _audits(async_session, "update_apps_adopted")
    assert len(audits) == 1
    assert audits[0].user_id == admin_user.id
    assert audits[0].response_status == 200
    assert "adopted=2" in audits[0].details
    assert "unresolved=1" in audits[0].details


async def test_adopt_persistence_failure_is_500(client, admin_token,
                                                async_session,
                                                monkeypatch):
    """Échec d'écriture de l'adoption (log_action lève) → 500 verbalisé —
    JAMAIS un 200 qui prétendrait une adoption persistée ; le rapport
    d'adoption reste dans la réponse, à titre informatif."""
    async def adoption_scan(db):
        return {"adopted": ["app-a"],
                "unresolved": [{"slug": "app-b", "reason": "no_remote",
                                "remedy": "déclarer un dépôt"}]}

    async def raising_log_action(*args, **kwargs):
        raise RuntimeError("écriture impossible")

    monkeypatch.setattr("app.routes.updates.adoption_scan", adoption_scan)
    monkeypatch.setattr("app.routes.updates.log_action", raising_log_action)
    r = await client.post(f"{PREFIX}/adopt",
                          headers=get_auth_header(admin_token))
    assert r.status_code == 500
    body = r.json()
    assert "non persistée" in body["detail"]["message"]
    assert "relancez" in body["detail"]["message"]
    # Le rapport d'adoption est informatif, pas un accusé de succès : le
    # code 500 porte le mensonge impossible.
    assert body["detail"]["report"] == {"adopted": ["app-a"],
                                        "unresolved": [{"slug": "app-b",
                                                        "reason": "no_remote",
                                                        "remedy":
                                                            "déclarer un "
                                                            "dépôt"}]}
    assert await _audits(async_session, "update_apps_adopted") == []


# ── Sécurité : admin only ───────────────────────────────────────────────────


async def test_routes_require_admin(client, user_token):
    """User non-admin → 403 sur TOUTES les routes du proxy."""
    headers = get_auth_header(user_token)
    calls = (
        ("get", f"{PREFIX}/jobs", None),
        ("get", f"{PREFIX}/jobs/{JOB_ID}", None),
        ("get", f"{PREFIX}/jobs/{JOB_ID}/events", None),
        ("get", f"{PREFIX}/jobs/{JOB_ID}/log", None),
        ("post", f"{PREFIX}/jobs/{JOB_ID}/approve", {"values": {}}),
        ("post", f"{PREFIX}/jobs/{JOB_ID}/recheck", None),
        ("post", f"{PREFIX}/jobs/{JOB_ID}/resume", None),
        ("post", f"{PREFIX}/jobs/{JOB_ID}/cancel", None),
        ("get", f"{PREFIX}/source", None),
        ("put", f"{PREFIX}/source", {"url": SOURCE_URL}),
        ("post", f"{PREFIX}/adopt", None),
        ("post", SUBMIT_PATH, None),
        ("post", INSTALL_PATH, None),
    )
    for verb, path, body in calls:
        kwargs = {"json": body} if body is not None else {}
        r = await getattr(client, verb)(path, headers=headers, **kwargs)
        assert r.status_code == 403, path
