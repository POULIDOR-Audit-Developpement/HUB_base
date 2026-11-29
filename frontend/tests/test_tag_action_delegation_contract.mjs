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
    showTagCategoryModal, renderTagFormGroupRights,
    addGroupFormGroup, removeTagFormGroup, toggleTagFormGroupAll,
    _collectTagFormGroupRights, _applyTagFormGroupRights,
    // État module (let) : accès lecture/écriture pour hydrater les cas de test.
    get _tagFormGroupRights() { return _tagFormGroupRights; },
    set _tagFormGroupRights(v) { _tagFormGroupRights = v; },
    get _tagFormGroupRightsOriginal() { return _tagFormGroupRightsOriginal; },
    set _tagFormGroupRightsOriginal(v) { _tagFormGroupRightsOriginal = v; },
    get _tagFormGroupOptions() { return _tagFormGroupOptions; },
    set _tagFormGroupOptions(v) { _tagFormGroupOptions = v; },
    get _tagFormGroupValueOptions() { return _tagFormGroupValueOptions; },
    set _tagFormGroupValueOptions(v) { _tagFormGroupValueOptions = v; },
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

// ===== 7. Groupes concernés (modale catégorie, mode Droit) =====
{
    // Contrat index.html : la section vit dans #tagFormDroitGroup (mode Droit).
    const grpDiv = html.match(/<div[^>]*id="tagFormGroupRights"[^>]*>/);
    assert.ok(grpDiv, 'div tagFormGroupRights introuvable (section « Groupes concernés »)');
    const grpPicker = html.match(/<select[^>]*id="tagFormGroupPicker"[^>]*>/);
    assert.ok(grpPicker, 'select tagFormGroupPicker introuvable');
    assert.match(grpPicker[0], /data-action="addGroupFormGroup"/,
        'le picker doit déléguer addGroupFormGroup');
    assert.match(grpPicker[0], /data-arg1="\$el"/,
        'addGroupFormGroup(el) lit el.value : data-arg1="$el" requis');

    // Contrat du markup généré : $el en arg1, slug en arg2 (sémantique app.js).
    const modSrc = readFileSync(modulePath, 'utf8');
    const allBtn = modSrc.match(/data-action="toggleTagFormGroupAll"[^>]*data-arg1="([^"]*)"/);
    assert.ok(allBtn && allBtn[1] === '$el',
        'toggleTagFormGroupAll(el, slug) : markup généré doit passer data-arg1="$el"');
    const rmBtn = modSrc.match(/data-action="removeTagFormGroup"[^>]*data-arg1="([^"]*)"/);
    assert.ok(rmBtn && rmBtn[1] === '$el',
        'removeTagFormGroup(el, slug) : markup généré doit passer data-arg1="$el"');

    // Stubs DOM de la section groupes
    ids.tagFormGroupRights = elStub({});
    ids.tagFormGroupPicker = elStub({});

    // Rendu : chip groupe, valeurs cochées, obsolète marquée « (valeur supprimée) ».
    t._tagFormGroupOptions = [{ slug: 'test', name: 'Test', rights: {} }];
    t._tagFormGroupRights = { test: ['Nord', 'Obsolète'] };
    t._tagFormGroupRightsOriginal = { test: ['Nord', 'Obsolète'] };
    // Valeurs COURANTES de la catégorie : « Obsolète » n'en fait plus partie —
    // parse live de #tagFormValues (pas d'override du helper).
    ids.tagFormValues = elStub({ value: 'Nord\nSud' });
    t.renderTagFormGroupRights();
    assert.match(ids.tagFormGroupRights.innerHTML, /data-group="test"/,
        'chips de valeurs portant data-group="<slug>"');
    assert.match(ids.tagFormGroupRights.innerHTML, /value="Obsolète" checked/,
        'valeur persistée obsolète rendue cochée');
    assert.match(ids.tagFormGroupRights.innerHTML, /\(valeur supprimée\)/,
        'marqueur (valeur supprimée) sur la valeur obsolète');
    assert.match(ids.tagFormGroupRights.innerHTML, /data-action="toggleTagFormGroupAll"/,
        'raccourci « tout cocher » rendu');
    assert.match(ids.tagFormGroupRights.innerHTML, /data-action="removeTagFormGroup"[^>]*data-arg2="test"/,
        '✕ rendu avec le slug en data-arg2');
    assert.match(ids.tagFormGroupRights.innerHTML, /Test/,
        'nom du groupe affiché (fallback slug si absent du cache)');
    assert.match(ids.tagFormGroupPicker.innerHTML, /Lier un groupe…/,
        'picker peuplé avec les groupes non liés');

    // Lier un groupe : picker → état (aucune valeur cochée au départ)
    t._tagFormGroupOptions = [
        { slug: 'test', name: 'Test', rights: {} },
        { slug: 'autre', name: 'Autre', rights: {} },
    ];
    t.addGroupFormGroup(elStub({ value: 'autre' }));
    assert.deepEqual(t._tagFormGroupRights.autre, [],
        'addGroupFormGroup : groupe lié avec un ensemble de valeurs vide');
    assert.doesNotMatch(ids.tagFormGroupPicker.innerHTML, /value="autre"/,
        'un groupe lié ne doit plus apparaître dans le picker');

    // Détachement refusé (confirm false) : état inchangé
    const confirmCalls = [];
    globalThis.window = { confirm: m => { confirmCalls.push(m); return false; } };
    t.removeTagFormGroup(elStub({}), 'test');
    assert.equal(confirmCalls.length, 1, 'confirm requis si valeurs persistées');
    assert.ok(t._tagFormGroupRights.test, 'refus de confirm → état inchangé');

    // Détachement accepté : groupe retiré de l'état
    globalThis.window = { confirm: () => true };
    t.removeTagFormGroup(elStub({}), 'test');
    assert.ok(!('test' in t._tagFormGroupRights), 'confirm accepté → groupe retiré');

    // Groupe jamais persisté (lié pendant cette édition) : pas de confirm
    let confirmCount = 0;
    globalThis.window = { confirm: () => { confirmCount++; return true; } };
    t.removeTagFormGroup(elStub({}), 'autre');
    assert.equal(confirmCount, 0, 'pas de confirm pour un groupe sans valeurs persistées');
    delete globalThis.window;

    // Badge d'attribution : suffixe « · M groupes » seulement si M > 0.
    const badgeContainer = elStub({});
    globalThis.document.getElementById = id => id === 'adminUserTagsTable' ? badgeContainer : ids[id] ?? null;
    t.renderTagCategoriesTable([{ slug: 'zz-droit', label: 'ZZ Droit', is_multiple: true,
        primary_enabled: false, is_active: true, assignment: 'admin', values: ['Nord'],
        apps: [], in_use: { users: 0, groups: 2 } }]);
    assert.match(badgeContainer.innerHTML, /2 groupes/, 'badge : suffixe « · 2 groupes »');
    t.renderTagCategoriesTable([{ slug: 'zz-droit', label: 'ZZ Droit', is_multiple: true,
        primary_enabled: false, is_active: true, assignment: 'admin', values: ['Nord'],
        apps: [], in_use: { users: 0, groups: 0 } }]);
    assert.doesNotMatch(badgeContainer.innerHTML, /groupe/, 'badge : pas de suffixe quand 0 groupe');

    // Échec getUserGroups : la modale s'ouvre quand même (fail-soft).
    // Stubs DOM de la modale (ids touchés par showTagCategoryModal).
    ids.tagModalTitle = elStub({});
    ids.tagFormValuesGroup = elStub({});
    ids.tagFormSourceAppGroup = elStub({});
    ids.tagFormTableColGroup = elStub({});
    globalThis.api = {
        getUserGroups: async () => { throw new Error('boom'); },
        getAllApps: async () => [],
        getTagCategories: async () => ({ categories: [{ slug: 'zz-droit', label: 'ZZ Droit',
            is_multiple: true, assignment: 'admin', values: ['Nord'], apps: [] }] }),
    };
    globalThis.bootstrap = { Modal: class { show() {} hide() {} } };
    await t.showTagCategoryModal('zz-droit');
    assert.deepEqual(t._tagFormGroupOptions, [], 'échec getUserGroups → options vides, pas de crash');
    assert.deepEqual(t._tagFormGroupRights, {}, 'état groupes réinitialisé à l\'ouverture');
    assert.match(ids.tagFormGroupRights.innerHTML, /Aucun groupe lié/, 'état vide affiché');
}

