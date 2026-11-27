# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""
Tests attribution des catégories (Droit/Libre), applications concernées,
état d'usage et masquage des droits aux utilisateurs (plan 2026-11-27).
"""
import pytest
from sqlalchemy import select

from tests.test_api_tags import _make_admin_headers, _make_user_headers


class TestCategoryAssignment:

    async def _create(self, client, admin_user, **overrides):
        payload = {"slug": "role-exemple", "label": "Rôle Exemple", "source": "csv",
                   "values": ["consultation", "saisie", "validation"], "assignment": "admin"}
        payload.update(overrides)
        return await client.post("/api/tags/categories", json=payload, headers=_make_admin_headers(admin_user))

    @pytest.mark.asyncio
    async def test_create_droit_forces_multiple_and_no_primary(self, client, admin_user, test_app):
        response = await self._create(client, admin_user, is_multiple=False, primary_enabled=True,
                                      app_ids=[test_app.id])
        assert response.status_code == 201, response.text
        data = response.json()
        assert data["assignment"] == "admin" and data["is_multiple"] is True and data["primary_enabled"] is False
        assert data["apps"] == [{"id": test_app.id, "slug": "test-app", "name": "Test App"}]
        assert data["in_use"] == {"users": 0, "groups": 0}

    @pytest.mark.asyncio
    async def test_default_assignment_is_user(self, client, admin_user):
        response = await client.post("/api/tags/categories", json={
            "slug": "secteurs", "label": "Secteurs", "source": "csv", "values": ["Nord"]},
            headers=_make_admin_headers(admin_user))
        assert response.status_code == 201
        assert response.json()["assignment"] == "user"

    @pytest.mark.asyncio
    async def test_unknown_app_id_returns_400(self, client, admin_user):
        response = await self._create(client, admin_user, app_ids=[999999])
        assert response.status_code == 400
        assert "999999" in response.json()["detail"]

    @pytest.mark.asyncio
    async def test_list_categories_returns_apps_and_in_use(self, client, async_session, admin_user, test_user, test_app):
        await self._create(client, admin_user, app_ids=[test_app.id])
        await client.put(f"/api/tags/user/{test_user.username}", json={"tags": {"role-exemple": ["saisie"]}},
                         headers=_make_admin_headers(admin_user))
        response = await client.get("/api/tags/categories", headers=_make_admin_headers(admin_user))
        droit = next(c for c in response.json()["categories"] if c["slug"] == "role-exemple")
        assert droit["apps"] == [{"id": test_app.id, "slug": "test-app", "name": "Test App"}]
        assert droit["in_use"] == {"users": 1, "groups": 0}

    @pytest.mark.asyncio
    async def test_switch_to_droit_blocked_when_in_use(self, client, async_session, admin_user, test_user):
        from app.models import TagCategory, UserTag
        await client.post("/api/tags/categories", json={
            "slug": "libre", "label": "Libre", "source": "csv", "values": ["a"]}, headers=_make_admin_headers(admin_user))
        cat = (await async_session.execute(select(TagCategory).where(TagCategory.slug == "libre"))).scalar_one()
        async_session.add(UserTag(user_id=test_user.id, category_id=cat.id, value="a"))
        await async_session.commit()
        blocked = await client.patch("/api/tags/categories/libre", json={"assignment": "admin"},
                                     headers=_make_admin_headers(admin_user))
        assert blocked.status_code == 409 and "utilisé" in blocked.json()["detail"].lower()
        await client.put(f"/api/tags/user/{test_user.username}", json={"tags": {}}, headers=_make_admin_headers(admin_user))
        allowed = await client.patch("/api/tags/categories/libre", json={"assignment": "admin"},
                                     headers=_make_admin_headers(admin_user))
        assert allowed.status_code == 200, allowed.text
        assert allowed.json()["assignment"] == "admin" and allowed.json()["is_multiple"] is True

    @pytest.mark.asyncio
    async def test_assignment_change_is_audited(self, client, async_session, admin_user):
        from app.models import AuditLog
        await client.post("/api/tags/categories", json={
            "slug": "libre", "label": "Libre", "source": "csv", "values": ["a"]}, headers=_make_admin_headers(admin_user))
        await client.patch("/api/tags/categories/libre", json={"assignment": "admin"}, headers=_make_admin_headers(admin_user))
        rows = (await async_session.execute(select(AuditLog).where(AuditLog.action == "category_assignment"))).scalars().all()
        assert len(rows) == 1 and rows[0].target == "libre" and rows[0].user_id == admin_user.id

    @pytest.mark.asyncio
    async def test_apps_update_replaces_links_and_is_audited(self, client, async_session, admin_user, test_app, other_app):
        from app.models import AuditLog
        await self._create(client, admin_user, app_ids=[test_app.id])
        response = await client.patch("/api/tags/categories/role-exemple", json={"app_ids": [other_app.id]},
                                      headers=_make_admin_headers(admin_user))
        assert [a["slug"] for a in response.json()["apps"]] == ["other-app"]
        rows = (await async_session.execute(select(AuditLog).where(AuditLog.action == "category_apps"))).scalars().all()
        assert len(rows) == 2 and rows[-1].target == "role-exemple"      # création puis mise à jour

    @pytest.mark.asyncio
    async def test_reserved_slug_is_rejected(self, client, admin_user):
        response = await self._create(client, admin_user, slug="hub:groupes")
        assert response.status_code == 422
