# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Tests du service atelier (workshop_service) — cycle pilotable depuis l'UI HUB.

Pattern : subprocess mockés (_FakeProc/_install_fake_exec), DB sqlite
in-memory (conftest). Le contrat .workshop.env (7 clés hubctl v0.6.1)
est figé ici : toute divergence doit faire crier ces tests.
"""
import pytest

import app.workshop_service as ws
from app.models import WorkshopOperation
from app.update_engine import EngineUnreachable


@pytest.mark.asyncio
async def test_workshop_operation_model_persists(async_session):
    op = WorkshopOperation(
        app_slug="wstest", operation="update", status="pending",
        triggered_by="admin",
    )
    async_session.add(op)
    await async_session.commit()
    await async_session.refresh(op)
    assert op.id is not None
    assert op.status == "pending"
    assert op.current_step is None
    assert op.started_at is not None


@pytest.mark.asyncio
async def test_workshop_retention_setting_default():
    from app.config import get_settings
    assert get_settings().workshop_retention_days == 30


# ── Noyau : contrat .workshop.env, git, allocation ──


def test_ws_env_keys_contract():
    """Contrat de dualité : format exact hubctl v0.6.1 (7 clés, ordre canonique).
    Si hubctl évolue, ce test doit crier des deux côtés."""
    assert ws.WS_ENV_KEYS == [
        "APP_SLUG", "API_PORT", "FRONTEND_PORT", "FRONTEND_HTTPS_PORT",
        "WS_REF", "WS_COMMIT", "APP_SUBNET",
    ]


def test_read_env_file(tmp_path):
    f = tmp_path / "ws.env"
    f.write_text("APP_SLUG=x-ws\nAPI_PORT=10000\n# comment\n\nWS_REF=main\n")
    assert ws._read_env_file(f) == {"APP_SLUG": "x-ws", "API_PORT": "10000", "WS_REF": "main"}


def test_write_ws_env_full_order(tmp_path):
    f = tmp_path / ".workshop.env"
    ws._write_ws_env_full(f, {
        "WS_COMMIT": "abc", "APP_SLUG": "x-ws", "API_PORT": "10000",
        "FRONTEND_PORT": "5200", "FRONTEND_HTTPS_PORT": "5201",
        "WS_REF": "main", "APP_SUBNET": "10.210.0.0/24",
    })
    lines = f.read_text().strip().splitlines()
    keys = [l.split("=")[0] for l in lines]
    assert keys == ws.WS_ENV_KEYS


def test_get_workshop_state_absent(tmp_path, monkeypatch):
    monkeypatch.setattr(ws, "get_apps_dir", lambda: tmp_path)
    st = ws.get_workshop_state("wstest")
    assert st == {"exists": False, "ws_slug": None, "ws_ref": None, "ws_commit": None,
                  "api_port": None, "frontend_port": None, "subnet": None,
                  "git_ok": False, "version": None}


def test_get_workshop_state_present(tmp_path, monkeypatch):
    app = tmp_path / "wstest"; app.mkdir()
    (app / ".workshop.env").write_text(
        "APP_SLUG=wstest-ws\nAPI_PORT=10000\nFRONTEND_PORT=5200\n"
        "FRONTEND_HTTPS_PORT=5201\nWS_REF=main\nWS_COMMIT=abc123def\n"
        "APP_SUBNET=10.210.0.0/24\n")
    (app / "VERSION").write_text("0.8.3\n")
    monkeypatch.setattr(ws, "get_apps_dir", lambda: tmp_path)
    monkeypatch.setattr(ws, "_git_state", lambda d: {"ok": True, "branch": "main", "head": "abc"})
    st = ws.get_workshop_state("wstest")
    assert st["exists"] is True
    assert st["ws_slug"] == "wstest-ws"
    assert st["ws_ref"] == "main" and st["ws_commit"] == "abc123def"
    assert st["version"] == "0.8.3" and st["git_ok"] is True


def test_alloc_ports_skips_used():
    used = set(range(10000, 10010)) | set(range(5200, 5210))
    res = ws._alloc_ports(used)
    assert res == (10010, 5210)


def test_alloc_ports_exhausted(monkeypatch):
    monkeypatch.setattr(ws, "WS_API_PORT_RANGE", (10000, 10002))
    used = {10000, 10001, 10002}
    assert ws._alloc_ports(used) is None


def test_alloc_subnet_first_free(monkeypatch):
    monkeypatch.setattr(ws, "_docker_used_subnets", lambda: set())
    monkeypatch.setattr(ws, "_used_ws_subnets", lambda: set())
    assert ws._alloc_subnet() == "10.210.0.0/24"


def test_alloc_subnet_skips_used(monkeypatch):
    monkeypatch.setattr(ws, "_docker_used_subnets", lambda: {"10.210.0.0/24"})
    monkeypatch.setattr(ws, "_used_ws_subnets", lambda: {"10.210.1.0/24"})
    assert ws._alloc_subnet() == "10.210.2.0/24"


def test_alloc_subnet_overlap_broad(monkeypatch):
    monkeypatch.setattr(ws, "_docker_used_subnets", lambda: {"10.0.0.0/8"})
    monkeypatch.setattr(ws, "_used_ws_subnets", lambda: set())
    assert ws._alloc_subnet() is None


async def test_has_active_workshop_operation(async_session):
    from app.models import WorkshopOperation
    assert await ws.has_active_workshop_operation(async_session) is False
    async_session.add(WorkshopOperation(app_slug="a", operation="update", status="running"))
    await async_session.commit()
    assert await ws.has_active_workshop_operation(async_session) is True
    assert await ws.has_active_workshop_operation(async_session, slug="b") is False


async def test_has_active_workshop_operation_multiple_rows(async_session):
    """Race double-clic : 2+ lignes pending/running ne doivent pas lever
    MultipleResultsFound (500) — garde limit(1), pattern has_active_deployment."""
    async_session.add(WorkshopOperation(app_slug="a", operation="update", status="running"))
    async_session.add(WorkshopOperation(app_slug="a", operation="create", status="pending"))
    await async_session.commit()
    assert await ws.has_active_workshop_operation(async_session) is True
    assert await ws.has_active_workshop_operation(async_session, slug="a") is True


# ── Opérations create / update ──
# Patterns subprocess mockés : les commandes passent par _run_cmd importé de
# host_commands → monkeypatcher host_commands.asyncio.create_subprocess_exec
# (le même module asyncio global d'hier à aujourd'hui : les points de patch
# historiques restent valables tels quels).

import asyncio

from sqlalchemy import select

import app.host_commands as ds


class _FakeProc:
    def __init__(self, returncode=0, out=b""):
        self.returncode = None
        self._returncode = returncode
        self._out = out

    async def communicate(self):
        self.returncode = self._returncode
        return self._out, b""

    def kill(self):
        pass


def _install_exec(monkeypatch, results):
    """results: liste (returncode, stdout) consommée dans l'ordre (git+docker mélangés)."""
    calls = []
    queue = list(results)

    async def _fake_exec(*cmd, cwd=None, env=None, stdout=None, stderr=None):
        calls.append({"cmd": cmd, "cwd": str(cwd), "env": env or {}})
        rc, out = queue.pop(0) if queue else (0, b"")
        return _FakeProc(rc, out)

    monkeypatch.setattr(ds.asyncio, "create_subprocess_exec", _fake_exec)
    return calls


async def _no_token():
    return None


def _no_github_token(monkeypatch):
    """Fetch sans PAT — isole les fetch authentifiés de la DB réelle
    (ws.async_session_maker est bindé à l'import, hors patch conftest)."""
    monkeypatch.setattr(ws, "_github_token", _no_token)


