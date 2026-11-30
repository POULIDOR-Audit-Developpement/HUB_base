# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""
Routes pour la gestion des tags utilisateur globaux.
"""

from typing import Union
from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, update, delete, func
from sqlalchemy.orm import selectinload
from datetime import timedelta
import httpx
import time

from app.database import get_db
from app.auth import get_current_admin, get_current_user, get_current_entity, create_access_token
from app.models import (
    User,
    ServiceAccount,
    Application,
    TagCategory,
    TagCategoryApp,
    UserTag,
    UserTagSeen,
    UserGroup,
    UserGroupMember,
    UserGroupRight,
)
from app.rights import get_user_group_slugs, get_user_inherited_rights, build_token_tags
from app.schemas import (
    TagCategoryCreate,
    TagCategoryUpdate,
    TagCategoryResponse,
    TagCategoryListResponse,
    TagCategoryAppRef,
    TagCategoryUsage,
    UserTagsResponse,
    UserTagsUpdate,
    UserTagsAcknowledge,
    UserTagsAcknowledgeResponse,
)
from app.routes.events import notify_event, send_to_user
from app.routes.audit import log_action

router = APIRouter(prefix="/api/tags", tags=["Tags"])


# ─── Helpers ────────────────────────────────────────────────────────


async def _get_category_or_404(db: AsyncSession, slug: str) -> TagCategory:
    result = await db.execute(
        select(TagCategory).where(TagCategory.slug == slug)
    )
    category = result.scalar_one_or_none()
    if not category:
        raise HTTPException(status_code=404, detail=f"Catégorie '{slug}' introuvable")
    return category


async def _get_user_tags(
    db: AsyncSession, user_id: int, include_admin: bool = False
) -> dict[str, list[str]]:
    result = await db.execute(
        select(UserTag)
        .options(selectinload(UserTag.category))
        .where(UserTag.user_id == user_id)
        .order_by(UserTag.id)  # ordre d'insertion : stable avec l'upsert diff
    )
    tags: dict[str, list[str]] = {}
    for ut in result.scalars():
        if ut.category.is_active:
            if not include_admin and ut.category.assignment == "admin":
                continue  # R2 : les droits ne sont jamais vus par l'utilisateur
            tags.setdefault(ut.category.slug, []).append(ut.value)
    return tags


async def _get_user_seen(db: AsyncSession, user_id: int) -> list[str]:
    """Slugs des catégories actives déjà présentées (ack) à l'utilisateur."""
    result = await db.execute(
        select(TagCategory.slug)
        .join(UserTagSeen, UserTagSeen.category_id == TagCategory.id)
        .where(UserTagSeen.user_id == user_id, TagCategory.is_active == True)
    )
    return [row[0] for row in result.all()]


async def _get_user_primary(db: AsyncSession, user_id: int) -> dict[str, str]:
    """Secteur principal de l'utilisateur : {category_slug: value}.

    Catégories actives + primary_enabled uniquement (cohérent avec
    User.get_tags_primary côté claims JWT).
    """
    result = await db.execute(
        select(UserTag)
        .options(selectinload(UserTag.category))
        .where(UserTag.user_id == user_id, UserTag.is_primary == True)  # noqa: E712
    )
    primary: dict[str, str] = {}
    for ut in result.scalars():
        if ut.category.is_active and ut.category.primary_enabled:
            primary[ut.category.slug] = ut.value
    return primary


async def _apply_user_tags(
    db: AsyncSession,
    user_id: int,
    tags: dict[str, list[str]],
    valid_categories: dict[str, TagCategory],
    primary: dict[str, str | None] | None = None,
) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """Upsert diff des tags d'un utilisateur + pose de la primaire.

    - Valeurs hors snapshot (`cat.values`) → `ignored[slug]`, jamais d'erreur
      (valeurs obsolètes suite à un renommage/réimport côté source) ;
    - Catégorie inconnue ou inactive → ignorée silencieusement (les choix
      existants sur catégories désactivées sont préservés — pas de delete-all) ;
    - Écriture ciblée : seules les lignes ajoutées/retirées sont touchées
      (`created_at` préservé sur les lignes inchangées) ;
    - `primary[slug]` : reset `is_primary` sur la (user, catégorie) puis pose
      sur la valeur désignée (respecte l'index partiel unique) ;
      `primary[slug] = None` → suppression explicite.

    Retourne (stored_tags, ignored). Ne commite pas : la route commite.
    """
    stored: dict[str, list[str]] = {}
    ignored: dict[str, list[str]] = {}

    for slug, selected_values in (tags or {}).items():
        cat = valid_categories.get(slug)
        if cat is None:
            # Catégorie inconnue ou inactive : ignorée silencieusement.
            continue
        allowed = set(cat.values or [])
        kept: list[str] = []
        rejected: list[str] = []
        for val in selected_values:
            (kept.append(val) if val in allowed else rejected.append(val))
        if rejected:
            ignored[slug] = rejected
        if kept:
            stored[slug] = kept

    # État existant : {category_id: {value: UserTag}}
    result = await db.execute(select(UserTag).where(UserTag.user_id == user_id))
    by_cat: dict[int, dict[str, UserTag]] = {}
    for ut in result.scalars():
        by_cat.setdefault(ut.category_id, {})[ut.value] = ut

    # 1. Diff par catégorie : retraits ciblés + ajouts.
    for slug, kept in stored.items():
        cat = valid_categories[slug]
        current = by_cat.get(cat.id, {})
        for val, ut in current.items():
            if val not in kept:
                await db.delete(ut)
        for val in kept:
            if val not in current:
                db.add(UserTag(user_id=user_id, category_id=cat.id, value=val))

    # 2. Reset des primaires sur les lignes qui survivent (catégories visées).
    primary_targets: dict[str, str | None] = {
        slug: value for slug, value in (primary or {}).items()
        if slug in valid_categories
    }
    for slug in primary_targets:
        cat = valid_categories[slug]
        current = by_cat.get(cat.id, {})
        for val, ut in current.items():
            if val in stored.get(slug, []) and ut.is_primary:
                ut.is_primary = False

    await db.flush()

    # 3. Pose / suppression de la primaire (lignes fraîchement flushées).
    for slug, value in primary_targets.items():
        cat = valid_categories[slug]
        if value is None:
            # Suppression explicite : plus aucune ligne is_primary.
            await db.execute(
                update(UserTag)
                .where(
                    UserTag.user_id == user_id,
                    UserTag.category_id == cat.id,
                    UserTag.is_primary == True,  # noqa: E712
                )
                .values(is_primary=False)
            )
            continue
        result = await db.execute(
            select(UserTag).where(
                UserTag.user_id == user_id,
                UserTag.category_id == cat.id,
                UserTag.value == value,
            )
        )
        target = result.scalar_one_or_none()
        # Ligne absente (valeur filtrée comme obsolète) → primaire non posée.
        if target is not None:
            target.is_primary = True

    return stored, ignored


