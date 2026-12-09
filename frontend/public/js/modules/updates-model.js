// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

/**
 * Hub Application — modèle front du système de mise à jour (livraison 3,
 * tâche 12).
 *
 * Fonctions PURES, testées par frontend/tests/updates.mjs : la vue
 * `UpdateJobView` du Hub est traduite ici (états, étapes, plan, politique
 * de polling) — les modules (admin-app-deploy, apps-health,
 * admin-app-detail) ne déduisent plus rien eux-mêmes.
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
