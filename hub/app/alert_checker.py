# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Alertes admin sur seuils — poussées via le canal messages Hub.

Audit 08/11/2026 : le Hub n'avait AUCUNE alerte poussée (tout en pull via
le dashboard). Ce vérificateur périodique collecte des métriques légères
(compteurs mémoire + error_logs DB), évalue des seuils configurables et
livre les alertes aux admins via user_messages (priorités) + SSE.

Partie pure testable : evaluate_alerts(metrics, thresholds, state, now).
Seuils/cooldown : Settings (alert_*), defaults conservateurs.
"""
import asyncio
import logging
import time
from typing import Callable, Dict, List

from app.config import get_settings

logger = logging.getLogger(__name__)

# État en mémoire : {alert_key: dernier envoi} et {slug: première observation offline}
_alert_state: Dict[str, float] = {}
_offline_since: Dict[str, float] = {}

_alert_task = None

# Cibles in-app actionnables (deeplink Audit). Format figé par l'intégrateur :
# action_url = "#audit?tab=<onglet>&f_<clé>=<valeur>" — f_* deviennent les
# filtres de l'onglet (auditAlertDetails attend {"tab": ..., "filters": {...}}).
# Une alerte absente du mapping = pas de bouton : on n'ajoute une action QUE si
# l'onglet ciblé montre vraiment les lignes comptées par l'alerte.
# - error_rate : compte les lignes error_logs → onglet Erreurs, sans filtre.
# - auth_failures : compte les 401+403 (auth_failures_10m) ; 401 est le code
#   dominant (tokens expirés/invalides, logins échoués) et une option réelle
#   du filtre Audit → f_code=401.
# - m2m_orphan_credentials:<slug> (clé dynamique, résolue par _action_for) :
#   l'impasse naît des 401 « jeton absent » de la porte de ré-inscription,
#   des lignes error_logs qui portent le slug → onglet Erreurs, filtré sur ce
#   chemin et ce code.
# SANS action (les lignes ne sont pas dans l'onglet Erreurs) :
# - sse_auth_failures : les 401 /api/events/stream sont exclus de error_logs
#   (http_exception_handler, main.py) et seulement comptés en mémoire ;
# - sse_capacity : compteur mémoire de clients connectés (aucune ligne Audit) ;
# - db_write_errors : échecs d'écriture DB sur chemins SSE (compteur mémoire,
#   pas de ligne error_logs puisque la DB a échoué) ;
# - app_offline:{slug} : état santé, pas d'erreur HTTP loggée.
ALERT_ACTIONS: Dict[str, dict] = {
    "error_rate": {
        "action_url": "#audit?tab=errors",
        "action_label": "Ouvrir dans l'Audit",
    },
    "auth_failures": {
        "action_url": "#audit?tab=errors&f_code=401",
        "action_label": "Ouvrir dans l'Audit",
    },
    "m2m_orphan_credentials": {
        "action_url": "#audit?tab=errors&f_path=/api/apps/register&f_code=401",
        "action_label": "Ouvrir dans l'Audit",
    },
}


def _action_for(key: str) -> dict | None:
    """Résoud l'action deeplink d'une clé d'alerte : exact via ALERT_ACTIONS,
    puis préfixe pour les clés dynamiques brute_force:* (le coupable — IP ou
    client_id — n'est connu qu'au moment du fire) et m2m_orphan_credentials:*
    (action commune à la famille), sinon None (pas de bouton)."""
    if key in ALERT_ACTIONS:
        return ALERT_ACTIONS[key]
    if key.startswith("brute_force:ip:"):
        return {
            "action_url": f"#audit?tab=logs&f_ip={key.split(':', 2)[2]}",
            "action_label": "Ouvrir dans l'Audit",
        }
    if key.startswith("brute_force:m2m:"):
        return {
            "action_url": "#audit?tab=errors&f_path=/api/auth/token",
            "action_label": "Ouvrir dans l'Audit",
        }
    if key.startswith("m2m_orphan_credentials:"):
        return ALERT_ACTIONS["m2m_orphan_credentials"]
    return None


# ---------------------------------------------------------------------------
# Partie pure (testée) : seuils + cooldown
# ---------------------------------------------------------------------------

def _fire_transition_only(
    state: Dict[str, float],
    now: float,
    *,
    prefix: str,
    tracked: Dict[str, float],
    silent_when: Callable[[float], bool],
    priority: str,
    title: Callable[[str, float], str],
    body: Callable[[str, float], str],
    action_for: Callable[[str], dict | None],
) -> List[dict]:
    """Émet les alertes d'une famille « transition-only » : UNE par épisode, sans
    cooldown (n'emprunte pas `fire`) ; rend celles de ce tour et mute `state`.

    `tracked` associe un slug à la valeur observée (des minutes) ; un slug qui
    en sort met fin à son épisode.
    1) Ré-armement AVANT le fire : tout slug sorti du tracking purge sa clé → un
       épisode ultérieur re-déclenche. Rien ne notifie la fin d'un épisode.
    2) Fire conditionné : `silent_when(valeur)` → silence, et aucun armement ;
       clé déjà posée (épisode déjà signalé) → silence.
    L'action n'est greffée QUE si `action_for(clé)` trouve quelque chose.
    """
    for key in [k for k in state if k.startswith(prefix)]:
        if key.split(":", 1)[1] not in tracked:
            del state[key]
    alerts: List[dict] = []
    for slug, value in tracked.items():
        if silent_when(value):
            continue
        key = f"{prefix}{slug}"
        if key in state:
            continue
        state[key] = now
        alert = {
            "key": key,
            "title": title(slug, value),
            "body": body(slug, value),
            "priority": priority,
        }
        action = action_for(key)
        if action:
            alert["action_url"] = action["action_url"]
            alert["action_label"] = action["action_label"]
        alerts.append(alert)
    return alerts


def evaluate_alerts(
    metrics: dict,
    thresholds: dict,
    state: Dict[str, float],
    now: float,
) -> List[dict]:
    """Évalue les seuils et retourne les alertes à livrer.

    - `state` est muté : chaque alerte envoyée y enregistre son horodatage.
    - Une même clé ne re-déclenche pas avant `cooldown_min` minutes.
      Exception : les clés `app_offline:*` et `m2m_orphan_credentials:*` sont
      transition-only — une seule alerte par épisode, sans cooldown ; la clé
      est purgée quand le slug sort du tracking (récupération, résolution),
      ce qui ré-arme l'alerte. Les deux familles passent par
      `_fire_transition_only`.
    """
    alerts: List[dict] = []
    cooldown_s = thresholds["cooldown_min"] * 60

    def fire(key: str, title: str, body: str, priority: str) -> None:
        last = state.get(key)
        if last is not None and now - last < cooldown_s:
            return
        state[key] = now
        alert = {"key": key, "title": title, "body": body, "priority": priority}
        action = _action_for(key)
        if action:
            alert["action_url"] = action["action_url"]
            alert["action_label"] = action["action_label"]
        alerts.append(alert)

    if metrics["error_count_10m"] > thresholds["error_rate_10m"]:
        fire(
            "error_rate",
            "⚡ Pic d'erreurs Hub",
            f"{metrics['error_count_10m']} erreurs enregistrées en 10 min "
            f"(seuil {thresholds['error_rate_10m']}). Voir dashboard Audit → Erreurs.",
            "warning",
        )

    if metrics["auth_failures_10m"] > thresholds["auth_failures_10m"]:
        fire(
            "auth_failures",
            "🔐 Échecs d'authentification en rafale",
            f"{metrics['auth_failures_10m']} échecs 401/403 API en 10 min "
            f"(seuil {thresholds['auth_failures_10m']}).",
            "warning",
        )

    # Bruteforce par identité — fenêtre courte, coupable nommé, clé par
    # coupable (cooldown indépendant). Strictement >.
    window = thresholds["bf_window_s"]
    for target, info in metrics["brute_force"]["login"].items():
        if info["count"] > thresholds["bf_login_max"]:
            fire(
                f"brute_force:login:{target}",
                f"🚨 Bruteforce login : {target}",
                f"{info['count']} échecs de login sur « {target} » en {window}s "
                f"depuis {info['ips']} IP distinctes.",
                "urgent",
            )
    for ip, count in metrics["brute_force"]["ip"].items():
        if count > thresholds["bf_ip_max"]:
            fire(
                f"brute_force:ip:{ip}",
                f"🚨 Bruteforce depuis l'IP {ip}",
                f"{count} échecs de login (401+429) depuis {ip} en {window}s.",
                "urgent",
            )
    for client_id, count in metrics["brute_force"]["m2m"].items():
        if count > thresholds["bf_m2m_max"]:
            fire(
                f"brute_force:m2m:{client_id}",
                f"🚨 Martelage M2M : {client_id}",
                f"{count} échecs M2M (401/403/429) sur le client {client_id} "
                f"en {window}s.",
                "urgent",
            )

    if metrics["sse_auth_failures_1h"] > thresholds["sse_auth_failures_1h"]:
        fire(
            "sse_auth_failures",
            "🔐 Storm 401 sur le flux SSE",
            f"{metrics['sse_auth_failures_1h']} échecs d'auth SSE en 1 h "
            f"(seuil {thresholds['sse_auth_failures_1h']}). Typique post-boot "
            f"(beacon régénéré) ou tokens expirés d'apps legacy.",
            "warning",
        )

    if metrics["sse_clients"] > thresholds["sse_clients_max"]:
        fire(
            "sse_capacity",
            "🚨 Charge SSE élevée",
            f"{metrics['sse_clients']} clients SSE connectés "
            f"(seuil {thresholds['sse_clients_max']}).",
            "urgent",
        )

    if metrics["db_write_errors_1h"] > thresholds["db_write_errors_1h"]:
        fire(
            "db_write_errors",
            "🚨 Erreurs d'écriture DB",
            f"{metrics['db_write_errors_1h']} erreurs d'écriture DB en 1 h "
            f"(deadlocks ?). Vérifier les logs hub-api.",
            "urgent",
        )

    # Alerte app offline — transition-only : UNE alerte warning par épisode
    # offline (plus de répétition toutes les cooldown_min). Le cooldown ne
    # s'applique PAS aux clés app_offline:* : leur ré-armement est conditionné
    # à la récupération. Seules les apps 'unhealthy' (conteneur actif mais
    # injoignable) figurent dans apps_offline_min — une app volontairement
    # arrêtée ('stopped') n'est plus une erreur (cf. collect_metrics).
    alerts.extend(_fire_transition_only(
        state, now,
        prefix="app_offline:",
        tracked=metrics["apps_offline_min"],
        silent_when=lambda minutes: minutes <= thresholds["app_offline_min"],
        priority="warning",
        title=lambda slug, minutes: f"🔧 App injoignable : {slug}",
        body=lambda slug, minutes: (
            f"L'app {slug} ne répond pas alors que son conteneur est actif "
            f"(~{int(minutes)} min)."
        ),
        # État santé, pas d'erreur HTTP loggée : jamais de bouton.
        action_for=ALERT_ACTIONS.get,
    ))

    # Alerte impasse d'identifiants M2M (spec 2026-12-06, § 6.7) — transition-only
    # comme app_offline : UNE alerte warning par impasse. Elle se fonde sur la
    # ligne d'état persistante, pas sur les refus : elle survit au redémarrage du
    # Hub et ne dépend pas de la cadence de l'app. Métrique en minutes, seuil en
    # secondes ; strictement >.
    # Ré-armement (dans `_fire_transition_only`, AVANT le fire) : le slug sort
    # de la métrique — sa clé est purgée, l'alerte peut re-sonner — quand la
    # ligne d'état est effacée (jeton émis pour le compte propriétaire, app
    # supprimée) OU quand l'impasse cesse d'être déclarée alors que la ligne
    # persiste (vivacité, compte inactif). Le vérificateur ne sait pas notifier
    # une résolution : l'admin n'est pas prévenu de la fin de l'épisode.
    # Clé absente des métriques = lecture en échec de ce tour (cf. collect_metrics) :
    # la famille est sautée, ni purge ni émission. « Illisible » n'est pas « plus
    # d'impasse » — qui lui se lit `{}` et ré-arme : purger sur un échec de
    # lecture ferait re-sonner l'alerte au tour suivant.
    m2m_orphan = metrics.get("m2m_orphan")
    if m2m_orphan is not None:
        alerts.extend(_fire_transition_only(
            state, now,
            prefix="m2m_orphan_credentials:",
            tracked=m2m_orphan,
            silent_when=lambda minutes: minutes * 60 <= thresholds.get("m2m_orphan_alert_after_s", 600),
            priority="warning",
            title=lambda slug, minutes: f"🔑 Identifiants M2M orphelins : {slug}",
            # Pas de régénération à l'aveugle : le jeton M2M vit 60 minutes par
            # défaut (M2M_ACCESS_TOKEN_EXPIRE_MINUTES), une app saine qui n'en a
            # pas émis depuis orphan_since paraît orpheline si un tiers envoie
            # des ré-inscriptions sans jeton pour son slug — et régénérer son
            # secret casserait une app saine.
            body=lambda slug, minutes: (
                f"L'app {slug} est refusée à sa ré-inscription depuis ~{int(minutes)} min "
                f"sans que son compte de service propriétaire n'ait émis de jeton. "
                f"À vérifier en premier, dans l'Audit (erreurs de /api/auth/token, "
                f"identifiant tenté) : que ce compte échoue bien à obtenir un jeton. "
                f"Action requise dans ce cas : régénérer le secret de son compte "
                f"de service propriétaire."
            ),
            # Clé dynamique : résolue par préfixe, jamais par ALERT_ACTIONS.get(key).
            action_for=_action_for,
        ))

    return alerts


def thresholds_from_settings() -> dict:
    s = get_settings()
    return {
        "error_rate_10m": s.alert_error_rate_10m,
        "auth_failures_10m": s.alert_auth_failures_10m,
        "sse_auth_failures_1h": s.alert_sse_auth_failures_1h,
        "sse_clients_max": s.alert_sse_clients_max,
        "app_offline_min": s.alert_app_offline_min,
        "db_write_errors_1h": s.alert_db_write_errors_1h,
        "cooldown_min": s.alert_cooldown_min,
        "bf_window_s": s.alert_bf_window_s,
        "bf_login_max": s.alert_bf_login_max,
        "bf_ip_max": s.alert_bf_ip_max,
        "bf_m2m_max": s.alert_bf_m2m_max,
        "m2m_orphan_alert_after_s": s.m2m_autoheal_alert_after_s,
    }


# ---------------------------------------------------------------------------
# Collecte + livraison
# ---------------------------------------------------------------------------

async def collect_metrics() -> dict:
    """Collecte légère : 2 comptes + 3 GROUP BY brute-force (fenêtre 60 s)
    + impasses d'identifiants M2M + compteurs mémoire + santé apps."""
    from datetime import timedelta

    from sqlalchemy import func, select

    from app.database import async_session_maker
    from app.health_checker import get_all_health_statuses
    from app.m2m_heal import declared_impasses
    from app.models import AuditLog, ErrorLog, utcnow
    from app.routes.events import (
        _connected_clients,
        db_write_errors_last_hour,
        sse_auth_failures_last_hour,
    )

    cutoff = utcnow() - timedelta(minutes=10)
    async with async_session_maker() as db:
        error_count = (
            await db.execute(
                select(func.count()).select_from(ErrorLog).where(ErrorLog.created_at > cutoff)
            )
        ).scalar() or 0
        auth_failures = (
            await db.execute(
                select(func.count()).select_from(ErrorLog).where(
                    ErrorLog.created_at > cutoff,
                    ErrorLog.error_code.in_([401, 403]),
                )
            )
        ).scalar() or 0

        # Bruteforce par identité : GROUP BY fenêtre glissante courte
        # (design 27/11/2026). Dimension IP limitée au login utilisateur :
        # les mints M2M de toutes les apps sortent de la même IP gateway
        # (incident 09/11/2026) — le martelage M2M a sa propre dimension.
        bf_cutoff = utcnow() - timedelta(seconds=get_settings().alert_bf_window_s)
        login_groups = (
            await db.execute(
                select(
                    AuditLog.target,
                    func.count().label("cnt"),
                    func.count(func.distinct(AuditLog.ip_address)).label("ips"),
                )
                .where(AuditLog.action == "login_failed",
                       AuditLog.created_at > bf_cutoff)
                .group_by(AuditLog.target)
                .order_by(func.count().desc())
                .limit(20)
            )
        ).all()
        ip_groups = (
            await db.execute(
                select(ErrorLog.ip_address, func.count())
                .where(ErrorLog.created_at > bf_cutoff,
                       ErrorLog.request_path == "/api/auth/login",
                       ErrorLog.error_code.in_([401, 429]))
                .group_by(ErrorLog.ip_address)
                .order_by(func.count().desc())
                .limit(20)
            )
        ).all()
        m2m_groups = (
            await db.execute(
                select(ErrorLog.attempted_client_id, func.count())
                .where(ErrorLog.created_at > bf_cutoff,
                       ErrorLog.request_path == "/api/auth/token",
                       ErrorLog.attempted_client_id.is_not(None),
                       ErrorLog.error_code.in_([401, 403, 429]))
                .group_by(ErrorLog.attempted_client_id)
                .order_by(func.count().desc())
                .limit(20)
            )
        ).all()

        # Impasses d'identifiants M2M (spec 2026-12-06, § 6.7) : slug → minutes
        # depuis orphan_since. En dernier dans la session, et isolée : aucune
        # autre requête n'est encadrée, un échec de celle-ci ne doit donc
        # faire sauter ni les autres métriques ni les alertes du tour.
        # « Illisible » n'est pas « plus d'impasse » : en cas d'échec la clé
        # reste ABSENTE des métriques — une clé vide ré-armerait les alertes.
        try:
            m2m_orphan = await declared_impasses(db)
        except Exception as e:
            logger.warning(f"⚠️ Impasses M2M non lues, famille d'alertes sautée pour ce tour : {e}")
            m2m_orphan = None

    now = time.time()
    # Seuls les 'unhealthy' (conteneur actif mais injoignable) arment le
    # tracking offline : 'stopped' (app volontairement arrêtée, statut Docker)
    # et 'healthy' sortent le slug du tracking — pas d'alerte pour un arrêt
    # volontaire.
    for slug, info in get_all_health_statuses().items():
        status = (info or {}).get("status", "healthy")
        if status == "unhealthy":
            _offline_since.setdefault(slug, now)
        else:
            _offline_since.pop(slug, None)

    apps_offline_min = {
        slug: (now - since) / 60 for slug, since in _offline_since.items()
    }

    metrics: dict = {
        "error_count_10m": int(error_count),
        "auth_failures_10m": int(auth_failures),
        "sse_auth_failures_1h": sse_auth_failures_last_hour(),
        "sse_clients": len(_connected_clients),
        "db_write_errors_1h": db_write_errors_last_hour(),
        "apps_offline_min": apps_offline_min,
        "brute_force": {
            "login": {t: {"count": int(c), "ips": int(i)} for t, c, i in login_groups},
            "ip": {ip: int(c) for ip, c in ip_groups},
            "m2m": {cid: int(c) for cid, c in m2m_groups},
        },
    }
    # `None` = lecture en échec : la clé reste absente, evaluate_alerts saute la famille.
    if m2m_orphan is not None:
        metrics["m2m_orphan"] = m2m_orphan
    return metrics


