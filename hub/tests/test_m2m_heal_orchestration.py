# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""
Orchestration de la réparation M2M (spec 2026-12-06, § 6.3 et § 6.4) :
`heal_app` — préconditions, garde propriétaire, cadence, rotation unique,
poussée, attente d'adoption — `start_heal`, `resume_pending` et le
branchement du tick.

Aucun test ne touche ni au démon Docker ni au temps réel : `_find_container`,
`_push`, `_restart`, `_sleep` et `_utcnow` sont remplacés par la fixture
(horloge factice qui n'avance QUE par les attentes — une réparation qui
attend l'adoption jusqu'au délai le franchit instantanément) et
`send_to_admins` est neutralisé. La rotation réelle (`rotate_sa_secret`)
n'écrit que dans un répertoire de secrets jetable.

Aucune tâche de réparation ne survit au test qui l'a créée : là où le tick
crée une tâche de fond, le test l'observe (corps remplacé) et attend sa fin.
"""
import asyncio
import functools
import json
import logging
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import select

from app import m2m_heal
from app.auth import get_password_hash
from app.m2m_heal import HealError, HealOutcome
from app.models import ApprovalStatus, Application, AuditLog, M2MHealState, ServiceAccount, utcnow

OWNER_CLIENT_ID = "sa_guard000000000000000000001"


@functools.cache
def _owner_secret_hash() -> str:
    """Hachage du secret du compte propriétaire, calculé une seule fois (bcrypt : ~250 ms)."""
    return get_password_hash("guard-secret")


async def _seed_guard_app(db) -> Application:
    """Sème l'app « guard-app » (approuvée, active) et son compte propriétaire
    « SA - Guard App » (actif, `last_used_at` antérieur à tout refus du test)."""
    app = Application(
        name="Guard App", slug="guard-app", api_url="http://localhost:8000",
        is_active=True, approval_status=ApprovalStatus.approved,
    )
    owner = ServiceAccount(
        name="SA - Guard App", client_id=OWNER_CLIENT_ID,
        client_secret_hash=_owner_secret_hash(), is_active=True,
        last_used_at=utcnow() - timedelta(hours=1),
    )
    owner.applications.append(app)
    db.add(owner)
    await db.commit()
    return app


async def _owner_sa(db) -> ServiceAccount:
    """Le compte propriétaire « SA - Guard App », relu de la base."""
    app = await m2m_heal.load_app_with_sas(db, "guard-app")
    return next(sa for sa in app.service_accounts if sa.name == "SA - Guard App")


async def _refusals(db, count: int) -> M2MHealState:
    """`count` refus « jeton absent » espacés de 15 s, commités ; rend la ligne d'état."""
    t0 = utcnow()
    for rank in range(count):
        await m2m_heal.record_refusal(db, "guard-app", "10.42.0.1", now=t0 + timedelta(seconds=15 * rank))
    await db.commit()
    return await m2m_heal.load_state(db, "guard-app")


async def _three_refusals(db) -> M2MHealState:
    return await _refusals(db, 3)


async def _set_state(db, **champs) -> M2MHealState:
    """Met à jour les champs donnés de la ligne d'état de « guard-app »."""
    state = await m2m_heal.load_state(db, "guard-app")
    for key, value in champs.items():
        setattr(state, key, value)
    await db.commit()
    return state


async def _record_heal(db, hours_ago=None) -> None:
    """Compte une réparation dans la ligne d'état : `hours_ago` heures dans le
    passé, à l'instant sinon."""
    state = await m2m_heal.load_state(db, "guard-app")
    at = utcnow() - timedelta(hours=hours_ago) if hours_ago is not None else utcnow()
    times = json.loads(state.heal_times or "[]")
    times.append(at.isoformat())
    state.heal_times = json.dumps(times)
    state.last_heal_at = at
    await db.commit()


def _mark_adopted(db, sa_name):
    """Rend la coroutine-function utilisable comme effet de `_sleep` : au
    premier appel elle pose `owner_sa.last_used_at = utcnow()` et commite ; les
    suivants ne font rien (l'app a adopté une fois pour toutes).

    Correctif mécanique (cf. rapport T4) : le brief écrivait
    `side_effect=_mark_adopted(session, nom)` en décrivant « une coroutine » —
    un OBJET coroutine n'est appelable ni réutilisable par `AsyncMock`
    (TypeError « 'coroutine' object is not an iterator », Python 3.12) : on
    rend la fonction asynchrone elle-même, idempotente au-delà du 1er appel.
    """
    marked = {"done": False}

    async def _effect(_delay=None):
        if marked["done"]:
            return
        marked["done"] = True
        result = await db.execute(select(ServiceAccount).where(ServiceAccount.name == sa_name))
        result.scalar_one().last_used_at = utcnow()
        await db.commit()

    return _effect


def _fake_container() -> SimpleNamespace:
    """Le conteneur factice rendu par `_find_container` : simple identifiant
    opaque — les tests ne poussent jamais réellement dedans."""
    return SimpleNamespace(
        name="guard-app-api", status="running",
        attrs={"Config": {"Env": ["APP_SLUG=guard-app"]}},
        labels={"com.docker.compose.service": "api", "com.docker.compose.project": "guard-app"},
    )


