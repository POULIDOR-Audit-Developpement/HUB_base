#!/usr/bin/env node
// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

/**
 * Test autonome (Node >= 18, aucune dépendance) du modèle front du système
 * de mise à jour (modules/updates-model.js, livraison 3, tâche 12).
 *
 * Couvert : stepLabel (les 14 étapes du moteur + fallback brut), jobBadge
 * (les 12 états → libellé + classe badge, fallback), planRows (lecture du
 * plan d'app : versions, .env ajouté/retiré/à compléter, socle,
 * avertissements, étapes hôte), pollShouldRun (pause onglet caché, plafond
 * 2 h), mapJobView (vue UpdateJobView → modèle front).
 *
 * Usage : node frontend/tests/updates.mjs
 */
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';

// --- Chargement du module frontend (script à globales, pas un module ESM) ---
const modulePath = join(
    dirname(fileURLToPath(import.meta.url)),
    '..', 'public', 'js', 'modules', 'updates-model.js'
);

(0, eval)(
    readFileSync(modulePath, 'utf8')
    // Les `let`/`const` d'un eval indirect restent confinés à son scope
    // lexical : on expose les fonctions testables via un shim évalué dans
    // le même scope.
    + `
;globalThis.__updatesModelTest = { stepLabel, jobBadge, planRows,
    pollShouldRun, mapJobView, STEP_LABELS, POLL_MAX_WAIT_MS };`
);
const t = globalThis.__updatesModelTest;
for (const [name, fn] of Object.entries(t)) {
    if (name === 'STEP_LABELS' || name === 'POLL_MAX_WAIT_MS') continue;
    assert.equal(typeof fn, 'function', name + ' doit être une fonction après chargement du module');
}

// ===== stepLabel : les 14 étapes du moteur =====

