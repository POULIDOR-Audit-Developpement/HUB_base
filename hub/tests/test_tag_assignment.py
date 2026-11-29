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
    async def test_switch_droit_to_libre_applies_unique_and_primary_in_one_save(self, client, admin_user):
        """Bascule Droit→Libre + Unique + ★ dans la MÊME sauvegarde.

        Bug 2026-11-29 : la force R1 (droit = cumulable) s'appliquait AVANT la
        bascule d'attribution — l'état `admin` d'alors écrasait is_multiple /
        primary_enabled demandés, et l'admin devait sauvegarder deux fois.
        """
        create = await client.post("/api/tags/categories", json={
            "slug": "bascule", "label": "Bascule", "source": "csv", "values": ["a", "b"],
            "assignment": "admin"}, headers=_make_admin_headers(admin_user))
        assert create.status_code == 201
        patched = await client.patch("/api/tags/categories/bascule", json={
            "assignment": "user", "is_multiple": False, "primary_enabled": True},
            headers=_make_admin_headers(admin_user))
        assert patched.status_code == 200, patched.text
        data = patched.json()
        assert data["assignment"] == "user"
        assert data["is_multiple"] is False, "Unique demandé dans la même sauvegarde doit être appliqué"
        assert data["primary_enabled"] is True, "★ demandé dans la même sauvegarde doit être appliqué"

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

    @pytest.mark.asyncio
    async def test_patch_on_droit_forces_multiple_and_no_primary(self, client, admin_user):
        """R1 : un droit reste cumulable et sans ★, quoi que envoie le PATCH."""
        headers = _make_admin_headers(admin_user)
        response = await self._create(client, admin_user)
        assert response.status_code == 201
        patched = await client.patch("/api/tags/categories/role-exemple",
                                     json={"primary_enabled": True, "is_multiple": False},
                                     headers=headers)
        assert patched.status_code == 200, patched.text
        data = patched.json()
        assert data["assignment"] == "admin"
        assert data["is_multiple"] is True and data["primary_enabled"] is False


class TestRightsHiddenFromUsers:

    @pytest.mark.asyncio
    async def _create_droit(self, client, admin_user):
        return await client.post("/api/tags/categories", json={
            "slug": "role-exemple", "label": "Rôle Exemple", "source": "csv",
            "values": ["consultation", "saisie"], "assignment": "admin"}, headers=_make_admin_headers(admin_user))

    @pytest.mark.asyncio
    async def test_active_categories_exclude_droits_even_for_admin(self, client, admin_user):
        await self._create_droit(client, admin_user)
        await client.post("/api/tags/categories", json={
            "slug": "secteurs", "label": "Secteurs", "source": "csv", "values": ["Nord"]}, headers=_make_admin_headers(admin_user))
        data = (await client.get("/api/tags/categories/active", headers=_make_admin_headers(admin_user))).json()
        assert [c["slug"] for c in data["categories"]] == ["secteurs"]

    @pytest.mark.asyncio
    async def test_my_tags_hide_direct_droits(self, client, admin_user, test_user):
        await self._create_droit(client, admin_user)
        await client.put(f"/api/tags/user/{test_user.username}", json={
            "tags": {"role-exemple": ["saisie"]}}, headers=_make_admin_headers(admin_user))
        data = (await client.get("/api/tags/my", headers=_make_user_headers(test_user))).json()
        assert "role-exemple" not in data["tags"]

    @pytest.mark.asyncio
    async def test_put_my_ignores_droit_keys_silently(self, client, async_session, admin_user, test_user):
        from app.models import UserTag, TagCategory
        await self._create_droit(client, admin_user)
        response = await client.put("/api/tags/my", json={
            "tags": {"role-exemple": ["saisie"]}}, headers=_make_user_headers(test_user))
        assert response.status_code == 200
        assert response.json()["ignored"] == {} and response.json()["tags"] == {}
        stored = (await async_session.execute(select(UserTag).join(TagCategory).where(TagCategory.slug == "role-exemple"))).scalars().all()
        assert stored == []

    @pytest.mark.asyncio
    async def test_onboarding_reason_ignores_droits(self, client, admin_user, test_user):
        await self._create_droit(client, admin_user)
        data = (await client.get("/api/tags/my", params={"with_reason": 1}, headers=_make_user_headers(test_user))).json()
        # Spec 2026-11-29 (garde `mandatory`) : sans AUCUNE catégorie obligatoire,
        # personne n'a à être nagé — un user ne voyant qu'un droit (jamais nagé,
        # R2) n'a plus de raison d'onboarding (était « onboarding » avant).
        assert data["onboarding_reason"] is None

    @pytest.mark.asyncio
    async def test_libre_values_are_unchanged(self, client, admin_user, test_user):
        await client.post("/api/tags/categories", json={
            "slug": "secteurs", "label": "Secteurs", "source": "csv", "values": ["Nord", "Sud"]},
            headers=_make_admin_headers(admin_user))
        await client.put("/api/tags/my", json={"tags": {"secteurs": ["Nord"]}}, headers=_make_user_headers(test_user))
        data = (await client.get("/api/tags/my", headers=_make_user_headers(test_user))).json()
        assert data["tags"] == {"secteurs": ["Nord"]}


