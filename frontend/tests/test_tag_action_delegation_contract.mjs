#!/usr/bin/env node
// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

/**
 * Test autonome (Node >= 18, aucune dépendance) du CONTRAT délégation ↔
 * handlers du module préférences (admin-user-tags.js + index.html).
 *
 * Contexte (bug 2026-11-29) : le délégateur data-action d'app.js passe les
 * arguments POSITIONNELS (data-arg1..9, `$el` = l'élément cliqué) — il
 * n'injecte JAMAIS l'élément en premier paramètre implicitement. Les
 * handlers signés `(el, val)` appelés depuis un markup `data-arg1="admin"`
 * recevaient donc `val = undefined` : les toggles Libre/Droit et
 * Unique/Multiples, le select « Lier une application », la pagination et le
 * tri de l'onglet Utilisateurs étaient muets (aucune erreur, aucun effet).
 *
 * Le test simule EXACTEMENT la résolution d'app.js (parseArgs : $el →
 * élément, data-arg1..9 positionnels) puis appelle les vraies fonctions du
 * module avec ces arguments et vérifie l'état produit.
 *
 * Usage : node frontend/tests/test_tag_action_delegation_contract.mjs
 */
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';

const here = dirname(fileURLToPath(import.meta.url));
const modulePath = join(here, '..', 'public', 'js', 'modules', 'admin-user-tags.js');
const indexPath = join(here, '..', 'public', 'index.html');

// --- Stubs minimaux (cf. test_tag_assignment_render.mjs) ---
globalThis.escapeHtml = s => String(s ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;');
globalThis.escapeAttr = s => String(s ?? '')
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
globalThis.normalizeSearch = text => String(text || '')
    .normalize('NFD').replace(/[\u0300-\u036f]/g, '').toLowerCase();
globalThis.showToast = () => {};

// --- DOM factice : les seuls éléments touchés par les handlers testés ---
function elStub(attrs = {}) {
    const set = new Set(attrs.classes ?? []);
    return {
        value: attrs.value ?? '',
        checked: attrs.checked ?? false,
        disabled: false,
        dataset: {},
        _classes: set,
        _aria: Object.fromEntries(Object.entries(attrs.aria ?? {})),
        classList: {
            toggle(name, force) {
                const on = force === undefined ? !set.has(name) : !!force;
                set[on ? 'add' : 'delete'](name);
                return on;
            },
            add: n => set.add(n),
            remove: n => set.delete(n),
            contains: n => set.has(n),
        },
        setAttribute(name, v) { this._aria[name] = String(v); },
        getAttribute(name) { return this._aria[name] ?? null; },
    };
}

const ids = {
    tagFormAssignment: elStub({ value: 'user' }),
    tagFormIsMultiple: elStub({ checked: false }),
    tagSegLibre: elStub({ aria: { 'aria-pressed': 'true' } }),
    tagSegDroit: elStub({ aria: { 'aria-pressed': 'false' } }),
    tagSegUnique: elStub({ aria: { 'aria-pressed': 'true' } }),
    tagSegMultiple: elStub({ aria: { 'aria-pressed': 'false' } }),
    tagFormMultipleGroup: elStub({}),
    tagFormPrimaryGroup: elStub({}),
    tagFormOptionalGroup: elStub({}),
    tagFormOnboardingOptional: elStub({ checked: false }),
    tagFormDroitGroup: elStub({ classes: ['d-none'] }),
    tagFormAttributionHint: elStub({}),
    adminTagUsersTable: null, // rendu no-op (container absent → return)
};
globalThis.document = { getElementById: id => ids[id] ?? null };

(0, eval)(
    readFileSync(modulePath, 'utf8')
    + `
;globalThis.__delegationTest = {
    setTagFormAssignment, setTagFormMultiple, addTagFormApp,
    adminTagUsersSort, adminTagUsersPage, _adminUsersState,
    renderTagCategoriesTable, handleSaveTagCategory,
};`
);
const t = globalThis.__delegationTest;

// --- Résolution des arguments, sémantique app.js parseArgs ---
// Extrait le bloc <button> complet portant l'action demandée, sélectionne le
// bon bouton par son texte, puis simule la résolution du délégateur :
// `$el` → élément cliqué, valeurs brutes sinon.
function buttonArgs(html, action, textMustContain, label) {
    const re = new RegExp('<button[^>]*data-action="' + action + '"[^>]*>[\\s\\S]*?</button>', 'g');
    const block = [...html.matchAll(re)].map(m => m[0])
        .find(b => b.replace(/<[^>]+>/g, '').includes(textMustContain));
    assert.ok(block, 'markup introuvable : ' + label);
    const args = [];
    const a1 = block.match(/data-arg1="([^"]*)"/)?.[1];
    const a2 = block.match(/data-arg2="([^"]*)"/)?.[1];
    if (a1 !== undefined) args.push(a1);
    if (a2 !== undefined) args.push(a2);
    return args.map(a => a === '$el' ? elStub({}) : a);
}

