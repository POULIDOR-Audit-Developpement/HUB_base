# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Auto-tag sémantique vX.Y.Z après déploiement réussi (spec 2026-11-28).

Après chaque déploiement réussi — update direct (deploy_service._run_deployment)
ou ship atelier→prod (workshop_service._op_ship) — le HUB pose le tag léger
`vX.Y.Z` sur le commit déployé et le pousse sur origin. Version lue dans le
fichier `VERSION` de l'app (strip `v` éventuel) ; fallback : dernier tag semver
connu + patch+1 ; rien du tout → skip. Idempotent : tag déjà présent (local ou
origin via `ls-remote`) → skip silencieux — jamais de déplacement ni de
force-push. Non bloquant : l'orchestrateur NE LÈVE JAMAIS ; les deux appels
sont en try/except log-only (un échec de tag n'échoue jamais un déploiement
déjà marqué success).

Auth : PAT via `http.extraheader` (parité `_git_auth_args` de deploy_service) —
le token ne transite ni en ligne de commande ni sur disque.
"""
from __future__ import annotations

import re
import asyncio
import base64
import logging
import os

from pathlib import Path

logger = logging.getLogger("hub.version_tag")

# Semver strict X.Y.Z (le préfixe `v` est géré à part).
_SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+$")

_T_GIT = 30    # tag --list / ls-remote / git tag
_T_PUSH = 60   # push vers origin (réseau)


def _git_auth_args(token: str | None) -> list[str]:
    """Args git d'auth PAT — token uniquement en extraheader mémoire
    (jamais argv, jamais disque), parité deploy_service._git_auth_args."""
    if not token:
        return []
    basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    return ["-c", f"http.extraheader=Authorization: Basic {basic}"]


def resolve_semver_tag(version_text: str | None, existing_tags: list[str]) -> str | None:
    """PUR (aucune IO, testable hors filesystem).

    - version semver (`0.8.1` ou `v0.8.1`, bruit d'espaces toléré) → `vX.Y.Z`,
      SAUF si déjà présent dans existing_tags → None (skip idempotent).
    - sinon fallback : max semver (comparaison numérique) de existing_tags,
      patch+1 → `vX.Y.(Z+1)` (jamais dans existing_tags par construction).
    - rien (ni version valide, ni tag semver) → None.
    """
    existing = {t.strip() for t in existing_tags if t and t.strip()}
    if version_text:
        core = version_text.strip()
        if core.startswith("v"):
            core = core[1:]
        if _SEMVER_RE.fullmatch(core):
            tag = f"v{core}"
            return None if tag in existing else tag
    # Fallback : dernier tag semver connu → patch+1 (comparaison NUMÉRIQUE,
    # pas lexicographique : v1.2.10 > v1.2.9).
    best: tuple[int, int, int] | None = None
    for t in existing:
        core = t[1:] if t.startswith("v") else t
        if not _SEMVER_RE.fullmatch(core):
            continue
        cand = tuple(int(p) for p in core.split("."))
        if best is None or cand > best:
            best = cand
    if best is None:
        return None
    return f"v{best[0]}.{best[1]}.{best[2] + 1}"


async def _run_git(app_dir: Path, *args: str, token: str | None = None,
                   timeout: int = _T_GIT) -> tuple[int, str]:
    """`git -C app_dir <args>` → (returncode, sortie combinée stdout+stderr).

    Ne lève jamais : exec impossible → (-1, erreur) ; timeout → (124, ...) avec
    process tué (parité _run_cmd). Env héritée + GIT_TERMINAL_PROMPT=0 : jamais
    de prompt interactif qui bloquerait le pipeline (parity hubctl).
    """
    cmd = ["git", "-c", "safe.directory=*", *_git_auth_args(token),
           "-C", str(app_dir), *args]
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd, cwd=str(app_dir), env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
    except Exception as e:
        return -1, f"exec impossible : {e}"
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        try:
            await proc.communicate()
        except Exception:
            pass
        return 124, f"timeout ({timeout}s)"
    except Exception as e:
        proc.kill()
        return -1, str(e)
    rc = proc.returncode if proc.returncode is not None else -1
    return rc, out.decode(errors="replace")


def _parse_ls_remote(out: str) -> set[str]:
    """Tags de `git ls-remote --tags origin` : `sha<TAB>refs/tags/v1.2.3[^{}]`
    (l'entrée peeled `^{}` des tags annotés compte comme le même tag)."""
    tags: set[str] = set()
    for line in out.splitlines():
        ref = line.partition("\t")[2].strip()
        if ref.startswith("refs/tags/"):
            tag = ref[len("refs/tags/"):]
            if tag.endswith("^{}"):
                tag = tag[:-3]
            if tag:
                tags.add(tag)
    return tags


async def _resolve_remote_https(app_dir: Path, token: str | None) -> str | None:
    """URL HTTPS du dépôt depuis `git remote get-url origin`.

    Convertit la forme scp-like (`git@github.com:org/repo.git`) en HTTPS —
    le conteneur hub-api n'a pas de binaire ssh et le PAT passe par
    extraheader (HTTPS only). Forme déjà HTTPS → telle quelle ; toute
    autre forme → None (skip).
    """
    rc, out = await _run_git(app_dir, "remote", "get-url", "origin", token=token)
    if rc != 0:
        return None
    url = out.strip().splitlines()[0].strip() if out.strip() else ""
    if url.startswith("https://") or url.startswith("http://"):
        return url
    m = re.match(r"^git@([^:]+):(.+?)$", url)
    if m:
        host, path = m.group(1), m.group(2)
        if path.endswith(".git"):
            return f"https://{host}/{path}"
        return f"https://{host}/{path}.git"
    return None


async def tag_deployed_app(slug: str, app_dir: Path, token: str | None,
                           repo_url: str | None = None) -> str | None:
    """Pose et pousse `vX.Y.Z` sur le commit déployé de l'app `slug`.

    `repo_url` : URL HTTPS explicite du dépôt (recommandé — les clones locaux
    peuvent avoir un remote `origin` en SSH et le conteneur hub-api n'a pas de
    binaire ssh). Absent → résolution depuis `git remote get-url origin` avec
    conversion scp-like (`git@host:path`) → HTTPS ; ni l'un ni l'autre → skip.

    Renvoie le tag posé, ou None (skip idempotent / rien à taguer / échec —
    warning loggé). NE LÈVE JAMAIS : appelé en try/except log-only après un
    déploiement déjà marqué success (CancelledError n'est pas un Exception —
    le shutdown du HUB reste bien propagé).
    """
    try:
        # Remote effectif : URL explicite, sinon origin converti en HTTPS.
        remote = repo_url or await _resolve_remote_https(app_dir, token)
        if not remote:
            logger.warning(f"[tag:{slug}] pas de remote HTTPS résolvable "
                           "(ni repo_url, ni origin) — tagging skip")
            return None

        # Version déployée = fichier VERSION du clone (décision design #1).
        version_text: str | None = None
        version_path = app_dir / "VERSION"
        if version_path.exists():
            try:
                version_text = version_path.read_text().strip()
            except OSError as e:
                logger.warning(f"[tag:{slug}] VERSION illisible ({e}) — fallback tags")

        # Idempotence : tags locaux + distants (ls-remote). Réseau KO → skip
        # prudent : impossible de vérifier l'absence du tag sur origin, et le
        # push échouerait vraisemblablement aussi.
        rc, out = await _run_git(app_dir, "tag", "--list", token=token)
        if rc != 0:
            logger.warning(f"[tag:{slug}] git tag --list échoué ({out.strip()[-200:]})")
        local_tags = {l.strip() for l in out.splitlines() if l.strip()} if rc == 0 else set()

        rc, out = await _run_git(app_dir, "ls-remote", "--tags", remote, token=token)
        if rc != 0:
            logger.warning(f"[tag:{slug}] ls-remote échoué "
                           f"({out.strip()[-200:]}) — tagging skip")
            return None
        existing = local_tags | _parse_ls_remote(out)

        tag = resolve_semver_tag(version_text, sorted(existing))
        if tag is None:
            logger.info(f"[tag:{slug}] skip (version={version_text!r} — déjà tagué "
                        "ou rien à taguer)")
            return None

        # Tag local (léger) si absent, puis push de la ref exacte — jamais de
        # force-push ni de déplacement (décision design #3/#6).
        if tag not in local_tags:
            rc, out = await _run_git(app_dir, "tag", tag, token=token)
            if rc != 0:
                logger.warning(f"[tag:{slug}] git tag {tag} échoué ({out.strip()[-200:]})")
                return None
        rc, out = await _run_git(app_dir, "push", remote, f"refs/tags/{tag}",
                                 token=token, timeout=_T_PUSH)
        if rc != 0:
            logger.warning(f"[tag:{slug}] push du tag {tag} échoué "
                           f"({out.strip()[-200:]}) — non bloquant")
            return None

        logger.info(f"[tag:{slug}] tag {tag} posé et poussé ({remote})")
        return tag
    except Exception as e:
        logger.warning(f"[tag:{slug}] auto-tag échoué (non bloquant) : {e}")
        return None
