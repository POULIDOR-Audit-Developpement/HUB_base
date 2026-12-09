# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Tests des helpers partagés host_commands (livraison 3, tâche 9).

Corps déplacés sans changement depuis l'ancien moteur de déploiement (retiré
par la même
tâche) : le comportement est déjà couvert de bout en bout par les suites
consommatrices (test_workshop_service, test_network_config, test_repo_access,
toutes vertes sans modification) — ici, de petits tests directs : surface
publique exacte, args git d'auth, run_cmd sur de vraies micro-commandes,
wait_healthy avec un httpx factice, get_apps_dir.
"""
import asyncio
import base64
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

import app.host_commands as hc


def test_public_surface_is_the_extracted_api():
    """Les huit helpers extraits existent sous leur nom public — l'API du
    module, ni plus (l'ancien pipeline de déploiement est resté là où il
    était, supprimé)."""
    for name in ("DeployTimeout", "apply_env_values", "build_env_values",
                 "get_apps_dir", "get_github_token", "git_auth_args",
                 "run_cmd", "wait_healthy", "ENV_VARIANTS", "ENSURE_KEYS"):
        assert hasattr(hc, name), name


# ── git_auth_args ───────────────────────────────────────────────────────────


def test_git_auth_args_without_token_is_empty():
    assert hc.git_auth_args(None) == []
    assert hc.git_auth_args("") == []


def test_git_auth_args_encodes_token_in_extraheader_only():
    """Le token ne transite qu'en mémoire processus (extraheader encodé) :
    structure exacte des args, et aucune occurrence du token en clair."""
    args = hc.git_auth_args("tok-secret-123")
    basic = base64.b64encode(b"x-access-token:tok-secret-123").decode()
    assert args == ["-c", f"http.extraheader=Authorization: Basic {basic}"]
    assert "tok-secret-123" not in " ".join(args[:-1])


# ── run_cmd ─────────────────────────────────────────────────────────────────


async def test_run_cmd_captures_stdout():
    out = await hc.run_cmd(["echo", "parc"], Path("/tmp"), 10)
    assert out.strip() == "parc"


async def test_run_cmd_env_extra_overrides_inherited_env():
    out = await hc.run_cmd(["sh", "-c", "echo $HC_TEST_VAR"], Path("/tmp"), 10,
                           env_extra={"HC_TEST_VAR": "vrai"})
    assert out.strip() == "vrai"


async def test_run_cmd_env_base_replaces_inherited_env(monkeypatch):
    """env_base REMPLACE l'env hérité (os.environ) — c'est ce qui empêche de
    fuiter l'env du conteneur hub dans les apps. Une variable posée dans
    os.environ n'atteint pas l'enfant quand env_base est fourni (PATH absent
    est réinventé par le shell lui-même : on éprouve avec une variable qu'il
    n'invente pas)."""
    monkeypatch.setenv("HC_LEAKED", "hub")
    out = await hc.run_cmd(["sh", "-c", "echo [$HC_SET][$HC_LEAKED]"],
                           Path("/tmp"), 10,
                           env_extra={"HC_SET": "seul"},
                           env_base={"HC_BASE": "1"})
    assert out.strip() == "[seul][]"


async def test_run_cmd_failing_command_raises_runtime_error_with_output():
    with pytest.raises(RuntimeError) as excinfo:
        await hc.run_cmd(["sh", "-c", "echo constat; exit 3"], Path("/tmp"), 10)
    message = str(excinfo.value)
    assert "3" in message and "constat" in message


async def test_run_cmd_timeout_raises_deploy_timeout():
    with pytest.raises(hc.DeployTimeout):
        await hc.run_cmd(["sleep", "5"], Path("/tmp"), 1)


# ── build_env_values (couverture restaurée du test mort test_app_deploy.py) ─


def test_build_env_values_canonical_values():
    """Les valeurs décisionnelles canoniques injectées à chaque déploiement :
    clés attendues, ports en chaînes, HTTPS du frontend = frontend + 1, app
    colocalisée (APP_HOST vide)."""
    vals = hc.build_env_values(slug="exemple-app", api_port=9002,
                               frontend_port=4204, hub_host="192.0.2.10")
    assert vals["APP_SLUG"] == "exemple-app"
    assert vals["API_PORT"] == "9002"
    assert vals["FRONTEND_PORT"] == "4204"
    assert vals["FRONTEND_HTTPS_PORT"] == "4205"
    assert vals["HUB_HOST"] == "192.0.2.10"
    assert vals["APP_HOST"] == ""


def test_build_env_values_forces_hub_http():
    """INVARIANT du parc : le port API du HUB est HTTP (HTTPS au frontend)
    → HUB_HTTPS_ENABLED forcé à « false », quelle que soit l'app déployée."""
    vals = hc.build_env_values(slug="x", api_port=9000, frontend_port=4200,
                               hub_host="192.0.2.10")
    assert vals["HUB_HTTPS_ENABLED"] == "false"


def test_build_env_values_covers_the_ensured_keys():
    """Toutes les clés décisionnelles garanties dans le .env final
    (`ENSURE_KEYS`) sauf celles déduites sont rendues par `build_env_values` :
    aucune clé canonique ne peut disparaître du contrat sans casser un test
    vivant (l'invariant HUB_HTTPS_ENABLED=false n'a plus d'autre défenseur)."""
    vals = hc.build_env_values(slug="x", api_port=9000, frontend_port=4200,
                               hub_host="192.0.2.10")
    for key in ("APP_SLUG", "API_PORT", "FRONTEND_PORT", "HUB_HOST",
                "APP_HOST", "HUB_HTTPS_ENABLED"):
        assert key in vals, key


# ── wait_healthy ────────────────────────────────────────────────────────────


class _FakeHealth:
    """httpx.AsyncClient simulé : statuts scriptés (ou exceptions), l'URL de
    chaque GET est notée ; sans réponse scriptée restante, répond 200."""

    def __init__(self, script, default=200):
        self._queue = list(script)
        self._default = default
        self.urls = []

    class _Response:
        def __init__(self, status_code):
            self.status_code = status_code

    def __call__(self, **_kwargs):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, url):
        self.urls.append(url)
        item = self._queue.pop(0) if self._queue else self._default
        if isinstance(item, Exception):
            raise item
        return self._Response(item)


