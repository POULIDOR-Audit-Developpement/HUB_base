# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""
Router /api/user-groups : CRUD des groupes d'utilisateurs et de leurs membres
(plan 2026-11-27, tâche 7 — spec §10.2, §12, §13).

Règles (spec) :
- Routes admin uniquement (Depends(get_current_admin)).
- `rights` reflète exactement ce qui est enregistré (valeurs obsolètes comprises) ;
  ce qui n'est pas renvoyé est retiré (remplacement complet).
- Validation d'un droit envoyé : catégorie assignment='admin' ; une valeur est
  acceptée si elle appartient à category.values OU si elle est déjà enregistrée
  pour ce groupe ; une catégorie inactive n'est acceptée que si le groupe
  l'utilise déjà. Sinon 400 (aucune valeur inconnue ne s'inscrit en silence).
- `slug` immuable après création ; `name` et `slug` uniques.
- Audit avant le commit, commit à la charge de la route ; événements
  tags_updated/groups_updated à chaque écriture, user_tags_changed par
  utilisateur ajouté ou retiré.
"""

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.auth import get_current_admin
from app.models import (
    User,
    Application,
    TagCategory,
    TagCategoryApp,
    UserGroup,
    UserGroupMember,
    UserGroupRight,
)
from app.schemas import (
    TagCategoryAppRef,
    UserGroupCreate,
    UserGroupUpdate,
    UserGroupResponse,
    UserGroupDetail,
    UserGroupMemberRef,
    UserGroupMembersUpdate,
    UserGroupMembersResult,
)
from app.routes.events import notify_event, send_to_user
from app.routes.audit import log_action

router = APIRouter(prefix="/api/user-groups", tags=["UserGroups"])


# ─── Helpers ────────────────────────────────────────────────────────


async def _get_group_or_404(db: AsyncSession, slug: str) -> UserGroup:
    result = await db.execute(select(UserGroup).where(UserGroup.slug == slug))
    group = result.scalar_one_or_none()
    if not group:
        raise HTTPException(status_code=404, detail=f"Groupe '{slug}' introuvable")
    return group


async def _rights_map(db: AsyncSession, group_id: int) -> dict[str, list[str]]:
    """{slug de droit: [valeurs]} tel qu'enregistré (aucun filtrage ici)."""
    result = await db.execute(
        select(TagCategory.slug, UserGroupRight.value)
        .join(TagCategory, TagCategory.id == UserGroupRight.category_id)
        .where(UserGroupRight.group_id == group_id)
        .order_by(UserGroupRight.id)
    )
    rights: dict[str, list[str]] = {}
    for slug, value in result.all():
        rights.setdefault(slug, []).append(value)
    return rights


async def _apps_refs(db: AsyncSession, group_id: int) -> list[TagCategoryAppRef]:
    """Applications liées aux droits accordés par le groupe (distinctes, tri par nom)."""
    result = await db.execute(
        select(Application.id, Application.slug, Application.name)
        .join(TagCategoryApp, TagCategoryApp.app_id == Application.id)
        .join(UserGroupRight, UserGroupRight.category_id == TagCategoryApp.category_id)
        .where(UserGroupRight.group_id == group_id)
        .distinct()
        .order_by(Application.name)
    )
    return [TagCategoryAppRef(id=app_id, slug=slug, name=name) for app_id, slug, name in result.all()]


async def _member_count(db: AsyncSession, group_id: int) -> int:
    result = await db.execute(
        select(func.count()).select_from(UserGroupMember).where(UserGroupMember.group_id == group_id)
    )
    return int(result.scalar_one())


async def _member_users(db: AsyncSession, group_id: int) -> list[tuple[int, str]]:
    """Membres d'un groupe : [(user_id, username)], tri par identifiant."""
    result = await db.execute(
        select(UserGroupMember.user_id, User.username)
        .join(User, User.id == UserGroupMember.user_id)
        .where(UserGroupMember.group_id == group_id)
        .order_by(UserGroupMember.user_id)
    )
    return [(row[0], row[1]) for row in result.all()]


