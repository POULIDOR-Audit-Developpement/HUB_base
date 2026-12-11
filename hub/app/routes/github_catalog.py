# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Catalogue GitHub : découverte et sélection visuelle de repos.

Endpoints admin-only sous /api/apps/github :
- GET  /repos          : liste le cache (0 appel GitHub) + already_integrated
- POST /repos/refresh  : synchronise le cache depuis GitHub (garde d'âge 30s)
- POST /prepare        : pré-remplit la création d'app depuis un repo
"""
from datetime import datetime, timezone
from typing import Optional

import httpx
import logging
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import get_current_admin
from app.config import get_settings
from app.database import get_db
from app.github_client import parse_github_url, load_db_token, slugify_repo
from app.hub_app_manifest import check_manifest, REASON_MISSING, REASON_UNVERIFIABLE
from app.manifest_scan import get_manifest_scan_status, start_manifest_scan
from app.models import AppSetting
from app.models import Application, GithubRepoCache, User, utcnow
from app.port_allocator import allocate_ports_for_app, PortPoolExhausted, SubnetPoolExhausted
from app.repo_access import check_repo_access
from app.schemas import (
    GithubRepo,
    GithubRepoListResponse,
    GithubRepoCheckAccessRequest,
    GithubRepoPrepareRequest,
    GithubRepoPrepareResponse,
    GithubRepoRefreshResponse,
    GithubManifestScanStatus,
    RepoAccessInfo,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/apps/github", tags=["github"])

REFRESH_MIN_AGE_SECONDS = 30
GITHUB_MAX_REPOS = 1000


def _iso(dt: Optional[datetime]) -> Optional[str]:
    return dt.isoformat() if dt else None


@router.get("/repos", response_model=GithubRepoListResponse)
async def list_github_repos(
    search: Optional[str] = Query(None),
    owner: Optional[str] = Query(None),
    include_forks: bool = Query(False),
    include_archived: bool = Query(False),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(get_current_admin),
):
    """Liste les repos GitHub depuis le cache (zéro appel GitHub).

    already_integrated est calculé en croisant clone_url avec git_repo_url
    des apps existantes (normalisation via (owner, repo)).
    """
    query = select(GithubRepoCache)
    if search:
        like = f"%{search.lower()}%"
        query = query.where(
            (GithubRepoCache.name.ilike(like)) | (GithubRepoCache.full_name.ilike(like))
        )
    if owner:
        query = query.where(GithubRepoCache.owner == owner)
    if not include_forks:
        query = query.where(GithubRepoCache.fork == False)  # noqa: E712
    if not include_archived:
        query = query.where(GithubRepoCache.archived == False)  # noqa: E712

    query = query.order_by(GithubRepoCache.updated_at_github.desc().nullslast())
    cached = (await db.execute(query)).scalars().all()

    apps = (await db.execute(select(Application))).scalars().all()
    integrated_keys = set()
    integrated_by_repo: dict[tuple[str, str], str] = {}
    app_slugs = set()
    for app in apps:
        parsed = parse_github_url(app.git_repo_url) if app.git_repo_url else None
        if parsed:
            integrated_keys.add(parsed)
            # Mémorise quelle app est liée (le slug de l'APP, pas celui dérivé
            # du repo) — consommé par « Voir l'app » (bug 2026-10-03).
            integrated_by_repo[parsed] = app.slug
        # Un slug d'app existant réserve aussi son repo (bug 2026-10-03 :
        # une app déployée manuellement sans git_repo_url laissait le repo
        # affiché « Dispo » puis 409 « slug déjà utilisé » à la création).
        if app.slug:
            app_slugs.add(app.slug)

    # fetched_at du cache GLOBAL : un filtrage sans résultat ne doit jamais
    # faire croire à « jamais synchronisé » (bug 2026-10-03).
    global_fetched = (await db.execute(
        select(func.max(GithubRepoCache.fetched_at))
    )).scalar()

    repos = []
    # Compteurs des repos masqués par le filtre certificat (spec 2026-11-16) :
    # inconnu (NULL) ≠ non certifié (False) — les deux sont masqués et comptés
    # dans hidden_uncertified_count (invalidées + inconnues), avec le détail
    # par raison pour les invalidées et un compteur séparé pour l'inconnu
    # (l'inconnu sera levé par le scan, ce n'est pas une régression).
    hidden_uncertified_count = 0
    hidden_breakdown: dict[str, int] = {}
    hidden_unchecked_count = 0
    for c in cached:
        parsed = parse_github_url(c.clone_url)
        already = parsed in integrated_keys if parsed else False
        integrated_app_slug = integrated_by_repo.get(parsed) if parsed else None
        if not already:
            derived = slugify_repo(c.name)
            if derived in app_slugs:
                already = True
                integrated_app_slug = derived
        # Règle d'affichage : visible ⟺ certifiée (manifest_valid is True)
        # OU déjà intégrée. Les masquées sont comptées puis exclues.
        if not already and c.manifest_valid is not True:
            if c.manifest_valid is False:
                reason = c.manifest_reason or REASON_MISSING
                hidden_breakdown[reason] = hidden_breakdown.get(reason, 0) + 1
            else:
                hidden_unchecked_count += 1
            hidden_uncertified_count += 1
            continue
        repos.append(GithubRepo(
            name=c.name,
            full_name=c.full_name,
            owner=c.owner,
            html_url=c.html_url,
            git_url=c.clone_url,
            description=c.description,
            default_branch=c.default_branch,
            fork=c.fork,
            archived=c.archived,
            private=c.private,
            updated_at=_iso(c.updated_at_github),
            already_integrated=already,
            integrated_app_slug=integrated_app_slug,
            manifest_valid=c.manifest_valid,
            manifest_slug=c.manifest_slug,
            manifest_name=c.manifest_name,
            manifest_reason=c.manifest_reason,
            manifest_checked_at=_iso(c.manifest_checked_at),
        ))

    fetched_at = global_fetched
    token_configured = bool(get_settings().github_token or await load_db_token(db))

    # Moniteur de vivacité (github_token_monitor) : dernier résultat connu
    from app.github_token_monitor import LAST_CHECK_KEY, LAST_RESULT_KEY

    async def _setting(key: str):
        row = await db.get(AppSetting, key)
        return row.value if row else None

    last_result = await _setting(LAST_RESULT_KEY)
    token_valid = (last_result == "valid") if last_result in ("valid", "invalid") else None
    return GithubRepoListResponse(
        repos=repos,
        total=len(repos),
        fetched_at=_iso(fetched_at),
        token_configured=token_configured,
        token_valid=token_valid,
        token_last_checked=await _setting(LAST_CHECK_KEY),
        hidden_uncertified_count=hidden_uncertified_count,
        hidden_breakdown=hidden_breakdown,
        hidden_unchecked_count=hidden_unchecked_count,
    )


def _parse_link_next(link_header: str) -> Optional[str]:
    """Extrait l'URL 'rel="next"' du header Link de GitHub."""
    if not link_header:
        return None
    for part in link_header.split(","):
        if 'rel="next"' in part:
            return part.split(">")[0].split("<")[1] if "<" in part else None
    return None


def _parse_iso(s: str) -> Optional[datetime]:
    """Parse une date ISO GitHub (ex: 2026-07-20T00:00:00Z) en datetime naïf UTC.

    GitHub renvoie des dates avec 'Z' (UTC). On retourne un datetime naïf
    (tzinfo=None) pour rester cohérent avec le helper utcnow() du codebase
    et les colonnes DateTime (sans timezone=True).
    """
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).replace(tzinfo=None)
    except Exception:
        return None


