# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""
Fiche utilisateur (GET/PUT /api/tags/user/{username}) : accès durci, groupes,
droits directs et effectifs (plan 2026-11-27, tâche 6).
"""
import pytest
from sqlalchemy import select
from app.models import AuditLog
from tests.test_api_tags import _make_admin_headers, _make_user_headers, _make_sa_headers
from tests.rights_helpers import seed_droit_and_group


async def _second_user(async_session):
    from app.auth import get_password_hash
    from app.models import User
    other = User(username="other", email="other@example.com", hashed_password=get_password_hash("otherpass123"),
                 prenom="Anne", nom="Onyme")
    async_session.add(other)
    await async_session.commit()
    await async_session.refresh(other)
    return other


class TestUserTagsEndpoint:

    @pytest.mark.asyncio
    async def test_admin_get_returns_groups_inherited_effective(self, client, async_session, admin_user, test_user):
        droit, _ = await seed_droit_and_group(async_session, test_user, values=("saisie", "validation"))
        await client.put(f"/api/tags/user/{test_user.username}",
                         json={"tags": {"role-exemple": ["consultation"]}},
                         headers=_make_admin_headers(admin_user))
        data = (await client.get(f"/api/tags/user/{test_user.username}", headers=_make_admin_headers(admin_user))).json()
        assert data["tags"] == {"role-exemple": ["consultation"]}
        assert data["groups"] == ["comptables"]
        assert data["inherited"] == {"role-exemple": ["saisie", "validation"]}
        assert data["effective"] == {"role-exemple": ["consultation", "saisie", "validation"],
                                     "hub:groupes": ["comptables"]}

    @pytest.mark.asyncio
    async def test_service_account_get_returns_effective(self, client, async_session, test_user, service_account):
        await seed_droit_and_group(async_session, test_user)
        data = (await client.get(f"/api/tags/user/{test_user.username}", headers=_make_sa_headers(service_account))).json()
        assert data["effective"]["hub:groupes"] == ["comptables"]

    @pytest.mark.asyncio
    async def test_user_cannot_read_someone_else(self, client, async_session, test_user):
        await _second_user(async_session)
        response = await client.get("/api/tags/user/other", headers=_make_user_headers(test_user))
        assert response.status_code == 403

    @pytest.mark.asyncio
    async def test_user_reads_self_without_droits(self, client, async_session, admin_user, test_user):
        await seed_droit_and_group(async_session, test_user)
        await client.put(f"/api/tags/user/{test_user.username}",
                         json={"tags": {"role-exemple": ["consultation"]}}, headers=_make_admin_headers(admin_user))
        data = (await client.get(f"/api/tags/user/{test_user.username}", headers=_make_user_headers(test_user))).json()
        assert data["tags"] == {} and data["groups"] == [] and data["inherited"] == {} and data["effective"] == {}

    @pytest.mark.asyncio
    async def test_put_with_groups_sets_membership(self, client, async_session, admin_user, test_user):
        await seed_droit_and_group(async_session, test_user)        # met test_user dans « comptables »
        await client.put(f"/api/tags/user/{test_user.username}", json={"tags": {}, "groups": []},
                         headers=_make_admin_headers(admin_user))
        assert (await client.get(f"/api/tags/user/{test_user.username}", headers=_make_admin_headers(admin_user))).json()["groups"] == []
        await client.put(f"/api/tags/user/{test_user.username}", json={"tags": {}, "groups": ["comptables"]},
                         headers=_make_admin_headers(admin_user))
        assert (await client.get(f"/api/tags/user/{test_user.username}", headers=_make_admin_headers(admin_user))).json()["groups"] == ["comptables"]

    @pytest.mark.asyncio
    async def test_put_with_unknown_group_returns_400(self, client, admin_user, test_user):
        response = await client.put(f"/api/tags/user/{test_user.username}", json={"tags": {}, "groups": ["nope"]},
                                    headers=_make_admin_headers(admin_user))
        assert response.status_code == 400 and "nope" in response.json()["detail"]

    @pytest.mark.asyncio
    async def test_put_direct_droit_is_audited(self, client, async_session, admin_user, test_user):
        from app.models import TagCategory
        await seed_droit_and_group(async_session, test_user)
        async_session.add(TagCategory(slug="ged", label="GED", source="csv", is_multiple=True,
                                      values=["depot"], assignment="admin"))
        await async_session.commit()
        await client.put(f"/api/tags/user/{test_user.username}", json={"tags": {"ged": ["depot"]}},
                         headers=_make_admin_headers(admin_user))
        rows = (await async_session.execute(select(AuditLog).where(AuditLog.action == "user_rights"))).scalars().all()
        assert len(rows) == 1 and rows[0].target == str(test_user.id) and "ged" in rows[0].details

    @pytest.mark.asyncio
    async def test_put_libre_change_is_audited_as_user_tags(self, client, async_session, admin_user, test_user):
        await client.post("/api/tags/categories", json={
            "slug": "secteurs", "label": "Secteurs", "source": "csv", "values": ["Nord"]}, headers=_make_admin_headers(admin_user))
        await client.put(f"/api/tags/user/{test_user.username}", json={"tags": {"secteurs": ["Nord"]}},
                         headers=_make_admin_headers(admin_user))
        rows = (await async_session.execute(select(AuditLog).where(AuditLog.action == "user_tags"))).scalars().all()
        assert len(rows) == 1

    @pytest.mark.asyncio
    async def test_list_users_returns_full_name_and_groups(self, client, async_session, admin_user, test_user):
        other = await _second_user(async_session)
        await seed_droit_and_group(async_session, other, group_slug="valideurs")
        items = {u["username"]: u for u in (await client.get("/api/tags/users", headers=_make_admin_headers(admin_user))).json()}
        assert items["other"]["full_name"] == "Anne Onyme" and items["other"]["groups"] == ["valideurs"]
        assert items["testuser"]["full_name"] is None and items["testuser"]["groups"] == []
