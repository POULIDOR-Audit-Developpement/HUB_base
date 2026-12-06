# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Logique d'évaluation des alertes admin sur seuils (app/alert_checker.py).

Audit 08/11/2026 : le Hub n'avait AUCUNE alerte poussée — tout était en
pull via le dashboard. evaluate_alerts est la partie pure (seuils +
cooldown) ; la livraison passe par le canal messages vers les admins.
"""
import pytest

from app.alert_checker import evaluate_alerts

THRESHOLDS = {
    "error_rate_10m": 30, "auth_failures_10m": 20,
    "sse_auth_failures_1h": 100, "sse_clients_max": 500,
    "app_offline_min": 5, "db_write_errors_1h": 10, "cooldown_min": 30,
    "bf_window_s": 60, "bf_login_max": 10, "bf_ip_max": 15, "bf_m2m_max": 15,
}
NOW = 1_000_000.0


def _metrics(**overrides):
    base = {
        "error_count_10m": 0,
        "auth_failures_10m": 0,
        "sse_auth_failures_1h": 0,
        "sse_clients": 0,
        "db_write_errors_1h": 0,
        "apps_offline_min": {},
        "brute_force": {"login": {}, "ip": {}, "m2m": {}},
    }
    base.update(overrides)
    return base


def _keys(alerts):
    return [a["key"] for a in alerts]


def test_no_alert_below_thresholds():
    state = {}
    alerts = evaluate_alerts(_metrics(), THRESHOLDS, state, NOW)
    assert alerts == []
    assert state == {}


def test_error_rate_spike_alerts_once():
    state = {}
    alerts = evaluate_alerts(_metrics(error_count_10m=31), THRESHOLDS, state, NOW)
    assert _keys(alerts) == ["error_rate"]
    assert alerts[0]["priority"] == "warning"


def test_auth_failures_alert():
    state = {}
    alerts = evaluate_alerts(_metrics(auth_failures_10m=21), THRESHOLDS, state, NOW)
    assert _keys(alerts) == ["auth_failures"]


def test_sse_auth_storm_alert():
    state = {}
    alerts = evaluate_alerts(_metrics(sse_auth_failures_1h=101), THRESHOLDS, state, NOW)
    assert _keys(alerts) == ["sse_auth_failures"]


def test_sse_capacity_alert_is_urgent():
    state = {}
    alerts = evaluate_alerts(_metrics(sse_clients=501), THRESHOLDS, state, NOW)
    assert _keys(alerts) == ["sse_capacity"]
    assert alerts[0]["priority"] == "urgent"


def test_db_write_errors_alert():
    state = {}
    alerts = evaluate_alerts(_metrics(db_write_errors_1h=11), THRESHOLDS, state, NOW)
    assert _keys(alerts) == ["db_write_errors"]
    assert alerts[0]["priority"] == "urgent"


def test_app_offline_alert_with_slug_key():
    state = {}
    alerts = evaluate_alerts(
        _metrics(apps_offline_min={"mon-app": 7}), THRESHOLDS, state, NOW
    )
    assert _keys(alerts) == ["app_offline:mon-app"]
    assert alerts[0]["priority"] == "warning"
    assert alerts[0]["title"] == "🔧 App injoignable : mon-app"


def test_app_offline_below_threshold_no_alert():
    state = {}
    alerts = evaluate_alerts(
        _metrics(apps_offline_min={"mon-app": 2}), THRESHOLDS, state, NOW
    )
    assert alerts == []


def test_app_offline_fires_once_per_episode():
    """Une SEULE alerte par épisode offline — plus de répétition post-cooldown.

    Les clés app_offline:* sont transition-only : le cooldown_min ne leur
    s'applique pas, mais elles ne re-déclenchent pas tant que l'épisode dure.
    """
    state = {}
    first = evaluate_alerts(
        _metrics(apps_offline_min={"mon-app": 7}), THRESHOLDS, state, NOW
    )
    assert _keys(first) == ["app_offline:mon-app"]
    # même épisode 1 min plus tard : silence
    second = evaluate_alerts(
        _metrics(apps_offline_min={"mon-app": 7}), THRESHOLDS, state, NOW + 60
    )
    assert second == []
    # même épisode bien après le cooldown : toujours silence
    third = evaluate_alerts(
        _metrics(apps_offline_min={"mon-app": 7}), THRESHOLDS, state,
        NOW + THRESHOLDS["cooldown_min"] * 60 + 1,
    )
    assert third == []


def test_app_offline_rearms_after_recovery():
    """Ré-armement à la récupération : slug sorti du tracking → clé purgée,
    un nouvel épisode offline re-déclenche une alerte."""
    state = {}
    first = evaluate_alerts(
        _metrics(apps_offline_min={"mon-app": 7}), THRESHOLDS, state, NOW
    )
    assert _keys(first) == ["app_offline:mon-app"]
    # récupération : plus rien d'offline → 0 alerte
    recovered = evaluate_alerts(_metrics(), THRESHOLDS, state, NOW + 60)
    assert recovered == []
    # 2e épisode : le slug re-passe offline 7 min → nouvelle alerte
    # (malgré un clock bien antérieur à l'expiration du cooldown)
    second = evaluate_alerts(
        _metrics(apps_offline_min={"mon-app": 7}), THRESHOLDS, state, NOW + 600
    )
    assert _keys(second) == ["app_offline:mon-app"]


def test_app_offline_below_threshold_does_not_arm():
    """Sous le seuil : aucune alerte ET aucun armement (la clé n'entre pas
    dans state) — l'armement ne se fait qu'au-delà du seuil."""
    state = {}
    alerts = evaluate_alerts(
        _metrics(apps_offline_min={"mon-app": 2}), THRESHOLDS, state, NOW
    )
    assert alerts == []
    assert "app_offline:mon-app" not in state


def test_app_offline_exactly_at_threshold_stays_silent():
    """Seuil strict (`<=`, comme `test_bruteforce_at_threshold_silent`) : une app
    EXACTEMENT à `app_offline_min` (5 min) ne sonne pas et ne s'arme pas. Aucun
    autre test ne place une app au seuil exact : un seuil devenu non strict
    passerait sinon inaperçu."""
    state = {}
    alerts = evaluate_alerts(
        _metrics(apps_offline_min={"mon-app": 5}), THRESHOLDS, state, NOW
    )
    assert alerts == []
    assert state == {}


# =============================================================================
# IMPASSE D'IDENTIFIANTS M2M — famille m2m_orphan_credentials:<slug> (spec
# 2026-12-06, § 6.7) : même transition qu'app_offline. La métrique
# « m2m_orphan » (slug → minutes depuis orphan_since) vient de la ligne d'état
# persistante ; le seuil m2m_orphan_alert_after_s est en SECONDES.
# Clé ABSENTE des métriques = lecture en échec de ce tour : la famille est
# sautée. Clé vide (`{}`) = plus d'impasse : ré-armement.
# =============================================================================

def test_m2m_orphan_alert_fires_after_delay():
    alerts = evaluate_alerts(_metrics(m2m_orphan={"app-a": 11.0}), THRESHOLDS, {}, NOW)
    assert [a["key"] for a in alerts if a["key"].startswith("m2m_orphan_credentials:")] == ["m2m_orphan_credentials:app-a"]


def test_m2m_orphan_alert_silent_before_delay():
    alerts = evaluate_alerts(_metrics(m2m_orphan={"app-a": 4.0}), THRESHOLDS, {}, NOW)
    assert not [a for a in alerts if a["key"].startswith("m2m_orphan_credentials:")]


def test_m2m_orphan_alert_rearmed_when_state_cleared():
    state: dict = {}
    evaluate_alerts(_metrics(m2m_orphan={"app-a": 11.0}), THRESHOLDS, state, NOW)
    assert "m2m_orphan_credentials:app-a" in state
    evaluate_alerts(_metrics(m2m_orphan={}), THRESHOLDS, state, NOW + 60)
    assert "m2m_orphan_credentials:app-a" not in state


def test_metrics_without_m2m_orphan_key_still_evaluates():
    evaluate_alerts(_metrics(), THRESHOLDS, {}, NOW)   # ne lève pas KeyError


def test_m2m_orphan_unreadable_keeps_armed_keys():
    """Clé absente des métriques = lecture en échec de ce tour (cf. collect_metrics) :
    la famille est sautée, ni purge ni émission. « Illisible » n'est pas « plus
    d'impasse » — purger ré-armerait, et l'alerte re-sonnerait au tour suivant si
    la lecture repart alors que l'impasse dure."""
    armed = {"m2m_orphan_credentials:app-a": NOW - 120}
    state = dict(armed)
    assert evaluate_alerts(_metrics(), THRESHOLDS, state, NOW) == []
    assert state == armed
    # la lecture revient : même impasse, toujours silence (pas de doublon)
    assert evaluate_alerts(_metrics(m2m_orphan={"app-a": 11.0}), THRESHOLDS, state, NOW + 60) == []
    assert state == armed