@router.post("/repos/refresh", response_model=GithubRepoRefreshResponse)
async def refresh_github_repos(
    db: AsyncSession = Depends(get_db),
    _: User = Depends(get_current_admin),
):
    """Synchronise le cache depuis GitHub (/user/repos paginé).

    - Garde d'âge 30s : skip si fetched_at récent.
    - Vérifie le token d'abord ; si absent → error, 0 appel.
    - Sur erreur HTTP/réseau → error, cache inchangé (JAMAIS vidé).
    """
    settings = get_settings()
    token = settings.github_token or await load_db_token(db)
    token_configured = bool(token)

    latest = (await db.execute(
        select(GithubRepoCache).order_by(GithubRepoCache.fetched_at.desc()).limit(1)
    )).scalar_one_or_none()
    if latest and latest.fetched_at:
        age = (utcnow() - latest.fetched_at).total_seconds()
        if age < REFRESH_MIN_AGE_SECONDS:
            return GithubRepoRefreshResponse(
                synced=0, total=0, fetched_at=_iso(latest.fetched_at),
                token_configured=token_configured, skipped=True,
            )

    if not token_configured:
        return GithubRepoRefreshResponse(
            synced=0, total=0, fetched_at=_iso(latest.fetched_at if latest else None) or "",
            token_configured=False, error="Aucun token GitHub configuré",
        )

    headers = {"Accept": "application/vnd.github+json", "Authorization": f"Bearer {token}"}
    all_repos = []
    url = "https://api.github.com/user/repos?affiliation=owner,organization_member&per_page=100&sort=updated&direction=desc"
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(15)) as client:
            while url and len(all_repos) < GITHUB_MAX_REPOS:
                resp = await client.get(url, headers=headers)
                if resp.status_code == 403 and resp.headers.get("X-RateLimit-Remaining") == "0":
                    reset = int(resp.headers.get("X-RateLimit-Reset", "0"))
                    when = datetime.fromtimestamp(reset, tz=timezone.utc).strftime("%H:%M") if reset else "bientôt"
                    return GithubRepoRefreshResponse(
                        synced=0, total=0,
                        fetched_at=_iso(latest.fetched_at if latest else None) or "",
                        token_configured=True,
                        error=f"Rate limit GitHub atteint, réessayez vers {when}",
                    )
                if resp.status_code == 401:
                    return GithubRepoRefreshResponse(
                        synced=0, total=0,
                        fetched_at=_iso(latest.fetched_at if latest else None) or "",
                        token_configured=True,
                        error="Token GitHub invalide ou expiré (401)",
                    )
                if resp.status_code >= 400:
                    return GithubRepoRefreshResponse(
                        synced=0, total=0,
                        fetched_at=_iso(latest.fetched_at if latest else None) or "",
                        token_configured=True,
                        error=f"GitHub a répondu {resp.status_code}",
                    )
                all_repos.extend(resp.json())
                url = _parse_link_next(resp.headers.get("Link", ""))
    except httpx.TimeoutException:
        return GithubRepoRefreshResponse(
            synced=0, total=0,
            fetched_at=_iso(latest.fetched_at if latest else None) or "",
            token_configured=True, error="GitHub inaccessible (timeout)",
        )
    except Exception as e:
        return GithubRepoRefreshResponse(
            synced=0, total=0,
            fetched_at=_iso(latest.fetched_at if latest else None) or "",
            token_configured=True, error=f"GitHub inaccessible ({e})",
        )

    now = utcnow()
    synced = 0
    for r in all_repos:
        repo_id = r.get("id")
        if repo_id is None:
            continue
        existing = (await db.execute(
            select(GithubRepoCache).where(GithubRepoCache.repo_id == repo_id)
        )).scalar_one_or_none()
        updated_str = r.get("updated_at")
        updated_dt = _parse_iso(updated_str) if updated_str else None
        if existing:
            existing.name = r.get("name", existing.name)
            existing.full_name = r.get("full_name", existing.full_name)
            existing.owner = (r.get("owner") or {}).get("login", existing.owner)
            existing.html_url = r.get("html_url", existing.html_url)
            existing.clone_url = r.get("clone_url", existing.clone_url)
            existing.description = r.get("description")
            existing.default_branch = r.get("default_branch")
            existing.fork = r.get("fork", False)
            existing.archived = r.get("archived", False)
            existing.private = r.get("private", False)
            existing.updated_at_github = updated_dt
            existing.fetched_at = now
        else:
            db.add(GithubRepoCache(
                repo_id=repo_id,
                name=r.get("name", ""),
                full_name=r.get("full_name", ""),
                owner=(r.get("owner") or {}).get("login", ""),
                html_url=r.get("html_url", ""),
                clone_url=r.get("clone_url", ""),
                description=r.get("description"),
                default_branch=r.get("default_branch"),
                fork=r.get("fork", False),
                archived=r.get("archived", False),
                private=r.get("private", False),
                updated_at_github=updated_dt,
                fetched_at=now,
            ))
        synced += 1
    await db.commit()

    # Scan de fond des manifestes (NON bloquant) : déclenché juste après
    # l'upsert du cache. Le refresh ne doit JAMAIS échouer à cause du scan.
    try:
        start_manifest_scan()
    except Exception:
        logger.exception(
            "Déclenchement du scan des manifestes échoué (non bloquant)"
        )

    return GithubRepoRefreshResponse(
        synced=synced, total=synced, fetched_at=_iso(now),
        token_configured=True, error=None,
    )


