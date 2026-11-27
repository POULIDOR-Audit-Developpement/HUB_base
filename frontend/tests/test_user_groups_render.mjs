#!/usr/bin/env node
// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

/**
 * Test autonome (Node >= 18, aucune dépendance) des fonctions de rendu
 * PURES de admin-user-groups.js (onglet Groupes) : filtre recherche + droit,
 * stats de la toolbar, chips de droits attribués, badges d'applications
 * concernées, pile d'avatars des membres, blocs de droits de la modale
 * Groupe (tâche 9) et lignes de la modale Membres (tâche 10).
 *
 * Usage : node frontend/tests/test_user_groups_render.mjs
 */
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';

// --- Chargement du module frontend (script à globales, pas un module ESM) ---
const modulePath = join(
    dirname(fileURLToPath(import.meta.url)),
    '..', 'public', 'js', 'modules', 'admin-user-groups.js'
);

// --- Stubs (le module n'accède pas au DOM au chargement) ---
// Même sémantique que utils.js / user-tags.js : textContent → échappement
// de & < > ; escapeAttr ajoute les guillemets (attributs HTML).
globalThis.escapeHtml = s => String(s ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
globalThis.escapeAttr = s => String(s ?? '')
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
// Copie de normalizeSearch (user-tags.js) : minuscules + sans accents.
globalThis.normalizeSearch = text => String(text || '')
    .normalize('NFD').replace(/[\u0300-\u036f]/g, '').toLowerCase();
globalThis.showToast = () => {};
// Copies des helpers d'avatar (admin-user-tags.js) — ce test ne charge que
// admin-user-groups.js : sémantique identique, couleurs arbitraires.
globalThis._adminAvatarInitials = (username, fullName) => {
    const src = String(fullName || '').trim() || String(username || '?');
    const parts = src.split(/[\s._-]+/).filter(Boolean);
    const ini = parts.length >= 2 ? (parts[0][0] + parts[1][0]) : src.slice(0, 2);
    return (ini || '?').toUpperCase();
};
globalThis._adminAvatarColor = seed => {
    const s = String(seed || '?');
    let h = 0;
    for (let i = 0; i < s.length; i++) h = (h * 31 + s.charCodeAt(i)) >>> 0;
    return 'c' + (h % 8);
};

(0, eval)(
    readFileSync(modulePath, 'utf8')
    // Les `let`/`const` d'un eval indirect restent confinés à son scope
    // lexical : on expose les fonctions testables via un shim évalué dans
    // le même scope.
    + `
;globalThis.__userGroupsTest = {
    userGroupsFilter, userGroupsStats, userGroupRightsChipsHtml,
    userGroupAppsBadgesHtml, userGroupMembersHtml, userGroupRightsBlocksHtml,
    userGroupMemberRowsHtml,
};`
);
const t = globalThis.__userGroupsTest;
for (const [name, fn] of Object.entries(t)) {
    assert.equal(typeof fn, 'function', name + ' doit être une fonction après chargement du module');
}

// ===== Jeux d'essai =====

const droits = [
    { slug: 'role-exemple', label: 'Rôle Exemple', values: ['consultation', 'saisie'], is_active: true, apps: [] },
    { slug: 'module-compta', label: 'Module compta', values: ['lecture', 'ecriture'], is_active: true, apps: [] },
    { slug: 'acces-ged', label: 'Accès GED', values: ['depot'], is_active: true, apps: [] },
];
const labels = { 'role-exemple': 'Rôle Exemple', 'module-compta': 'Module compta', 'acces-ged': 'Accès GED' };
const groups = [
    { slug: 'comptables', name: 'Comptables', description: 'Commandes et écriture compta', member_count: 8,
      rights: { 'role-exemple': ['saisie', 'validation'], 'module-compta': ['ecriture'] },
      apps: [{ id: 1, slug: 'exemple', name: 'Exemple' }] },
    { slug: 'stagiaires', name: 'Stagiaires', description: null, member_count: 2, rights: {}, apps: [] },
];
const users = [
    { id: 1, username: 'b.berg', full_name: null, groups: ['comptables', 'valideurs'] },
    { id: 2, username: 'a.noel', full_name: 'Amélie Noel', groups: ['comptables'] },
    { id: 3, username: 's.martin', full_name: 'Sophie Martin', groups: [] },
];

// ===== Filtre (recherche + droit) =====

assert.deepEqual(t.userGroupsFilter(groups, '', 'all'), groups);
assert.deepEqual(t.userGroupsFilter(groups, 'COMPT', 'all'), [groups[0]], 'nom, insensible à la casse');
assert.deepEqual(t.userGroupsFilter(groups, 'ecriture', 'all'), [groups[0]], 'description, sans accent');
assert.deepEqual(t.userGroupsFilter(groups, '', 'tag-seul'), [groups[1]]);
assert.deepEqual(t.userGroupsFilter(groups, '', 'module-compta'), [groups[0]]);

// ===== Stats =====

assert.equal(t.userGroupsStats(groups, users, droits), '2 groupes · 3 droits déclarés · 2/3 utilisateurs groupés');
assert.equal(t.userGroupsStats([], [], []), '0 groupes · 0 droits déclarés · 0/0 utilisateurs groupés');

// ===== Chips de droits attribués =====

const chips = t.userGroupRightsChipsHtml(groups[0], labels);
assert.ok(chips.includes('<i class="bi bi-lock pref-grp-lock"></i>Rôle Exemple : saisie, validation'));
assert.ok(chips.includes('Module compta : ecriture'));
assert.ok(t.userGroupRightsChipsHtml(groups[1], labels).includes('Tag seul'));
assert.ok(!t.userGroupRightsChipsHtml({ rights: { x: ['<script>'] } }, { x: '<b>' }).includes('<script>'), 'tout est échappé');

// ===== Badges des applications concernées =====

assert.ok(t.userGroupAppsBadgesHtml(groups[0]).includes('Exemple'));
assert.ok(t.userGroupAppsBadgesHtml(groups[1]).includes('—'));

// ===== Pile d'avatars des membres =====

const members = t.userGroupMembersHtml(groups[0], users);
assert.ok(members.indexOf('a.noel') < members.indexOf('b.berg'), 'avatars triés par identifiant');
assert.ok(members.includes('+6') && members.includes('>8<'), 'membres connus affichés, +N, total');

// ===== Blocs de droits de la modale Groupe =====

// Valeurs enregistrées, catégorie encore présente : cochées ; valeurs de la
// catégorie non choisies : décochées
const blocks = t.userGroupRightsBlocksHtml({ 'role-exemple': ['saisie', 'validation'] }, droits);
assert.ok(blocks.includes('data-category="role-exemple" value="saisie" checked'));
assert.ok(blocks.includes('value="consultation"') && !blocks.includes('value="consultation" checked'));
assert.ok(blocks.includes('pref-chip-obsolete') && blocks.includes('valeur supprimée'), '« validation » a disparu du droit');
assert.ok(blocks.includes('data-category="acces-ged"'), 'un droit actif non utilisé par le groupe est proposé');
// Droit devenu inactif alors que le groupe l'utilise : affiché avec son badge
const off = [{ slug: 'off', label: 'Droit off', values: ['x'], is_active: false, apps: [] }];
const inactive = t.userGroupRightsBlocksHtml({ off: ['x'] }, off);
assert.ok(inactive.includes('Inactif') && inactive.includes('value="x" checked'));
assert.equal(t.userGroupRightsBlocksHtml({}, []), '');

// ===== Lignes de la modale Membres =====

const rows = t.userGroupMemberRowsHtml(users, [2], 'comptables', { comptables: 'Comptables', valideurs: 'Valideurs' });
assert.ok(rows.includes('value="2" checked') && rows.includes('(membre)'));
assert.ok(rows.includes('value="1"') && !rows.includes('value="1" checked'));
assert.ok(rows.includes('Valideurs') && !rows.includes('Comptables'), 'autres groupes seulement');
assert.ok(rows.includes('Sophie Martin') && rows.includes('Amélie Noel'));

console.log('OK — test_user_groups_render : toutes les assertions passent.');