@pytest.fixture(autouse=True)
async def _impasse_and_fakes(async_session, monkeypatch, settings, tmp_path):
    """L'app « guard-app » en impasse déclarée (trois refus), le temps, le
    Docker et les notifications simulés.

    L'interrupteur est OUVERT par défaut du fichier (les déclenchements `auto`
    des tests passent) ; pas d'espacement (les réparations s'enchaînent sans
    attente) ; pas de redémarrage. Cadence et délai sont ÉPINGLÉS aux valeurs
    de la spec (§ 6.3.5, § 6.4) : les tests n'héritent d'aucun `M2M_AUTOHEAL_*`
    exporté sur le poste (même parade que le test des réglages) ; la fixture
    `settings` restaure ces champs après chaque test. La rotation réelle écrit
    ses copies de secrets dans `tmp_path`, jamais dans `/code/secrets`.
    """
    await _seed_guard_app(async_session)
    await _three_refusals(async_session)
    settings.m2m_autoheal_enabled = True
    settings.m2m_autoheal_restart = False
    settings.m2m_autoheal_spacing_s = 0
    settings.m2m_autoheal_adopt_timeout_s = 420
    settings.m2m_autoheal_per_hour = 1
    settings.m2m_autoheal_per_day = 3
    clock = {"now": utcnow()}

    monkeypatch.setattr(m2m_heal, "_utcnow", lambda: clock["now"])

    async def _sleep_and_advance(delay=0):
        clock["now"] = clock["now"] + timedelta(seconds=delay)

    monkeypatch.setattr(m2m_heal, "_sleep", _sleep_and_advance)
    monkeypatch.setattr(m2m_heal, "_find_container", AsyncMock(return_value=_fake_container()))
    monkeypatch.setattr(
        m2m_heal, "_push",
        AsyncMock(return_value={"uid": "1000", "gid": "1000", "mode": "600", "owner": "appuser"}),
    )
    monkeypatch.setattr(m2m_heal, "_restart", AsyncMock(return_value=None))
    monkeypatch.setattr(m2m_heal, "_running", set())
    monkeypatch.setattr(m2m_heal, "_last_heal_start", None)
    monkeypatch.setattr("app.routes.events.send_to_admins", AsyncMock())
    monkeypatch.setattr("app.routes.service_accounts.SECRETS_DIR", tmp_path / "secrets")
    yield clock


# ===== Ordre nominal et échecs de la mécanique (spec § 6.3) =====

async def test_happy_path_rotates_pushes_and_waits_for_adoption(async_session, monkeypatch):
    pushed: list = []
    monkeypatch.setattr(m2m_heal, "_push", AsyncMock(side_effect=lambda c, **kw: pushed.append(kw) or {"uid": "1000"}))
    monkeypatch.setattr(m2m_heal, "_sleep", AsyncMock(side_effect=_mark_adopted(async_session, "SA - Guard App")))
    outcome = await m2m_heal.heal_app("guard-app", trigger="auto", now=utcnow())
    assert outcome == HealOutcome(status="adopted", reason=None)
    actions = [a.action for a in (await async_session.execute(select(AuditLog))).scalars().all()]
    assert [a for a in actions if a.startswith("m2m_heal") or a == "sa_secret_regenerated"] == [
        "m2m_heal_started", "sa_secret_regenerated", "m2m_heal_pushed", "m2m_heal_adopted"]
    assert pushed[0]["client_id"] == "sa_guard000000000000000000001"
    assert await m2m_heal.load_state(async_session, "guard-app") is None     # résolu : ligne effacée


async def test_two_candidates_is_ambiguous_and_never_rotates(async_session, monkeypatch):
    before = (await _owner_sa(async_session)).client_secret_hash
    monkeypatch.setattr(m2m_heal, "_find_container", AsyncMock(side_effect=HealError("container_ambiguous")))
    outcome = await m2m_heal.heal_app("guard-app", trigger="auto")
    assert outcome.status == "failed" and outcome.reason == "container_ambiguous"
    async_session.expire_all()   # relit la base : le hash n'a pas bougé
    assert (await _owner_sa(async_session)).client_secret_hash == before


async def test_push_denied_keeps_pending_secret(async_session, monkeypatch, settings):
    settings.secrets_encryption_key = Fernet.generate_key().decode()
    monkeypatch.setattr(m2m_heal, "_push", AsyncMock(side_effect=HealError("push_denied")))
    outcome = await m2m_heal.heal_app("guard-app", trigger="auto")
    assert outcome.status == "failed" and outcome.reason == "push_denied"
    state = await m2m_heal.load_state(async_session, "guard-app")
    assert state.pending_secret_enc.startswith("ENC:")      # en attente, chiffré, jamais en clair
    assert state.last_error == "push_denied"


async def test_resume_pushes_without_second_rotation(async_session, monkeypatch):
    rotations: list = []
    monkeypatch.setattr(m2m_heal, "rotate_sa_secret", AsyncMock(side_effect=lambda *a, **k: rotations.append(1) or "secret-1"))
    monkeypatch.setattr(m2m_heal, "_push", AsyncMock(side_effect=[HealError("push_denied"), {"uid": "1000"}]))
    monkeypatch.setattr(m2m_heal, "_sleep", AsyncMock(side_effect=_mark_adopted(async_session, "SA - Guard App")))
    await m2m_heal.heal_app("guard-app", trigger="manual")
    outcome = await m2m_heal.heal_app("guard-app", trigger="manual")
    assert outcome.status == "adopted"
    assert len(rotations) == 1