async def deliver_alerts(alerts: List[dict]) -> int:
    """Livre les alertes aux admins : UserMessage persistée + SSE temps réel."""
    from sqlalchemy import select

    from app.database import async_session_maker
    from app.models import User, UserMessage
    from app.routes.events import send_to_user

    if not alerts:
        return 0

    async with async_session_maker() as db:
        admins = (
            await db.execute(
                select(User).where(User.is_admin == True, User.is_active == True)  # noqa: E712
            )
        ).scalars().all()
        if not admins:
            logger.warning("⚠️ Alerte(s) à livrer mais aucun admin actif trouvé")
            return 0
        created: List[tuple[dict, User, UserMessage]] = []
        for alert in alerts:
            for admin in admins:
                msg = UserMessage(
                    sender_type="system",
                    sender_id=None,
                    target_type="user",
                    target_user_id=admin.id,
                    target_username=admin.username,
                    priority=alert["priority"],
                    title=alert["title"][:200],
                    body=alert["body"],
                    action_url=alert.get("action_url"),
                    action_label=alert.get("action_label"),
                    total_targets=1,
                )
                db.add(msg)
                created.append((alert, admin, msg))
        await db.commit()

    # Temps réel (ne casse jamais la boucle d'alerte)
    # NB : le payload transporte l'id du UserMessage persisté — sans lui, le
    # front retombe sur un id inventé (Date.now()) et rappelle /read avec,
    # → overflow int32 asyncpg (incident 09/11/2026).
    for alert, admin, msg in created:
        try:
            await send_to_user(
                admin.id,
                "user_message",
                {"id": msg.id, "title": alert["title"], "priority": alert["priority"],
                 "key": alert["key"]},
            )
        except Exception:
            pass
    return len(alerts)