async def _notify_members(members: list[tuple[int, str]]) -> None:
    """Un événement ciblé par membre : son jeton porte les droits hérités, il
    doit le rafraîchir (spec §13)."""
    for user_id, _username in members:
        await send_to_user(user_id, "tags_updated", {
            "action": "user_tags_changed",
            "user_id": user_id,
        })


async def _build_response(db: AsyncSession, group: UserGroup) -> UserGroupResponse:
    return UserGroupResponse(
        id=group.id,
        slug=group.slug,
        name=group.name,
        description=group.description,
        member_count=await _member_count(db, group.id),
        rights=await _rights_map(db, group.id),
        apps=await _apps_refs(db, group.id),
        created_at=group.created_at,
        updated_at=group.updated_at,
    )


async def _build_detail(db: AsyncSession, group: UserGroup) -> UserGroupDetail:
    response = await _build_response(db, group)
    result = await db.execute(
        select(UserGroupMember.user_id, User.username, User.prenom, User.nom)
        .join(User, User.id == UserGroupMember.user_id)
        .where(UserGroupMember.group_id == group.id)
        .order_by(User.username)
    )
    members = []
    for user_id, username, prenom, nom in result.all():
        full_name = " ".join(part for part in (prenom, nom) if part) or None
        members.append(UserGroupMemberRef(user_id=user_id, username=username, full_name=full_name))
    return UserGroupDetail(**response.model_dump(), members=members)


async def _validate_rights(
    db: AsyncSession, group_id: int, rights: dict[str, list[str]]
) -> dict[str, list[str]]:
    """Validation d'un panier de droits envoyé (spec §10.2), dédupliqué ordre préservé.

    Pour une création, passer `group_id=0` : aucune valeur n'est encore
    enregistrée pour le groupe (les valeurs obsolètes ne peuvent pas y figurer).
    """
    validated: dict[str, list[str]] = {}
    if not rights:
        return validated

    slugs = list(rights.keys())
    categories = {
        c.slug: c
        for c in (
            await db.execute(select(TagCategory).where(TagCategory.slug.in_(slugs)))
        ).scalars().all()
    }
    unknown = [slug for slug in slugs if slug not in categories]
    if unknown:
        raise HTTPException(
            status_code=400,
            detail=f"Catégories introuvables : {', '.join(unknown)}",
        )

    # Valeurs déjà enregistrées pour ce groupe (tolérance aux valeurs obsolètes).
    stored: set[tuple[int, str]] = set()
    if group_id:
        result = await db.execute(
            select(UserGroupRight.category_id, UserGroupRight.value)
            .where(UserGroupRight.group_id == group_id)
        )
        stored = {(category_id, value) for category_id, value in result.all()}

    for slug, values in rights.items():
        category = categories[slug]
        if category.assignment != "admin":
            raise HTTPException(
                status_code=400,
                detail=f"« {slug} » n'est pas un droit (attribution « Droit » requise) — "
                       f"impossible de l'accorder à un groupe",
            )
        uses_it = any(category_id == category.id for category_id, _ in stored)
        if not category.is_active and not uses_it:
            raise HTTPException(
                status_code=400,
                detail=f"Le droit « {slug} » est inactif — un groupe ne peut pas commencer à l'utiliser",
            )
        allowed: list[str] = []
        refused: list[str] = []
        for value in dict.fromkeys(values):  # dédupliqué, ordre préservé
            if value in (category.values or []) or (category.id, value) in stored:
                allowed.append(value)
            else:
                refused.append(value)
        if refused:
            raise HTTPException(
                status_code=400,
                detail=f"Valeurs refusées pour « {slug} » : {', '.join(refused)} "
                       f"(valeurs actuelles du droit : {', '.join(category.values or []) or 'aucune'})",
            )
        if allowed:
            validated[slug] = allowed
    return validated


