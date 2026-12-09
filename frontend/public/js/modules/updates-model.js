// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

/**
 * Hub Application — modèle front du système de mise à jour (livraison 3,
 * tâche 12 ; centre de mises à jour livraison 4, tâche 6).
 *
 * Fonctions PURES, testées par frontend/tests/updates.mjs (socle) et
 * frontend/tests/updates-center.mjs (centre) : la vue `UpdateJobView` du
 * Hub est traduite ici (états, étapes, plan, politique de polling) — les
 * modules (admin-app-deploy, apps-health, admin-app-detail,
 * updates-center) ne déduisent plus rien eux-mêmes.
 *
 * Vocabulaire du moteur : 12 états (5 terminaux : succeeded, failed,
 * rolled_back, rollback_failed, cancelled — 7 actifs : queued, preparing,
 * awaiting_approval, blocked_host_step, running, rolling_back,
 * interrupted) et 14 étapes. Règle front : plan puis confirmation (pas
 * d'auto-approbation), polling 2 s suspendu quand l'onglet est caché,
 * plafond de suivi 2 h.
 */

// ===== Étapes du moteur (14) =====

const STEP_LABELS = {
    identity: 'Identité',
    prechecks: 'Contrôles',
    fetch: 'Récupération',
    workspace: 'Espace de travail',
    socle: 'Socle',
    env: 'Configuration',
    build: 'Construction',
    images: 'Images',
    host_steps: 'Étapes hôte',
    restore_point: 'Point de restauration',
    switch: 'Bascule',
    rollback: 'Retour arrière',
    install_undo: 'Annulation',
    install_finalize: 'Finalisation',
};

/** Libellé français d'une étape du moteur ; étape absente → '', inconnue → brute. */
function stepLabel(step) {
    if (step === null || step === undefined || step === '') return '';
    return STEP_LABELS[step] || String(step);
}

// ===== États du moteur (12) → badge =====

const JOB_BADGES = {
    queued: { label: 'En file', cls: 'bg-secondary' },
    preparing: { label: 'Préparation', cls: 'bg-info' },
    awaiting_approval: { label: 'À approuver', cls: 'bg-warning text-dark' },
    blocked_host_step: { label: 'Étape hôte requise', cls: 'bg-warning text-dark' },
    running: { label: 'En cours', cls: 'bg-primary' },
    rolling_back: { label: 'Retour arrière en cours', cls: 'bg-warning text-dark' },
    interrupted: { label: 'Interrompu', cls: 'bg-warning text-dark' },
    succeeded: { label: 'Réussie', cls: 'bg-success' },
    failed: { label: 'Échec', cls: 'bg-danger' },
    rolled_back: { label: 'Retour arrière effectué', cls: 'bg-danger' },
    rollback_failed: { label: 'Retour arrière en échec', cls: 'bg-danger' },
    cancelled: { label: 'Annulée', cls: 'bg-secondary' },
};

/** Badge HUBCSS d'un état : {label, cls} ; état inconnu → rendu brut. */
function jobBadge(state) {
    const known = JOB_BADGES[state];
    if (known) return { label: known.label, cls: known.cls };
    return { label: String(state == null ? '?' : state), cls: 'bg-secondary' };
}

// ===== Plan d'app → lignes affichables =====

/**
 * Lit le plan d'app du moteur et rend des lignes {label, value} pour la
 * modale de confirmation : version de → à, clés .env ajoutées / retirées /
 * à compléter (missing_required : un champ de saisie sera rendu pour
 * chacune), socle (pin, résolu), avertissements, étapes hôte. Ne déduit
 * rien : une clé absente ne produit pas de ligne.
 */
