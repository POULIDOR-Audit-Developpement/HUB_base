# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Graphe des dépendances prod-only + purge cascade des lignes app_dependencies.

Le graphe admin (GET /api/apps/dependencies) ne doit jamais montrer d'atelier :
une ligne dont `source_slug` ou `target_slug` (a) joint une fiche
`Application.is_workshop=True` OU (b) finit par `-ws` (fallback orphelines
historiques) est masquée. Sémantique left-join : une ligne dont un slug ne
joint AUCUNE fiche reste visible si elle ne finit pas par `-ws`.

Côté suppression, `delete_app_cascade` purge les lignes `AppDependency` du
slug (source ou cible) et compte le nombre de liens supprimés.
"""
import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.models import AppDependency, Application
from app.auth import create_access_token


def _admin_headers(admin_user) -> dict:
    token, _, _ = create_access_token(username=admin_user.username, apps={})
    return {"Authorization": f"Bearer {token}"}


async def _create_app(session, slug: str, is_workshop: bool) -> Application:
    app = Application(
        name=slug,
        slug=slug,
        api_url=f"http://{slug}:8000",
        is_workshop=is_workshop,
    )
    session.add(app)
    await session.commit()
    return app


async def _graph_pairs(client: AsyncClient, admin_user) -> set:
    r = await client.get("/api/apps/dependencies", headers=_admin_headers(admin_user))
    assert r.status_code == 200
    return {(d["source"], d["target"]) for d in r.json()["dependencies"]}


@pytest.mark.asyncio
async def test_get_dependencies_hides_ws_joined_rows(
    client: AsyncClient, admin_user, async_session
):
    """Une ligne dont un bout joint une fiche atelier (is_workshop=True) est absente."""
    await _create_app(async_session, "app-exemple-ws", is_workshop=True)
    await _create_app(async_session, "salarie", is_workshop=False)
    async_session.add(AppDependency(source_slug="app-exemple-ws", target_slug="salarie"))
    await async_session.commit()

    pairs = await _graph_pairs(client, admin_user)
    assert ("app-exemple-ws", "salarie") not in pairs


@pytest.mark.asyncio
async def test_get_dependencies_hides_orphan_ws_rows(
    client: AsyncClient, admin_user, async_session
):
    """Fallback suffixe : une ligne -ws dont les slugs ne joignent aucune fiche est absente."""
    async_session.add(AppDependency(source_slug="app-ged-ws", target_slug="doc-ia"))
    await async_session.commit()

    pairs = await _graph_pairs(client, admin_user)
    assert ("app-ged-ws", "doc-ia") not in pairs


@pytest.mark.asyncio
async def test_get_dependencies_keeps_orphan_prod_rows(
    client: AsyncClient, admin_user, async_session
):
    """Left-join : une ligne orpheline sans fiche et sans suffixe -ws reste présente."""
    async_session.add(AppDependency(source_slug="app-renomme", target_slug="app-exemple"))
    await async_session.commit()

    pairs = await _graph_pairs(client, admin_user)
    assert ("app-renomme", "app-exemple") in pairs


@pytest.mark.asyncio
async def test_cascade_deletes_dependency_links(async_session):
    """delete_app_cascade purge les lignes AppDependency (source ET cible) et les compte."""
    from app.routes.apps import delete_app_cascade

    app = await _create_app(async_session, "mon-app", is_workshop=False)
    async_session.add_all([
        AppDependency(source_slug="mon-app", target_slug="app-exemple"),
        AppDependency(source_slug="autre-app", target_slug="mon-app"),
    ])
    await async_session.commit()

    # Recharger avec selectinload (service_accounts en lazy="raise")
    result = await async_session.execute(
        select(Application)
        .options(selectinload(Application.service_accounts))
        .where(Application.id == app.id)
    )
    app = result.scalar_one()

    details = await delete_app_cascade(async_session, app)
    await async_session.commit()

    assert details["deleted_dependency_links"] == 2
    remaining = (await async_session.execute(select(AppDependency))).scalars().all()
    assert remaining == []


@pytest.mark.asyncio
async def test_cascade_rowcount_sentinel_never_negative(monkeypatch):
    """Sentinel rowcount : un driver pathologique renvoyant -1 (« inconnu »)
    ne doit pas produire un compteur négatif dans le rapport de purge cascade
    (``max(rowcount, 0)``) — purge réelle testée par le nominal ci-dessus."""
    from types import SimpleNamespace

    from app.routes import apps as apps_routes

    async def _no_ports(db, slug):
        return 0

    monkeypatch.setattr(apps_routes, "release_ports_for_app", _no_ports)

    class _FakeResult:
        rowcount = -1  # sentinel driver : « nombre de lignes inconnu »

    class _FakeDb:
        async def execute(self, *_a, **_k):
            return _FakeResult()

        async def delete(self, *_a, **_k):
            return None

    app = SimpleNamespace(slug="app-sentinel", name="App Sentinel",
                          service_accounts=[])
    details = await apps_routes.delete_app_cascade(_FakeDb(), app)
    assert details["deleted_dependency_links"] == 0