def _mk_app(tmp_path, monkeypatch, *, with_ws=False, version="0.8.3"):
    app = tmp_path / "wstest"; app.mkdir(exist_ok=True)
    (app / "docker-compose.yml").write_text("services: {}\n")
    # Makefile : _op_ship préfère make build/up quand il existe (parité hubctl)
    (app / "Makefile").write_text("build:\nup:\n")
    (app / "VERSION").write_text(version + "\n")
    (app / ".env").write_text("API_PORT=9001\nFRONTEND_PORT=4201\nAPP_VERSION=0.8.2\n")
    if with_ws:
        ws._write_ws_env_full(app / ".workshop.env", {
            "APP_SLUG": "wstest-ws", "API_PORT": "10000", "FRONTEND_PORT": "5200",
            "FRONTEND_HTTPS_PORT": "5201", "WS_REF": "main", "WS_COMMIT": "prev123",
            "APP_SUBNET": "10.210.0.0/24",
        })
    monkeypatch.setattr(ws, "get_apps_dir", lambda: tmp_path)
    return app


async def _mk_op(async_session, op="update", slug="wstest"):
    o = WorkshopOperation(app_slug=slug, operation=op, status="pending",
                          triggered_by="admin")
    async_session.add(o)
    await async_session.commit()
    await async_session.refresh(o)
    # Évince l'objet de l'identity map : les écritures de fond passent par une
    # autre session (maker patché) — sans expunge, async_session.get() rendrait
    # l'instance en cache ("pending") sans relire la ligne (pattern du
    # _refresh_expunged local).
    async_session.expunge(o)
    return o


async def test_op_update_nominal(tmp_path, monkeypatch, async_session):
    app = _mk_app(tmp_path, monkeypatch, with_ws=True)
    op = await _mk_op(async_session)
    # File ajustée à l'ordre réel des commandes émises par _op_update
    # (latitude explicite du brief — invariant = résultat final + build_calls) :
    seq = [
        (0, b".git\n"),           # _git_state : rev-parse --git-dir
        (0, b"https://origin\n"), # _git_state : remote get-url origin
        (0, b"prev123\n"),        # _git_state : rev-parse HEAD
        (0, b"main\n"),           # _git_state : rev-parse --abbrev-ref HEAD
        (0, b""),                 # _worktree_clean : status --porcelain (vide)
        (0, b"main\n"),           # _worktree_clean : abbrev-ref (base @{u})
        (0, b""),                 # _worktree_clean : log @{u}..HEAD (vide = clean)
        (0, b""),                 # git fetch --quiet origin --tags
        (0, b"new456\n"),         # rev-parse origin/main (cible)
        (0, b""),                 # git checkout --quiet new456 (detached)
        (0, b""),                 # docker compose build
        (0, b""),                 # docker compose up -d
    ]
    calls = _install_exec(monkeypatch, seq)
    _no_github_token(monkeypatch)

    async def _fake_healthy(port, timeout=60):
        return True

    monkeypatch.setattr(ws, "_wait_healthy", _fake_healthy)
    await ws._run_workshop_operation(op.id, "wstest", "update")
    env = ws._read_env_file(app / ".workshop.env")
    assert env["WS_COMMIT"] == "new456" and env["WS_REF"] == "main"
    build_calls = [c for c in calls
                   if list(c["cmd"][:2]) == ["docker", "compose"] and "build" in c["cmd"]]
    assert build_calls and build_calls[0]["env"].get("APP_SLUG") == "wstest-ws"
    assert build_calls[0]["env"].get("APP_VERSION") == "0.8.3"


async def test_op_update_idempotent(tmp_path, monkeypatch, async_session):
    _mk_app(tmp_path, monkeypatch, with_ws=True)  # WS_COMMIT=prev123
    op = await _mk_op(async_session)
    calls = _install_exec(monkeypatch, [])

    async def _origin_main(app_dir):
        return "prev123"  # == WS_COMMIT → déjà à jour

    monkeypatch.setattr(ws, "_origin_main", _origin_main)
    _no_github_token(monkeypatch)
    monkeypatch.setattr(ws, "_worktree_clean", lambda d: asyncio.sleep(0, result=True))
    monkeypatch.setattr(ws, "_git_state",
                        lambda d: asyncio.sleep(0, result={"ok": True, "branch": "main", "head": "prev123"}))
    await ws._run_workshop_operation(op.id, "wstest", "update")
    docker_calls = [c for c in calls if list(c["cmd"][:1]) == ["docker"]]
    assert docker_calls == []  # aucun rebuild
    async_session_explicit = await async_session.get(WorkshopOperation, op.id)
    assert async_session_explicit.status == "success"


async def test_op_update_refuse_worktree_sale(tmp_path, monkeypatch, async_session):
    _mk_app(tmp_path, monkeypatch, with_ws=True)
    op = await _mk_op(async_session)
    calls = _install_exec(monkeypatch, [])
    monkeypatch.setattr(ws, "_git_state",
                        lambda d: asyncio.sleep(0, result={"ok": True, "branch": "main", "head": "prev123"}))
    monkeypatch.setattr(ws, "_worktree_clean", lambda d: asyncio.sleep(0, result=False))
    await ws._run_workshop_operation(op.id, "wstest", "update")
    failed = await async_session.get(WorkshopOperation, op.id)
    assert failed.status == "failed"
    assert "working tree" in failed.logs.lower()
    assert calls == []  # rien d'exécuté après le refus


async def test_op_update_rollback_build_ko(tmp_path, monkeypatch, async_session):
    app = _mk_app(tmp_path, monkeypatch, with_ws=True)
    op = await _mk_op(async_session)
    monkeypatch.setattr(ws, "_git_state",
                        lambda d: asyncio.sleep(0, result={"ok": True, "branch": "main", "head": "prev123"}))
    monkeypatch.setattr(ws, "_worktree_clean", lambda d: asyncio.sleep(0, result=True))
    monkeypatch.setattr(ws, "_origin_main", lambda d: asyncio.sleep(0, result="new456"))
    _no_github_token(monkeypatch)

    calls = []

    def _exec(cmd, **kw):
        calls.append({"cmd": cmd})
        if "build" in cmd:
            return _FakeProc(1, b"build failed")
        return _FakeProc(0, b"")

    async def _fake_exec(*cmd, cwd=None, env=None, stdout=None, stderr=None):
        return _exec(cmd)

    monkeypatch.setattr(ds.asyncio, "create_subprocess_exec", _fake_exec)
    await ws._run_workshop_operation(op.id, "wstest", "update")
    failed = await async_session.get(WorkshopOperation, op.id)
    assert failed.status == "failed"
    # git restauré (checkout main + reset prev123 passés)
    git_calls = [c["cmd"] for c in calls if c["cmd"][0] == "git"]
    flat = [" ".join(c) for c in git_calls]
    assert any("reset" in f and "prev123" in f for f in flat), flat
    # .workshop.env NON mis à jour
    env = ws._read_env_file(app / ".workshop.env")
    assert env["WS_COMMIT"] == "prev123"


async def test_op_create_nominal(tmp_path, monkeypatch, async_session):
    app = _mk_app(tmp_path, monkeypatch)  # sans .workshop.env
    op = await _mk_op(async_session, op="create")
    monkeypatch.setattr(ws, "_git_state",
                        lambda d: asyncio.sleep(0, result={"ok": True, "branch": "main", "head": "abc000"}))
    monkeypatch.setattr(ws, "_alloc_ports", lambda used=None: (10002, 5202))
    monkeypatch.setattr(ws, "_alloc_subnet", lambda: "10.210.3.0/24")

    async def _fake_healthy(port, timeout=60):
        return True

    monkeypatch.setattr(ws, "_wait_healthy", _fake_healthy)
    calls = _install_exec(monkeypatch, [(0, b"") for _ in range(10)])
    await ws._run_workshop_operation(op.id, "wstest", "create")
    env = ws._read_env_file(app / ".workshop.env")
    assert env["APP_SLUG"] == "wstest-ws"
    assert env["API_PORT"] == "10002" and env["FRONTEND_PORT"] == "5202"
    assert env["WS_REF"] == "main" and env["WS_COMMIT"] == "abc000"
    assert env["APP_SUBNET"] == "10.210.3.0/24"
    done = await async_session.get(WorkshopOperation, op.id)
    assert done.status == "success"
    # clone DB via alpine cp
    clone_calls = [c["cmd"] for c in calls
                   if list(c["cmd"][:1]) == ["docker"] and "alpine" in " ".join(c["cmd"])]
    assert clone_calls