def test_m2m_orphan_alert_is_actionable_warning():
    """Message actionnable (spec § 6.7) : priorité warning, titre au nom de l'app
    (emoji en tête, comme les autres familles), corps qui dit le constat et
    l'action requise — jamais un secret — et un bouton vers les 401 de la porte
    de ré-inscription (elles portent le slug de l'app)."""
    alerts = evaluate_alerts(_metrics(m2m_orphan={"app-a": 11.0}), THRESHOLDS, {}, NOW)
    assert _keys(alerts) == ["m2m_orphan_credentials:app-a"]
    a = alerts[0]
    assert a["priority"] == "warning"
    assert a["title"] == "🔑 Identifiants M2M orphelins : app-a"
    assert "~11 min" in a["body"] and "Action requise" in a["body"]
    assert a["action_url"] == "#audit?tab=errors&f_path=/api/apps/register&f_code=401"
    assert a["action_label"] == "Ouvrir dans l'Audit"


def test_m2m_orphan_alert_says_to_check_the_token_failure_first():
    """L'alerte ne fait pas régénérer le secret à l'aveugle. Un jeton M2M vit
    60 minutes par défaut : une app saine qui n'en a pas émis depuis `orphan_since`
    paraît orpheline si un tiers envoie des ré-inscriptions sans jeton pour son
    slug — et régénérer son secret casserait une app saine. Le corps dit donc de
    VÉRIFIER D'ABORD l'échec au jeton du compte propriétaire (Audit, erreurs de
    /api/auth/token, identifiant tenté), la régénération venant après."""
    alerts = evaluate_alerts(_metrics(m2m_orphan={"app-a": 11.0}), THRESHOLDS, {}, NOW)
    body = alerts[0]["body"]
    assert "/api/auth/token" in body and "identifiant tenté" in body
    assert body.index("/api/auth/token") < body.index("régénérer"), (
        "la vérification de l'échec au jeton doit précéder la régénération, dans le texte"
    )
    assert "dans ce cas" in body, "la régénération doit être conditionnée à l'échec au jeton"


