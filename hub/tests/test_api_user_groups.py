# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""
Tests du router /api/user-groups (plan 2026-11-27, tâche 7).
"""
import pytest
from sqlalchemy import select
from app.models import AuditLog, TagCategory, UserGroup, UserGroupMember
from tests.test_api_tags import _make_admin_headers, _make_user_headers


async def _droit(client, admin_user, slug="role-exemple", values=("consultation", "saisie", "validation"), **extra):
    payload = {"slug": slug, "label": slug, "source": "csv", "values": list(values), "assignment": "admin"}
    payload.update(extra)
    response = await client.post("/api/tags/categories", json=payload, headers=_make_admin_headers(admin_user))
    assert response.status_code == 201, response.text


class TestUserGroups:

    @pytest.mark.asyncio
    async def test_create_and_list(self, client, admin_user, test_app):
        await _droit(client, admin_user)
        await client.patch("/api/tags/categories/role-exemple", json={"app_ids": [test_app.id]},
                           headers=_make_admin_headers(admin_user))
        response = await client.post("/api/user-groups", json={
            "name": "Comptables", "slug": "comptables",
            "rights": {"role-exemple": ["saisie", "validation"]}}, headers=_make_admin_headers(admin_user))
        assert response.status_code == 201, response.text
        data = response.json()
        for key in ("id", "created_at", "updated_at"):
            assert data.pop(key) is not None
        assert data == {
            "slug": "comptables", "name": "Comptables", "description": None,
            "member_count": 0, "rights": {"role-exemple": ["saisie", "validation"]},
            "apps": [{"id": test_app.id, "slug": "test-app", "name": "Test App"}]}
        listed = (await client.get("/api/user-groups", headers=_make_admin_headers(admin_user))).json()
        assert [g["slug"] for g in listed] == ["comptables"]

    @pytest.mark.asyncio
    async def test_duplicate_name_or_slug_returns_409(self, client, admin_user):
        body = {"name": "Comptables", "slug": "comptables"}
        headers = _make_admin_headers(admin_user)
        await client.post("/api/user-groups", json=body, headers=headers)
        assert (await client.post("/api/user-groups", json=body, headers=headers)).status_code == 409
        assert (await client.post("/api/user-groups", json={"name": "Comptables", "slug": "autre"}, headers=headers)).status_code == 409

    @pytest.mark.asyncio
    async def test_rights_validation(self, client, admin_user):
        headers = _make_admin_headers(admin_user)
        await _droit(client, admin_user)
        await client.post("/api/tags/categories", json={
            "slug": "libre", "label": "Libre", "source": "csv", "values": ["a"]}, headers=headers)
        body = {"name": "G", "slug": "g", "rights": {"libre": ["a"]}}
        assert (await client.post("/api/user-groups", json=body, headers=headers)).status_code == 400
        body["rights"] = {"inconnu": ["a"]}
        assert (await client.post("/api/user-groups", json=body, headers=headers)).status_code == 400
        body["rights"] = {"role-exemple": ["chef"]}
        response = await client.post("/api/user-groups", json=body, headers=headers)
        assert response.status_code == 400 and "chef" in response.json()["detail"]

    @pytest.mark.asyncio
    async def test_obsolete_stored_value_tolerated_and_new_unknown_rejected(self, client, async_session, admin_user):
        headers = _make_admin_headers(admin_user)
        await _droit(client, admin_user)
        await client.post("/api/user-groups", json={
            "name": "G", "slug": "g", "rights": {"role-exemple": ["validation"]}}, headers=headers)
        droit = (await async_session.execute(select(TagCategory).where(TagCategory.slug == "role-exemple"))).scalar_one()
        droit.values = ["consultation"]                    # « validation » disparaît du droit
        await async_session.commit()
        renamed = await client.patch("/api/user-groups/g", json={"name": "Groupe"}, headers=headers)
        assert renamed.status_code == 200 and renamed.json()["rights"] == {"role-exemple": ["validation"]}
        refused = await client.patch("/api/user-groups/g", json={"rights": {"role-exemple": ["validation", "chef"]}},
                                     headers=headers)
        assert refused.status_code == 400 and "chef" in refused.json()["detail"]

    @pytest.mark.asyncio
    async def test_inactive_droit_only_if_already_used(self, client, admin_user):
        headers = _make_admin_headers(admin_user)
        await _droit(client, admin_user, slug="off", values=("x",))
        await client.patch("/api/tags/categories/off", json={"is_active": False}, headers=headers)
        assert (await client.post("/api/user-groups", json={
            "name": "G", "slug": "g", "rights": {"off": ["x"]}}, headers=headers)).status_code == 400
        # Droit désactivé alors qu'un groupe l'utilise déjà : accepté au renvoi
        await _droit(client, admin_user, slug="on", values=("y",))
        await client.post("/api/user-groups", json={"name": "H", "slug": "h", "rights": {"on": ["y"]}}, headers=headers)
        await client.patch("/api/tags/categories/on", json={"is_active": False}, headers=headers)
        renamed = await client.patch("/api/user-groups/h", json={"name": "Groupe H", "rights": {"on": ["y"]}},
                                     headers=headers)
        assert renamed.status_code == 200 and renamed.json()["rights"] == {"on": ["y"]}

    @pytest.mark.asyncio
    async def test_patch_replaces_rights_completely(self, client, async_session, admin_user):
        headers = _make_admin_headers(admin_user)
        await _droit(client, admin_user)
        await client.post("/api/user-groups", json={
            "name": "G", "slug": "g", "rights": {"role-exemple": ["saisie", "validation"]}}, headers=headers)
        renamed = await client.patch("/api/user-groups/g", json={"name": "Renommé"}, headers=headers)
        assert renamed.json()["rights"] == {"role-exemple": ["saisie", "validation"]}
        reduced = await client.patch("/api/user-groups/g", json={"rights": {"role-exemple": ["saisie"]}}, headers=headers)
        assert reduced.json()["rights"] == {"role-exemple": ["saisie"]}
        updates = (await async_session.execute(select(AuditLog).where(AuditLog.action == "group_update"))).scalars().all()
        assert len(updates) == 2                                   # un renommage, un changement de droits

    @pytest.mark.asyncio
    async def test_members_replacement_and_diff(self, client, async_session, admin_user, test_user):
        other = await _second_user(async_session)
        headers = _make_admin_headers(admin_user)
        await client.post("/api/user-groups", json={"name": "G", "slug": "g"}, headers=headers)
        url = "/api/user-groups/g/members"
        first = await client.put(url, json={"user_ids": [test_user.id, other.id]}, headers=headers)
        assert first.json() == {"member_count": 2, "added": [test_user.id, other.id], "removed": []}
        second = await client.put(url, json={"user_ids": [test_user.id]}, headers=headers)
        assert second.json() == {"member_count": 1, "added": [], "removed": [other.id]}
        detail = (await client.get("/api/user-groups/g", headers=headers)).json()
        assert detail["member_count"] == 1
        assert detail["members"] == [{"user_id": test_user.id, "username": "testuser", "full_name": None}]
        assert (await client.put(url, json={"user_ids": [999999]}, headers=headers)).status_code == 400

    @pytest.mark.asyncio
    async def test_delete(self, client, admin_user):
        headers = _make_admin_headers(admin_user)
        await client.post("/api/user-groups", json={"name": "G", "slug": "g"}, headers=headers)
        assert (await client.delete("/api/user-groups/g", headers=headers)).status_code == 204
        assert (await client.get("/api/user-groups/g", headers=headers)).status_code == 404

    @pytest.mark.asyncio
    async def test_non_admin_is_forbidden(self, client, test_user):
        headers = _make_user_headers(test_user)
        assert (await client.get("/api/user-groups", headers=headers)).status_code == 403
        assert (await client.post("/api/user-groups", json={"name": "G", "slug": "g"}, headers=headers)).status_code == 403

    @pytest.mark.asyncio
    async def test_writes_are_audited(self, client, async_session, admin_user, test_user):
        headers = _make_admin_headers(admin_user)
        await client.post("/api/user-groups", json={"name": "G", "slug": "g"}, headers=headers)
        await client.put("/api/user-groups/g/members", json={"user_ids": [test_user.id]}, headers=headers)
        await client.delete("/api/user-groups/g", headers=headers)
        actions = sorted(a.action for a in (await async_session.execute(select(AuditLog))).scalars())
        assert actions == ["group_create", "group_delete", "group_members"]

    @pytest.mark.asyncio
    async def test_members_change_notifies_affected_users(self, client, async_session, admin_user, test_user, monkeypatch):
        from app.routes import user_groups as module
        sent = []
        # user_tags_changed part désormais en envoi ciblé (send_to_user)…
        async def fake_send(user_id, event_type, data=None):
            sent.append((event_type, (data or {}).get("action"), (data or {}).get("user_id")))
        monkeypatch.setattr(module, "send_to_user", fake_send)
        # … groups_updated reste en broadcast (notify_event, contrainte globale).
        monkeypatch.setattr(module, "notify_event",
                            lambda kind, payload=None: sent.append((kind, (payload or {}).get("action"), (payload or {}).get("user_id"))))
        headers = _make_admin_headers(admin_user)
        await client.post("/api/user-groups", json={"name": "G", "slug": "g"}, headers=headers)
        await client.put("/api/user-groups/g/members", json={"user_ids": [test_user.id]}, headers=headers)
        assert [s for s in sent if s[1] == "user_tags_changed"] == [("tags_updated", "user_tags_changed", test_user.id)]
        assert any(s[1] == "groups_updated" for s in sent)


    @pytest.mark.asyncio
    async def test_rights_change_and_delete_notify_members(self, client, async_session, admin_user, test_user, monkeypatch):
        """Spec §13 : droits hérités modifiés ou groupe supprimé → un événement
        user_tags_changed ciblé par membre (rafraîchissement immédiat du jeton)."""
        from app.routes import user_groups as module
        other = await _second_user(async_session)
        sent = []
        async def fake_send(user_id, event_type, data=None):
            sent.append((event_type, (data or {}).get("action"), (data or {}).get("user_id")))
        monkeypatch.setattr(module, "send_to_user", fake_send)
        monkeypatch.setattr(module, "notify_event",
                            lambda kind, payload=None: sent.append((kind, (payload or {}).get("action"), (payload or {}).get("user_id"))))
        headers = _make_admin_headers(admin_user)
        await _droit(client, admin_user)
        await client.post("/api/user-groups", json={
            "name": "G", "slug": "g", "rights": {"role-exemple": ["saisie"]}}, headers=headers)
        await client.put("/api/user-groups/g/members", json={"user_ids": [test_user.id, other.id]}, headers=headers)
        sent.clear()
        await client.patch("/api/user-groups/g", json={"rights": {}}, headers=headers)
        assert sorted(s[2] for s in sent if s[1] == "user_tags_changed") == sorted([test_user.id, other.id])
        sent.clear()
        await client.delete("/api/user-groups/g", headers=headers)
        assert sorted(s[2] for s in sent if s[1] == "user_tags_changed") == sorted([test_user.id, other.id])


async def _second_user(async_session):
    from app.auth import get_password_hash
    from app.models import User
    other = User(username="other", email="other@example.com", hashed_password=get_password_hash("otherpass123"))
    async_session.add(other)
    await async_session.commit()
    await async_session.refresh(other)
    return other