async def test_op_create_refuse_existant(tmp_path, monkeypatch, async_session):
    _mk_app(tmp_path, monkeypatch, with_ws=True)
    op = await _mk_op(async_session, op="create")
    calls = _install_exec(monkeypatch, [])
    await ws._run_workshop_operation(op.id, "wstest", "create")
    failed = await async_session.get(WorkshopOperation, op.id)
    assert failed.status == "failed"
    assert calls == []


# ── Opérations ship / remove + purge ──


async def test_op_ship_refuse_ref_non_main(tmp_path, monkeypatch, async_session):
    app = _mk_app(tmp_path, monkeypatch, with_ws=True)
    # atelier teste feat/x
    ws.apply_env_values(app / ".workshop.env", {"WS_REF": "feat/x", "WS_COMMIT": "abc"})
    op = await _mk_op(async_session, op="ship")
    calls = _install_exec(monkeypatch, [])
    await ws._run_workshop_operation(op.id, "wstest", "ship")
    failed = await async_session.get(WorkshopOperation, op.id)
    assert failed.status == "failed"
    assert "main" in failed.logs
    assert calls == []


async def test_op_ship_refuse_main_avance(tmp_path, monkeypatch, async_session):
    app = _mk_app(tmp_path, monkeypatch, with_ws=True)  # WS_COMMIT=prev123
    op = await _mk_op(async_session, op="ship")
    monkeypatch.setattr(ws, "_git_state",
                        lambda d: asyncio.sleep(0, result={"ok": True, "branch": "main", "head": "prev123"}))
    monkeypatch.setattr(ws, "_worktree_clean", lambda d: asyncio.sleep(0, result=True))
    _no_github_token(monkeypatch)
    async def _healthy(port, timeout=60):
        return int(port) == 10000  # atelier sain, prod KO (pas atteinte)
    monkeypatch.setattr(ws, "_wait_healthy", _healthy)
    def _exec(cmd, **kw):
        calls.append({"cmd": cmd})
        if "origin/main" in " ".join(cmd):
            return _FakeProc(0, b"new456\n")  # origin/main a avancé
        return _FakeProc(0, b"")
    calls = []
    async def _fake_exec(*cmd, cwd=None, env=None, stdout=None, stderr=None):
        return _exec(cmd)
    monkeypatch.setattr(ds.asyncio, "create_subprocess_exec", _fake_exec)
    await ws._run_workshop_operation(op.id, "wstest", "ship")
    failed = await async_session.get(WorkshopOperation, op.id)
    assert failed.status == "failed"
    assert "avancé" in failed.logs or "avance" in failed.logs
    # git restauré vers prev123
    flat = [" ".join(c["cmd"]) for c in calls]
    assert any("reset" in f and "prev123" in f for f in flat)
    # .workshop.env conservé (atelier non supprimé)
    assert (app / ".workshop.env").exists()


async def test_op_ship_nominal(tmp_path, monkeypatch, async_session):
    app = _mk_app(tmp_path, monkeypatch, with_ws=True)  # WS_COMMIT=prev123
    op = await _mk_op(async_session, op="ship")
    monkeypatch.setattr(ws, "_git_state",
                        lambda d: asyncio.sleep(0, result={"ok": True, "branch": "main", "head": "prev123"}))
    monkeypatch.setattr(ws, "_worktree_clean", lambda d: asyncio.sleep(0, result=True))
    _no_github_token(monkeypatch)
    healthy_ports = []
    async def _healthy(port, timeout=60):
        healthy_ports.append(int(port))
        return True
    monkeypatch.setattr(ws, "_wait_healthy", _healthy)
    def _exec(cmd, **kw):
        calls.append({"cmd": cmd})
        if "origin/main" in " ".join(cmd):
            return _FakeProc(0, b"prev123\n")  # == WS_COMMIT
        return _FakeProc(0, b"")
    calls = []
    async def _fake_exec(*cmd, cwd=None, env=None, stdout=None, stderr=None):
        return _exec(cmd)
    monkeypatch.setattr(ds.asyncio, "create_subprocess_exec", _fake_exec)
    await ws._run_workshop_operation(op.id, "wstest", "ship")
    done = await async_session.get(WorkshopOperation, op.id)
    assert done.status == "success"
    # make build puis make up (prod), puis down -v atelier
    flat = [" ".join(c["cmd"]) for c in calls]
    assert any(f.startswith("make") and "build" in f for f in flat)
    assert any(f.startswith("make") and " up" in f for f in flat)
    assert any("down" in f and "-v" in f for f in flat), flat
    # atelier supprimé
    assert not (app / ".workshop.env").exists()
    # health : atelier (10000) puis prod (9001 du .env)
    assert 10000 in healthy_ports and 9001 in healthy_ports


async def test_op_ship_echec_build_atelier_conserve(tmp_path, monkeypatch, async_session):
    app = _mk_app(tmp_path, monkeypatch, with_ws=True)
    op = await _mk_op(async_session, op="ship")
    monkeypatch.setattr(ws, "_git_state",
                        lambda d: asyncio.sleep(0, result={"ok": True, "branch": "main", "head": "prev123"}))
    monkeypatch.setattr(ws, "_worktree_clean", lambda d: asyncio.sleep(0, result=True))
    _no_github_token(monkeypatch)
    monkeypatch.setattr(ws, "_wait_healthy",
                        lambda p, timeout=60: asyncio.sleep(0, result=True))
    def _exec(cmd, **kw):
        calls.append({"cmd": cmd})
        if "origin/main" in " ".join(cmd):
            return _FakeProc(0, b"prev123\n")
        if list(cmd[:1]) == ["make"] and "build" in cmd:
            return _FakeProc(1, b"make build failed")
        return _FakeProc(0, b"")
    calls = []
    async def _fake_exec(*cmd, cwd=None, env=None, stdout=None, stderr=None):
        return _exec(cmd)
    monkeypatch.setattr(ds.asyncio, "create_subprocess_exec", _fake_exec)
    await ws._run_workshop_operation(op.id, "wstest", "ship")
    failed = await async_session.get(WorkshopOperation, op.id)
    assert failed.status == "failed"
    assert (app / ".workshop.env").exists()  # atelier conservé


async def test_op_remove_nominal(tmp_path, monkeypatch, async_session):
    app = _mk_app(tmp_path, monkeypatch, with_ws=True)
    op = await _mk_op(async_session, op="remove")
    calls = _install_exec(monkeypatch, [(0, b"") for _ in range(4)])
    await ws._run_workshop_operation(op.id, "wstest", "remove")
    done = await async_session.get(WorkshopOperation, op.id)
    assert done.status == "success"
    flat = [" ".join(c["cmd"]) for c in calls]
    assert any("down" in f and "-v" in f for f in flat)
    assert not (app / ".workshop.env").exists()


async def test_purge_workshop_operations(async_session):
    from datetime import datetime, timedelta
    from app.models import utcnow
    old = WorkshopOperation(app_slug="x", operation="update", status="success",
                            finished_at=utcnow() - timedelta(days=99))
    recent = WorkshopOperation(app_slug="x", operation="update", status="success",
                               finished_at=utcnow())
    async_session.add_all([old, recent])
    await async_session.commit()
    removed = await ws.purge_workshop_operations(async_session, retention_days=30)
    assert removed == 1
    remaining = (await async_session.execute(
        select(WorkshopOperation))).scalars().all()
    assert len(remaining) == 1 and remaining[0].id == recent.id


# ── Fuite d'env hub → apps + fiches atelier fantômes (incident 2026-09) ──


