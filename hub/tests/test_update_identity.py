# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Tests de l'identité d'une app résolue côté Hub (app/update_identity.py).

Avant de soumettre une mise à jour, le Hub résout l'identité réelle de l'app :
dossier (celui dont le .env déclare APP_SLUG — il diverge souvent du slug),
projet compose (celui des conteneurs vivants, sinon le `name:` du compose,
sinon le dossier en minuscules), origine git (normée en HTTPS). Le moteur ne
devine jamais : il reçoit cette identité et ne fait que la recouper.

Contrat éprouvé ici :

- dossier par l'heuristique de workshop_service._app_dir, sans ses angles
  morts : deux dossiers déclarant le slug → duplicate_slug ; le repli
  APPS/<slug> doit exister (not_found) et ne pas déclarer un autre slug
  (slug_mismatch) ;
- marqueur .workshop.env du dossier résolu → workshop_active ;
- sans dépôt ni remote origin → no_remote ; aucune panne de git, de Docker ou
  du disque ne lève autre chose qu'un IdentityError ;
- le projet de l'atelier (<slug>-ws, lancé depuis le MÊME dossier que la prod)
  n'est jamais pris pour celui de l'app ;
- lecture seule : le parc (dépôt compris) est inchangé, et la résolution est
  une coroutine parce que disque, git et Docker sont interrogés hors de la
  boucle d'événements ;
- adoption : fiches éligibles résolues et enregistrées, les autres listées
  avec leur raison et leur remède, aucun commit.

