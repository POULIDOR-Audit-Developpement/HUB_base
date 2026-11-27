#!/usr/bin/env node
// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

/**
 * Test autonome (Node >= 18, aucune dépendance) des fonctions de rendu
 * PURES de admin-user-tags.js liées aux groupes et aux droits :
 * badge de la colonne « Attribution » de l'onglet Catégories (tâche 11)
 * et chips « Groupes » de l'onglet Utilisateurs (tâche 12).
 *
 * Usage : node frontend/tests/test_tag_assignment_render.mjs
 */
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';

// --- Chargement du module frontend (script à globales, pas un module ESM) ---
const modulePath = join(
    dirname(fileURLToPath(import.meta.url)),
    '..', 'public', 'js', 'modules', 'admin-user-tags.js'
);

// --- Stubs (le module n'accède pas au DOM au chargement) ---
// Sémantique EXACTE de utils.js : escapeHtml = textContent → innerHTML (le
// sérialiseur HTML n'échappe que & et < dans un nœud texte, un > nu reste
// tel quel) ; escapeAttr échappe & < > " ' pour les contextes d'attribut.
globalThis.escapeHtml = s => String(s ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;');
globalThis.escapeAttr = s => String(s ?? '')
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
// Copie de normalizeSearch (user-tags.js) : minuscules + sans accents.
globalThis.normalizeSearch = text => String(text || '')
    .normalize('NFD').replace(/[\u0300-\u036f]/g, '').toLowerCase();
globalThis.showToast = () => {};

(0, eval)(
    readFileSync(modulePath, 'utf8')
    // Les `let`/`const` d'un eval indirect restent confinés à son scope
    // lexical : on expose les fonctions testables via un shim évalué dans
    // le même scope.
    + `
;globalThis.__tagAssignmentTest = {
    tagAttributionBadgeHtml, userGroupsChipsHtml,
};`
);
const t = globalThis.__tagAssignmentTest;
for (const [name, fn] of Object.entries(t)) {
    assert.equal(typeof fn, 'function', name + ' doit être une fonction après chargement du module');
}

// ===== Colonne « Attribution » (tâche 11) =====

assert.ok(t.tagAttributionBadgeHtml({ assignment: 'user' }).includes('pref-badge-unique">Libre'));
const droit = { assignment: 'admin', apps: [{ slug: 'exemple', name: 'Exemple' }] };
assert.ok(t.tagAttributionBadgeHtml(droit).includes('Droit · Exemple'));
assert.ok(t.tagAttributionBadgeHtml(droit).includes('bi-lock'));
const two = { assignment: 'admin', apps: [{ slug: 'a', name: 'A<b>' }, { slug: 'b', name: 'B' }] };
const badge = t.tagAttributionBadgeHtml(two);
assert.ok(badge.includes('Droit · 2 apps') && badge.includes('A&lt;b>') && !badge.includes('<b>'));
assert.ok(t.tagAttributionBadgeHtml({ assignment: 'admin', apps: [] }).includes('Droit · toutes'));

// ===== Colonne « Groupes » de l'onglet Utilisateurs (tâche 12) =====

const uchips = t.userGroupsChipsHtml({ groups: ['comptables', 'valideurs', 'ged', 'doc'] },
                                     { comptables: 'Comptables', valideurs: 'Valideurs', ged: 'GED', doc: 'Doc' });
assert.ok(uchips.includes('Comptables') && uchips.includes('Valideurs') && uchips.includes('GED') && uchips.includes('+1'));
assert.ok(!uchips.includes('>Doc<'), 'quatrième groupe compté dans +N, pas rendu');
assert.ok(t.userGroupsChipsHtml({ groups: [] }, {}).includes('—'));

console.log('OK — test_tag_assignment_render : toutes les assertions passent.');
