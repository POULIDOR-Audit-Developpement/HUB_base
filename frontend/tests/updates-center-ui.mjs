#!/usr/bin/env node
// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

/**
 * Test autonome (Node >= 18, aucune dépendance) des helpers de présentation
 * cockpit du centre de mises à jour — modules/updates-center.js
 * (ucPillClass, ucJobPillClass, ucPillHtml, ucVerLine, ucAppCounters).
 *
 * Le modèle pur (updates-model.js) reste la source des labels {key,label,cls} ;
 * ces helpers traduisent la clé d'état en teinte de pilule cockpit
 * (hub-status-badge ok/warn/err, muted par défaut) sans consommer le cls
 * Bootstrap. Pattern des autres scripts .mjs : chargement par eval indirect,
 * stubs minimaux des globales utils.js (escapeHtml/escapeAttr), zéro DOM.
 *
 * Usage : node frontend/tests/updates-center-ui.mjs
 */
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';

// --- Stubs minimaux des globales utils.js consommées par les helpers ---

globalThis.escapeHtml = (s) => String(s).replace(/[&<>"']/g, (c) => (
    { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
globalThis.escapeAttr = globalThis.escapeHtml;

// --- Chargement des modules (eval indirect → globales) ---

const modulesDir = join(dirname(fileURLToPath(import.meta.url)),
    '..', 'public', 'js', 'modules');
(0, eval)(readFileSync(join(modulesDir, 'updates-model.js'), 'utf8'));
(0, eval)(readFileSync(join(modulesDir, 'updates-center.js'), 'utf8') + `
;globalThis.__ucUi = { ucPillClass, ucJobPillClass, ucPillHtml, ucVerLine,
    ucAppCounters };`);
const t = globalThis.__ucUi;
for (const [name, fn] of Object.entries(t)) {
    assert.equal(typeof fn, 'function',
        name + ' doit être une fonction après chargement du module');
}

// ===== ucPillClass : clé d'état d'app → teinte de pilule (mapping exhaustif) =====

assert.equal(t.ucPillClass('host'), 'warn', 'étape hôte requise → warn');
assert.equal(t.ucPillClass('running'), 'muted');
assert.equal(t.ucPillClass('workshop'), 'muted');
assert.equal(t.ucPillClass('unmanaged'), 'muted');
assert.equal(t.ucPillClass('remote'), 'muted');
assert.equal(t.ucPillClass('update'), 'warn');
assert.equal(t.ucPillClass('ok'), 'ok');
assert.equal(t.ucPillClass('unknown'), 'muted');

// ===== ucJobPillClass : état du moteur → teinte de pilule (12 états + inconnu) =====

assert.equal(t.ucJobPillClass('succeeded'), 'ok');
assert.equal(t.ucJobPillClass('failed'), 'err');
assert.equal(t.ucJobPillClass('rolled_back'), 'err');
assert.equal(t.ucJobPillClass('rollback_failed'), 'err');
assert.equal(t.ucJobPillClass('awaiting_approval'), 'warn');
assert.equal(t.ucJobPillClass('blocked_host_step'), 'warn');
assert.equal(t.ucJobPillClass('rolling_back'), 'warn');
assert.equal(t.ucJobPillClass('interrupted'), 'warn');
assert.equal(t.ucJobPillClass('running'), 'muted');
assert.equal(t.ucJobPillClass('preparing'), 'muted');
assert.equal(t.ucJobPillClass('queued'), 'muted');
assert.equal(t.ucJobPillClass('cancelled'), 'muted');
assert.equal(t.ucJobPillClass('etat_inconnu'), 'muted', 'état inconnu → muted');
assert.equal(t.ucJobPillClass(null), 'muted');
assert.equal(t.ucJobPillClass(undefined), 'muted');

// ===== ucPillHtml : pilule cockpit échappée =====

assert.equal(t.ucPillHtml('update', 'À mettre à jour'),
    '<span class="hub-status-badge warn">À mettre à jour</span>');
assert.equal(t.ucPillHtml('ok', 'À jour'),
    '<span class="hub-status-badge ok">À jour</span>');
assert.ok(t.ucPillHtml('ok', 'a<b & "c"').includes('&lt;b &amp; &quot;c&quot;'),
    'label hostile échappé');
assert.equal(t.ucPillHtml('nimportequoi', 'x'),
    '<span class="hub-status-badge muted">x</span>', 'clé inconnue → muted');

// ===== ucVerLine : « vX → vY » en texte simple échappé =====

assert.equal(t.ucVerLine('2.4.1', '2.5.0'), 'v2.4.1 → v2.5.0');
assert.equal(t.ucVerLine('3.2.0', null), 'v3.2.0', 'cible absente → version seule');
assert.equal(t.ucVerLine('3.2.0', undefined), 'v3.2.0');
assert.equal(t.ucVerLine('3.2.0', ''), 'v3.2.0');
assert.equal(t.ucVerLine(null, null), 'v?', "courante absente → v? (l'UI n'invente pas)");
assert.ok(t.ucVerLine('<x>', '1').startsWith('v&lt;x&gt;'), 'version hostile échappée');

// ===== ucAppCounters : compteurs de la carte Apps =====

function row(stateKey, updatable) {
    return { slug: stateKey, name: stateKey,
        state: { key: stateKey, label: stateKey }, updatable: !!updatable };
}

// 1 à mettre à jour + 1 à jour = 2 gérées ; 1 distante = côté atelier/distant.
assert.deepEqual(t.ucAppCounters([row('update', true), row('ok', false), row('remote', false)]),
    { updatable: 1, total: 3, managed: 2, side: 1 });

// Étape hôte requise : gérée aussi (le moteur attend un geste local, l'app
// reste dans le périmètre — l'inverse d'une fiche atelier/non gérée).
assert.deepEqual(t.ucAppCounters([row('host', false)]),
    { updatable: 0, total: 1, managed: 1, side: 0 });

// Entrées dégénérées : rien ne casse.
assert.deepEqual(t.ucAppCounters([]), { updatable: 0, total: 0, managed: 0, side: 0 });
assert.deepEqual(t.ucAppCounters(null), { updatable: 0, total: 0, managed: 0, side: 0 });
assert.deepEqual(t.ucAppCounters([null]), { updatable: 0, total: 1, managed: 0, side: 1 });

console.log('updates-center-ui.mjs : tout est vert (ucPillClass 8 clés, ucJobPillClass '
    + '12 états + inconnu, ucPillHtml échappé, ucVerLine, ucAppCounters)');