async def _replace_rights(
    db: AsyncSession, group: UserGroup, rights: dict[str, list[str]]
) -> tuple[dict, dict]:
    """Remplacement complet des droits du groupe. Retourne (ajoutés, retirés)
    sous forme {slug: [valeurs]} pour les détails d'audit. Ne commite pas."""
    rows = (
        await db.execute(select(UserGroupRight).where(UserGroupRight.group_id == group.id))
    ).scalars().all()

    cat_ids = {row.category_id for row in rows}
    slugs_by_id: dict[int, str] = {}
    if cat_ids:
        result = await db.execute(select(TagCategory).where(TagCategory.id.in_(cat_ids)))
        slugs_by_id = {c.id: c.slug for c in result.scalars().all()}

    categories = {
        c.slug: c
        for c in (
            await db.execute(
                select(TagCategory).where(TagCategory.slug.in_(set(rights.keys())))
            )
        ).scalars().all()
    } if rights else {}

    existing = {(row.category_id, row.value) for row in rows}
    wanted = {
        (categories[slug].id, value)
        for slug, values in rights.items()
        for value in values
    }

    added: dict[str, list[str]] = {}
    removed: dict[str, list[str]] = {}
    for row in rows:
        key = (row.category_id, row.value)
        if key not in wanted:
            await db.delete(row)
            removed.setdefault(slugs_by_id[row.category_id], []).append(row.value)
    for slug, values in rights.items():
        category = categories[slug]
        for value in values:
            if (category.id, value) not in existing:
                db.add(UserGroupRight(group_id=group.id, category_id=category.id, value=value))
                added.setdefault(slug, []).append(value)
    return added, removed


def _rights_summary(rights: dict[str, list[str]]) -> str:
    return " ; ".join(f"{slug} : {', '.join(values)}" for slug, values in rights.items()) or "aucun"


# ─── Routes (admin uniquement) ─────────────────────────────────────


@router.get("", response_model=list[UserGroupResponse])
async def list_user_groups(
    db: AsyncSession = Depends(get_db),
    _: User = Depends(get_current_admin),
):
    """Liste des groupes, tri par nom."""
    result = await db.execute(select(UserGroup).order_by(UserGroup.name))
    groups = result.scalars().all()
    return [await _build_response(db, group) for group in groups]


@router.post("", response_model=UserGroupResponse, status_code=201)
async def create_user_group(
    data: UserGroupCreate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(get_current_admin),
):
    result = await db.execute(
        select(UserGroup).where(
            (UserGroup.slug == data.slug) | (UserGroup.name == data.name)
        )
    )
    existing = result.scalar_one_or_none()
    if existing:
        taken = "slug" if existing.slug == data.slug else "nom"
        raise HTTPException(
            status_code=409,
            detail=f"Un groupe avec ce {taken} existe déjà : « {existing.name} »",
        )

    # Validation avant toute écriture : un 400 ne doit rien laisser en attente
    # dans la session (group_id=0 : aucune valeur encore enregistrée).
    validated = await _validate_rights(db, 0, data.rights)

    group = UserGroup(slug=data.slug, name=data.name, description=data.description)
    db.add(group)
    await db.flush()  # group.id pour les droits

    added, _removed = await _replace_rights(db, group, validated)

    details = f"Nom : {group.name} ; droits posés : {_rights_summary(added)}"
    await log_action(db, admin.id, "group_create", target=group.slug, details=details, request=request)
    await db.commit()
    await db.refresh(group)

    notify_event("tags_updated", {"action": "groups_updated", "slug": group.slug})

    return await _build_response(db, group)


@router.get("/{slug}", response_model=UserGroupDetail)
async def get_user_group(
    slug: str,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(get_current_admin),
):
    group = await _get_group_or_404(db, slug)
    return await _build_detail(db, group)