// ===== 8. Orchestration save : diff groupes → PATCH droits =====
{
    const calls = [];
    globalThis.api = {
        getUserGroups: async () => [],
        updateUserGroup: async (slug, data) => { calls.push([slug, data]); return data; },
        getTagCategories: async () => ({ categories: [] }),
        createTagCategory: async p => p,
        updateTagCategory: async (slug, data) => data,
        getAllApps: async () => [],
        getUsersWithTags: async () => [],
    };

    // Cas détachement : zz-droit retiré des droits du groupe, les AUTRES
    // catégories (« autre-droit ») préservées — remplacement complet construit
    // depuis group.rights courant.
    t._tagFormGroupOptions = [{ slug: 'test', name: 'Test',
        rights: { 'autre-droit': ['x'], 'zz-droit': ['Nord', 'Obsolète'] } }];
    t._tagFormGroupRightsOriginal = { test: ['Nord', 'Obsolète'] };
    t._tagFormGroupRights = {};
    const r1 = await t._applyTagFormGroupRights('zz-droit');
    assert.equal(r1.applied, 1);
    assert.deepEqual(r1.failed, []);
    assert.deepEqual(calls[0], ['test', { rights: { 'autre-droit': ['x'] } }],
        'zz-droit retiré, autre-droit préservé');

    // Cas obsolète conservé : une modification des valeurs ne purge JAMAIS les
    // valeurs persistées absentes de la catégorie (Review Focus 1).
    calls.length = 0;
    t._tagFormGroupRights = { test: ['Nord', 'Obsolète', 'Sud'] };
    const r2 = await t._applyTagFormGroupRights('zz-droit');
    assert.equal(r2.applied, 1);
    assert.deepEqual(calls[0][1].rights,
        { 'autre-droit': ['x'], 'zz-droit': ['Nord', 'Obsolète', 'Sud'] },
        'valeurs obsolètes persistées conservées dans le payload');

    // Aucun changement (même ensemble, ordre différent) → aucun appel.
    calls.length = 0;
    t._tagFormGroupRightsOriginal = { test: ['Nord', 'Obsolète', 'Sud'] };
    t._tagFormGroupRights = { test: ['Obsolète', 'Nord', 'Sud'] };
    const r3 = await t._applyTagFormGroupRights('zz-droit');
    assert.equal(r3.applied, 0, 'même ensemble → pas de PATCH');
    assert.deepEqual(calls, []);

    // Groupe lié sans valeur → bloqué AVANT toute écriture.
    calls.length = 0;
    t._tagFormGroupRights = { test: [] };
    const r4 = await t._applyTagFormGroupRights('zz-droit');
    assert.equal(r4.applied, 0);
    assert.equal(r4.blocked, 'Test', 'blocked nominatif (nom du groupe, pas le slug)');
    assert.deepEqual(calls, []);

    // Échec PATCH isolé → failed NOMINATIF, le groupe suivant continue.
    calls.length = 0;
    globalThis.api.updateUserGroup = async (slug) => {
        if (slug === 'a') throw new Error('500');
        calls.push(slug); return {};
    };
    t._tagFormGroupOptions = [{ slug: 'a', name: 'A', rights: {} }, { slug: 'b', name: 'B', rights: {} }];
    t._tagFormGroupRightsOriginal = {};
    t._tagFormGroupRights = { a: ['x'], b: ['y'] };
    const r5 = await t._applyTagFormGroupRights('zz-droit');
    assert.deepEqual(r5.failed, ['A'], 'échec collecté sous le NOM du groupe');
    assert.ok(calls.includes('b'), 'le groupe suivant est quand même traité');
    assert.equal(r5.applied, 1);

    // Save : groupe lié sans valeur → bloqué AVANT api.getTagCategories()
    // (aucune écriture : catégorie non créée, groupe non modifié).
    let tagCatsCalls = 0, catWrites = 0, groupWrites = 0, lastToast = '';
    const prevToast = globalThis.showToast;
    globalThis.showToast = msg => { lastToast = String(msg); };
    globalThis.api = {
        getTagCategories: async () => { tagCatsCalls++; return { categories: [] }; },
        createTagCategory: async p => { catWrites++; return p; },
        updateTagCategory: async () => { catWrites++; return {}; },
        updateUserGroup: async () => { groupWrites++; return {}; },
        getAllApps: async () => [],
        getUsersWithTags: async () => [],
    };
    t._tagFormGroupOptions = [{ slug: 'test', name: 'Test', rights: {} }];
    t._tagFormGroupRights = { test: [] };
    t._tagFormGroupRightsOriginal = {};
    ids.tagFormLabel = elStub({ value: 'Blocage sans valeur' });
    ids.tagFormIsMultiple = elStub({ checked: false });
    ids.tagFormPrimaryEnabled = elStub({ checked: false });
    ids.tagFormOnboardingOptional = elStub({ checked: false });
    ids.tagFormSourceM2m = elStub({ checked: false });
    ids.tagFormSourceApp = elStub({ value: '' });
    ids.tagFormValues = elStub({ value: 'Nord' });
    ids.tagFormAssignment = elStub({ value: 'admin' });
    await t.handleSaveTagCategory();
    assert.equal(tagCatsCalls, 0, 'validation précoce : aucun appel getTagCategories');
    assert.equal(catWrites, 0, 'catégorie non créée');
    assert.equal(groupWrites, 0, 'aucun appel updateUserGroup');
    assert.match(lastToast, /Test/, 'toast nominatif (nom du groupe)');

    // Save nominal : catégorie créée PUIS groupes appliqués (PATCH droits) —
    // slug fraîchement créé utilisé, droits construits depuis group.rights.
    calls.length = 0;
    globalThis.api.createTagCategory = async p => { catWrites++; return p; };
    globalThis.api.updateUserGroup = async (slug, data) => { calls.push([slug, data]); return data; };
    t._tagFormGroupRights = { test: ['Nord'] };
    ids.tagFormLabel = elStub({ value: 'Droit Groupes' });
    await t.handleSaveTagCategory();
    assert.equal(catWrites, 1, 'catégorie créée');
    assert.deepEqual(calls, [['test', { rights: { 'droit-groupes': ['Nord'] } }]],
        'groupes appliqués APRÈS le succès catégorie, avec les autres droits du groupe');
    globalThis.showToast = prevToast;

    // api.getUserGroups() en échec + save catégorie : OK sans appel groupe
    // (Review Focus 4 — la modale catégorie reste fonctionnelle).
    let updateCatCalls = 0, updateGroupCalls = 0;
    globalThis.api = {
        getUserGroups: async () => { throw new Error('boom'); },
        getAllApps: async () => [],
        getTagCategories: async () => ({ categories: [{ slug: 'zz-droit', label: 'ZZ Droit',
            is_multiple: true, assignment: 'admin', values: ['Nord'], apps: [],
            in_use: { users: 0, groups: 1 } }] }),
        updateTagCategory: async (slug, data) => { updateCatCalls++; return data; },
        updateUserGroup: async () => { updateGroupCalls++; return {}; },
        getUsersWithTags: async () => [],
    };
    await t.showTagCategoryModal('zz-droit'); // réutilise les stubs DOM de la section 7
    assert.deepEqual(t._tagFormGroupOptions, [], 'échec getUserGroups → options vides');
    ids.tagFormLabel = elStub({ value: 'ZZ Droit' });
    ids.tagFormValues = elStub({ value: 'Nord' });
    ids.tagFormAssignment = elStub({ value: 'admin' });
    ids.tagFormIsMultiple = elStub({ checked: true });
    ids.tagFormPrimaryEnabled = elStub({ checked: false });
    ids.tagFormOnboardingOptional = elStub({ checked: false });
    ids.tagFormSourceM2m = elStub({ checked: false });
    await t.handleSaveTagCategory();
    assert.equal(updateCatCalls, 1, 'catégorie sauvegardée malgré l\'échec getUserGroups');
    assert.equal(updateGroupCalls, 0, 'aucun appel updateUserGroup (aucun groupe lié)');
}

console.log('OK — contrat délégation ↔ handlers préférences respecté');