function planRows(plan) {
    if (!plan || typeof plan !== 'object') return [];
    const rows = [];
    if (plan.from_version) rows.push({ label: 'Version actuelle', value: String(plan.from_version) });
    if (plan.to_version) rows.push({ label: 'Version cible', value: String(plan.to_version) });
    const env = (plan.env && typeof plan.env === 'object') ? plan.env : {};
    (Array.isArray(env.added) ? env.added : []).forEach(function (k) {
        rows.push({ label: '.env ajouté', value: String(k) });
    });
    (Array.isArray(env.removed) ? env.removed : []).forEach(function (k) {
        rows.push({ label: '.env retiré', value: String(k) });
    });
    (Array.isArray(env.missing_required) ? env.missing_required : []).forEach(function (k) {
        rows.push({ label: '.env à compléter', value: String(k) });
    });
    const socle = plan.socle;
    if (typeof socle === 'string' && socle) {
        rows.push({ label: 'Socle', value: socle });
    } else if (socle && typeof socle === 'object') {
        if (socle.pin) rows.push({ label: 'Socle (pin)', value: String(socle.pin) });
        if (socle.resolved) rows.push({ label: 'Socle (résolu)', value: String(socle.resolved) });
    }
    (Array.isArray(plan.warnings) ? plan.warnings : []).forEach(function (w) {
        if (w !== null && w !== undefined && w !== '') {
            rows.push({ label: 'Avertissement', value: String(w) });
        }
    });
    (Array.isArray(plan.host_steps) ? plan.host_steps : []).forEach(function (s) {
        if (s === null || s === undefined) return;
        rows.push({ label: 'Étape hôte', value: (typeof s === 'string') ? s : JSON.stringify(s) });
    });
    return rows;
}

// ===== Politique de polling =====

// Plafond de suivi : 2 h (jobs longs : builds socle, étapes hôte manuelles).
const POLL_MAX_WAIT_MS = 2 * 60 * 60 * 1000;

/**
 * Le tick de polling doit-il interroger le Hub ? Pur.
 * - Onglet caché → faux (le suivi est suspendu, pas arrêté) ;
 * - suivi plus vieux que le plafond (2 h) → faux (abandon, toast) ;
 * - sinon vrai. Toute visibilité inconnue → faux (par défaut prudent).
 */
function pollShouldRun(visibility, elapsedMs) {
    if (visibility !== 'visible') return false;
    if (typeof elapsedMs !== 'number') return false;
    return elapsedMs <= POLL_MAX_WAIT_MS;
}

// ===== Vue UpdateJobView → modèle front =====

const TERMINAL_STATES = ['succeeded', 'failed', 'rolled_back', 'rollback_failed', 'cancelled'];

/**
 * Traduit une vue UpdateJobView du Hub en modèle front : identité, état,
 * badge pré-calqué (stateLabel/stateClass), draperies booléennes
 * (isAwaitingApproval, isActive, isSuccess, isFailure), remedy tel quel.
 * Vue absente ou non objet → {} (les appelants testent avant d'afficher).
 */
function mapJobView(view) {
    if (!view || typeof view !== 'object') return {};
    const state = String(view.state || '');
    const badge = jobBadge(state);
    const terminal = view.terminal === true || TERMINAL_STATES.indexOf(state) >= 0;
    return {
        id: view.id,
        kind: view.kind,
        subject: view.subject,
        state: state,
        step: view.step || null,
        plan: (view.plan && typeof view.plan === 'object') ? view.plan : null,
        verdict: (view.verdict && typeof view.verdict === 'object') ? view.verdict : null,
        timings: (view.timings && typeof view.timings === 'object' && !Array.isArray(view.timings))
            ? view.timings : null,
        remedy: (typeof view.remedy === 'string' && view.remedy) ? view.remedy : null,
        mode: view.mode || null,
        origin: view.origin || null,
        triggered_by: view.triggered_by || null,
        created_at: view.created_at || null,
        updated_at: view.updated_at || null,
        finished_at: view.finished_at || null,
        terminal: terminal,
        isAwaitingApproval: state === 'awaiting_approval',
        isActive: !terminal,
        isSuccess: state === 'succeeded',
        isFailure: state === 'failed' || state === 'rolled_back' || state === 'rollback_failed',
        stateLabel: badge.label,
        stateClass: badge.cls,
    };
}

// ===== Centre de mises à jour (livraison 4, tâche 6) =====

/**
 * Indice « retour manuel » d'un sujet (GET /api/admin/updates/apps/{slug},
 * lu du MIROIR par le backend) → modèle front. Vue absente/malformée →
 * {canRollback:false, rollbackTarget:null} : l'UI n'invente jamais un
 * retour possible.
 */
