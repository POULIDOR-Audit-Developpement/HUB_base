# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Droits effectifs et tags de groupes pour le jeton de login (spec 2026-11-27 §9).

Règles :
- R5 — droits effectifs = libres + directs + hérités, union sans doublon ;
- R6 — l'héritage est calculé ici, jamais copié dans user_tags ;
- R10 — une valeur de droit (directe ou héritée) n'est accordée que si la
  catégorie est active, est bien un droit (assignment='admin') et contient
  encore la valeur. Les préférences libres gardent le comportement actuel
  (catégorie active suffit).
- Les tags de groupes passent sous la clé réservée ``hub:groupes``.

`build_token_tags` suppose `user.tags` et `UserTag.category` déjà chargés
(selectinload), comme les sites d'émission le font aujourd'hui ; elle ne charge
rien sur User (relations en lazy="raise"). Imports : modèles uniquement (pas de
cycle avec les routes).
"""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import User, TagCategory, UserGroup, UserGroupMember, UserGroupRight

# Clé réservée du claim tags : slugs des groupes d'utilisateurs de la personne.
GROUPS_CLAIM_KEY = "hub:groupes"


async def get_user_group_slugs(db: AsyncSession, user_id: int) -> list[str]:
    """Slugs des groupes de l'utilisateur, triés (claim ``hub:groupes``)."""
    result = await db.execute(
        select(UserGroup.slug)
        .join(UserGroupMember, UserGroupMember.group_id == UserGroup.id)
        .where(UserGroupMember.user_id == user_id)
        .order_by(UserGroup.slug)
    )
    return list(result.scalars().all())


async def get_user_inherited_rights(db: AsyncSession, user_id: int) -> dict[str, list[str]]:
    """Droits hérités des groupes de l'utilisateur : {slug: [valeurs]}.

    Une requête TagCategory ⋈ UserGroupRight ⋈ UserGroupMember, restreinte aux
    catégories actives et assignment='admin' ; les valeurs qui ne figurent plus
    dans la catégorie sont écartées (R10), rien n'est purgé en base.
    """
    result = await db.execute(
        select(TagCategory, UserGroupRight.value)
        .join(UserGroupRight, UserGroupRight.category_id == TagCategory.id)
        .join(UserGroupMember, UserGroupMember.group_id == UserGroupRight.group_id)
        .where(
            UserGroupMember.user_id == user_id,
            TagCategory.is_active == True,  # noqa: E712
            TagCategory.assignment == "admin",
        )
        .order_by(UserGroupRight.id)
    )
    rights: dict[str, list[str]] = {}
    for category, value in result.all():
        if value not in (category.values or []):
            continue  # R10 : valeur supprimée du droit → plus accordée
        bucket = rights.setdefault(category.slug, [])
        if value not in bucket:
            bucket.append(value)
    return rights


def merge_rights(base: dict[str, list[str]], extra: dict[str, list[str]]) -> dict[str, list[str]]:
    """Union par clé : ordre de base puis nouveautés de extra, sans doublon (R5)."""
    merged: dict[str, list[str]] = {slug: list(values) for slug, values in base.items()}
    for slug, values in extra.items():
        bucket = merged.setdefault(slug, [])
        for value in values:
            if value not in bucket:
                bucket.append(value)
    return merged


async def build_token_tags(db: AsyncSession, user: User) -> dict[str, dict]:
    """Compose les claims ``tags`` / ``tags_primary`` d'un jeton utilisateur.

    Renvoie {"tags": dict[str, list[str]], "tags_primary": dict[str, str]} —
    prêts pour create_access_token. Clé ``hub:groupes`` ajoutée seulement si la
    personne a des groupes : un Hub sans droits ni groupes émet des jetons
    identiques à aujourd'hui.
    """
    tags: dict[str, list[str]] = {}
    for ut in user.tags:
        category = ut.category
        if not category.is_active:
            continue
        if category.assignment == "admin" and ut.value not in (category.values or []):
            continue  # R10 : valeur de droit devenue obsolète
        bucket = tags.setdefault(category.slug, [])
        if ut.value not in bucket:
            bucket.append(ut.value)

    tags = merge_rights(tags, await get_user_inherited_rights(db, user.id))

    group_slugs = await get_user_group_slugs(db, user.id)
    if group_slugs:
        tags[GROUPS_CLAIM_KEY] = group_slugs

    return {"tags": tags, "tags_primary": user.get_tags_primary()}
