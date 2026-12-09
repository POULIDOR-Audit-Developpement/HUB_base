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
  (cf. `_apply_view`), pour survivre à un ordre de vues incohérent.
- `sync_once` : un passage — upsert de chaque vue ; première vue d'un job
  inconnu → ligne `origin="cli"` (soumis hors UI : hubctl direct), la ligne
  d'un job soumis via le proxy (`origin="ui"`, tâche 7) garde son origine ;
  chaque passage en état terminal est audité (`update_job_finished`) UNE
  fois par job — à la transition, jamais re-émis au poll suivant. Moteur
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
from app.models import ACTIVE_STATES, TERMINAL_STATES, UpdateJob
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

    `mode` est le `request.mode` du job (update|install) ; `plan`, `verdict`,
    `versions`, `timings` sont repris tels quels (JSON du moteur). Vue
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


async def sync_once(client, db: AsyncSession) -> dict:
    """Un passage du miroir : les vues compactes du moteur upsertées dans
    update_jobs ; rend {"upserted": n, "finished": [id…]} — `finished` les
    jobs dont CE passage constate le verdict (audit `update_job_finished`
    émis ici, une fois).

    Moteur injoignable (EngineUnreachable) ou réponse hors contrat
    (EngineError — états inconnus : lecture hors 200, 502, corps illisible) :
    renonciation AVANT toute écriture — aucune ligne modifiée, rend
    {"unreachable": True}. `log_action` ne commite pas : le commit final
    fait du passage une unité de travail complète (vues + audits).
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
