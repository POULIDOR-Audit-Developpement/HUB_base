#!/usr/bin/env node
// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

/**
 * Test autonome (Node >= 18, aucune dépendance) du dispatch SSE du dashboard
 * vanilla (sse.js) — purge des handlers morts (tâche 12).
 *
 * Couvert :
 *  1. Les 6 types supprimés côté backend (audit_updated, stats_updated,
 *     users_updated, active_users_changed, docker_status_changed,
 *     backup_clusters_updated) sont ignorés silencieusement : zéro fetch,
 *     zéro appel aux helpers qu'ils déclenchaient, aucune exception.
 *  2. apps_updated conserve toast + badge + reload débouncé des vignettes,
 *     mais ne déclenche JAMAIS refreshTokenAfterAppChange.
 *  3. force_logout ciblé sur un autre user : aucun logout (pas de fuite).
 *  4. force_logout ciblé sur soi : logout appelé une fois.
 *  5. apps_updated sur la vue apps-admin : loadAdminData (branche admin),
 *     pas loadApps.
 *
 * Usage : node frontend/tests/test_sse_handlers.mjs
 */
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';

// --- Chargement du module frontend (script à globales, pas un module ESM) ---
const modulePath = join(
    dirname(fileURLToPath(import.meta.url)),
    '..', 'public', 'js', 'modules', 'sse.js'
);

const ME = 'user-moi';

// --- Compteurs ---
// Effets conservés (apps_updated, force_logout)
const kept = { refreshToken: 0, forceLogout: 0, loadApps: 0, loadAdminData: 0, loadPendingAppsCount: 0, toast: 0 };
// Helpers appelés UNIQUEMENT par les handlers supprimés (détection du rouge)
const dead = {
    updateAppCardStatus: 0, updateAppDockerStatusInTable: 0,
    loadUsersPageData: 0, loadProfilesTab: 0,
    updateStatsDisplay: 0, loadAuditPageData: 0,
    updateErrorNotificationBadge: 0, loadAuditPageErrors: 0,
    loadBackupClusters: 0,
};
let fetchCalls = 0;
let exceptions = [];

// --- Stubs (les globales vivent normalement dans app-state.js et les modules UI) ---
globalThis.currentUser = { id: ME, is_admin: true };
globalThis.currentPage = 'dashboard';
globalThis.api = { token: 'test-token', _refreshPromise: null };
globalThis.SSE_DEBOUNCE_DELAY = 5; // ms — debounce court pour le test
// État SSE normalement déclaré `let` dans app-state.js — indispensables pour
// que les branches débouncées s'exécutent (sinon ReferenceError au premier if)
for (const name of ['_sseAppsUpdateTimer', '_ssePermissionsUpdateTimer', '_sseErrorBadgeTimer',
    '_sseErrorsListTimer', '_sseActiveUsersTimer', '_sseInitializing', 'sseWasConnected']) {
    globalThis[name] = null;
}
globalThis.document = { querySelector: () => null, getElementById: () => null };
globalThis.localStorage = { getItem: () => null, setItem: () => {} };
globalThis.window = globalThis;
globalThis.fetch = async (...args) => { fetchCalls++; throw new Error('fetch appelé : ' + args[0]); };
globalThis.showToast = () => { kept.toast++; };
globalThis.loadApps = async () => { kept.loadApps++; };
globalThis.loadAdminData = async () => { kept.loadAdminData++; };
globalThis.loadPendingAppsCount = async () => { kept.loadPendingAppsCount++; };
globalThis.refreshTokenAfterAppChange = async () => { kept.refreshToken++; return {}; };
globalThis.handleForceLogout = () => { kept.forceLogout++; };
for (const name of Object.keys(dead)) {
    globalThis[name] = () => { dead[name]++; };
}

(0, eval)(
    readFileSync(modulePath, 'utf8')
    // Les `let`/`const` d'un eval indirect restent confinés à son scope
    // lexical : on expose la fonction testée via un shim évalué dans
    // le même scope.
    + `
;globalThis.__sseTest = { handleSSEEvent };`
);
const handleSSEEvent = globalThis.__sseTest.handleSSEEvent;
assert.equal(typeof handleSSEEvent, 'function', 'handleSSEEvent doit être une fonction après chargement du module');

