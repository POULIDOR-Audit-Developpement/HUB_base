import pytest
from sqlalchemy import select
from app.database import Base
from app.models import TagCategory, UserGroup, UserGroupMember, UserGroupRight


def test_group_tables_and_columns_in_metadata():
    t = Base.metadata.tables
    assert {"user_groups", "user_group_members", "user_group_rights", "tag_category_apps"} <= set(t)
    assert "assignment" in t["tag_categories"].c
    assert list(t["user_group_members"].primary_key.columns.keys()) == ["group_id", "user_id"]
    assert [i.name for i in t["user_group_rights"].indexes if i.unique] == ["uq_user_group_rights_group_category_value"]


@pytest.mark.asyncio
async def test_deleting_a_group_removes_its_members_and_rights(async_session, test_user):
    droit = TagCategory(slug="role-x", label="Rôle X", source="csv", is_multiple=True,
                        values=["saisie"], assignment="admin")
    async_session.add(droit)
    await async_session.commit()
    async_session.add(UserGroup(
        slug="comptables", name="Comptables",
        members=[UserGroupMember(user_id=test_user.id)],
        rights=[UserGroupRight(category_id=droit.id, value="saisie")],
    ))
    await async_session.commit()
    group = (await async_session.execute(select(UserGroup))).scalar_one()

    await async_session.delete(group)
    await async_session.commit()

    assert (await async_session.execute(select(UserGroupMember))).all() == []
    assert (await async_session.execute(select(UserGroupRight))).all() == []


@pytest.mark.asyncio
async def test_deleting_a_right_category_removes_its_group_rights(async_session):
    droit = TagCategory(slug="role-x", label="Rôle X", source="csv", is_multiple=True,
                        values=["saisie"], assignment="admin")
    async_session.add(droit)
    await async_session.commit()
    async_session.add(UserGroup(slug="comptables", name="Comptables",
                                rights=[UserGroupRight(category_id=droit.id, value="saisie")]))
    await async_session.commit()

    await async_session.delete(droit)
    await async_session.commit()

    assert (await async_session.execute(select(UserGroupRight))).all() == []