def test_m2m_orphan_alert_fires_once_per_impasse_then_rings_again():
    """UNE alerte par impasse. La ligne d'état effacée (jeton émis pour le compte
    propriétaire, app supprimée) ré-arme l'alerte : une impasse ultérieure
    re-sonne — le vérificateur ne sait pas notifier la résolution."""
    state = {}
    first = evaluate_alerts(_metrics(m2m_orphan={"app-a": 11.0}), THRESHOLDS, state, NOW)
    assert _keys(first) == ["m2m_orphan_credentials:app-a"]
    # résolue (ligne d'état effacée) : plus d'alerte
    assert evaluate_alerts(_metrics(m2m_orphan={}), THRESHOLDS, state, NOW + 60) == []
    # nouvelle impasse une minute après : nouvelle alerte, sans attendre le cooldown
    again = evaluate_alerts(_metrics(m2m_orphan={"app-a": 11.0}), THRESHOLDS, state, NOW + 120)
    assert _keys(again) == ["m2m_orphan_credentials:app-a"]
    # même impasse bien après le cooldown : silence
    later = evaluate_alerts(
        _metrics(m2m_orphan={"app-a": 47.0}), THRESHOLDS, state,
        NOW + 120 + THRESHOLDS["cooldown_min"] * 60 + 1,
    )
    assert later == []