def test_ws_compose_env_ne_fuit_pas_env_hub(tmp_path, monkeypatch):
    """L'env du conteneur hub-api ne doit JAMAIS fuiter vers le compose atelier.

    Incident : HUB_HTTPS_ENABLED=true (sens HUB : « le hub sert du HTTPS »)
    écrasait le false du .env de l'app (sens APP : « joindre l'API hub en
    HTTPS ») via l'interpolation ${VAR:-défaut} du compose — l'app atelier
    contactait l'API hub en HTTPS sur son port HTTP (SSL WRONG_VERSION_NUMBER) :
    enregistrement + JWKS en échec → « Mode dégradé », atelier invisible."""
    _mk_app(tmp_path, monkeypatch, with_ws=True)
    monkeypatch.setenv("HUB_HTTPS_ENABLED", "true")
    monkeypatch.setenv("DATABASE_URL", "postgresql://hub:secret@db/hub")
    monkeypatch.setenv("ADMIN_PASSWORD", "secret")
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.setenv("DOCKER_HOST", "unix:///var/run/docker.sock")
    env = ws._ws_compose_env("wstest")
    assert "HUB_HTTPS_ENABLED" not in env
    assert "DATABASE_URL" not in env
    assert "ADMIN_PASSWORD" not in env
    # L'allowlist (accès docker) et le contrat .workshop.env restent intacts
    assert env["PATH"] == "/usr/bin:/bin"
    assert env["DOCKER_HOST"] == "unix:///var/run/docker.sock"
    assert env["APP_SLUG"] == "wstest-ws"
    assert env["APP_VERSION"] == "0.8.3"


async def test_op_create_env_compose_sans_fuite_hub(tmp_path, monkeypatch, async_session):
    _mk_app(tmp_path, monkeypatch)
    op = await _mk_op(async_session, op="create")
    monkeypatch.setattr(ws, "_git_state",
                        lambda d: asyncio.sleep(0, result={"ok": True, "branch": "main", "head": "abc000"}))
    monkeypatch.setattr(ws, "_alloc_ports", lambda used=None: (10002, 5202))
    monkeypatch.setattr(ws, "_alloc_subnet", lambda: "10.210.3.0/24")
    monkeypatch.setenv("HUB_HTTPS_ENABLED", "true")

    async def _fake_healthy(port, timeout=60):
        return True

    monkeypatch.setattr(ws, "_wait_healthy", _fake_healthy)
    calls = _install_exec(monkeypatch, [(0, b"") for _ in range(10)])
    await ws._run_workshop_operation(op.id, "wstest", "create")
    build_calls = [c for c in calls
                   if list(c["cmd"][:2]) == ["docker", "compose"] and "build" in c["cmd"]]
    assert build_calls, calls
    assert "HUB_HTTPS_ENABLED" not in build_calls[0]["env"]
    assert build_calls[0]["env"].get("APP_SLUG") == "wstest-ws"


async def test_op_ship_make_prod_sans_fuite_hub(tmp_path, monkeypatch, async_session):
    """Le build/up PROD du ship passe par make sans env_extra → il héritait de
    l'env hub-api : la prod recréée pouvait hériter des mêmes clés fautives."""
    app = _mk_app(tmp_path, monkeypatch, with_ws=True)
    op = await _mk_op(async_session, op="ship")
    monkeypatch.setattr(ws, "_git_state",
                        lambda d: asyncio.sleep(0, result={"ok": True, "branch": "main", "head": "prev123"}))
    monkeypatch.setattr(ws, "_worktree_clean", lambda d: asyncio.sleep(0, result=True))
    monkeypatch.setenv("HUB_HTTPS_ENABLED", "true")
    _no_github_token(monkeypatch)

    async def _healthy(port, timeout=60):
        return True

    monkeypatch.setattr(ws, "_wait_healthy", _healthy)
    calls = []

    def _exec(cmd, **kw):
        calls.append({"cmd": cmd, "env": kw.get("env") or {}})
        if "origin/main" in " ".join(cmd):
            return _FakeProc(0, b"prev123\n")
        return _FakeProc(0, b"")

    async def _fake_exec(*cmd, cwd=None, env=None, stdout=None, stderr=None):
        return _exec(cmd, env=env)

    monkeypatch.setattr(ds.asyncio, "create_subprocess_exec", _fake_exec)
    await ws._run_workshop_operation(op.id, "wstest", "ship")
    done = await async_session.get(WorkshopOperation, op.id)
    assert done.status == "success"
    make_calls = [c for c in calls if c["cmd"][0] == "make"]
    assert make_calls, calls
    assert all("HUB_HTTPS_ENABLED" not in c["env"] for c in make_calls)
    assert not (app / ".workshop.env").exists()


async def test_op_recreate_env_sans_fuite_hub(tmp_path, monkeypatch, async_session):
    """« Recréer » une app prod depuis l'UI : le compose up ne doit pas hériter
    de l'env hub-api (même classe de fuite que les ateliers)."""
    _mk_app(tmp_path, monkeypatch)
    op = await _mk_op(async_session, op="recreate")
    monkeypatch.setenv("HUB_HTTPS_ENABLED", "true")

    async def _fake_healthy(port, timeout=60):
        return True

    monkeypatch.setattr(ws, "_wait_healthy", _fake_healthy)
    calls = _install_exec(monkeypatch, [(0, b"")])
    await ws._run_workshop_operation(op.id, "wstest", "recreate")
    up_calls = [c for c in calls if list(c["cmd"][:1]) == ["docker"] and "up" in c["cmd"]]
    assert up_calls, calls
    assert "HUB_HTTPS_ENABLED" not in up_calls[0]["env"]


@pytest.mark.asyncio
async def test_op_recreate_inclut_overlay_https(tmp_path, monkeypatch, async_session):
    """La recréation (propagation IP, bouton « Recréer ») doit injecter
    l'overlay HTTPS de l'app comme le fait son `make up` — sinon les
    conteneurs sont recréés sans le port HTTPS (incident 27-28/10/2026 :
    4231 injoignable après propagation)."""
    app = _mk_app(tmp_path, monkeypatch)
    (app / "docker-compose.https.yml").write_text("services: {}\n")
    (app / ".env").write_text(
        "API_PORT=9001\nFRONTEND_PORT=4201\nAPP_VERSION=0.8.2\nHTTPS_ENABLED=true\n")
    op = await _mk_op(async_session, op="recreate")

    async def _fake_healthy(port, timeout=60):
        return True

    monkeypatch.setattr(ws, "_wait_healthy", _fake_healthy)
    calls = _install_exec(monkeypatch, [(0, b"")])
    await ws._run_workshop_operation(op.id, "wstest", "recreate")
    up_calls = [c for c in calls if list(c["cmd"][:1]) == ["docker"] and "up" in c["cmd"]]
    assert up_calls, calls
    cmd = up_calls[0]["cmd"]
    assert str(app / "docker-compose.https.yml") in cmd
    # --force-recreate reste indispensable (variables .env non référencées)
    assert "--force-recreate" in cmd


@pytest.mark.asyncio
async def test_op_recreate_https_desactive_sans_overlay(tmp_path, monkeypatch,
                                                        async_session):
    """HTTPS_ENABLED=false dans le .env de l'app : pas d'overlay injecté,
    même si le fichier traîne."""
    app = _mk_app(tmp_path, monkeypatch)
    (app / "docker-compose.https.yml").write_text("services: {}\n")
    (app / ".env").write_text(
        "API_PORT=9001\nFRONTEND_PORT=4201\nAPP_VERSION=0.8.2\nHTTPS_ENABLED=false\n")
    op = await _mk_op(async_session, op="recreate")

    async def _fake_healthy(port, timeout=60):
        return True

    monkeypatch.setattr(ws, "_wait_healthy", _fake_healthy)
    calls = _install_exec(monkeypatch, [(0, b"")])
    await ws._run_workshop_operation(op.id, "wstest", "recreate")
    up_calls = [c for c in calls if list(c["cmd"][:1]) == ["docker"] and "up" in c["cmd"]]
    assert up_calls, calls
    assert str(app / "docker-compose.https.yml") not in up_calls[0]["cmd"]


async def _mk_ws_app_row(async_session, slug="wstest-ws", is_workshop=True):
    from app.models import Application
    row = Application(name=slug, slug=slug, api_url="http://192.0.2.10:10000",
                      frontend_url="http://192.0.2.10:5200",
                      is_workshop=is_workshop, is_active=True)
    async_session.add(row)
    await async_session.commit()
    await async_session.refresh(row)
    async_session.expunge(row)
    return row


