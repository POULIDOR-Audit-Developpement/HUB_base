# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Tests des routes admin du proxy de mise à jour (routes/updates.py).

Lectures d'historique (GET /jobs, GET /jobs/{id}) servies du MIROIR
(base en mémoire) ; suivi temps réel et actions en passthrough moteur
(respx, patron test_update_engine) :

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

Livraison 4 (centre de mises à jour) : GET /apps/{slug} (indice
can_rollback lu du MIROIR), POST /apps/{slug}/rollback (retour manuel —
{"confirm": true} obligatoire, audit manual_rollback_requested avec le
point choisi), POST /hub (mise à jour du Hub, SANS auto-approbation),
GET /status (passthrough /update/status du moteur).

Relocat (retrait de l'interface legacy, livraison 4) : les tests de
GET /api/admin/system/stats — métriques serveur de l'hôte pour le
cockpit (cockpit.js), helper tolérant — ont déménagé ici depuis le
supprimé test_system_update_routes.py (fin de fichier) ; l'URL est
inchangée et la route reste branchée sur settings.update_timeout.
"""
import json
import time
from datetime import datetime, timedelta

import httpx
import pytest
import respx
from sqlalchemy import select

from app.config import get_settings
from app.host_commands import get_apps_dir
from app.models import Application, ApprovalStatus, AuditLog, \
    PortAllocation, UpdateJob
from app.routes import updates as updates_routes
from app.update_cache import TTLCache
from app.update_identity import REMEDIES, HubAppIdentity, IdentityError
from tests.conftest import get_auth_header

ENGINE_HOST = "http://test-engine:8778"
PREFIX = "/api/admin/updates"
# Métriques cockpit (relocat de l'ancien module system_update.py) : URL
# inchangée — second router de routes/updates.py, préfixe /api/admin/system.
STATS_PATH = "/api/admin/system/stats"
# Sonde daemon (badge cockpit « Daemon opérationnel / hors ligne ») : même
# second router, get_engine().health() — GET /health du moteur SANS jeton.
DAEMON_PATH = "/api/admin/system/daemon"
TOKEN = "token-secret-123"
JOB_ID = "20261209-073000-app-exemple-app-ab12"
SUBMIT_PATH = f"{PREFIX}/apps/exemple-app"
SUBMITTED_ID = "20261209-080000-app-exemple-app-be21"
INSTALL_PATH = f"{SUBMIT_PATH}/install"
# Retour manuel (livraison 4) : le job d'origine réussi dont le point de
# restauration est conservé, et le chemin du manifeste tel que le moteur
# le rend (colonne restore_point du miroir).
ORIGIN_ID = "20261209-070000-app-exemple-app-aa00"
RESTORE_POINT = f"/journal/{ORIGIN_ID}/restore/manifest.json"
ROLLBACK_PATH = f"{SUBMIT_PATH}/rollback"
ROLLBACK_ID = "20261209-091500-rollback-exemple-app-ff31"
HUB_JOB_ID = "20261209-093000-hub-hub-ab99"
# Retour manuel du Hub (revue finale) : le sujet « hub » n'a pas de fiche
# Application — POST /apps/hub/rollback suit l'exemption du GET.
HUB_ROLLBACK_PATH = f"{PREFIX}/apps/hub/rollback"
HUB_ROLLBACK_ID = "20261209-093500-rollback-hub-cc42"
# Marqueur lisible : la moindre fuite du PAT dans la réponse ou l'audit
# saute aux yeux.
PAT = "ghp_PAT-MARQUEUR-jamais-echo-0123456789abcdef"
SOURCE_URL = "https://github.com/acme/parc.git"

# Hint verbatim des 503 moteur injoignable (contrat front).
UNREACHABLE_HINT = "systemctl status hubctl-update"

# Les TREIZE routes qui parlent au moteur (pas /adopt — scan local, ni
# GET /apps/{slug} — lu du miroir) : les deux 503 (jeton absent, moteur
# injoignable) sont éprouvés sur TOUTES, avec des corps valides pour les
# POST/PUT qui en exigent un (sinon la validation 422 précède le handler)
# et le chemin moteur réel de chacune (les soumissions — mise à jour
# POST /apps/{slug}, installation POST /apps/{slug}/install, retour
# manuel POST /apps/{slug}/rollback, Hub POST /hub — parlent à
# POST /jobs ; le statut parle à GET /update/status).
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
    ("post", ROLLBACK_PATH, {"confirm": True}, "/jobs"),
    ("post", f"{PREFIX}/hub", None, "/jobs"),
    ("get", f"{PREFIX}/status?refresh=1", None, "/update/status"),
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


async def _seed_success_with_point(async_session, **overrides) -> UpdateJob:
    """Le job d'origine du retour manuel : mise à jour réussie avec le
    point de restauration conservé (le miroir porte le chemin du
    manifeste tel que le moteur l'a rendu)."""
    values = dict(
        job_id=ORIGIN_ID, state="succeeded", step=None,
        verdict={"reason": "updated", "from_version": "1.0.0",
                 "to_version": "1.1.0", "detail": "bascule ok",
                 "remedy": None},
        versions={"from": "1.0.0", "to": "1.1.0"},
        restore_point=RESTORE_POINT,
        created_at=datetime(2026, 12, 9, 7, 0, 0),
        updated_at=datetime(2026, 12, 9, 7, 5, 0),
        finished_at=datetime(2026, 12, 9, 7, 5, 0),
    )
    values.update(overrides)
    return await _seed_job(async_session, **values)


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
    await _seed_job(async_session,  # exemple-app, running, 07:31
                    timings={"prechecks": 3.0, "build": 61.0})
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
    # timings : le JSON du miroir tel quel (durées par étape, spec §15 —
    # le bandeau de suivi n'a plus qu'une durée globale).
    assert view["timings"] == {"prechecks": 3.0, "build": 61.0}
    # versions (from/to du moteur) : exposé tel quel — le repli
    # versions.from/to de historyRows (front) devient vivant.
    assert view["versions"] == {"from": "1.0.0", "to": "1.1.0"}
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
    # identité simulée) avant de parler au moteur ; le retour manuel a
    # besoin d'un point de restauration conservé (lu du miroir) — c'est le
    # moteur qui est en panne ici.
    await _seed_fiche(async_session)
    await _seed_success_with_point(async_session)
    _ok_identity(monkeypatch)
    admin = get_auth_header(admin_token)
    assert len(ENGINE_CALLS) == 13  # garde : aucune route moteur oubliée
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
    await _seed_success_with_point(async_session)
    _ok_identity(monkeypatch)
    admin = get_auth_header(admin_token)
    assert len(ENGINE_CALLS) == 13  # garde : aucune route moteur oubliée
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
        "HOST_IP": hub_host,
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


def test_install_values_host_ip_matches_hub_host(settings):
    """HOST_IP des values d'installation = hub host, jamais get_server_ip() :
    depuis le conteneur hub-api, get_server_ip() retourne l'IP Docker interne
    (10.42.x) — le register poissait la fiche en is_remote=true (422
    remote_app). HOST_IP est cohérent avec HUB_HOST/HUB_URL du même bloc."""
    from app.routes.updates import _install_values

    settings.hub_host = "192.0.2.50"
    fiche = Application(name="Exemple App", slug="exemple-app",
                        git_repo_url="https://github.com/acme/exemple.git")
    allocation = PortAllocation(app_slug="exemple-app", host="192.0.2.50",
                                api_port=9021, frontend_port=4300,
                                frontend_https_port=4301)
    values = _install_values(fiche, allocation, settings)
    assert values["HOST_IP"] == values["HUB_HOST"] == "192.0.2.50"
    # La clé reste servie à l'app (variantes .env du moteur :
    # APP_HOST/HOST_IP/SERVER_IP tombent toutes sur HOST_IP).
    assert "HOST_IP" in values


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


# ── Centre de mises à jour (livraison 4) : statut, Hub, retour manuel ───────


async def test_can_rollback_from_mirror(client, admin_token, async_session):
    """GET /apps/{slug} : l'indice du retour manuel lu du MIROIR (jamais
    le moteur) — le DERNIER job terminal du sujet, tous kinds confondus,
    décide : succeeded ∧ kind ∈ {app, hub} ∧ restore_point conservé ;
    rollback_target = la version d'origine (le « from » du job réussi,
    sinon le from_version de son verdict) ; un rollback réussi en dernier
    ne rouvre pas (ruling mainteneur : point conservé mais un rollback
    n'est pas re-annulable) ; un job actif n'occulte pas le dernier
    terminal (le moteur fera foi à la soumission) ; sujet « hub » servi
    comme les apps (la carte Hub du centre lit la même route)."""
    headers = get_auth_header(admin_token)

    async def case(slug, jobs, expect):
        # Sujet connu du Hub (le GET refuse une app inconnue, comme les
        # autres routes /apps/{slug}) — « hub » excepté : sujet du miroir
        # sans fiche, servi pareil pour la carte Hub du centre.
        if slug != "hub":
            await _seed_fiche(async_session, name=slug, slug=slug,
                              api_url=f"http://{slug}:8000")
        for overrides in jobs:
            await _seed_job(async_session, subject=slug, **overrides)
        r = await client.get(f"{PREFIX}/apps/{slug}", headers=headers)
        assert r.status_code == 200, slug
        assert r.json() == expect, slug

    # Réussie avec point conservé : ouvrable, cible = la version d'origine.
    await case("rb-ok", [dict(
        job_id="20261209-070000-app-rb-ok-aa01", state="succeeded",
        verdict={"reason": "updated", "from_version": "1.0.0",
                "to_version": "1.1.0"},
        versions={"from": "1.0.0", "to": "1.1.0"},
        restore_point="/journal/20261209-070000-app-rb-ok-aa01/restore/"
                      "manifest.json",
        created_at=datetime(2026, 12, 9, 7, 0, 0),
        updated_at=datetime(2026, 12, 9, 7, 5, 0),
    )], {"can_rollback": True, "rollback_target": "1.0.0"})
    # ROLLBACK réussi en dernier : le point d'origine est conservé (tâche 1)
    # mais le sujet ne se re-annule pas — false (ruling mainteneur).
    await case("rb-roule", [
        dict(job_id="20261209-070000-app-rb-roule-aa01", state="succeeded",
             versions={"from": "1.0.0", "to": "1.1.0"},
             restore_point="/journal/20261209-070000-app-rb-roule-aa01/"
                           "restore/manifest.json",
             created_at=datetime(2026, 12, 9, 7, 0, 0)),
        dict(job_id="20261209-080000-rollback-rb-roule-bb02",
             kind="rollback", state="rolled_back", step="rollback",
             verdict={"reason": "rolled_back", "from_version": "1.1.0",
                      "to_version": "1.0.0"},
             restore_point="/journal/20261209-080000-rollback-rb-roule-bb02/"
                           "restore/manifest.json",
             created_at=datetime(2026, 12, 9, 8, 0, 0)),
    ], {"can_rollback": False, "rollback_target": None})
    # Dernier terminal en échec (sans point) : rien à restaurer.
    await case("rb-ko", [dict(
        job_id="20261209-070000-app-rb-ko-aa01", state="failed",
        verdict={"reason": "health", "remedy": "voir les logs"},
        created_at=datetime(2026, 12, 9, 7, 0, 0),
    )], {"can_rollback": False, "rollback_target": None})
    # Aucun job : jamais déployée par le moteur.
    await case("rb-vierge", [], {"can_rollback": False, "rollback_target": None})
    # Un job ACTIF n'occulte pas le dernier TERMINAL (succeeded + point) :
    # l'indice reste vrai, la soumission refusera le 409 de file (le
    # moteur fait foi).
    await case("rb-actif", [
        dict(job_id="20261209-070000-app-rb-actif-aa01", state="succeeded",
             versions={"from": "1.0.0", "to": "1.1.0"},
             restore_point="/journal/20261209-070000-app-rb-actif-aa01/"
                           "restore/manifest.json",
             created_at=datetime(2026, 12, 9, 7, 0, 0)),
        dict(job_id="20261209-080000-app-rb-actif-cc03", state="running",
             step="switch", created_at=datetime(2026, 12, 9, 8, 0, 0)),
    ], {"can_rollback": True, "rollback_target": "1.0.0"})
    # Versions absentes de la ligne : secours sur le verdict.
    await case("rb-verdict", [dict(
        job_id="20261209-070000-app-rb-verdict-aa01", state="succeeded",
        versions=None,
        verdict={"reason": "updated", "from_version": "0.9.4",
                "to_version": "1.0.0"},
        restore_point="/journal/20261209-070000-app-rb-verdict-aa01/"
                      "restore/manifest.json",
        created_at=datetime(2026, 12, 9, 7, 0, 0),
    )], {"can_rollback": True, "rollback_target": "0.9.4"})
    # Installation réussie : le point existe mais la version d'origine est
    # inconnue (l'app n'existait pas) — target null, l'UI n'invente pas.
    await case("rb-install", [dict(
        job_id="20261209-070000-app-rb-install-aa01", state="succeeded",
        mode="install", versions={"from": None, "to": "2.0.0"},
        restore_point="/journal/20261209-070000-app-rb-install-aa01/"
                      "restore/manifest.json",
        created_at=datetime(2026, 12, 9, 7, 0, 0),
    )], {"can_rollback": True, "rollback_target": None})
    # Sujet « hub » : même lecture (la carte Hub du centre), sans fiche.
    await case("hub", [dict(
        job_id="20261209-060000-hub-hub-aa00", kind="hub", state="succeeded",
        versions={"from": "3.125.0", "to": "3.126.0"},
        restore_point="/journal/20261209-060000-hub-hub-aa00/restore/"
                      "manifest.json",
        created_at=datetime(2026, 12, 9, 6, 0, 0),
    )], {"can_rollback": True, "rollback_target": "3.125.0"})
    # Sujet inconnu du Hub : 404, sans parler au moteur (lecture miroir).
    with respx.mock(assert_all_called=False) as mock:
        r404 = await client.get(f"{PREFIX}/apps/inconnue", headers=headers)
    assert r404.status_code == 404
    assert not mock.routes


async def test_rollback_requires_confirmation(client, admin_token,
                                              async_session, tmp_path,
                                              monkeypatch):
    """POST /apps/{slug}/rollback sans {"confirm": true} → 409 AVANT tout
    échange (corps absent, vide ou confirm à false) : le retour manuel
    est explicite — jamais un bouton imprudent (décision 7)."""
    _use_engine(monkeypatch, tmp_path)
    await _seed_fiche(async_session)
    await _seed_success_with_point(async_session)
    with respx.mock(assert_all_called=False) as mock:
        route = mock.post(f"{ENGINE_HOST}/jobs").respond(
            202, json={"job": _submitted_view()})
        for body in (None, {}, {"confirm": False}):
            kwargs = {"json": body} if body is not None else {}
            r = await client.post(ROLLBACK_PATH,
                                  headers=get_auth_header(admin_token),
                                  **kwargs)
            assert r.status_code == 409, body
            assert r.json()["detail"], body
        assert not route.called  # aucun create_job sans confirmation
    assert await async_session.get(UpdateJob, ROLLBACK_ID) is None
    assert await _audits(async_session, "manual_rollback_requested") == []


async def test_rollback_without_restore_point_refuses(client, admin_token,
                                                      async_session,
                                                      tmp_path, monkeypatch):
    """Sans point de restauration conservé → 409 détecté VIA LE MIROIR,
    sans parler au moteur : réussie purgée de son point, dernier terminal
    = rollback réussi (non re-annulable, ruling mainteneur), dernier
    terminal en échec, aucun job terminal."""
    _use_engine(monkeypatch, tmp_path)
    with respx.mock(assert_all_called=False) as mock:
        route = mock.post(f"{ENGINE_HOST}/jobs").respond(
            202, json={"job": _submitted_view()})

        async def refused(slug, jobs):
            await _seed_fiche(async_session, name=slug, slug=slug,
                              api_url=f"http://{slug}:8000")
            for overrides in jobs:
                await _seed_job(async_session, subject=slug, **overrides)
            r = await client.post(f"{PREFIX}/apps/{slug}/rollback",
                                  json={"confirm": True},
                                  headers=get_auth_header(admin_token))
            assert r.status_code == 409, slug
            assert r.json()["detail"], slug

        # Réussie mais point disparu (purgé côté moteur, colonne vide).
        await refused("rb-sans-point", [dict(
            job_id="20261209-070000-app-rb-sans-point-aa01",
            state="succeeded", versions={"from": "1.0.0", "to": "1.1.0"},
            restore_point=None, created_at=datetime(2026, 12, 9, 7, 0, 0))])
        # Dernier terminal = rollback réussi : non re-annulable (ruling).
        await refused("rb-deja-roule", [dict(
            job_id="20261209-080000-rollback-rb-deja-roule-bb02",
            kind="rollback", state="rolled_back", step="rollback",
            restore_point="/journal/20261209-080000-rollback-rb-deja-roule"
                          "-bb02/restore/manifest.json",
            created_at=datetime(2026, 12, 9, 8, 0, 0))])
        # Dernier terminal en échec : pas de mise à jour réussie à défaire.
        await refused("rb-echec", [dict(
            job_id="20261209-070000-app-rb-echec-aa01", state="failed",
            verdict={"reason": "health"}, restore_point=None,
            created_at=datetime(2026, 12, 9, 7, 0, 0))])
        # Aucun job terminal : rien à défaire.
        await refused("rb-vierge", [])
        assert not route.called  # refus local : jamais le moteur
    assert await _audits(async_session, "manual_rollback_requested") == []


async def test_rollback_submits_and_audits(client, admin_token, admin_user,
                                           async_session, tmp_path,
                                           monkeypatch):
    """{"confirm": true} + point conservé → job kind=rollback soumis au
    moteur avec restore_of=le job d'origine, 202 rendu en vue de miroir
    (origin=ui, triggered_by), ligne miroir immédiate et audit
    manual_rollback_requested citant le point choisi."""
    await _seed_fiche(async_session)
    await _seed_success_with_point(async_session)
    _use_engine(monkeypatch, tmp_path)
    with respx.mock(assert_all_called=False) as mock:
        route = mock.post(f"{ENGINE_HOST}/jobs").respond(
            202, json={"job": _submitted_view(
                id=ROLLBACK_ID, kind="rollback", subject="exemple-app",
                request={"restore_of": ORIGIN_ID})})
        r = await client.post(ROLLBACK_PATH, json={"confirm": True},
                              headers=get_auth_header(admin_token))
    assert r.status_code == 202
    body = r.json()
    assert body["id"] == ROLLBACK_ID
    assert body["kind"] == "rollback" and body["subject"] == "exemple-app"
    assert body["state"] == "queued"
    assert body["origin"] == "ui" and body["triggered_by"] == "admin"
    assert body["terminal"] is False and body["remedy"] is None
    # La requête : kind=rollback, restore_of = le job d'origine, sans
    # auto-approbation (le plan du rollback attend l'approbation aussi).
    sent = route.calls.last.request
    assert json.loads(sent.content) == {
        "kind": "rollback", "subject": "exemple-app",
        "dry_run": False, "auto_approve": False,
        "restore_of": ORIGIN_ID}
    assert sent.headers["X-Atelier-Token"] == TOKEN
    # Ligne miroir immédiate : origine UI et admin déclencheur posés.
    row = await async_session.get(UpdateJob, ROLLBACK_ID)
    assert row is not None
    assert row.origin == "ui" and row.triggered_by == "admin"
    assert row.state == "queued" and row.kind == "rollback"
    # Audit : le point choisi et le job d'origine cités, cible = slug.
    audits = await _audits(async_session, "manual_rollback_requested")
    assert len(audits) == 1
    audit = audits[0]
    assert audit.target == "exemple-app"
    assert audit.source_app_slug == "exemple-app"
    assert audit.response_status == 202
    assert audit.user_id == admin_user.id
    assert ORIGIN_ID in audit.details
    assert RESTORE_POINT in audit.details
    assert ROLLBACK_ID in audit.details


async def test_rollback_hub_requires_confirmation(client, admin_token,
                                                  async_session, tmp_path,
                                                  monkeypatch):
    """POST /apps/hub/rollback sans {"confirm": true} → 409 AVANT tout
    échange : le sujet « hub » suit la même règle qu'une app (décision 7),
    SANS fiche — l'exemption du GET (la carte Hub affiche le bouton) ne
    saute jamais la confirmation."""
    _use_engine(monkeypatch, tmp_path)
    await _seed_success_with_point(async_session, job_id=HUB_JOB_ID,
                                   kind="hub", subject="hub")
    with respx.mock(assert_all_called=False) as mock:
        route = mock.post(f"{ENGINE_HOST}/jobs").respond(
            202, json={"job": _submitted_view()})
        for body in (None, {}, {"confirm": False}):
            kwargs = {"json": body} if body is not None else {}
            r = await client.post(HUB_ROLLBACK_PATH,
                                  headers=get_auth_header(admin_token),
                                  **kwargs)
            assert r.status_code == 409, body
            assert r.json()["detail"], body
        assert not route.called  # aucun create_job sans confirmation
    assert await async_session.get(UpdateJob, HUB_ROLLBACK_ID) is None
    assert await _audits(async_session, "manual_rollback_requested") == []


async def test_rollback_hub_submits(client, admin_token, admin_user,
                                    async_session, tmp_path, monkeypatch):
    """Le retour arrière du HUB : le sujet « hub » n'a pas de fiche
    Application — la même exemption que le GET (l'exemption manquante
    rendait le bouton de la carte Hub mort : 404 garanti) ; {"confirm":
    true} + point conservé du job hub réussi → job kind=rollback
    subject=hub soumis au moteur avec restore_of, 202 rendu en vue de
    miroir, audit manual_rollback_requested SANS source_app_slug (le
    sujet n'est pas une app)."""
    await _seed_success_with_point(async_session, job_id=HUB_JOB_ID,
                                   kind="hub", subject="hub")
    _use_engine(monkeypatch, tmp_path)
    with respx.mock(assert_all_called=False) as mock:
        route = mock.post(f"{ENGINE_HOST}/jobs").respond(
            202, json={"job": _submitted_view(
                id=HUB_ROLLBACK_ID, kind="rollback", subject="hub",
                request={"restore_of": HUB_JOB_ID})})
        r = await client.post(HUB_ROLLBACK_PATH, json={"confirm": True},
                              headers=get_auth_header(admin_token))
    assert r.status_code == 202
    body = r.json()
    assert body["id"] == HUB_ROLLBACK_ID
    assert body["kind"] == "rollback" and body["subject"] == "hub"
    assert body["state"] == "queued"
    assert body["origin"] == "ui" and body["triggered_by"] == "admin"
    # La requête : kind=rollback, subject=hub, restore_of = le job hub
    # d'origine, sans auto-approbation.
    sent = route.calls.last.request
    assert json.loads(sent.content) == {
        "kind": "rollback", "subject": "hub",
        "dry_run": False, "auto_approve": False,
        "restore_of": HUB_JOB_ID}
    assert sent.headers["X-Atelier-Token"] == TOKEN
    # Ligne miroir immédiate : origine UI et admin déclencheur posés.
    row = await async_session.get(UpdateJob, HUB_ROLLBACK_ID)
    assert row is not None
    assert row.origin == "ui" and row.triggered_by == "admin"
    assert row.state == "queued" and row.kind == "rollback"
    # Audit : cible = hub, SANS source_app_slug (le sujet n'est pas une
    # app — même contrat que POST /hub), point et job d'origine cités.
    audits = await _audits(async_session, "manual_rollback_requested")
    assert len(audits) == 1
    audit = audits[0]
    assert audit.target == "hub"
    assert audit.source_app_slug is None
    assert audit.response_status == 202
    assert audit.user_id == admin_user.id
    assert HUB_JOB_ID in audit.details
    assert RESTORE_POINT in audit.details
    assert HUB_ROLLBACK_ID in audit.details


async def test_rollback_hub_without_restore_point_refuses(
        client, admin_token, async_session, tmp_path, monkeypatch):
    """Job hub réussi SANS point conservé → 409 détecté VIA LE MIROIR,
    sans parler au moteur (même ruling que les apps)."""
    _use_engine(monkeypatch, tmp_path)
    await _seed_job(async_session, job_id=HUB_JOB_ID, kind="hub",
                    subject="hub", state="succeeded",
                    verdict={"reason": "updated"}, restore_point=None,
                    created_at=datetime(2026, 12, 9, 9, 30, 0))
    with respx.mock(assert_all_called=False) as mock:
        route = mock.post(f"{ENGINE_HOST}/jobs").respond(
            202, json={"job": _submitted_view()})
        r = await client.post(HUB_ROLLBACK_PATH, json={"confirm": True},
                              headers=get_auth_header(admin_token))
        assert r.status_code == 409
        assert r.json()["detail"]
        assert not route.called  # refus local : jamais le moteur
    assert await _audits(async_session, "manual_rollback_requested") == []


async def test_rollback_409_passthrough(client, admin_token, admin_user,
                                        async_session, tmp_path, monkeypatch):
    """Les refus NOMINAUX du moteur sur la soumission du rollback — 409
    (point disparu du disque, garde du moteur ; job en cours) et 400
    (restore_of inconnu) — rendus TELS QUELS : jamais un 502, pas de
    ligne miroir, pas d'audit (l'audit porte les 202)."""
    await _seed_fiche(async_session)
    await _seed_success_with_point(async_session)
    _use_engine(monkeypatch, tmp_path)
    headers = get_auth_header(admin_token)
    conflict = {"detail": "point de restauration introuvable"}
    with respx.mock(assert_all_called=False) as mock:
        route = mock.post(f"{ENGINE_HOST}/jobs").respond(409, json=conflict)
        r = await client.post(ROLLBACK_PATH, json={"confirm": True},
                              headers=headers)
    assert r.status_code == 409
    assert r.json() == conflict
    assert route.called
    assert await async_session.get(UpdateJob, ROLLBACK_ID) is None
    assert await _audits(async_session, "manual_rollback_requested") == []
    refused = {"erreur": "restore_of inconnu"}
    with respx.mock(assert_all_called=False) as mock:
        route = mock.post(f"{ENGINE_HOST}/jobs").respond(400, json=refused)
        r = await client.post(ROLLBACK_PATH, json={"confirm": True},
                              headers=headers)
    assert r.status_code == 400
    assert r.json() == refused
    assert await async_session.get(UpdateJob, ROLLBACK_ID) is None
    assert await _audits(async_session, "manual_rollback_requested") == []


async def test_rollback_503s(client, admin_token, admin_user, async_session,
                             tmp_path, monkeypatch):
    """Les TROIS 503 du retour manuel — jeton absent, jeton inutilisable
    comme en-tête, moteur injoignable — verbatim et distincts, la lecture
    du jeton AVANT tout échange (même mécanique que les autres routes)."""
    await _seed_fiche(async_session)
    await _seed_success_with_point(async_session)
    headers = get_auth_header(admin_token)
    # 1) Jeton atelier absent.
    _no_token(monkeypatch, tmp_path)
    r = await client.post(ROLLBACK_PATH, json={"confirm": True},
                          headers=headers)
    assert r.status_code == 503
    detail = r.json()["detail"]
    assert "atelier_token" in detail
    assert UNREACHABLE_HINT not in detail
    # 2) Jeton présent mais inutilisable comme en-tête (non ASCII).
    _use_engine(monkeypatch, tmp_path, token="jeton-\u00e9-non-ascii")
    r = await client.post(ROLLBACK_PATH, json={"confirm": True},
                          headers=headers)
    assert r.status_code == 503
    detail = r.json()["detail"]
    assert "en-tête" in detail
    assert UNREACHABLE_HINT not in detail
    # 3) Moteur injoignable : le hint verbatim.
    _use_engine(monkeypatch, tmp_path)
    with respx.mock(assert_all_called=False) as mock:
        mock.post(f"{ENGINE_HOST}/jobs").mock(
            side_effect=httpx.ConnectError("Connection refused"))
        r = await client.post(ROLLBACK_PATH, json={"confirm": True},
                              headers=headers)
    assert r.status_code == 503
    assert UNREACHABLE_HINT in r.json()["detail"]
    assert await _audits(async_session, "manual_rollback_requested") == []


async def test_submit_hub_update_waits_for_approval(client, admin_token,
                                                    admin_user,
                                                    async_session, tmp_path,
                                                    monkeypatch):
    """POST /hub : job kind=hub subject=hub soumis SANS auto-approbation
    (décision 7 : plan puis confirmation — l'ancien bouton auto-approuvait),
    202 rendu en vue de miroir (origin=ui), audit update_job_triggered
    cible « hub » SANS source_app_slug (le sujet n'est pas une app)."""
    _use_engine(monkeypatch, tmp_path)
    with respx.mock(assert_all_called=False) as mock:
        route = mock.post(f"{ENGINE_HOST}/jobs").respond(
            202, json={"job": _submitted_view(
                id=HUB_JOB_ID, kind="hub", subject="hub", request={})})
        r = await client.post(f"{PREFIX}/hub",
                              headers=get_auth_header(admin_token))
    assert r.status_code == 202
    body = r.json()
    assert body["id"] == HUB_JOB_ID
    assert body["kind"] == "hub" and body["subject"] == "hub"
    assert body["state"] == "queued"
    assert body["origin"] == "ui" and body["triggered_by"] == "admin"
    # La requête : PAS d'auto-approbation (le job s'arrête en
    # awaiting_approval), pas d'identité (le Hub se met à jour par le méta).
    sent = route.calls.last.request
    assert json.loads(sent.content) == {
        "kind": "hub", "subject": "hub",
        "dry_run": False, "auto_approve": False}
    assert sent.headers["X-Atelier-Token"] == TOKEN
    row = await async_session.get(UpdateJob, HUB_JOB_ID)
    assert row is not None
    assert row.origin == "ui" and row.triggered_by == "admin"
    audits = await _audits(async_session, "update_job_triggered")
    assert len(audits) == 1
    audit = audits[0]
    assert audit.target == "hub"
    assert audit.source_app_slug is None
    assert audit.response_status == 202
    assert audit.user_id == admin_user.id
    assert HUB_JOB_ID in audit.details


async def test_hub_update_status_passthrough(client, admin_token, tmp_path,
                                             monkeypatch):
    """GET /status : passthrough du moteur (/update/status), le jeton
    partagé transmis ; ?refresh=1 forwardé tel quel (le moteur ignore son
    cache TTL), absent sinon. Le mock porte la SHAPE RÉELLE du moteur
    (update_serve._component_status : name, path, version, version_target,
    branch, commits_behind, drifted, deployment, dirty, update_available,
    error) — le front lit meta.version/version_target : le test reste la
    documentation du passthrough, jamais une shape inventée."""
    _use_engine(monkeypatch, tmp_path)
    payload = {
        "service": "ok",
        "checked_at": "2026-12-09T09:00:00+00:00",
        "meta": {
            "name": "POULIDOR", "path": ".",
            "version": "3.126.0", "version_target": "3.127.0",
            "branch": "main", "commits_behind": 2, "dirty": False,
            "drifted": [], "deployment": False, "update_available": True,
            "error": None,
        },
        "components": {
            "HUB_base": {
                "name": "HUB_base", "path": "HUB_base",
                "version": "3.126.0", "version_target": "3.127.0",
                "branch": "main", "commits_behind": 2, "dirty": False,
                "drifted": [], "deployment": False,
                "update_available": True, "error": None,
            },
        },
    }
    with respx.mock(assert_all_called=False) as mock:
        route = mock.get(f"{ENGINE_HOST}/update/status").respond(
            200, json=payload)
        r = await client.get(f"{PREFIX}/status?refresh=1",
                             headers=get_auth_header(admin_token))
    assert r.status_code == 200
    assert r.json() == payload  # la shape est celle du moteur, telle quelle
    assert dict(route.calls.last.request.url.params) == {"refresh": "1"}
    assert route.calls.last.request.headers["X-Atelier-Token"] == TOKEN
    # Cache Hub du statut (cache TTL, header X-Updates-Cache) : purge
    # entre les deux blocs pour que le 2e exerce réellement le
    # passthrough sans query — sinon le hit du cache servirait la 2e
    # réponse sans appel moteur.
    updates_routes._STATUS_CACHE.invalidate_all()
    with respx.mock(assert_all_called=False) as mock:
        route = mock.get(f"{ENGINE_HOST}/update/status").respond(
            200, json=payload)
        r = await client.get(f"{PREFIX}/status",
                             headers=get_auth_header(admin_token))
    assert r.status_code == 200
    assert not dict(route.calls.last.request.url.params)  # sans query


# ── Cache Hub du statut (header X-Updates-Cache, bypass ?refresh=1) ─────────


@pytest.fixture
def _fresh_status_cache(monkeypatch):
    """Cache statut NEUF par test (reset entre tests) + horloge
    manœuvrable. L'horloge factice démarre au monotonic réel et ne
    bouge que si le test avance ``fake["now"]`` ; monkeypatch réinsère
    un TTLCache(300) vierge pour le test puis restaure l'original
    (jamais écrit) — aucune fuite de clé entre tests."""
    fake = {"now": time.monotonic()}
    monkeypatch.setattr("app.routes.updates._STATUS_CACHE",
                        TTLCache(300, clock=lambda: fake["now"]))
    return fake


async def test_status_cache_hit_second_call(client, admin_token, tmp_path,
                                            monkeypatch,
                                            _fresh_status_cache):
    """Cache Hub 300 s : deux GET /status rapprochés → UNE SEULE réponse
    moteur ; la 1ʳᵉ porte X-Updates-Cache: miss, la 2ᵉ hit avec un corps
    strictement identique (le header est le seul ajout au passthrough)."""
    _use_engine(monkeypatch, tmp_path)
    payload = {
        "service": "ok",
        "checked_at": "2026-12-10T09:00:00+00:00",
        "meta": {"version": "3.129.0", "version_target": "3.130.0",
                 "update_available": True},
    }
    with respx.mock(assert_all_called=False) as mock:
        route = mock.get(f"{ENGINE_HOST}/update/status").respond(
            200, json=payload)
        r1 = await client.get(f"{PREFIX}/status",
                              headers=get_auth_header(admin_token))
        r2 = await client.get(f"{PREFIX}/status",
                              headers=get_auth_header(admin_token))
    assert r1.status_code == 200 and r2.status_code == 200
    assert r1.headers["X-Updates-Cache"] == "miss"
    assert r2.headers["X-Updates-Cache"] == "hit"
    assert r1.json() == payload
    assert r2.json() == payload
    assert route.call_count == 1  # le moteur n'a été payé qu'une fois


async def test_status_refresh_bypasses_cache(client, admin_token, tmp_path,
                                             monkeypatch,
                                             _fresh_status_cache):
    """?refresh=1 : bypass du cache Hub, refetch réel à CHAQUE appel —
    le param reste forwardé au démon (le moteur ignore aussi son TTL)."""
    _use_engine(monkeypatch, tmp_path)
    payload = {
        "service": "ok",
        "checked_at": "2026-12-10T09:00:00+00:00",
        "meta": {"version": "3.129.0", "version_target": "3.130.0",
                 "update_available": True},
    }
    with respx.mock(assert_all_called=False) as mock:
        route = mock.get(f"{ENGINE_HOST}/update/status").respond(
            200, json=payload)
        r1 = await client.get(f"{PREFIX}/status?refresh=1",
                              headers=get_auth_header(admin_token))
        r2 = await client.get(f"{PREFIX}/status?refresh=1",
                              headers=get_auth_header(admin_token))
    assert r1.status_code == 200 and r2.status_code == 200
    assert r1.headers["X-Updates-Cache"] == "refresh"
    assert r2.headers["X-Updates-Cache"] == "refresh"
    assert route.call_count == 2  # bypass : deux fetch réels
    assert dict(route.calls.last.request.url.params) == {"refresh": "1"}


async def test_status_cache_expires(client, admin_token, tmp_path,
                                    monkeypatch, _fresh_status_cache):
    """Après TTL 300 s (horloge du cache avancée de 301 s), un GET sans
    refresh refetch le moteur : header miss, jamais de hit périmé."""
    _use_engine(monkeypatch, tmp_path)
    payload = {
        "service": "ok",
        "checked_at": "2026-12-10T09:00:00+00:00",
        "meta": {"version": "3.129.0", "version_target": "3.130.0",
                 "update_available": True},
    }
    with respx.mock(assert_all_called=False) as mock:
        route = mock.get(f"{ENGINE_HOST}/update/status").respond(
            200, json=payload)
        r1 = await client.get(f"{PREFIX}/status",
                              headers=get_auth_header(admin_token))
        _fresh_status_cache["now"] += 301  # > TTL 300 : expiré
        r2 = await client.get(f"{PREFIX}/status",
                              headers=get_auth_header(admin_token))
    assert r1.headers["X-Updates-Cache"] == "miss"
    assert r2.headers["X-Updates-Cache"] == "miss"
    assert route.call_count == 2


async def test_status_error_not_cached(client, admin_token, tmp_path,
                                       monkeypatch, _fresh_status_cache):
    """Panne moteur : 503 verbalisé en direct, RIEN en cache — moteur
    de retour, l'appel suivant refetch (miss, JAMAIS de hit après une
    erreur)."""
    _use_engine(monkeypatch, tmp_path)
    payload = {
        "service": "ok",
        "checked_at": "2026-12-10T09:00:00+00:00",
        "meta": {"version": "3.129.0", "version_target": "3.130.0",
                 "update_available": True},
    }
    with respx.mock(assert_all_called=False) as mock:
        route = mock.get(f"{ENGINE_HOST}/update/status").mock(
            side_effect=httpx.ConnectError("connexion refusée"))
        r1 = await client.get(f"{PREFIX}/status",
                              headers=get_auth_header(admin_token))
        route.respond(200, json=payload)  # le moteur revient
        r2 = await client.get(f"{PREFIX}/status",
                              headers=get_auth_header(admin_token))
    assert r1.status_code == 503
    assert "hubctl-update" in r1.json()["detail"]  # hint verbalisé en direct
    assert r2.status_code == 200
    assert r2.headers["X-Updates-Cache"] == "miss"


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
        ("get", f"{PREFIX}/apps/exemple-app", None),
        ("post", ROLLBACK_PATH, {"confirm": True}),
        ("post", f"{PREFIX}/hub", None),
        ("get", f"{PREFIX}/status", None),
        ("get", STATS_PATH, None),
        ("get", DAEMON_PATH, None),
    )
    for verb, path, body in calls:
        kwargs = {"json": body} if body is not None else {}
        r = await getattr(client, verb)(path, headers=headers, **kwargs)
        assert r.status_code == 403, path


# ── Cockpit : métriques serveur de l'hôte (relocat legacy) ──────────────────
#
# GET /api/admin/system/stats a survécu au retrait de l'ancien module
# system_update.py (seul consommateur : cockpit.js) et vit désormais dans
# routes/updates.py (second router, même URL, même helper tolérant). Les
# tests ont déménagé du supprimé test_system_update_routes.py, verbatim
# quand c'était possible.


async def test_stats_passthrough_200(client, admin_token, tmp_path,
                                     monkeypatch):
    """GET /stats → payload métriques hôte transmis tel quel (contrat
    hubctl) + header token transmis.

    Le Hub ne déduit RIEN de la shape : {service, timestamp,
    uptime_seconds, cpu, memory, disk} est décidé côté hubctl (cockpit
    admin), le proxy est un miroir strict.
    """
    _use_engine(monkeypatch, tmp_path)
    payload = {
        "service": "ok",
        "timestamp": "2026-11-16T10:00:00",
        "uptime_seconds": 123456,
        "cpu": {"percent": 12.5, "cores": 8, "load1": 0.42},
        "memory": {"total_mb": 16384, "used_mb": 8192,
                   "available_mb": 8192, "percent": 50.0,
                   "swap_percent": 1.5},
        "disk": {"path": "/", "total_gb": 500, "used_gb": 250,
                 "free_gb": 250, "percent": 50.0},
    }
    with respx.mock(assert_all_called=False) as mock:
        route = mock.get(f"{ENGINE_HOST}/stats").respond(200, json=payload)
        r = await client.get(STATS_PATH,
                             headers=get_auth_header(admin_token))
    assert r.status_code == 200
    assert r.json() == payload
    assert route.called
    sent = route.calls.last.request
    assert sent.headers["X-Atelier-Token"] == TOKEN


async def test_stats_unreachable_returns_200(client, admin_token, tmp_path,
                                             monkeypatch):
    """Agent hôte injoignable → 200 {"service": "unreachable", "hint": …}.

    Les métriques du cockpit sont une information, pas une erreur : la
    tuile doit dégrader proprement (recette vault /status du helper
    tolérant — le cockpit n'accepte pas un 503).
    """
    _use_engine(monkeypatch, tmp_path)
    with respx.mock(assert_all_called=False) as mock:
        mock.get(f"{ENGINE_HOST}/stats").mock(
            side_effect=httpx.ConnectError("Connection refused"))
        r = await client.get(STATS_PATH,
                             headers=get_auth_header(admin_token))
    assert r.status_code == 200
    body = r.json()
    assert body["service"] == "unreachable"
    assert body["hint"]


async def test_stats_timeout_follows_setting(client, admin_token, tmp_path,
                                             monkeypatch):
    """Timeout du proxy /stats branché sur settings.update_timeout
    (régression).

    Le GET tolérant utilisait un 10.0 s codé en dur : à froid (cache TTL
    60 s expiré) la collecte de statut côté hôte (git fetch des dépôts)
    prend ~10.2 s sur le parc réel — le premier appel répondait
    « unreachable » (timeout proxy) puis le suivant « ok » : tuile
    cockpit instable à chaque cycle TTL. Sentinelle 12.34 passée à la
    setting + capture du kwarg timeout du httpx.AsyncClient (respx ne
    simule pas les timeouts sur transport mocké) : prouve le
    branchement à la setting, pas seulement la valeur par défaut.
    """
    captured = []
    real_client = httpx.AsyncClient

    class SpyAsyncClient(real_client):
        def __init__(self, *args, **kwargs):
            captured.append(kwargs.get("timeout"))
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", SpyAsyncClient)
    monkeypatch.setattr(get_settings(), "update_timeout", 12.34)
    _use_engine(monkeypatch, tmp_path)
    with respx.mock(assert_all_called=False) as mock:
        stats_route = mock.get(f"{ENGINE_HOST}/stats").respond(
            200, json={"service": "ok"})
        r = await client.get(STATS_PATH,
                             headers=get_auth_header(admin_token))
    assert r.status_code == 200
    assert stats_route.called
    assert captured, "aucun httpx.AsyncClient construit par le proxy /stats"
    assert all(t == 12.34 for t in captured), captured


async def test_stats_requires_auth(client, user_token, tmp_path,
                                   monkeypatch):
    """Sans token Hub → 401 ; user non-admin → 403."""
    _use_engine(monkeypatch, tmp_path)
    assert (await client.get(STATS_PATH)).status_code == 401
    headers = get_auth_header(user_token)
    assert (await client.get(STATS_PATH,
                             headers=headers)).status_code == 403


# ── Cockpit : sonde daemon (badge « Daemon opérationnel / hors ligne ») ─────
#
# GET /api/admin/system/daemon — get_engine().health() (SANS jeton) : la
# sonde du badge cockpit, même conduite tolérante que /stats (toujours
# 200 — la panne est une information). Payload /health du moteur transmis
# tel quel derrière le verdict {"daemon": "ok"} : le Hub n'invente aucun
# champ.


async def test_daemon_probe_ok(client, admin_token, tmp_path, monkeypatch):
    """Démon vivace → 200 {"daemon": "ok", **payload /health} : passthrough
    honnête du payload, et la sonde SANS jeton ne transmet pas
    l'en-tête X-Atelier-Token."""
    _use_engine(monkeypatch, tmp_path)
    payload = {"service": "update-agent", "ok": True,
               "engine": "1.2.3", "job_active": False}
    with respx.mock(assert_all_called=False) as mock:
        route = mock.get(f"{ENGINE_HOST}/health").respond(200, json=payload)
        r = await client.get(DAEMON_PATH,
                             headers=get_auth_header(admin_token))
    assert r.status_code == 200
    assert r.json() == {"daemon": "ok", **payload}
    assert route.called
    assert "X-Atelier-Token" not in route.calls.last.request.headers


async def test_daemon_probe_unreachable(client, admin_token, tmp_path,
                                        monkeypatch):
    """Moteur injoignable → 200 {"daemon": "unreachable", "hint": verbatim}
    — même conduite que /stats : le badge cockpit dégrade, il ne reçoit
    jamais d'erreur à présenter."""
    _use_engine(monkeypatch, tmp_path)
    with respx.mock(assert_all_called=False) as mock:
        mock.get(f"{ENGINE_HOST}/health").mock(
            side_effect=httpx.ConnectError("Connection refused"))
        r = await client.get(DAEMON_PATH,
                             headers=get_auth_header(admin_token))
    assert r.status_code == 200
    assert r.json() == {
        "daemon": "unreachable",
        "hint": ("vérifier hubctl-update.service "
                 "(systemctl status hubctl-update)"),
    }


async def test_daemon_probe_error_off_contract(client, admin_token, tmp_path,
                                               monkeypatch):
    """Réponse hors contrat du moteur (500) → 200 {"daemon": "error",
    "detail"} verbalisé court — le corps du moteur n'est jamais présenté
    comme un état exploitable (style _off_contract_502)."""
    _use_engine(monkeypatch, tmp_path)
    with respx.mock(assert_all_called=False) as mock:
        mock.get(f"{ENGINE_HOST}/health").respond(
            500, json={"detail": "boom"})
        r = await client.get(DAEMON_PATH,
                             headers=get_auth_header(admin_token))
    assert r.status_code == 200
    body = r.json()
    assert body["daemon"] == "error"
    assert body["detail"] == ("Le moteur de mise à jour a répondu un code "
                              "hors contrat (HTTP 500).")


async def test_daemon_probe_no_token_unreachable(client, admin_token,
                                                 tmp_path, monkeypatch):
    """Jeton atelier absent côté Hub → get_engine renonce AVANT tout
    échange : sonde « unreachable » (l'état du démon est inconnu), et
    aucun appel HTTP n'est tenté (respx sans route : tout échange
    lèverait AllMockedAssertionError)."""
    _no_token(monkeypatch, tmp_path)
    with respx.mock(assert_all_called=False):
        r = await client.get(DAEMON_PATH,
                             headers=get_auth_header(admin_token))
    assert r.status_code == 200
    assert r.json() == {
        "daemon": "unreachable",
        "hint": ("vérifier hubctl-update.service "
                 "(systemctl status hubctl-update)"),
    }