@router.patch("/{slug}", response_model=UserGroupResponse)
async def update_user_group(
    slug: str,
    data: UserGroupUpdate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(get_current_admin),
):
    group = await _get_group_or_404(db, slug)

    # Validation des droits avant toute mutation (un 400 ne doit rien modifier).
    validated = await _validate_rights(db, group.id, data.rights) if data.rights is not None else None

    changed: list[str] = []
    if data.name is not None and data.name != group.name:
        clash = (
            await db.execute(
                select(UserGroup).where(
                    UserGroup.name == data.name, UserGroup.id != group.id
                )
            )
        ).scalar_one_or_none()
        if clash:
            raise HTTPException(
                status_code=409, detail=f"Un groupe nommé « {data.name} » existe déjà"
            )
        group.name = data.name
        changed.append("nom")
    if data.description is not None:
        group.description = data.description
        changed.append("description")

    added: dict = {}
    removed: dict = {}
    if validated is not None:
        added, removed = await _replace_rights(db, group, validated)
        changed.append("droits")

    # Les droits hérités des membres viennent de changer : leur jeton doit être
    # rafraîchi (un événement par membre, spec §13).
    members_touched = await _member_users(db, group.id) if (added or removed) else []

    details = f"Champs modifiés : {', '.join(changed) or 'aucun'}"
    if added or removed:
        parts = []
        if added:
            parts.append(f"ajouts [{_rights_summary(added)}]")
        if removed:
            parts.append(f"retraits [{_rights_summary(removed)}]")
        details += " ; " + " ; ".join(parts)
    await log_action(db, admin.id, "group_update", target=group.slug, details=details, request=request)
    await db.commit()
    await db.refresh(group)

    notify_event("tags_updated", {"action": "groups_updated", "slug": group.slug})
    await _notify_members(members_touched)

    return await _build_response(db, group)


@router.delete("/{slug}", status_code=204)
async def delete_user_group(
    slug: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(get_current_admin),
):
    group = await _get_group_or_404(db, slug)
    members = await _member_users(db, group.id)

    # Audit avant la suppression (les cascades partent avec le groupe).
    await log_action(
        db, admin.id, "group_delete", target=group.slug,
        details=f"{len(members)} membre(s) perdent les droits hérités", request=request,
    )
    await db.delete(group)
    await db.commit()

    notify_event("tags_updated", {"action": "groups_updated", "slug": slug})
    await _notify_members(members)


@router.put("/{slug}/members", response_model=UserGroupMembersResult)
async def set_user_group_members(
    slug: str,
    data: UserGroupMembersUpdate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(get_current_admin),
):
    """Remplacement complet des membres (diff → added / removed)."""
    group = await _get_group_or_404(db, slug)

    wanted = list(dict.fromkeys(data.user_ids))
    known_ids: set[int] = set()
    if wanted:
        result = await db.execute(select(User.id).where(User.id.in_(wanted)))
        known_ids = {row[0] for row in result.all()}
    unknown = [user_id for user_id in wanted if user_id not in known_ids]
    if unknown:
        raise HTTPException(
            status_code=400,
            detail=f"Utilisateurs introuvables : {', '.join(str(i) for i in unknown)}",
        )

    current_rows = (
        await db.execute(select(UserGroupMember).where(UserGroupMember.group_id == group.id))
    ).scalars().all()
    current_ids = {row.user_id for row in current_rows}
    wanted_ids = set(wanted)

    removed_ids = sorted(current_ids - wanted_ids)
    for row in current_rows:
        if row.user_id not in wanted_ids:
            await db.delete(row)
    added_ids = [user_id for user_id in wanted if user_id not in current_ids]
    for user_id in added_ids:
        db.add(UserGroupMember(group_id=group.id, user_id=user_id))

    await log_action(
        db, admin.id, "group_members", target=group.slug,
        details=f"ajouts [{', '.join(str(i) for i in added_ids)}] ; "
                f"retraits [{', '.join(str(i) for i in removed_ids)}]",
        request=request,
    )
    await db.commit()

    # Un user_tags_changed ciblé par utilisateur touché (rafraîchit son jeton),
    # puis groups_updated pour la page d'administration (broadcast conservé).
    for user_id in added_ids + removed_ids:
        await send_to_user(user_id, "tags_updated", {
            "action": "user_tags_changed",
            "user_id": user_id,
            "group_slug": group.slug,
        })
    notify_event("tags_updated", {"action": "groups_updated", "slug": group.slug})

    return UserGroupMembersResult(
        member_count=await _member_count(db, group.id),
        added=added_ids,
        removed=removed_ids,
    )