@router.get("/repos/manifest-scan", response_model=GithubManifestScanStatus)
async def get_manifest_scan_status_route(
    _: User = Depends(get_current_admin),
):
    """État live du scan de certification en arrière-plan (polling admin).

    Renvoie une copie de l'état module-level (datetimes convertis en ISO,
    ou None avant le premier scan / tant que le scan n'est pas fini).
    """
    return GithubManifestScanStatus(**get_manifest_scan_status())


@router.post("/prepare", response_model=GithubRepoPrepareResponse)
async def prepare_app_from_repo(
    payload: GithubRepoPrepareRequest,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(get_current_admin),
):
    """Prépare la création d'une app depuis un repo GitHub du cache.

    1. trouve le repo dans le cache (404 sinon)
    2. revalide le certificat hub-app.yaml en LIVE (422 sinon) ; slug =
       slug du manifeste (fallback slugify(repo.name)) ; 409 si déjà pris
    3. alloue ports via allocate_ports_for_app (idempotent) ; 409 si pool saturé

    L'allocation est une RÉSERVATION : sans création d'app dans le délai
    PORT_RESERVATION_TTL_MINUTES (défaut 30 min), elle expire et les ports/
    sous-réseau redeviennent attribuables (bug 2026-10-05 : chaque « Ajouter »
    abandonné fuyait définitivement ses ports).
    """
    cached = (await db.execute(
        select(GithubRepoCache).where(GithubRepoCache.full_name == payload.repo_full_name)
    )).scalar_one_or_none()
    if not cached:
        raise HTTPException(
            status_code=404,
            detail=f"Repo '{payload.repo_full_name}' non trouvé dans le cache. Synchronisez d'abord.",
        )

    # Porte de certification (spec 2026-11-16) : revalidation LIVE du
    # manifeste `hub-app.yaml` sur la branche par défaut, AVANT toute
    # réservation de ports. Branche inconnue → certificat invérifiable
    # (refus immédiat, zéro appel réseau) ; certificat absent/invalide →
    # 422 avec reason_key (le formulaire affiche le motif exact).
    if not cached.default_branch:
        raise HTTPException(
            status_code=422,
            detail={
                "message": (
                    "Branche par défaut du dépôt inconnue — certificat "
                    "hub-app.yaml invérifiable. Resynchronisez le catalogue "
                    "puis réessayez."
                ),
                "reason_key": REASON_UNVERIFIABLE,
            },
        )
    result = await check_manifest(cached.owner, cached.name, cached.default_branch, db)
    if result.valid is None:
        # Inconnu ≠ non certifié (invariant fondateur, spec §3) : panne raw
        # GitHub / rate-limit → blocage avec le motif « invérifiable », pas
        # une décertification (« invalide : None » / reason_key null).
        # Dépôt inaccessible après 404 raw (sonde API 401/403/404) : le
        # message pointe vers le token — c'est la cause la plus probable.
        if result.reason_key == REASON_UNVERIFIABLE:
            message = (
                "Certification impossible à vérifier : accès GitHub refusé "
                "pour ce dépôt (token invalide ou dépôt inaccessible). "
                "Renouvelez le token depuis la vue Apps GitHub puis réessayez."
            )
        else:
            message = (
                "GitHub raw injoignable — certificat invérifiable, "
                "réessayez ou resynchronisez."
            )
        raise HTTPException(
            status_code=422,
            detail={
                "message": message,
                "reason_key": REASON_UNVERIFIABLE,
            },
        )
    elif result.valid is not True:
        raise HTTPException(
            status_code=422,
            detail={
                "message": f"Certificat hub-app.yaml invalide : {result.reason_key}",
                "reason_key": result.reason_key or REASON_MISSING,
            },
        )

    # Identité du manifeste prioritaire (metadata hub-app.yaml), fallback
    # historique : dérivation depuis le nom du repo.
    slug = result.slug or slugify_repo(cached.name)
    if not slug:
        raise HTTPException(status_code=400, detail=f"Slug dérivé vide pour le repo '{cached.name}'")
    prepared_name = result.name or cached.name

    existing_app = (await db.execute(
        select(Application).where(Application.slug == slug)
    )).scalar_one_or_none()
    if existing_app:
        raise HTTPException(
            status_code=409,
            detail=f"Slug '{slug}' déjà utilisé par une app existante",
        )

    host = get_settings().get_hub_host()
    try:
        alloc, reused = await allocate_ports_for_app(db, slug, host, get_settings())
    except PortPoolExhausted as e:
        raise HTTPException(status_code=409, detail=f"Pool de ports saturé : {e}")
    except SubnetPoolExhausted as e:
        raise HTTPException(status_code=409, detail=f"Pool de sous-réseaux saturé : {e}")

    # Préflight d'accès Git (non bloquant ici : le formulaire alerte tôt ;
    # la création, elle, re-vérifie côté serveur — spec 2026-09-17 §3.1)
    token = get_settings().github_token or await load_db_token(db)
    access = await check_repo_access(cached.clone_url, token)

    return GithubRepoPrepareResponse(
        slug=slug,
        name=prepared_name,
        git_repo_url=cached.clone_url,
        api_port=alloc.api_port,
        frontend_port=alloc.frontend_port,
        frontend_https_port=alloc.frontend_https_port,
        subnet=alloc.subnet,
        host=host,
        ports_reused=reused,
        repo_access=RepoAccessInfo(ok=access.ok, reason_key=access.reason_key, reason=access.reason),
    )


@router.post("/check-access", response_model=RepoAccessInfo)
async def check_repo_access_endpoint(
    payload: GithubRepoCheckAccessRequest,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(get_current_admin),
):
    """Vérifie l'accès Git d'un dépôt (repo du cache ou URL directe). Non bloquant."""
    url = payload.clone_url
    if not url and payload.repo_full_name:
        cached = (await db.execute(
            select(GithubRepoCache).where(GithubRepoCache.full_name == payload.repo_full_name)
        )).scalar_one_or_none()
        if not cached:
            raise HTTPException(
                status_code=404,
                detail=f"Repo '{payload.repo_full_name}' non trouvé dans le cache. Synchronisez d'abord.",
            )
        url = cached.clone_url
    if not url:
        raise HTTPException(status_code=400, detail="Fournir repo_full_name ou clone_url")

    token = get_settings().github_token or await load_db_token(db)
    result = await check_repo_access(url, token)
    return RepoAccessInfo(ok=result.ok, reason_key=result.reason_key, reason=result.reason)
