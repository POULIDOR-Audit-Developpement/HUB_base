# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""
Localisation du conteneur API d'une app pour la réparation M2M (spec
2026-12-06, § 6.3.1) : `find_api_containers` pur — statut `running`,
`APP_SLUG=<slug>` dans l'environnement, service compose `api` (à défaut nom
`<slug>-api`), hors atelier (projet ne finissant pas par `-ws`) — et
`find_api_container` : exactement un candidat, sinon `HealError`. Aucun test
ne touche au Docker réel : `_list_containers` est toujours remplacé.
"""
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
