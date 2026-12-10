#!/usr/bin/env node
// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

/**
 * Test autonome (Node >= 18, aucune dépendance) de la MODALE de retour
 * manuel du centre de mises à jour — modules/updates-center.js
 * (_ensureRollbackModal / _openRollbackModal / rollbackCenterSubject).
 *
 * Le contrat éprouvé est le « jamais de cul-de-sac » (Review Focus 4) :
 * une décision BLOQUANTE ({backdrop:'static', keyboard:false} — pas de
 * croix ni d'Échap) doit rester TOUJOURS sortable — tout refus du backend
 * (409 sans point conservé, moteur occupé…) s'affiche DANS la modale et
 * RÉACTIVE les deux boutons : confirmable OU annulable.
 *
 * Pattern des autres scripts .mjs : chargement par eval indirect des
 * modules à globales, avec un stub DOM minimal (les fonctions du module
 * ne touchent le DOM qu'à l'appel). Le module déclare ses fonctions au
 * premier niveau : elles deviennent des globales ; ses variables d'état
 * (let) restent internes à l'eval — un greffon __ucSeed (appendu au
 * MÊME eval, donc dans la portée des let) les pose pour le test.
 *
 * Couvert aussi : le badge navbar « mise à jour disponible » suit la
 * sonde (affiché → retiré quand la mise à jour n'est plus disponible —
 * plus jamais one-shot, revue finale ; 503 → silencieux, état inchangé).
 *
 * Usage : node frontend/tests/updates-center-modal.mjs
 */
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';

// ===== Stub DOM minimal =====

const registry = {}; // document.getElementById

function makeElement(id) {
    const el = {
        id: id || '',
        tagName: 'div',
        className: '',
        tabIndex: 0,
        textContent: '',
        innerHTML: '',
        disabled: false,
        onclick: null,
        children: [],
        _classes: new Set(),
        _attrs: {},
        _byId: {},
        style: {},
        classList: {
            add(...cls) { cls.forEach((c) => el._classes.add(c)); },
            remove(...cls) { cls.forEach((c) => el._classes.delete(c)); },
            contains(c) { return el._classes.has(c); },
            toggle(c) {
                if (el._classes.has(c)) el._classes.delete(c);
                else el._classes.add(c);
            },
        },
        setAttribute(k, v) { el._attrs[k] = String(v); },
        getAttribute(k) { return el._attrs[k] ?? null; },
        appendChild(child) {
            el.children.push(child);
            if (child && child.id) el._byId[child.id] = child;
            return child;
        },
        removeChild(child) {
            const i = el.children.indexOf(child);
            if (i >= 0) el.children.splice(i, 1);
            return child;
        },
        get childElementCount() { return el.children.length; },
        get firstChild() { return el.children[0] || null; },
        // Les ids interrogés par le module existent dans SON template :
        // le stub les crée paresseusement, l'assertion porte sur le
        // COMPORTEMENT du module (textes, classes, boutons), pas sur le
        // HTML qu'il injecte.
        querySelector(sel) {
            const m = /^#([A-Za-z][\w-]*)$/.exec(sel);
            if (!m) return null;
            if (!el._byId[m[1]]) el._byId[m[1]] = makeElement(m[1]);
            return el._byId[m[1]];
        },
    };
    return el;
}

globalThis.document = {
    getElementById(id_) { return registry[id_] || null; },
    createElement() { return makeElement(''); },
    body: makeElement('body'),
};
const bodyAppend = globalThis.document.body.appendChild
    .bind(globalThis.document.body);
globalThis.document.body.appendChild = function (child) {
    if (child && child.id) registry[child.id] = child;
    return bodyAppend(child);
};

// ===== Stubs des globales consommées par updates-center.js =====

const modalInstances = new Map(); // élément → instance
let modalShowCount = 0;
globalThis.bootstrap = {
    Modal: {
        getOrCreateInstance(el, opts) {
            let inst = modalInstances.get(el);
            if (!inst) {
                inst = {
                    opts: null,
                    shown: false,
                    show() { inst.shown = true; modalShowCount += 1; },
                    hide() { inst.shown = false; },
                };
                modalInstances.set(el, inst);
            }
            if (opts) inst.opts = opts; // options du PREMIER create (le
            // module repasse les siennes à chaque ouverture)
            return inst;
        },
    },
};