const STEP_EXPECTED = {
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
assert.equal(Object.keys(t.STEP_LABELS).length, 14, 'STEP_LABELS doit couvrir exactement les 14 étapes du moteur');
for (const [step, label] of Object.entries(STEP_EXPECTED)) {
    assert.equal(t.stepLabel(step), label, 'stepLabel(' + step + ')');
}
// Fallbacks : étape inconnue rendue brute, étape absente → chaîne vide.
assert.equal(t.stepLabel('etape_etrange'), 'etape_etrange');
assert.equal(t.stepLabel(null), '');
assert.equal(t.stepLabel(undefined), '');

// ===== jobBadge : les 12 états → {label, cls} =====

const BADGE_EXPECTED = {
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
assert.equal(Object.keys(BADGE_EXPECTED).length, 12, 'les 12 états du moteur doivent avoir un badge');
for (const [state, expected] of Object.entries(BADGE_EXPECTED)) {
    const badge = t.jobBadge(state);
    assert.equal(badge.label, expected.label, 'jobBadge(' + state + ').label');
    assert.equal(badge.cls, expected.cls, 'jobBadge(' + state + ').cls');
}
// Fallback : état inconnu rendu brut, jamais un crash.
const unknown = t.jobBadge('etat_etrange');
assert.equal(unknown.label, 'etat_etrange');
assert.ok(typeof unknown.cls === 'string' && unknown.cls.length > 0);

// ===== planRows : lecture du plan d'app =====

const fullPlan = {
    from_version: '1.0.0',
    to_version: '1.1.0',
    env: {
        added: ['APP_NEW_KEY'],
        removed: ['OLD_KEY'],
        missing_required: ['API_SECRET_NAME'],
    },
    socle: { pin: '3.9.0', resolved: '3.9.1' },
    warnings: ['Le cache Docker sera conservé'],
    host_steps: ['sudo ./install.sh'],
};
const rows = t.planRows(fullPlan);
const find = (label) => rows.filter(r => r.label === label).map(r => r.value);
assert.ok(find('Version actuelle').includes('1.0.0'), 'from_version');
assert.ok(find('Version cible').includes('1.1.0'), 'to_version');
assert.deepEqual(find('.env ajouté'), ['APP_NEW_KEY']);
assert.deepEqual(find('.env retiré'), ['OLD_KEY']);
assert.deepEqual(find('.env à compléter'), ['API_SECRET_NAME']);
assert.ok(find('Socle (pin)').includes('3.9.0'));
assert.ok(find('Socle (résolu)').includes('3.9.1'));
assert.deepEqual(find('Avertissement'), ['Le cache Docker sera conservé']);
assert.deepEqual(find('Étape hôte'), ['sudo ./install.sh']);
// Plans dégénérés : rien ne casse, rien n'est inventé.
assert.deepEqual(t.planRows(null), []);
assert.deepEqual(t.planRows(undefined), []);
assert.deepEqual(t.planRows({}), []);
assert.deepEqual(t.planRows({ env: {}, socle: {} }), []);
// Socle réduit à une chaîne (pin seul) → une ligne « Socle ».
const rowsStr = t.planRows({ socle: '3.9.0' });
assert.equal(rowsStr.length, 1);
assert.equal(rowsStr[0].label, 'Socle');
assert.equal(rowsStr[0].value, '3.9.0');

// ===== pollShouldRun : pause onglet caché, plafond 2 h =====

assert.equal(t.POLL_MAX_WAIT_MS, 2 * 60 * 60 * 1000, 'plafond = 2 h');
assert.equal(t.pollShouldRun('visible', 0), true);
assert.equal(t.pollShouldRun('visible', 2 * 60 * 60 * 1000), true);
assert.equal(t.pollShouldRun('visible', 2 * 60 * 60 * 1000 + 1), false, 'plafond dépassé');
assert.equal(t.pollShouldRun('hidden', 0), false, 'onglet caché');
assert.equal(t.pollShouldRun('hidden', 2 * 60 * 60 * 1000 + 5), false);
assert.equal(t.pollShouldRun(undefined, 0), false, 'visibility inconnue → pas de poll');

// ===== mapJobView : vue UpdateJobView → modèle front =====

const baseView = {
    id: '20261209-090000-app-exemple-app-ab12', kind: 'app',
    subject: 'exemple-app', state: 'running', step: 'switch',
    plan: null, verdict: null, mode: 'update', origin: 'ui',
    triggered_by: 'admin', switch_started: false,
    created_at: '2026-12-09T09:00:00', updated_at: '2026-12-09T09:05:00',
    finished_at: null, remedy: null, terminal: false,
};
const running = t.mapJobView(baseView);
assert.equal(running.id, baseView.id);
assert.equal(running.state, 'running');
assert.equal(running.step, 'switch');
assert.equal(running.terminal, false);
assert.equal(running.isAwaitingApproval, false);
assert.equal(running.isActive, true);
assert.equal(running.isSuccess, false);
assert.equal(running.isFailure, false);
assert.equal(running.stateLabel, 'En cours');
assert.equal(running.stateClass, 'bg-primary');
assert.equal(running.remedy, null);

const awaiting = t.mapJobView({ ...baseView, state: 'awaiting_approval', step: 'prechecks' });
assert.equal(awaiting.isAwaitingApproval, true);
assert.equal(awaiting.isActive, true);
assert.equal(awaiting.stateLabel, 'À approuver');

const blocked = t.mapJobView({
    ...baseView, state: 'blocked_host_step', terminal: false,
    remedy: 'sudo ./install.sh',
});
assert.equal(blocked.remedy, 'sudo ./install.sh');
assert.equal(blocked.isActive, true);

const ok = t.mapJobView({ ...baseView, state: 'succeeded', terminal: true, finished_at: '2026-12-09T09:10:00' });
assert.equal(ok.terminal, true);
assert.equal(ok.isActive, false);
assert.equal(ok.isSuccess, true);
assert.equal(ok.isFailure, false);

const ko = t.mapJobView({ ...baseView, state: 'rollback_failed', terminal: true, remedy: 'voir logs' });
assert.equal(ko.isFailure, true);
assert.equal(ko.isSuccess, false);
assert.equal(ko.remedy, 'voir logs');

// Vue absente / dégénérée : objet vide plutôt qu'un crash.
assert.deepEqual(t.mapJobView(null), {});
assert.deepEqual(t.mapJobView(undefined), {});

console.log('updates.mjs : tout est vert (stepLabel, jobBadge, planRows, pollShouldRun, mapJobView)');
