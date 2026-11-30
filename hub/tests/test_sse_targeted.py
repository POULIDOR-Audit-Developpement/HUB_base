# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Événements SSE ciblés — fin du broadcast pour les notifications fonctionnelles.

Refonte flux SSE : `errors_acknowledged` part en fan-out admin (send_to_admins),
payload sans identité de tiers (le destinataire admin sait qui a acquitté —
pas besoin de acknowledged_by), et plus AUCUN broadcast.

Task 5 : `force_logout` part en envoi ciblé serveur (send_to_user) depuis
users.py (désactivation, rename, revoke-sessions) — payload réduit à
{user_id, reason} : le destinataire se reconnaît via user_id (filtre front
sse.js), `username` disparaît (règle anti-identité de tiers).

Task 6 : `user_permissions_changed` (users.py, apps.py) et `user_tags_changed`
/`user_tag_ack` (tags.py, user_groups.py) passent en envoi ciblé sans username.
"""
import asyncio

import pytest

from tests.conftest import get_auth_header


# ===========================================================================
# Task 5 : force_logout ciblé serveur
# ===========================================================================

def _spy_sse(monkeypatch, module):
    """Pose les spies de ciblage sur `module` (namespace de la route émettrice)
    + le filet events (pattern test_sse_targeted, groupe A)."""
    import app.routes.events as events_mod

    sent, broadcasted, notified = [], [], []

    async def fake_send(user_id, event_type, data=None):
        sent.append((user_id, event_type, data))

    async def fake_broadcast(event_type, data=None):
        broadcasted.append((event_type, data))

    def fake_notify(event_type, data=None):
        notified.append((event_type, data))

    monkeypatch.setattr(module, "send_to_user", fake_send, raising=False)
    monkeypatch.setattr(module, "broadcast_event", fake_broadcast, raising=False)
    monkeypatch.setattr(module, "notify_event", fake_notify, raising=False)
    # Filet : toute réintroduction d'un broadcast (notify_event importé
    # localement depuis events, ou broadcast direct) serait interceptée ici.
    monkeypatch.setattr(events_mod, "broadcast_event", fake_broadcast)
    monkeypatch.setattr(events_mod, "notify_event", fake_notify)
    return sent, broadcasted, notified


@pytest.mark.asyncio
async def test_force_logout_desactivation_cible_le_user_sans_broadcast(
    client, admin_user, test_user, admin_token, monkeypatch
):
    """PATCH /api/users/{id} {is_active: false} → send_to_user(T, "force_logout",
    {user_id, reason}) et AUCUN broadcast (fan-out ≠ fuite, Review Focus #3)."""
    import app.routes.users as users_mod

    sent, broadcasted, notified = _spy_sse(monkeypatch, users_mod)

    response = await client.patch(
        f"/api/users/{test_user.id}",
        json={"is_active": False},
        headers=get_auth_header(admin_token),
    )

    assert response.status_code == 200
    assert sent == [
        (test_user.id, "force_logout", {"user_id": test_user.id, "reason": "account_disabled"})
    ]
    assert broadcasted == []
    # Filet : force_logout ne repasse plus par notify_event (broadcast).
    assert [e for e in notified if e[0] == "force_logout"] == []


@pytest.mark.asyncio
async def test_force_logout_rename_cible_sans_username_ni_old_username(
    client, admin_user, test_user, admin_token, monkeypatch
):
    """POST /api/users/{id}/rename → send_to_user ciblé, payload réduit à
    {user_id, reason} : ni username ni old_username (ruling payload)."""
    import app.routes.users as users_mod

    sent, broadcasted, notified = _spy_sse(monkeypatch, users_mod)

    response = await client.post(
        f"/api/users/{test_user.id}/rename",
        json={"username": "nouveaulogin"},
        headers=get_auth_header(admin_token),
    )

    assert response.status_code == 200
    assert sent == [
        (test_user.id, "force_logout", {"user_id": test_user.id, "reason": "username_renamed"})
    ]
    assert broadcasted == []
    assert [e for e in notified if e[0] == "force_logout"] == []


@pytest.mark.asyncio
async def test_force_logout_revoke_sessions_cible_sans_revoked_by(
    client, admin_user, test_user, admin_token, monkeypatch
):
    """POST /api/users/{id}/revoke-sessions → send_to_user ciblé, payload
    {user_id, reason} : ni username ni revoked_by (identité de tiers)."""
    import app.routes.users as users_mod

    sent, broadcasted, notified = _spy_sse(monkeypatch, users_mod)

    response = await client.post(
        f"/api/users/{test_user.id}/revoke-sessions",
        headers=get_auth_header(admin_token),
    )

    assert response.status_code == 200
    assert sent == [
        (test_user.id, "force_logout", {"user_id": test_user.id, "reason": "admin_revoked"})
    ]
    assert broadcasted == []
    assert [e for e in notified if e[0] == "force_logout"] == []


@pytest.mark.asyncio
async def test_force_logout_user_hors_ligne_noop(client, admin_user, test_user, admin_token):
    """User absent à l'émission (Review Focus #2) : send_to_user réel sans
    connexion enregistrée → no-op silencieux, la route répond 200."""
    import app.routes.events as events_mod

    assert not events_mod._user_connections.get(test_user.id)
    response = await client.post(
        f"/api/users/{test_user.id}/revoke-sessions",
        headers=get_auth_header(admin_token),
    )
    assert response.status_code == 200


@pytest.mark.asyncio
async def test_force_logout_multi_onglets():
    """Review Focus #1 : 2 onglets du même user (2 queues dans
    _user_connections) → les DEUX reçoivent l'événement ciblé."""
    import app.routes.events as events_mod

    q1, q2 = asyncio.Queue(), asyncio.Queue()
    user_id = 987654  # user fictif : registre seul, aucune route appelée
    events_mod.register_user_connection(user_id, q1)
    events_mod.register_user_connection(user_id, q2)
    try:
        await events_mod.send_to_user(
            user_id, "force_logout", {"user_id": user_id, "reason": "admin_revoked"}
        )
        e1 = await asyncio.wait_for(q1.get(), timeout=1)
        e2 = await asyncio.wait_for(q2.get(), timeout=1)
    finally:
        events_mod.unregister_user_connection(user_id, q1)
        events_mod.unregister_user_connection(user_id, q2)

    for event in (e1, e2):
        assert event["type"] == "force_logout"
        assert event["data"] == {"user_id": user_id, "reason": "admin_revoked"}


# ===========================================================================
# Task 6 : user_permissions_changed + user_tags_changed/user_tag_ack ciblés
# ===========================================================================

@pytest.mark.asyncio
async def test_user_permissions_changed_cible_sans_username(
    client, admin_user, test_user, test_app, admin_token, monkeypatch
):
    """POST /api/users/{id}/apps → send_to_user(T, "user_permissions_changed",
    {user_id, apps_count}) : garde user_id (le front se reconnaît), perd
    username, aucun broadcast."""
    import app.routes.users as users_mod

    sent, broadcasted, notified = _spy_sse(monkeypatch, users_mod)

    response = await client.post(
        f"/api/users/{test_user.id}/apps",
        json={"assignments": [{"app_id": test_app.id, "role": "user"}]},
        headers=get_auth_header(admin_token),
    )

    assert response.status_code == 200
    assert sent == [
        (test_user.id, "user_permissions_changed", {"user_id": test_user.id, "apps_count": 1})
    ]
    assert broadcasted == []
    assert [e for e in notified if e[0] == "user_permissions_changed"] == []


@pytest.mark.asyncio
async def test_user_permissions_changed_app_approuvee_cible_sans_username(
    client, admin_user, test_user, async_session, admin_token, monkeypatch
):
    """POST /api/apps/{slug}/approve → chaque user ayant déjà un rôle sur l'app
    reçoit send_to_user(T, "user_permissions_changed", {user_id, app_slug,
    action}) : sans username, aucun broadcast."""
    import app.routes.apps as apps_mod
    from app.models import Application, ApprovalStatus, UserAppRole

    sent, broadcasted, notified = _spy_sse(monkeypatch, apps_mod)

    pending = Application(
        name="App Pending", slug="app-pending", description="En attente",
        icon="bi-box", color="#123456",
        api_url="http://pending:8000", frontend_url="http://pending:3000",
        callback_url="http://pending:3000/callback",
        is_active=False, requires_auth=True,
        approval_status=ApprovalStatus.pending,
    )
    async_session.add(pending)
    await async_session.commit()
    await async_session.refresh(pending)
    # Rôle posé AVANT l'approbation : ce user doit voir l'app apparaître
    async_session.add(UserAppRole(user_id=test_user.id, app_id=pending.id, role="user"))
    await async_session.commit()

    response = await client.post(
        "/api/apps/app-pending/approve",
        json={"approve": True},
        headers=get_auth_header(admin_token),
    )

    assert response.status_code == 200
    assert sent == [
        (
            test_user.id,
            "user_permissions_changed",
            {"user_id": test_user.id, "app_slug": "app-pending", "action": "app_approved"},
        )
    ]
    assert broadcasted == []
    assert [e for e in notified if e[0] == "user_permissions_changed"] == []


async def _tag_category(async_session):
    """Catégorie de tags active (pré-requis des routes /my et /user/{username})."""
    from app.models import TagCategory

    cat = TagCategory(
        slug="secteur", label="Secteur", is_multiple=True,
        source="csv", values=["aero", "rail"],
    )
    async_session.add(cat)
    await async_session.commit()
    return cat


@pytest.mark.asyncio
async def test_my_tags_changed_cible_sans_username(
    client, test_user, user_token, async_session, monkeypatch
):
    """PUT /api/tags/my (autosave user) → send_to_user(T, "tags_updated",
    {action: user_tags_changed, user_id}) : sans username, aucun broadcast."""
    import app.routes.tags as tags_mod

    await _tag_category(async_session)
    sent, broadcasted, notified = _spy_sse(monkeypatch, tags_mod)

    response = await client.put(
        "/api/tags/my",
        json={"tags": {"secteur": ["aero"]}},
        headers=get_auth_header(user_token),
    )

    assert response.status_code == 200
    assert sent == [
        (
            test_user.id,
            "tags_updated",
            {"action": "user_tags_changed", "user_id": test_user.id},
        )
    ]
    assert broadcasted == []
    assert [
        e for e in notified if (e[1] or {}).get("action") == "user_tags_changed"
    ] == []


@pytest.mark.asyncio
async def test_my_tag_ack_cible_sans_username(
    client, test_user, user_token, async_session, monkeypatch
):
    """POST /api/tags/my/acknowledge → send_to_user(T, "tags_updated",
    {action: user_tag_ack, user_id}) : sans username, aucun broadcast."""
    import app.routes.tags as tags_mod

    await _tag_category(async_session)
    sent, broadcasted, notified = _spy_sse(monkeypatch, tags_mod)

    response = await client.post(
        "/api/tags/my/acknowledge",
        json={"categories": ["secteur"]},
        headers=get_auth_header(user_token),
    )

    assert response.status_code == 200
    assert sent == [
        (
            test_user.id,
            "tags_updated",
            {"action": "user_tag_ack", "user_id": test_user.id},
        )
    ]
    assert broadcasted == []
    assert [
        e for e in notified if (e[1] or {}).get("action") == "user_tag_ack"
    ] == []


@pytest.mark.asyncio
async def test_admin_user_tags_changed_cible_sans_username(
    client, admin_user, test_user, async_session, admin_token, monkeypatch
):
    """PUT /api/tags/user/{username} (admin) → le user CIBLÉ reçoit
    send_to_user(T, "tags_updated", {action, user_id}) : l'admin ne reçoit pas
    l'événement d'un autre (fan-out ≠ fuite), sans username, aucun broadcast."""
    import app.routes.tags as tags_mod

    await _tag_category(async_session)
    sent, broadcasted, notified = _spy_sse(monkeypatch, tags_mod)

    response = await client.put(
        f"/api/tags/user/{test_user.username}",
        json={"tags": {"secteur": ["rail"]}},
        headers=get_auth_header(admin_token),
    )

    assert response.status_code == 200
    assert sent == [
        (
            test_user.id,
            "tags_updated",
            {"action": "user_tags_changed", "user_id": test_user.id},
        )
    ]
    assert broadcasted == []
    assert [
        e for e in notified if (e[1] or {}).get("action") == "user_tags_changed"
    ] == []


@pytest.mark.asyncio
async def test_user_group_tags_changed_cible_sans_broadcast(
    client, admin_user, test_user, admin_token, monkeypatch
):
    """Membres de groupe (user_groups.py :113 via _notify_members + :461) :
    un user_tags_changed CIBLÉ par utilisateur touché, sans username et sans
    broadcast ; groups_updated, lui, reste en broadcast (contrainte globale)."""
    import app.routes.user_groups as groups_mod

    sent, broadcasted, notified = _spy_sse(monkeypatch, groups_mod)
    headers = get_auth_header(admin_token)

    assert (
        await client.post(
            "/api/user-groups", json={"name": "G", "slug": "g"}, headers=headers
        )
    ).status_code == 201

    # Site :461 — remplacement des membres
    first = await client.put(
        "/api/user-groups/g/members",
        json={"user_ids": [test_user.id]},
        headers=headers,
    )
    assert first.status_code == 200
    assert sent == [
        (
            test_user.id,
            "tags_updated",
            {
                "action": "user_tags_changed",
                "user_id": test_user.id,
                "group_slug": "g",
            },
        )
    ]

    # Site :113 (_notify_members) — suppression du groupe : chaque membre perd
    # les droits hérités, son jeton doit se rafraîchir.
    sent.clear()
    assert (
        await client.delete("/api/user-groups/g", headers=headers)
    ).status_code == 204
    assert sent == [
        (
            test_user.id,
            "tags_updated",
            {"action": "user_tags_changed", "user_id": test_user.id},
        )
    ]

    # Aucun user_tags_changed/user_tag_ack ne repasse par le broadcast ;
    # groups_updated reste lui un notify_event (conservé, contrainte globale).
    assert [
        e
        for e in notified
        if (e[1] or {}).get("action") in ("user_tags_changed", "user_tag_ack")
    ] == []
    assert any(
        (e[1] or {}).get("action") == "groups_updated" for e in notified
    )
    assert broadcasted == []


# ===========================================================================
# Task 6 (extension) : user_permissions_changed en bulk users.py + profils
# ===========================================================================

@pytest.mark.asyncio
async def test_bulk_roles_user_permissions_changed_cible_sans_username(
    client, admin_user, test_user, test_app, admin_token, monkeypatch
):
    """POST /api/users/bulk/roles → send_to_user ciblé par utilisateur mis à
    jour : payload {user_id, apps_count} sans username, aucun broadcast."""
    import app.routes.users as users_mod

    sent, broadcasted, notified = _spy_sse(monkeypatch, users_mod)

    response = await client.post(
        "/api/users/bulk/roles",
        json={
            "updates": [
                {
                    "user_id": test_user.id,
                    "app_roles": [{"app_id": test_app.id, "role": "user"}],
                }
            ]
        },
        headers=get_auth_header(admin_token),
    )

    assert response.status_code == 200
    assert sent == [
        (test_user.id, "user_permissions_changed", {"user_id": test_user.id, "apps_count": 1})
    ]
    assert broadcasted == []
    assert [e for e in notified if e[0] == "user_permissions_changed"] == []


@pytest.mark.asyncio
async def test_profile_auto_sync_user_permissions_changed_cible_sans_username(
    client, admin_user, test_user, test_app, async_session, admin_token, monkeypatch
):
    """PUT /api/profiles/{id} avec app_roles → auto_sync : chaque utilisateur
    du profil reçoit send_to_user(T, "user_permissions_changed",
    {user_id, profile_id, action:"auto_sync"}) sans username, sans broadcast."""
    import app.routes.profiles as profiles_mod
    from app.models import Profile, user_profiles

    sent, broadcasted, notified = _spy_sse(monkeypatch, profiles_mod)

    profile = Profile(name="Profil SSE", description="Cible auto_sync")
    async_session.add(profile)
    await async_session.commit()
    await async_session.refresh(profile)
    await async_session.execute(
        user_profiles.insert().values(user_id=test_user.id, profile_id=profile.id)
    )
    await async_session.commit()

    response = await client.put(
        f"/api/profiles/{profile.id}",
        json={"app_roles": [{"app_id": test_app.id, "role": "user"}]},
        headers=get_auth_header(admin_token),
    )

    assert response.status_code == 200
    assert sent == [
        (
            test_user.id,
            "user_permissions_changed",
            {"user_id": test_user.id, "profile_id": profile.id, "action": "auto_sync"},
        )
    ]
    assert broadcasted == []
    assert [e for e in notified if e[0] == "user_permissions_changed"] == []


# ===========================================================================
# Task 10 : apps_updated sans identité de tiers (approved_by / rejected_by /
# user / registered_from_ip retirés — le front switch(action) ne voit aucune
# rupture, toutes les autres clés restent)
# ===========================================================================

def _apps_updated_payloads(notified):
    """Payloads apps_updated capturés par le spy notify_event (filet events)."""
    return [payload for event_type, payload in notified if event_type == "apps_updated"]


@pytest.mark.asyncio
async def test_apps_updated_approuve_sans_identite(
    client, admin_user, test_user, async_session, admin_token, monkeypatch
):
    """POST /api/apps/{slug}/approve (approve) → le payload apps_updated est
    EXACTEMENT {"action": "approved", "app_slug": slug} : sans approved_by
    (identité de tiers), aucune autre clé ajoutée."""
    import app.routes.apps as apps_mod
    from app.models import Application, ApprovalStatus

    sent, broadcasted, notified = _spy_sse(monkeypatch, apps_mod)

    pending = Application(
        name="App Approve SSE", slug="app-approve-sse", description="En attente",
        icon="bi-box", color="#123456",
        api_url="http://approve-sse:8000", frontend_url="http://approve-sse:3000",
        callback_url="http://approve-sse:3000/callback",
        is_active=False, requires_auth=True,
        approval_status=ApprovalStatus.pending,
    )
    async_session.add(pending)
    await async_session.commit()

    response = await client.post(
        "/api/apps/app-approve-sse/approve",
        json={"approve": True},
        headers=get_auth_header(admin_token),
    )

    assert response.status_code == 200, response.text
    payloads = _apps_updated_payloads(notified)
    assert payloads == [{"action": "approved", "app_slug": "app-approve-sse"}]
    assert broadcasted == []


@pytest.mark.asyncio
async def test_apps_updated_rejete_sans_identite(
    client, admin_user, async_session, admin_token, monkeypatch
):
    """POST /api/apps/{slug}/approve (reject) → payload EXACTEMENT
    {"action": "rejected", "app_slug": slug} : sans rejected_by."""
    import app.routes.apps as apps_mod
    from app.models import Application, ApprovalStatus

    sent, broadcasted, notified = _spy_sse(monkeypatch, apps_mod)

    pending = Application(
        name="App Reject SSE", slug="app-reject-sse", description="En attente",
        icon="bi-box", color="#123456",
        api_url="http://reject-sse:8000", frontend_url="http://reject-sse:3000",
        callback_url="http://reject-sse:3000/callback",
        is_active=False, requires_auth=True,
        approval_status=ApprovalStatus.pending,
    )
    async_session.add(pending)
    await async_session.commit()

    response = await client.post(
        "/api/apps/app-reject-sse/approve",
        json={"approve": False, "reason": "Non conforme"},
        headers=get_auth_header(admin_token),
    )

    assert response.status_code == 200, response.text
    payloads = _apps_updated_payloads(notified)
    assert payloads == [{"action": "rejected", "app_slug": "app-reject-sse"}]
    assert broadcasted == []


@pytest.mark.asyncio
async def test_apps_updated_toggle_sans_user(
    client, admin_user, async_session, admin_token, monkeypatch
):
    """PATCH /api/apps/{id}/toggle-active → payload apps_updated garde
    {action, app_slug, app_name, is_active} mais PERD la clé user."""
    import app.routes.apps as apps_mod
    from app.models import Application

    sent, broadcasted, notified = _spy_sse(monkeypatch, apps_mod)

    app = Application(
        name="App Toggle SSE", slug="app-toggle-sse", description="Toggle",
        icon="bi-box", color="#123456",
        api_url="http://toggle-sse:8000", frontend_url="http://toggle-sse:3000",
        callback_url="http://toggle-sse:3000/callback",
        is_active=True, requires_auth=True,
    )
    async_session.add(app)
    await async_session.commit()
    await async_session.refresh(app)

    response = await client.patch(
        f"/api/apps/{app.id}/toggle-active",
        headers=get_auth_header(admin_token),
    )

    assert response.status_code == 200, response.text
    payloads = _apps_updated_payloads(notified)
    assert len(payloads) == 1
    assert payloads[0] == {
        "action": "toggled",
        "app_slug": "app-toggle-sse",
        "app_name": "App Toggle SSE",
        "is_active": False,
    }
    assert "user" not in payloads[0]
    assert broadcasted == []


@pytest.mark.asyncio
async def test_apps_updated_batch_import_sans_user(
    client, admin_user, async_session, admin_token, tmp_path, monkeypatch
):
    """POST /api/apps/batch-import → payload garde {action, created, updated,
    source} mais PERD la clé user."""
    from unittest.mock import patch

    import app.routes.apps as apps_mod
    import app.routes.service_accounts as sa_mod

    sent, broadcasted, notified = _spy_sse(monkeypatch, apps_mod)

    with patch.object(sa_mod, "SECRETS_DIR", tmp_path):
        response = await client.post(
            "/api/apps/batch-import",
            json={"apps": [{
                "base_slug": "app-batch-sse", "name": "App Batch SSE",
                "api_port": 19901, "frontend_port": 19902,
            }]},
            headers=get_auth_header(admin_token),
        )

    assert response.status_code == 200, response.text
    payloads = _apps_updated_payloads(notified)
    assert len(payloads) == 1
    assert payloads[0] == {
        "action": "batch_import",
        "created": 1,
        "updated": 0,
        "source": "batch-import",
    }
    assert "user" not in payloads[0]
    assert broadcasted == []


@pytest.mark.asyncio
async def test_apps_updated_auto_register_sans_registered_from_ip(
    client, admin_user, async_session, admin_token, tmp_path, monkeypatch
):
    """POST /api/apps/register (auto-enregistrement Docker) → payload garde
    {action, app_slug, app_name, source, is_remote} mais PERD la clé
    registered_from_ip."""
    from unittest.mock import patch

    import app.routes.apps as apps_mod
    import app.routes.service_accounts as sa_mod

    sent, broadcasted, notified = _spy_sse(monkeypatch, apps_mod)
    monkeypatch.setattr(apps_mod, "is_docker_network_ip", lambda ip: True)

    with patch.object(sa_mod, "SECRETS_DIR", tmp_path):
        response = await client.post(
            "/api/apps/register",
            json={"slug": "app-autoreg-sse", "name": "App AutoReg SSE",
                  "api_port": 19911},
        )

    assert response.status_code == 200, response.text
    payloads = _apps_updated_payloads(notified)
    assert len(payloads) == 1
    # Contrat exact : la clé registered_from_ip a disparu, toutes les autres
    # restent (is_remote vaut None sans custom_host — logique route inchangée).
    assert set(payloads[0].keys()) == {
        "action", "app_slug", "app_name", "source", "is_remote"
    }
    assert payloads[0]["action"] == "created"
    assert payloads[0]["app_slug"] == "app-autoreg-sse"
    assert payloads[0]["app_name"] == "App AutoReg SSE"
    assert payloads[0]["source"] == "auto-register"
    assert broadcasted == []


# ===========================================================================
# Task 5 (extension) : force_logout d'invalidate_user_sessions (auth.py)
# ===========================================================================

@pytest.mark.asyncio
async def test_invalidate_user_sessions_force_logout_cible_sans_username(
    test_user, async_session, monkeypatch
):
    """invalidate_user_sessions (auth.py — reset/change de mot de passe) émet
    un force_logout CIBLÉ {user_id, reason} : plus de broadcast ni username.
    L'import de send_to_user est local (évite un cycle) : l'espion se pose sur
    le namespace events, résolu à l'appel."""
    import app.routes.events as events_mod

    sent, broadcasted, notified = [], [], []

    async def fake_send(user_id, event_type, data=None):
        sent.append((user_id, event_type, data))

    async def fake_broadcast(event_type, data=None):
        broadcasted.append((event_type, data))

    def fake_notify(event_type, data=None):
        notified.append((event_type, data))

    monkeypatch.setattr(events_mod, "send_to_user", fake_send)
    monkeypatch.setattr(events_mod, "broadcast_event", fake_broadcast)
    monkeypatch.setattr(events_mod, "notify_event", fake_notify)

    from app.auth import invalidate_user_sessions
    await invalidate_user_sessions(async_session, test_user.id, "password_changed")

    assert sent == [
        (test_user.id, "force_logout", {"user_id": test_user.id, "reason": "password_changed"})
    ]
    assert broadcasted == []
    assert [e for e in notified if e[0] == "force_logout"] == []


# ===========================================================================
# Task B (groupe C, extension G) : fan-out admin pour
# account_request_notification_admins_updated (fin du broadcast — payload
# inchangé, déjà sans identité de tiers)
# ===========================================================================

@pytest.mark.asyncio
async def test_notification_admins_updated_fan_out_admins_sans_broadcast(
    client, admin_user, admin_token, monkeypatch
):
    """PUT /api/account-requests/notification-admins → send_to_admins
    ("account_request_notification_admins_updated", {action: "updated"}) :
    payload inchangé (sans identité), aucun broadcast."""
    import app.routes.events as events_mod

    sent, broadcasted = [], []

    async def fake_send_to_admins(event_type, data=None):
        sent.append((event_type, data))
        return len(sent)

    async def fake_broadcast(event_type, data=None):
        broadcasted.append((event_type, data))

    # Le module émetteur importe broadcast_event en différé (import local à
    # l'appel) : les espions se posent sur le namespace events.
    monkeypatch.setattr(events_mod, "send_to_admins", fake_send_to_admins)
    monkeypatch.setattr(events_mod, "broadcast_event", fake_broadcast)

    response = await client.put(
        "/api/account-requests/notification-admins",
        json={"admin_ids": [admin_user.id]},
        headers=get_auth_header(admin_token),
    )

    assert response.status_code == 200
    assert sent == [
        ("account_request_notification_admins_updated", {"action": "updated"})
    ]
    assert broadcasted == []


@pytest.mark.asyncio
async def test_ack_errors_cible_les_admins_sans_broadcast(
    client, admin_user, admin_token, monkeypatch
):
    """POST /api/audit/errors/acknowledge → send_to_admins("errors_acknowledged",
    payload réduit à {acknowledged_at}), et aucun broadcast côté SSE."""
    import app.routes.audit as audit_mod
    import app.routes.events as events_mod

    sent = []

    async def fake_send_to_admins(event_type, data=None):
        sent.append((event_type, data))
        return len(sent)

    broadcasted = []

    async def fake_broadcast(event_type, data=None):
        broadcasted.append((event_type, data))

    notified = []

    def fake_notify_event(event_type, data=None):
        notified.append((event_type, data))

    # Spies posés sur app.routes.audit : la route résout send_to_admins via son
    # namespace module, et ne doit jamais diffuser en broadcast.
    monkeypatch.setattr(audit_mod, "send_to_admins", fake_send_to_admins)
    monkeypatch.setattr(audit_mod, "broadcast_event", fake_broadcast, raising=False)
    # Filet : toute réintroduction d'un broadcast (notify_event importé localement
    # depuis events) serait interceptée ici.
    monkeypatch.setattr(events_mod, "notify_event", fake_notify_event)

    response = await client.post(
        "/api/audit/errors/acknowledge", headers=get_auth_header(admin_token)
    )

    assert response.status_code == 200
    assert len(sent) == 1
    event_type, payload = sent[0]
    assert event_type == "errors_acknowledged"
    # Payload final : acknowledged_at seul — SANS acknowledged_by (ni toute
    # autre identité de tiers)
    assert set(payload.keys()) == {"acknowledged_at"}
    assert broadcasted == []
    assert notified == []