# ─── Résolveur valeurs live (application source) ───────────────────

# Cache mémoire process : {category_id: (monotonic, [valeurs])}. TTL court :
# un redémarrage ou une invalidation (import-m2m, PATCH/POST catégorie)
# suffit à resynchroniser.
_VALUES_TTL = 60
# Pendant une panne source, chaque appel refetcherait avec timeout complet
# (+3 s par catégorie M2M sur chaque login). On met en cache le repli
# snapshot avec un TTL court : re-tentative dès 15 s, mais les appels
# rapprochés (login + page préférences, rafraîchissements) ne paient plus
# le timeout en cascade.
_VALUES_NEGATIVE_TTL = 15
_values_cache: dict[int, tuple[float, list[str]]] = {}


def _invalidate_values_cache(category_id: int) -> None:
    _values_cache.pop(category_id, None)


def _dedup_preserve_order(raw_values: list) -> list[str]:
    """Dédupliqué ordre-préservé, valeurs normalisées en str."""
    seen: set[str] = set()
    values: list[str] = []
    for v in raw_values:
        sv = str(v)
        if sv not in seen:
            seen.add(sv)
            values.append(sv)
    return values


async def _resolve_active_values(
    db: AsyncSession, category: TagCategory
) -> tuple[list[str], str]:
    """Valeurs actives d'une catégorie : fetch live M2M → cache TTL 60 s → snapshot.

    Retourne (valeurs, flag) où flag vaut :
    - "live"  : fetch M2M réussi (snapshot DB rafraîchi au passage) ;
    - "cache" : source injoignable/erreur → dernières valeurs connues
      (cache mémoire si fraîches, sinon snapshot DB) ;
    - "csv"   : catégorie non M2M (pas de fetch, valeurs du snapshot).

    Formats source tolérés (identiques à import_m2m) : liste directe ou
    {"values": [...]}. Les doublons sont dédoublonnés ordre-préservé.
    """
    if category.source != "m2m" or not category.source_app_id:
        return list(category.values or []), "csv"

    now = time.monotonic()
    cached = _values_cache.get(category.id)
    if cached is not None and now < cached[0]:
        return list(cached[1]), "cache"

    app_result = await db.execute(
        select(Application).where(Application.id == category.source_app_id)
    )
    source_app = app_result.scalar_one_or_none()
    if not source_app or not source_app.api_url:
        return list(category.values or []), "cache"

    try:
        target_url = (
            f"{source_app.api_url.rstrip('/')}"
            f"{(category.m2m_endpoint or '/api/tags/export')}"
        )
        async with httpx.AsyncClient(timeout=3.0) as client:
            response = await client.get(
                target_url,
                headers=_m2m_headers(source_app.slug),
            )
            if response.status_code != 200:
                raise httpx.RequestError(
                    f"L'app source a retourné {response.status_code}"
                )
            exported = response.json()
            if isinstance(exported, dict) and isinstance(exported.get("values"), list):
                exported_values = exported["values"]
            elif isinstance(exported, list):
                exported_values = exported
            else:
                raise ValueError("Format de réponse M2M invalide")
    except (httpx.RequestError, ValueError, TypeError):
        # Source injoignable ou réponse invalide : repli sur les dernières
        # valeurs connues (snapshot DB), jamais d'erreur exposée au user.
        # Negative-cache à TTL court pour ne pas re-payer le timeout à
        # chaque appel rapproché tant que la source est down.
        _values_cache[category.id] = (
            time.monotonic() + _VALUES_NEGATIVE_TTL,
            list(category.values or []),
        )
        return list(category.values or []), "cache"

    values = _dedup_preserve_order(exported_values)
    category.values = values
    _values_cache[category.id] = (time.monotonic() + _VALUES_TTL, values)
    await db.commit()
    return values, "live"


# ─── Découverte M2M (proxy vers l'app source) ─────────────────────


def _m2m_headers(slug: str) -> dict[str, str]:
    """Mint un token de service éphémère pour appeler l'app source en M2M.

    Même pattern que app_socle_check.py : token court (5 min), périmètre
    minimal (app cible, rôle admin). Les apps du socle exigent un Bearer
    sur /api/hub/data/* (require_role("admin")).
    """
    token, _, _ = create_access_token(
        username="hub-tags-sync",
        apps={slug: "admin"},
        expires_delta=timedelta(minutes=5),
        is_service_account=True,
    )
    return {"Authorization": f"Bearer {token}"}