def test_m2m_orphan_alert_threshold_in_seconds():
    """Le délai est en SECONDES et la métrique en minutes, comparaison stricte :
    seuil absent du dictionnaire → défaut 600 s, et 10,0 min reste silencieux ;
    seuil explicite (clé `m2m_orphan_alert_after_s`) honoré."""
    assert evaluate_alerts(_metrics(m2m_orphan={"app-a": 10.0}), THRESHOLDS, {}, NOW) == []
    thresholds = {**THRESHOLDS, "m2m_orphan_alert_after_s": 60}
    alerts = evaluate_alerts(_metrics(m2m_orphan={"app-a": 4.0}), thresholds, {}, NOW)
    assert _keys(alerts) == ["m2m_orphan_credentials:app-a"]


# =============================================================================
# TRACKING OFFLINE — collect_metrics n'alimente _offline_since que pour les
# statuts 'unhealthy' (les apps 'stopped' / 'healthy' en sortent — statut
# Docker classé par le health_checker)
# =============================================================================

@pytest.mark.asyncio
async def test_collect_metrics_ignores_stopped_status(monkeypatch):
    """Une app volontairement arrêtée ('stopped') ne doit PAS armer le
    tracking offline — seul 'unhealthy' (conteneur actif mais injoignable)
    alimente _offline_since ; 'healthy' purge le slug."""
    import app.alert_checker as alert_checker
    import app.health_checker as health_checker

    monkeypatch.setattr(
        health_checker,
        "get_all_health_statuses",
        lambda: {"a": {"status": "stopped"}, "b": {"status": "unhealthy"}},
    )
    alert_checker._offline_since = {}
    try:
        await alert_checker.collect_metrics()
        assert "a" not in alert_checker._offline_since  # stopped → ignorée
        assert "b" in alert_checker._offline_since      # unhealthy → trackée

        monkeypatch.setattr(
            health_checker,
            "get_all_health_statuses",
            lambda: {"a": {"status": "healthy"}, "b": {"status": "healthy"}},
        )
        await alert_checker.collect_metrics()
        assert alert_checker._offline_since == {}  # healthy → purge
    finally:
        alert_checker._offline_since = {}


def test_cooldown_suppresses_repeat_within_window():
    state = {}
    first = evaluate_alerts(_metrics(error_count_10m=31), THRESHOLDS, state, NOW)
    assert _keys(first) == ["error_rate"]
    # même alerte 1 min plus tard : silence
    second = evaluate_alerts(
        _metrics(error_count_10m=31), THRESHOLDS, state, NOW + 60
    )
    assert second == []


def test_cooldown_expires_after_window():
    state = {}
    evaluate_alerts(_metrics(error_count_10m=31), THRESHOLDS, state, NOW)
    later = NOW + THRESHOLDS["cooldown_min"] * 60 + 1
    again = evaluate_alerts(_metrics(error_count_10m=31), THRESHOLDS, state, later)
    assert _keys(again) == ["error_rate"]


def test_other_keys_fire_during_cooldown():
    state = {}
    evaluate_alerts(_metrics(error_count_10m=31), THRESHOLDS, state, NOW)
    alerts = evaluate_alerts(_metrics(sse_clients=501), THRESHOLDS, state, NOW + 60)
    assert _keys(alerts) == ["sse_capacity"]


# =============================================================================
# ACTIONS — deeplink Audit sur les alertes éligibles (notif actionnable)
# =============================================================================
# Format figé par l'intégrateur : action_url = "#audit?tab=<onglet>&f_<clé>=
# <valeur>" ; f_* deviennent les filtres de l'onglet (auditAlertDetails attend
# {"tab", "filters"}). Une alerte dont les lignes ne sont PAS visibles dans
# l'onglet ciblé n'a PAS de bouton (ex. app_offline).

def _alert_by_key(alerts, key):
    return next(a for a in alerts if a["key"] == key)


def test_error_rate_alert_links_to_audit_errors_tab():
    """Pic d'erreurs → onglet Erreurs de l'Audit, sans filtre (tous types)."""
    alerts = evaluate_alerts(_metrics(error_count_10m=31), THRESHOLDS, {}, NOW)
    a = _alert_by_key(alerts, "error_rate")
    assert a["action_url"] == "#audit?tab=errors"
    assert a["action_label"]