Le parc est un dossier temporaire ; Docker et git sont remplacés par des
factices (SimpleNamespace), sauf les tests « contre git lui-même ». Aucune
colonne d'identité n'est supposée sur le modèle Application (elles arrivent
avec la tâche 4, sur la branche d'intégration) : l'enregistrement est éprouvé
sur un objet factice, et l'adoption — dont le SELECT exige de vraies fiches —
l'observe par un enregistreur posé à la place de record_identity.
"""
import ast
import dataclasses
import inspect
import json
import logging
import subprocess
import threading
import typing
from pathlib import Path
from types import SimpleNamespace as NS

import pytest
from sqlalchemy import update

# Ordre des imports voulu : le module d'abord — son absence se lit
# « ModuleNotFoundError », pas « ImportError » sur le paquet `app` qui existe.
from app.update_identity import (
    HubAppIdentity,
    IdentityError,
    adoption_scan,
    identity_request,
    record_identity,
    resolve_app_identity,
)
from app import update_identity as ident_mod
from app.config import get_settings
from app.models import Application, ApprovalStatus

LABEL_PROJECT = "com.docker.compose.project"
LABEL_WORKING_DIR = "com.docker.compose.project.working_dir"

# Origines fictives (domaine réservé .example) : la forme scp-like, celle du
# parc, et ce qu'elle donne une fois normée en HTTPS.
SSH_ORIGIN = "git@git.example:exemple/exemple-app.git"
NORMALIZED = "https://git.example/exemple/exemple-app.git"

FOLDER = "Dossier_Factures"          # dossier ≠ slug : cas majoritaire du parc
SLUG = "factures-demo"
NO_COMPOSE_NAME = "services:\n  api:\n    build: .\n"


# ── Le parc de test ──


@pytest.fixture
def parc(tmp_path, monkeypatch):
    """Un parc vide (tmp_path/APPS), sans Docker ; git répond « pas un dépôt ».

    Chaque test remplace ce qu'il a besoin de simuler (_git, _docker) : le
    dernier posé l'emporte, tout est restauré en fin de test.
    """
    root = tmp_path / "APPS"
    root.mkdir()
    monkeypatch.setattr(get_settings(), "apps_host_path", str(root))
    _docker_unavailable(monkeypatch)
    return root


@pytest.fixture
def isolated_git_home(tmp_path, monkeypatch):
    """git lit une configuration globale vide : un `insteadOf` posé sur le
    poste de développement ne réécrit pas l'origine des dépôts de test."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")


def _make_app(root, folder, slug, compose=NO_COMPOSE_NAME, declared=True):
    """Dossier d'app sous `root` ; rend son chemin. Sans .env si `declared`
    est faux (app d'avant la déclaration), sans compose si `compose` vaut
    None."""
    app_dir = root / folder
    app_dir.mkdir(parents=True)
    if declared:
        (app_dir / ".env").write_text(f"APP_SLUG={slug}\nAPI_PORT=9001\n")
    if compose is not None:
        (app_dir / "docker-compose.yml").write_text(compose)
    return app_dir


def _docker_unavailable(monkeypatch):
    monkeypatch.setattr(ident_mod, "docker_scanner",
                        NS(is_available=False, client=None))


def _docker(monkeypatch, containers=(), available=True, client_down=False,
            error=None):
    """Remplace docker_scanner par un factice. Rend la liste des appels reçus
    par containers.list (valeur de `all`, fil exécutant)."""
    calls = []

    def list_containers(all=None):
        calls.append({"all": all, "thread": threading.get_ident()})
        if error is not None:
            raise error
        return list(containers)

    client = None if client_down else NS(containers=NS(list=list_containers))
    monkeypatch.setattr(ident_mod, "docker_scanner",
                        NS(is_available=available, client=client))
    return calls


def _container(project, working_dir):
    return NS(labels={LABEL_PROJECT: project, LABEL_WORKING_DIR: working_dir})


def _git(monkeypatch, origin=None, rc=0, missing_rc=128, error=None):
    """Remplace subprocess.run pour le SEUL module sous test.

    `origin` : l'URL brute rendue — la même pour tout dossier, ou un dict
    {dossier: URL}. Un dossier sans URL répond `missing_rc`. `error` : levée à
    chaque appel. Rend les appels (commande, options, fil exécutant).
    """
    calls = []

    def run(cmd, **options):
        calls.append({"cmd": list(cmd), "options": options,
                      "thread": threading.get_ident()})
        if error is not None:
            raise error
        folder = cmd[cmd.index("-C") + 1]
        url = origin.get(folder) if isinstance(origin, dict) else origin
        if url is None:
            return NS(returncode=missing_rc, stdout=b"")
        return NS(returncode=rc, stdout=(url + "\n").encode())

    monkeypatch.setattr(ident_mod, "subprocess",
                        NS(run=run, TimeoutExpired=subprocess.TimeoutExpired))
    return calls


def _real_repo(path, origin=None):
    """Vrai dépôt git (ni identité ni commit requis)."""
    subprocess.run(["git", "init", "-q"], cwd=path, check=True)
    if origin is not None:
        subprocess.run(["git", "remote", "add", "origin", origin],
                       cwd=path, check=True)


def _snapshot(root):
    """Nature, contenu, taille et date de modification de tout le parc,
    dépôt compris."""
    state = {}
    for path in sorted(root.rglob("*")):
        stat = path.lstat()
        content = None if path.is_dir() else path.read_bytes()
        state[str(path.relative_to(root))] = (path.is_dir(), stat.st_mtime_ns,
                                              stat.st_size, content)
    return state


def _signature(function):
    """Paramètres (ordre) et annotations résolues d'une fonction — comparées
    en tant qu'objets, pas par leur rendu textuel."""
    hints = typing.get_type_hints(function)
    return list(inspect.signature(function).parameters), hints


# ── Interface : le contrat « Produces » de la tâche 5 ──


def test_public_interface_matches_plan():
    """Noms, signatures et forme des objets que les tâches 8 à 11 appellent.
    resolve_app_identity est une coroutine : disque, git et Docker y sont
    interrogés hors de la boucle (asyncio.to_thread)."""
    assert _signature(resolve_app_identity) == (
        ["slug"], {"slug": str, "return": HubAppIdentity})
    assert inspect.iscoroutinefunction(resolve_app_identity)
    assert _signature(identity_request) == (
        ["ident"], {"ident": HubAppIdentity, "return": dict})
    assert _signature(record_identity) == (
        ["db", "app", "ident"],
        {"app": Application, "ident": HubAppIdentity, "return": type(None)})
    assert inspect.iscoroutinefunction(record_identity)
    assert _signature(adoption_scan) == (["db"], {"return": dict})
    assert inspect.iscoroutinefunction(adoption_scan)
    assert [f.name for f in dataclasses.fields(HubAppIdentity)] == [
        "slug", "folder", "path", "compose_project", "remote_url",
        "remote_scheme"]
    assert HubAppIdentity.__dataclass_params__.frozen


def test_identity_reasons_are_the_closed_set_of_the_plan():
    """La route (tâche 8) en fait sa `reason_key` : aucune raison hors du
    plan."""
    assert ident_mod.REASONS == ("not_found", "duplicate_slug",
                                 "slug_mismatch", "no_remote",
                                 "workshop_active")


def test_identity_error_carries_reason_remedy_and_detail():
    error = IdentityError("no_remote", "remède")
    assert (error.reason, error.remedy, error.detail) == \
        ("no_remote", "remède", "")
    assert str(error) == "no_remote"
    detailed = IdentityError("no_remote", "remède", "constat")
    assert (detailed.detail, str(detailed)) == ("constat",
                                               "no_remote : constat")


def test_every_refusal_comes_with_a_remedy():
    """Le remède est le message montré à l'admin : il n'est jamais vide,
    quelle que soit la raison."""
    for reason in ident_mod.REASONS:
        assert ident_mod.REMEDIES[reason].strip(), reason
    assert set(ident_mod.REMEDIES) == set(ident_mod.REASONS)


def test_identity_request_shape():
    """Les cinq clés de engine_identity.REQUEST_KEYS, dans son ordre, telles
    quelles sérialisables en JSON (elles partent dans la requête du job)."""
    ident = HubAppIdentity(
        slug=SLUG, folder=FOLDER, path="/parc/APPS/Dossier_Factures",
        compose_project="dossier_factures", remote_url=NORMALIZED,
        remote_scheme="ssh")
    request = identity_request(ident)
    assert list(request) == list(ident_mod.REQUEST_KEYS)
    assert list(request) == ["folder", "compose_project", "remote_url",
                             "app_slug", "path"]
    assert request == {
        "folder": "Dossier_Factures",
        "compose_project": "dossier_factures",
        "remote_url": "https://git.example/exemple/exemple-app.git",
        "app_slug": "factures-demo",
        "path": "/parc/APPS/Dossier_Factures",
    }
    assert json.loads(json.dumps(request)) == request


def test_identity_module_stands_alone():
    """Module autonome : la stdlib et les modules du parc listés par le plan,
    rien d'autre — ni un module de l'ancien déploiement (supprimé), ni des
    routes."""
    tree = ast.parse(Path(ident_mod.__file__).read_text())
    imported = {alias.name for node in ast.walk(tree)
                if isinstance(node, ast.Import) for alias in node.names}
    imported |= {node.module for node in ast.walk(tree)
                 if isinstance(node, ast.ImportFrom)}
    assert imported == {
        "asyncio", "dataclasses", "logging", "os", "pathlib", "re",
        "subprocess",
        "sqlalchemy",
        "app.config", "app.docker_scanner", "app.github_client",
        "app.models", "app.workshop_service",
    }


# ── Résolution : dossier, projet compose, origine ──


async def test_identity_resolves_divergent_folder(parc, monkeypatch):
    """Dossier ≠ slug (majuscules, souligné) : le dossier est celui qui
    déclare APP_SLUG. Sans conteneur ni `name:`, le projet compose est le
    dossier en minuscules ; le path est celui du dossier, vu du Hub."""
    _make_app(parc, FOLDER, SLUG)
    _git(monkeypatch, origin=SSH_ORIGIN)
    ident = await resolve_app_identity(SLUG)
    assert (ident.folder, ident.compose_project) == (
        FOLDER, "dossier_factures")
    assert ident.slug == SLUG
    assert ident.path == str(parc / FOLDER)
    assert ident.remote_url == NORMALIZED
    assert ident.remote_scheme == "ssh"


async def test_identity_reads_the_origin_through_git_without_a_shell(
        parc, monkeypatch):
    """Une seule commande, sans shell : git -c safe.directory=* -C <dossier>
    remote get-url origin — sortie capturée, délai 20 s."""
    app_dir = _make_app(parc, FOLDER, SLUG)
    calls = _git(monkeypatch, origin=SSH_ORIGIN)
    await resolve_app_identity(SLUG)
    [call] = calls
    assert call["cmd"] == ["git", "-c", "safe.directory=*", "-C", str(app_dir),
                           "remote", "get-url", "origin"]
    assert call["options"]["capture_output"] is True
    assert call["options"]["timeout"] == 20


@pytest.mark.parametrize("origin, scheme", [
    pytest.param("https://git.example/exemple/exemple-app.git", "https",
                 id="https"),
    pytest.param("HTTPS://git.example/exemple/exemple-app.git", "https",
                 id="https-insensible-a-la-casse"),
    pytest.param("git@git.example:exemple/exemple-app.git", "ssh",
                 id="scp-like"),
    pytest.param("ssh://git@git.example/exemple/exemple-app.git", "ssh",
                 id="ssh-explicite"),
    pytest.param("ssh://git@git.example:2222/exemple/exemple-app.git", "ssh",
                 id="ssh-port"),
    pytest.param("/srv/depots/exemple-app.git", "none", id="chemin-local"),
    pytest.param("git://git.example/exemple/exemple-app.git", "none",
                 id="git-protocole"),
])
async def test_identity_records_the_scheme_of_the_raw_origin(
        parc, monkeypatch, origin, scheme):
    """remote_scheme est celui de l'origine BRUTE (l'URL normée est toujours
    HTTPS) : `none` pour toute forme qui n'est ni HTTPS ni SSH."""
    _make_app(parc, FOLDER, SLUG)
    _git(monkeypatch, origin=origin)
    ident = await resolve_app_identity(SLUG)
    assert ident.remote_scheme == scheme


async def test_identity_origin_is_normalized_to_https(parc, monkeypatch):
    """Une origine SSH part au moteur normée en HTTPS (le PAT ne s'applique
    qu'au HTTPS), dépouillée des blancs autour."""
    _make_app(parc, FOLDER, SLUG)
    _git(monkeypatch, origin=f"  {SSH_ORIGIN}  \n")
    ident = await resolve_app_identity(SLUG)
    assert ident.remote_url == NORMALIZED


async def test_identity_without_remote_is_refused(parc):
    """Pas de dépôt git dans le dossier résolu : no_remote, avec un remède —
    jamais une identité sans source."""
    _make_app(parc, FOLDER, SLUG)
    with pytest.raises(IdentityError) as caught:
        await resolve_app_identity(SLUG)
    assert caught.value.reason == "no_remote"
    assert caught.value.remedy


@pytest.mark.parametrize("answer", [
    pytest.param({"missing_rc": 128}, id="pas-un-depot-git"),
    pytest.param({"missing_rc": 2}, id="depot-sans-remote-origin"),
    pytest.param({"origin": "   "}, id="sortie-blanche"),
    pytest.param({"error": FileNotFoundError("git")}, id="binaire-absent"),
    pytest.param({"error": OSError("entree-sortie")}, id="erreur-systeme"),
    pytest.param({"error": subprocess.TimeoutExpired(["git"], 20)},
                 id="delai-depasse"),
])
async def test_identity_git_failures_are_a_refusal_never_an_exception(
        parc, monkeypatch, answer):
    """Sans dépôt ni remote, git absent, muet ou en échec : le même refus. La
    résolution ne lève jamais rien d'autre qu'un IdentityError."""
    _make_app(parc, FOLDER, SLUG)
    _git(monkeypatch, **answer)
    with pytest.raises(IdentityError) as caught:
        await resolve_app_identity(SLUG)
    assert caught.value.reason == "no_remote"


async def test_identity_trusts_only_the_git_return_code(parc, monkeypatch):
    """Seul le code de retour fait foi : un git en échec n'a pas d'origine à
    dire, même s'il écrit une URL sur sa sortie."""
    _make_app(parc, FOLDER, SLUG)
    _git(monkeypatch, origin=SSH_ORIGIN, rc=128)
    with pytest.raises(IdentityError) as caught:
        await resolve_app_identity(SLUG)
    assert caught.value.reason == "no_remote"


async def test_identity_prefers_running_container_label(parc, monkeypatch):
    """Le projet compose est celui des conteneurs VIVANTS lancés depuis le
    dossier (label de Docker Compose) — ni le `name:` du fichier, ni le nom
    du dossier. Seuls les conteneurs vivants sont listés (all=False)."""
    app_dir = _make_app(parc, FOLDER, SLUG,
                        compose="name: nom-du-fichier\nservices: {}\n")
    _git(monkeypatch, origin=SSH_ORIGIN)
    calls = _docker(monkeypatch, [_container("projet-reel", str(app_dir))])
    ident = await resolve_app_identity(SLUG)
    assert ident.compose_project == "projet-reel"
    assert [call["all"] for call in calls] == [False]


async def test_identity_replicas_of_one_project_count_once(parc, monkeypatch):
    """Trois conteneurs du même projet lancé du dossier : un seul projet, pas
    une ambiguïté."""
    app_dir = _make_app(parc, FOLDER, SLUG)
    _git(monkeypatch, origin=SSH_ORIGIN)
    _docker(monkeypatch, [_container("projet-reel", str(app_dir))] * 3)
    ident = await resolve_app_identity(SLUG)
    assert ident.compose_project == "projet-reel"


async def test_identity_ignores_an_overlong_project_label(parc, monkeypatch):
    """Un label plus large que la colonne qui le recevra n'est pas un projet
    exploitable : il n'est pas choisi."""
    app_dir = _make_app(parc, FOLDER, SLUG)
    _git(monkeypatch, origin=SSH_ORIGIN)
    _docker(monkeypatch, [_container("x" * 101, str(app_dir))])
    ident = await resolve_app_identity(SLUG)
    assert ident.compose_project == "dossier_factures"


async def test_identity_ignores_containers_of_other_folders(parc, monkeypatch):
    """Un conteneur d'un AUTRE dossier ne compte pas, même si son projet
    aurait pu être celui de l'app ; un conteneur du dossier sans label de
    projet non plus. D'où le repli sur le dossier."""
    app_dir = _make_app(parc, FOLDER, SLUG)
    autre = _make_app(parc, "Autre_Dossier", "autre-app")
    _git(monkeypatch, origin=SSH_ORIGIN)
    _docker(monkeypatch, [
        _container("projet-etranger", str(autre)),
        NS(labels={LABEL_WORKING_DIR: str(app_dir)}),
    ])
    ident = await resolve_app_identity(SLUG)
    assert ident.compose_project == "dossier_factures"


async def test_identity_label_path_follows_symlinks(parc, monkeypatch):
    """Le label working_dir est le chemin vu par Docker : un chemin qui
    atteint le dossier de l'app par un lien symbolique désigne le même
    dossier."""
    app_dir = _make_app(parc, FOLDER, SLUG)
    link = parc.parent / "lien"          # hors de APPS/ : pas un dossier d'app
    link.symlink_to(app_dir, target_is_directory=True)
    _git(monkeypatch, origin=SSH_ORIGIN)
    _docker(monkeypatch, [_container("projet-reel", str(link))])
    ident = await resolve_app_identity(SLUG)
    assert ident.compose_project == "projet-reel"


async def test_identity_refuses_a_symlink_that_duplicates_the_folder(parc):
    """Un lien symbolique DANS APPS/ qui redit le même APP_SLUG est un second
    dossier déclarant le slug : même verdict que le résolveur du moteur."""
    _make_app(parc, FOLDER, SLUG)
    (parc / "lien").symlink_to(parc / FOLDER, target_is_directory=True)
    with pytest.raises(IdentityError) as caught:
        await resolve_app_identity(SLUG)
    assert caught.value.reason == "duplicate_slug"


async def test_identity_never_takes_the_workshop_project(parc, monkeypatch):
    """L'atelier de l'app est lancé depuis le MÊME dossier que la prod (même
    working_dir), sous le projet <slug>-ws : ce projet n'est jamais celui de
    l'app, même listé en premier."""
    app_dir = _make_app(parc, FOLDER, SLUG)
    _git(monkeypatch, origin=SSH_ORIGIN)
    _docker(monkeypatch, [_container(f"{SLUG}-ws", str(app_dir)),
                          _container("dossier_factures", str(app_dir))])
    ident = await resolve_app_identity(SLUG)
    assert ident.compose_project == "dossier_factures"


async def test_identity_literal_ws_folder_is_a_prod_and_not_skipped(
        parc, monkeypatch):
    """Une prod littéralement nommée ``<slug>-ws`` (dossier sans marqueur —
    un atelier serait refusé plus tôt) : son projet ``<slug>-ws``, vivant et
    lancé de son dossier, N'EST PAS écarté par l'exclusion d'atelier
    (fix mineurs 09/12 — l'égalité exacte l'écartait à tort)."""
    ws_folder = f"{SLUG}-ws"
    app_dir = _make_app(parc, ws_folder, SLUG)
    _git(monkeypatch, origin=SSH_ORIGIN)
    _docker(monkeypatch, [_container(ws_folder, str(app_dir))])
    ident = await resolve_app_identity(SLUG)
    assert ident.folder == ws_folder
    assert ident.compose_project == ws_folder, \
        "le projet vivant du dossier <slug>-ws sans marqueur est une prod"


async def test_identity_truncates_the_wide_fallbacks_instead_of_a_dataerror(
        parc, monkeypatch, caplog):
    """Replis plus larges que les colonnes (fix mineurs 09/12) : un dossier
    de 150 caractères donne un ``compose_project`` tronqué à 100 ; un chemin
    dépassant la colonne ``host_path`` (512) est tronqué lui aussi — dans les
    deux cas journalisé, JAMAIS de ``DataError`` à l'écriture qui perdrait la
    résolution entière."""
    long_folder = "a" * 150          # limite Linux : 255 octets par composant
    app_dir = _make_app(parc, long_folder, SLUG)
    _git(monkeypatch, origin=SSH_ORIGIN)
    _docker_unavailable(monkeypatch)

    ident = await resolve_app_identity(SLUG)
    assert len(ident.compose_project) == 100, "tronqué à la largeur de la colonne"
    assert ident.compose_project == long_folder.lower()[:100]
    assert len(ident.path) <= 512

    # Le garde de host_path : un chemin plus large que la colonne est tronqué
    # et signalé (le disque de test ne peut pas porter un composant de 600
    # caractères — on remplace le résolveur, seul le chemin importe ici).
    huge = Path("/srv") / ("b" * 600)
    def _fake_resolve(slug):
        return huge
    monkeypatch.setattr(ident_mod, "_resolve_app_dir", _fake_resolve)
    with caplog.at_level(logging.WARNING, logger="hub.update_identity"):
        ident = await resolve_app_identity(SLUG)
    assert len(ident.path) == 512
    assert ident.path == str(huge)[:512]
    assert any("host_path" in record.getMessage()
               for record in caplog.records if record.name == "hub.update_identity")


async def test_identity_orphan_workshop_project_is_skipped(parc, monkeypatch):
    """Atelier fantôme (conteneurs -ws sans marqueur) pendant que la prod est
    arrêtée : repli sur le dossier — jamais le projet de l'atelier."""
    app_dir = _make_app(parc, FOLDER, SLUG)
    _git(monkeypatch, origin=SSH_ORIGIN)
    _docker(monkeypatch, [_container(f"{SLUG}-ws", str(app_dir))])
    ident = await resolve_app_identity(SLUG)
    assert ident.compose_project == "dossier_factures"


async def test_identity_does_not_guess_between_two_live_projects(
        parc, monkeypatch):
    """Deux projets distincts, ni atelier ni déductibles, lancés du même
    dossier : aucun n'est choisi — repli sur le `name:` du compose."""
    app_dir = _make_app(parc, FOLDER, SLUG,
                        compose="name: mon-projet\nservices: {}\n")
    _git(monkeypatch, origin=SSH_ORIGIN)
    _docker(monkeypatch, [_container("projet-a", str(app_dir)),
                          _container("projet-b", str(app_dir))])
    ident = await resolve_app_identity(SLUG)
    assert ident.compose_project == "mon-projet"


@pytest.mark.parametrize("docker, broken", [
    pytest.param({"available": False}, False, id="docker-indisponible"),
    pytest.param({"client_down": True}, False, id="client-absent"),
    pytest.param({"error": RuntimeError("socket down")}, True,
                 id="demon-muet"),
])
async def test_identity_without_docker_falls_back(parc, monkeypatch, caplog,
                                                  docker, broken):
    """Docker indisponible, client absent ou qui ne répond pas : comme « aucun
    conteneur » — le `name:` du compose, sinon le dossier.

    Indisponible n'est pas une panne : rien n'est journalisé (le scanner
    l'a déjà fait), sinon chaque résolution ajouterait un avertissement. Un
    démon qui échoue en cours de route, si : il est journalisé."""
    _make_app(parc, FOLDER, SLUG, compose="name: mon-projet\nservices: {}\n")
    _git(monkeypatch, origin=SSH_ORIGIN)
    _docker(monkeypatch, **docker)
    with caplog.at_level(logging.WARNING, logger="hub.update_identity"):
        ident = await resolve_app_identity(SLUG)
    assert ident.compose_project == "mon-projet"
    warnings = [record.getMessage() for record in caplog.records
                if record.name == "hub.update_identity"]
    assert bool(warnings) is broken
    if broken:
        assert "socket down" in warnings[0]


@pytest.mark.parametrize("compose, expected", [
    pytest.param("name: mon-projet\nservices: {}\n", "mon-projet", id="nu"),
    pytest.param("name: mon-projet # commentaire\nservices: {}\n",
                 "mon-projet", id="commente"),
    pytest.param("name: 'mon-projet' # guillemets\nservices: {}\n",
                 "mon-projet", id="simples-guillemets"),
    pytest.param("name: 'mon-projet' orphelin\nservices: {}\n",
                 "dossier_factures", id="guillemets-suivis-d-autre-chose"),
    pytest.param("name: 'mon-projet\nservices: {}\n", "dossier_factures",
                 id="guillemet-non-referme"),
    pytest.param('name: "mon-projet"\nservices: {}\n', "mon-projet",
                 id="doubles-guillemets"),
    pytest.param("name:mon-projet\nservices: {}\n", "dossier_factures",
                 id="sans-espace-apres-la-cle"),
    pytest.param("---\nname: mon-projet\n", "mon-projet",
                 id="debut-de-document"),
    pytest.param("services:\n  api:\n    name: imbrique\n",
                 "dossier_factures", id="name-d-un-service"),
    pytest.param("networks:\n  name: imbrique\n", "dossier_factures",
                 id="name-d-un-reseau"),
    pytest.param("name: ${PROJET:-defaut}\nservices: {}\n",
                 "dossier_factures", id="interpole"),
    pytest.param("name: app-${SUFFIX}\nservices: {}\n", "dossier_factures",
                 id="interpole-en-queue"),
    pytest.param("name: 'a b'\nservices: {}\n", "dossier_factures",
                 id="pas-un-nom-de-projet"),
    pytest.param("name:\nservices: {}\n", "dossier_factures", id="vide"),
    pytest.param("name: " + "x" * 101 + "\nservices: {}\n",
                 "dossier_factures", id="plus-large-que-la-colonne"),
    pytest.param(None, "dossier_factures", id="sans-compose"),
])
async def test_identity_falls_back_to_compose_name_then_folder(
        parc, monkeypatch, compose, expected):
    """Aucun conteneur vivant depuis le dossier : champ `name:` à la racine
    du docker-compose.yml (lecture simple, sans YAML), sinon dossier en
    minuscules. Une valeur qu'on ne lit pas en entier n'est pas un nom."""
    _make_app(parc, FOLDER, SLUG, compose=compose)
    _git(monkeypatch, origin=SSH_ORIGIN)
    ident = await resolve_app_identity(SLUG)
    assert ident.compose_project == expected


# ── Résolution : refus sur le dossier ──


async def test_identity_duplicate_slug_is_refused(parc, monkeypatch):
    """Deux dossiers déclarent APP_SLUG=<slug> — le dossier <slug> compris,
    qu'_app_dir prendrait sans voir le doublon : aucun n'est choisi."""
    _make_app(parc, SLUG, SLUG)
    _make_app(parc, "Copie_Factures", SLUG)
    _git(monkeypatch, origin=SSH_ORIGIN)
    with pytest.raises(IdentityError) as caught:
        await resolve_app_identity(SLUG)
    assert caught.value.reason == "duplicate_slug"
    assert "APP_SLUG" in caught.value.remedy


async def test_identity_refuses_slug_mismatch(parc):
    """Repli : APPS/<slug> existe mais son .env déclare un AUTRE slug — ce
    dossier est celui d'une autre app, jamais pris pour la sienne."""
    _make_app(parc, SLUG, "autre-app")
    with pytest.raises(IdentityError) as caught:
        await resolve_app_identity(SLUG)
    assert caught.value.reason == "slug_mismatch"
    assert caught.value.remedy


async def test_identity_refuses_unknown_slug(parc):
    """Aucun dossier ne déclare le slug et APPS/<slug> n'existe pas : le
    repli de _app_dir n'est pas un dossier — not_found."""
    with pytest.raises(IdentityError) as caught:
        await resolve_app_identity(SLUG)
    assert caught.value.reason == "not_found"
    assert caught.value.remedy


async def test_identity_accepts_a_folder_without_app_slug(parc, monkeypatch):
    """APPS/<slug> existe sans APP_SLUG dans son .env (app d'avant la
    déclaration) : c'est le repli historique, accepté comme le fait le
    résolveur du moteur."""
    _make_app(parc, SLUG, SLUG, declared=False)
    _git(monkeypatch, origin=SSH_ORIGIN)
    ident = await resolve_app_identity(SLUG)
    assert (ident.folder, ident.compose_project) == (SLUG, SLUG)


async def test_identity_refuses_active_workshop(parc, monkeypatch):
    """Marqueur .workshop.env dans le dossier résolu : l'atelier partage
    l'arbre de travail de la prod — on ne met pas à jour dessous."""
    app_dir = _make_app(parc, FOLDER, SLUG)
    (app_dir / ".workshop.env").write_text(f"APP_SLUG={SLUG}-ws\n")
    _git(monkeypatch, origin=SSH_ORIGIN)
    with pytest.raises(IdentityError) as caught:
        await resolve_app_identity(SLUG)
    assert caught.value.reason == "workshop_active"
    assert "atelier" in caught.value.remedy


async def test_identity_ignores_a_workshop_marker_elsewhere(parc, monkeypatch):
    """Seul compte le marqueur du dossier résolu : un atelier d'un autre
    dossier, même voisin, n'empêche pas celui-ci."""
    _make_app(parc, FOLDER, SLUG)
    _make_app(parc, "Voisine", "voisine-app")
    marker = parc / "Voisine" / ".workshop.env"
    marker.write_text("APP_SLUG=voisine-app-ws\n")
    _git(monkeypatch, origin=SSH_ORIGIN)
    ident = await resolve_app_identity(SLUG)
    assert ident.folder == FOLDER


async def test_identity_ignores_hidden_folders_like_the_parc_heuristic(
        parc, monkeypatch):
    """Un dossier en pointillés n'est pas une app : il ne fait pas un doublon
    (même règle que le scan de _app_dir)."""
    _make_app(parc, SLUG, SLUG)
    hidden = parc / ".sauvegarde"
    hidden.mkdir()
    (hidden / ".env").write_text(f"APP_SLUG={SLUG}\n")
    _git(monkeypatch, origin=SSH_ORIGIN)
    ident = await resolve_app_identity(SLUG)
    assert ident.folder == SLUG


@pytest.mark.parametrize("slug", [
    "../hors-parc", ".", "..", "a/b", "dossier/", "",
])
async def test_identity_never_leaves_the_apps_directory(parc, monkeypatch,
                                                         slug):
    """Un slug est un nom de dossier de APPS/, jamais un chemin : l'identité
    ne sort pas de APPS/, même si un dossier au-dehors déclare ce « slug » et
    possède un remote. Rien n'est exécuté."""
    hors = parc.parent / "hors-parc"
    hors.mkdir()
    (hors / ".env").write_text("APP_SLUG=../hors-parc\n")
    calls = _git(monkeypatch, origin={str(hors): SSH_ORIGIN,
                                       str(parc / ".." / "hors-parc"):
                                           SSH_ORIGIN})
    with pytest.raises(IdentityError) as caught:
        await resolve_app_identity(slug)
    assert caught.value.reason == "not_found"
    assert calls == []


async def test_an_unreadable_env_in_a_neighbour_does_not_break_resolution(
        parc, monkeypatch):
    """Un .env illisible dans un dossier voisin (classé avant) : ni erreur,
    ni repli sur un mauvais dossier — _app_dir, lui, renonce à son scan."""
    broken = parc / "000_Corrompu"
    broken.mkdir()
    (broken / ".env").write_bytes(b"\xff\xfeAPP_SLUG=x\n")
    _make_app(parc, FOLDER, SLUG)
    _git(monkeypatch, origin=SSH_ORIGIN)
    ident = await resolve_app_identity(SLUG)
    assert ident.folder == FOLDER


def test_folder_heuristic_follows_the_workshop_service(parc):
    """Le dossier résolu est celui de workshop_service._app_dir sur les cas
    nominaux — le Hub n'a pas deux heuristiques pour le même parc. Le seul
    écart voulu : un repli qui n'existe pas se refuse (not_found) au lieu de
    rendre un chemin fantôme."""
    import app.workshop_service as ws

    # un voisin classé avant, sans .env
    _make_app(parc, "000_Sans_Env", "sans-env", declared=False)
    _make_app(parc, "direct-app", "direct-app")       # dossier = slug
    _make_app(parc, "Dossier_Divergent", "divergent-app")
    _make_app(parc, "sans-declaration", "sans-declaration", declared=False)
    for slug in ("direct-app", "divergent-app", "sans-declaration"):
        assert ident_mod._resolve_app_dir(slug) == ws._app_dir(slug), slug
    with pytest.raises(IdentityError) as caught:
        ident_mod._resolve_app_dir("jamais-installee")
    assert caught.value.reason == "not_found"
    assert ws._app_dir("jamais-installee") == parc / "jamais-installee"


# ── Lecture seule, hors boucle, contre git lui-même ──


async def test_identity_reads_the_origin_of_a_real_repository(
        parc, isolated_git_home):
    """Contre git lui-même : l'origine est lue dans le dossier résolu, même
    quand il porte un autre nom que le slug."""
    app_dir = _make_app(parc, FOLDER, SLUG)
    _real_repo(app_dir, origin=SSH_ORIGIN)
    ident = await resolve_app_identity(SLUG)
    assert (ident.remote_url, ident.remote_scheme) == (NORMALIZED, "ssh")


async def test_identity_refuses_a_real_repository_without_remote(
        parc, isolated_git_home):
    app_dir = _make_app(parc, FOLDER, SLUG)
    _real_repo(app_dir)
    with pytest.raises(IdentityError) as caught:
        await resolve_app_identity(SLUG)
    assert caught.value.reason == "no_remote"


async def test_identity_resolution_never_writes(parc, isolated_git_home,
                                                monkeypatch):
    """Lecture seule stricte : nature, contenu, taille et date de modification
    du parc — dépôt git compris — inchangés, après une résolution réussie ET
    après un refus."""
    app_dir = _make_app(parc, FOLDER, SLUG,
                        compose="name: mon-projet\nservices: {}\n")
    _real_repo(app_dir, origin=SSH_ORIGIN)
    refused = _make_app(parc, "Hors_Depot", "hors-depot")
    _real_repo(refused)
    _docker(monkeypatch, [_container("mon-projet", str(app_dir))])
    before = _snapshot(parc)
    assert await resolve_app_identity(SLUG)
    with pytest.raises(IdentityError):
        await resolve_app_identity("hors-depot")
    assert _snapshot(parc) == before


async def test_identity_probes_run_outside_the_event_loop(parc, monkeypatch):
    """Disque (lecture des .env), git et Docker sont interrogés hors de la
    boucle d'événements : c'est la raison d'être de la coroutine."""
    _make_app(parc, FOLDER, SLUG)
    env_threads = []
    read_env_file = ident_mod._read_env_file

    def read_env_in_thread(path):
        env_threads.append(threading.get_ident())
        return read_env_file(path)

    monkeypatch.setattr(ident_mod, "_read_env_file", read_env_in_thread)
    git_calls = _git(monkeypatch, origin=SSH_ORIGIN)
    docker_calls = _docker(monkeypatch, [])
    await resolve_app_identity(SLUG)
    loop_thread = threading.get_ident()
    assert env_threads and git_calls and docker_calls
    probed_in = ({call["thread"] for call in git_calls + docker_calls}
                 | set(env_threads))
    assert probed_in.isdisjoint({loop_thread})


# ── Enregistrement sur la fiche ──


async def test_record_identity_writes_the_three_columns_and_nothing_else():
    """host_path, compose_project et remote_scheme sont écrits sur la fiche ;
    git_repo_url n'est pas réécrit ; la session n'est pas touchée (None
    passe) : ni add, ni flush, ni commit — la transaction est à l'appelant."""
    ident = HubAppIdentity(
        slug=SLUG, folder=FOLDER, path="/parc/APPS/Dossier_Factures",
        compose_project="projet-reel", remote_url=NORMALIZED,
        remote_scheme="ssh")
    fiche = NS(slug=SLUG, host_path=None, compose_project=None,
               remote_scheme=None, git_repo_url="https://git.example/ancien")
    await record_identity(None, fiche, ident)
    assert (fiche.host_path, fiche.compose_project, fiche.remote_scheme) == (
        "/parc/APPS/Dossier_Factures", "projet-reel", "ssh")
    assert fiche.git_repo_url == "https://git.example/ancien"


# ── Adoption du parc ──


class _ReadonlySession:
    """Session qui ne sait que lire : tout commit, flush ou add pendant
    l'adoption est un échec du test."""

    def __init__(self, session):
        self._session = session

    async def execute(self, *args, **kwargs):
        return await self._session.execute(*args, **kwargs)

    async def commit(self):
        raise AssertionError("l'adoption ne doit pas commit")

    async def flush(self):
        raise AssertionError("l'adoption ne doit pas flush")

    def add(self, *args, **kwargs):
        raise AssertionError("l'adoption ne doit rien ajouter à la session")


def _record_adoptions(monkeypatch):
    """Remplace record_identity par un enregistreur : l'écriture elle-même
    est éprouvée à part, sur un objet factice (les colonnes d'identité
    n'existent pas encore sur le modèle de cette branche). Rend la liste des
    (fiche, identité) reçues."""
    recorded = []

    async def recorder(db, app, ident):
        recorded.append((app, ident))

    monkeypatch.setattr(ident_mod, "record_identity", recorder)
    return recorded


async def _fiche(db, slug, **fields):
    fields.setdefault("git_repo_url", NORMALIZED)
    app = Application(name=slug, slug=slug, api_url=f"http://{slug}:9000",
                      **fields)
    db.add(app)
    await db.commit()
    return app


async def _adoption_parc(tmp_path, monkeypatch):
    root = tmp_path / "APPS"
    root.mkdir()
    monkeypatch.setattr(get_settings(), "apps_host_path", str(root))
    _docker_unavailable(monkeypatch)
    return root


async def test_adoption_scan_records_and_reports(async_session, tmp_path,
                                                 monkeypatch):
    """Les fiches éligibles sont résolues ET enregistrées ; celle qui ne
    résout pas figure au rapport avec sa raison et son remède, sans arrêter
    le scan et sans être enregistrée. Rien n'est commité."""
    parc = await _adoption_parc(tmp_path, monkeypatch)
    _make_app(parc, FOLDER, SLUG)
    _make_app(parc, "Hors_Depot", "hors-depot")
    _git(monkeypatch, origin={str(parc / FOLDER): SSH_ORIGIN})
    recorded = _record_adoptions(monkeypatch)
    await _fiche(async_session, SLUG)
    await _fiche(async_session, "hors-depot")

    result = await adoption_scan(_ReadonlySession(async_session))

    assert list(result) == ["adopted", "unresolved"]
    assert result["adopted"] == [SLUG]
    [entry] = result["unresolved"]
    assert list(entry) == ["slug", "reason", "remedy"]
    assert (entry["slug"], entry["reason"]) == ("hors-depot", "no_remote")
    assert entry["remedy"]
    [(fiche, ident)] = recorded
    assert fiche.slug == SLUG
    assert (ident.path, ident.compose_project, ident.remote_scheme) == (
        str(parc / FOLDER), "dossier_factures", "ssh")


async def test_adoption_scan_only_resolves_eligible_fiches(async_session,
                                                           tmp_path,
                                                           monkeypatch):
    """Sont écartées, sans être résolues : fiche en attente ou rejetée,
    atelier, distante, non gérée, sans dépôt déclaré (absent, vide ou réduit à
    des blancs). Une fiche dont is_remote est NULL (ligne ancienne) est
    locale, donc adoptée."""
    parc = await _adoption_parc(tmp_path, monkeypatch)
    _make_app(parc, "Locale_Null", "locale-null")
    _make_app(parc, "En_Attente", "en-attente")
    _make_app(parc, "atelier-ws", "atelier-ws")
    _make_app(parc, "Distante", "distante")
    _make_app(parc, "Non_Geree", "non-geree")
    _make_app(parc, "Sans_Depot", "sans-depot")
    await _fiche(async_session, "locale-null")
    await _fiche(async_session, "en-attente",
                 approval_status=ApprovalStatus.pending)
    await _fiche(async_session, "rejetee",
                 approval_status=ApprovalStatus.rejected)
    await _fiche(async_session, "atelier-ws", is_workshop=True)
    await _fiche(async_session, "distante", is_remote=True)
    await _fiche(async_session, "non-geree", is_unmanaged=True)
    await _fiche(async_session, "sans-depot", git_repo_url=None)
    await _fiche(async_session, "vide-depot", git_repo_url="")
    await _fiche(async_session, "blanc-depot", git_repo_url="   ")
    # un NULL réel : à l'INSERT, le modèle applique son défaut Python (False)
    await async_session.execute(
        update(Application).where(Application.slug == "locale-null")
        .values(is_remote=None))
    await async_session.commit()
    calls = _git(monkeypatch, origin={str(parc / "Locale_Null"): SSH_ORIGIN})
    recorded = _record_adoptions(monkeypatch)

    result = await adoption_scan(_ReadonlySession(async_session))

    assert result == {"adopted": ["locale-null"], "unresolved": []}
    assert [fiche.slug for fiche, _ in recorded] == ["locale-null"]
    # git n'a été interrogé que pour la fiche éligible
    assert [call["cmd"][call["cmd"].index("-C") + 1] for call in calls] == [
        str(parc / "Locale_Null")]


async def test_adoption_scan_reports_fiches_in_slug_order(async_session,
                                                          tmp_path,
                                                          monkeypatch):
    """Un rapport déterministe : les fiches sont traitées par slug croissant,
    quel que soit l'ordre d'insertion."""
    parc = await _adoption_parc(tmp_path, monkeypatch)
    for folder, slug in (("Zed_App", "zed-app"), ("Be_App", "be-app"),
                         ("Ad_App", "ad-app")):
        _make_app(parc, folder, slug)
    await _fiche(async_session, "zed-app")
    await _fiche(async_session, "be-app")
    await _fiche(async_session, "ad-app")
    _git(monkeypatch, origin=SSH_ORIGIN)
    recorded = _record_adoptions(monkeypatch)

    result = await adoption_scan(_ReadonlySession(async_session))

    assert result == {"adopted": ["ad-app", "be-app", "zed-app"],
                      "unresolved": []}
    assert [ident.folder for _, ident in recorded] == ["Ad_App", "Be_App",
                                                       "Zed_App"]


async def test_adoption_scan_on_an_empty_parc_is_empty(async_session, tmp_path,
                                                       monkeypatch):
    await _adoption_parc(tmp_path, monkeypatch)
    _record_adoptions(monkeypatch)
    result = await adoption_scan(_ReadonlySession(async_session))
    assert result == {"adopted": [], "unresolved": []}
