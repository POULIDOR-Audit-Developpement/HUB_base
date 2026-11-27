import pytest
from sqlalchemy import select
from sqlalchemy.orm import selectinload
from app.models import User, TagCategory, UserTag, UserGroup, UserGroupMember, UserGroupRight
from app.rights import (GROUPS_CLAIM_KEY, get_user_group_slugs, get_user_inherited_rights,
                        merge_rights, build_token_tags)


async def _droit(async_session, slug, values, active=True):
    cat = TagCategory(slug=slug, label=slug, source="csv", is_multiple=True,
                      values=list(values), assignment="admin", is_active=active)
    async_session.add(cat)
    await async_session.commit()
    await async_session.refresh(cat)
    return cat


async def _group(async_session, slug, user, rights=()):
    async_session.refresh(user)
    group = UserGroup(slug=slug, name=slug.title(), members=[UserGroupMember(user_id=user.id)],
                      rights=[UserGroupRight(category_id=c.id, value=v) for c, v in rights])
    async_session.add(group)
    await async_session.commit()


async def _load(async_session, user_id):
    # populate_existing : la session est partagée sur tout le test (override get_db,
    # expire_on_commit=False) ; sans lui, selectinload ne rafraîchit pas une
    # collection déjà chargée. En production chaque requête a sa propre session :
    # ceci simule ce rechargement (Divergence au plan, rapport final).
    stmt = select(User).options(selectinload(User.tags).selectinload(UserTag.category)).where(User.id == user_id)
    return (await async_session.execute(stmt.execution_options(populate_existing=True))).scalar_one()


@pytest.mark.asyncio
async def test_group_slugs_sorted(async_session, test_user):
    await _group(async_session, "valideurs", test_user)
    await _group(async_session, "comptables", test_user)
    assert await get_user_group_slugs(async_session, test_user.id) == ["comptables", "valideurs"]


@pytest.mark.asyncio
async def test_inherited_rights_union_of_groups(async_session, test_user):
    role = await _droit(async_session, "role-exemple", ["consultation", "saisie", "validation"])
    compta = await _droit(async_session, "module-compta", ["lecture", "ecriture"])
    await _group(async_session, "comptables", test_user, [(role, "saisie"), (role, "validation"), (compta, "ecriture")])
    await _group(async_session, "valideurs", test_user, [(role, "validation")])
    assert await get_user_inherited_rights(async_session, test_user.id) == {
        "role-exemple": ["saisie", "validation"], "module-compta": ["ecriture"]}


@pytest.mark.asyncio
async def test_inherited_ignores_inactive_droit_and_removed_value(async_session, test_user):
    role = await _droit(async_session, "role-exemple", ["consultation"])
    await _group(async_session, "comptables", test_user, [(role, "validation")])   # valeur plus dans la catégorie
    off = await _droit(async_session, "role-off", ["x"], active=False)
    await _group(async_session, "autres", test_user, [(off, "x")])
    assert await get_user_inherited_rights(async_session, test_user.id) == {}


@pytest.mark.asyncio
async def test_build_token_tags_merges_direct_inherited_and_groups(async_session, test_user):
    role = await _droit(async_session, "role-exemple", ["consultation", "saisie", "validation"])
    await _group(async_session, "comptables", test_user, [(role, "saisie"), (role, "validation")])
    async_session.add(UserTag(user_id=test_user.id, category_id=role.id, value="consultation"))
    await async_session.commit()
    claims = await build_token_tags(async_session, await _load(async_session, test_user.id))
    assert claims["tags"] == {"role-exemple": ["consultation", "saisie", "validation"], GROUPS_CLAIM_KEY: ["comptables"]}
    assert claims["tags_primary"] == {}
    assert GROUPS_CLAIM_KEY == "hub:groupes"


@pytest.mark.asyncio
async def test_removed_value_is_not_granted(async_session, test_user):
    role = await _droit(async_session, "role-exemple", ["consultation", "saisie"])
    await _group(async_session, "comptables", test_user, [(role, "saisie")])
    async_session.add(UserTag(user_id=test_user.id, category_id=role.id, value="validation"))
    await async_session.commit()
    role.values = ["consultation"]            # « saisie » et « validation » disparaissent du droit
    await async_session.commit()
    claims = await build_token_tags(async_session, await _load(async_session, test_user.id))
    assert claims["tags"] == {GROUPS_CLAIM_KEY: ["comptables"]}


@pytest.mark.asyncio
async def test_without_rights_or_groups_claims_are_unchanged(async_session, test_user):
    libre = TagCategory(slug="secteur-geographique", label="Secteur", source="csv",
                        is_multiple=True, values=[])            # valeur « nord » disparue : reste émise (comportement actuel)
    async_session.add(libre)
    await async_session.commit()
    async_session.add(UserTag(user_id=test_user.id, category_id=libre.id, value="nord"))
    await async_session.commit()
    claims = await build_token_tags(async_session, await _load(async_session, test_user.id))
    assert claims["tags"] == {"secteur-geographique": ["nord"]}
    for ut in (await async_session.execute(select(UserTag))).scalars():
        await async_session.delete(ut)
    await async_session.commit()
    claims = await build_token_tags(async_session, await _load(async_session, test_user.id))
    assert claims["tags"] == {}


def test_merge_rights_dedups_and_keeps_order():
    assert merge_rights({"a": ["x", "y"]}, {"a": ["y", "z"], "b": ["1"]}) == {"a": ["x", "y", "z"], "b": ["1"]}


@pytest.mark.asyncio
async def test_tags_are_dict_of_non_empty_str_lists(async_session, test_user):
    role = await _droit(async_session, "role-exemple", ["saisie"])
    await _group(async_session, "comptables", test_user, [(role, "saisie")])
    tags = (await build_token_tags(async_session, await _load(async_session, test_user.id)))["tags"]
    assert all(isinstance(k, str) and isinstance(v, list) and v and all(isinstance(x, str) for x in v)
               for k, v in tags.items())