async def test_failed_restart_reason_reaches_audit_and_sse(async_session, monkeypatch,
                                                           settings):
    """Motif « redémarrage impossible » (fix mineurs 09/12) : quand la relance
    échoue (exception du point d'injection `_restart`), la CAUSE figure dans
    les `details` de l'audit `m2m_heal_failed` et dans le payload SSE — la
    raison `not_adopted` reste le code stable de `last_error`."""
    from app.routes import events as events_module

    settings.m2m_autoheal_restart = True
    monkeypatch.setattr(
        m2m_heal, "_restart",
        AsyncMock(side_effect=RuntimeError("démon Docker muet")))

    outcome = await m2m_heal.heal_app("guard-app", trigger="auto")
    assert outcome == HealOutcome(status="failed", reason="not_adopted")

    failed = (await async_session.execute(select(AuditLog).where(
        AuditLog.action == "m2m_heal_failed"))).scalars().all()
    assert len(failed) == 1
    assert "relance impossible" in (failed[0].details or ""), \
        "la cause de relance échouée figure dans les détails de l'audit"
    assert "RuntimeError" in failed[0].details

    payloads = [call.args[1] for call in events_module.send_to_admins.call_args_list]
    failure = [p for p in payloads if p.get("status") == "failed"]
    assert failure and failure[0]["reason"] == "not_adopted"
    assert "RuntimeError" in failure[0]["detail"], \
        "la cause de relance échouée figure dans le payload SSE"

    state = await m2m_heal.load_state(async_session, "guard-app")
    assert state.last_error == "not_adopted"     # le code stable, colonne 64


async def test_not_adopted_counts_and_alerts(async_session, monkeypatch, settings):
    settings.m2m_autoheal_restart = False
    outcome = await m2m_heal.heal_app("guard-app", trigger="auto")
    assert outcome == HealOutcome(status="failed", reason="not_adopted")
    state = await m2m_heal.load_state(async_session, "guard-app")
    assert state.last_error == "not_adopted"
    assert len(json.loads(state.heal_times)) == 1, "la tentative compte pour la cadence (§ 6.4)"


async def test_gave_up_after_three_heals_in_24h(async_session):
    for _ in range(3):
        await _record_heal(async_session, hours_ago=None)
    outcome = await m2m_heal.heal_app("guard-app", trigger="auto")
    assert outcome == HealOutcome(status="refused", reason="gave_up")


async def test_auto_disabled_refuses_but_manual_proceeds(async_session, settings):
    settings.m2m_autoheal_enabled = False
    assert (await m2m_heal.heal_app("guard-app", trigger="auto")).reason == "precondition_failed"
    assert (await m2m_heal.heal_app("guard-app", trigger="manual")).status in {"adopted", "failed"}


async def test_tick_resumes_adoption_wait_after_restart(async_session, monkeypatch, settings):
    await _three_refusals(async_session)
    await _set_state(async_session, last_heal_at=utcnow(), pending_secret_enc=None)   # poussé, pas encore adopté
    monkeypatch.setattr(m2m_heal, "_sleep", AsyncMock(return_value=None))             # le temps s'écoule sans attendre
    later = utcnow() + timedelta(seconds=settings.m2m_autoheal_adopt_timeout_s + 1)
    assert await m2m_heal.run_tick(async_session, now=later) == []
    assert (await m2m_heal.load_state(async_session, "guard-app")).last_error == "not_adopted"


async def test_tick_resumes_the_push_of_an_interrupted_repair(async_session, monkeypatch):
    """Reprise (§ 6.3.2) : rotation posée, poussée interrompue par un
    redémarrage du Hub (aucune erreur conclue) → le tick reprend À LA
    POUSSÉE du secret en attente — une seule rotation, jamais deux."""
    await _three_refusals(async_session)
    await _set_state(async_session, last_heal_at=utcnow(), pending_since=utcnow(),
                     pending_secret_enc="secret-1")   # clé de test vide : chiffrement non appliqué
    rotations: list = []
    monkeypatch.setattr(m2m_heal, "rotate_sa_secret", AsyncMock(side_effect=lambda *a, **k: rotations.append(1) or "secret-1"))
    monkeypatch.setattr(m2m_heal, "_sleep", AsyncMock(side_effect=_mark_adopted(async_session, "SA - Guard App")))

    assert await m2m_heal.run_tick(async_session, now=utcnow()) == []
    assert len(rotations) == 0, "la rotation a déjà eu lieu : la reprise ne tourne JAMAIS le secret"
    assert await m2m_heal.load_state(async_session, "guard-app") is None, "l'app a adopté : ligne résolue"


async def test_tick_does_not_resume_a_concluded_push_failure(async_session, monkeypatch):
    """Une poussée CONCLUE en échec (`last_error` posé) n'est pas reprise au
    tick : elle retentera par la fenêtre de cadence au prochain `heal_app`
    (sans nouvelle rotation — le secret en attente y est déchiffré), jamais
    en storm de repoussées à chaque minute.

    Déterministe (fix F4) : la ligne conclue n'étant pas reprise, le tick la
    laisse au déclenchement automatique (interrupteur ouvert) et crée une
    tâche de fond `auto`. Le corps de cette tâche est remplacé par un
    enregistreur : la tâche créée est OBSERVÉE — une, bien `auto` — et
    s'achève au tour de boucle suivant. Laiscée telle quelle, elle courait
    après la fin du test (elle poussait vraiment le secret en attente, puis
    bouclait jusqu'au délai) : les assertions ne passaient que parce qu'elle
    perdait la course contre la relecture du test."""
    await _three_refusals(async_session)
    await _set_state(async_session, last_heal_at=utcnow(), pending_since=utcnow(),
                     pending_secret_enc="secret-1", last_error="push_denied")
    pushes: list = []
    monkeypatch.setattr(m2m_heal, "_push", AsyncMock(side_effect=lambda c, **kw: pushes.append(kw) or {"uid": "1000"}))
    started: list = []

    async def _record_start(slug, trigger):
        started.append((asyncio.current_task(), slug, trigger))

    monkeypatch.setattr(m2m_heal, "_heal_in_background", _record_start)

    assert await m2m_heal.run_tick(async_session, now=utcnow()) == []
    await asyncio.sleep(0)   # la tâche créée par le tick s'exécute ici — et s'achève
    assert [(slug, trigger) for _, slug, trigger in started] == [("guard-app", "auto")], \
        "non reprise, mais toujours une impasse déclarée : confiée à l'automatisme, un seul départ"
    assert all(task.done() for task, _, _ in started), "aucune tâche de réparation ne survit au test"
    assert pushes == [], "une réparation conclue n'est pas une réparation interrompue"
    state = await m2m_heal.load_state(async_session, "guard-app")
    assert state.last_error == "push_denied" and state.pending_secret_enc == "secret-1"


