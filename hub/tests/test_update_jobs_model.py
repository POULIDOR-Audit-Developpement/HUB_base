# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""
Table miroir `update_jobs`, états du moteur, colonnes d'identité des apps
(spec 2026-12-06, § 14 et § 16 — livraison 3, tâche 4).

`hub-api` devient client du moteur de jobs de l'hôte. La source de vérité d'un
job reste le journal de l'hôte (spec § 8) : `update_jobs` n'en est que le
MIROIR, alimenté par la tâche de fond (tâche 6) et lu par l'UI.

Gardes vérifiées ici :
- modèle : aller-retour en base de toutes les colonnes (JSON compris), et jeu
  de colonnes exactement celui du contrat (les tâches 6 à 9 l'écrivent) ;
- états : les 12 états du moteur se répartissent sans reste ni doublon entre
  `TERMINAL_STATES` et `ACTIVE_STATES`, et le vocabulaire du moteur tient dans
  les colonnes (PostgreSQL refuse, il ne tronque pas) ;
- identité : `host_path`, `compose_project`, `remote_scheme` sont nullable
  (l'INSERT de la migration 026 ne les porte pas — garde
  `test_migration_026_insert_covers_all_required_columns`) et restent NULL
  tant que l'identité n'est pas résolue ;
- migrations 074 (table), 075 (colonnes d'identité) et 077 (notification du
  verdict + point de restauration, livraison 4) : mêmes colonnes que les
  modèles (une installation mise à jour doit offrir le schéma d'une
  installation neuve), idempotentes, sans point-virgule en commentaire. La
  074 est exécutée pour de vrai par le runner sur SQLite (DDL commun aux deux
  dialectes) ; la 075 et la 077 (`ADD COLUMN IF NOT EXISTS`, syntaxe
  PostgreSQL) sont contrôlées sur leur texte. La 074 ne touche pas
  `app_deployments`.
"""
import re
import shutil
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import inspect, select, text
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlalchemy.schema import CreateColumn

from app import database as db_module
from app.database import Base, _strip_sql_comments, apply_migrations
from app.models import UpdateJob, ACTIVE_STATES, TERMINAL_STATES, Application

# Harnais du runner de migrations (engine SQLite isolé, dossier de migrations
# forcé) : les mêmes outils que tests/test_migrations_runner.py.
from tests.test_migrations_runner import _patch_migrations_dir, temp_engine  # noqa: F401

MIGRATIONS = Path(__file__).resolve().parents[1] / "migrations"
MIGRATION_074 = "074_create_update_jobs.sql"
MIGRATION_075 = "075_app_identity_columns.sql"
MIGRATION_077 = "077_update_job_notifications.sql"

# Les types du modèle sont compilés pour PostgreSQL : le DDL que `create_all`
# émet sur les installations du parc, à comparer mot pour mot aux migrations.
POSTGRESQL = postgresql.dialect()

# Jeux de colonnes figés par le plan (les tâches 5 à 9 les écrivent et les
# lisent) : (nom, type, taille, nullable), dans l'ordre du modèle.
UPDATE_JOB_COLUMNS = [
    ("id", "VARCHAR", 80, False),             # identifiant du moteur, 75 caractères au plus
    ("kind", "VARCHAR", 10, False),           # app | hub
    ("subject", "VARCHAR", 100, False),       # slug de l'app, « hub » pour le Hub
    ("state", "VARCHAR", 24, False),          # cf. TERMINAL_STATES / ACTIVE_STATES
    ("step", "VARCHAR", 32, True),
    ("plan", "JSON", None, True),
    ("verdict", "JSON", None, True),
    ("versions", "JSON", None, True),
    ("timings", "JSON", None, True),
    ("mode", "VARCHAR", 16, True),            # update | install
    ("origin", "VARCHAR", 16, True),          # ui | cli
    ("triggered_by", "VARCHAR", 100, True),
    ("switch_started", "BOOLEAN", None, False),
    ("created_at", "TIMESTAMP", None, True),
    ("updated_at", "TIMESTAMP", None, True),
    ("started_at", "TIMESTAMP", None, True),
    ("finished_at", "TIMESTAMP", None, True),
    # Livraison 4 (tâche 2) : en fin de modèle car posées par ALTER (la 077),
    # jamais au milieu — SQLite n'insère une colonne qu'en bout de table.
    ("notified", "BOOLEAN", None, False),     # verdict déjà notifié (une fois par job)
    ("restore_point", "TEXT", None, True),    # chemin du manifeste du point de restauration
    ("rollback_tags", "JSON", None, True),    # étiquettes des images conservées (retour manuel)
]
# Les colonnes nées avec la livraison 4 : la 074 ne les porte pas (l'ordre du
# modèle est le sien, bout de table), la 077 les ajoute.
L4_MIRROR_COLUMNS = ("notified", "restore_point", "rollback_tags")
IDENTITY_COLUMNS = [
    ("host_path", "VARCHAR", 512, True),      # dossier réel de l'app sur l'hôte
    ("compose_project", "VARCHAR", 100, True),  # projet Docker Compose réel
    ("remote_scheme", "VARCHAR", 16, True),   # https | ssh | none
]

# Les 12 états que le moteur écrit au journal de l'hôte
# (hubctl_cli/engine_journal.py et engine_tx.py, relevé sur 0.30.0), dans
# l'ordre du cycle de vie d'un job : file, exécution, attentes, verdicts.
ENGINE_STATES = (
    "queued",                # créé, en file
    "preparing",             # préparation (contrôles, fetch, build…)
    "awaiting_approval",     # plan prêt, attente de l'approbation d'un admin
    "blocked_host_step",     # étape hôte à lancer (sudo ./install.sh)
    "running",               # bascule en cours
    "rolling_back",          # retour arrière en cours
    "interrupted",           # coupé avant la bascule, reprise d'un clic
    "succeeded",
    "failed",
    "rolled_back",
    "rollback_failed",
    "cancelled",
)

T0 = datetime(2026, 12, 9, 7, 30, 0)


# ===== Modèle =====


def _model_columns(table) -> list[tuple[str, str, int | None, bool]]:
    """Colonnes d'une table du modèle, dans l'ordre : (nom, type, taille, nullable).

    Les types sont compilés pour PostgreSQL : le DDL que `create_all` émet sur
    les installations du parc, à comparer mot pour mot à celui des migrations.
    `TIMESTAMP WITHOUT TIME ZONE` (rendu de SQLAlchemy) est le type
    `TIMESTAMP` des migrations : même type PostgreSQL, orthographié pareil
    pour la comparaison.
    """
    columns = []
    for col in table.columns:
        name, _, size = col.type.compile(dialect=POSTGRESQL).partition("(")
        name = "TIMESTAMP" if name == "TIMESTAMP WITHOUT TIME ZONE" else name
        columns.append((col.name, name, int(size.rstrip(")")) if size else None, col.nullable))
    return columns


def _identity_columns(table) -> list[tuple[str, str, int | None, bool]]:
    """Les colonnes d'identité d'une table, dans l'ordre du contrat."""
    wanted = {entry[0] for entry in IDENTITY_COLUMNS}
    return [entry for entry in _model_columns(table) if entry[0] in wanted]


def test_update_job_columns_match_the_contract():
    """Table, clé primaire et jeu de colonnes exactement ceux du plan."""
    assert UpdateJob.__tablename__ == "update_jobs"
    assert list(UpdateJob.__table__.primary_key.columns.keys()) == ["id"]
    assert _model_columns(UpdateJob.__table__) == UPDATE_JOB_COLUMNS
    # `switch_started` a son défaut côté serveur, donc posé par `create_all`
    # comme par la migration 074 : un INSERT SQL nu qui omet la colonne (celui
    # de la 076, tâche 9) est accepté sur toute installation.
    ddl = str(CreateColumn(UpdateJob.__table__.c.switch_started).compile(dialect=POSTGRESQL))
    assert ddl.upper().startswith("SWITCH_STARTED BOOLEAN DEFAULT")
    assert ddl.upper().endswith("NOT NULL")
    # `notified` (livraison 4, tâche 2) : même motif — défaut côté serveur,
    # identique que la table vienne de create_all ou des migrations 074 + 077.
    ddl = str(CreateColumn(UpdateJob.__table__.c.notified).compile(dialect=POSTGRESQL))
    assert ddl.upper().startswith("NOTIFIED BOOLEAN DEFAULT")
    assert ddl.upper().endswith("NOT NULL")


def test_terminal_and_active_states_partition():
    """Les 12 états du moteur : aucun oubli, aucun doublon, chevauchement vide."""
    assert len(ENGINE_STATES) == 12
    assert TERMINAL_STATES == ("succeeded", "failed", "rolled_back", "rollback_failed", "cancelled")
    assert ACTIVE_STATES == (
        "queued", "preparing", "awaiting_approval", "blocked_host_step",
        "running", "rolling_back", "interrupted",
    )
    # Aucun doublon (un tuple peut en porter sans que set() le signale)
    assert len(TERMINAL_STATES) == len(set(TERMINAL_STATES))
    assert len(ACTIVE_STATES) == len(set(ACTIVE_STATES))
    # Partition : disjoints, couverture exacte
    assert not set(TERMINAL_STATES) & set(ACTIVE_STATES)
    assert set(TERMINAL_STATES) | set(ACTIVE_STATES) == set(ENGINE_STATES)
    for state in ENGINE_STATES:
        assert (state in TERMINAL_STATES) != (state in ACTIVE_STATES), state


def test_engine_vocabulary_fits_the_columns():
    """PostgreSQL refuse une valeur plus longue que la colonne : tout ce que le
    moteur écrit doit tenir, sinon le miroir d'un job ne pourrait plus s'écrire."""
    columns = UpdateJob.__table__.columns
    vocabulary = {
        "state": ENGINE_STATES,
        "kind": ("app", "hub", "rollback"),
        # Les 14 étapes du moteur (dont install_finalize, livraison 3)
        "step": (
            "identity", "prechecks", "fetch", "workspace", "socle", "env", "build",
            "images", "host_steps", "restore_point", "switch", "rollback",
            "install_undo", "install_finalize",
        ),
        "mode": ("update", "install"),
        "origin": ("ui", "cli", "legacy"),  # legacy : historique migré par la 076 (tâche 9)
    }
    assert set(vocabulary) <= set(columns.keys())
    for name, values in vocabulary.items():
        assert all(len(value) <= columns[name].type.length for value in values), name


# Toutes les colonnes du modèle, valeurs distinctes de leurs défauts.
JOB_VALUES = {
    "id": "20261209-073000-app-exemple-app-1a2b",
    "kind": "app",
    "subject": "exemple-app",
    "state": "awaiting_approval",
    "step": "prechecks",
    "plan": {
        "from_version": "1.2.3", "to_version": "1.3.0",
        "env": {"missing_required": ["SMTP_HOST"]},
    },
    "verdict": {"reason": "awaiting_approval"},
    "versions": {"from": "1.2.3", "to": "1.3.0"},
    "timings": {"fetch": 4.2, "build": 61.0},
    "mode": "update",
    "origin": "ui",
    "triggered_by": "admin",
    "switch_started": True,
    "notified": True,
    "restore_point": "/var/lib/hubctl/restore/"
                     "20261209-073000-app-exemple-app-1a2b/manifest.json",
    "rollback_tags": ["exemple-app:1.2.3", "exemple-app:rollback-1a2b"],
    "created_at": T0,
    "updated_at": T0 + timedelta(seconds=3),
    "started_at": T0 + timedelta(seconds=1),
    "finished_at": T0 + timedelta(minutes=9),
}


@pytest.mark.asyncio
async def test_update_job_round_trip(async_session):
    """Une ligne complète survit à un commit puis à une relecture par une autre
    session (JSON compris)."""
    assert set(JOB_VALUES) == set(UpdateJob.__table__.columns.keys())  # le test exerce toutes les colonnes
    async_session.add(UpdateJob(**JOB_VALUES))
    await async_session.commit()

    async with db_module.async_session_maker() as reader:
        row = (await reader.execute(
            select(UpdateJob).where(UpdateJob.id == JOB_VALUES["id"])
        )).scalar_one()
        for name, value in JOB_VALUES.items():
            assert getattr(row, name) == value, name


@pytest.mark.asyncio
async def test_update_job_minimal_row_defaults(async_session):
    """Un job que le moteur vient de créer (state queued) : tout est NULL, sauf
    `switch_started` et `notified` (faux — défauts côté serveur comme côté
    Python)."""
    async_session.add(UpdateJob(
        id="20261209-073000-app-exemple-app-1a2b", kind="app",
        subject="exemple-app", state="queued",
    ))
    await async_session.commit()
    async_session.expunge_all()

    row = await async_session.get(UpdateJob, "20261209-073000-app-exemple-app-1a2b")
    assert row.switch_started is False
    assert row.notified is False
    optional = [name for name in JOB_VALUES
                if name not in ("id", "kind", "subject", "state",
                                "switch_started", "notified")]
    assert [name for name in optional if getattr(row, name) is not None] == []


# L'identifiant du moteur (`engine_journal.new_job_id` :
# `AAAAMMJJ-HHMMSS-<kind>-<sujet>-<4 hex>`) fait 22 + longueur du kind +
# longueur du sujet : jusqu'à 75 caractères (kind « app », slug de 50, la
# taille de `Application.slug`). Une colonne de 64 refusait tout slug de plus
# de 39 caractères.
FULL_LENGTH_SLUGS = [42, 50]  # 42 : identifiant de 67 (débordait 64) ; 50 : 75, le maximum


@pytest.mark.parametrize("slug_length", FULL_LENGTH_SLUGS)
@pytest.mark.asyncio
async def test_update_job_id_round_trips_at_full_engine_length(async_session, slug_length):
    """Un identifiant de job au format réel du moteur, de 67 puis 75 caractères,
    fait l'aller-retour sans troncature — et la colonne le couvre."""
    slug = ("exemple-app-avec-un-slug-de-" + "x" * slug_length)[:slug_length]
    job_id = f"20261209-073000-app-{slug}-1a2b"
    assert len(job_id) == 22 + len("app") + slug_length

    async_session.add(UpdateJob(id=job_id, kind="app", subject=slug, state="queued"))
    await async_session.commit()
    async_session.expunge_all()

    row = await async_session.get(UpdateJob, job_id)
    assert row.id == job_id

    # SQLite (la suite) ne contrôle pas la taille d'un VARCHAR ; PostgreSQL,
    # lui, refuse sans tronquer. La largeur déclarée doit donc couvrir
    # l'identifiant le plus long. Celle de la migration 074 est comparée à
    # celle du modèle par test_migration_074_declares_the_model_table.
    assert UpdateJob.__table__.c.id.type.length >= 22 + len("app") + 50


# ===== Identité d'une app =====


@pytest.mark.asyncio
async def test_identity_columns_nullable(async_session):
    """Les trois colonnes d'identité existent, nullable et sans défaut serveur :
    une fiche reste enregistrable sans elles (NULL tant que l'identité n'est
    pas résolue), et les valeurs résolues font l'aller-retour. Une colonne NOT
    NULL casserait l'INSERT de la migration 026 (garde dédiée dans
    test_migrations_runner.py)."""
    columns = Application.__table__.columns
    assert _identity_columns(Application.__table__) == IDENTITY_COLUMNS
    for name, _, _, _ in IDENTITY_COLUMNS:
        assert columns[name].nullable is True, name
        assert columns[name].server_default is None, name

    application = Application(name="Exemple", slug="exemple-app", api_url="http://localhost:8000")
    async_session.add(application)
    await async_session.commit()
    app_id = application.id
    async_session.expunge_all()

    row = await async_session.get(Application, app_id)
    assert (row.host_path, row.compose_project, row.remote_scheme) == (None, None, None)

    row.host_path = "/data/apps/Exemple_app"
    row.compose_project = "exemple_app"
    row.remote_scheme = "ssh"
    await async_session.commit()
    async_session.expunge_all()

    row = await async_session.get(Application, app_id)
    assert (row.host_path, row.compose_project, row.remote_scheme) == (
        "/data/apps/Exemple_app", "exemple_app", "ssh",
    )


# ===== Migrations 074 / 075 =====


def _read_migration(name: str) -> str:
    return (MIGRATIONS / name).read_text(encoding="utf-8")


def _comment_text(sql: str) -> str:
    return "\n".join(line for line in sql.splitlines() if line.strip().startswith("--"))


def _runner_statements(sql: str) -> list[str]:
    """Statements exécutables d'une migration, tels que le runner les découpe
    (découpage sur `;` PUIS retrait des lignes de commentaire)."""
    return [
        " ".join(fragment.split())
        for fragment in (_strip_sql_comments(part) for part in sql.split(";"))
        if fragment.strip()
    ]


def _create_table_columns(sql: str, table: str) -> list[tuple[str, str, int | None, bool]]:
    """Colonnes du `CREATE TABLE IF NOT EXISTS <table>` d'une migration, dans
    l'ordre du SQL : (nom, type, taille, nullable). Lu en dialecte PostgreSQL,
    où `PRIMARY KEY` implique `NOT NULL`."""
    body = re.search(rf"CREATE TABLE IF NOT EXISTS {table} \((.*?)\n\)", sql, re.DOTALL).group(1)
    columns = []
    for line in body.strip().splitlines():
        name, type_, *rest = line.strip().rstrip(",").split()
        match = re.fullmatch(r"([A-Z]+)(?:\((\d+)\))?", type_)
        assert match, f"type SQL inattendu dans {table}.{name} : {type_!r}"
        qualifiers = " ".join(rest).upper()
        nullable = "NOT NULL" not in qualifiers and "PRIMARY KEY" not in qualifiers
        columns.append((name, match.group(1), int(match.group(2)) if match.group(2) else None, nullable))
    return columns


def _added_columns(statements: list[str], table: str) -> list[tuple[str, str, int | None, bool]]:
    """Colonnes que des statements `ALTER TABLE <table> ADD COLUMN IF NOT
    EXISTS <nom> <type>` ajoutent (donc nullable : tout autre qualificatif,
    dont NOT NULL, fait échouer l'analyse)."""
    columns = []
    for statement in statements:
        match = re.fullmatch(rf"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS (\w+) ([A-Z]+)(?:\((\d+)\))?", statement)
        assert match, f"statement inattendu : {statement!r}"
        columns.append((match.group(1), match.group(2), int(match.group(3)) if match.group(3) else None, True))
    return columns


def test_migration_074_declares_the_model_table():
    """La 074 est le DDL de `create_all`, écrit à la main — tel que la
    livraison 3 l'a posé : mêmes colonnes (ordre, type, taille, nullabilité),
    même défaut serveur, et les index aux noms que `create_all` donne
    (`ix_<table>_<colonne>`), sans quoi une installation neuve porterait
    l'index deux fois. Les trois colonnes de la livraison 4 (notification du
    verdict + point de restauration) n'en font pas partie : posées par ALTER
    (la 077) — SQLite ne les insère qu'en bout de table, le modèle les
    déclare donc aussi en bout."""
    sql = _read_migration(MIGRATION_074)
    assert ";" not in _comment_text(sql)
    statements = _runner_statements(sql)

    assert _create_table_columns(sql, "update_jobs") == [
        entry for entry in _model_columns(UpdateJob.__table__)
        if entry[0] not in L4_MIRROR_COLUMNS
    ]
    assert "switch_started BOOLEAN NOT NULL DEFAULT FALSE" in statements[0]
    assert statements[1:] == [
        "CREATE INDEX IF NOT EXISTS ix_update_jobs_subject ON update_jobs (subject)",
        "CREATE INDEX IF NOT EXISTS ix_update_jobs_state ON update_jobs (state)",
    ]


def test_migration_074_leaves_app_deployments_to_the_076():
    """Décision du préflight T4↔T9 : `app_deployments` et son modèle restent en
    place tant que des routes les lisent (tâches 6 à 8). Leur historique est
    migré puis la table retirée par la 076 — jamais ici."""
    statements = _runner_statements(_read_migration(MIGRATION_074))
    assert "app_deployments" not in " ".join(statements).upper()


def test_migration_075_adds_nullable_identity_columns():
    """La 075 ajoute exactement les trois colonnes d'identité du contrat, par
    `ADD COLUMN IF NOT EXISTS` (rejouée sans effet après `create_all` sur une
    installation neuve) et nullable (aucune valeur imposée à une base existante)."""
    sql = _read_migration(MIGRATION_075)
    assert ";" not in _comment_text(sql)
    statements = _runner_statements(sql)

    assert statements == [
        "ALTER TABLE applications ADD COLUMN IF NOT EXISTS host_path VARCHAR(512)",
        "ALTER TABLE applications ADD COLUMN IF NOT EXISTS compose_project VARCHAR(100)",
        "ALTER TABLE applications ADD COLUMN IF NOT EXISTS remote_scheme VARCHAR(16)",
    ]
    assert _added_columns(statements, "applications") == IDENTITY_COLUMNS
    # Et le modèle déclare les mêmes
    assert _identity_columns(Application.__table__) == IDENTITY_COLUMNS


def test_migration_077_adds_the_notification_columns():
    """La 077 (livraison 4, tâche 2) ajoute exactement les trois colonnes du
    miroir nées avec la livraison : `notified` NOT NULL à défaut serveur
    false (les lignes migrées par la 076 naissent non notifiées), le chemin
    du manifeste du point de restauration et les étiquettes du retour
    manuel, tous deux nullable. `ADD COLUMN IF NOT EXISTS` : rejouable après
    `create_all` sur une installation neuve, sans effet."""
    sql = _read_migration(MIGRATION_077)
    assert ";" not in _comment_text(sql)
    statements = _runner_statements(sql)

    assert statements == [
        "ALTER TABLE update_jobs ADD COLUMN IF NOT EXISTS notified BOOLEAN NOT NULL DEFAULT false",
        "ALTER TABLE update_jobs ADD COLUMN IF NOT EXISTS restore_point TEXT",
        "ALTER TABLE update_jobs ADD COLUMN IF NOT EXISTS rollback_tags JSON",
    ]
    # Mêmes colonnes que le modèle (ordre compris — bout de table).
    model = [entry for entry in _model_columns(UpdateJob.__table__)
             if entry[0] in L4_MIRROR_COLUMNS]
    assert model == [
        ("notified", "BOOLEAN", None, False),
        ("restore_point", "TEXT", None, True),
        ("rollback_tags", "JSON", None, True),
    ]


async def _apply_real_migrations(names: tuple[str, ...], tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Joue des migrations réelles du dépôt par le vrai runner."""
    directory = tmp_path / "migrations"
    directory.mkdir(exist_ok=True)
    for name in names:
        shutil.copyfile(MIGRATIONS / name, directory / name)
    _patch_migrations_dir(monkeypatch, directory)
    await apply_migrations()


async def _forget_migration(engine: AsyncEngine, version: str) -> None:
    """Efface la trace d'une migration pour que le runner la rejoue."""
    async with engine.begin() as conn:
        await conn.execute(text("DELETE FROM schema_migrations WHERE version = :version"), {"version": version})


async def _shape(engine: AsyncEngine, table: str) -> tuple[list, list]:
    """La table telle que le SGBD l'expose : colonnes (nom, type, nullabilité,
    défaut) et index (nom, colonnes)."""
    def _inspected(sync_conn):
        inspector = inspect(sync_conn)
        return (
            [(c["name"], str(c["type"]), c["nullable"], c.get("default")) for c in inspector.get_columns(table)],
            sorted((index["name"], tuple(index["column_names"])) for index in inspector.get_indexes(table)),
        )

    async with engine.connect() as conn:
        return await conn.run_sync(_inspected)


async def _rows(engine: AsyncEngine) -> list[tuple]:
    async with engine.connect() as conn:
        return (await conn.execute(text(
            "SELECT id, kind, subject, state, switch_started FROM update_jobs ORDER BY id"
        ))).all()


def _is_false(value) -> bool:
    """Faux, selon le SGBD : booléen sous PostgreSQL, 0 ou le texte 'false'
    selon que la table vient de la migration ou de `create_all` sous SQLite."""
    return value is False or str(value).lower() in ("0", "false")


JOB_INDEXES = [("ix_update_jobs_state", ("state",)), ("ix_update_jobs_subject", ("subject",))]


@pytest.mark.asyncio
async def test_migration_074_replays_after_create_all(temp_engine, tmp_path, monkeypatch):
    """Installation neuve : `init_db` exécute `create_all` AVANT le runner, la
    table existe donc déjà (et une ligne de job déjà) quand la 074 passe. Elle
    ne change ni le schéma ni les données, ne double aucun index — et son SQL
    reste rejouable (version oubliée, seconde passe)."""
    async with temp_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.execute(text(
            "INSERT INTO update_jobs (id, kind, subject, state) "
            "VALUES ('job-fresh', 'app', 'exemple-app', 'queued')"
        ))
    before = await _shape(temp_engine, "update_jobs")
    assert before[1] == JOB_INDEXES  # ceux que create_all tire du modèle

    await _apply_real_migrations((MIGRATION_074,), tmp_path, monkeypatch)
    await _forget_migration(temp_engine, "074")
    await _apply_real_migrations((MIGRATION_074,), tmp_path, monkeypatch)

    assert await _shape(temp_engine, "update_jobs") == before
    # La ligne a survécu aux deux passes : cet INSERT nu, qui omet
    # switch_started, a été accepté grâce au défaut posé par create_all
    rows = [tuple(row) for row in await _rows(temp_engine)]
    assert len(rows) == 1 and rows[0][:4] == ("job-fresh", "app", "exemple-app", "queued")
    assert _is_false(rows[0][4])


@pytest.mark.asyncio
async def test_migration_074_creates_the_table_alone(temp_engine, tmp_path, monkeypatch):
    """Sans `create_all` (rejeu par un administrateur, base existante), la 074
    crée `update_jobs` telle que le modèle la décrit MOINS les trois colonnes
    nées avec la livraison 4 — posées par la 077, `ADD COLUMN IF NOT EXISTS`
    étant une syntaxe PostgreSQL jamais exécutée sur SQLite (même traitement
    que la 075 : contrôlée sur son texte par
    test_migration_077_adds_the_notification_columns, qui vérifie qu'elle
    ajoute exactement les colonnes manquantes). Ordre compris : SQLite
    n'insère une colonne ALTER qu'en bout de table, le modèle les déclare
    donc en bout aussi. Et la 074 se rejoue sans effet."""
    async with temp_engine.begin() as conn:
        await conn.run_sync(
            Base.metadata.create_all,
            tables=[t for t in Base.metadata.sorted_tables if t.name != "update_jobs"],
        )
    await _apply_real_migrations((MIGRATION_074,), tmp_path, monkeypatch)
    created = await _shape(temp_engine, "update_jobs")
    await _forget_migration(temp_engine, "074")                      # le même SQL, une seconde fois
    await _apply_real_migrations((MIGRATION_074,), tmp_path, monkeypatch)

    columns, indexes = await _shape(temp_engine, "update_jobs")
    # Mêmes colonnes (hors livraison 4), dans le même ordre. Nullabilité
    # comparée hors clé primaire : sous SQLite une clé primaire n'implique
    # pas NOT NULL (elle le fait sous PostgreSQL) — `create_all` le déclare
    # donc lui-même.
    model = [(col.name, col.nullable) for col in UpdateJob.__table__.columns
             if not col.primary_key and col.name not in L4_MIRROR_COLUMNS]
    assert [(c[0], c[2]) for c in columns if c[0] != "id"] == model
    assert [c[0] for c in columns] == [col.name for col in UpdateJob.__table__.columns
                                       if col.name not in L4_MIRROR_COLUMNS]
    assert indexes == JOB_INDEXES
    assert (columns, indexes) == created