async def _ws_row_exists(async_session, slug="wstest-ws"):
    from app.models import Application
    result = await async_session.execute(
        select(Application).where(Application.slug == slug))
    return result.scalars().first() is not None


async def test_delete_workshop_app_row_nominal(async_session):
    from app.models import Application
    await _mk_ws_app_row(async_session)
    assert await ws._delete_workshop_app_row("wstest-ws") is True
    assert await _ws_row_exists(async_session) is False


async def test_delete_workshop_app_row_garde_prod(async_session):
    """Garde-fou : une fiche {slug}-ws non atelier (is_workshop=False) n'est
    JAMAIS supprimée par le cycle atelier."""
    await _mk_ws_app_row(async_session, is_workshop=False)
    assert await ws._delete_workshop_app_row("wstest-ws") is False
    assert await _ws_row_exists(async_session) is True


async def test_delete_workshop_app_row_absente(async_session):
    assert await ws._delete_workshop_app_row("wstest-ws") is False


async def test_op_remove_supprime_fiche_app(tmp_path, monkeypatch, async_session):
    """Une fiche « fantôme » {slug}-ws doit disparaître avec l'atelier : sinon
    ses URLs pointent sur des ports réattribués à un autre atelier (mauvaise
    app ouverte depuis le menu hub)."""
    app = _mk_app(tmp_path, monkeypatch, with_ws=True)
    await _mk_ws_app_row(async_session)
    op = await _mk_op(async_session, op="remove")
    calls = _install_exec(monkeypatch, [(0, b"") for _ in range(4)])
    await ws._run_workshop_operation(op.id, "wstest", "remove")
    done = await async_session.get(WorkshopOperation, op.id)
    assert done.status == "success"
    flat = [" ".join(c["cmd"]) for c in calls]
    assert any("down" in f and "-v" in f for f in flat)
    assert not (app / ".workshop.env").exists()
    assert await _ws_row_exists(async_session) is False


async def test_op_ship_supprime_fiche_app(tmp_path, monkeypatch, async_session):
    """Le ship supprime l'atelier → la fiche {slug}-ws doit partir aussi."""
    _mk_app(tmp_path, monkeypatch, with_ws=True)
    await _mk_ws_app_row(async_session)
    op = await _mk_op(async_session, op="ship")
    monkeypatch.setattr(ws, "_git_state",
                        lambda d: asyncio.sleep(0, result={"ok": True, "branch": "main", "head": "prev123"}))
    monkeypatch.setattr(ws, "_worktree_clean", lambda d: asyncio.sleep(0, result=True))
    _no_github_token(monkeypatch)

    async def _healthy(port, timeout=60):
        return True

    monkeypatch.setattr(ws, "_wait_healthy", _healthy)
    calls = []

    def _exec(cmd, **kw):
        calls.append({"cmd": cmd})
        if "origin/main" in " ".join(cmd):
            return _FakeProc(0, b"prev123\n")
        return _FakeProc(0, b"")

    async def _fake_exec(*cmd, cwd=None, env=None, stdout=None, stderr=None):
        return _exec(cmd)

    monkeypatch.setattr(ds.asyncio, "create_subprocess_exec", _fake_exec)
    await ws._run_workshop_operation(op.id, "wstest", "ship")
    done = await async_session.get(WorkshopOperation, op.id)
    assert done.status == "success"
    assert await _ws_row_exists(async_session) is False


async def test_op_remove_fiche_delete_echec_non_bloquant(tmp_path, monkeypatch, async_session):
    """Si la suppression de fiche échoue, l'atelier reste supprimé et
    l'opération reste un succès (warning dans les logs seulement)."""
    app = _mk_app(tmp_path, monkeypatch, with_ws=True)
    op = await _mk_op(async_session, op="remove")
    calls = _install_exec(monkeypatch, [(0, b"") for _ in range(4)])

    async def _boom(ws_slug):
        raise RuntimeError("db down")

    monkeypatch.setattr(ws, "_delete_workshop_app_row", _boom)
    await ws._run_workshop_operation(op.id, "wstest", "remove")
    done = await async_session.get(WorkshopOperation, op.id)
    assert done.status == "success"
    assert not (app / ".workshop.env").exists()


# ── unlink .workshop.env en échec (fs read-only) : purge DB quand même ──

from pathlib import Path


def _patch_unlink_rofs(monkeypatch):
    """Simule un fs read-only (EROFS Errno 30) sur l'unlink du marqueur
    .workshop.env — les autres unlink passent normalement."""
    real_unlink = Path.unlink
    calls = {"n": 0}

    def _rofs_unlink(self, missing_ok=False):
        if self.name == ".workshop.env":
            calls["n"] += 1
            raise OSError(30, "Read-only file system")
        return real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", _rofs_unlink)
    return calls


async def test_op_remove_unlink_rofs_succes_et_purge_db(tmp_path, monkeypatch,
                                                        async_session):
    """EROFS sur l'unlink : l'opération reste un succès ET la purge DB est
    exécutée — sinon la fiche {slug}-ws devient un fantôme (root cause
    incident : marqueur absent + ligne orpheline, compteurs UI incohérents)."""
    app = _mk_app(tmp_path, monkeypatch, with_ws=True)
    await _mk_ws_app_row(async_session)
    op = await _mk_op(async_session, op="remove")
    calls = _install_exec(monkeypatch, [(0, b"") for _ in range(4)])
    unlink_calls = _patch_unlink_rofs(monkeypatch)

    await ws._run_workshop_operation(op.id, "wstest", "remove")
    done = await async_session.get(WorkshopOperation, op.id)
    assert done.status == "success"        # PAS failed
    assert unlink_calls["n"] == 1          # l'unlink a bien été tenté
    flat = [" ".join(c["cmd"]) for c in calls]
    assert any("down" in f and "-v" in f for f in flat)
    assert (app / ".workshop.env").exists()  # marqueur bloqué par le fs RO
    # …mais la fiche Hub est purgée + warning journalisé dans les steps
    assert await _ws_row_exists(async_session) is False
    assert "read-only" in (done.logs or "").lower()


async def test_op_ship_unlink_rofs_succes_et_purge_db(tmp_path, monkeypatch,
                                                      async_session):
    """Même contrat pour le ship : EROFS sur l'unlink post-déploiement ne doit
    ni fail l'opération (prod déployée !), ni laisser la fiche {slug}-ws en DB."""
    _mk_app(tmp_path, monkeypatch, with_ws=True)
    await _mk_ws_app_row(async_session)
    op = await _mk_op(async_session, op="ship")
    monkeypatch.setattr(ws, "_git_state",
                        lambda d: asyncio.sleep(0, result={"ok": True, "branch": "main", "head": "prev123"}))
    monkeypatch.setattr(ws, "_worktree_clean", lambda d: asyncio.sleep(0, result=True))
    _no_github_token(monkeypatch)

    async def _healthy(port, timeout=60):
        return True

    monkeypatch.setattr(ws, "_wait_healthy", _healthy)
    calls = []

    def _exec(cmd, **kw):
        calls.append({"cmd": cmd})
        if "origin/main" in " ".join(cmd):
            return _FakeProc(0, b"prev123\n")  # == WS_COMMIT
        return _FakeProc(0, b"")

    async def _fake_exec(*cmd, cwd=None, env=None, stdout=None, stderr=None):
        return _exec(cmd)

    monkeypatch.setattr(ds.asyncio, "create_subprocess_exec", _fake_exec)
    unlink_calls = _patch_unlink_rofs(monkeypatch)

    await ws._run_workshop_operation(op.id, "wstest", "ship")
    done = await async_session.get(WorkshopOperation, op.id)
    assert done.status == "success"
    assert unlink_calls["n"] == 1
    assert await _ws_row_exists(async_session) is False
    assert "read-only" in (done.logs or "").lower()


# ── git-config : remote local + auth PAT + test connexion ──

import subprocess as _sp


def _mk_repo(path):
    path.mkdir(parents=True, exist_ok=True)
    def g(*a): return _sp.run(["git", "-C", str(path), *a], capture_output=True, text=True)
    g("init", "-q", "-b", "main"); g("config", "user.email", "t@t"); g("config", "user.name", "t")
    (path / "f.txt").write_text("x"); g("add", "-A"); g("commit", "-qm", "init")
    return path