# ===== Amendements du 08/12/2026 (décision mainteneur) =====

async def test_manual_heal_proceeds_without_declared_impasse(async_session, monkeypatch):
    """Amendement A : `manual` n'exige PAS d'impasse déclarée — seulement les
    préconditions structurelles (approuvée, ni atelier ni distante, compte
    propriétaire actif)."""
    await m2m_heal.clear_state(async_session, "guard-app")
    await async_session.commit()
    monkeypatch.setattr(m2m_heal, "_sleep", AsyncMock(side_effect=_mark_adopted(async_session, "SA - Guard App")))

    manual = await m2m_heal.heal_app("guard-app", trigger="manual")
    assert manual.status in {"adopted", "failed"}
    assert manual.status != "refused", "sans ligne d'état, le manuel ne peut pas être refusé"


async def test_auto_heal_without_declared_impasse_refuses(async_session):
    """Amendement A, pendant `auto` : sans impasse déclarée, l'automatisme
    reste refusé (`precondition_failed`) — JAMAIS de rotation."""
    await m2m_heal.clear_state(async_session, "guard-app")
    await async_session.commit()

    auto = await m2m_heal.heal_app("guard-app", trigger="auto")
    assert auto == HealOutcome(status="refused", reason="precondition_failed")
    assert await m2m_heal.load_state(async_session, "guard-app") is None


async def test_duplicate_owner_names_are_ambiguous_and_never_rotate(async_session):
    """Amendement B : deux comptes liés répondant à la convention de nom
    propriétaire → refus `owner_ambiguous` (miroir de `container_ambiguous`),
    AUCUNE rotation — le hash ne bouge pas."""
    second = ServiceAccount(
        name="SA - Guard App", client_id="sa_guard000000000000000000002",
        client_secret_hash=_owner_secret_hash(), is_active=True,
        last_used_at=utcnow() - timedelta(hours=1),
    )
    second.applications.append(await m2m_heal.load_app_with_sas(async_session, "guard-app"))
    async_session.add(second)
    await async_session.commit()

    before = (await _owner_sa(async_session)).client_secret_hash
    outcome = await m2m_heal.heal_app("guard-app", trigger="auto")
    assert outcome == HealOutcome(status="refused", reason="owner_ambiguous")
    async_session.expire_all()
    assert (await _owner_sa(async_session)).client_secret_hash == before


async def test_missing_canonical_owner_refuses(async_session):
    """Amendement B : plus aucun compte lié répondant à la convention → refus
    `owner_missing`, aucune rotation. Déclencheur `manual` : en `auto`,
    l'évaluation ne déclarerait pas l'impasse (owner_sa_missing) et le refus
    serait `precondition_failed` avant même la garde (cf. rapport, ruling 2)."""
    sa = await _owner_sa(async_session)
    before = sa.client_secret_hash
    sa.name = "SA - Autre"
    await async_session.commit()
    async_session.expire_all()

    outcome = await m2m_heal.heal_app("guard-app", trigger="manual")
    assert outcome == HealOutcome(status="refused", reason="owner_missing")
    result = await async_session.execute(
        select(ServiceAccount).where(ServiceAccount.client_id == OWNER_CLIENT_ID)
    )
    assert result.scalar_one().client_secret_hash == before


async def test_concurrent_starts_respect_the_global_spacing(async_session, monkeypatch, settings, _impasse_and_fakes):
    """Fix revue finale B1 : la réservation du créneau global
    (`m2m_autoheal_spacing_s`) est ATOMIQUE — lecture du dernier démarrage,
    décision et écriture SANS aucun await entre elles. Deux démarrages à
    moins de 10 s d'intervalle ne peuvent pas tous deux passer : le second
    est refusé `rate_limited` (le tick le relancera au tour suivant) — sinon
    deux tâches lisaient le même horodatage avant que l'une n'écrive et
    tournaient deux secrets à la seconde, le scénario exact « restauration de
    base » de la spec § 6.4."""
    clock = _impasse_and_fakes
    settings.m2m_autoheal_spacing_s = 10
    marked = {"done": False}

    async def _sleep_mark_and_advance(delay=None):
        # Le temps s'écoule (5 s par attente d'adoption) ET la première
        # attente fait adopter l'app — les deux starts restent à < 10 s
        # d'intervalle d'horloge.
        if delay:
            clock["now"] = clock["now"] + timedelta(seconds=delay)
        if not marked["done"]:
            marked["done"] = True
            result = await async_session.execute(
                select(ServiceAccount).where(ServiceAccount.name == "SA - Guard App")
            )
            result.scalar_one().last_used_at = utcnow()
            await async_session.commit()

    monkeypatch.setattr(m2m_heal, "_sleep", _sleep_mark_and_advance)

    first = await m2m_heal.heal_app("guard-app", trigger="manual")
    assert first.status == "adopted"
    second = await m2m_heal.heal_app("guard-app", trigger="manual")   # 5 s plus tard, < 10 s
    assert second == HealOutcome(status="refused", reason="rate_limited")