function mapRollbackStatus(view) {
    if (!view || typeof view !== 'object') {
        return { canRollback: false, rollbackTarget: null };
    }
    return {
        canRollback: view.can_rollback === true,
        rollbackTarget: (typeof view.rollback_target === 'string' && view.rollback_target)
            ? view.rollback_target : null,
    };
}

/**
 * Le texte de confirmation du retour manuel — VERBATIM de la spec §13
 * (décisions du mainteneur 06/12) : « la base et la configuration
 * reviennent à l'état d'avant la mise à jour X ; ce qui a été écrit depuis
 * est perdu ; indisponibilité ~1-2 min ». X = la version courante du
 * composant (la cible de la mise à jour annulée, affichée par le centre) ;
 * absente → « inconnue » (le squelette du texte reste exact, jamais
 * « undefined »). Épinglé caractère par caractère par
 * frontend/tests/updates-center.mjs.
 */
function rollbackConfirmText(version) {
    const x = (version === null || version === undefined || String(version).trim() === '')
        ? 'inconnue' : String(version);
    return "la base et la configuration reviennent à l'état d'avant la mise à jour "
        + x + ' ; ce qui a été écrit depuis est perdu ; indisponibilité ~1-2 min';
}

/** Libellé français d'un job selon son kind et son mode. */
function jobKindLabel(kind, mode) {
    if (kind === 'hub') return 'Mise à jour du Hub';
    if (kind === 'rollback') return 'Retour arrière';
    if (kind === 'app' && mode === 'install') return 'Installation';
    return 'Mise à jour';
}

/**
 * Badge/état d'une ligne de la liste des apps du centre — priorité :
 * job actif du sujet (ce qui tourne est la vérité du moment), puis
 * drapeaux de fiche (atelier, non gérée, distante — la soumission serait
 * refusée), puis check GitHub (à mettre à jour / à jour), puis état
 * inconnu (sobre, jamais un badge inventé).
 */
function appRowState(app, activeJob, check) {
    if (activeJob && !activeJob.terminal) {
        if (activeJob.state === 'blocked_host_step') {
            return { key: 'host', label: 'Étape hôte requise', cls: 'bg-warning text-dark' };
        }
        return { key: 'running', label: 'En cours', cls: 'bg-primary' };
    }
    if (app && app.is_workshop) return { key: 'workshop', label: 'En atelier', cls: 'bg-info' };
    if (app && app.is_unmanaged) return { key: 'unmanaged', label: 'Non gérée', cls: 'bg-secondary' };
    if (app && app.is_remote) return { key: 'remote', label: 'Distante', cls: 'bg-secondary' };
    if (check && typeof check === 'object') {
        if (check.update_available === true) {
            return { key: 'update', label: 'À mettre à jour', cls: 'bg-warning text-dark' };
        }
        if (check.update_available === false) {
            return { key: 'ok', label: 'À jour', cls: 'bg-success' };
        }
    }
    return { key: 'unknown', label: 'État inconnu', cls: 'bg-secondary' };
}

/**
 * Les lignes de la liste des apps du centre — PURE, testée par
 * frontend/tests/updates-center.mjs. Fusion de trois sources, sans rien
 * déduire : la fiche (getAllApps — version, drapeaux, éligibilité), le
 * miroir (jobs — job actif du sujet, verdict du dernier réussi pour la
 * version courante), le check GitHub (update-check — cible). Les apps non
 * actives ou non approuvées sont exclues (mêmes critères que le cockpit).
 *
 * rollback : {slug → {can_rollback, rollback_target}} brut de
 * GET /api/admin/updates/apps/{slug}. Rend [{slug, name, currentVersion,
 * targetVersion, state:{key,label,cls}, updatable, canRollback,
 * rollbackTarget}], trié par nom.
 */
