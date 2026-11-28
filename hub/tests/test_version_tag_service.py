# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Tests du service auto-tag sémantique (spec 2026-11-28-auto-tag-deploy).

Helper PUR `resolve_semver_tag` (aucune IO) + orchestrateur async
`tag_deployed_app` (subprocess git mockés, pattern _FakeProc/_install_fake_exec
de test_app_deploy.py). Contrats figés ici : idempotent (tag déjà présent →
skip sans push), auth par extraheader (token jamais en argv), ne lève JAMAIS.
"""
import pytest

import app.version_tag_service as vts
from app.version_tag_service import resolve_semver_tag, tag_deployed_app


# ---- resolve_semver_tag : helper PUR ----


def test_resolve_version_semver_nue():
    """(a) VERSION semver nue → tag v-préfixé."""
    assert resolve_semver_tag("0.8.1", []) == "v0.8.1"


def test_resolve_version_avec_prefixe_v():
    """(b) VERSION « v1.66.0 » → strip du v, même tag."""
    assert resolve_semver_tag("v1.66.0", []) == "v1.66.0"


def test_resolve_version_bruitee():
    """Espaces/sauts de ligne (lecture de fichier) tolérés."""
    assert resolve_semver_tag("  1.2.3\n", []) == "v1.2.3"


def test_resolve_fallback_dernier_tag_plus_patch():
    """(c) VERSION absente/illisible → max semver des tags connus + patch+1."""
    assert resolve_semver_tag(None, ["v1.2.9", "v1.2.10"]) == "v1.2.11"
    assert resolve_semver_tag("abc", ["v1.2.9", "v1.2.10"]) == "v1.2.11"
    assert resolve_semver_tag("1.2", ["v1.2.9", "v1.2.10"]) == "v1.2.11"


def test_resolve_fallback_max_numerique_pas_lexicographique():
    """« v1.2.10 » > « v1.2.9 » NUMÉRIQUEMENT (le tri string donnerait v1.2.10)."""
    assert resolve_semver_tag(None, ["v1.2.10", "v1.2.9"]) == "v1.2.11"


def test_resolve_fallback_ignore_tags_non_semver():
    assert resolve_semver_tag(None, ["abc", "release-42", "1.2"]) is None


def test_resolve_aucun_input_ni_tag():
    """(d) rien du tout → None (skip, la carte reste GH ?)."""
    assert resolve_semver_tag(None, []) is None
    assert resolve_semver_tag("", []) is None
    assert resolve_semver_tag("abc", []) is None


def test_resolve_version_deja_taguee_skip():
    """(e) tag déjà posé → None (idempotent, jamais de second push)."""
    assert resolve_semver_tag("0.8.1", ["v0.8.1"]) is None
    assert resolve_semver_tag("v0.8.1", ["v0.8.1"]) is None


# ---- tag_deployed_app : orchestrateur (subprocess git mockés) ----


class _FakeProc:
    def __init__(self, rc=0, out=b""):
        self._rc, self._out = rc, out
        self.returncode = None

    async def communicate(self):
        self.returncode = self._rc
        return self._out, b""

    def kill(self):
        pass


def _install_fake_exec(monkeypatch, handler):
    """handler(cmd_list) -> (rc, stdout bytes). Renvoie les appels reçus."""
    calls = []

    async def _fake_exec(*cmd, cwd=None, env=None, stdout=None, stderr=None):
        calls.append(list(cmd))
        rc, out = handler(list(cmd))
        return _FakeProc(rc, out)

    monkeypatch.setattr(vts.asyncio, "create_subprocess_exec", _fake_exec)
    return calls


def _verbs(calls):
    """Verbe git de chaque appel (l'arg qui suit « -C <dir> »)."""
    return [c[c.index("-C") + 2] for c in calls]


def _mk_app_dir(tmp_path, version="0.8.1"):
    app_dir = tmp_path / "mon-app"
    app_dir.mkdir()
    if version is not None:
        (app_dir / "VERSION").write_text(version + "\n")
    return app_dir


@pytest.mark.asyncio
async def test_tag_deployed_app_push_ok(monkeypatch, tmp_path):
    """Séquence nominale : collecte locale + distant → git tag → push → tag renvoyé."""
    app_dir = _mk_app_dir(tmp_path, "0.8.1")

    def handler(cmd):
        if "--list" in cmd:
            return 0, b"v0.7.0\n"
        if "ls-remote" in cmd:
            return 0, b"aaa111\trefs/tags/v0.7.0\n"
        return 0, b""  # git tag v0.8.1 / git push

    calls = _install_fake_exec(monkeypatch, handler)
    tag = await tag_deployed_app("mon-app", app_dir, token="ghp_secret",
                              repo_url="https://github.com/org/mon-app.git")
    assert tag == "v0.8.1"
    assert _verbs(calls) == ["tag", "ls-remote", "tag", "push"]
    # Tag local créé (léger) puis ref exacte poussée
    assert calls[2][-2:] == ["tag", "v0.8.1"]
    assert calls[3][-3:] == ["push", "https://github.com/org/mon-app.git",
                            "refs/tags/v0.8.1"]


@pytest.mark.asyncio
async def test_tag_deployed_app_auth_par_extraheader(monkeypatch, tmp_path):
    """Token : uniquement en http.extraheader, jamais en argv (pattern _git_auth_args)."""
    app_dir = _mk_app_dir(tmp_path, "0.8.1")
    calls = _install_fake_exec(monkeypatch, lambda cmd: (0, b""))
    assert await tag_deployed_app("mon-app", app_dir, token="ghp_secret",
                              repo_url="https://github.com/org/mon-app.git") == "v0.8.1"
    # Le token ne transite JAMAIS en argv
    assert all("ghp_secret" not in c for c in calls)
    # extraheader Basic présent sur les appels authentifiés (ls-remote, push)
    headers = [a for c in calls for a in c
               if a.startswith("http.extraheader=Authorization: Basic ")]
    assert headers, "extraheader attendu sur ls-remote et push"


@pytest.mark.asyncio
async def test_tag_deployed_app_deja_sur_origin_skip(monkeypatch, tmp_path):
    """Tag déjà sur origin (ls-remote) → None, AUCUN git tag ni git push."""
    app_dir = _mk_app_dir(tmp_path, "0.8.1")

    def handler(cmd):
        if "--list" in cmd:
            return 0, b""
        if "ls-remote" in cmd:
            return 0, b"aaa111\trefs/tags/v0.8.1\n"
        return 1, b"appel inattendu"  # le assert verbs ci-dessous doit crier

    calls = _install_fake_exec(monkeypatch, handler)
    tag = await tag_deployed_app("mon-app", app_dir, token="ghp_secret",
                              repo_url="https://github.com/org/mon-app.git")
    assert tag is None
    assert _verbs(calls) == ["tag", "ls-remote"]  # pas de tag ni push


@pytest.mark.asyncio
async def test_tag_deployed_app_deja_sur_origin_peele_ref_skip(monkeypatch, tmp_path):
    """Ref peeled « refs/tags/v0.8.1^{} » (annoté) compte comme présent → skip."""
    app_dir = _mk_app_dir(tmp_path, "0.8.1")

    def handler(cmd):
        if "--list" in cmd:
            return 0, b""
        if "ls-remote" in cmd:
            return 0, b"aaa111\trefs/tags/v0.8.1\nbbb222\trefs/tags/v0.8.1^{}\n"
        return 1, b"appel inattendu"

    calls = _install_fake_exec(monkeypatch, handler)
    assert await tag_deployed_app("mon-app", app_dir, token=None,
                              repo_url="https://github.com/org/mon-app.git") is None
    assert _verbs(calls) == ["tag", "ls-remote"]


@pytest.mark.asyncio
async def test_tag_deployed_app_tag_local_deja_present_pas_de_recree(monkeypatch, tmp_path):
    """Tag déjà présent LOCALEMENT (décision design #3) → skip intégral."""
    app_dir = _mk_app_dir(tmp_path, "0.8.1")

    def handler(cmd):
        if "--list" in cmd:
            return 0, b"v0.8.1\n"
        if "ls-remote" in cmd:
            return 0, b""
        return 1, b"appel inattendu"

    calls = _install_fake_exec(monkeypatch, handler)
    assert await tag_deployed_app("mon-app", app_dir, token=None,
                              repo_url="https://github.com/org/mon-app.git") is None
    assert _verbs(calls) == ["tag", "ls-remote"]


@pytest.mark.asyncio
async def test_tag_deployed_app_version_absente_ni_tag_skip(monkeypatch, tmp_path):
    """VERSION absente + aucun tag → None, seules les 2 collectes sont tentées."""
    app_dir = _mk_app_dir(tmp_path, None)
    calls = _install_fake_exec(monkeypatch, lambda cmd: (0, b""))
    assert await tag_deployed_app("mon-app", app_dir, token=None,
                              repo_url="https://github.com/org/mon-app.git") is None
    assert _verbs(calls) == ["tag", "ls-remote"]


@pytest.mark.asyncio
async def test_tag_deployed_app_ls_remote_ko_skip_prudent(monkeypatch, tmp_path):
    """ls-remote KO (réseau) → skip prudent : idempotence non vérifiable, pas de push."""
    app_dir = _mk_app_dir(tmp_path, "0.8.1")

    def handler(cmd):
        if "ls-remote" in cmd:
            return 128, b"fatal: could not resolve host\n"
        return 0, b""

    calls = _install_fake_exec(monkeypatch, handler)
    assert await tag_deployed_app("mon-app", app_dir, token="ghp_secret",
                              repo_url="https://github.com/org/mon-app.git") is None
    assert "push" not in _verbs(calls)


@pytest.mark.asyncio
async def test_tag_deployed_app_push_ko_ne_leve_pas(monkeypatch, tmp_path):
    """Push refusé (rc != 0) → None + warning, jamais d'exception propagée."""
    app_dir = _mk_app_dir(tmp_path, "0.8.1")

    def handler(cmd):
        if "--list" in cmd:
            return 0, b""
        if "ls-remote" in cmd:
            return 0, b""
        if "push" in cmd:
            return 128, b"! [rejected] v0.8.1 (already exists)\n"
        return 0, b""  # git tag v0.8.1

    calls = _install_fake_exec(monkeypatch, handler)
    assert await tag_deployed_app("mon-app", app_dir, token="ghp_secret",
                              repo_url="https://github.com/org/mon-app.git") is None
    assert _verbs(calls) == ["tag", "ls-remote", "tag", "push"]


@pytest.mark.asyncio
async def test_tag_deployed_app_exception_subprocess_ne_leve_jamais(monkeypatch, tmp_path):
    """Subprocess qui explose → None, JAMAIS d'exception propagée à l'appelant."""
    app_dir = _mk_app_dir(tmp_path, "0.8.1")

    async def _boom(*cmd, cwd=None, env=None, stdout=None, stderr=None):
        raise RuntimeError("git binaire absent")

    monkeypatch.setattr(vts.asyncio, "create_subprocess_exec", _boom)
    assert await tag_deployed_app("mon-app", app_dir, token=None,
                              repo_url="https://github.com/org/mon-app.git") is None


@pytest.mark.asyncio
async def test_tag_deployed_app_origin_ssh_converti_en_https(monkeypatch, tmp_path):
    """Sans repo_url : remote get-url origin SSH → converti en HTTPS pour
    ls-remote et push (le conteneur hub-api n'a pas de binaire ssh)."""
    app_dir = _mk_app_dir(tmp_path, "0.8.1")

    def handler(cmd):
        if "remote" in cmd and "get-url" in cmd:
            return 0, b"git@github.com:org/mon-app.git\n"
        if "--list" in cmd:
            return 0, b""
        if "ls-remote" in cmd:
            return 0, b"aaa111\trefs/tags/v0.7.0\n"
        return 0, b""  # git tag / push

    calls = _install_fake_exec(monkeypatch, handler)
    tag = await tag_deployed_app("mon-app", app_dir, token="ghp_secret")
    assert tag == "v0.8.1"
    ls = [c for c in calls if "ls-remote" in c][0]
    push = [c for c in calls if "push" in c][0]
    assert "https://github.com/org/mon-app.git" in ls
    assert "git@github.com:org/mon-app.git" not in ls
    assert push[-2] == "https://github.com/org/mon-app.git"


@pytest.mark.asyncio
async def test_tag_deployed_app_sans_remote_ni_repo_url_skip(monkeypatch, tmp_path):
    """Ni repo_url ni remote résolvable → None, aucun ls-remote/push."""
    app_dir = _mk_app_dir(tmp_path, "0.8.1")

    def handler(cmd):
        if "remote" in cmd and "get-url" in cmd:
            return 128, b"fatal: pas de remote"
        return 0, b""

    calls = _install_fake_exec(monkeypatch, handler)
    tag = await tag_deployed_app("mon-app", app_dir, token="ghp_secret")
    assert tag is None
    assert _verbs(calls) == ["remote"]  # aucun ls-remote / tag / push
