# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Tests du cache TTL 15 min par app sur update-check (apps_health).

Même moulinette que test_api_apps_health.py (fixtures respx, patron
_use_engine) : le passthrough moteur est mocké HTTP, le cache Hub est
réinséré neuf par test (horloge manœuvrable pour l'expiration).
Contrats épinglés :

- hit : le 2ᵉ appel rapproché ne paie qu'UNE réponse moteur, header
  ``X-Updates-Cache: miss`` puis ``hit``, corps identique ;
- ``?refresh=1`` : bypass local (purge + refetch, header ``refresh``) —
  les params moteur restent ``{"slug": …}``, JAMAIS de refresh vers le
  démon ;
- expiration (TTL 900 s, clock injecté) → refetch ;
- erreur moteur : état inconnu (200, update_available None — ruling 1)
  verbalisé en direct, RIEN en cache, refetch au suivant ;
- app non éligible moteur : réponse locale actuelle, jamais de header,
  jamais de cache ;
- deux slugs : entrées indépendantes ;
- fiche recréée (même slug) : le verdict du prédécesseur est caduc →
  refetch.
"""

import time
from unittest.mock import AsyncMock, patch

import httpx
import pytest
import respx

from app.config import get_settings
from app.models import Application
from app.routes import apps_health
from app.update_cache import TTLCache
from tests.conftest import get_auth_header

ENGINE_HOST = "http://test-engine:8778"
ENGINE_TOKEN = "token-secret-123"


def _use_engine(monkeypatch, tmp_path):
    """Pointe settings vers un moteur fictif + un fichier token (patron
    test_api_apps_health._use_engine)."""
    token_file = tmp_path / "atelier_token"
    token_file.write_text(f"{ENGINE_TOKEN}\n")
    monkeypatch.setattr(get_settings(), "update_service_url", ENGINE_HOST)
    monkeypatch.setattr(get_settings(), "atelier_service_token_file",
                        str(token_file))


def _engine_entry(**overrides):
    """Corps 200 du démon (shape _component_status + slug/checked_at —
    route GET /update/app-status du démon hubctl)."""
    entry = {
        "slug": "gh-app", "name": "test-repo", "path": "APPS/test-repo",
        "version": "1.2.0", "version_target": "1.4.0",
        "branch": "main", "commits_behind": 3, "dirty": False,
        "drifted": [], "deployment": False,
        "update_available": True, "error": None,
        "checked_at": "2026-12-10T09:00:00+00:00",
    }
    entry.update(overrides)
    return entry


async def _create_managed_app(session, slug="gh-app", **overrides):
    """Fiche app ÉLIGIBLE moteur (git_repo_url, ni atelier, ni
    unmanaged, ni distante) — le passthrough décodé part d'ici."""
    values = dict(
        name="GitHub App", slug=slug,
        api_url="http://localhost:9999",
        git_repo_url="https://github.com/test-org/test-repo.git",
        is_active=True, requires_auth=True,
        is_unmanaged=False,
    )
    values.update(overrides)
    app = Application(**values)
    session.add(app)
    await session.commit()
    return app


@pytest.fixture
def _fresh_checks_cache(monkeypatch):
    """Cache checks NEUF par test (reset entre tests) + horloge
    manœuvrable. L'horloge factice démarre au monotonic réel et ne
    bouge que si le test avance ``fake["now"]`` ; monkeypatch réinsère
    un TTLCache(900) vierge pour le test puis restaure l'original
    (jamais écrit) — aucune fuite de clé vers les autres fichiers."""
    fake = {"now": time.monotonic()}
    monkeypatch.setattr("app.routes.apps_health._CHECKS_CACHE",
                        TTLCache(900, clock=lambda: fake["now"]))
    return fake


async def test_check_update_hit_second_call(client, admin_token,
                                            async_session, monkeypatch,
                                            tmp_path, _fresh_checks_cache):
    """Cache Hub 900 s : deux update-check rapprochés → UNE SEULE
    réponse moteur ; la 1ʳᵉ porte X-Updates-Cache: miss, la 2ᵉ hit avec
    un corps identique (le header est le seul ajout au passthrough)."""
    await _create_managed_app(async_session)
    _use_engine(monkeypatch, tmp_path)

    with respx.mock(assert_all_called=False) as mock:
        route = mock.get(f"{ENGINE_HOST}/update/app-status",
                         params={"slug": "gh-app"}).respond(
            200, json=_engine_entry())
        r1 = await client.get("/api/apps/gh-app/update-check",
                              headers=get_auth_header(admin_token))
        r2 = await client.get("/api/apps/gh-app/update-check",
                              headers=get_auth_header(admin_token))
    assert r1.status_code == 200 and r2.status_code == 200
    assert r1.headers["X-Updates-Cache"] == "miss"
    assert r2.headers["X-Updates-Cache"] == "hit"
    assert r1.json() == r2.json()
    assert r2.json()["source"] == "engine"  # corps passthrough inchangé
    assert route.call_count == 1  # le moteur n'a été payé qu'une fois


async def test_check_update_refresh_bypasses_cache(client, admin_token,
                                                   async_session,
                                                   monkeypatch, tmp_path,
                                                   _fresh_checks_cache):
    """?refresh=1 : bypass du cache Hub (purge + refetch à CHAQUE
    appel, header refresh) — le param est consommé par le Hub, les
    params moteur restent ``{"slug": …}`` (JAMAIS de refresh vers le
    démon)."""
    await _create_managed_app(async_session)
    _use_engine(monkeypatch, tmp_path)

    with respx.mock(assert_all_called=False) as mock:
        route = mock.get(f"{ENGINE_HOST}/update/app-status",
                         params={"slug": "gh-app"}).respond(
            200, json=_engine_entry())
        r1 = await client.get("/api/apps/gh-app/update-check?refresh=1",
                              headers=get_auth_header(admin_token))
        r2 = await client.get("/api/apps/gh-app/update-check?refresh=1",
                              headers=get_auth_header(admin_token))
    assert r1.status_code == 200 and r2.status_code == 200
    assert r1.headers["X-Updates-Cache"] == "refresh"
    assert r2.headers["X-Updates-Cache"] == "refresh"
    assert route.call_count == 2  # bypass : deux fetch réels
    # Le refresh n'arrive JAMAIS au démon : params moteur inchangés.
    assert dict(route.calls.last.request.url.params) == {"slug": "gh-app"}


async def test_check_update_cache_expires(client, admin_token,
                                          async_session, monkeypatch,
                                          tmp_path, _fresh_checks_cache):
    """Après TTL 900 s (horloge du cache avancée de 901 s), un appel
    sans refresh refetch le moteur : header miss, jamais de hit
    périmé."""
    await _create_managed_app(async_session)
    _use_engine(monkeypatch, tmp_path)

    with respx.mock(assert_all_called=False) as mock:
        route = mock.get(f"{ENGINE_HOST}/update/app-status",
                         params={"slug": "gh-app"}).respond(
            200, json=_engine_entry())
        r1 = await client.get("/api/apps/gh-app/update-check",
                              headers=get_auth_header(admin_token))
        _fresh_checks_cache["now"] += 901  # > TTL 900 : expiré
        r2 = await client.get("/api/apps/gh-app/update-check",
                              headers=get_auth_header(admin_token))
    assert r1.headers["X-Updates-Cache"] == "miss"
    assert r2.headers["X-Updates-Cache"] == "miss"
    assert route.call_count == 2


async def test_check_update_error_not_cached(client, admin_token,
                                             async_session, monkeypatch,
                                             tmp_path,
                                             _fresh_checks_cache):
    """Moteur injoignable : état INCONNU (200, update_available None —
    ruling 1) verbalisé en direct, RIEN en cache ; moteur de retour,
    l'appel suivant refetch (miss, JAMAIS de hit après une erreur)."""
    await _create_managed_app(async_session)
    _use_engine(monkeypatch, tmp_path)

    probe_mock = AsyncMock(return_value="1.2.0")
    fetch_mock = AsyncMock()
    with respx.mock(assert_all_called=False) as mock:
        route = mock.get(f"{ENGINE_HOST}/update/app-status",
                         params={"slug": "gh-app"}).mock(
            side_effect=httpx.ConnectError("connexion refusée"))
        with patch.object(apps_health, "fetch_github_json", fetch_mock), \
             patch.object(apps_health, "_quick_probe_version", probe_mock):
            r1 = await client.get("/api/apps/gh-app/update-check",
                                  headers=get_auth_header(admin_token))
        route.respond(200, json=_engine_entry())  # le moteur revient
        with patch.object(apps_health, "fetch_github_json", fetch_mock), \
             patch.object(apps_health, "_quick_probe_version", probe_mock):
            r2 = await client.get("/api/apps/gh-app/update-check",
                                  headers=get_auth_header(admin_token))
    assert r1.status_code == 200  # état inconnu assumé, pas de 503 levé
    assert r1.json()["update_available"] is None
    assert r1.json()["source"] is None
    fetch_mock.assert_not_awaited()  # ruling 1 : jamais de retombée tags
    assert r2.status_code == 200
    assert r2.headers["X-Updates-Cache"] == "miss"
    # 2 échanges moteur : la tentative en erreur PUIS le refetch — si
    # l'erreur avait été mise en cache, le 2ᵉ appel n'en paierait aucun.
    assert route.call_count == 2


async def test_check_update_not_eligible_never_cached(client, admin_token,
                                                      async_session,
                                                      monkeypatch, tmp_path,
                                                      _fresh_checks_cache):
    """App non éligible moteur (is_remote=true) : flux GitHub actuel
    INCHANGÉ — pas de header X-Updates-Cache, pas d'entrée en cache (le
    2ᵉ appel ré-exécute le fetch GitHub, pas d'appel moteur)."""
    await _create_managed_app(async_session, is_remote=True)
    _use_engine(monkeypatch, tmp_path)

    mock_tags = [{"name": "v1.4.0"}, {"name": "v1.2.0"}]

    async def fake_fetch(url, db=None):
        if url.endswith("/releases/latest"):
            return None, 404
        if "/tags?" in url:
            return mock_tags, 200
        return None, 0

    fetch_mock = AsyncMock(side_effect=fake_fetch)
    with respx.mock(assert_all_called=False) as mock:
        engine_route = mock.get(f"{ENGINE_HOST}/update/app-status").respond(
            200)
        with patch.object(apps_health, "fetch_github_json", fetch_mock), \
             patch.object(apps_health, "_quick_probe_version",
                          AsyncMock(return_value="1.2.0")):
            r1 = await client.get("/api/apps/gh-app/update-check",
                                  headers=get_auth_header(admin_token))
            r2 = await client.get("/api/apps/gh-app/update-check",
                                  headers=get_auth_header(admin_token))
    assert r1.status_code == 200 and r2.status_code == 200
    assert "X-Updates-Cache" not in r1.headers  # hors cache, hors header
    assert "X-Updates-Cache" not in r2.headers
    assert r1.json()["source"] == "tag"  # flux GitHub inchangé
    # 2 appels GitHub par check (releases/latest + tags) × 2 checks :
    # le 2ᵉ check ré-exécute tout le flux — rien n'a été mis en cache.
    assert fetch_mock.await_count == 4
    assert engine_route.call_count == 0  # jamais le moteur


async def test_check_update_two_slugs_independent(client, admin_token,
                                                  async_session,
                                                  monkeypatch, tmp_path,
                                                  _fresh_checks_cache):
    """Deux slugs éligibles → deux entrées indépendantes : le hit sur
    slug-a ne masque pas slug-b (chaque clé paie son propre fetch)."""
    await _create_managed_app(async_session, slug="slug-a")
    await _create_managed_app(async_session, slug="slug-b")
    _use_engine(monkeypatch, tmp_path)

    with respx.mock(assert_all_called=False) as mock:
        route_a = mock.get(f"{ENGINE_HOST}/update/app-status",
                           params={"slug": "slug-a"}).respond(
            200, json=_engine_entry(slug="slug-a"))
        route_b = mock.get(f"{ENGINE_HOST}/update/app-status",
                           params={"slug": "slug-b"}).respond(
            200, json=_engine_entry(slug="slug-b"))
        ra1 = await client.get("/api/apps/slug-a/update-check",
                               headers=get_auth_header(admin_token))
        rb1 = await client.get("/api/apps/slug-b/update-check",
                               headers=get_auth_header(admin_token))
        ra2 = await client.get("/api/apps/slug-a/update-check",
                               headers=get_auth_header(admin_token))
        rb2 = await client.get("/api/apps/slug-b/update-check",
                               headers=get_auth_header(admin_token))
    assert ra1.headers["X-Updates-Cache"] == "miss"
    assert rb1.headers["X-Updates-Cache"] == "miss"
    assert ra2.headers["X-Updates-Cache"] == "hit"
    assert rb2.headers["X-Updates-Cache"] == "hit"
    assert route_a.call_count == 1  # slug-a : un seul fetch
    assert route_b.call_count == 1  # slug-b : son propre fetch, pas un hit de a


async def test_check_cache_invalidated_when_fiche_recreated(
        client, admin_token, async_session, monkeypatch, tmp_path,
        _fresh_checks_cache):
    """Fiche recréée sur le même slug (réinstallation, réadoption, slug
    recyclé) : le verdict en cache du prédécesseur est caduque —
    l'appel suivant refetch le moteur au lieu de servir le hit."""
    app_row = await _create_managed_app(async_session)
    _use_engine(monkeypatch, tmp_path)

    with respx.mock(assert_all_called=False) as mock:
        route = mock.get(f"{ENGINE_HOST}/update/app-status",
                         params={"slug": "gh-app"}).respond(
            200, json=_engine_entry())
        r1 = await client.get("/api/apps/gh-app/update-check",
                              headers=get_auth_header(admin_token))
        # Recréation de la fiche (même slug, nouvelle ligne) :
        await async_session.delete(app_row)
        await async_session.commit()
        await _create_managed_app(async_session)
        r2 = await client.get("/api/apps/gh-app/update-check",
                              headers=get_auth_header(admin_token))
    assert r1.headers["X-Updates-Cache"] == "miss"
    assert r2.headers["X-Updates-Cache"] == "miss"  # PAS de hit hérité
    assert route.call_count == 2  # refetch réel après recréation
