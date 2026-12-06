# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""
Table m2m_heal_state — état persistant des impasses M2M (spec 2026-12-06, § 6.2).

Une ligne par app : compteur de refus « jeton absent » de la porte de
ré-inscription, horodatages de l'impasse et des réparations. Gardes sur la
migration 073 (idempotente, clé étrangère avec cascade, aucun point-virgule
en commentaire) et aller-retour en base du modèle.
"""
from pathlib import Path

import pytest
from sqlalchemy import select

from app.models import Application, M2MHealState

MIGRATIONS = Path(__file__).resolve().parents[1] / "migrations"


def test_migration_073_is_idempotent():
    sql = (MIGRATIONS / "073_create_m2m_heal_state.sql").read_text(encoding="utf-8")
    assert "CREATE TABLE IF NOT EXISTS m2m_heal_state (" in sql
    assert "REFERENCES applications(slug) ON DELETE CASCADE" in sql
    assert ";" not in "".join(line for line in sql.splitlines() if line.strip().startswith("--"))


@pytest.mark.asyncio
async def test_state_row_round_trips(async_session):
    async_session.add(Application(name="Guard App", slug="guard-app", api_url="http://localhost:8000"))
    async_session.add(M2MHealState(app_slug="guard-app", refusals=3, last_error="push_denied"))
    await async_session.commit()
    row = (await async_session.execute(select(M2MHealState))).scalar_one()
    assert (row.refusals, row.heal_times, row.last_error) == (3, "[]", "push_denied")