async def test_configure_remote_add(tmp_path, monkeypatch):
    repo = _mk_repo(tmp_path / "wstest")
    monkeypatch.setattr(ws, "get_apps_dir", lambda: tmp_path)
    assert await ws._configure_remote(repo, "https://example.com/x.git") == "added"
    out = _sp.run(["git", "-C", str(repo), "remote", "get-url", "origin"],
                  capture_output=True, text=True).stdout.strip()
    assert out == "https://example.com/x.git"


async def test_configure_remote_update_and_unchanged(tmp_path, monkeypatch):
    repo = _mk_repo(tmp_path / "wstest")
    monkeypatch.setattr(ws, "get_apps_dir", lambda: tmp_path)
    await ws._configure_remote(repo, "https://example.com/a.git")
    assert await ws._configure_remote(repo, "https://example.com/b.git") == "updated"
    assert await ws._configure_remote(repo, "https://example.com/b.git") == "unchanged"


async def test_configure_remote_not_a_repo(tmp_path, monkeypatch):
    d = tmp_path / "pasunrepo"; d.mkdir()
    monkeypatch.setattr(ws, "get_apps_dir", lambda: tmp_path)
    with pytest.raises(RuntimeError, match="n'est pas un dépôt git"):
        await ws._configure_remote(d, "https://example.com/x.git")


async def test_git_with_auth_args(monkeypatch, tmp_path):
    calls = []
    async def _fake_exec(*cmd, cwd=None, env=None, stdout=None, stderr=None):
        calls.append(cmd)
        return _FakeProc(0, b"")
    monkeypatch.setattr(ds.asyncio, "create_subprocess_exec", _fake_exec)
    auth = ["-c", "http.extraheader=Authorization: Basic dG9rZW46eA=="]
    await ws._git(tmp_path, "fetch", "--quiet", "origin", auth_args=auth)
    assert calls[0][0:2] == ("git", "-c") and "safe.directory=*" in calls[0][2]
    assert "http.extraheader=Authorization: Basic" in " ".join(calls[0])
    assert calls[0][-3:] == ("fetch", "--quiet", "origin")


async def test_github_token_from_db(monkeypatch, async_session):
    from app.models import AppSetting
    async_session.add(AppSetting(key="github_token", value="ghp_test123"))
    await async_session.commit()

    class _Ctx:
        def __init__(self, s): self._s = s
        async def __aenter__(self): return self._s
        async def __aexit__(self, *a): return False

    monkeypatch.setattr(ws, "async_session_maker", lambda: _Ctx(async_session))
    token = await ws._github_token()
    assert token == "ghp_test123"


async def test_git_connection_ok(monkeypatch, tmp_path):
    async def _fake_run(cmd, cwd, timeout, env_extra=None):
        return "ref1 refs/heads/main\nref2 refs/heads/dev\n"
    monkeypatch.setattr(ws, "_run_cmd", _fake_run)
    _no_github_token(monkeypatch)
    ok, msg = await ws.test_git_connection("https://example.com/x.git")
    assert ok is True and "2 branche(s)" in msg


async def test_git_connection_fail(monkeypatch, tmp_path):
    # Format RÉEL de _run_cmd : "Échec (N) de 'git':\n<sortie git utile>"
    async def _fake_run(cmd, cwd, timeout, env_extra=None):
        raise RuntimeError("Échec (128) de 'git':\nremote: Repository not found\nfatal: repository 'https://github.com/x/nexiste-pas.git/' not found")
    monkeypatch.setattr(ws, "_run_cmd", _fake_run)
    _no_github_token(monkeypatch)
    ok, msg = await ws.test_git_connection("https://example.com/x.git")
    assert ok is False
    assert "Repository not found" in msg          # la cause utile est conservée
    assert "Échec (128)" not in msg               # le préfixe technique est retiré
    assert len(msg) <= 300


# ── Parité UI purge fantôme + anti-zombie (design 28/11 « cycle atelier
#    sans fantôme ») : _op_create purge le registre avant le up (fail-hard),
#    _op_remove/_op_ship n'unlink le marqueur que si zéro conteneur subsiste
#    (détection par LABEL compose, jamais name=). ──

_real_ws_containers_remaining = ws._ws_containers_remaining  # réf. AVANT patch conftest


class _RunProc:
    def __init__(self, returncode=0, stdout=b""):
        self.returncode = returncode
        self.stdout = stdout


def test_ws_containers_remaining_uses_compose_label_filter(monkeypatch):
    """Détection zombie par LABEL com.docker.compose.project — JAMAIS
    --filter name= (match sous-chaîne : faux positifs possibles, écarté par
    le design §2). Timeout 10 s."""
    captured = {}

    def _fake_run(cmd, capture_output=False, timeout=None):
        captured["cmd"] = cmd
        captured["timeout"] = timeout
        return _RunProc(0, b"abc123\ndef456\n")

    monkeypatch.setattr("subprocess.run", _fake_run)
    assert _real_ws_containers_remaining("wstest-ws") is True
    assert captured["cmd"][:2] == ["docker", "ps"]
    flat = " ".join(captured["cmd"])
    assert "label=com.docker.compose.project=wstest-ws" in flat
    assert "--filter name=" not in flat
    assert captured["timeout"] == 10


def test_ws_containers_remaining_empty_means_clean(monkeypatch):
    """Aucun ID retourné → False (cleanup complet, unlink autorisé)."""
    monkeypatch.setattr("subprocess.run", lambda *a, **k: _RunProc(0, b"\n"))
    assert _real_ws_containers_remaining("wstest-ws") is False


def test_ws_containers_remaining_fail_closed(monkeypatch):
    """docker absent / timeout / rc≠0 → True (prudent : on ne détruit pas le
    marqueur .workshop.env sur une détection incertaine)."""
    def _boom(*a, **k):
        raise FileNotFoundError("docker absent")
    monkeypatch.setattr("subprocess.run", _boom)
    assert _real_ws_containers_remaining("wstest-ws") is True
    monkeypatch.setattr("subprocess.run", lambda *a, **k: _RunProc(1, b"err"))
    assert _real_ws_containers_remaining("wstest-ws") is True


async def test_op_create_purges_ghost_row_before_up(tmp_path, monkeypatch,
                                                    async_session):
    """Garde auto-réparatrice (design §3 bis) : une fiche {slug}-ws fantôme
    au registre est purgée AVANT le up — l'atelier recyclé obtiendra une
    inscription M2M fraîche (incident du 28/11/2026 : 3 270×401)."""
    app = _mk_app(tmp_path, monkeypatch)  # sans .workshop.env
    await _mk_ws_app_row(async_session)   # fantôme {slug}-ws préexistante
    op = await _mk_op(async_session, op="create")
    monkeypatch.setattr(ws, "_git_state",
                        lambda d: asyncio.sleep(0, result={"ok": True, "branch": "main", "head": "abc000"}))
    monkeypatch.setattr(ws, "_alloc_ports", lambda used=None: (10002, 5202))
    monkeypatch.setattr(ws, "_alloc_subnet", lambda: "10.210.3.0/24")
    monkeypatch.setattr(ws, "_wait_healthy",
                        lambda p, timeout=60: asyncio.sleep(0, result=True))

    events = []
    real_purge = ws._delete_workshop_app_row

    async def _spy_purge(ws_slug):
        events.append("purge")
        return await real_purge(ws_slug)

    monkeypatch.setattr(ws, "_delete_workshop_app_row", _spy_purge)

    async def _fake_exec(*cmd, cwd=None, env=None, stdout=None, stderr=None):
        if "up" in cmd:
            events.append("up")
        return _FakeProc(0, b"")

    monkeypatch.setattr(ds.asyncio, "create_subprocess_exec", _fake_exec)
    await ws._run_workshop_operation(op.id, "wstest", "create")
    done = await async_session.get(WorkshopOperation, op.id)
    assert done.status == "success"
    assert await _ws_row_exists(async_session) is False   # fantôme purgée en base
    assert events == ["purge", "up"]                      # purge AVANT le up
    assert (app / ".workshop.env").exists()               # création menée à terme


