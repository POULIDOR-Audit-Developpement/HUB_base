# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Chantier B Task 5 — API /api/routing/* (admin).

regenerate() est monkeypatché dans tous les tests (aucun reload Docker réel) ;
_resolve_local est monkeypatché pour le diagnostic de résolution.
"""

import pytest
from sqlalchemy import select

from app.models import AppSetting, Application, PortAllocation, RoutedService

BASE = "/api/routing"


@pytest.fixture
def resolver_up(monkeypatch):
    monkeypatch.setattr("app.routes.routing._resolver_status", lambda: True)
    monkeypatch.setattr(
        "app.routes.routing._resolve_local",
        lambda fqdn, server: "192.0.2.10",
    )


@pytest.fixture
def no_wildcard_cert(monkeypatch, tmp_path):
    """Isolation de l'état `certs/` du host dans la stack de test.

    La stack `pouly-test` monte `certs/` du checkout principal : elle peut donc
    contenir un VRAI wildcard déjà émis par le Hub de prod (ex.
    `*.hub.poulidor.priv` émis le 03/11/2026) — le GET /state, lecture seule,
    le reporte alors que le test suppose un environnement vierge
    (échec observé le 11/12/2026 : `wildcard is None` vs cert réel).
    `_server_paths` est redirigé vers un répertoire vide : la vraie logique
    `_wildcard_info` (fichier absent → None) reste entièrement exercée.
    """
    import pki

    def _isolated_paths(name: str = "hub", certs_root=None):
        d = tmp_path / "server" / name
        return d / "server.crt", d / "server.key"

    monkeypatch.setattr(pki, "_server_paths", _isolated_paths)


def _auth(admin_token):
    return {"Authorization": f"Bearer {admin_token}"}


async def _seed_zone(db, zone="hub.example.lan"):
    db.add(AppSetting(key="hub_dns_zone", value=zone))
    await db.commit()


async def _seed_app(db, slug="mon-app", dns_name=None, active=True):
    app = Application(name=slug, slug=slug, api_url="http://192.0.2.10:9001",
                      frontend_url="http://192.0.2.10:4201",
                      dns_name=dns_name or slug, is_active=active)
    db.add(app)
    await db.flush()
    db.add(PortAllocation(app_slug=slug, host="192.0.2.10", api_port=9001,
                          frontend_port=4201, frontend_https_port=4202))
    await db.commit()
    return app


# ------------------------------------------------------------------ auth


@pytest.mark.asyncio
async def test_state_requires_admin(client):
    resp = await client.get(f"{BASE}/state")
    assert resp.status_code in (401, 403)


# ------------------------------------------------------------------ state


@pytest.mark.asyncio
async def test_state_zone_not_configured(client, admin_token, async_session, resolver_up):
    resp = await client.get(f"{BASE}/state", headers=_auth(admin_token))
    assert resp.status_code == 200
    data = resp.json()
    assert data["configured"] is False
    assert data["zone"] == ""


@pytest.mark.asyncio
async def test_state_shows_app_with_fallback(client, admin_token, async_session,
                                             resolver_up, no_wildcard_cert, no_publish):
    await _seed_zone(async_session)
    await _seed_app(async_session)
    resp = await client.get(f"{BASE}/state", headers=_auth(admin_token))
    assert resp.status_code == 200
    data = resp.json()
    assert data["configured"] is True
    assert data["resolver"]["active"] is True
    assert data["resolver"]["count"] == 1
    entry = next(a for a in data["apps"] if a["slug"] == "mon-app")
    assert entry["fqdn"] == "mon-app.hub.example.lan"
    assert entry["published"] is True
    assert entry["fallback"] == {"api": 9001, "front": 4201, "https": 4202}
    assert data["wildcard"] is None  # pas de cert émis en GET (état lecture seule)


# ------------------------------------------------------------------ zone


@pytest.mark.asyncio
async def test_put_zone_configures(client, admin_token, async_session, no_publish):
    resp = await client.put(f"{BASE}/zone", json={"zone": "hub.example.lan"},
                            headers=_auth(admin_token))
    assert resp.status_code == 200
    row = await async_session.get(AppSetting, "hub_dns_zone")
    assert row.value == "hub.example.lan"
    assert no_publish["n"] == 1


@pytest.mark.asyncio
async def test_put_zone_invalid_returns_422(client, admin_token, no_publish):
    resp = await client.put(f"{BASE}/zone", json={"zone": "priv"},
                            headers=_auth(admin_token))
    assert resp.status_code == 422
    assert no_publish["n"] == 0


# ------------------------------------------------------------------ dns_name


@pytest.mark.asyncio
async def test_put_app_dns_name(client, admin_token, async_session, no_publish):
    await _seed_zone(async_session)
    app = await _seed_app(async_session)
    resp = await client.put(f"{BASE}/apps/mon-app", json={"dns_name": "rh"},
                            headers=_auth(admin_token))
    assert resp.status_code == 200
    await async_session.refresh(app)
    assert app.dns_name == "rh"
    assert no_publish["n"] == 1


@pytest.mark.asyncio
async def test_put_app_dns_name_collision_with_service_returns_422(
        client, admin_token, async_session, no_publish):
    await _seed_zone(async_session)
    await _seed_app(async_session)
    async_session.add(RoutedService(name="Pris", dns_name="rh.hub.example.lan",
                                    target_url="http://x:80"))
    await async_session.commit()
    resp = await client.put(f"{BASE}/apps/mon-app", json={"dns_name": "rh"},
                            headers=_auth(admin_token))
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_put_app_dns_name_reserved_returns_422(client, admin_token,
                                                     async_session, no_publish):
    await _seed_zone(async_session)
    await _seed_app(async_session)
    resp = await client.put(f"{BASE}/apps/mon-app", json={"dns_name": "hub"},
                            headers=_auth(admin_token))
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_put_app_unknown_returns_404(client, admin_token, no_publish):
    resp = await client.put(f"{BASE}/apps/ghost", json={"dns_name": "ghost"},
                            headers=_auth(admin_token))
    assert resp.status_code == 404


# ------------------------------------------------------------------ services


@pytest.mark.asyncio
async def test_services_crud(client, admin_token, async_session, no_publish):
    await _seed_zone(async_session)
    headers = _auth(admin_token)
    resp = await client.post(f"{BASE}/services", json={
        "name": "PhiliaNG", "dns_name": "proxy.example.lan",
        "target_url": "https://host.docker.internal:4443"}, headers=headers)
    assert resp.status_code in (200, 201)
    svc = (await async_session.execute(select(RoutedService))).scalars().one()
    assert svc.dns_name == "proxy.example.lan"
    assert no_publish["n"] == 1

    resp = await client.put(f"{BASE}/services/{svc.id}", json={
        "name": "PhiliaNG", "dns_name": "proxy.example.lan",
        "target_url": "https://host:4443", "is_enabled": False}, headers=headers)
    assert resp.status_code == 200
    await async_session.refresh(svc)
    assert svc.is_enabled is False

    resp = await client.delete(f"{BASE}/services/{svc.id}", headers=headers)
    assert resp.status_code == 200
    assert (await async_session.execute(select(RoutedService))).scalars().all() == []


@pytest.mark.asyncio
async def test_service_duplicate_dns_name_returns_422(client, admin_token,
                                                      async_session, no_publish):
    async_session.add(RoutedService(name="A", dns_name="x.hub.example.lan",
                                    target_url="http://a:80"))
    await async_session.commit()
    resp = await client.post(f"{BASE}/services", json={
        "name": "B", "dns_name": "x.hub.example.lan", "target_url": "http://b:80"},
        headers=_auth(admin_token))
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_create_app_without_ports_allocates_and_publishes(
        client, admin_token, async_session, resolver_up, no_publish):
    """Chantier B : création « slug seul » — ports alloués automatiquement."""
    await _seed_zone(async_session)
    resp = await client.post("/api/apps/", json={
        "name": "Nouvelle App", "slug": "nouvelle-app",
    }, headers=_auth(admin_token))
    assert resp.status_code == 201, resp.text
    data = resp.json()["application"]  # réponse enveloppée {application: {...}}
    assert data["dns_name"] == "nouvelle-app"
    app = (await async_session.execute(
        select(Application).where(Application.slug == "nouvelle-app")
    )).scalars().one()
    assert app.dns_name == "nouvelle-app"
    assert ":None" not in (app.api_url or "")
    # publication déclenchée après création
    assert no_publish["n"] >= 1


# ------------------------------------------------------------------ resolve


@pytest.mark.asyncio
async def test_test_resolve(client, admin_token, async_session, resolver_up):
    await _seed_zone(async_session)
    resp = await client.get(f"{BASE}/test-resolve/mon-app", headers=_auth(admin_token))
    assert resp.status_code == 200
    data = resp.json()
    assert data["fqdn"] == "mon-app.hub.example.lan"
    assert data["resolved"] is True
    assert data["ip"] == "192.0.2.10"


@pytest.mark.asyncio
async def test_create_app_slug_colliding_with_service_dns_name_returns_400(
        client, admin_token, async_session, no_publish):
    """Review I3 : un slug qui collisionne un RoutedService/dns_name existant
    donne un 400 clair (pas un 500 par violation d'index unique)."""
    await _seed_zone(async_session)
    async_session.add(RoutedService(name="Pris", dns_name="conflit.hub.example.lan",
                                    target_url="http://x:80"))
    await async_session.commit()
    resp = await client.post("/api/apps/", json={
        "name": "Conflit", "slug": "conflit",
    }, headers=_auth(admin_token))
    assert resp.status_code == 400
    assert "conflit" in resp.json()["detail"].lower()