globalThis.escapeHtml = (s) => String(s).replace(/[&<>"']/g, (c) => (
    { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
globalThis.escapeAttr = globalThis.escapeHtml;
// Stub minimal de hubIcon (admin-hub.js — sprite lucide vendored) : le
// shell cockpit des modales (uc-modal) l'appelle à la construction ; le
// harnais n'a ni DOM réel ni admin-hub, seule la shape du SVG compte.
globalThis.hubIcon = (name, extraClass) => '<svg class="hub-icon'
    + (extraClass ? ' ' + extraClass : '') + '" data-icon="' + name + '"></svg>';
globalThis.parseUTCDate = (iso) => {
    if (iso === null || iso === undefined || iso === '') return null;
    const d = new Date(iso);
    return Number.isNaN(d.getTime()) ? null : d;
};

const toasts = [];
globalThis.showToast = (title, body, tone) => toasts.push({ title, body, tone });

const watchCalls = [];
globalThis.watchJob = (view, handlers) => {
    watchCalls.push({ view, handlers });
    return Promise.resolve();
};

// api : comportements en file (resolve / reject / deferred).
let apiBehavior = [];
const apiCalls = [];
globalThis.api = {
    rollbackAppUpdate: async function (slug) {
        apiCalls.push({ fn: 'rollbackAppUpdate', slug });
        const next = apiBehavior.shift() || { resolve: {} };
        if (next.deferred) {
            return new Promise((resolve, reject) => {
                next.settle = (err, val) => (err ? reject(err) : resolve(val));
            });
        }
        if (next.reject) throw next.reject;
        return next.resolve;
    },
};

// ===== Chargement des modules (eval indirect → globales) =====

const modulesDir = join(dirname(fileURLToPath(import.meta.url)),
    '..', 'public', 'js', 'modules');
const modelSrc = readFileSync(join(modulesDir, 'updates-model.js'), 'utf8');
const centerSrc = readFileSync(join(modulesDir, 'updates-center.js'), 'utf8');

// Le greffon est appendu au MÊME eval que updates-center.js : il voit les
// liaisons `let` internes (état du module) et les expose au test.
(0, eval)(modelSrc);
(0, eval)(centerSrc + `
;globalThis.__ucTest = { rollbackCenterSubject, _openRollbackModal,
    initSystemUpdateBadge, applySystemUpdateBadge,
    showSystemUpdateBadgeDot, removeSystemUpdateBadgeDot };
;globalThis.__ucSeed = function (patch) {
    if ('ucRollback' in patch) ucRollback = patch.ucRollback;
    if ('ucStatus' in patch) ucStatus = patch.ucStatus;
    if ('ucRowsBySlug' in patch) ucRowsBySlug = patch.ucRowsBySlug;
    if ('ucJobs' in patch) ucJobs = patch.ucJobs;
};`);

const { rollbackCenterSubject, _openRollbackModal,
        initSystemUpdateBadge, applySystemUpdateBadge,
        showSystemUpdateBadgeDot, removeSystemUpdateBadgeDot } = globalThis.__ucTest;
const __ucSeed = globalThis.__ucSeed;
assert.equal(typeof _openRollbackModal, 'function',
    '_openRollbackModal doit être une fonction après chargement du module');
assert.equal(typeof rollbackCenterSubject, 'function',
    'rollbackCenterSubject doit être une fonction après chargement du module');
assert.equal(typeof initSystemUpdateBadge, 'function',
    'initSystemUpdateBadge doit être une fonction après chargement du module');

// ===== Accès à la modale de test =====

function modalEl() { return registry['updatesRollbackModal']; }
function parts() {
    const el = modalEl();
    return {
        el,
        instance: modalInstances.get(el),
        title: el.querySelector('#updatesRollbackTitle'),
        target: el.querySelector('#updatesRollbackTarget'),
        text: el.querySelector('#updatesRollbackText'),
        error: el.querySelector('#updatesRollbackError'),
        confirm: el.querySelector('#updatesRollbackConfirm'),
        cancel: el.querySelector('#updatesRollbackCancel'),
    };
}

// Texte EXACT de la spec §13 (épinglé aussi dans updates-center.mjs —
// X = la version courante du composant).
const CONFIRM_X = '3.126.1';
const CONFIRM_EXACT = "la base et la configuration reviennent à l'état d'avant "
    + 'la mise à jour ' + CONFIRM_X
    + ' ; ce qui a été écrit depuis est perdu ; indisponibilité ~1-2 min';
// Le 202 du Hub : UpdateJobView kind=rollback rendu par le backend.
const RB_VIEW = { id: '20261209-093500-rollback-hub-cc42', kind: 'rollback',
                  subject: 'hub', state: 'queued', terminal: false };

function resetState() {
    apiBehavior = [];
    apiCalls.length = 0;
    toasts.length = 0;
    watchCalls.length = 0;
    __ucSeed({
        ucRollback: { hub: { can_rollback: true, rollback_target: '3.125.0' } },
        ucStatus: { meta: { name: 'POULIDOR', version: CONFIRM_X,
                            version_target: '3.127.0' } },
        ucRowsBySlug: {},
        ucJobs: [],
    });
}

// ===== 1. Ouverture : décision BLOQUANTE, texte §13, boutons actifs =====

resetState();
rollbackCenterSubject('hub');

{
    const p = parts();
    assert.ok(p.el, 'la modale est créée dans le document');
    assert.equal(p.instance.shown, true, 'la modale est montrée');
    // Décision bloquante : pas de croix, pas d'Échap, pas de clic extérieur.
    assert.deepEqual(p.instance.opts, { backdrop: 'static', keyboard: false },
        'modale statique (décision bloquante — pattern admin-app-deploy)');
    assert.equal(p.title.textContent, 'Retour arrière — le Hub');
    // Le texte EXACT de la spec §13, dans la modale.
    assert.equal(p.text.textContent, CONFIRM_EXACT,
        'texte de confirmation §13 exact dans la modale');
    assert.equal(p.target.textContent, 'Version restaurée : v3.125.0.');
    // Les DEUX boutons du footer sont actifs à l'ouverture.
    assert.equal(p.confirm.disabled, false);
    assert.equal(p.cancel.disabled, false);
    assert.equal(p.error.classList.contains('d-none'), true,
        'pas d\'erreur à l\'ouverture');
    assert.equal(apiCalls.length, 0, 'aucun appel tant que non confirmé');
}

// ===== 2. Annuler : la porte de sortie non destructive, toujours =====

{
    const p = parts();
    p.cancel.onclick();
    assert.equal(p.instance.shown, false,
        'Annuler ferme la modale statique (annulable, jamais coincé)');
    assert.equal(apiCalls.length, 0, 'Annuler ne soumet rien');
}

// ===== 3. Refus du backend : erreur DANS la modale, boutons RÉACTIVÉS =====

resetState();
rollbackCenterSubject('hub');
{
    const p = parts();
    apiBehavior.push({ reject: new Error(
        'Aucun point de restauration conservé pour ce sujet : le retour '
        + 'manuel n\'est pas possible.') });
    await p.confirm.onclick(); // le handler est async : on attend sa fin
    // L'erreur s'affiche DANS la modale (verbatim du backend).
    assert.equal(p.error.textContent,
        'Aucun point de restauration conservé pour ce sujet : le retour '
        + 'manuel n\'est pas possible.',
        'le message du backend est affiché dans la modale');
    assert.equal(p.error.classList.contains('d-none'), false,
        'la boîte d\'erreur est visible');
    // Jamais de cul-de-sac : les deux boutons sont RÉACTIVÉS.
    assert.equal(p.confirm.disabled, false, 'Confirmer réactivé après refus');
    assert.equal(p.cancel.disabled, false, 'Annuler réactivé après refus');
    // La modale n'a PAS été fermée par le refus.
    assert.equal(p.instance.shown, true,
        'le refus ne ferme pas la modale (l\'admin garde la main)');
    assert.equal(watchCalls.length, 0,
        'aucun suivi lancé sur un refus');
    // …et la sortie reste possible : Annuler marche après l'échec.
    p.cancel.onclick();
    assert.equal(p.instance.shown, false, 'annulable après un refus');
}

// ===== 4. Pendant le vol : boutons désactivés (anti double-clic) =====

resetState();
rollbackCenterSubject('hub');
{
    const p = parts();
    const deferredBehavior = { deferred: true };
    apiBehavior.push(deferredBehavior);
    const flight = p.confirm.onclick();
    assert.equal(p.confirm.disabled, true,
        'Confirmer désactivé pendant la soumission');
    assert.equal(p.cancel.disabled, true,
        'Annuler désactivé pendant la soumission');
    deferredBehavior.settle(null, RB_VIEW); // résolution 202 (vue miroir)
    await flight;
    assert.equal(p.instance.shown, false, '202 ferme la modale');
    assert.equal(toasts.length, 1, 'un toast annonce la restauration lancée');
    assert.equal(watchCalls.length, 1, 'le suivi du job est lancé');
    assert.equal(watchCalls[0].view.kind, 'rollback',
        'la vue suivie est le job kind=rollback rendu par le Hub');
    assert.equal(apiCalls.length, 1, 'une seule soumission');
    assert.equal(apiCalls[0].slug, 'hub', 'la soumission parle du sujet hub');
}

// ===== 5. Réouverture : état propre (erreur masquée, boutons actifs) =====

{
    const p = parts();
    _openRollbackModal('hub', 'le Hub', CONFIRM_X, '3.125.0');
    assert.equal(p.instance.shown, true, 'réouverte');
    // L'erreur d'une tentative précédente est MASQUÉE (le texte reste —
    // sobre, invisible, remplacé au refus suivant — la boîte ne doit
    // jamais réapparaître toute seule).
    assert.equal(p.error.classList.contains('d-none'), true,
        'l\'erreur d\'une précédente tentative est masquée à la réouverture');
    assert.equal(p.confirm.disabled, false);
    assert.equal(p.cancel.disabled, false);
    assert.equal(p.text.textContent, CONFIRM_EXACT);
}

// ===== 6. Garde : pas d'indice fiable → pas de modale =====

resetState();
__ucSeed({ ucRollback: { hub: { can_rollback: false, rollback_target: null } } });
{
    const showsBefore = modalShowCount;
    rollbackCenterSubject('hub');
    assert.equal(modalShowCount, showsBefore,
        'can_rollback à false : aucune modale montrée (l\'UI n\'invente '
        + 'pas un retour)');
    assert.equal(apiCalls.length, 0);
}

// ===== 7. Badge navbar : le point suit la sonde (plus jamais one-shot) =====
// (revue finale : le point orange survit à la mise à jour qu'il annonçait)

// Sha shape RÉELLE du moteur (cf. test_hub_update_status_passthrough) :
// meta.update_available OU components[*].update_available.
const STATUS_AVAILABLE = {
    service: 'ok', checked_at: '2026-12-09T09:00:00+00:00',
    meta: { name: 'POULIDOR', version: '3.126.0', version_target: '3.127.0',
            update_available: true },
    components: {},
};
const STATUS_UP_TO_DATE = {
    service: 'ok', checked_at: '2026-12-09T09:00:00+00:00',
    meta: { name: 'POULIDOR', version: '3.127.0', update_available: false },
    components: {},
};
const STATUS_COMPONENT_ONLY = {
    service: 'ok', checked_at: '2026-12-09T09:00:00+00:00',
    meta: { name: 'POULIDOR', version: '3.127.0', update_available: false },
    components: { HUB_base: { name: 'HUB_base', version: '3.126.0',
                              update_available: true } },
};

const SLOT_ID = 'systemUpdateBadgeSlot';
registry[SLOT_ID] = makeElement(SLOT_ID);
const slot = registry[SLOT_ID];
globalThis.currentUser = { is_admin: true };
globalThis.api.token = 'jeton-de-test';
let statusQueue = [];
globalThis.api.getUpdatesStatus = async function () {
    const next = statusQueue.shift();
    if (next && next.throw) throw next.throw;
    return next;
};

// Disponible → point orange injecté, slot visible.
statusQueue = [STATUS_AVAILABLE];
await initSystemUpdateBadge();
assert.equal(slot.childElementCount, 1, 'MAJ disponible : point orange injecté');
assert.equal(slot.classList.contains('d-none'), false, 'slot visible');
// Idempotent : deux sondes positives n'empilent pas deux points.
showSystemUpdateBadgeDot();
assert.equal(slot.childElementCount, 1, 'une seule pastille (jamais empilée)');

// Plus disponible → le point est RETIRÉ, slot vide masqué (one-shot corrigé).
statusQueue = [STATUS_UP_TO_DATE];
await initSystemUpdateBadge();
assert.equal(slot.childElementCount, 0,
    'plus de MAJ : le point est retiré (badge one-shot corrigé)');
assert.equal(slot.classList.contains('d-none'), true, 'slot vide masqué');

// Un composant du socle suffit à le remonter.
statusQueue = [STATUS_COMPONENT_ONLY];
await initSystemUpdateBadge();
assert.equal(slot.childElementCount, 1,
    'composant du socle concerné : le point remonte');

// 503 (sonde échouée) : silencieux — l'état affiché reste le dernier connu.
statusQueue = [{ throw: new Error('503 Statut du parc indisponible') }];
await initSystemUpdateBadge();
assert.equal(slot.childElementCount, 1,
    'sonde échouée : badge silencieux, état inchangé');
assert.equal(slot.classList.contains('d-none'), false);

// Repli direct : donnée absente/malformée → retiré (l'UI n'invente pas).
applySystemUpdateBadge(null);
assert.equal(slot.childElementCount, 0, 'statut illisible → point retiré');
removeSystemUpdateBadgeDot(); // idempotent sans crash
assert.equal(slot.childElementCount, 0);

console.log('updates-center-modal.mjs : tout est vert (modale statique §13, '
    + 'erreur DANS la modale + boutons réactivés — pas de cul-de-sac, '
    + 'annulable, anti double-clic, réouverture propre, garde can_rollback, '
    + 'badge navbar suit la sonde — plus jamais one-shot)');
