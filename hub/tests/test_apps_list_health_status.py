# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""
GET /api/apps/ doit exposer health_status ('healthy'|'unhealthy'|'stopped',
null si inconnu) depuis le cache du health checker — sans aucun ping ni appel
Docker (dict lookup pur, réponse instantanée). Le portail « Mes Applications »
grise les apps offline/down sur ce champ.

Contrat 2026-11-30 (fix portail grisage apps offline, commit 7e340df avait
retiré l'état runtime de la réponse) : champ présent dans AppResponse ET
AppResponseWithMyRole, hydraté dans les branches admin ET utilisateur non-admin.
"""
import pytest
from httpx import AsyncClient

from app.auth import create_access_token
from app.models import User, Application
from app import health_checker
from tests.conftest import get_auth_header


def _seed_health_cache(entries: dict):
    """Remplace le cache module-level du health checker (restauré par monkeypatch)."""
    return {slug: {"status": status} for slug, status in entries.items()}


class TestListAppsHealthStatus:
    """Hydratation de health_status dans GET /api/apps/ (cache seedé directement)."""

    @pytest.mark.asyncio
    async def test_admin_stopped_and_unknown(self, client: AsyncClient, admin_user: User, test_app: Application, other_app: Application, monkeypatch):
        """Admin : slug dans le cache 'stopped' → 'stopped' ; slug absent → null."""
        monkeypatch.setattr(
            health_checker, "_app_health_cache",
            _seed_health_cache({test_app.slug: "stopped"})
        )
        token, _, _ = create_access_token(username=admin_user.username, apps={})

        response = await client.get("/api/apps/", headers=get_auth_header(token))

        assert response.status_code == 200
        by_slug = {a["slug"]: a for a in response.json()}
        assert by_slug[test_app.slug]["health_status"] == "stopped"
        assert by_slug[other_app.slug]["health_status"] is None

    @pytest.mark.asyncio
    async def test_user_stopped_and_unknown(self, client: AsyncClient, user_with_app_access, other_app: Application, monkeypatch):
        """Non-admin : même hydratation sur sa liste (branche utilisateur)."""
        user, app = user_with_app_access
        monkeypatch.setattr(
            health_checker, "_app_health_cache",
            _seed_health_cache({app.slug: "unhealthy"})
        )
        token, _, _ = create_access_token(username=user.username, apps={app.slug: "user"})

        response = await client.get("/api/apps/", headers=get_auth_header(token))

        assert response.status_code == 200
        by_slug = {a["slug"]: a for a in response.json()}
        assert by_slug[app.slug]["health_status"] == "unhealthy"

    @pytest.mark.asyncio
    async def test_admin_healthy_value(self, client: AsyncClient, admin_user: User, test_app: Application, monkeypatch):
        """Valeur 'healthy' transmise telle quelle depuis le cache."""
        monkeypatch.setattr(
            health_checker, "_app_health_cache",
            _seed_health_cache({test_app.slug: "healthy"})
        )
        token, _, _ = create_access_token(username=admin_user.username, apps={})

        response = await client.get("/api/apps/", headers=get_auth_header(token))

        assert response.status_code == 200
        by_slug = {a["slug"]: a for a in response.json()}
        assert by_slug[test_app.slug]["health_status"] == "healthy"

    @pytest.mark.asyncio
    async def test_empty_cache_all_null(self, client: AsyncClient, admin_user: User, test_app: Application, monkeypatch):
        """Cache vide (démarrage à froid) : health_status null partout, jamais d'erreur."""
        monkeypatch.setattr(health_checker, "_app_health_cache", {})
        token, _, _ = create_access_token(username=admin_user.username, apps={})

        response = await client.get("/api/apps/", headers=get_auth_header(token))

        assert response.status_code == 200
        assert all(a["health_status"] is None for a in response.json())