def test_auth_failures_alert_links_to_401_errors():
    """Rafale d'auth → Erreurs 401 (code dominant : tokens expirés, logins)."""
    alerts = evaluate_alerts(_metrics(auth_failures_10m=21), THRESHOLDS, {}, NOW)
    a = _alert_by_key(alerts, "auth_failures")
    assert a["action_url"] == "#audit?tab=errors&f_code=401"
    assert a["action_label"]


def test_sse_auth_storm_alert_has_no_action():
    """Storm 401 SSE : PAS de bouton.

    Les 401 sur /api/events/stream sont explicitement exclus de error_logs
    (http_exception_handler, main.py) et seulement comptés en mémoire →
    l'onglet Erreurs de l'Audit n'afficherait aucune ligne correspondante.
    """
    alerts = evaluate_alerts(_metrics(sse_auth_failures_1h=101), THRESHOLDS, {}, NOW)
    a = _alert_by_key(alerts, "sse_auth_failures")
    assert "action_url" not in a
    assert "action_label" not in a


def test_sse_capacity_alert_has_no_action():
    """Charge SSE : compteur mémoire de clients connectés, rien dans l'Audit."""
    alerts = evaluate_alerts(_metrics(sse_clients=501), THRESHOLDS, {}, NOW)
    a = _alert_by_key(alerts, "sse_capacity")
    assert "action_url" not in a
    assert "action_label" not in a


def test_db_write_errors_alert_has_no_action():
    """Erreurs d'écriture DB : compteur mémoire d'échecs sur chemins SSE —
    ces lignes ne peuvent pas figurer dans error_logs (la DB a échoué)."""
    alerts = evaluate_alerts(_metrics(db_write_errors_1h=11), THRESHOLDS, {}, NOW)
    a = _alert_by_key(alerts, "db_write_errors")
    assert "action_url" not in a
    assert "action_label" not in a


def test_app_offline_alert_has_no_action():
    """App offline : aucune ligne Audit correspondante (état santé, pas d'erreur HTTP)."""
    alerts = evaluate_alerts(
        _metrics(apps_offline_min={"mon-app": 7}), THRESHOLDS, {}, NOW
    )
    a = _alert_by_key(alerts, "app_offline:mon-app")
    assert "action_url" not in a
    assert "action_label" not in a


# =============================================================================
# LIVRAISON — deliver_alerts (persisted UserMessage + SSE temps réel)
# =============================================================================

@pytest.mark.asyncio
async def test_deliver_alerts_sse_payload_includes_message_id(
    monkeypatch, async_session, admin_user
):
    """Le payload SSE d'une alerte transporte l'id du UserMessage persisté.

    Incident 09/11/2026 : deliver_alerts émettait un payload SANS id → le front
    (messages-inbox.js) retombait sur Date.now() comme id et rappelait
    POST /api/messages/<timestamp>/read → overflow int32 côté asyncpg (500 en
    boucle sur /read, pic d'erreurs Hub).
    """
    import app.routes.events as events

    sent = []

    async def fake_send_to_user(user_id, event, payload):
        sent.append((user_id, event, payload))

    monkeypatch.setattr(events, "send_to_user", fake_send_to_user)

    from app.alert_checker import deliver_alerts

    alerts = [{
        "key": "error_rate",
        "priority": "warning",
        "title": "Pic d'erreurs Hub",
        "body": "42 erreurs enregistrées en 10 min",
    }]
    delivered = await deliver_alerts(alerts)
    assert delivered == 1

    # L'alerte est persistée en UserMessage...
    from sqlalchemy import select
    from app.models import UserMessage
    msg = (await async_session.execute(select(UserMessage))).scalars().first()
    assert msg is not None

    # ...et le SSE transporte CE même id (sinon le front marque un id inventé en lu)
    assert len(sent) == 1
    user_id, event, payload = sent[0]
    assert user_id == admin_user.id
    assert event == "user_message"
    assert payload["id"] == msg.id
    assert payload["title"] == "Pic d'erreurs Hub"
    assert payload["priority"] == "warning"
    assert payload["key"] == "error_rate"


