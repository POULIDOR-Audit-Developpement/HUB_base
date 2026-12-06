# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""
Nom de l'app dans la ligne d'erreur — `error_logs.source_app_slug` (spec 2026-12-06, § 6.1).

Une ré-inscription refusée par la porte (POST /api/apps/register, 401 « Token M2M
requis pour réinscrire cette application ») ne s'accompagne d'aucun en-tête X-Slug
fiable, alors que l'app visée est connue de la porte : celle-ci rattache le slug à
son exception, et le handler global journalise ce slug avant celui de l'en-tête.
Sans valeur portée par l'exception, l'en-tête X-Slug reste la source.
"""
import pytest
from httpx import AsyncClient
from sqlalchemy import select
from unittest.mock import patch

from app.auth import get_password_hash
from app.models import Application, ErrorLog, ServiceAccount


async def _logs(async_session, path: str) -> list[ErrorLog]:
    result = await async_session.execute(select(ErrorLog).where(ErrorLog.request_path == path))
    return list(result.scalars().all())


@pytest.mark.asyncio
async def test_register_401_error_log_carries_app_slug(client: AsyncClient, async_session):
    app = Application(name="Guard App", slug="guard-app", api_url="http://localhost:8000", is_active=True)
    sa = ServiceAccount(name="SA - Guard App", client_id="sa_guard000000000000000000001",
                        client_secret_hash="test-hash", is_active=True)
    sa.applications.append(app)
    async_session.add(sa)
    await async_session.commit()

    with patch("app.routes.apps.is_docker_network_ip", return_value=True):
        response = await client.post("/api/apps/register",
                                     json={"slug": "guard-app", "api_port": 8080, "frontend_port": 3000})

    assert response.status_code == 401
    logs = await _logs(async_session, "/api/apps/register")
    assert len(logs) == 1
    assert logs[0].source_app_slug == "guard-app"


@pytest.mark.asyncio
async def test_error_log_keeps_x_slug_header_when_exception_has_none(client: AsyncClient, async_session):
    response = await client.get("/api/does-not-exist", headers={"X-Slug": "from-header"})
    assert response.status_code == 404
    logs = await _logs(async_session, "/api/does-not-exist")
    assert logs[-1].source_app_slug == "from-header"


@pytest.mark.asyncio
async def test_error_log_truncates_x_slug_header_to_column_size(client: AsyncClient, async_session):
    """L'en-tête X-Slug est tronqué à la taille de la colonne (50), comme l'est
    le slug porté par l'exception. Sinon, sous PostgreSQL, une valeur trop
    longue fait perdre toute la ligne d'erreur, avalée en avertissement — un
    moyen trivial de masquer ses propres lignes. La base de test (SQLite)
    n'applique pas la taille : sans troncature, la ligne garde les 80 signes."""
    slug = "a" * 80
    response = await client.get("/api/does-not-exist", headers={"X-Slug": slug})
    assert response.status_code == 404
    logs = await _logs(async_session, "/api/does-not-exist")
    assert len(logs) == 1, "la ligne d'erreur doit être journalisée, jamais perdue"
    assert logs[0].source_app_slug == slug[:50]


# --- Compléments aux deux tests ci-dessus : priorité sur l'en-tête et second motif de refus ---

async def _app_with_owner_sa(async_session, *, linked: ServiceAccount = None) -> None:
    """App « guard-app » dont le compte de service PROPRIÉTAIRE existe (nom canonique),
    optionnellement liée à un second compte non propriétaire."""
    app = Application(name="Guard App", slug="guard-app", api_url="http://localhost:8000", is_active=True)
    owner = ServiceAccount(name="SA - Guard App", client_id="sa_guard000000000000000000001",
                           client_secret_hash="test-hash", is_active=True)
    owner.applications.append(app)
    async_session.add(owner)
    if linked is not None:
        linked.applications.append(app)
        async_session.add(linked)
    await async_session.commit()


@pytest.mark.asyncio
async def test_register_401_error_log_slug_of_exception_wins_over_header(client: AsyncClient, async_session):
    """Le slug porté par l'exception prime sur un en-tête X-Slug divergent."""
    await _app_with_owner_sa(async_session)

    with patch("app.routes.apps.is_docker_network_ip", return_value=True):
        response = await client.post("/api/apps/register",
                                     json={"slug": "guard-app", "api_port": 8080, "frontend_port": 3000},
                                     headers={"X-Slug": "impostor-app"})

    assert response.status_code == 401
    logs = await _logs(async_session, "/api/apps/register")
    assert len(logs) == 1
    assert logs[0].source_app_slug == "guard-app"


@pytest.mark.asyncio
async def test_register_401_with_non_owner_token_error_log_carries_app_slug(client: AsyncClient, async_session):
    """Jeton valide d'un compte LIÉ mais non propriétaire : même porte, même slug."""
    linked_client_id = "sa_linked00000000000000000002"
    await _app_with_owner_sa(async_session, linked=ServiceAccount(
        name="Linked SA", client_id=linked_client_id,
        client_secret_hash=get_password_hash("linked-secret"), is_active=True,
    ))
    mint = await client.post("/api/auth/token", data={
        "grant_type": "client_credentials",
        "client_id": linked_client_id,
        "client_secret": "linked-secret",
    })
    assert mint.status_code == 200, f"{mint.status_code}: {mint.text}"

    with patch("app.routes.apps.is_docker_network_ip", return_value=True):
        response = await client.post(
            "/api/apps/register",
            json={"slug": "guard-app", "api_port": 8080, "frontend_port": 3000},
            headers={"Authorization": f"Bearer {mint.json()['access_token']}"},
        )

    assert response.status_code == 401
    logs = await _logs(async_session, "/api/apps/register")
    assert len(logs) == 1
    assert logs[0].source_app_slug == "guard-app"
