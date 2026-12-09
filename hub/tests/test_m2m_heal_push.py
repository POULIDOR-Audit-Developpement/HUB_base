# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""
Réparation M2M côté Hub — localisation du conteneur puis poussée des
identifiants (spec 2026-12-06, § 6.3.1 et § 6.3.3, annexe A).

Localisation : `find_api_containers` pur — statut `running`, `APP_SLUG=<slug>`
dans l'environnement, service compose `api` (à défaut nom `<slug>-api`), hors
atelier (projet ne finissant pas par `-ws`) — et `find_api_container` :
exactement un candidat, sinon `HealError`.

Poussée : `push_credentials` écrit `.hub_credentials` sous le compte
applicatif (propriétaire du dossier de stockage), le secret transporté par la
variable d'environnement de l'exec `HUB_M2M_PAYLOAD` (base64) — jamais en
argument ni sur une ligne de commande ; repli unique sous `root` limité à
ouvrir le dossier. Aucun test ne touche au Docker réel : `_list_containers`
est toujours remplacé et `exec_run` est simulé par `_FakeExec` ; seuls
`test_push_script_writes_expected_file` et
`test_push_script_exits_3_on_size_mismatch` exécutent le vrai script shell
via subprocess sur `tmp_path`.
"""
import base64
import os
import subprocess
from types import SimpleNamespace

import pytest

from app import m2m_heal
from app.m2m_heal import HealError, find_api_containers


def _fake(name, *, status="running", service="api", slug="app-a", project="app-a"):
    env = [f"APP_SLUG={slug}", "OTHER=x"] if slug else ["OTHER=x"]
    labels = {"com.docker.compose.service": service, "com.docker.compose.project": project} if service else {}
    return SimpleNamespace(name=name, status=status, attrs={"Config": {"Env": env}}, labels=labels)


def test_unique_candidate_is_returned():
    found = find_api_containers([_fake("app-a-frontend", service="frontend"), _fake("app-a-api")], "app-a")
    assert [c.name for c in found] == ["app-a-api"]


def test_workshop_and_stopped_and_other_slug_are_excluded():
    found = find_api_containers(
        [_fake("app-a-ws-api", project="app-a-ws"), _fake("app-a-api", status="exited"), _fake("app-b-api", slug="app-b")],
        "app-a")
    assert found == []


def test_container_name_fallback_without_compose_labels():
    c = SimpleNamespace(name="app-a-api", status="running", attrs={"Config": {"Env": ["APP_SLUG=app-a"]}}, labels={})
    assert [x.name for x in find_api_containers([c], "app-a")] == ["app-a-api"]


@pytest.mark.asyncio
async def test_two_candidates_is_ambiguous(monkeypatch):
    monkeypatch.setattr(m2m_heal, "_list_containers", lambda: [_fake("r1-api"), _fake("r2-api")])
    with pytest.raises(HealError) as exc:
        await m2m_heal.find_api_container("app-a")
    assert exc.value.reason == "container_ambiguous"


@pytest.mark.asyncio
async def test_no_candidate(monkeypatch):
    monkeypatch.setattr(m2m_heal, "_list_containers", lambda: [])
    with pytest.raises(HealError) as exc:
        await m2m_heal.find_api_container("app-a")
    assert exc.value.reason == "container_not_found"


# ---------------------------------------------------------------------------
# Poussée des identifiants (spec § 6.3.3, annexe A)
# ---------------------------------------------------------------------------


def test_storage_dir_default_and_env_override():
    empty = SimpleNamespace(attrs={"Config": {"Env": ["APP_SLUG=app-a", "HUB_CLIENT_STORAGE_DIR="]}})
    assert m2m_heal.storage_dir(empty) == "/app/storage"
    no_env = SimpleNamespace(attrs={"Config": {"Env": ["APP_SLUG=app-a"]}})
    assert m2m_heal.storage_dir(no_env) == "/app/storage"
    custom = SimpleNamespace(attrs={"Config": {"Env": ["APP_SLUG=app-a", "HUB_CLIENT_STORAGE_DIR=/data/hub"]}})
    assert m2m_heal.storage_dir(custom) == "/data/hub"


class _FakeExec:
    """Conteneur factice : exec_run enregistre (script, user, environment) et suit un scénario."""

    def __init__(self, *, uid_out="1000:1000", version_out="1.2.3\n", push_exits=(0, 0),
                 push_out=('86 600 appuser\n', '86 600 appuser\n')):
        self.calls: list = []
        self.uid_out = uid_out          # verbatim du brief : assignations omises,
        self.version_out = version_out  # requises par exec_run (correctif mécanique)
        self._it = iter(zip(push_exits, push_out))

    def exec_run(self, cmd, user="", environment=None, **kwargs):
        script = cmd[-1]
        self.calls.append((script, user, environment))
        if "stat -c \"%u:%g\"" in script:
            return (0, self.uid_out)
        if script.startswith("sed -n"):
            return (0, self.version_out)
        if "base64 -d" in script:
            code, out = next(self._it)
            return (code, out)
        return (0, "prep_ok\n")


@pytest.mark.asyncio
async def test_push_runs_as_storage_owner_and_keeps_secret_out_of_args():
    c = _FakeExec()
    out = await m2m_heal.push_credentials(c, client_id="sa_x", secret="le-secret", version="9.9.9")
    assert out["uid"] == "1000" and out["gid"] == "1000"
    pushes = [call for call in c.calls if "base64 -d" in call[0]]
    assert len(pushes) == 1
    script, user, environment = pushes[0]
    assert user == "1000:1000"                      # jamais le compte par défaut
    assert "le-secret" not in script and "le-secret" not in str(environment)   # transport base64
    assert base64.b64decode(environment["HUB_M2M_PAYLOAD"]).decode() == "sa_x\nle-secret\n1.2.3"


@pytest.mark.asyncio
async def test_push_falls_back_to_root_once_then_denied():
    # Scénario du brief amendé (ruling T4) : le brief seedait deux refus push
    # (1,1) mais attendait un retour out["mode"] — auto-contradictoire, car le
    # flux déterministe (§ 6.3.3c-d) lève push_denied après UN SEUL repli. La
    # 3e valeur (0) reste un appât non consommé : aucun second repli.
    c = _FakeExec(push_exits=(1, 1, 0), push_out=("sh: 1: cannot create …: Permission denied\n",) * 2 + ("86 600 appuser\n",))
    with pytest.raises(HealError) as exc:
        await m2m_heal.push_credentials(c, client_id="sa_x", secret="le-secret", version="")
    assert exc.value.reason == "push_denied"
    opens = [call for call in c.calls if "chmod 777" in call[0]]
    assert len(opens) == 1 and opens[0][1] == "root"   # un seul repli, limité à ouvrir le dossier
    pushes = [call for call in c.calls if "base64 -d" in call[0]]
    assert len(pushes) == 2                            # poussée initiale + une repousse : rien de plus


@pytest.mark.asyncio
async def test_push_denied_after_fallback():
    c = _FakeExec(push_exits=(1, 1), push_out=("cannot create …: Permission denied\n",) * 2)
    with pytest.raises(HealError) as exc:
        await m2m_heal.push_credentials(c, client_id="sa_x", secret="le-secret", version="")
    assert exc.value.reason == "push_denied"


@pytest.mark.asyncio
async def test_push_size_mismatch_is_a_push_error():
    """Le script de poussée quitte avec 3 quand la taille du fichier écrit
    diffère du contenu envoyé (§ 6.3.3, taille vérifiée) : ce n'est pas un
    refus de permission — aucun repli sous root, un seul essai — et la
    poussée conclut `push_error`, la sortie du script en `detail` (la taille
    rendue : journalisable, jamais de secret)."""
    # La 2e valeur (0) est un appât non consommé : une seconde poussée
    # n'appartient qu'au repli sur refus de permission (§ 6.3.3c).
    c = _FakeExec(push_exits=(3, 0), push_out=("unexpected size 42\n", "86 600 appuser\n"))
    with pytest.raises(HealError) as exc:
        await m2m_heal.push_credentials(c, client_id="sa_x", secret="le-secret", version="")
    assert exc.value.reason == "push_error"
    assert exc.value.detail == "unexpected size 42"
    pushes = [call for call in c.calls if "base64 -d" in call[0]]
    assert len(pushes) == 1, "un seul essai : le repli n'est ouvert que sur un refus de permission"
    assert not [call for call in c.calls if "chmod 777" in call[0]], "jamais de repli root"


def test_push_script_exits_3_on_size_mismatch(tmp_path):
    """Le contrat dont `push_credentials` tire `push_error` : le vrai script
    compare la taille du fichier écrit au contenu décodé et quitte avec 3
    (sortie « unexpected size ») quand elles diffèrent. Un `wc` truqué simule
    l'écart ; le reste du script (`stat`, `base64`) est réel."""
    storage = tmp_path / "storage"
    storage.mkdir()
    shims = tmp_path / "shims"
    shims.mkdir()
    (shims / "wc").write_text("#!/bin/sh\necho 1\n")
    (shims / "wc").chmod(0o755)
    payload = base64.b64encode("sa_x\nle-secret\n1.2.3".encode()).decode()   # 20 octets
    done = subprocess.run(
        ["sh", "-c", m2m_heal.SCRIPT_PUSH.format(dir=str(storage))],
        env={**os.environ, "HUB_M2M_PAYLOAD": payload, "PATH": f"{shims}:{os.environ['PATH']}"},
        capture_output=True, text=True,
    )
    assert (done.returncode, done.stdout) == (3, "unexpected size 20\n")
    assert "le-secret" not in done.stdout + done.stderr


def test_push_script_writes_expected_file(tmp_path):
    payload = base64.b64encode("sa_x\nle-secret\n1.2.3".encode()).decode()
    subprocess.run(["sh", "-c", m2m_heal.SCRIPT_PUSH.format(dir=str(tmp_path))],
                   env={**os.environ, "HUB_M2M_PAYLOAD": payload}, check=True, capture_output=True)
    target = tmp_path / ".hub_credentials"
    assert target.read_text() == "sa_x\nle-secret\n1.2.3"
    assert oct(target.stat().st_mode & 0o777) == "0o600"