@pytest.mark.asyncio
async def test_deliver_alerts_persists_action_fields(monkeypatch, async_session, admin_user):
    """deliver_alerts copie action_url/action_label de l'alerte vers le UserMessage.

    Notifs actionnables : l'admin doit pouvoir ouvrir l'onglet Audit concerné
    directement depuis la notification (bouton rendu par le front).
    """
    import app.routes.events as events

    async def fake_send_to_user(user_id, event, payload):
        pass

    monkeypatch.setattr(events, "send_to_user", fake_send_to_user)

    from app.alert_checker import deliver_alerts

    alerts = [{
        "key": "auth_failures",
        "priority": "warning",
        "title": "🔐 Échecs d'authentification en rafale",
        "body": "25 échecs 401/403 API en 10 min",
        "action_url": "#audit?tab=errors&f_code=401",
        "action_label": "Ouvrir dans l'Audit",
    }]
    delivered = await deliver_alerts(alerts)
    assert delivered == 1

    from sqlalchemy import select
    from app.models import UserMessage
    msg = (await async_session.execute(select(UserMessage))).scalars().first()
    assert msg is not None
    assert msg.action_url == "#audit?tab=errors&f_code=401"
    assert msg.action_label == "Ouvrir dans l'Audit"


@pytest.mark.asyncio
async def test_deliver_alerts_without_action_persists_null_fields(
    monkeypatch, async_session, admin_user
):
    """Alerte sans action (ex. app_offline) : champs action laissés NULL."""
    import app.routes.events as events

    async def fake_send_to_user(user_id, event, payload):
        pass

    monkeypatch.setattr(events, "send_to_user", fake_send_to_user)

    from app.alert_checker import deliver_alerts

    alerts = [{
        "key": "app_offline:mon-app",
        "priority": "urgent",
        "title": "🚨 App offline : mon-app",
        "body": "L'app mon-app est injoignable depuis ~9 min.",
    }]
    delivered = await deliver_alerts(alerts)
    assert delivered == 1

    from sqlalchemy import select
    from app.models import UserMessage
    msg = (await async_session.execute(select(UserMessage))).scalars().first()
    assert msg is not None
    assert msg.action_url is None
    assert msg.action_label is None


# =============================================================================
# SEUILS — defaults recalibrés + exposition brute-force (design 27/11/2026)
# =============================================================================

def test_default_thresholds_recalibrated():
    """Bruit normal d'un parc ~150 users (20 échecs/1 h) ne doit plus alerter :
    défauts globaux relevés + nouveau bloc brute-force."""
    from app.config import Settings
    s = Settings()
    assert s.alert_auth_failures_10m == 150
    assert s.alert_error_rate_10m == 200
    assert s.alert_bf_window_s == 60
    assert s.alert_bf_login_max == 10
    assert s.alert_bf_ip_max == 15
    assert s.alert_bf_m2m_max == 15


def test_thresholds_from_settings_exposes_brute_force():
    from app.alert_checker import thresholds_from_settings
    t = thresholds_from_settings()
    for k, v in (("bf_window_s", 60), ("bf_login_max", 10),
                 ("bf_ip_max", 15), ("bf_m2m_max", 15)):
        assert t[k] == v


def test_thresholds_from_settings_exposes_m2m_orphan_delay(settings):
    """Le délai d'alerte de l'impasse M2M est un MAPPING réglage → seuil :
    `thresholds_from_settings` rend `m2m_autoheal_alert_after_s` tel quel — jamais
    une valeur codée, jamais un autre réglage. Le réglage est posé explicitement à
    une valeur non ambiguë : le test ne dépend ni de la valeur par défaut ni de
    l'environnement (un déploiement qui personnalise M2M_AUTOHEAL_ALERT_AFTER_S le
    faisait échouer). La fixture `settings` restaure le champ."""
    from app.alert_checker import thresholds_from_settings
    settings.m2m_autoheal_alert_after_s = 1234
    assert thresholds_from_settings()["m2m_orphan_alert_after_s"] == 1234


