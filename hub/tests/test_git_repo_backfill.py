# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

import subprocess
from pathlib import Path

import pytest

from app.workshop_service import local_repo_origin_url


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
