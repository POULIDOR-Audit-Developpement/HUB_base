# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Tests de l'endpoint interne de purge fiche atelier (design 28/11/2026).

DELETE /api/apps/workshop-registry/{ws_slug} — même modèle de sécurité que
POST /api/apps/register (require_direct_entry + IP réseau Docker, pas de
bearer) : consommateur = hubctl depuis l'hôte via localhost:{HUB_API_PORT}.
Contrat : 200 {"deleted": bool, "app_slug": str} idempotent (fiche absente
jamais 404) ; 422 slug sans suffixe -ws ; 403 fiche existante non-atelier
(jamais une fiche prod).
"""
from unittest.mock import patch

import pytest
from sqlalchemy import select

from app.models import Application, ServiceAccount, service_account_app_access

PURGE_URL = "/api/apps/workshop-registry/wstest-ws"


async def _mk_ws_row(async_session, slug="wstest-ws", is_workshop=True,
                     with_owner_sa=False):
    """Fiche Application atelier (+ SA owner optionnel, convention nominale
    « SA - <name> » reconnue par is_owner_service_account)."""
    row = Application(name=slug, slug=slug, api_url="http://192.0.2.10:10000",
                      frontend_url="http://192.0.2.10:5200",
                      is_workshop=is_workshop, is_active=True)
    async_session.add(row)
    await async_session.commit()
    sa = None
    if with_owner_sa:
        sa = ServiceAccount(
            name=f"SA - {slug}", client_id=f"sa_{slug.replace('-', '_')}0000",
            client_secret_hash="hash-test", is_active=True)
        async_session.add(sa)
        await async_session.commit()
        await async_session.execute(
            service_account_app_access.insert().values(
                service_account_id=sa.id, app_id=row.id))
        await async_session.commit()
    return row, sa


async def _row_exists(async_session, slug):
    result = await async_session.execute(
        select(Application).where(Application.slug == slug))
    return result.scalar_one_or_none() is not None


async def _sa_exists(async_session, sa_id):
    result = await async_session.execute(
        select(ServiceAccount).where(ServiceAccount.id == sa_id))
    return result.scalar_one_or_none() is not None


@pytest.fixture
def docker_ip(monkeypatch):
    """IP réseau Docker pour les tests du contrat (garde IP testée à part,
    pattern des tests /register : app.routes.apps.is_docker_network_ip)."""
    monkeypatch.setattr("app.routes.apps.is_docker_network_ip", lambda ip: True)


async def test_purge_idempotent_when_absent(client, async_session, docker_ip):
    """Fiche absente → 200 {"deleted": false} (idempotent, jamais 404)."""
    r = await client.delete(PURGE_URL)
    assert r.status_code == 200, r.text
    assert r.json() == {"deleted": False, "app_slug": "wstest-ws"}


async def test_purge_deletes_workshop_row_and_owner_sa(client, async_session,
                                                       docker_ip):
    """Fiche is_workshop=True + SA owner → 200 deleted:true, cascade complète
    (0 ligne applications, 0 ligne service_accounts en base de test)."""
    row, sa = await _mk_ws_row(async_session, with_owner_sa=True)
    r = await client.delete(PURGE_URL)
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["deleted"] is True and data["app_slug"] == "wstest-ws"
    assert await _row_exists(async_session, "wstest-ws") is False
    assert await _sa_exists(async_session, sa.id) is False


async def test_purge_rejects_slug_without_ws_suffix(client, async_session,
                                                    docker_ip):
    """Slug sans suffixe -ws → 422 (garde anti-slip : jamais une fiche prod)."""
    r = await client.delete("/api/apps/workshop-registry/wstest")
    assert r.status_code == 422


async def test_purge_rejects_non_workshop_row(client, async_session, docker_ip):
    """Fiche -ws mais is_workshop=False (fiche prod) → 403, fiche INTACTE."""
    row, _ = await _mk_ws_row(async_session, is_workshop=False)
    r = await client.delete(PURGE_URL)
    assert r.status_code == 403, r.text
    assert await _row_exists(async_session, "wstest-ws") is True


async def test_purge_rejected_outside_docker_network(client, async_session):
    """IP hors réseau Docker → 403 (même garde que /register)."""
    with patch("app.routes.apps.is_docker_network_ip", return_value=False):
        r = await client.delete(PURGE_URL)
    assert r.status_code == 403


async def test_purge_rejected_behind_reverse_proxy(client, async_session,
                                                   docker_ip):
    """Garde require_direct_entry : en-têtes de frontal → 403 (hubctl appelle
    en direct sur le port hub-api, jamais via le frontal)."""
    r = await client.delete(PURGE_URL, headers={"X-Forwarded-For": "1.2.3.4"})
    assert r.status_code == 403