class TestCategoryOnboardingOptional:
    """Switch admin « Popup de bienvenue : ne pas déclencher » (spec 2026-11-29)."""

    async def _create(self, client, admin_headers, **overrides):
        payload = {"slug": "optionnelle", "label": "Optionnelle", "source": "csv",
                   "values": ["a", "b"], "onboarding_optional": True}
        payload.update(overrides)
        return await client.post("/api/tags/categories", json=payload, headers=admin_headers)

    @pytest.mark.asyncio
    async def test_create_with_optional_echoes_true(self, client, admin_user):
        r = await self._create(client, _make_admin_headers(admin_user))
        assert r.status_code == 201, r.text
        assert r.json()["onboarding_optional"] is True

    @pytest.mark.asyncio
    async def test_default_is_false(self, client, admin_user):
        r = await client.post("/api/tags/categories", json={
            "slug": "classique", "label": "Classique", "source": "csv", "values": ["a"]},
            headers=_make_admin_headers(admin_user))
        assert r.status_code == 201 and r.json()["onboarding_optional"] is False

    @pytest.mark.asyncio
    async def test_patch_toggles_optional(self, client, admin_user):
        h = _make_admin_headers(admin_user)
        await self._create(client, h)
        r = await client.patch("/api/tags/categories/optionnelle",
                               json={"onboarding_optional": False}, headers=h)
        assert r.status_code == 200 and r.json()["onboarding_optional"] is False

    @pytest.mark.asyncio
    async def test_all_optional_categories_never_trigger_onboarding(self, client, admin_user, test_user):
        # catégorie optionnelle seule, jamais vue, user sans choix → pas de popup
        h = _make_admin_headers(admin_user)
        await self._create(client, h)
        r = await client.get("/api/tags/my?with_reason=1", headers=_make_user_headers(test_user))
        assert r.json()["onboarding_reason"] is None

    @pytest.mark.asyncio
    async def test_mandatory_category_still_triggers_newcat(self, client, admin_user, test_user):
        # même scénario avec une catégorie classique → newcat (régression)
        h = _make_admin_headers(admin_user)
        await self._create(client, h, slug="classique", label="Classique",
                           onboarding_optional=False)
        r = await client.get("/api/tags/my?with_reason=1", headers=_make_user_headers(test_user))
        assert r.json()["onboarding_reason"] == "newcat"

    @pytest.mark.asyncio
    async def test_optional_toggle_back_to_mandatory_retriggers_newcat(self, client, admin_user, test_user):
        # jamais ackée : optionnelle → None ; bascule en obligatoire → newcat
        # (re-nag des utilisateurs jamais ackés — review focus #2)
        h = _make_admin_headers(admin_user)
        await self._create(client, h)
        uh = _make_user_headers(test_user)
        assert (await client.get("/api/tags/my?with_reason=1", headers=uh)).json()["onboarding_reason"] is None
        await client.patch("/api/tags/categories/optionnelle",
                           json={"onboarding_optional": False}, headers=h)
        assert (await client.get("/api/tags/my?with_reason=1", headers=uh)).json()["onboarding_reason"] == "newcat"

    @pytest.mark.asyncio
    async def test_toggle_back_renags_even_acked_user(self, client, admin_user, test_user):
        # utilisateur AYANT acké : la bascule optionnelle → obligatoire le re-nage
        # aussi (raison onboarding : présentée mais sans choix — le `seen` persiste,
        # donc newcat ne s'applique plus).
        h = _make_admin_headers(admin_user)
        await self._create(client, h)
        uh = _make_user_headers(test_user)
        await client.post("/api/tags/my/acknowledge", json={"categories": ["optionnelle"]}, headers=uh)
        assert (await client.get("/api/tags/my?with_reason=1", headers=uh)).json()["onboarding_reason"] is None
        await client.patch("/api/tags/categories/optionnelle",
                           json={"onboarding_optional": False}, headers=h)
        assert (await client.get("/api/tags/my?with_reason=1", headers=uh)).json()["onboarding_reason"] == "onboarding"

    @pytest.mark.asyncio
    async def test_onboarding_reason_targets_mandatory_categories_only(
        self, client, async_session, admin_user, test_user
    ):
        # obligatoire remplie + optionnelle vide → None ; obligatoire vide → onboarding
        # (ack de la seule obligatoire pour neutraliser la règle 1 newcat ;
        # PUT /my étant un upsert sans suppression, l'inverse « seule
        # l'optionnelle remplie » est monté directement en base)
        from app.models import TagCategory, UserTag
        h = _make_admin_headers(admin_user)
        await self._create(client, h, slug="oblig", label="Oblig", onboarding_optional=False)
        await self._create(client, h)  # optionnelle
        uh = _make_user_headers(test_user)
        await client.post("/api/tags/my/acknowledge", json={"categories": ["oblig"]}, headers=uh)
        await client.put("/api/tags/my", json={"tags": {"oblig": ["a"]}}, headers=uh)
        assert (await client.get("/api/tags/my?with_reason=1", headers=uh)).json()["onboarding_reason"] is None
        # inverse : seule l'optionnelle remplie → onboarding (vise les obligatoires)
        cats = {c.slug: c for c in (await async_session.execute(
            select(TagCategory).where(TagCategory.slug.in_(["oblig", "optionnelle"])))).scalars()}
        for ut in (await async_session.execute(
                select(UserTag).where(UserTag.category_id == cats["oblig"].id))).scalars():
            await async_session.delete(ut)
        async_session.add(UserTag(user_id=test_user.id, category_id=cats["optionnelle"].id, value="a"))
        await async_session.commit()
        assert (await client.get("/api/tags/my?with_reason=1", headers=uh)).json()["onboarding_reason"] == "onboarding"

    @pytest.mark.asyncio
    async def test_primary_rules_unaffected_by_optional(self, client, admin_user, test_user):
        # optionnelle primary_enabled remplie sans primaire → primary_missing (inchangé)
        h = _make_admin_headers(admin_user)
        await self._create(client, h, primary_enabled=True)
        uh = _make_user_headers(test_user)
        await client.put("/api/tags/my", json={"tags": {"optionnelle": ["a"]}}, headers=uh)
        assert (await client.get("/api/tags/my?with_reason=1", headers=uh)).json()["onboarding_reason"] == "primary_missing"

    @pytest.mark.asyncio
    async def test_active_categories_still_return_optional(self, client, admin_user, test_user):
        # la catégorie optionnelle reste « affichable » dans Mes préférences
        await self._create(client, _make_admin_headers(admin_user))
        r = await client.get("/api/tags/categories/active", headers=_make_user_headers(test_user))
        assert [c["slug"] for c in r.json()["categories"]] == ["optionnelle"]