async def test_two_concurrent_start_heal_tasks_never_start_within_spacing(
        async_session, monkeypatch, settings, _impasse_and_fakes):
    """Deux `start_heal` quasi simultanés (deux clics admin rapprochés) :
    JAMAIS deux démarrages à moins de `m2m_autoheal_spacing_s` — et ce en VRAI
    parallèle (deux tâches de fond entrelacées par la boucle), pas seulement
    en appels séquentiels de `heal_app` : la section réservation (lecture du
    dernier démarrage, décision, écriture, ajout à `_running`) ne contient
    AUCUN await, la boucle ne peut pas la préempter — la seconde réparation
    est refusée `rate_limited` (le tick la relancera au tour suivant), une
    seule rotation, un seul `m2m_heal_started` à l'audit. (Ruling mineurs
    09/12 : le « sleep entre réservation et démarrage » visé par la revue
    n'existe plus depuis 87be2eb — ce test épingle le scénario exact.)"""
    clock = _impasse_and_fakes
    settings.m2m_autoheal_spacing_s = 10
    rotations: list = []
    monkeypatch.setattr(
        m2m_heal, "rotate_sa_secret",
        AsyncMock(side_effect=lambda *a, **k:
                  rotations.append(clock["now"]) or "secret-1"))
    marked = {"done": False}

    async def _sleep_mark_and_advance(delay=None):
        # Le temps s'écoule (5 s par attente d'adoption) ET la première
        # attente fait adopter l'app — la gagnante conclut vite.
        if delay:
            clock["now"] = clock["now"] + timedelta(seconds=delay)
        if not marked["done"]:
            marked["done"] = True
            result = await async_session.execute(
                select(ServiceAccount).where(ServiceAccount.name == "SA - Guard App")
            )
            result.scalar_one().last_used_at = utcnow()
            await async_session.commit()

    monkeypatch.setattr(m2m_heal, "_sleep", _sleep_mark_and_advance)
    audited: list = []
    _orig_audit = m2m_heal._audit

    async def _spy_audit(db, action, slug, details=""):
        audited.append(action)
        return await _orig_audit(db, action, slug, details=details)

    monkeypatch.setattr(m2m_heal, "_audit", _spy_audit)

    m2m_heal.start_heal("guard-app", trigger="manual")
    m2m_heal.start_heal("guard-app", trigger="manual")
    pending = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
    await asyncio.gather(*pending)

    assert len(rotations) == 1, "une seule réparation démarre : jamais deux rotations à < 10 s"
    assert audited.count("m2m_heal_started") == 1, \
        "un seul `m2m_heal_started` : la réparation refusée n'entre jamais en cadence"
    # (Comptage via l'espion : les sessions concurrentes partagent la connexion
    # SQLite StaticPool de test — la lecture des lignes d'audit d'une session
    # de fond depuis la session du test n'est pas fiable, cf. rapport mineurs.)
    assert await m2m_heal.load_state(async_session, "guard-app") is None, \
        "la réparation démarée a adopté : ligne résolue"


async def test_duplicate_link_to_the_same_owner_sa_is_not_ambiguous(async_session, monkeypatch):
    """Fix recette : un doublon de lien vers le MÊME SA n'est pas une
    ambiguïté (un seul secret à tourner) — la garde ne compte que des SA
    DISTINCTS (ids différents).

    Contexte : la table `service_account_app_access` n'a pas de contrainte
    d'unicité (anomalie de données réelle du parc). Le chargeur de relation
    dédoublonne déjà par identité SQLAlchemy : on place donc le même SA en
    double DANS la collection chargée pour exercer `_owner_candidates` tel
    qu'appelé par le heal, puis le flux complet doit suivre son cours normal
    (JAMAIS `refused/owner_ambiguous`). Deux SA DISTINCTS restent, eux, une
    ambiguïté (`test_duplicate_owner_names_are_ambiguous_and_never_rotate`)."""
    app = await m2m_heal.load_app_with_sas(async_session, "guard-app")
    owner = await _owner_sa(async_session)
    from app.models import service_account_app_access

    await async_session.execute(
        service_account_app_access.insert().values(
            service_account_id=owner.id, app_id=app.id,
        )
    )
    await async_session.commit()

    app.service_accounts.append(owner)   # le même SA en deux exemplaires
    assert len(m2m_heal._owner_candidates(app)) == 1, \
        "un lien (ou une entrée) dupliquée vers le même SA n'est pas un second propriétaire"
    await async_session.rollback()       # jette la mutation mémoire (rien de commité)

    monkeypatch.setattr(m2m_heal, "_sleep", AsyncMock(side_effect=_mark_adopted(async_session, "SA - Guard App")))
    outcome = await m2m_heal.heal_app("guard-app", trigger="auto")
    assert outcome.status in {"adopted", "failed"}
    assert outcome.status != "refused" and outcome.reason != "owner_ambiguous", \
        "un lien dupliqué vers le même SA n'est pas une ambiguïté"
    assert await m2m_heal.load_state(async_session, "guard-app") is None


