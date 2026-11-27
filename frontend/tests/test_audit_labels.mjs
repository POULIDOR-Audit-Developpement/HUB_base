#!/usr/bin/env node
// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

/**
 * Test autonome (Node >= 18, aucune dépendance) des libellés et badges
 * d'audit (audit.js) pour les actions « groupes & droits » (tâche 14).
 *
 * Couvert : getActionLabel (9 libellés fr des nouvelles actions) et
 * getActionBadge (bg-danger pour les actions destructives group_delete /
 * user_rights, badge dédié pour les autres — jamais le fallback brut).
 *
 * Usage : node frontend/tests/test_audit_labels.mjs
 */
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';

// --- Chargement du module frontend (script à globales, pas un module ESM) ---
const modulePath = join(
    dirname(fileURLToPath(import.meta.url)),
    '..', 'public', 'js', 'modules', 'audit.js'
);

// --- Stubs (le module n'accède pas au DOM au chargement) ---
// Copie de parseUTCDate (utils.js) — sans DOM ; formatDateTime du module
// en dépend : fournie par précaution même si ce test ne l'appelle pas.
globalThis.parseUTCDate = isoString => {
    if (!isoString) return null;
    if (typeof isoString === 'string' && !isoString.endsWith('Z') && !isoString.includes('+') && !/[-]\d{2}:\d{2}$/.test(isoString)) {
        return new Date(isoString + 'Z');
    }
    return new Date(isoString);
};

(0, eval)(
    readFileSync(modulePath, 'utf8')
    // Les `let`/`const` d'un eval indirect restent confinés à son scope
    // lexical : on expose les fonctions testables via un shim évalué dans
    // le même scope.
    + `
;globalThis.__auditLabelsTest = { getActionLabel, getActionBadge };`
);
const t = globalThis.__auditLabelsTest;
for (const [name, fn] of Object.entries(t)) {
    assert.equal(typeof fn, 'function', name + ' doit être une fonction après chargement du module');
}

// ===== Libellés des actions groupes & droits =====

const expected = {
    group_create: 'Création groupe', group_update: 'Modification groupe', group_delete: 'Suppression groupe',
    group_members: 'Membres groupe', user_rights: 'Droits utilisateur', user_groups: 'Groupes utilisateur',
    category_assignment: 'Attribution préférence', category_apps: 'Applications concernées', user_tags: 'Préférences utilisateur',
};
for (const [action, label] of Object.entries(expected)) assert.equal(t.getActionLabel(action), label, action);

// ===== Badges : danger pour les destructives, dédiés sinon =====

for (const action of ['group_delete', 'user_rights']) assert.ok(t.getActionBadge(action).includes('bg-danger'), action);
for (const action of Object.keys(expected)) assert.ok(!t.getActionBadge(action).includes(`>${action}<`), action + ' a un badge');

console.log('OK — test_audit_labels : toutes les assertions passent.');
