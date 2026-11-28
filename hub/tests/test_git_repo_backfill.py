# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest
from sqlalchemy import select

from app.models import Application, ServiceAccount
from app.workshop_service import local_repo_origin_url
from tests.conftest import get_auth_header


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", "-c", "safe.directory=*", *args], cwd=cwd, check=True,
                   capture_output=True)


def _make_repo(root: Path, dir_name: str, origin: str, env_slug: str | None = None) -> Path:
    app_dir = root / dir_name
    app_dir.mkdir(parents=True)
    if env_slug:
        (app_dir / ".env").write_text(f"APP_SLUG={env_slug}\n")
    _git(app_dir, "init", "-q")
    _git(app_dir, "remote", "add", "origin", origin)
    return app_dir


@pytest.fixture
def apps_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr("app.workshop_service.get_apps_dir", lambda: tmp_path)
    return tmp_path


async def test_origin_url_https(apps_root: Path):
    _make_repo(apps_root, "mon-app", "https://github.com/owner/repo.git")
    assert await local_repo_origin_url("mon-app") == "https://github.com/owner/repo.git"


async def test_origin_url_scp_like_normalized(apps_root: Path):
    _make_repo(apps_root, "mon-app", "git@github.com:owner/repo.git")
    assert await local_repo_origin_url("mon-app") == "https://github.com/owner/repo.git"


async def test_non_github_origin_kept(apps_root: Path):
    _make_repo(apps_root, "mon-app", "https://gitlab.com/owner/repo.git")
    assert await local_repo_origin_url("mon-app") == "https://gitlab.com/owner/repo.git"


async def test_no_repo_returns_none(apps_root: Path):
    (apps_root / "mon-app").mkdir()
    assert await local_repo_origin_url("mon-app") is None


async def test_app_dir_resolved_by_env(apps_root: Path):
    # Le dossier ne porte PAS le nom du slug : résolution via .env APP_SLUG
    _make_repo(apps_root, "exemple-app", "https://github.com/owner/repo.git", env_slug="mon-app")
    assert await local_repo_origin_url("mon-app") == "https://github.com/owner/repo.git"


# ── Backfill au register (mirroir test_api_apps.py) ──
# POST /register exige une IP Docker (patch is_docker_network_ip) et écrit
# les credentials SA sur disque (patch SECRETS_DIR → tmp_path), mirroir
# test_register_idempotent_with_valid_token_keeps_secret (test_api_apps.py:804).
# async_session_maker est importé DANS chaque test : le conftest le re-patche
# par attribut module à chaque test (_patch_session_maker) — un import
# top-level binderait le maker réel, hors DB de test (pattern
# test_oidc_sub_emission.py / test_user_rename.py).


async def _register(client, tmp_path: Path, payload: dict, headers: dict | None = None):
    with patch("app.routes.apps.is_docker_network_ip", return_value=True), \
         patch("app.routes.service_accounts.SECRETS_DIR", tmp_path):
        return await client.post("/api/apps/register", json=payload, headers=headers)


async def test_register_new_app_backfills_git_url(client, apps_root: Path, tmp_path: Path):
    _make_repo(apps_root, "app-backfill", "https://github.com/owner/repo.git")
    resp = await _register(client, tmp_path, {
        "slug": "app-backfill", "api_port": 9101,
    })
    assert resp.status_code == 200, f"{resp.status_code}: {resp.text}"
    from app.database import async_session_maker
    async with async_session_maker() as db:
        row = (await db.execute(
            select(Application).where(Application.slug == "app-backfill")
        )).scalar_one()
        assert row.git_repo_url == "https://github.com/owner/repo.git"