async def test_op_create_fails_hard_when_purge_errors(tmp_path, monkeypatch,
                                                      async_session):
    """Purge fantôme en échec → opération failed, AUCUN up (fail-hard :
    créer un atelier sans registre propre reproduirait l'incident — verdicts
    création du design §0, parité hubctl)."""
    app = _mk_app(tmp_path, monkeypatch)
    op = await _mk_op(async_session, op="create")

    async def _boom(ws_slug):
        raise RuntimeError("db down")

    monkeypatch.setattr(ws, "_delete_workshop_app_row", _boom)
    calls = _install_exec(monkeypatch, [])
    await ws._run_workshop_operation(op.id, "wstest", "create")
    failed = await async_session.get(WorkshopOperation, op.id)
    assert failed.status == "failed"
    assert calls == []                            # rien lancé : pas d'allocation, pas de up
    assert not (app / ".workshop.env").exists()   # marqueur jamais écrit


async def test_op_remove_keeps_env_when_containers_remain(tmp_path, monkeypatch,
                                                          async_session):
    """Anti-zombie (design §2) : conteneurs restants après down -v, même après
    1 tentative stop → unlink NON exécuté (le marqueur reste la vérité :
    l'atelier reste gérable), fiche Hub NON purgée, opération en échec."""
    app = _mk_app(tmp_path, monkeypatch, with_ws=True)
    await _mk_ws_app_row(async_session)
    op = await _mk_op(async_session, op="remove")
    calls = _install_exec(monkeypatch, [(0, b"") for _ in range(4)])
    monkeypatch.setattr(ws, "_ws_containers_remaining", lambda slug: True)
    await ws._run_workshop_operation(op.id, "wstest", "remove")
    failed = await async_session.get(WorkshopOperation, op.id)
    assert failed.status == "failed"
    assert "conservé" in (failed.logs or "").lower()
    assert (app / ".workshop.env").exists()             # unlink NON exécuté
    assert await _ws_row_exists(async_session) is True  # purge NON exécutée
    flat = [" ".join(c["cmd"]) for c in calls]
    assert any("down" in f and "-v" in f for f in flat)   # down -v tenté quand même
    assert any("stop" in f.split() for f in flat)         # 1 tentative d'arrêt


async def test_op_ship_reports_cleanup_failure(tmp_path, monkeypatch,
                                               async_session):
    """Ship avec cleanup incomplet : prod déployée ✓ MAIS conteneurs atelier
    résiduels → opération en échec dont le bilan distingue les deux statuts
    (jamais un « ✓ Atelier supprimé » trompeur), atelier conservé pour
    diagnostic (unlink + purge sautés)."""
    app = _mk_app(tmp_path, monkeypatch, with_ws=True)
    await _mk_ws_app_row(async_session)
    op = await _mk_op(async_session, op="ship")
    monkeypatch.setattr(ws, "_git_state",
                        lambda d: asyncio.sleep(0, result={"ok": True, "branch": "main", "head": "prev123"}))
    monkeypatch.setattr(ws, "_worktree_clean", lambda d: asyncio.sleep(0, result=True))
    _no_github_token(monkeypatch)
    monkeypatch.setattr(ws, "_wait_healthy",
                        lambda p, timeout=60: asyncio.sleep(0, result=True))
    monkeypatch.setattr(ws, "_ws_containers_remaining", lambda slug: True)
    calls = []

    def _exec(cmd, **kw):
        calls.append({"cmd": cmd})
        if "origin/main" in " ".join(cmd):
            return _FakeProc(0, b"prev123\n")  # == WS_COMMIT
        return _FakeProc(0, b"")

    async def _fake_exec(*cmd, cwd=None, env=None, stdout=None, stderr=None):
        return _exec(cmd)

    monkeypatch.setattr(ds.asyncio, "create_subprocess_exec", _fake_exec)
    await ws._run_workshop_operation(op.id, "wstest", "ship")
    failed = await async_session.get(WorkshopOperation, op.id)
    assert failed.status == "failed"
    # bilan : déploiement ✓ ET cleanup ✗, distingués
    assert "déployée ✓" in (failed.logs or "")
    assert "suppression atelier incomplète" in (failed.logs or "")
    assert "conservé pour diagnostic" in (failed.logs or "")
    assert f"✓ Atelier « wstest-ws » supprimé" not in (failed.logs or "")
    # atelier conservé : marqueur + fiche Hub intacts
    assert (app / ".workshop.env").exists()
    assert await _ws_row_exists(async_session) is True
    # la prod A bien été déployée avant l'échec de cleanup
    flat = [" ".join(c["cmd"]) for c in calls]
    assert any(f.startswith("make") and "build" in f for f in flat)
    assert any("down" in f and "-v" in f for f in flat)


# ── Purge des volumes externes résiduels (down -v ne les retire pas) ──


_real_ws_remove_leftover_volumes = ws._ws_remove_leftover_volumes  # réf. AVANT patch conftest


async def test_op_remove_purges_leftover_volumes(tmp_path, monkeypatch, async_session):
    """`docker compose down -v` ne supprime PAS les volumes externes créés
    hors compose (ex. clone DB hubctl via `docker volume create
    {ws_slug}-postgres-data`) : _op_remove doit les purger AVANT la purge
    fiche Hub, bilan à l'appui (résiduels observés en E2E le 28/11/2026)."""
    app = _mk_app(tmp_path, monkeypatch, with_ws=True)
    await _mk_ws_app_row(async_session)
    op = await _mk_op(async_session, op="remove")
    events = []
    real_purge = ws._delete_workshop_app_row

    async def _spy_volumes(ws_slug):
        events.append("volumes")
        return ["wstest-ws-postgres-data", "wstest-ws-redis-data"]

    async def _spy_purge(ws_slug):
        events.append("purge")
        return await real_purge(ws_slug)

    monkeypatch.setattr(ws, "_ws_remove_leftover_volumes", _spy_volumes)
    monkeypatch.setattr(ws, "_delete_workshop_app_row", _spy_purge)
    _install_exec(monkeypatch, [(0, b"") for _ in range(4)])
    await ws._run_workshop_operation(op.id, "wstest", "remove")
    done = await async_session.get(WorkshopOperation, op.id)
    assert done.status == "success"
    assert events == ["volumes", "purge"]  # purge volumes AVANT purge fiche Hub
    assert "🧹 2 volume(s) atelier supprimé(s)" in (done.logs or "")
    assert not (app / ".workshop.env").exists()
    assert await _ws_row_exists(async_session) is False


async def test_op_remove_volume_failure_non_blocking(tmp_path, monkeypatch,
                                                     async_session, caplog):
    """docker volume rm en échec → WARNING, aucun volume au bilan, et
    l'opération reste un SUCCÈS (best-effort total : la suppression
    d'atelier ne doit jamais échouer sur un volume récalcitrant)."""
    import logging

    _mk_app(tmp_path, monkeypatch, with_ws=True)
    await _mk_ws_app_row(async_session)
    op = await _mk_op(async_session, op="remove")

    def _fake_run(cmd, capture_output=False, timeout=None):
        if "ls" in cmd:
            return _RunProc(0, b"wstest-ws-postgres-data\n")
        return _RunProc(1, b"Error response from daemon: volume in use")

    monkeypatch.setattr("subprocess.run", _fake_run)
    # Le helper RÉEL passe (la fixture conftest le neutralise par défaut).
    monkeypatch.setattr(ws, "_ws_remove_leftover_volumes",
                        _real_ws_remove_leftover_volumes)
    _install_exec(monkeypatch, [(0, b"") for _ in range(4)])
    with caplog.at_level(logging.WARNING, logger="hub.workshop"):
        await ws._run_workshop_operation(op.id, "wstest", "remove")
    done = await async_session.get(WorkshopOperation, op.id)
    assert done.status == "success"
    assert any("wstest-ws-postgres-data" in r.getMessage()
               for r in caplog.records if r.levelno == logging.WARNING)
    assert "🧹" not in (done.logs or "")                 # rien parti → pas de bilan
    assert await _ws_row_exists(async_session) is False  # purge fiche quand même passée


