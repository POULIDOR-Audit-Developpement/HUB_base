# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""
Endpoints admin de la réparation M2M (spec 2026-12-06, § 6.3.7) :
`POST /api/apps/{slug}/m2m-heal` (202 « started » / 409 « refused ») et
`POST /api/apps/{slug}/m2m-heal-reset` (200 « reset », état effacé).

Tests verbatim du brief T6, à un correctif mécanique près (cf. rapport T6) :
`assert_awaited_once_with` y est écrit `assert_called_once_with`. Sur
Python 3.12, `patch` d'une fonction SYNchrone (`start_heal`, T5) produit un
`MagicMock` — qui ne porte aucune assertion `*_awaited_*` (AttributeError
« not a valid assertion ») et ne supporte pas `__await__` : l'endpoint ne
peut qu'appeler `start_heal` sans await. La preuve du lancement reste
identique : un appel unique, avec le slug et `trigger="manual"`.

Aucun test ne touche au démon Docker ni à la rotation : `start_heal` est
remplacé ; le reset opère sur l'état persistant réel (`record_refusal`,
`clear_state`, `load_state`).
"""
from unittest.mock import patch

import pytest

from app import m2m_heal
from app.models import ApprovalStatus, Application, ServiceAccount
from tests.conftest import get_auth_header


async def _seed_guard_app(db) -> Application:
    """Sème l'app « guard-app » (approuvée, active) et son compte propriétaire
    « SA - Guard App ». Pas de hachage bcrypt : aucun flux d'authentification
    M2M n'est exercé ici (le lancement est remplacé, le reset ne s'authentifie
    pas au conteneur)."""
    app = Application(
        name="Guard App", slug="guard-app", api_url="http://localhost:8000",
        is_active=True, approval_status=ApprovalStatus.approved,
    )
    owner = ServiceAccount(
        name="SA - Guard App", client_id="sa_guard000000000000000000001",
        client_secret_hash="test-hash", is_active=True,
    )
    owner.applications.append(app)
    db.add(owner)
    await db.commit()
    return app


@pytest.mark.asyncio
async def test_m2m_heal_starts(client, admin_token, async_session):
    await _seed_guard_app(async_session)
    with patch("app.routes.apps.m2m_heal.start_heal", return_value=None) as start:
        response = await client.post("/api/apps/guard-app/m2m-heal", headers=get_auth_header(admin_token))
    assert response.status_code == 202 and response.json() == {"status": "started", "reason": None}
    start.assert_called_once_with("guard-app", trigger="manual")


@pytest.mark.asyncio
async def test_m2m_heal_refused(client, admin_token, async_session):
    await _seed_guard_app(async_session)
    with patch("app.routes.apps.m2m_heal.start_heal", return_value="already_running"):
        response = await client.post("/api/apps/guard-app/m2m-heal", headers=get_auth_header(admin_token))
    assert response.status_code == 409 and response.json()["reason"] == "already_running"


@pytest.mark.asyncio
async def test_m2m_heal_unknown_app(client, admin_token):
    response = await client.post("/api/apps/nope/m2m-heal", headers=get_auth_header(admin_token))
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_m2m_heal_requires_admin(client, user_token):
    response = await client.post("/api/apps/test-app/m2m-heal", headers=get_auth_header(user_token))
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_m2m_heal_reset_requires_admin(client, user_token, async_session):
    """Miroir de `test_m2m_heal_requires_admin` : le réarmement est réservé aux
    admins. Un jeton d'utilisateur simple est refusé AVANT toute écriture —
    la ligne d'état reste intacte, l'impasse et son abandon ne s'effacent pas
    à la demande d'un non-admin."""
    await _seed_guard_app(async_session)
    await m2m_heal.record_refusal(async_session, "guard-app", "10.42.0.1")
    await async_session.commit()
    response = await client.post("/api/apps/guard-app/m2m-heal-reset", headers=get_auth_header(user_token))
    assert response.status_code == 403
    assert await m2m_heal.load_state(async_session, "guard-app") is not None


@pytest.mark.asyncio
async def test_m2m_heal_reset_clears_state(client, admin_token, async_session):
    await _seed_guard_app(async_session)
    await m2m_heal.record_refusal(async_session, "guard-app", "10.42.0.1")
    await async_session.commit()
    response = await client.post("/api/apps/guard-app/m2m-heal-reset", headers=get_auth_header(admin_token))
    assert response.status_code == 200 and response.json() == {"status": "reset", "reason": None}
    assert await m2m_heal.load_state(async_session, "guard-app") is None