def _patch_clock(monkeypatch, settings_host="hub-test"):
    """get_settings factice + sommeil instantané (le vrai attend 3 s par
    tour) — seul l'enchaînement des essais est éprouvé ici."""

    async def _instant_sleep(_seconds=None):
        return None

    monkeypatch.setattr(hc, "get_settings",
                        lambda: SimpleNamespace(get_hub_host=lambda: settings_host))
    monkeypatch.setattr(asyncio, "sleep", _instant_sleep)


async def test_wait_healthy_returns_true_when_api_answers_200(monkeypatch):
    _patch_clock(monkeypatch)
    fake = _FakeHealth([])
    monkeypatch.setattr(hc.httpx, "AsyncClient", fake)
    assert await hc.wait_healthy(9000, timeout=5) is True
    assert fake.urls == ["http://hub-test:9000/api/health"]


async def test_wait_healthy_retries_through_http_errors(monkeypatch):
    _patch_clock(monkeypatch)
    fake = _FakeHealth([httpx.ConnectError("pas encore"), 503])
    monkeypatch.setattr(hc.httpx, "AsyncClient", fake)
    assert await hc.wait_healthy(9000, timeout=5) is True
    assert len(fake.urls) == 3  # deux échecs puis le 200


async def test_wait_healthy_gives_up_after_deadline(monkeypatch):
    _patch_clock(monkeypatch)
    fake = _FakeHealth([], default=503)
    monkeypatch.setattr(hc.httpx, "AsyncClient", fake)
    assert await hc.wait_healthy(9000, timeout=0.02) is False


# ── get_apps_dir ────────────────────────────────────────────────────────────


def test_get_apps_dir_reads_settings(tmp_path, monkeypatch):
    monkeypatch.setattr(hc, "get_settings",
                        lambda: SimpleNamespace(
                            apps_host_path=str(tmp_path)))
    assert hc.get_apps_dir() == tmp_path


# ── Garde T9 : l'ancien chemin n'existe plus ────────────────────────────────


def test_no_legacy_deploy_imports():
    """Les modules de l'ancien chemin sont supprimés (le moteur de mise à
    jour de l'hôte est le seul chemin) : tout import restant — même paresseux,
    caché au fond d'une fonction — doit lever ModuleNotFoundError."""
    import importlib

    with pytest.raises(ModuleNotFoundError):
        importlib.import_module("app.deploy_service")
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module("app.deploy_precheck")


def test_no_app_module_references_legacy_deploy_modules():
    """Aucun source de hub/app ne référence l'ancien chemin (imports des
    modules retirés, montage de leur route, mentions en commentaire) : un
    retour discret est impossible sans toucher ce garde."""
    import re

    app_dir = Path(__file__).resolve().parents[1] / "app"
    forbidden = re.compile(r"deploy_service|deploy_precheck|app_deploy")
    offenders = [path.name for path in sorted(app_dir.rglob("*.py"))
                 if forbidden.search(
                     path.read_text(encoding="utf-8", errors="replace"))]
    assert offenders == []