// Les events SSE arrivent à handleSSEEvent sous la forme { type, data: payload }
const dispatch = (type, payload, page) => {
    try {
        if (page !== undefined) globalThis.currentPage = page;
        handleSSEEvent({ type, data: payload });
    } catch (e) {
        exceptions.push(`${type}: ${e.message}`);
    }
};
// Laisse filer les rechargements débouncés (SSE_DEBOUNCE_DELAY stubé à 5 ms)
const drain = () => new Promise(resolve => setTimeout(resolve, 60));

let failures = 0;
const check = (label, fn) => {
    try { fn(); console.log(`  ok — ${label}`); }
    catch (e) { failures++; console.error(`  FAIL — ${label}\n    ${e.message}`); }
};

// ===== Cas 1 : les 6 types supprimés ne déclenchent plus rien =====

dispatch('docker_status_changed', { slug: 'app-x', status: 'running' }, 'dashboard');
dispatch('users_updated', {}, 'users');
dispatch('stats_updated', { total_apps: 3 }, 'dashboard');
dispatch('active_users_changed', {}, 'audit');
dispatch('audit_updated', { action: 'log_added' }, 'audit');
dispatch('audit_updated', { action: 'error_logged' }, 'audit');
dispatch('backup_clusters_updated', {}, 'app-backups');
await drain();

check('aucune exception sur les 6 types supprimés', () => assert.deepEqual(exceptions, []));
for (const [name, count] of Object.entries(dead)) {
    check(`type supprimé : zéro effet via ${name}`, () => assert.equal(count, 0));
}
check('zéro fetch déclenché par les types supprimés', () => assert.equal(fetchCalls, 0));

// ===== Cas 2 : apps_updated recharge l'inventaire, JAMAIS le token =====

kept.refreshToken = 0; kept.loadApps = 0; kept.toast = 0; kept.loadPendingAppsCount = 0;
globalThis.currentUser = { id: ME, is_admin: false };
dispatch('apps_updated', { action: 'approved', app_slug: 'x', app_name: 'App X' }, 'dashboard');
await drain();

check('apps_updated : aucune exception', () => assert.deepEqual(exceptions, []));
check('apps_updated : refreshTokenAfterAppChange jamais appelé', () => assert.equal(kept.refreshToken, 0));
check('apps_updated : toast conservé', () => assert.ok(kept.toast >= 1));
check('apps_updated : badge apps en attente conservé', () => assert.ok(kept.loadPendingAppsCount >= 1));
check('apps_updated : reload débouncé des vignettes conservé', () => assert.equal(kept.loadApps, 1));

// ===== Cas 3 : force_logout d'un AUTRE user — aucun logout =====

kept.forceLogout = 0; exceptions = [];
dispatch('force_logout', { user_id: 'user-autre', reason: 'session invalidée' });
check('force_logout autre user : aucun logout (pas de fuite)', () => {
    assert.deepEqual(exceptions, []);
    assert.equal(kept.forceLogout, 0);
});

// ===== Cas 4 : force_logout ciblé sur moi — logout une fois =====

dispatch('force_logout', { user_id: ME, reason: 'session invalidée' });
check('force_logout sur moi : logout appelé une fois', () => assert.equal(kept.forceLogout, 1));

// ===== Cas 5 : apps_updated sur la vue apps-admin — branche loadAdminData =====

kept.loadAdminData = 0; kept.loadApps = 0;
dispatch('apps_updated', { action: 'updated', app_name: 'App Y' }, 'apps-admin');
await drain();
check('apps_updated vue apps-admin : loadAdminData une fois, pas loadApps', () => {
    assert.equal(kept.loadAdminData, 1);
    assert.equal(kept.loadApps, 0);
});

check('aucun fetch sur l\'ensemble du scénario', () => assert.equal(fetchCalls, 0));

if (failures) {
    console.error(`\nÉCHEC — test_sse_handlers : ${failures} assertion(s) en erreur.`);
    process.exit(1);
}
console.log('OK — test_sse_handlers : toutes les assertions passent.');
process.exit(0);