def test_bruteforce_login_alert_urgent():
    """Attaque distribuée : 15 échecs sur UN login depuis 2 IP (chaque IP sous
    le seuil IP) → Urgent, coupable nommé."""
    state = {}
    m = _metrics(brute_force={"login": {"jdupont": {"count": 15, "ips": 2}},
                              "ip": {}, "m2m": {}})
    alerts = evaluate_alerts(m, THRESHOLDS, state, NOW)
    assert _keys(alerts) == ["brute_force:login:jdupont"]
    a = alerts[0]
    assert a["priority"] == "urgent"
    assert "jdupont" in a["title"]
    assert "15" in a["body"] and "2 IP" in a["body"] and "60s" in a["body"]


def test_bruteforce_ip_alert_with_deeplink():
    state = {}
    m = _metrics(brute_force={"login": {}, "ip": {"203.0.113.9": 20}, "m2m": {}})
    a = _alert_by_key(evaluate_alerts(m, THRESHOLDS, state, NOW), "brute_force:ip:203.0.113.9")
    assert a["priority"] == "urgent"
    assert a["action_url"] == "#audit?tab=logs&f_ip=203.0.113.9"
    assert a["action_label"] == "Ouvrir dans l'Audit"


def test_bruteforce_m2m_alert_with_deeplink():
    state = {}
    m = _metrics(brute_force={"login": {}, "ip": {}, "m2m": {"client-x": 18}})
    a = _alert_by_key(evaluate_alerts(m, THRESHOLDS, state, NOW), "brute_force:m2m:client-x")
    assert a["priority"] == "urgent"
    assert a["action_url"] == "#audit?tab=errors&f_path=/api/auth/token"


def test_bruteforce_login_alert_has_no_action():
    """Pas de filtre par login visé côté Audit (onglet Logs filtre par IP) →
    pas de bouton (convention ALERT_ACTIONS)."""
    state = {}
    m = _metrics(brute_force={"login": {"jdupont": {"count": 15, "ips": 1}}, "ip": {}, "m2m": {}})
    a = _alert_by_key(evaluate_alerts(m, THRESHOLDS, state, NOW), "brute_force:login:jdupont")
    assert "action_url" not in a


def test_bruteforce_at_threshold_silent():
    """Strictement > (cohérence) : == seuil → silence."""
    state = {}
    m = _metrics(brute_force={"login": {"jdupont": {"count": 10, "ips": 1}},
                              "ip": {"1.2.3.4": 15}, "m2m": {"c": 15}})
    assert evaluate_alerts(m, THRESHOLDS, state, NOW) == []


def test_bruteforce_cooldown_per_culprit():
    """Cooldown indépendant par coupable : un NOUVEAU coupable alerte pendant
    le cooldown d'un autre."""
    state = {}
    m1 = _metrics(brute_force={"login": {"jdupont": {"count": 15, "ips": 1}}, "ip": {}, "m2m": {}})
    assert _keys(evaluate_alerts(m1, THRESHOLDS, state, NOW)) == ["brute_force:login:jdupont"]
    # même coupable 1 min plus tard : silence
    assert evaluate_alerts(m1, THRESHOLDS, state, NOW + 60) == []
    # autre coupable pendant ce cooldown : alerte
    m2 = _metrics(brute_force={"login": {"marie": {"count": 12, "ips": 1}}, "ip": {}, "m2m": {}})
    assert _keys(evaluate_alerts(m2, THRESHOLDS, state, NOW + 60)) == ["brute_force:login:marie"]


# =============================================================================
# COLLECTE BRUTE-FORCE — collect_metrics (GROUP BY fenêtre glissante)
# =============================================================================

