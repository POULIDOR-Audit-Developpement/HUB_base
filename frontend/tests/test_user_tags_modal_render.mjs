#!/usr/bin/env node
// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

/**
 * Test autonome (Node >= 18, aucune dépendance) des fonctions de rendu
 * PURES de admin-user-tags.js pour la modale « Préférences d'un
 * utilisateur » : sélecteur de groupes (délègue à buildPrefFieldHTML,
 * stubbé ici) et blocs « Droits attribués (admin) » (hérités en lecture
 * seule + attribution directe cochable) — tâche 13.
 *
 * Usage : node frontend/tests/test_user_tags_modal_render.mjs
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
// sérialiseur HTML n'échappe que & et < dans un nœud texte) ; escapeAttr
// échappe & < > " ' pour les contextes d'attribut.
globalThis.escapeHtml = s => String(s ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;');
globalThis.escapeAttr = s => String(s ?? '')
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
// Copie de normalizeSearch (user-tags.js) : minuscules + sans accents.
globalThis.normalizeSearch = text => String(text || '')
    .normalize('NFD').replace(/[\u0300-\u036f]/g, '').toLowerCase();
globalThis.showToast = () => {};
// buildPrefFieldHTML (user-tags.js, non chargé ici) : le sélecteur de groupes
// doit lui déléguer telle quelle — le stub rend la sélection pour le vérifier.
globalThis.buildPrefFieldHTML = (cat, selected, idPrefix, valueLabels) =>
    'picker:' + (Array.isArray(selected) ? selected : []).join(',');

(0, eval)(
    readFileSync(modulePath, 'utf8')
    // Les `let`/`const` d'un eval indirect restent confinés à son scope
    // lexical : on expose les fonctions testables via un shim évalué dans
    // le même scope.
    + `
;globalThis.__userTagsModalTest = {
    userGroupPickerHtml, userRightsHtml,
};`
);
const t = globalThis.__userTagsModalTest;
for (const [name, fn] of Object.entries(t)) {
    assert.equal(typeof fn, 'function', name + ' doit être une fonction après chargement du module');
}

// ===== Sélecteur de groupes (délégation à buildPrefFieldHTML) =====

const groups = [{ slug: 'comptables', name: 'Comptables' }, { slug: 'valideurs', name: 'Valideurs' }];
assert.equal(t.userGroupPickerHtml(groups, ['comptables']), 'picker:comptables');

// ===== Blocs « Droits attribués (admin) » =====

const droits = [{ slug: 'ged', label: 'Accès GED', values: ['lecture', 'depot'], apps: [] }];
const html = t.userRightsHtml(droits, { ged: ['lecture'] }, { 'role-x': ['saisie'] }, { comptables: 'Comptables' });
assert.ok(html.includes('value="lecture" checked') && !html.includes('value="depot" checked'), 'droit direct cochable');
assert.ok(html.includes('Hérités des groupes') && html.includes('role-x : saisie'), 'droits hérités affichés');
const inheritedPart = html.slice(0, html.indexOf('Attribution directe'));
assert.ok(!inheritedPart.includes('<input'), 'rien de modifiable dans la partie héritée');
assert.equal(t.userRightsHtml([], {}, {}, {}), '');

console.log('OK — test_user_tags_modal_render : toutes les assertions passent.');