@router.get("/discover/tables")
async def discover_tables(
    app_id: int = Query(...),
    _: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    """Proxy : liste les tables de l'app source."""
    app_result = await db.execute(select(Application).where(Application.id == app_id))
    app = app_result.scalar_one_or_none()
    if not app or not app.api_url:
        raise HTTPException(status_code=400, detail="Application introuvable ou sans api_url")
    import httpx
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            r = await client.get(
                f"{app.api_url.rstrip('/')}/api/hub/data/tables",
                headers=_m2m_headers(app.slug),
            )
            r.raise_for_status()
            return r.json()
    except httpx.RequestError as e:
        raise HTTPException(
            status_code=502,
            detail=(
                f"Application source injoignable ({app.api_url}) — "
                f"vérifie qu'elle est déployée et démarrée"
            ),
        )
    except httpx.HTTPStatusError as e:
        raise HTTPException(status_code=502, detail=f"L'application a retourné {e.response.status_code}")


@router.get("/discover/columns")
async def discover_columns(
    app_id: int = Query(...),
    table: str = Query(...),
    _: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    """Proxy : liste les colonnes d'une table de l'app source."""
    app_result = await db.execute(select(Application).where(Application.id == app_id))
    app = app_result.scalar_one_or_none()
    if not app or not app.api_url:
        raise HTTPException(status_code=400, detail="Application introuvable ou sans api_url")
    import httpx
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            r = await client.get(
                f"{app.api_url.rstrip('/')}/api/hub/data/columns",
                params={"table": table},
                headers=_m2m_headers(app.slug),
            )
            r.raise_for_status()
            return r.json()
    except httpx.RequestError as e:
        raise HTTPException(
            status_code=502,
            detail=(
                f"Application source injoignable ({app.api_url}) — "
                f"vérifie qu'elle est déployée et démarrée"
            ),
        )
    except httpx.HTTPStatusError as e:
        raise HTTPException(status_code=502, detail=f"L'application a retourné {e.response.status_code}")


async def _app_names_by_id(db: AsyncSession, app_ids: set[int]) -> dict[int, str]:
    """{application.id: name} pour décorer les catégories M2M ("M2M · <nom app>")."""
    if not app_ids:
        return {}
    result = await db.execute(
        select(Application.id, Application.name).where(Application.id.in_(app_ids))
    )
    return {row[0]: row[1] for row in result.all()}


async def _category_extras(
    db: AsyncSession, category_ids: set[int]
) -> tuple[dict[int, list[TagCategoryAppRef]], dict[int, TagCategoryUsage]]:
    """Décorations « Applications concernées » et état d'usage (plan tâche 4).

    Trois requêtes groupées, aucun N+1 :
    - liaisons TagCategoryApp ⋈ Application (tri par nom d'application) ;
    - nombre de lignes user_tags par catégorie ;
    - nombre de groupes distincts dans user_group_rights par catégorie.
    """
    if not category_ids:
        return {}, {}

    apps_result = await db.execute(
        select(TagCategoryApp.category_id, Application.id, Application.slug, Application.name)
        .join(Application, Application.id == TagCategoryApp.app_id)
        .where(TagCategoryApp.category_id.in_(category_ids))
        .order_by(Application.name)
    )
    apps_by_category: dict[int, list[TagCategoryAppRef]] = {}
    for category_id, app_id, app_slug, app_name in apps_result.all():
        apps_by_category.setdefault(category_id, []).append(
            TagCategoryAppRef(id=app_id, slug=app_slug, name=app_name)
        )

    users_result = await db.execute(
        select(UserTag.category_id, func.count())
        .where(UserTag.category_id.in_(category_ids))
        .group_by(UserTag.category_id)
    )
    users_count = {row[0]: row[1] for row in users_result.all()}

    groups_result = await db.execute(
        select(UserGroupRight.category_id, func.count(func.distinct(UserGroupRight.group_id)))
        .where(UserGroupRight.category_id.in_(category_ids))
        .group_by(UserGroupRight.category_id)
    )
    groups_count = {row[0]: row[1] for row in groups_result.all()}

    usage_by_category: dict[int, TagCategoryUsage] = {
        category_id: TagCategoryUsage(
            users=users_count.get(category_id, 0),
            groups=groups_count.get(category_id, 0),
        )
        for category_id in category_ids
    }
    return apps_by_category, usage_by_category


# ─── Admin endpoints ───────────────────────────────────────────────


@router.get("/categories", response_model=TagCategoryListResponse)
async def list_categories(
    db: AsyncSession = Depends(get_db),
    _: User = Depends(get_current_admin),
):
    result = await db.execute(select(TagCategory).order_by(TagCategory.label))
    categories = result.scalars().all()

    app_names = await _app_names_by_id(
        db, {c.source_app_id for c in categories if c.source_app_id}
    )
    apps_by_category, usage_by_category = await _category_extras(db, {c.id for c in categories})
    out = [TagCategoryResponse.model_validate(c) for c in categories]
    for resp in out:
        resp.source_app_name = app_names.get(resp.source_app_id)
        resp.apps = apps_by_category.get(resp.id, [])
        resp.in_use = usage_by_category.get(resp.id, TagCategoryUsage())
    return TagCategoryListResponse(categories=out, total=len(out))


@router.get("/categories/active", response_model=TagCategoryListResponse)
async def list_active_categories(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Catégories actives avec valeurs fraîches (résolveur live → cache).

    Pour une catégorie M2M : fetch live auprès de la source (snapshot DB
    rafraîchi au passage), repli sur le cache/snapshot si injoignable ;
    `source_flag` reflète la fraîcheur ("live" | "cache" | "csv").
    """
    result = await db.execute(
        select(TagCategory).where(
            TagCategory.is_active == True,  # noqa: E712
            TagCategory.assignment == "user",  # R2 : les droits restent côté admin
        ).order_by(TagCategory.label)
    )
    categories = result.scalars().all()

    out: list[TagCategoryResponse] = []
    for cat in categories:
        values, flag = await _resolve_active_values(db, cat)
        resp = TagCategoryResponse.model_validate(cat)
        resp.values = values
        resp.source_flag = flag
        out.append(resp)

    app_names = await _app_names_by_id(
        db, {c.source_app_id for c in categories if c.source_app_id}
    )
    for resp in out:
        resp.source_app_name = app_names.get(resp.source_app_id)

    return TagCategoryListResponse(categories=out, total=len(out))


@router.post("/categories", response_model=TagCategoryResponse, status_code=201)
async def create_category(
    data: TagCategoryCreate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(get_current_admin),
):
    existing = await db.execute(
        select(TagCategory).where(TagCategory.slug == data.slug)
    )
    if existing.scalar_one_or_none():
        raise HTTPException(status_code=409, detail=f"Le slug '{data.slug}' existe déjà")

    if data.source == "m2m" and data.source_app_id:
        app_result = await db.execute(
            select(Application).where(Application.id == data.source_app_id)
        )
        if not app_result.scalar_one_or_none():
            raise HTTPException(status_code=400, detail="Application source introuvable")

    # « Applications concernées » : identifiants inconnus → 400 (même règle que source_app_id).
    apps: list[Application] = []
    if data.app_ids:
        apps_result = await db.execute(
            select(Application).where(Application.id.in_(set(data.app_ids)))
        )
        apps = list(apps_result.scalars().all())
        unknown = sorted(set(data.app_ids) - {a.id for a in apps})
        if unknown:
            raise HTTPException(
                status_code=400,
                detail=f"Applications introuvables : {', '.join(str(i) for i in unknown)}",
            )

    # R1 : un droit est forcé cumulable, sans secteur principal (côté serveur).
    is_admin_assignment = data.assignment == "admin"
    category = TagCategory(
        slug=data.slug,
        label=data.label,
        is_multiple=True if is_admin_assignment else data.is_multiple,
        source=data.source,
        source_app_id=data.source_app_id,
        m2m_endpoint=data.m2m_endpoint,
        values=data.values,
        primary_enabled=False if is_admin_assignment else data.primary_enabled,
        onboarding_optional=data.onboarding_optional,
        assignment=data.assignment,
    )
    db.add(category)
    await db.flush()  # category.id disponible pour les liaisons

    if apps:
        # Écriture directe via la table d'association : la relation
        # TagCategory.category_apps est en lazy="raise" (pas d'assignation).
        for app in apps:
            db.add(TagCategoryApp(category_id=category.id, app_id=app.id))
        await log_action(
            db, admin.id, "category_apps",
            target=category.slug,
            details=f"Applications concernées : {', '.join(a.slug for a in apps)}",
            request=request,
        )
    if is_admin_assignment:
        await log_action(
            db, admin.id, "category_assignment",
            target=category.slug,
            details="Catégorie créée avec l'attribution Droit",
            request=request,
        )
    await db.commit()
    await db.refresh(category)

    _invalidate_values_cache(category.id)

    notify_event("tags_updated", {"action": "category_created", "slug": category.slug})

    response = TagCategoryResponse.model_validate(category)
    apps_by_category, usage_by_category = await _category_extras(db, {category.id})
    response.apps = apps_by_category.get(category.id, [])
    response.in_use = usage_by_category.get(category.id, TagCategoryUsage())
    return response


@router.patch("/categories/{slug}", response_model=TagCategoryResponse)
async def update_category(
    slug: str,
    data: TagCategoryUpdate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(get_current_admin),
):
    category = await _get_category_or_404(db, slug)

    # R3 : l'attribution est figée dès que la catégorie sert (user_tags ou groupes).
    assignment_changed = data.assignment is not None and data.assignment != category.assignment
    if assignment_changed:
        _, usage = await _category_extras(db, {category.id})
        current_usage = usage.get(category.id, TagCategoryUsage())
        if current_usage.users > 0 or current_usage.groups > 0:
            raise HTTPException(
                status_code=409,
                detail="Attribution non modifiable : cette catégorie est utilisée",
            )

    # « Applications concernées » : validation avant toute mutation (400 si inconnu).
    apps: list[Application] = []
    if data.app_ids is not None:
        if data.app_ids:
            apps_result = await db.execute(
                select(Application).where(Application.id.in_(set(data.app_ids)))
            )
            apps = list(apps_result.scalars().all())
            unknown = sorted(set(data.app_ids) - {a.id for a in apps})
            if unknown:
                raise HTTPException(
                    status_code=400,
                    detail=f"Applications introuvables : {', '.join(str(i) for i in unknown)}",
                )

    if data.label is not None:
        category.label = data.label
    if data.is_multiple is not None:
        category.is_multiple = data.is_multiple
    if data.values is not None:
        category.values = data.values
    if data.is_active is not None:
        category.is_active = data.is_active
    if data.m2m_endpoint is not None:
        category.m2m_endpoint = data.m2m_endpoint
    if data.primary_enabled is not None:
        category.primary_enabled = data.primary_enabled
    if data.onboarding_optional is not None:
        category.onboarding_optional = data.onboarding_optional

    # Bascule de source (ex. csv → m2m depuis la modale admin, bouton
    # « Synchroniser depuis l'application ») : valider l'app source.
    if data.source is not None:
        if data.source == "m2m":
            target_app_id = data.source_app_id or category.source_app_id
            if target_app_id is None:
                raise HTTPException(
                    status_code=400,
                    detail="source_app_id est requis quand source=m2m",
                )
            app_result = await db.execute(
                select(Application).where(Application.id == target_app_id)
            )
            if not app_result.scalar_one_or_none():
                raise HTTPException(
                    status_code=400, detail="Application source introuvable"
                )
            category.source = "m2m"
            category.source_app_id = target_app_id
        else:
            category.source = "csv"
    elif data.source_app_id is not None:
        category.source_app_id = data.source_app_id

    # Attribution (audit référençant l'ancien état).
    if assignment_changed:
        previous_assignment = category.assignment
        category.assignment = data.assignment
        await log_action(
            db, admin.id, "category_assignment",
            target=category.slug,
            details=f"{previous_assignment} → {data.assignment}",
            request=request,
        )

    # R1 : un droit reste cumulable et sans ★, quoi qu'envoie le client.
    # Appliqué sur l'état FINAL (après bascule d'attribution) : basculer
    # Droit→Libre + demander Unique/★ dans la MÊME sauvegarde doit prendre
    # en une fois (bug 2026-11-29 : la force sur l'ancien état écrasait la
    # demande et imposait une double sauvegarde).
    if category.assignment == "admin":
        category.is_multiple = True
        category.primary_enabled = False

    # « Applications concernées » : remplacement complet des liaisons.
    if data.app_ids is not None:
        # Écriture directe via la table d'association (relation en lazy="raise").
        await db.execute(
            delete(TagCategoryApp).where(TagCategoryApp.category_id == category.id)
        )
        for app in apps:
            db.add(TagCategoryApp(category_id=category.id, app_id=app.id))
        details = (
            f"Applications concernées : {', '.join(a.slug for a in apps)}"
            if apps else "Applications concernées : aucune"
        )
        await log_action(
            db, admin.id, "category_apps",
            target=category.slug,
            details=details,
            request=request,
        )

    await db.commit()
    await db.refresh(category)

    _invalidate_values_cache(category.id)

    notify_event("tags_updated", {"action": "category_updated", "slug": slug})

    response = TagCategoryResponse.model_validate(category)
    apps_by_category, usage_by_category = await _category_extras(db, {category.id})
    response.apps = apps_by_category.get(category.id, [])
    response.in_use = usage_by_category.get(category.id, TagCategoryUsage())
    return response


@router.delete("/categories/{slug}", status_code=204)
async def delete_category(
    slug: str,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(get_current_admin),
):
    category = await _get_category_or_404(db, slug)
    await db.delete(category)
    await db.commit()

    notify_event("tags_updated", {"action": "category_deleted", "slug": slug})


@router.post("/categories/{slug}/import-csv", response_model=TagCategoryResponse)
async def import_csv(
    slug: str,
    file: UploadFile = File(...),
    mode: str = Query("replace", pattern=r"^(replace|merge)$"),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(get_current_admin),
):
    category = await _get_category_or_404(db, slug)

    content = await file.read()
    text = content.decode("utf-8-sig").strip()
    new_values = [line.strip() for line in text.splitlines() if line.strip()]

    if not new_values:
        raise HTTPException(status_code=400, detail="Le fichier CSV est vide")

    if mode == "replace":
        category.values = new_values
    else:
        existing = set(category.values or [])
        for v in new_values:
            existing.add(v)
        category.values = sorted(existing)

    await db.commit()
    await db.refresh(category)

    _invalidate_values_cache(category.id)

    notify_event("tags_updated", {"action": "category_csv_import", "slug": slug})

    return TagCategoryResponse.model_validate(category)


@router.post("/categories/{slug}/import-m2m", response_model=TagCategoryResponse)
async def import_m2m(
    slug: str,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(get_current_admin),
):
    category = await _get_category_or_404(db, slug)

    if category.source != "m2m" or not category.source_app_id:
        raise HTTPException(status_code=400, detail="Cette catégorie n'est pas configurée en source M2M")

    app_result = await db.execute(
        select(Application).where(Application.id == category.source_app_id)
    )
    source_app = app_result.scalar_one_or_none()
    if not source_app or not source_app.api_url:
        raise HTTPException(status_code=502, detail="Application source introuvable ou sans api_url")

    import httpx
    try:
        target_url = f"{source_app.api_url.rstrip('/')}{(category.m2m_endpoint or '/api/tags/export')}"
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.get(
                target_url,
                headers=_m2m_headers(source_app.slug),
            )
            if response.status_code != 200:
                raise HTTPException(
                    status_code=502,
                    detail=f"L'app source a retourné {response.status_code}"
                )
            exported = response.json()
            # Formats tolérés : liste directe, ou objet {"values": [...]}
            # (format des routes /api/hub/data/values des apps du socle)
            if isinstance(exported, dict) and isinstance(exported.get("values"), list):
                exported_values = exported["values"]
            elif isinstance(exported, list):
                exported_values = exported
            else:
                raise HTTPException(
                    status_code=502,
                    detail="Format de réponse M2M invalide (attendu: liste ou {values: [...]})"
                )
            category.values = [str(v) for v in exported_values]
    except httpx.RequestError as e:
        raise HTTPException(
            status_code=502,
            detail=(
                f"Application source injoignable ({target_url}) — "
                f"vérifie qu'elle est déployée et démarrée"
            ),
        )

    await db.commit()
    await db.refresh(category)

    _invalidate_values_cache(category.id)

    notify_event("tags_updated", {"action": "category_m2m_import", "slug": slug})

    return TagCategoryResponse.model_validate(category)


# ─── User endpoints ────────────────────────────────────────────────


async def _compute_onboarding_reason(db: AsyncSession, user_id: int) -> str | None:
    """Raison d'affichage de la modale de préférences, évaluée serveur (spéc §5).

    Priorités : newcat → primary_lost → primary_missing → onboarding → None.
    L'évaluation utilise le résolveur live→cache pour la validité de la
    primaire (aucune logique de décision côté client).
    """
    result = await db.execute(
        select(TagCategory)
        .where(
            TagCategory.is_active == True,  # noqa: E712
            TagCategory.assignment == "user",  # R2 : l'onboarding ignore les droits
        )
        .order_by(TagCategory.label)
    )
    active_cats = result.scalars().all()
    seen = set(await _get_user_seen(db, user_id))
    cats_by_slug = {c.slug: c for c in active_cats}

    # 1. newcat : catégories actives jamais présentées (ack) — hors optionnelles
    #    (spec 2026-11-29 : une optionnelle ne nag personne).
    if any(c.slug not in seen for c in active_cats if not c.onboarding_optional):
        return "newcat"

    tags = await _get_user_tags(db, user_id)
    primary = await _get_user_primary(db, user_id)

    # 2. primary_lost : primaire stockée dont la valeur n'existe plus dans
    #    les valeurs actives de la source (résolveur live → cache).
    for slug, value in primary.items():
        cat = cats_by_slug.get(slug)
        if cat is None:
            return "primary_lost"
        values, _ = await _resolve_active_values(db, cat)
        if value not in values:
            return "primary_lost"

    # 3. primary_missing : catégorie primary_enabled avec tags posés, sans primaire.
    for cat in active_cats:
        if cat.primary_enabled and tags.get(cat.slug) and cat.slug not in primary:
            return "primary_missing"

    # 4. onboarding : aucune valeur dans une catégorie obligatoire (les
    #    optionnelles ne nagent pas — spec 2026-11-29). Garde `mandatory` :
    #    s'il n'existe AUCUNE catégorie obligatoire, personne n'a à être nagé,
    #    même sans choix (any([]) serait sinon faux et déclencherait
    #    « onboarding » à tort).
    mandatory = [c for c in active_cats if not c.onboarding_optional]
    if mandatory and not any(tags.get(c.slug) for c in mandatory):
        return "onboarding"

    return None


@router.get("/my", response_model=UserTagsResponse)
async def get_my_tags(
    with_reason: bool = Query(False),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    tags = await _get_user_tags(db, current_user.id)
    primary = await _get_user_primary(db, current_user.id)
    seen = await _get_user_seen(db, current_user.id)
    reason = (
        await _compute_onboarding_reason(db, current_user.id)
        if with_reason
        else None
    )
    return UserTagsResponse(
        tags=tags, primary=primary, onboarding_reason=reason, seen_categories=seen
    )


@router.put("/my", response_model=UserTagsResponse)
async def update_my_tags(
    data: UserTagsUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    # Garde structurelle inchangée : une catégorie single-select n'accepte qu'une valeur.
    # R2 : seules les catégories libres sont modifiables par l'utilisateur —
    # une clé de droit envoyée à PUT /my est ignorée en silence (pas dans ignored).
    all_categories = await db.execute(
        select(TagCategory).where(
            TagCategory.is_active == True,  # noqa: E712
            TagCategory.assignment == "user",
        )
    )
    valid_categories = {c.slug: c for c in all_categories.scalars()}

    for slug, selected_values in data.tags.items():
        cat = valid_categories.get(slug)
        if cat is not None and not cat.is_multiple and len(selected_values) > 1:
            raise HTTPException(
                status_code=400,
                detail=f"La catégorie '{slug}' n'accepte qu'une seule valeur"
            )

    # Validation primaire — seul cas 400 métier avec la garde single-select :
    # (a) la valeur doit figurer dans tags[slug] du même payload,
    # (b) la catégorie doit être primary_enabled.
    if data.primary:
        for slug, value in data.primary.items():
            if value is None:
                continue  # suppression explicite : rien à valider
            cat = valid_categories.get(slug)
            if cat is None or not cat.primary_enabled:
                raise HTTPException(
                    status_code=400,
                    detail=f"La catégorie '{slug}' n'accepte pas de secteur principal"
                )
            if slug not in data.tags or value not in data.tags[slug]:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"Le secteur principal '{value}' doit faire partie des "
                        f"valeurs cochées pour '{slug}'"
                    )
                )

    # Upsert diff : valeurs inconnues filtrées dans `ignored`, catégories
    # inactives préservées (jamais de delete-all).
    stored, ignored = await _apply_user_tags(
        db, current_user.id, data.tags, valid_categories, data.primary
    )
    await db.commit()

    tags = await _get_user_tags(db, current_user.id)
    primary = await _get_user_primary(db, current_user.id)
    seen = await _get_user_seen(db, current_user.id)

    # Envoi ciblé : l'autosave ne concerne que son auteur (rafraîchit son jeton).
    await send_to_user(current_user.id, "tags_updated", {
        "action": "user_tags_changed",
        "user_id": current_user.id,
    })

    return UserTagsResponse(
        tags=tags, primary=primary, ignored=ignored, seen_categories=seen
    )


@router.post("/my/acknowledge", response_model=UserTagsAcknowledgeResponse)
async def acknowledge_my_tags(
    data: UserTagsAcknowledge,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Marque des catégories comme déjà présentées au user (popup ack). Idempotent."""
    if not data.categories:
        return UserTagsAcknowledgeResponse(acknowledged=[])

    result = await db.execute(
        select(TagCategory).where(
            TagCategory.slug.in_(data.categories), TagCategory.is_active == True
        )
    )
    cats = result.scalars().all()
    if not cats:
        return UserTagsAcknowledgeResponse(acknowledged=[])

    existing = await db.execute(
        select(UserTagSeen.category_id).where(UserTagSeen.user_id == current_user.id)
    )
    already_seen = {row[0] for row in existing.all()}

    inserted_slugs: list[str] = []
    for cat in cats:
        if cat.id in already_seen:
            inserted_slugs.append(cat.slug)
            continue
        db.add(UserTagSeen(user_id=current_user.id, category_id=cat.id))
        inserted_slugs.append(cat.slug)

    await db.commit()

    # Envoi ciblé : l'acquittement popup ne concerne que son auteur.
    await send_to_user(current_user.id, "tags_updated", {
        "action": "user_tag_ack",
        "user_id": current_user.id,
    })

    return UserTagsAcknowledgeResponse(acknowledged=inserted_slugs)


# ─── M2M endpoint (pour les apps) ──────────────────────────────────


@router.get("/user/{username}", response_model=UserTagsResponse)
async def get_user_tags_m2m(
    username: str,
    db: AsyncSession = Depends(get_db),
    entity: Union[User, ServiceAccount] = Depends(get_current_entity),
):
    """Fiche préférences d'un utilisateur (spec §10.1).

    Accès durci : soi-même, admin du Hub ou compte de service — sinon 403.
    Un non-admin qui se lit ne voit ni ses droits ni ses groupes :
    `tags` sans les catégories admin, `groups`/`inherited`/`effective` vides.
    """
    result = await db.execute(
        select(User)
        .options(selectinload(User.tags).selectinload(UserTag.category))
        .where(User.username == username)
    )
    user = result.scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=404, detail=f"Utilisateur '{username}' introuvable")

    is_service_account = isinstance(entity, ServiceAccount)
    is_admin = not is_service_account and entity.is_admin
    is_self = not is_service_account and entity.username == username
    if not (is_admin or is_self or is_service_account):
        raise HTTPException(
            status_code=403,
            detail="Accès réservé : soi-même, admin du Hub ou compte de service",
        )

    primary = await _get_user_primary(db, user.id)

    if is_self and not (is_admin or is_service_account):
        # Un non-admin se lit : préférences libres uniquement, pas de fiche complète.
        tags = await _get_user_tags(db, user.id)
        return UserTagsResponse(tags=tags, primary=primary)

    # Admin ou compte de service : fiche complète (ce que porte le jeton inclus).
    tags = await _get_user_tags(db, user.id, include_admin=True)
    groups = await get_user_group_slugs(db, user.id)
    inherited = await get_user_inherited_rights(db, user.id)
    effective = (await build_token_tags(db, user))["tags"]
    return UserTagsResponse(
        tags=tags, primary=primary, groups=groups, inherited=inherited, effective=effective
    )


# ─── Admin : gestion des préférences par utilisateur ──────────────


async def _split_user_tag_rows(
    db: AsyncSession, user_id: int
) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    """État des tags stockés d'un utilisateur, scindé en deux ensembles :
    (catégories libres, droits directs — catégories assignment='admin'),
    actifs uniquement. Sert au diff d'audit avant/après écriture."""
    result = await db.execute(
        select(UserTag)
        .options(selectinload(UserTag.category))
        .where(UserTag.user_id == user_id)
    )
    libre: dict[str, set[str]] = {}
    droits: dict[str, set[str]] = {}
    for ut in result.scalars():
        if not ut.category.is_active:
            continue
        target = droits if ut.category.assignment == "admin" else libre
        target.setdefault(ut.category.slug, set()).add(ut.value)
    return libre, droits


def _format_tag_diff(
    before: dict[str, set[str]], after: dict[str, set[str]]
) -> str | None:
    """Diff lisible pour l'audit : « slug: +v1, -v2 » par catégorie modifiée."""
    parts: list[str] = []
    for slug in sorted(set(before) | set(after)):
        old, new = before.get(slug, set()), after.get(slug, set())
        if old == new:
            continue
        changes: list[str] = []
        added = sorted(new - old)
        removed = sorted(old - new)
        if added:
            changes.append(f"+ {', '.join(added)}")
        if removed:
            changes.append(f"- {', '.join(removed)}")
        parts.append(f"{slug} : {' ; '.join(changes)}")
    return " | ".join(parts) if parts else None


@router.get("/users")
async def list_users_with_tags(
    db: AsyncSession = Depends(get_db),
    _: User = Depends(get_current_admin),
):
    """Liste tous les utilisateurs avec leurs préférences actuelles."""
    result = await db.execute(
        select(User)
        .options(selectinload(User.tags).selectinload(UserTag.category))
        .order_by(User.username)
    )
    users = result.scalars().all()

    # Primaires de TOUS les users en une seule requête (pas de N+1), avec les
    # mêmes filtres que _get_user_primary / claims JWT (actif + primary_enabled).
    primary_rows = await db.execute(
        select(UserTag.user_id, TagCategory.slug, UserTag.value)
        .join(TagCategory, UserTag.category_id == TagCategory.id)
        .where(
            UserTag.is_primary == True,  # noqa: E712
            TagCategory.is_active == True,  # noqa: E712
            TagCategory.primary_enabled == True,  # noqa: E712
        )
    )
    primary_by_user: dict[int, dict[str, str]] = {}
    for user_id, slug, value in primary_rows.all():
        primary_by_user.setdefault(user_id, {})[slug] = value

    # Groupes de TOUS les users en une seule requête (pas de N+1).
    group_rows = await db.execute(
        select(UserGroupMember.user_id, UserGroup.slug)
        .join(UserGroup, UserGroup.id == UserGroupMember.group_id)
        .order_by(UserGroup.slug)
    )
    groups_by_user: dict[int, list[str]] = {}
    for user_id, group_slug in group_rows.all():
        groups_by_user.setdefault(user_id, []).append(group_slug)

    out = []
    for u in users:
        tags: dict[str, list[str]] = {}
        for ut in u.tags:
            if ut.category.is_active:
                tags.setdefault(ut.category.slug, []).append(ut.value)
        full_name = " ".join(part for part in (u.prenom, u.nom) if part) or None
        out.append({
            "id": u.id,
            "username": u.username,
            "full_name": full_name,
            "tags": tags,
            "primary": primary_by_user.get(u.id, {}),
            "groups": groups_by_user.get(u.id, []),
        })
    return out


@router.put("/user/{username}", response_model=UserTagsResponse)
async def set_user_tags(
    username: str,
    data: UserTagsUpdate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(get_current_admin),
):
    """Admin définit les préférences d'un utilisateur (mêmes règles que PUT /my)."""
    result = await db.execute(select(User).where(User.username == username))
    user = result.scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=404, detail=f"Utilisateur '{username}' introuvable")

    all_categories = await db.execute(
        select(TagCategory).where(TagCategory.is_active == True)
    )
    valid_categories = {c.slug: c for c in all_categories.scalars()}

    # Garde structurelle : single-select.
    for slug, selected_values in data.tags.items():
        cat = valid_categories.get(slug)
        if cat is not None and not cat.is_multiple and len(selected_values) > 1:
            raise HTTPException(
                status_code=400,
                detail=f"La catégorie '{slug}' n'accepte qu'une seule valeur"
            )

    # Validation primaire — seul cas 400 métier (mêmes règles que PUT /my).
    if data.primary:
        for slug, value in data.primary.items():
            if value is None:
                continue
            cat = valid_categories.get(slug)
            if cat is None or not cat.primary_enabled:
                raise HTTPException(
                    status_code=400,
                    detail=f"La catégorie '{slug}' n'accepte pas de secteur principal"
                )
            if slug not in data.tags or value not in data.tags[slug]:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"Le secteur principal '{value}' doit faire partie des "
                        f"valeurs cochées pour '{slug}'"
                    )
                )

    # Groupes : fourni = remplacement complet des appartenances (400 si slug inconnu).
    groups_added: list[str] = []
    groups_removed: list[str] = []
    if data.groups is not None:
        before_groups = set(await get_user_group_slugs(db, user.id))
        wanted = list(dict.fromkeys(data.groups))
        known_groups = (
            (await db.execute(select(UserGroup).where(UserGroup.slug.in_(wanted)))).scalars().all()
            if wanted else []
        )
        by_slug = {g.slug: g for g in known_groups}
        unknown = [s for s in wanted if s not in by_slug]
        if unknown:
            raise HTTPException(
                status_code=400,
                detail=f"Groupes inconnus : {', '.join(unknown)}",
            )
        current_members = (
            (await db.execute(
                select(UserGroupMember).where(UserGroupMember.user_id == user.id)
            )).scalars().all()
        )
        current_by_gid = {m.group_id: m for m in current_members}
        wanted_gids = {by_slug[s].id for s in wanted}
        for gid, member in current_by_gid.items():
            if gid not in wanted_gids:
                await db.delete(member)
        for gid in wanted_gids - set(current_by_gid):
            db.add(UserGroupMember(group_id=gid, user_id=user.id))
        wanted_slugs = set(wanted)
        groups_added = sorted(wanted_slugs - before_groups)
        groups_removed = sorted(before_groups - wanted_slugs)

    # État avant écriture (diff d'audit : préférences libres vs droits directs).
    before_libre, before_droits = await _split_user_tag_rows(db, user.id)

    # Remplacement complet côté admin : les catégories actives connues absentes
    # du payload sont vidées (les lignes sur catégories inactives ou inconnues
    # restent préservées, comme pour PUT /my).
    mentioned = set(data.tags.keys())
    absent_ids = [c.id for slug, c in valid_categories.items() if slug not in mentioned]
    if absent_ids:
        await db.execute(
            delete(UserTag).where(
                UserTag.user_id == user.id,
                UserTag.category_id.in_(absent_ids),
            )
        )

    # Upsert diff (fini le delete-all) : valeurs inconnues → ignored,
    # catégories inactives préservées.
    stored, ignored = await _apply_user_tags(
        db, user.id, data.tags, valid_categories, data.primary
    )

    # État après écriture, puis audit — une ligne par volet réellement modifié,
    # avant le commit (la route est responsable du commit).
    after_libre, after_droits = await _split_user_tag_rows(db, user.id)
    libre_diff = _format_tag_diff(before_libre, after_libre)
    if libre_diff:
        await log_action(
            db, admin.id, "user_tags",
            target=str(user.id), details=libre_diff, request=request,
        )
    droits_diff = _format_tag_diff(before_droits, after_droits)
    if droits_diff:
        await log_action(
            db, admin.id, "user_rights",
            target=str(user.id), details=droits_diff, request=request,
        )
    if groups_added or groups_removed:
        changes = []
        if groups_added:
            changes.append(f"+ {', '.join(groups_added)}")
        if groups_removed:
            changes.append(f"- {', '.join(groups_removed)}")
        await log_action(
            db, admin.id, "user_groups",
            target=str(user.id), details=" ; ".join(changes), request=request,
        )

    await db.commit()

    tags = await _get_user_tags(db, user.id)
    primary = await _get_user_primary(db, user.id)

    # Envoi ciblé : seul l'utilisateur modifié doit rafraîchir son jeton.
    await send_to_user(user.id, "tags_updated", {
        "action": "user_tags_changed",
        "user_id": user.id,
    })

    return UserTagsResponse(tags=tags, primary=primary, ignored=ignored)