const html = readFileSync(indexPath, 'utf8');

// ===== 1. Toggle Attribution : clic « Droit (admin) » doit produire admin =====
{
    const args = buttonArgs(html, 'setTagFormAssignment', 'Droit (admin)', 'bouton Droit (admin)');
    t.setTagFormAssignment(...args);
    assert.equal(ids.tagFormAssignment.value, 'admin',
        'clic « Droit (admin) » : #tagFormAssignment doit valoir admin (args délégateur : ' + JSON.stringify(args) + ')');
    assert.equal(ids.tagSegDroit._aria['aria-pressed'], 'true', 'Droit doit être aria-pressed=true');
    assert.equal(ids.tagSegLibre._aria['aria-pressed'], 'false', 'Libre doit être aria-pressed=false');
    assert.equal(ids.tagFormDroitGroup._classes.has('d-none'), false, 'le groupe Droit doit être visible');
    assert.equal(ids.tagFormMultipleGroup._classes.has('d-none'), true, 'le groupe Type de choix doit être masqué en Droit');
}

// ===== 2. Toggle Attribution : retour « Libre » =====
{
    const args = buttonArgs(html, 'setTagFormAssignment', 'Libre', 'bouton Libre');
    t.setTagFormAssignment(...args);
    assert.equal(ids.tagFormAssignment.value, 'user', 'clic « Libre » : #tagFormAssignment doit valoir user');
    assert.equal(ids.tagFormMultipleGroup._classes.has('d-none'), false, 'le groupe Type de choix doit être visible en Libre');
}

// ===== 3. Toggle Type de choix : Multiples / Unique =====
{
    const multiArgs = buttonArgs(html, 'setTagFormMultiple', 'Multiples', 'bouton Multiples');
    t.setTagFormMultiple(...multiArgs);
    assert.equal(ids.tagFormIsMultiple.checked, true, 'clic « Multiples » : #tagFormIsMultiple doit être coché');

    const uniqueArgs = buttonArgs(html, 'setTagFormMultiple', 'Unique', 'bouton Unique');
    t.setTagFormMultiple(...uniqueArgs);
    assert.equal(ids.tagFormIsMultiple.checked, false, 'clic « Unique » : #tagFormIsMultiple doit être décoché');
}

// ===== 4. Select « Lier une application » (change, $el requis) =====
{
    const picker = html.match(/<select[^>]*id="tagFormAppPicker"[^>]*>/);
    assert.ok(picker, 'select tagFormAppPicker introuvable');
    assert.match(picker[0], /data-arg1="\$el"/,
        'le select #tagFormAppPicker doit passer data-arg1="$el" : addTagFormApp(el) lit el.value');
    // Simulation fonctionnelle : change sur le select avec une app choisie
    const select = elStub({ value: '42' });
    t.addTagFormApp(select);
    assert.equal(select.value, '', 'addTagFormApp doit réinitialiser le select après ajout');
}

