# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Renommage exceptionnel du login : tracé, révocatoire, unique."""
import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.auth import create_access_token
from app.models import User
from tests.conftest import get_auth_header


@pytest.mark.asyncio
async def test_rename_success(client, admin_user, test_user):
    token, _, _ = create_access_token(username=admin_user.username, apps={})

    response = await client.post(
        f"/api/users/{test_user.id}/rename",
        json={"username": "JMartin"},
        headers=get_auth_header(token),
    )

    assert response.status_code == 200
    data = response.json()
    assert data["username"] == "jmartin"  # normalisé lowercase

    # Vérifier en base
    from app.database import async_session_maker

    async with async_session_maker() as session:
        result = await session.execute(select(User).where(User.id == test_user.id))
        assert result.scalar_one().username == "jmartin"


@pytest.mark.asyncio
async def test_rename_duplicate_returns_409(client, admin_user, test_user):
    token, _, _ = create_access_token(username=admin_user.username, apps={})

    response = await client.post(
        f"/api/users/{test_user.id}/rename",
        json={"username": admin_user.username},
        headers=get_auth_header(token),
    )

    assert response.status_code == 409


@pytest.mark.asyncio
async def test_rename_forbidden_for_non_admin(client, admin_user, test_user):
    token, _, _ = create_access_token(username=test_user.username, apps={})

    response = await client.post(
        f"/api/users/{admin_user.id}/rename",
        json={"username": "hacked"},
        headers=get_auth_header(token),
    )

    assert response.status_code == 403


@pytest.mark.asyncio
async def test_rename_revokes_old_token_and_notifies(client, admin_user, test_user, monkeypatch):
    """L'ancien JWT (sub=ancien username) devient invalide + force_logout ciblé
    (send_to_user, payload {user_id, reason} sans username)."""
    events = []

    from app.routes import users as users_module

    async def fake_send(user_id, event_type, data=None):
        events.append((event_type, data or {}))

    monkeypatch.setattr(users_module, "send_to_user", fake_send)

    old_token, _, _ = create_access_token(username=test_user.username, apps={})
    admin_token, _, _ = create_access_token(username=admin_user.username, apps={})

    response = await client.post(
        f"/api/users/{test_user.id}/rename",
        json={"username": "jmartin"},
        headers=get_auth_header(admin_token),
    )
    assert response.status_code == 200

    # L'ancien token ne résout plus (sub = ancien username)
    old_response = await client.patch(
        f"/api/users/{test_user.id}",
        json={"is_active": True},
        headers=get_auth_header(old_token),
    )
    assert old_response.status_code == 401

    logout_events = [e for e in events if e[0] == "force_logout"]
    assert logout_events and logout_events[0][1] == {
        "user_id": test_user.id,
        "reason": "username_renamed",
    }


@pytest.mark.asyncio
async def test_rename_writes_audit_entry(client, admin_user, test_user):
    """Opération EXCEPTIONNELLE et TRACÉE : une entrée audit rename_user est écrite."""
    old = test_user.username  # capturer avant le rename (attribut fixture ensuite stale)

    token, _, _ = create_access_token(username=admin_user.username, apps={})

    response = await client.post(
        f"/api/users/{test_user.id}/rename",
        json={"username": "jmartin"},
        headers=get_auth_header(token),
    )
    assert response.status_code == 200

    from app.database import async_session_maker
    from app.models import AuditLog

    async with async_session_maker() as session:
        result = await session.execute(
            select(AuditLog).where(AuditLog.action == "rename_user")
        )
        entry = result.scalar_one()
        assert entry.target == f"{old} -> jmartin"
        assert entry.response_status == 200


@pytest.mark.asyncio
async def test_rename_revokes_oidc_refresh_tokens(client, admin_user, test_user, async_session):
    """Le rename révoque aussi les refresh tokens OIDC (sessions SSO tierces : Vikunja…)."""
    from app.models import OAuthClient, OAuthRefreshToken

    oauth_client = OAuthClient(client_id="oc_test", client_secret_hash="x", name="Vikunja")
    async_session.add(oauth_client)
    await async_session.flush()

    rt = OAuthRefreshToken(
        token_hash="rt-hash-test-1",
        client_id="oc_test",
        user_id=test_user.id,
        scope="openid profile",
        expires_at=None,
    )
    async_session.add(rt)
    await async_session.commit()
    assert rt.revoked_at is None

    token, _, _ = create_access_token(username=admin_user.username, apps={})

    response = await client.post(
        f"/api/users/{test_user.id}/rename",
        json={"username": "jmartin"},
        headers=get_auth_header(token),
    )
    assert response.status_code == 200

    await async_session.refresh(rt)
    assert rt.revoked_at is not None


@pytest.mark.asyncio
async def test_rename_race_returns_409(client, admin_user, test_user, async_session, monkeypatch):
    """Deux renames concurrents : le second lève IntegrityError (contrainte UNIQUE) → 409, pas 500."""
    original_commit = async_session.commit
    calls = {"n": 0}

    async def flaky_commit(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise IntegrityError(
                "UPDATE users SET username=:username",
                {},
                Exception("UNIQUE constraint failed: users.username"),
            )
        return await original_commit(*args, **kwargs)

    monkeypatch.setattr(async_session, "commit", flaky_commit)

    token, _, _ = create_access_token(username=admin_user.username, apps={})

    response = await client.post(
        f"/api/users/{test_user.id}/rename",
        json={"username": "jmartin"},
        headers=get_auth_header(token),
    )

    assert response.status_code == 409
    assert response.json()["detail"] == "Ce nom d'utilisateur existe déjà"
    assert calls["n"] == 1