function appUpdateRows(apps, jobs, checks, rollback) {
    const list = Array.isArray(apps) ? apps : [];
    const jobList = Array.isArray(jobs) ? jobs : [];
    const checkMap = (checks && typeof checks === 'object') ? checks : {};
    const rollbackMap = (rollback && typeof rollback === 'object') ? rollback : {};
    const rows = [];
    list.forEach(function (app) {
        if (!app || !app.slug) return;
        if (app.is_active === false) return;
        if (app.approval_status === 'pending' || app.approval_status === 'rejected') return;
        const mine = jobList.filter(function (j) { return j && j.subject === app.slug; });
        const activeJob = mine.find(function (j) { return !j.terminal; }) || null;
        // La liste miroir est triée du PLUS RÉCENT au plus ancien
        // (ORDER BY created_at DESC, id DESC — routes/updates.py) : le
        // job réussi qui fait foi pour la version courante est donc le
        // PREMIER de la fenêtre, jamais le dernier (le plus ancien —
        // périmé dès la 2ᵉ mise à jour réussie du sujet).
        const succeeded = mine.filter(function (j) {
            return j && j.terminal && j.state === 'succeeded';
        });
        const lastSucceeded = succeeded.length ? succeeded[0] : null;
        const verdict = (lastSucceeded && lastSucceeded.verdict
            && typeof lastSucceeded.verdict === 'object') ? lastSucceeded.verdict : null;
        const currentVersion = (verdict && verdict.to_version)
            || (typeof app.version === 'string' && app.version) || null;
        const plan = (activeJob && activeJob.plan && typeof activeJob.plan === 'object')
            ? activeJob.plan : null;
        const check = checkMap[app.slug];
        const targetVersion = (plan && plan.to_version)
            || (check && check.update_available === true && check.latest_version)
            || null;
        const rb = mapRollbackStatus(rollbackMap[app.slug]);
        const manageable = !app.is_workshop && !app.is_unmanaged && !app.is_remote;
        rows.push({
            slug: app.slug,
            name: app.name || app.slug,
            currentVersion: currentVersion,
            targetVersion: targetVersion,
            state: appRowState(app, activeJob, check),
            // Bouton « Mettre à jour » : toute fiche gérable sans job actif
            // (le moteur fait foi — already_up_to_date est un verdict,
            // pas un refus) ; un job en file interdit la double soumission.
            updatable: manageable && !activeJob,
            canRollback: rb.canRollback,
            rollbackTarget: rb.rollbackTarget,
        });
    });
    rows.sort(function (a, b) {
        return String(a.name).localeCompare(String(b.name), 'fr');
    });
    return rows;
}

/**
 * L'historique du centre : les jobs TERMINAUX du miroir (l'ordre reçu est
 * conservé — le plus récent d'abord côté backend). Chaque ligne porte le
 * badge pré-calqué, le libellé kind/mode, les versions from→to (verdict
 * puis champ versions) et la durée (finished − created, en secondes ;
 * null si les horodatages manquent ou ne se parsent pas).
 */
function historyRows(jobs) {
    const jobList = Array.isArray(jobs) ? jobs : [];
    const rows = [];
    jobList.forEach(function (job) {
        if (!job || !job.id || job.terminal !== true) return;
        const badge = jobBadge(job.state);
        const verdict = (job.verdict && typeof job.verdict === 'object') ? job.verdict : {};
        const versions = (job.versions && typeof job.versions === 'object') ? job.versions : {};
        const from = verdict.from_version || versions.from || null;
        const to = verdict.to_version || versions.to || null;
        let durationSec = null;
        const created = job.created_at ? new Date(job.created_at).getTime() : NaN;
        const finished = job.finished_at ? new Date(job.finished_at).getTime() : NaN;
        if (Number.isFinite(created) && Number.isFinite(finished) && finished >= created) {
            durationSec = Math.round((finished - created) / 1000);
        }
        rows.push({
            id: job.id,
            kind: job.kind,
            mode: job.mode || null,
            kindLabel: jobKindLabel(job.kind, job.mode),
            subject: job.subject || '',
            stateLabel: badge.label,
            stateClass: badge.cls,
            state: job.state || '',
            fromVersion: (typeof from === 'string' && from) ? from : null,
            toVersion: (typeof to === 'string' && to) ? to : null,
            durationSec: durationSec,
            finishedAt: job.finished_at || null,
        });
    });
    return rows;
}

// ===== Durées par étape (spec §15) =====