# ===== Reprise d'attente et redémarrage du conteneur (§ 6.3.5 — fix F2) =====
# Le Hub a redémarré pendant l'attente d'adoption : le tick reprend la seule
# attente, et la réparation reprise ne connaît PAS le conteneur (la poussée a
# eu lieu dans un autre processus). Le redémarrage de § 6.3.5 reste dû au
# délai quand `M2M_AUTOHEAL_RESTART=true` : le conteneur est re-localisé à ce
# moment-là, puis on attend encore 120 s — comme sur le chemin nominal.

RESTART_GRACE_S = 120   # § 6.3.5 : « puis on attend 2 minutes de plus »


async def _pushed_not_adopted(db, pushed_at) -> None:
    """Ligne d'état « poussée, non adoptée » : la poussée a réussi à
    `pushed_at` (forme chiffrée vidée), l'attente n'a pas de verdict — le Hub
    a redémarré depuis, le tick la reprend."""
    await _set_state(db, last_heal_at=pushed_at, pending_since=pushed_at, pending_secret_enc=None)


async def _pushed_before_the_deadline(db, later, settings) -> None:
    """Même ligne, poussée avant le délai déjà franchi à `later` : le Hub est
    resté éteint au-delà des 420 s."""
    await _pushed_not_adopted(db, later - timedelta(seconds=settings.m2m_autoheal_adopt_timeout_s + 60))


async def _heal_actions(db) -> list:
    """Les actions d'audit de réparation, dans l'ordre où elles ont été écrites."""
    rows = (await db.execute(select(AuditLog))).scalars().all()
    return [a.action for a in rows if a.action.startswith("m2m_heal") or a.action == "sa_secret_regenerated"]


def _restart_once() -> tuple:
    """Un `_restart` qui note ses appels et lève au second, avec cette liste.
    Les tests « au délai » n'assertent « un seul redémarrage » qu'APRÈS leur
    boucle d'attente : si la garde « une seule fois » de `_run_repair`
    régressait, chaque redémarrage reculerait le délai de `RESTART_GRACE_S` et
    la boucle ne finirait jamais — le test pendrait. Au second appel,
    l'exception sort de la boucle (`_heal` conclut `interrupted`) : le test
    échoue nettement, sur le nombre de redémarrages."""
    restarts: list = []

    async def _restart(container):
        restarts.append(container)
        if len(restarts) > 1:
            raise AssertionError("second redémarrage : la garde « une seule fois » de _run_repair ne tient plus")

    return _restart, restarts


async def test_resumed_adoption_wait_restarts_the_container_at_the_deadline(
    async_session, monkeypatch, settings, _impasse_and_fakes,
):
    """§ 6.3.5 sur le chemin de REPRISE : avec `M2M_AUTOHEAL_RESTART=true`, la
    reprise attend jusqu'au délai, re-localise ALORS le conteneur (inconnu de
    ce chemin), le redémarre UNE fois, puis attend encore 120 s avant de
    conclure `not_adopted`. Avant le correctif : `not_adopted` au délai, le
    redémarrage jamais tenté."""
    clock = _impasse_and_fakes
    settings.m2m_autoheal_restart = True
    pushed_at = clock["now"]
    await _pushed_not_adopted(async_session, pushed_at)
    before = (await _owner_sa(async_session)).client_secret_hash
    deadline = pushed_at + timedelta(seconds=settings.m2m_autoheal_adopt_timeout_s)
    located_at: list = []
    locate = m2m_heal._find_container

    async def _locate(slug):
        located_at.append(clock["now"])
        return await locate(slug)

    restart, restarts = _restart_once()
    monkeypatch.setattr(m2m_heal, "_find_container", _locate)
    monkeypatch.setattr(m2m_heal, "_restart", restart)
    clock["now"] = pushed_at + timedelta(seconds=10)   # le Hub revient 10 s après la poussée

    assert await m2m_heal.run_tick(async_session, now=clock["now"]) == []
    assert len(restarts) == 1, "le conteneur est redémarré au délai, une fois"
    assert located_at == [deadline], "re-localisé au délai, pas avant"
    assert restarts[0].name == "guard-app-api"
    assert clock["now"] == deadline + timedelta(seconds=RESTART_GRACE_S), "puis 120 s de plus, ni plus ni moins"
    assert (await m2m_heal.load_state(async_session, "guard-app")).last_error == "not_adopted"
    assert m2m_heal._push.await_count == 0, "la reprise d'attente ne repousse pas"
    async_session.expire_all()   # relit la base : le hash n'a pas bougé
    assert (await _owner_sa(async_session)).client_secret_hash == before, "… ni ne tourne le secret"
    assert await _heal_actions(async_session) == ["m2m_heal_failed"]   # pas un nouveau départ


async def test_resumed_adoption_wait_adopts_during_the_restart_grace(
    async_session, monkeypatch, settings, _impasse_and_fakes,
):
    """L'attente se poursuit après le redémarrage : une app qui adopte au
    cycle suivant son redémarrage est déclarée adoptée, sa ligne résolue —
    au lieu d'un `not_adopted` conclu sans avoir tenté le redémarrage."""
    clock = _impasse_and_fakes
    settings.m2m_autoheal_restart = True
    pushed_at = clock["now"]
    await _pushed_not_adopted(async_session, pushed_at)
    mark_adopted = _mark_adopted(async_session, "SA - Guard App")

    async def _sleep_adopt_after_the_restart(delay=0):
        clock["now"] = clock["now"] + timedelta(seconds=delay)
        if m2m_heal._restart.await_count:
            await mark_adopted()   # l'app adopte au premier cycle après son redémarrage

    monkeypatch.setattr(m2m_heal, "_sleep", _sleep_adopt_after_the_restart)
    clock["now"] = pushed_at + timedelta(seconds=10)

    assert await m2m_heal.run_tick(async_session, now=clock["now"]) == []
    assert m2m_heal._restart.await_count == 1
    assert await m2m_heal.load_state(async_session, "guard-app") is None, "l'app a adopté : ligne résolue"
    assert await _heal_actions(async_session) == ["m2m_heal_adopted"]


