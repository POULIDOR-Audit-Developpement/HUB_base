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
 * stubs minimaux des globales utils.js (escapeHtml/escapeAttr) et DOM
 * (fausse boîte dont innerHTML recrée .uc-scroll), zéro dépendance.
 * Couvert aussi : renderCenterApps (préservation du scroll pendant les
 * re-rendus des sweeps) et ucQueueCenterRender (coalescing + cohérence
 * carte Hub ↔ badge de la liste).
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
    ucAppCounters, renderCenterHub, renderCenterApps, ucQueueCenterRender };
;globalThis.__ucState = {
    get ucStatus() { return ucStatus; }, set ucStatus(v) { ucStatus = v; },
    get ucStatusError() { return ucStatusError; }, set ucStatusError(v) { ucStatusError = v; },
    get ucApps() { return ucApps; }, set ucApps(v) { ucApps = v; },
    get ucJobs() { return ucJobs; }, set ucJobs(v) { ucJobs = v; },
    get ucChecks() { return ucChecks; }, set ucChecks(v) { ucChecks = v; },
    get ucRollback() { return ucRollback; }, set ucRollback(v) { ucRollback = v; },
};`);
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

// ===== Rendu des cartes : scroll préservé + re-rendus coalescés =====
//
// Les sweeps de statut (rollback, checks GitHub) re-rendent la liste en
// rafale. Deux exigences, régression des bugs du 11/12/2026 :
// 1. le re-render recrée .uc-scroll (innerHTML) — la position de lecture
//    doit être restaurée (la liste ne saute jamais en haut toute seule) ;
// 2. le re-rendu coalescé doit rafraîchir la carte Hub ET la liste — le
//    KPI « Apps à mettre à jour » de gauche sort des mêmes globals que le
//    badge de droite (« N à mettre à jour · M apps ») : jamais de 0/38
//    figé face à un badge frais.

// Stub hubIcon (admin-hub.js, hors périmètre de ce test).
globalThis.hubIcon = () => '<i class="stub-icon"></i>';

// Fausse boîte DOM : innerHTML recrée le nœud .uc-scroll (nouvelle
// « génération » — scrollTop repart de 0, comme un vrai remplacement
// DOM : le nouveau nœud existe dès l'assignation), querySelector renvoie
// le nœud courant de la génération active.
function fakeBox() {
    const b = {
        _html: '',
        _gens: [],
        _gen: null,
        get innerHTML() { return b._html; },
        set innerHTML(v) {
            b._html = String(v);
            // Le remplacement DOM invalide l'ancien nœud ; le nouveau
            // .uc-scroll (s'il y en a un dans le HTML) naît scrollTop 0.
            b._gen = (b._html.includes('class="uc-scroll"'))
                ? { scrollTop: 0 } : null;
            if (b._gen) b._gens.push(b._gen);
        },
        querySelector(sel) {
            if (sel !== '.uc-scroll') return null;
            if (!b._gen) { b._gen = { scrollTop: 0 }; b._gens.push(b._gen); }
            return b._gen;
        },
    };
    return b;
}
const boxes = {
    updatesCenterHubCard: fakeBox(),
    updatesCenterApps: fakeBox(),
};
globalThis.document = { getElementById: (id) => boxes[id] || null };

// Données (via le handle d'état du même eval que le module) : 1 app gérée
// avec un check GitHub frais → état « à mettre à jour » (checkUsable passe :
// pas de job du sujet, cible > courante).
const st = globalThis.__ucState;
st.ucStatus = { meta: { name: 'Parc', version: '0.103.2', branch: 'main' }, components: {} };
st.ucStatusError = null;
st.ucApps = [{ slug: 'app-a', name: 'App A', version: '1.0.0', is_active: true }];
st.ucJobs = [];
st.ucChecks = { 'app-a': { update_available: true, latest_version: '1.1.0', source: 'github' } };
st.ucRollback = {};

// — 1. Scroll préservé pendant les re-rendus des sweeps.
t.renderCenterApps();
const appsBox = boxes.updatesCenterApps;
assert.ok(appsBox.innerHTML.includes('class="uc-scroll"'), 'la liste est rendue dans .uc-scroll');
assert.ok(appsBox.innerHTML.includes('1 à mettre à jour · 1 apps'), 'le badge liste est frais');
assert.ok(boxes.updatesCenterHubCard.innerHTML.length === 0,
    'renderCenterApps seul ne touche pas la carte Hub');
appsBox._gens[appsBox._gens.length - 1].scrollTop = 250; // l'admin a scrolle
t.renderCenterApps(); // un sweep re-rend la liste
assert.ok(appsBox._gens.length >= 2, 'le .uc-scroll a bien été recréé (innerHTML)');
assert.equal(appsBox._gens[appsBox._gens.length - 1].scrollTop, 250,
    'la position de lecture est restaurée sur le nouveau nœud');

// — 2. Re-rendu coalescé : 1 rendu pour N demandes, les DEUX cartes.
const realSetTimeout = globalThis.setTimeout;
let scheduled = [];
globalThis.setTimeout = function (fn, ms) { scheduled.push({ fn: fn, ms: ms }); return 0; };
try {
    boxes.updatesCenterHubCard.innerHTML = '';
    appsBox.innerHTML = '';
    for (let i = 0; i < 5; i++) t.ucQueueCenterRender(); // rafale de sweep
    assert.equal(scheduled.length, 1, '5 demandes coalescées → 1 seul rendu programmé');
    assert.equal(scheduled[0].ms, 150, 'fenêtre de coalescing = 150 ms');
    scheduled[0].fn(); // exécution du rendu coalescé
    const hub = boxes.updatesCenterHubCard.innerHTML;
    assert.ok(hub.includes('1 / 1'), 'le KPI Hub suit la liste (1 / 1 — cohérence gauche/droite)');
    assert.ok(appsBox.innerHTML.includes('1 à mettre à jour · 1 apps'),
        'la liste est re-rendue (badge frais)');
    assert.ok(hub.includes('App A : v1.1.0 disponible'),
        'l\'alerte d\'app en attente suit la liste');
} finally {
    globalThis.setTimeout = realSetTimeout;
}

console.log('updates-center-ui.mjs : tout est vert (ucPillClass 8 clés, ucJobPillClass '
    + '12 états + inconnu, ucPillHtml échappé, ucVerLine, ucAppCounters, '
    + 'scroll préservé, re-rendus coalescés Hub+Apps)');
