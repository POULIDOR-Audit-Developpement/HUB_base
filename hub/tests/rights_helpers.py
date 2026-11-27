# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

from app.models import TagCategory, UserGroup, UserGroupMember, UserGroupRight


async def seed_droit_and_group(async_session, user, droit_slug="role-exemple",
                               group_slug="comptables", values=("saisie",)):
    """Crée un droit et un groupe qui l'accorde, et y met `user`. Renvoie (droit, groupe)."""
    droit = TagCategory(slug=droit_slug, label=droit_slug, source="csv", is_multiple=True,
                        values=["consultation", *values], assignment="admin")
    async_session.add(droit)
    await async_session.commit()
    await async_session.refresh(droit)
    await async_session.refresh(user)
    group = UserGroup(slug=group_slug, name=group_slug.title(),
                      members=[UserGroupMember(user_id=user.id)],
                      rights=[UserGroupRight(category_id=droit.id, value=v) for v in values])
    async_session.add(group)
    await async_session.commit()
    return droit, group