@pytest.mark.asyncio
async def test_collect_metrics_brute_force_grouping(async_session):
    """Fenêtre glissante + GROUP BY par identité ; le M2M ne compte PAS dans
    la dimension IP (mints derrière l'IP gateway — incident 09/11/2026)."""
    from datetime import timedelta
    from app.models import AuditLog, ErrorLog, utcnow

    now = utcnow()
    async_session.add_all(
        [AuditLog(action="login_failed", target="jdupont",
                  ip_address=ip, created_at=now)
         for ip in ("203.0.113.9", "203.0.113.10") for _ in range(6)]       # 12, 2 IP
        + [AuditLog(action="login_failed", target="marie",
                    ip_address="198.51.100.1", created_at=now) for _ in range(3)]
        + [AuditLog(action="login_failed", target="jdupont",
                    ip_address="203.0.113.9", created_at=now - timedelta(seconds=120))]  # hors fenêtre
        + [ErrorLog(error_code=c, request_path="/api/auth/login",
                    ip_address="203.0.113.9", created_at=now)
           for c in [401] * 6 + [429] * 4]                                   # 10 même IP
        + [ErrorLog(error_code=429, request_path="/api/auth/token",
                    ip_address="10.42.0.1", created_at=now) for _ in range(3)]          # JAMAIS dim IP
        + [ErrorLog(error_code=c, request_path="/api/auth/token",
                    ip_address="10.42.0.1", attempted_client_id="client-x",
                    created_at=now)
           for c in [401] * 8 + [403] * 4 + [429] * 6]                       # 18 client-x
        + [ErrorLog(error_code=401, request_path="/api/auth/token",
                    ip_address="203.0.113.9", created_at=now)]                # sans client_id : ignoré
        + [ErrorLog(error_code=500, request_path="/api/other",
                    ip_address="203.0.113.9", created_at=now)]                # bruit
    )
    await async_session.commit()

    import app.alert_checker as alert_checker
    metrics = await alert_checker.collect_metrics()
    bf = metrics["brute_force"]
    assert bf["login"]["jdupont"] == {"count": 12, "ips": 2}   # hors fenêtre exclu
    assert bf["login"]["marie"] == {"count": 3, "ips": 1}
    assert bf["ip"] == {"203.0.113.9": 10}                     # 10.42.0.1 (token) absent
    assert bf["m2m"] == {"client-x": 18}


# =============================================================================
# COLLECTE IMPASSE M2M — collect_metrics (métrique « m2m_orphan »)
# =============================================================================

@pytest.mark.asyncio
async def test_collect_metrics_reports_declared_m2m_impasse(async_session):
    """Une impasse déclarée en base (ligne d'état, compte propriétaire sans jeton
    depuis orphan_since) remonte dans la métrique `m2m_orphan`, en minutes."""
    import app.alert_checker as alert_checker
    from tests.test_m2m_heal_state import _seed_guard_app, _three_refusals

    await _seed_guard_app(async_session)
    await _three_refusals(async_session)
    metrics = await alert_checker.collect_metrics()
    assert set(metrics["m2m_orphan"]) == {"guard-app"}
    assert 0 <= metrics["m2m_orphan"]["guard-app"] < 1


@pytest.mark.asyncio
async def test_collect_metrics_survives_unreadable_m2m_impasses(monkeypatch, caplog):
    """`collect_metrics` n'isole aucune de ses requêtes : un échec de la lecture
    des impasses ferait sauter TOUTES les alertes du tour. La lecture est encadrée
    — autres métriques intactes, warning — et la clé `m2m_orphan` est ABSENTE :
    « illisible » n'est pas « vide », une clé vide ré-armerait les alertes."""
    import logging

    import app.alert_checker as alert_checker
    import app.m2m_heal as m2m_heal

    async def unreadable(db, now=None):
        raise RuntimeError("relation m2m_heal_state indisponible")

    monkeypatch.setattr(m2m_heal, "declared_impasses", unreadable)
    with caplog.at_level(logging.WARNING, logger="app.alert_checker"):
        metrics = await alert_checker.collect_metrics()
    assert "m2m_orphan" not in metrics
    assert metrics["brute_force"] == {"login": {}, "ip": {}, "m2m": {}}
    assert any("Impasses M2M" in r.getMessage() for r in caplog.records)
    # Ce tour s'évalue sans erreur et ne touche pas aux clés armées de la famille
    armed = {"m2m_orphan_credentials:app-a": NOW - 60}
    assert evaluate_alerts(metrics, THRESHOLDS, armed, NOW) == []
    assert armed == {"m2m_orphan_credentials:app-a": NOW - 60}
