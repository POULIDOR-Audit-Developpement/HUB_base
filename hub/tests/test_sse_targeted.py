# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Événements SSE ciblés — fin du broadcast pour les notifications fonctionnelles.

Refonte flux SSE : `errors_acknowledged` part en fan-out admin (send_to_admins),
payload sans identité de tiers (le destinataire admin sait qui a acquitté —
pas besoin de acknowledged_by), et plus AUCUN broadcast.
"""
import pytest

from tests.conftest import get_auth_header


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