async def run_alert_check() -> int:
    metrics = await collect_metrics()
    alerts = evaluate_alerts(metrics, thresholds_from_settings(), _alert_state, time.time())
    if alerts:
        delivered = await deliver_alerts(alerts)
        logger.warning(f"🔔 {delivered} alerte(s) admin livrée(s): {[a['key'] for a in alerts]}")
        return delivered
    return 0


async def periodic_alert_check():
    """Boucle périodique — démarre via le lifespan (alert_check_interval_s)."""
    interval = get_settings().alert_check_interval_s
    if interval <= 0:
        logger.info("🔔 Alertes sur seuils désactivées (ALERT_CHECK_INTERVAL_S=0)")
        return
    logger.info(f"🔔 Alertes sur seuils activées (vérification toutes les {interval}s)")
    while True:
        try:
            await asyncio.sleep(interval)
            await run_alert_check()
        except asyncio.CancelledError:
            logger.info("🛑 Vérificateur d'alertes arrêté")
            break
        except Exception as e:
            logger.warning(f"⚠️ Erreur vérification alertes: {e}")


def start_alert_checker_task():
    global _alert_task
    if _alert_task is None or _alert_task.done():
        try:
            loop = asyncio.get_running_loop()
            _alert_task = loop.create_task(periodic_alert_check())
        except RuntimeError:
            pass


def stop_alert_checker_task():
    global _alert_task
    if _alert_task is not None and not _alert_task.done():
        _alert_task.cancel()
    _alert_task = None
