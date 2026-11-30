# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Tests SSE ciblés pour les opérations de backup (refonte flux SSE, Task 8).

La progression des backups ne part plus en broadcast :
- Backup déclenché par un user (trigger manuel, push d'un admin) : les événements
  `backup_started` / `backup_progress` / `backup_completed` / `backup_failed`
  partent en `send_to_user` vers l'émetteur uniquement.
- Backup sans émetteur humain (scheduler, snapshot, push M2M d'une app) :
  fan-out `send_to_admins`, `send_to_user` non appelé.
- Les émissions `apps_updated` restent en broadcast inchangé (payload {reason, slug}).
"""
import asyncio
import io
import json
import zipfile
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

import app.routes.app_backups as app_backups_route
from app.auth import create_access_token
from tests.conftest import get_auth_header


# ===== Helpers (pattern tests/test_app_backups_progress.py) =====

def _make_zip() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(
            "data.json",
            json.dumps({"metadata": {"app_version": "1.0", "format_version": "3.0"}, "data": {}}),
        )
    return buf.getvalue()


def _http_response(status_code=200, body=b"", json_payload=None):
    resp = MagicMock(spec=httpx.Response)
    resp.status_code = status_code
    resp.content = body
    if json_payload is not None:
        resp.json = MagicMock(return_value=json_payload)
        resp.text = json.dumps(json_payload)
    else:
        resp.text = body.decode("utf-8", errors="ignore") if isinstance(body, bytes) else str(body)
    return resp


def _mock_async_client(create_response=None, download_response=None,
                       create_exc=None, download_exc=None):
    """Mock d'httpx.AsyncClient en context manager : 1er POST = create, 1er GET = download."""
    client = MagicMock()

    async def _post(*args, **kwargs):
        if create_exc is not None:
            raise create_exc
        return create_response

    async def _get(*args, **kwargs):
        if download_exc is not None:
            raise download_exc
        return download_response

    client.post = AsyncMock(side_effect=_post)
    client.get = AsyncMock(side_effect=_get)

    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=client)
    cm.__aexit__ = AsyncMock(return_value=False)
    return cm


@pytest.fixture
def backup_storage(tmp_path, monkeypatch):
    import app.hub_self_backup as hub_backup_module

    storage = tmp_path / "backups"
    monkeypatch.setattr(app_backups_route, "STORAGE_BASE_DIR", storage)
    monkeypatch.setattr(hub_backup_module, "STORAGE_BASE_DIR", storage)
    return storage


@pytest.fixture
async def configured_app(async_session: AsyncSession, test_app, service_account):
    """test_app + service_account déjà associés, mode manual + api_url valide."""
    test_app.api_url = "http://fake-app:8000"
    test_app.backup_mode = "manual"
    await async_session.commit()
    await async_session.refresh(test_app)
    return test_app


@pytest.fixture
def sse_spies(monkeypatch):
    """Enregistre les appels SSE résolus depuis le module app_backups.

    Monkeypatch de `app.routes.app_backups.send_to_user` / `send_to_admins` /
    `broadcast_event` (pattern tests/test_alert_checker.py:302-305).
    """
    calls = {"user": [], "admins": [], "broadcast": []}

    async def fake_send_to_user(user_id, event_type, data=None):
        calls["user"].append((user_id, event_type, data))

    async def fake_send_to_admins(event_type, data=None):
        calls["admins"].append((event_type, data))
        return 1

    async def fake_broadcast_event(event_type, data=None):
        calls["broadcast"].append((event_type, data))

    monkeypatch.setattr(app_backups_route, "send_to_user", fake_send_to_user)
    monkeypatch.setattr(app_backups_route, "send_to_admins", fake_send_to_admins)
    monkeypatch.setattr(app_backups_route, "broadcast_event", fake_broadcast_event)
    return calls


async def _wait_for_event(
    calls: dict,
    event_type: str,
    *,
    where: str = "user",
    timeout_s: float = 5.0,
) -> None:
    """Attend (poll) qu'un événement apparaisse — la tâche de fond est asynchrone."""
    deadline = asyncio.get_event_loop().time() + timeout_s
    while asyncio.get_event_loop().time() < deadline:
        if any(ev == event_type for _, ev, _ in calls[where]):
            return
        await asyncio.sleep(0.02)
    raise AssertionError(
        f"{event_type} non reçu via {where}: "
        f"user={calls[where]} admins={calls['admins']} broadcast={calls['broadcast']}"
    )


# ===== (a) Backup déclenché par un user : ciblé à l'émetteur =====

class TestUserTriggeredBackupTargeted:
    async def test_manual_backup_events_targeted_to_emitter(
        self,
        client: AsyncClient,
        admin_token,
        admin_user,
        configured_app,
        backup_storage,
        sse_spies,
    ):
        """Trigger manuel par un admin : backup_started/progress/completed partent
        uniquement à l'émetteur (send_to_user), aucun fan-out admin, et
        apps_updated reste en broadcast inchangé (ruling 1)."""
        zip_bytes = _make_zip()
        cm = _mock_async_client(
            create_response=_http_response(200, json_payload={"backup_id": "remote-1"}),
            download_response=_http_response(200, body=zip_bytes),
        )

        with patch("httpx.AsyncClient", return_value=cm):
            response = await client.post(
                f"/api/apps/{configured_app.slug}/backup/trigger",
                headers=get_auth_header(admin_token),
            )
            assert response.status_code == 202, response.text

            await _wait_for_event(sse_spies, "backup_completed")

        user_events = [(uid, ev) for uid, ev, _ in sse_spies["user"]]
        assert (admin_user.id, "backup_started") in user_events
        assert (admin_user.id, "backup_progress") in user_events
        assert (admin_user.id, "backup_completed") in user_events
        assert sse_spies["admins"] == []

        # Ruling 1 : la seule émission broadcast du flux est apps_updated (payload inchangé)
        assert sse_spies["broadcast"] == [
            ("apps_updated", {"reason": "backup_completed", "slug": configured_app.slug}),
        ]

        # Ruling 4 : backup_started peut garder created_by (l'émetteur lui-même)
        started_payload = next(p for _, ev, p in sse_spies["user"] if ev == "backup_started")
        assert started_payload["created_by"] == admin_user.username

    async def test_manual_backup_failure_targeted_to_emitter(
        self,
        client: AsyncClient,
        admin_token,
        admin_user,
        configured_app,
        backup_storage,
        sse_spies,
    ):
        """Échec d'un backup déclenché par un user : backup_failed ciblé à
        l'émetteur, pas de fan-out admin, pas d'apps_updated."""
        cm = _mock_async_client(create_response=_http_response(500, body=b"boom"))

        with patch("httpx.AsyncClient", return_value=cm):
            response = await client.post(
                f"/api/apps/{configured_app.slug}/backup/trigger",
                headers=get_auth_header(admin_token),
            )
            assert response.status_code == 202

            await _wait_for_event(sse_spies, "backup_failed")

        user_events = [(uid, ev) for uid, ev, _ in sse_spies["user"]]
        assert (admin_user.id, "backup_failed") in user_events
        assert sse_spies["admins"] == []
        assert sse_spies["broadcast"] == []


# ===== (b) Backup système (sans émetteur user) : fan-out admins =====

class TestSystemBackupFansOutAdmins:
    async def test_backup_without_emitter_fans_out_admins(
        self,
        async_session: AsyncSession,
        configured_app,
        backup_storage,
        sse_spies,
    ):
        """Backup sans émetteur user (scheduler/snapshot : created_by_id absent)
        : progression et complétion en fan-out send_to_admins, pas de send_to_user."""
        from app.routes.app_backups import perform_app_backup

        cm = _mock_async_client(
            create_response=_http_response(200, json_payload={"backup_id": "remote-1"}),
            download_response=_http_response(200, body=_make_zip()),
        )

        with patch("httpx.AsyncClient", return_value=cm):
            backup = await perform_app_backup(
                async_session,
                configured_app,
                created_by="scheduler",
                created_by_type="scheduler",
                # created_by_id absent (défaut None) : cas système
            )

        assert backup.status == "success"
        admin_events = [ev for ev, _ in sse_spies["admins"]]
        assert "backup_progress" in admin_events
        assert "backup_completed" in admin_events
        assert sse_spies["user"] == []
        # Ruling 1 : apps_updated reste en broadcast inchangé
        assert sse_spies["broadcast"] == [
            ("apps_updated", {"reason": "backup_completed", "slug": configured_app.slug}),
        ]

    async def test_backup_failure_without_emitter_fans_out_admins(
        self,
        async_session: AsyncSession,
        configured_app,
        backup_storage,
        sse_spies,
    ):
        """Échec d'un backup système : backup_failed en fan-out admins."""
        from app.routes.app_backups import BackupExecutionError, perform_app_backup

        cm = _mock_async_client(create_response=_http_response(500, body=b"boom"))
        with patch("httpx.AsyncClient", return_value=cm):
            with pytest.raises(BackupExecutionError):
                await perform_app_backup(
                    async_session,
                    configured_app,
                    created_by="snapshot",
                    created_by_type="snapshot",
                )

        admin_events = [ev for ev, _ in sse_spies["admins"]]
        assert "backup_failed" in admin_events
        assert sse_spies["user"] == []


# ===== Contrat du helper _emit_backup_event =====

class TestEmitBackupEventRouting:
    async def test_emit_backup_event_routes_by_notify_user_id(self, sse_spies):
        """notify_user_id int → send_to_user ; None → send_to_admins ;
        événement non backup_* (apps_updated) → broadcast inchangé."""
        from app.routes.app_backups import _emit_backup_event

        await _emit_backup_event("backup_progress", {"step": "storing"}, notify_user_id=42)
        await _emit_backup_event("backup_failed", {"error": "x"})
        await _emit_backup_event("apps_updated", {"reason": "backup_completed", "slug": "demo"})

        assert sse_spies["user"] == [(42, "backup_progress", {"step": "storing"})]
        assert sse_spies["admins"] == [("backup_failed", {"error": "x"})]
        assert sse_spies["broadcast"] == [
            ("apps_updated", {"reason": "backup_completed", "slug": "demo"}),
        ]


# ===== Push sync-to-hub (receive_backup) =====

class TestPushBackupReceived:
    async def test_push_m2m_backup_fans_out_admins_and_keeps_apps_updated_broadcast(
        self,
        client: AsyncClient,
        configured_app,
        service_account,
        backup_storage,
        sse_spies,
    ):
        """Push M2M d'une app (sync-to-hub) : pas d'humain émetteur →
        backup_completed en fan-out admins ; apps_updated reste en broadcast
        inchangé (ruling 1)."""
        token, _, _ = create_access_token(
            username=service_account.client_id,
            apps={configured_app.slug: "admin"},
            is_service_account=True,
        )
        response = await client.post(
            f"/api/apps/{configured_app.slug}/backup",
            headers=get_auth_header(token),
            files={"file": ("backup_push.zip", _make_zip(), "application/zip")},
        )
        assert response.status_code == 200, response.text

        admin_events = [ev for ev, _ in sse_spies["admins"]]
        assert "backup_completed" in admin_events
        assert sse_spies["user"] == []
        assert sse_spies["broadcast"] == [
            ("apps_updated", {"reason": "backup_received", "slug": configured_app.slug}),
        ]

    async def test_push_by_admin_user_targets_emitter(
        self,
        client: AsyncClient,
        admin_token,
        admin_user,
        configured_app,
        service_account,
        backup_storage,
        sse_spies,
    ):
        """Push de backup par un user admin : backup_completed ciblé à l'émetteur."""
        response = await client.post(
            f"/api/apps/{configured_app.slug}/backup",
            headers=get_auth_header(admin_token),
            files={"file": ("backup_push.zip", _make_zip(), "application/zip")},
        )
        assert response.status_code == 200, response.text

        user_events = [(uid, ev) for uid, ev, _ in sse_spies["user"]]
        assert (admin_user.id, "backup_completed") in user_events
        assert sse_spies["admins"] == []
        # apps_updated reste en broadcast inchangé
        assert sse_spies["broadcast"] == [
            ("apps_updated", {"reason": "backup_received", "slug": configured_app.slug}),
        ]