async def test_register_existing_app_preserves_manual_url(
    client, async_session, apps_root: Path, tmp_path: Path
):
    # 1er register (création) : sans token, pattern mirroir
    # test_api_apps.py::_register_and_approve
    resp = await _register(client, tmp_path, {
        "slug": "app-manual", "api_port": 9102,
    })
    assert resp.status_code == 200, f"{resp.status_code}: {resp.text}"
    creds = resp.json()["credentials"]

    # Approbation simulée + SA activé (le mint client_credentials exige un SA actif)
    app_row = (await async_session.execute(
        select(Application).where(Application.slug == "app-manual")
    )).scalar_one()
    app_row.approval_status = "approved"
    app_row.is_active = True
    sa = (await async_session.execute(
        select(ServiceAccount).where(ServiceAccount.client_id == creds["client_id"])
    )).scalar_one()
    sa.is_active = True
    await async_session.commit()

    # URL saisie manuellement : doit rester intouchable au re-register
    app_row.git_repo_url = "https://github.com/manual/one.git"
    await async_session.commit()

    # Clone local portant une AUTRE origine : le backfill ne doit PAS l'écraser
    _make_repo(apps_root, "app-manual", "https://github.com/owner/other.git")

    # Mint M2M (mirroir test_api_apps.py::_mint)
    mint = await client.post("/api/auth/token", data={
        "grant_type": "client_credentials",
        "client_id": creds["client_id"],
        "client_secret": creds["client_secret"],
    })
    assert mint.status_code == 200, f"{mint.status_code}: {mint.text}"
    token = mint.json()["access_token"]

    # Re-register idempotent avec le jeton du SA propriétaire
    resp = await _register(client, tmp_path, {
        "slug": "app-manual", "api_port": 9102,
    }, headers={
        "X-Hub-Register-Idempotent": "1",
        "Authorization": f"Bearer {token}",
    })
    assert resp.status_code == 200, f"{resp.status_code}: {resp.text}"
    from app.database import async_session_maker
    async with async_session_maker() as db:
        row = (await db.execute(
            select(Application).where(Application.slug == "app-manual")
        )).scalar_one()
        assert row.git_repo_url == "https://github.com/manual/one.git"


async def test_register_without_local_repo_noop(client, apps_root: Path, tmp_path: Path):
    resp = await _register(client, tmp_path, {
        "slug": "app-noclone", "api_port": 9103,
    })
    assert resp.status_code == 200, f"{resp.status_code}: {resp.text}"
    from app.database import async_session_maker
    async with async_session_maker() as db:
        row = (await db.execute(
            select(Application).where(Application.slug == "app-noclone")
        )).scalar_one()
        assert row.git_repo_url is None


# ── Route admin bulk (POST /api/apps/sync-git-urls) ──
# En-têtes admin : le conftest n'expose pas de fixture admin_headers — mirroir
# test_api_apps.py : fixture admin_token + get_auth_header.


async def test_sync_git_urls_fills_missing_only(client, admin_token, apps_root: Path, tmp_path: Path):
    _make_repo(apps_root, "app-sync1", "https://github.com/owner/one.git")
    for slug, port in (("app-sync1", 9104), ("app-sync2", 9105)):
        resp = await _register(client, tmp_path, {"slug": slug, "api_port": port})
        assert resp.status_code == 200, f"{resp.status_code}: {resp.text}"
    from app.database import async_session_maker
    async with async_session_maker() as db:
        # État ciblé par la route bulk : app enregistrée AVANT la feature
        # (URL jamais backfillée) — le backfill au register (cf. Task 2)
        # aurait sinon déjà rempli app-sync1 ici, et il n'y aurait plus
        # rien à remplir (la route ne touche que les apps sans URL).
        row1 = (await db.execute(
            select(Application).where(Application.slug == "app-sync1")
        )).scalar_one()
        row1.git_repo_url = None
        row = (await db.execute(
            select(Application).where(Application.slug == "app-sync2")
        )).scalar_one()
        row.git_repo_url = "https://github.com/manual/two.git"
        await db.commit()

    resp = await client.post("/api/apps/sync-git-urls", headers=get_auth_header(admin_token))
    assert resp.status_code == 200
    body = resp.json()
    assert body["filled"] == 1
    assert body["slugs"] == ["app-sync1"]


async def test_sync_git_urls_without_clones(client, admin_token, apps_root: Path):
    resp = await client.post("/api/apps/sync-git-urls", headers=get_auth_header(admin_token))
    assert resp.status_code == 200
    assert resp.json()["filled"] == 0
