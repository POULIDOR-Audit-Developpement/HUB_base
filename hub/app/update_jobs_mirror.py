# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Miroir des jobs du moteur de mise à jour — tâche de fond (spec
2026-12-06, § 14).

La source de vérité d'un job est le journal de l'hôte (`~/.config/hubctl/
journal/<id>/job.json`), jamais la table `update_jobs` : cette tâche recopie
chaque vue du démon (`GET /jobs?compact=1`, client app/update_engine.py)
dans le miroir, que l'UI relit sans jamais parler au moteur elle-même
(livraison 3 — le Hub est le seul interlocuteur de l'hôte).

- `job_from_view` : les champs d'une vue moteur vers les colonnes — pur.
  Les horodatages du journal sont ISO *aware* (`datetime.now(timezone.utc)
  .isoformat()`) : convertis en datetime naïf UTC (l'horloge du Hub,
  app.models.utcnow) avant toute écriture — asyncpg refuse un aware sur une
  colonne TIMESTAMP WITHOUT TIME ZONE (DataError). La vue ne porte ni
  `started_at` ni `finished_at` : `started_at` vaut `updated_at` à la
  première vue dans un état autre que `queued` (le travail a commencé),
  `finished_at` vaut `updated_at` à la vue qui fait passer l'état en
  terminal — ces deux colonnes ne sont JAMAIS écrasées une fois posées
  (cf. `_apply_view`), pour survivre à un ordre de vues incohérent. Les
  retours manuels (`kind="rollback"`, livraison 4) sont miroirés comme les
  autres : `subject` reste le composant, leur `plan` — le manifeste du
  point de restauration — est stocké tel quel, et un rollback n'altère
  jamais `last_deployment` (le filtre `kind == "app"` de
  routes/apps.py le tient hors du champ).
- `sync_once` : un passage — upsert de chaque vue ; première vue d'un job
  inconnu → ligne `origin="cli"` (soumis hors UI : hubctl direct), la ligne
  d'un job soumis via le proxy (`origin="ui"`, tâche 7) garde son origine ;
  chaque passage en état terminal est audité (`update_job_finished`) UNE
  fois par job — à la transition, jamais re-émis au poll suivant. Chaque
  verdict terminal OU entrée dans `blocked_host_step` est notifié aux
  admins actifs UNE fois par job (drapeau `notified`) — UserMessage système
  persisté (flush AVANT la diffusion SSE, pattern github_token_monitor) ;
  exceptions attrapées, la notification ne casse jamais le miroir. Moteur
  injoignable ou réponse hors contrat (EngineUnreachable OU EngineError :
  l'état du moteur est inconnu, ruling de revue du client) → aucune ligne
  modifiée, `{"unreachable": True}` — on ne déduit rien, on retentera.
- `mirror_loop` : la boucle du lifespan — sync_once, session neuve à chaque
  tour, puis le somme de `poll_delay` : rapproché (`update_engine_poll_active_s`)
  tant qu'une ligne du miroir est non terminal (suivi d'une bascule),
  distendu (`update_engine_poll_idle_s`) sinon (découverte d'un job CLI).

- `engine_has_active_job` : lecture DIRECTE du moteur (`list_jobs(active=True)`)
  pour les garde-fous — vrai si un job actif porte le sujet OU `kind == "hub"`
  (un job Hub touche tout le parc) ; moteur hors contrat → `EngineStateUnknown`
  (fail-CLOSED, décision du mainteneur du 09/12 : le demandeur REFUSE, il ne
  devine jamais l'état).

Aucune ligne du miroir n'est jamais effacée : l'historique des jobs reste
consultable après coupure, et la reprise après redémarrage du Hub (lignes
actives en base, verdict rendu pendant l'indisponibilité) se conclut au
premier tour — transition détectée contre l'état en base, audit émis une
fois. `log_action` ne commite pas : `sync_once` commite son passage entier
(vues + audits) en une transaction.
"""
import asyncio
import logging
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models import ACTIVE_STATES, TERMINAL_STATES, UpdateJob, User, UserMessage
from app.routes.audit import log_action
from app.update_engine import EngineError, EngineUnreachable, get_engine

logger = logging.getLogger(__name__)

# Tâche du miroir, détenue par start_update_jobs_mirror / stop_update_jobs_mirror.
_task: Optional[asyncio.Task] = None

# Origine posée à la découverte d'un job que le miroir n'a pas encore :
# tout job qui n'est pas né d'une soumission UI est un job CLI.
CLI_ORIGIN = "cli"


def _parse_utc(raw) -> Optional[datetime]:
    """Horodatage ISO du moteur → datetime naïf UTC ; None si illisible.

    Les horodatages du journal sont ISO *aware* (suffixe +00:00) : convertis
    en UTC puis délestés de leur tzinfo (asyncpg refuse un aware). Un ISO
    naïf est pris tel quel (déjà sur l'horloge du Hub) ; une valeur absente
    ou malformée ne bloque pas le miroir — la colonne reste vide."""
    try:
        stamp = datetime.fromisoformat(str(raw))
    except (TypeError, ValueError):
        return None
    if stamp.tzinfo is not None:
        stamp = stamp.astimezone(timezone.utc).replace(tzinfo=None)
    return stamp


def job_from_view(view: dict) -> dict:
    """Les champs d'une vue moteur vers les valeurs de colonnes d'UpdateJob ;
    pur — n'écrit rien, ne décide pas des colonnes préservées (cf.
    `_apply_view`).

    `kind` et `subject` sont repris tels quels : un retour manuel
    (`kind="rollback"`, livraison 4) est miroiré comme les autres —
    `subject` reste le composant, et son `plan`, le manifeste du point de
    restauration rendu par le moteur, est stocké tel quel.

    `mode` est le `request.mode` du job (update|install) ; `plan`, `verdict`,
    `versions`, `timings` sont repris tels quels (JSON du moteur). La
    demande stockée d'un rollback d'app porte EN PLUS l'identité de
    l'origine (ajoutée par le démon) : `request` est lu sans JAMAIS
    asserter sa forme — `mode` absent de la vue → colonne vide. Vue
    malformée (`id` ou `state` absent) : les colonnes obligatoires ressortent
    vides — `sync_once` ignore la vue AVANT insertion (warning + tour intact),
    jamais une ligne à état vide dans le miroir.
    """
    request = view.get("request")
    if not isinstance(request, dict):
        request = {}
    created_at = _parse_utc(view.get("created_at"))
    updated_at = _parse_utc(view.get("updated_at"))
    state = str(view.get("state") or "")
    return {
        "id": str(view.get("id") or ""),
        "kind": str(view.get("kind") or ""),
        "subject": str(view.get("subject") or ""),
        "state": state,
        "step": view.get("step"),
        "plan": view.get("plan"),
        "verdict": view.get("verdict"),
        "versions": view.get("versions"),
        "timings": view.get("timings"),
        "mode": request.get("mode"),
        "switch_started": bool(view.get("switch_started")),
        # Livraison 4 : le chemin du manifeste du point de restauration et
        # les étiquettes du retour manuel, rendus par le moteur (nés avec la
        # tâche 3 — absents d'une vue antérieure → None). Le retour manuel
        # les lit dans la ligne, jamais dans une vue éphémère.
        "restore_point": view.get("restore_point"),
        "rollback_tags": view.get("rollback_tags"),
        "created_at": created_at,
        "updated_at": updated_at,
        # Horodatages déduits (la vue ne les porte pas) : la valeur proposée
        # ici est celle de la PREMIÈRE vue qualifiante — `_apply_view` ne
        # posera jamais la sienne par-dessus une colonne déjà remplie.
        "started_at": updated_at if state != "queued" else None,
        "finished_at": updated_at if state in TERMINAL_STATES else None,
    }


def _apply_view(row: UpdateJob, values: dict) -> None:
    """Applique les valeurs d'une vue à la ligne du miroir (ne commite pas).

    `origin` et `triggered_by` ne sont jamais touchés : la ligne d'un job
    soumis via le proxy garde `origin="ui"` et son admin. `started_at` et
    `finished_at` ne bougent jamais une fois posés : ils datent la première
    vue hors file et celle du verdict — une vue plus ancienne (relue après
    un redémarrage) ne rejouerait pas le passé."""
    for column, value in values.items():
        if column in ("started_at", "finished_at"):
            if value is not None and getattr(row, column) is None:
                setattr(row, column, value)
        else:
            setattr(row, column, value)


# Secours d'étape hôte — le même que la vue atelier du front
# (admin-app-deploy.js : `job.remedy || 'sudo ./install.sh'`).
REMEDY_HOST_STEP = "sudo ./install.sh"

# Priorités du système de messages (VALID_PRIORITIES, routes/messages.py) :
# pas de « success » — la réussite se notifie en info, sobre.
PRIORITY_INFO = "info"
PRIORITY_WARNING = "warning"
PRIORITY_URGENT = "urgent"


def _notifying_transition(prev_state, new_state) -> bool:
    """Cette transition qualifie-t-elle une notification ? (pur.)

    - tout verdict terminal depuis un état non terminal (même lecture que
      l'audit `update_job_finished` : détection contre l'état en base) ;
    - l'entrée dans `blocked_host_step` — état ACTIF : la transition seule
      ne suffit pas à garantir l'unicité (l'état peut durer plusieurs
      polls), le drapeau `notified` complète ;
    - un job découvert déjà verdicté (état inconnu du miroir) notifie,
      comme il audite — un verdict rendu pendant l'indisponibilité du Hub
      se conclut au premier tour.
    """
    if new_state in TERMINAL_STATES:
        return prev_state not in TERMINAL_STATES
    if new_state == "blocked_host_step":
        return prev_state != "blocked_host_step"
    return False


def _action_for(kind, subject=None) -> tuple[str, str]:
    """Le lien et son libellé selon le sujet du job : la vue des
    applications pour une app, la vue Hub pour le Hub. Un retour manuel
    de sujet hub (``kind="rollback"``, ``subject="hub"``) pointe la vue
    Hub comme un job kind=hub — le lien suit le SUJET, pas le kind."""
    if kind == "hub" or subject == "hub":
        return "/admin-hub", "Voir le Hub"
    return "/admin-apps", "Voir l'application"


def verdict_notification(job_row, origin_view) -> Optional[dict]:
    """La notification d'un job du miroir — PURE : lit la ligne (APRÈS
    application de la vue) et la vue moteur à l'origine de la transition
    (c'est elle qui porte `remedy`, absent des colonnes du miroir) ;
    n'écrit rien, ne décide ni du drapeau ni des destinataires.

    Rend les champs d'un UserMessage système ciblé
    ({priority, title, body, action_url, action_label}) ou None si l'état
    ne se notifie pas (le miroir n'appelle qu'aux transitions qualifiantes,
    cf. `_notifying_transition` ; un état hors vocabulaire reste muet).

    Rédactions sobres (livraison 4, tâche 2 — présentées en revue) :
    - succeeded → info, libellé selon le mode (mise à jour / installation) ;
    - failed, rollback_failed → urgent, avec le motif du verdict et le
      remède rendu par la vue ;
    - rolled_back → warning (l'app a été restaurée dans son état précédent) ;
    - cancelled → info ;
    - blocked_host_step → warning, avec l'étape à lancer à la main sur la
      station (`remedy` de la vue, `sudo ./install.sh` à défaut).
    Le vocabulaire des messages n'a pas de « success » (VALID_PRIORITIES =
    info|warning|urgent) : la réussite se notifie en info. Titre tronqué à
    200 (`title[:200]`, pattern alert_checker) — la colonne le refuse, elle
    ne tronque pas.
    """
    state = getattr(job_row, "state", None)
    view = origin_view if isinstance(origin_view, dict) else {}
    remedy = view.get("remedy")
    if not isinstance(remedy, str) or not remedy:
        remedy = None
    verdict = getattr(job_row, "verdict", None)
    reason = verdict.get("reason") if isinstance(verdict, dict) else None
    versions = getattr(job_row, "versions", None)
    version_to = versions.get("to") if isinstance(versions, dict) else None
    mode = getattr(job_row, "mode", None)
    kind = getattr(job_row, "kind", None)
    subject = getattr(job_row, "subject", None) or "?"
    # Le sujet Hub, pas le kind : un retour MANUEL du Hub arrive
    # kind="rollback" + subject="hub" (le lien suit déjà le sujet,
    # cf. _action_for) — les libellés « du Hub » doivent suivre.
    is_hub = (kind == "hub" or subject == "hub")
    action_url, action_label = _action_for(kind, subject)
    motif = f" — motif : {reason}" if reason else ""

    if state == "succeeded":
        verb = "Installation" if mode == "install" else "Mise à jour"
        noun = "L'installation" if mode == "install" else "La mise à jour"
        target = f" (version {version_to})" if version_to else ""
        title = f"{verb} de « {subject} » réussie" if kind != "hub" \
            else f"{verb} du Hub réussie"
        body = (f"{noun} de l'application est terminée{target}." if kind != "hub"
                else f"{noun} du Hub est terminée{target}.")
        priority = PRIORITY_INFO
    elif state == "failed":
        verb = "Installation" if mode == "install" else "Mise à jour"
        if kind == "hub":
            title = f"{verb} du Hub échouée"
        else:
            title = f"{verb} de « {subject} » échouée"
        body = f"Le job a échoué{motif}."
        if remedy:
            body += f" Remède conseillé : {remedy}."
        priority = PRIORITY_URGENT
    elif state == "rollback_failed":
        title = f"Retour arrière en échec pour « {subject} »" if not is_hub \
            else "Retour arrière du Hub en échec"
        body = ("La mise à jour a échoué et le retour arrière n'a pas abouti : "
                f"une intervention manuelle sur l'hôte est nécessaire{motif}.")
        if remedy:
            body += f" Remède conseillé : {remedy}."
        priority = PRIORITY_URGENT
    elif state == "rolled_back":
        title = f"Retour arrière effectué pour « {subject} »" if not is_hub \
            else "Retour arrière du Hub effectué"
        restored = "l'application a été restaurée dans son état précédent" \
            if not is_hub else "le Hub a été restauré dans son état précédent"
        body = f"La mise à jour a échoué{motif} : {restored}."
        priority = PRIORITY_WARNING
    elif state == "cancelled":
        verb = "Installation" if mode == "install" else "Mise à jour"
        title = f"{verb} de « {subject} » annulée" if kind != "hub" \
            else f"{verb} du Hub annulée"
        body = "Le job a été annulé."
        priority = PRIORITY_INFO
    elif state == "blocked_host_step":
        step = remedy or REMEDY_HOST_STEP
        if kind == "hub":
            title = "Le Hub attend une action sur l'hôte"
        else:
            title = f"« {subject} » attend une action sur l'hôte"
        body = (f"Le job de mise à jour est en attente d'une étape à lancer "
                f"à la main sur la station : {step}. Rien n'est modifié tant "
                "que l'étape n'est pas faite — cliquez ensuite sur "
                "Recontrôler dans la vue du job.")
        priority = PRIORITY_WARNING
    else:
        return None

    return {
        "priority": priority,
        "title": title[:200],
        "body": body,
        "action_url": action_url,
        "action_label": action_label,
    }


async def _notify_update_job_status(db: AsyncSession, notification: dict) -> None:
    """Un UserMessage système par admin actif, puis la diffusion SSE —
    pattern github_token_monitor : `db.add` + `await db.flush()` AVANT le
    SSE (l'id du message est persisté quand il part — incident 09/11/2026 :
    sans id le front retombe sur un id inventé et rappelle /read avec).
    Laisse remonter ses erreurs : c'est l'appelant (sync_once) qui organise
    l'impunité du miroir — mais les erreurs SSE sont avalées ici, une
    diffusion temps réel perdue ne justifie pas d'abandonner les messages
    déjà persistés. En cas d'échec d'écriture, les messages à demi-créés
    sont retirés de la session : le commit du passage reste entier.
    """
    result = await db.execute(
        select(User).where(User.is_admin == True, User.is_active == True)  # noqa: E712
    )
    admins = result.scalars().all()
    if not admins:
        logger.warning("⚠️ Notification de job à livrer mais aucun admin actif")
        return
    created: list[tuple[User, UserMessage]] = []
    try:
        for admin in admins:
            msg = UserMessage(
                sender_type="system",
                target_type="user",
                target_user_id=admin.id,
                priority=notification["priority"],
                title=notification["title"],
                body=notification["body"],
                action_url=notification.get("action_url"),
                action_label=notification.get("action_label"),
            )
            db.add(msg)
            created.append((admin, msg))
        await db.flush()
    except Exception:
        for _, msg in created:
            db.expunge(msg)
        raise
    from app.routes.messages import _message_to_brief, _send_user_message_sse

    for admin, msg in created:
        try:
            await _send_user_message_sse(admin.id, _message_to_brief(msg))
        except Exception:
            logger.warning("SSE user_message non envoyé à %s", admin.username,
                           exc_info=True)


async def sync_once(client, db: AsyncSession) -> dict:
    """Un passage du miroir : les vues compactes du moteur upsertées dans
    update_jobs ; rend {"upserted": n, "finished": [id…]} — `finished` les
    jobs dont CE passage constate le verdict (audit `update_job_finished`
    et notification aux admins émis ici, une fois par job).

    Moteur injoignable (EngineUnreachable) ou réponse hors contrat
    (EngineError — états inconnus : lecture hors 200, 502, corps illisible) :
    renonciation AVANT toute écriture — aucune ligne modifiée, rend
    {"unreachable": True}. `log_action` ne commite pas : le commit final
    fait du passage une unité de travail complète (vues + audits +
    notifications).
    """
    try:
        views = await client.list_jobs(compact=True)
    except (EngineUnreachable, EngineError):
        # L'état du moteur est inconnu : on ne modifie rien — un job qui a
        # verdicté pendant l'indisponibilité sera conclu au prochain tour.
        return {"unreachable": True}
    finished: list[str] = []
    upserted = 0
    for view in views:
        values = job_from_view(view)
        job_id = values["id"]
        if not job_id or not values["state"]:
            # Vue hors contrat (id ou state absent : le moteur n'écrit jamais
            # ça) → ignorée EXPLICITEMENT, jamais insérée : `state` est NOT NULL,
            # une ligne à état vide ne serait ni active ni terminale — un
            # mort-vivant du miroir. Journalisé + tour intact (fix mineurs
            # 09/12 : l'INSERT en échec perdait tout le tour).
            logger.warning(
                f"vue moteur hors contrat ignorée (id={job_id or '?'} : "
                f"{'sans id' if not job_id else 'sans state'})")
            continue
        row = await db.get(UpdateJob, job_id)
        if row is None:
            # Première vue d'un job inconnu : soumis hors UI (hubctl direct).
            row = UpdateJob(id=job_id, origin=CLI_ORIGIN)
            db.add(row)
        was_terminal = row.state in TERMINAL_STATES
        prev_state = row.state
        _apply_view(row, values)
        upserted += 1
        if not was_terminal and row.state in TERMINAL_STATES:
            finished.append(job_id)
            reason = (row.verdict or {}).get("reason")
            details = f"{row.kind} {row.state} {reason}" if reason \
                else f"{row.kind} {row.state}"
            await log_action(
                db, None, "update_job_finished",
                target=str(row.subject)[:100], details=details)
        # Notification aux admins (livraison 4, tâche 2) : verdict terminal
        # OU entrée dans blocked_host_step, UNE fois par job (drapeau
        # `notified`, posé AVANT la tentative — jamais de double envoi même
        # si la diffusion échoue ensuite). Les exceptions sont attrapées :
        # la notification ne casse jamais le miroir.
        if not row.notified and _notifying_transition(prev_state, row.state):
            notification = verdict_notification(row, view)
            if notification is not None:
                row.notified = True
                try:
                    await _notify_update_job_status(db, notification)
                except Exception as e:  # noqa: BLE001 — impunité du miroir
                    logger.warning(
                        f"⚠️ Notification du job {job_id} non envoyée : {e}")
    await db.commit()
    return {"upserted": upserted, "finished": finished}


def poll_delay(has_active: bool, settings) -> float:
    """La cadence du miroir : `update_engine_poll_active_s` si un job
    miroiré est non terminal (suivi rapproché d'une bascule), sinon
    `update_engine_poll_idle_s` (simple découverte d'un job CLI)."""
    return (settings.update_engine_poll_active_s if has_active
            else settings.update_engine_poll_idle_s)


class EngineStateUnknown(Exception):
    """L'état du moteur est inconnu (injoignable, jeton absent, réponse hors
    contrat) : le demandeur d'un garde-fou fail-CLOSED doit REFUSER — jamais
    deviner ni continuer sur une supposition."""


async def engine_has_active_job(subject: str) -> dict | None:
    """Un job actif du moteur touche-t-il ce sujet ? (livraison 3, tâche 11.)

    Lecture DIRECTE du moteur (`list_jobs(active=True)`) — pas le miroir,
    qui peut être en retard d'un poll : la décision d'un atelier vaut l'état
    FRAIS du démon. Rend le PREMIER job actif bloquant (``kind == "hub"`` ou
    ``subject == subject``), ``None`` sinon — vérité inchangée au sens
    booléen pour les appelants existants, mais le job rendu permet de NOMMER
    la cause (un job Hub touche tout le parc, pas seulement le sujet).

    Moteur hors contrat (``EngineUnreachable`` OU ``EngineError`` : démon
    arrêté, jeton absent, timeout, réponse illisible) → ``EngineStateUnknown``
    : fail-CLOSED, décision du mainteneur du 09/12 — l'opération d'atelier
    est REFUSÉE plutôt que démarrée sur un parc dont l'état de mise à jour
    est inconnu. L'inverse (un job refusé parce qu'un atelier est actif)
    reste garanti par le moteur lui-même.
    """
    try:
        jobs = await get_engine().list_jobs(active=True)
    except (EngineUnreachable, EngineError) as e:
        raise EngineStateUnknown(str(e)) from e
    for job in jobs:
        if not isinstance(job, dict):
            continue
        if job.get("kind") == "hub" or job.get("subject") == subject:
            return job
    return None


async def _has_active_job(db: AsyncSession) -> bool:
    """Une ligne du miroir est-elle non terminal ? (EXISTS sur l'index
    `state` — la lecture ne charge qu'un identifiant.)"""
    result = await db.execute(
        select(UpdateJob.id)
        .where(UpdateJob.state.in_(ACTIVE_STATES))
        .limit(1))
    return result.first() is not None


async def mirror_loop() -> None:
    """La boucle du miroir — démarre via le lifespan
    (`start_update_jobs_mirror`), arrêtée à l'extinction.

    Chaque tour : un `sync_once` dans une session neuve (fabrique résolue à
    l'exécution — patchée en test, même motif que periodic_m2m_heal_tick),
    puis le somme décidé par l'état du miroir APRÈS le passage (une bascule
    qui vient de verdicter repasse en cadence distendue dès ce tour). Moteur
    injoignable : `sync_once` le rend, le tour ne fait rien et la boucle
    continue ; erreur imprévue : un tour perdu, jamais la boucle."""
    from app.database import async_session_maker

    logger.info("🔁 Miroir des jobs de mise à jour démarré")
    while True:
        try:
            settings = get_settings()
            async with async_session_maker() as db:
                await sync_once(get_engine(), db)
                delay = poll_delay(await _has_active_job(db), settings)
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            logger.info("🛑 Miroir des jobs de mise à jour arrêté")
            break
        except Exception as e:  # noqa: BLE001 — une boucle de fond ne meurt pas d'un tour
            logger.warning(f"⚠️ Erreur miroir des jobs de mise à jour : {e}")
            await asyncio.sleep(poll_delay(False, get_settings()))


def start_update_jobs_mirror() -> Optional[asyncio.Task]:
    """Démarre la boucle du miroir et rend sa tâche, que le lifespan garde
    pour l'annuler à l'extinction ; une tâche vivante n'est jamais doublée.
    Hors boucle d'événements, rien n'est créé (pattern start_m2m_heal_task)."""
    global _task
    if _task is None or _task.done():
        try:
            loop = asyncio.get_running_loop()
            _task = loop.create_task(mirror_loop())
        except RuntimeError:
            pass
    return _task


def stop_update_jobs_mirror():
    """Annule la tâche du miroir. Sa référence est conservée : l'annulation
    ne termine la tâche qu'au tour de boucle suivant."""
    if _task is not None and not _task.done():
        _task.cancel()
