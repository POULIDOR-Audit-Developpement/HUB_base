# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Aucun événement de télémétrie ne doit plus être émis (design §5, règle §4.1).

Types supprimés à la source (la collecte interne — AuditLog, ErrorLog,
segments de présence, sessions — reste inchangée, seuls les push SSE
disparaissent) :
- audit_updated (fin des push d'activité d'audit) ;
- active_users_changed (fin du push de présence) ;
- stats_updated (fin du push périodique de compteurs).

Le spy branche `notify_event` à la SOURCE (app.routes.events) — les helpers
d'émission l'importent en différé — et sur la référence importée au chargement
par app.routes.auth (sites d'émission directs).
"""
import pytest

from tests.conftest import get_auth_header

TELEMETRY_TYPES = {"audit_updated", "active_users_changed", "stats_updated"}

# Périmètre interdit à cette étape du chantier (élargi tâche après tâche,
# jusqu'au contrat complet : aucun type de TELEMETRY_TYPES émis nulle part).
FORBIDDEN = {"audit_updated"}


def make_spy(monkeypatch):
    """Capture toute émission notify_event, où que le module l'importe."""
    emissions = []

    def _spy(event_type, data=None):
        emissions.append((event_type, data))

    monkeypatch.setattr("app.routes.events.notify_event", _spy)
    # auth.py importait notify_event au chargement du module : patcher aussi sa
    # référence locale tant qu'elle existe (raising=False : après suppression
    # des sites directs, auth n'importe plus le symbole).
    monkeypatch.setattr("app.routes.auth.notify_event", _spy, raising=False)
    return emissions


def assert_no_telemetry(emissions):
    leaked = [(t, d) for t, d in emissions if t in FORBIDDEN]
    assert leaked == [], f"Événements de télémétrie émis : {leaked}"


async def _login(client, username="testuser", password="testpass123"):
    return await client.post(
        "/api/auth/token",
        data={"grant_type": "password", "username": username, "password": password},
    )


@pytest.mark.asyncio
async def test_login_n_emet_pas_de_telemetrie(client, test_user, monkeypatch):
    emissions = make_spy(monkeypatch)
    r = await _login(client)
    assert r.status_code == 200
    assert_no_telemetry(emissions)


@pytest.mark.asyncio
async def test_change_password_n_emet_pas_de_telemetrie(client, user_token, monkeypatch):
    emissions = make_spy(monkeypatch)
    r = await client.put(
        "/api/auth/change-password",
        json={"current_password": "testpass123", "new_password": "newpass456"},
        headers=get_auth_header(user_token),
    )
    assert r.status_code == 200
    assert_no_telemetry(emissions)


@pytest.mark.asyncio
async def test_recover_reset_n_emet_pas_de_telemetrie(client, test_user, admin_token, monkeypatch):
    emissions = make_spy(monkeypatch)
    gen = await client.post(
        f"/api/users/{test_user.id}/password-reset-code",
        headers=get_auth_header(admin_token),
    )
    assert gen.status_code == 200
    verify = await client.post(
        "/api/auth/recover/verify",
        json={"username": "testuser", "reset_code": gen.json()["code"]},
    )
    assert verify.status_code == 200
    r = await client.post(
        "/api/auth/recover/reset",
        json={
            "username": "testuser",
            "reset_token": verify.json()["reset_token"],
            "new_password": "newpass456",
        },
    )
    assert r.status_code == 200
    assert_no_telemetry(emissions)


@pytest.mark.asyncio
async def test_logout_n_emet_pas_de_telemetrie(client, user_token, monkeypatch):
    login = await _login(client)
    assert login.status_code == 200
    emissions = make_spy(monkeypatch)
    r = await client.post("/api/auth/logout", headers=get_auth_header(user_token))
    assert r.status_code == 200
    assert_no_telemetry(emissions)