/**
 * Les durées par étape d'un job — PURE, testée par
 * frontend/tests/updates-center.mjs. `timings` est le JSON du moteur
 * stocké par le miroir (colonne timings), rendu tel quel par
 * UpdateJobView : {étape → durée} — durée en secondes (nombre) ou
 * timestamps {started, finished} ISO dont la durée est déduite. Une
 * étape illisible (valeur absente, négative, non déducible) est
 * ÉCARTÉE — dégradation sobre, jamais un « NaN s » ; dict absent/vide →
 * [] (le bandeau de suivi n'affiche rien). L'ordre des clés (l'ordre
 * d'exécution côté moteur) est conservé.
 */
function stepTimings(timings) {
    if (!timings || typeof timings !== 'object' || Array.isArray(timings)) return [];
    const rows = [];
    Object.keys(timings).forEach(function (step) {
        const value = timings[step];
        let sec = null;
        if (typeof value === 'number' && Number.isFinite(value) && value >= 0) {
            sec = value;
        } else if (value && typeof value === 'object') {
            const started = (typeof value.started === 'string')
                ? Date.parse(value.started) : NaN;
            const finished = (typeof value.finished === 'string')
                ? Date.parse(value.finished) : NaN;
            if (Number.isFinite(started) && Number.isFinite(finished)
                    && finished >= started) {
                sec = Math.round((finished - started) / 1000);
            }
        }
        if (sec === null) return;
        rows.push({ key: String(step), label: stepLabel(step), sec: sec });
    });
    return rows;
}

/**
 * Le verdict d'un job TERMINAL → message du panneau de suivi ({title,
 * body, tone}) — l'affichage LOCAL du centre. Les notifications admins
 * (UserMessage + SSE) sont celles du backend (tâche 2) : ce mapping ne
 * les duplique pas, il verbalise le verdict déjà affiché à l'écran.
 * État actif (ni terminal ni blocked_host_step) ou vue absente → null
 * (rien à dire).
 */
function jobVerdictMessage(job) {
    if (!job || typeof job !== 'object') return null;
    const state = String(job.state || '');
    // Terminal par drapeau (vue miroir) OU par état (tolérant aux vues
    // compactes) — un état actif n'a pas de verdict à afficher.
    if (job.terminal !== true && TERMINAL_STATES.indexOf(state) < 0
            && state !== 'blocked_host_step') return null;
    const subject = (typeof job.subject === 'string' && job.subject) ? job.subject : '';
    const isHub = job.kind === 'hub';
    const who = isHub ? 'Le Hub' : subject;
    const verdict = (job.verdict && typeof job.verdict === 'object') ? job.verdict : {};
    const remedy = (typeof job.remedy === 'string' && job.remedy) ? job.remedy : null;
    switch (state) {
        case 'succeeded': {
            const to = (typeof verdict.to_version === 'string' && verdict.to_version)
                ? verdict.to_version : null;
            const body = isHub
                ? ('Mise à jour du Hub terminée' + (to ? ' — version ' + to + '.' : '.'))
                : (who + ' est à jour' + (to ? ' (version ' + to + ').' : '.'));
            return { title: 'Mise à jour', body: body, tone: 'success' };
        }
        case 'failed':
            return {
                title: 'Mise à jour',
                body: who + ' : mise à jour en échec' + (remedy ? ' — ' + remedy : '') + '.',
                tone: 'danger',
            };
        case 'rolled_back': {
            const from = (typeof verdict.from_version === 'string' && verdict.from_version)
                ? verdict.from_version : null;
            return {
                title: 'Mise à jour',
                body: who + ' : échec, retour arrière effectué — '
                    + (from ? 'restauré en version ' + from + '.' : 'état antérieur restauré.'),
                tone: 'danger',
            };
        }
        case 'rollback_failed':
            return {
                title: 'Mise à jour',
                body: who + ' : échec du retour arrière — le point de restauration est '
                    + 'conservé, suivez la procédure manuelle'
                    + (remedy ? ' : ' + remedy : '') + '.',
                tone: 'danger',
            };
        case 'cancelled':
            return {
                title: 'Mise à jour',
                body: who + ' : job annulé — rien n\'a été modifié.',
                tone: 'info',
            };
        case 'blocked_host_step':
            return {
                title: 'Mise à jour',
                body: who + ' : étape hôte à faire sur la machine'
                    + (remedy ? ' — ' + remedy : '') + ', puis recontrôlez.',
                tone: 'warning',
            };
        default:
            return null;
    }
}