async def test_resumed_adoption_wait_past_the_deadline_still_restarts(
    async_session, monkeypatch, settings, _impasse_and_fakes,
):
    """Le Hub est resté éteint au-delà du délai : à la reprise le délai est
    déjà franchi — le redémarrage est tenté dès le premier tour, puis on
    attend encore 120 s."""
    clock = _impasse_and_fakes
    settings.m2m_autoheal_restart = True
    restart, restarts = _restart_once()
    monkeypatch.setattr(m2m_heal, "_restart", restart)
    later = clock["now"]
    await _pushed_before_the_deadline(async_session, later, settings)

    assert await m2m_heal.run_tick(async_session, now=later) == []
    assert len(restarts) == 1, "un seul redémarrage, puis 120 s de grâce"
    assert clock["now"] == later + timedelta(seconds=RESTART_GRACE_S)
    assert (await m2m_heal.load_state(async_session, "guard-app")).last_error == "not_adopted"


async def test_resumed_adoption_wait_never_touches_the_container_without_the_restart_setting(
    async_session, settings, _impasse_and_fakes,
):
    """Pas de redémarrage par défaut (A3), sur la reprise aussi : le
    redémarrage n'est pas demandé → le conteneur n'est ni localisé ni
    redémarré, il n'y a pas de grâce de 120 s, `not_adopted` au délai."""
    clock = _impasse_and_fakes
    settings.m2m_autoheal_restart = False
    later = clock["now"]
    await _pushed_before_the_deadline(async_session, later, settings)

    assert await m2m_heal.run_tick(async_session, now=later) == []
    assert m2m_heal._find_container.await_count == 0
    assert m2m_heal._restart.await_count == 0
    assert clock["now"] == later, "aucune grâce de 120 s sans redémarrage (l'horloge n'a pas bougé)"
    assert (await m2m_heal.load_state(async_session, "guard-app")).last_error == "not_adopted"


async def test_resumed_adoption_wait_concludes_not_adopted_when_the_container_is_gone(
    async_session, monkeypatch, settings, _impasse_and_fakes, caplog,
):
    """Le conteneur a disparu pendant l'extinction du Hub (app retirée,
    démon Docker indisponible) : le redémarrage ne peut pas avoir lieu. La
    réparation conclut sur ce qui a réellement échoué — `not_adopted`, pas
    `interrupted` — sans grâce, et dit pourquoi elle n'a pas redémarré."""
    clock = _impasse_and_fakes
    settings.m2m_autoheal_restart = True
    later = clock["now"]
    await _pushed_before_the_deadline(async_session, later, settings)
    monkeypatch.setattr(m2m_heal, "_find_container", AsyncMock(side_effect=HealError("container_not_found")))

    with caplog.at_level(logging.WARNING, logger="app.m2m_heal"):
        assert await m2m_heal.run_tick(async_session, now=later) == []

    assert m2m_heal._find_container.await_count == 1, "le conteneur est cherché au délai"
    assert m2m_heal._restart.await_count == 0
    assert clock["now"] == later, "rien n'a été redémarré : pas de grâce de 120 s"
    assert (await m2m_heal.load_state(async_session, "guard-app")).last_error == "not_adopted"
    assert any(
        "redémarrage impossible" in r.getMessage() and "container_not_found" in r.getMessage()
        for r in caplog.records if r.levelno == logging.WARNING
    ), "le motif du redémarrage non tenté est journalisé"


# ===== Redémarrage du chemin NOMINAL (§ 6.3.5, premier passage) =====
# La reprise d'attente a son redémarrage (ci-dessus) ; le premier passage, lui,
# n'était jamais testé le réglage ouvert. Même contrat : au délai, UN seul
# redémarrage, puis 120 s de grâce — qui ont deux issues.

ADOPT_TIMEOUT_S = 420   # § 6.3.4 : délai maximal de 7 minutes


def _restart_once_at(clock) -> tuple:
    """`_restart_once`, en notant l'instant de chaque appel sur l'horloge factice."""
    restart, restarts = _restart_once()
    restarted_at: list = []

    async def _restart_dated(container):
        restarted_at.append(clock["now"])
        await restart(container)

    return _restart_dated, restarts, restarted_at


async def test_nominal_path_restarts_once_at_deadline_when_enabled(
    async_session, monkeypatch, settings, _impasse_and_fakes,
):
    """§ 6.3.5, premier passage, réglage ouvert : l'app n'adopte pas pendant
    le délai — son conteneur est redémarré EXACTEMENT une fois, au délai, puis
    on attend 120 s de plus. Sans adoption durant la grâce : `not_adopted` à
    son issue, ni avant ni après."""
    clock = _impasse_and_fakes
    settings.m2m_autoheal_restart = True
    restart, restarts, restarted_at = _restart_once_at(clock)
    monkeypatch.setattr(m2m_heal, "_restart", restart)
    started_at = clock["now"]

    outcome = await m2m_heal.heal_app("guard-app", trigger="auto", now=started_at)

    assert restarted_at == [started_at + timedelta(seconds=ADOPT_TIMEOUT_S)], "un seul redémarrage, au délai"
    assert restarts[0].name == "guard-app-api"
    assert clock["now"] == started_at + timedelta(seconds=ADOPT_TIMEOUT_S + RESTART_GRACE_S), \
        "puis 120 s de grâce, ni plus ni moins"
    assert outcome == HealOutcome(status="failed", reason="not_adopted")
    assert (await m2m_heal.load_state(async_session, "guard-app")).last_error == "not_adopted"
    assert await _heal_actions(async_session) == [
        "m2m_heal_started", "sa_secret_regenerated", "m2m_heal_pushed", "m2m_heal_failed",
    ]


