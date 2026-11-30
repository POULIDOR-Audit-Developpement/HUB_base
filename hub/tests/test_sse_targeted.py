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