async def test_op_ship_purges_leftover_volumes(tmp_path, monkeypatch, async_session):
    """Le ship purge aussi les volumes externes résiduels dans son bloc
    cleanup (parité _op_remove), sans bloquer le succès du déploiement."""
    _mk_app(tmp_path, monkeypatch, with_ws=True)
    op = await _mk_op(async_session, op="ship")
    seen = []

    async def _spy_volumes(ws_slug):
        seen.append(ws_slug)
        return ["wstest-ws-postgres-data"]

    monkeypatch.setattr(ws, "_ws_remove_leftover_volumes", _spy_volumes)
    monkeypatch.setattr(ws, "_git_state",
                        lambda d: asyncio.sleep(0, result={"ok": True, "branch": "main", "head": "prev123"}))
    monkeypatch.setattr(ws, "_worktree_clean", lambda d: asyncio.sleep(0, result=True))
    _no_github_token(monkeypatch)
    monkeypatch.setattr(ws, "_wait_healthy",
                        lambda p, timeout=60: asyncio.sleep(0, result=True))
    calls = []

    def _exec(cmd, **kw):
        calls.append({"cmd": cmd})
        if "origin/main" in " ".join(cmd):
            return _FakeProc(0, b"prev123\n")  # == WS_COMMIT
        return _FakeProc(0, b"")

    async def _fake_exec(*cmd, cwd=None, env=None, stdout=None, stderr=None):
        return _exec(cmd)

    monkeypatch.setattr(ds.asyncio, "create_subprocess_exec", _fake_exec)
    await ws._run_workshop_operation(op.id, "wstest", "ship")
    done = await async_session.get(WorkshopOperation, op.id)
    assert done.status == "success"
    assert seen == ["wstest-ws"]
    assert "🧹 1 volume(s) atelier supprimé(s)" in (done.logs or "")
    flat = [" ".join(c["cmd"]) for c in calls]
    assert any("down" in f and "-v" in f for f in flat)  # cleanup atelier atteint


async def test_volumes_prefixed_only(monkeypatch):
    """Sélection par PRÉFIXE exact f"{ws_slug}-" (startswith) — JAMAIS une
    sous-chaîne : « autre-postgres-data » n'est jamais touché, et un volume
    nommé exactement {ws_slug} (sans tiret final) non plus. Timeouts : ls 10 s,
    rm 30 s."""
    ls_timeouts, rm_calls = [], []

    def _fake_run(cmd, capture_output=False, timeout=None):
        if "ls" in cmd:
            ls_timeouts.append(timeout)
            return _RunProc(0, b"wstest-ws-postgres-data\nautre-postgres-data\n"
                               b"wstest-ws\n")
        rm_calls.append((list(cmd), timeout))
        return _RunProc(0, b"")

    monkeypatch.setattr("subprocess.run", _fake_run)
    removed = await _real_ws_remove_leftover_volumes("wstest-ws")
    assert removed == ["wstest-ws-postgres-data"]
    assert ls_timeouts == [10]
    assert [c[0][:3] for c in rm_calls] == [["docker", "volume", "rm"]]
    assert [c[0][3] for c in rm_calls] == ["wstest-ws-postgres-data"]
    assert [c[1] for c in rm_calls] == [30]


# ── Garde-fou atelier ↔ moteur (livraison 3, tâche 11 — fail-CLOSED) ────────


class _FakeEngine:
    """Client moteur simulé — AUCUN appel réseau : ``list_jobs`` rend des
    vues scriptées ou lève l'erreur scriptée (patron _FakeProc)."""

    def __init__(self, jobs=None, error=None):
        self._jobs = jobs if jobs is not None else []
        self._error = error

    async def list_jobs(self, *, active: bool = False,
                        compact: bool = True):
        if self._error is not None:
            raise self._error
        return self._jobs


def _engine_with(monkeypatch, jobs=None, error=None):
    """Remplace la résolution du client moteur dans update_jobs_mirror :
    ``engine_has_active_job`` garde sa VRAIE logique (tri sujet / job Hub /
    erreur), seule la couche transport est factice."""
    monkeypatch.setattr("app.update_jobs_mirror.get_engine",
                        lambda: _FakeEngine(jobs=jobs, error=error))


async def test_workshop_refuses_when_engine_job_active_on_app(
        tmp_path, monkeypatch, async_session):
    """Un job actif du moteur sur CETTE app → l'opération atelier est
    refusée avant toute commande (op failed, raison ``engine_job_active``
    verbalisée dans les logs de l'opération)."""
    _mk_app(tmp_path, monkeypatch, with_ws=True)
    op = await _mk_op(async_session)
    _engine_with(monkeypatch, jobs=[
        {"id": "20261209-090000-app-wstest-ab12", "kind": "app",
         "subject": "wstest", "state": "running"}])
    await ws._run_workshop_operation(op.id, "wstest", "update")
    failed = await async_session.get(WorkshopOperation, op.id)
    assert failed.status == "failed"
    assert "engine_job_active" in failed.logs
    assert "une mise à jour est en cours" in failed.logs
    assert "sur cette app" in failed.logs, \
        "un job d'app ne concerne que cette app — pas le parc"


async def test_workshop_refuses_when_hub_job_active(
        tmp_path, monkeypatch, async_session):
    """Un job HUB actif touche tout le parc (socle) : l'atelier d'une app
    quelconque refuse aussi — même raison ``engine_job_active``, mais le
    message NOMME le périmètre : « mise à jour du Hub… tout le parc est
    concerné » (fix mineurs 09/12 — « sur cette app » était trompeur)."""
    _mk_app(tmp_path, monkeypatch, with_ws=True)
    op = await _mk_op(async_session)
    _engine_with(monkeypatch, jobs=[
        {"id": "20261209-091000-hub-hub-cd34", "kind": "hub",
         "subject": "hub", "state": "preparing"}])
    await ws._run_workshop_operation(op.id, "wstest", "update")
    failed = await async_session.get(WorkshopOperation, op.id)
    assert failed.status == "failed"
    assert "engine_job_active" in failed.logs
    assert "une mise à jour du Hub est en cours" in failed.logs
    assert "tout le parc est concerné" in failed.logs
    assert "sur cette app" not in failed.logs


async def test_workshop_refuses_when_engine_unreachable(
        tmp_path, monkeypatch, async_session):
    """Fail-CLOSED (décision mainteneur 09/12) : moteur injoignable = état
    inconnu → refus verbalisé, raison ``engine_unreachable`` et remède
    ``hubctl-update`` dans le message — jamais un atelier sur un parc dont
    l'état de mise à jour est inconnu."""
    _mk_app(tmp_path, monkeypatch, with_ws=True)
    op = await _mk_op(async_session)
    _engine_with(monkeypatch,
                 error=EngineUnreachable("Connection refused"))
    await ws._run_workshop_operation(op.id, "wstest", "update")
    failed = await async_session.get(WorkshopOperation, op.id)
    assert failed.status == "failed"
    assert "engine_unreachable" in failed.logs
    assert "hubctl-update" in failed.logs


async def test_workshop_allows_when_no_active_job(
        tmp_path, monkeypatch, async_session):
    """``engine_has_active_job`` stub (False) → le garde laisse passer :
    l'opération suit son cours NORMAL au-delà du garde — de vraies (fausses)
    commandes tournent, et l'échec suivant est celui du subprocess, jamais
    une raison de garde."""
    _mk_app(tmp_path, monkeypatch, with_ws=True)
    op = await _mk_op(async_session)

    async def _no_active_job(slug):
        return False

    monkeypatch.setattr(ws, "engine_has_active_job", _no_active_job)
    calls = _install_exec(monkeypatch, [(1, b"boom")])
    await ws._run_workshop_operation(op.id, "wstest", "update")
    failed = await async_session.get(WorkshopOperation, op.id)
    assert failed.status == "failed"
    assert calls, "le garde doit laisser passer l'opération"
    assert "engine_job_active" not in failed.logs
    assert "engine_unreachable" not in failed.logs