async def test_nominal_path_adopts_during_the_restart_grace(
    async_session, monkeypatch, settings, _impasse_and_fakes,
):
    """L'autre issue de la grâce : l'app adopte au cycle suivant son
    redémarrage — `adopted`, ligne résolue, sans attendre les 120 s."""
    clock = _impasse_and_fakes
    settings.m2m_autoheal_restart = True
    restart, restarts, restarted_at = _restart_once_at(clock)
    monkeypatch.setattr(m2m_heal, "_restart", restart)
    mark_adopted = _mark_adopted(async_session, "SA - Guard App")

    async def _sleep_adopt_after_the_restart(delay=0):
        clock["now"] = clock["now"] + timedelta(seconds=delay)
        if restarts:   # l'app adopte au premier cycle après son redémarrage
            await mark_adopted()

    monkeypatch.setattr(m2m_heal, "_sleep", _sleep_adopt_after_the_restart)
    started_at = clock["now"]

    outcome = await m2m_heal.heal_app("guard-app", trigger="auto", now=started_at)

    assert restarted_at == [started_at + timedelta(seconds=ADOPT_TIMEOUT_S)], "un seul redémarrage, au délai"
    assert outcome == HealOutcome(status="adopted", reason=None)
    assert await m2m_heal.load_state(async_session, "guard-app") is None, "l'app a adopté : ligne résolue"
    assert clock["now"] == started_at + timedelta(seconds=ADOPT_TIMEOUT_S) + timedelta(seconds=m2m_heal.ADOPT_POLL_S), \
        "adoptée dès le cycle qui suit le redémarrage"
    assert await _heal_actions(async_session) == [
        "m2m_heal_started", "sa_secret_regenerated", "m2m_heal_pushed", "m2m_heal_adopted",
    ]


# ===== Cadence : horodatages « aware » dans heal_times (§ 6.4 — fix F3) =====
# `heal_times` est du JSON. Les écritures du Hub y posent des ISO naïfs (UTC) ;
# une édition manuelle de la base peut y déposer un horodatage « aware » (avec
# un décalage). La comparaison naïf − aware levait `TypeError` hors de tout
# garde : la réparation de l'app plantait à chaque tentative, jusqu'au
# réarmement. La fenêtre de cadence porte sur l'INSTANT : un horodatage aware
# est converti en UTC naïf à la lecture, jamais dépouillé de son fuseau.


def _aware_iso(naive_utc: datetime, hours: int) -> str:
    """Le même instant que `naive_utc` (UTC naïf), écrit en ISO avec un
    décalage de `hours` — la forme d'un horodatage aware dans `heal_times`."""
    return naive_utc.replace(tzinfo=timezone.utc).astimezone(timezone(timedelta(hours=hours))).isoformat()


async def test_aware_heal_time_within_the_hour_is_rate_limited(async_session):
    """Une réparation d'il y a 30 min, écrite avec un décalage : elle compte
    pour la cadence horaire (1 par heure), sans faire lever `heal_app`."""
    now = utcnow()
    await _set_state(async_session, heal_times=json.dumps([_aware_iso(now - timedelta(minutes=30), hours=2)]))

    outcome = await m2m_heal.heal_app("guard-app", trigger="auto", now=now)
    assert outcome == HealOutcome(status="refused", reason="rate_limited")


async def test_aware_heal_time_outside_the_hour_is_converted_not_stripped(async_session):
    """Une réparation d'il y a 90 min (même décalage) est HORS de la fenêtre
    horaire : la réparation repart. Dépouiller l'horodatage de son fuseau au
    lieu de le convertir y verrait 30 min dans le FUTUR (90 min − 2 h de
    décalage) — un instant qui compte : c'est la conversion qui est prouvée."""
    now = utcnow()
    await _set_state(async_session, heal_times=json.dumps([_aware_iso(now - timedelta(minutes=90), hours=2)]))

    outcome = await m2m_heal.heal_app("guard-app", trigger="auto", now=now)
    assert outcome.status in {"adopted", "failed"}, "hors de la fenêtre horaire : la réparation est lancée"


@pytest.mark.parametrize("raw, want", [
    ("2026-12-09T09:30:00", 1),             # naïf : dans la fenêtre
    ("2026-12-09T09:30:00Z", 1),            # aware UTC
    ("2026-12-09T11:30:00+02:00", 1),       # aware, autre fuseau : même instant
    ("2026-12-09T10:30:00+02:00", 0),       # il y a 90 min, autre fuseau : hors fenêtre
    ("2026-12-09T11:00:00+02:00", 0),       # il y a exactement une heure : hors fenêtre
    ("2026-12-09T12:30:00+02:00", 1),       # dans 30 min (horloge en retard) : compte
    ("pas une date", 0),                    # illisible : ignoré, jamais une exception
])
def test_count_recent_reads_aware_timestamps_as_instants(raw, want):
    """Fenêtre d'une heure fermée à 10 h 00 UTC : seuls les instants comptent."""
    assert m2m_heal._count_recent([raw], datetime(2026, 12, 9, 10, 0), 3600) == want
