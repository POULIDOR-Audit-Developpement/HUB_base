# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Fan-out admin via send_to_admins (app/routes/events.py).

Refonte flux SSE : les événements fonctionnels destinés aux admins partent
en envoi ciblé serveur. Le helper ne doit toucher QUE les admins actifs —
pas les admins désactivés, pas les users simples.
"""
import pytest

from app.auth import get_password_hash
from app.models import User
from app.routes import events


@pytest.mark.asyncio
async def test_send_to_admins_ne_cible_que_les_admins_actifs(
    monkeypatch, async_session, admin_user
):
    sent = []

    async def fake_send(user_id, event_type, data=None):
        sent.append((user_id, event_type, data))

    monkeypatch.setattr(events, "send_to_user", fake_send)

    # seed : 1 admin actif (fixture admin_user), 1 admin inactif, 1 user simple
    # actif — pattern de seed de test_alert_checker.py (session async du conftest)
    inactive_admin = User(
        username="admin_inactif",
        email="admin_inactif@example.com",
        hashed_password=get_password_hash("admin123"),
        is_active=False,
        is_admin=True,
    )
    simple_user = User(
        username="simple",
        email="simple@example.com",
        hashed_password=get_password_hash("user123"),
        is_active=True,
        is_admin=False,
    )
    async_session.add_all([inactive_admin, simple_user])
    await async_session.commit()

    n = await events.send_to_admins("test_event", {"k": "v"})

    assert sent == [(admin_user.id, "test_event", {"k": "v"})]
    assert n == 1