// ===== 5. Pagination et tri de l'onglet Utilisateurs (markup généré JS) =====
{
    const page = readFileSync(modulePath, 'utf8').match(/data-action="adminTagUsersPage"[^>]*data-arg1="([^"]*)"/);
    assert.ok(page, 'markup pagination adminTagUsersPage introuvable');
    assert.equal(page[1], '$el',
        'adminTagUsersPage(el, arg) : le markup généré doit passer data-arg1="$el" et la page en data-arg2');
    const sort = readFileSync(modulePath, 'utf8').match(/data-action="adminTagUsersSort"[^>]*data-arg1="([^"]*)"/);
    assert.ok(sort, 'markup tri adminTagUsersSort introuvable');
    assert.equal(sort[1], '$el',
        'adminTagUsersSort(el, key) : le markup généré doit passer data-arg1="$el" et la clé en data-arg2');

    // Simulation fonctionnelle : clic « next » puis tri par « primary »
    t._adminUsersState.page = 1;
    t.adminTagUsersPage(elStub({}), 'next');
    assert.equal(t._adminUsersState.page, 2, 'clic « next » : la page doit passer à 2');
    t.adminTagUsersSort(elStub({}), 'primary');
    assert.equal(t._adminUsersState.sortKey, 'primary', 'clic tri : sortKey doit valoir primary');
    t.adminTagUsersSort(elStub({}), 'primary');
    assert.equal(t._adminUsersState.sortDir, 'desc', 'second clic tri : direction doit basculer en desc');
}

// ===== 6. Switch « Popup de bienvenue : ne pas déclencher » =====
{
    const switchMarkup = html.match(/<input[^>]*id="tagFormOnboardingOptional"[^>]*>/);
    assert.ok(switchMarkup, 'switch tagFormOnboardingOptional introuvable dans la modale');
    assert.match(switchMarkup[0], /form-check-input/);
    // groupe masqué en mode Droit : _syncTagFormAssignmentUI bascule son wrapper
    t.setTagFormAssignment(elStub({}), 'admin');
    assert.equal(ids.tagFormOptionalGroup._classes.has('d-none'), true,
        'le groupe Optionnelle doit être masqué en mode Droit');
    t.setTagFormAssignment(elStub({}), 'user');
    assert.equal(ids.tagFormOptionalGroup._classes.has('d-none'), false);

    // badge « Optionnelle » dans la table
    ids.adminTagUsersTable = null; // pas de table users ici
    const container = elStub({});
    globalThis.document.getElementById = id => id === 'adminUserTagsTable' ? container : ids[id] ?? null;
    t.renderTagCategoriesTable([{ slug: 'opt', label: 'Opt', is_multiple: true,
        primary_enabled: false, is_active: true, assignment: 'user',
        onboarding_optional: true, values: ['a'], apps: [] }]);
    assert.match(container.innerHTML, /Optionnelle/);

    // payload de sauvegarde : onboarding_optional envoyé (create)
    let captured = null;
    globalThis.api = {
        getTagCategories: async () => ({ categories: [] }),
        createTagCategory: async p => { captured = p; return p; },
        updateTagCategory: async () => ({}),
        getAllApps: async () => [],
        getUsersWithTags: async () => [],
    };
    ids.tagFormLabel = elStub({ value: 'Test Opt' });
    ids.tagFormIsMultiple = elStub({ checked: false });
    ids.tagFormPrimaryEnabled = elStub({ checked: false });
    ids.tagFormSourceM2m = elStub({ checked: false });
    ids.tagFormSourceApp = elStub({ value: '' });
    ids.tagFormM2mTable = elStub({ value: '' });
    ids.tagFormM2mColumn = elStub({ value: '' });
    ids.tagFormValues = elStub({ value: 'a\nb' });
    ids.tagFormAssignment = elStub({ value: 'user' });
    ids.tagFormOnboardingOptional = elStub({ checked: true });
    ids.tagFormSourceCsv = elStub({ checked: true });
    await t.handleSaveTagCategory();
    assert.equal(captured.onboarding_optional, true,
        'handleSaveTagCategory doit envoyer onboarding_optional au create');
}

console.log('OK — contrat délégation ↔ handlers préférences respecté');
