#!/usr/bin/env node
// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

/**
 * Test autonome (Node >= 18, aucune dépendance) des fonctions PURES du
 * centre de mises à jour (livraison 4, tâche 6) — modules/updates-model.js.
 *
 * Couvert : rollbackConfirmText (texte EXACT de la confirmation du retour
 * manuel, spec §13), mapRollbackStatus (can_rollback/rollback_target),
 * jobKindLabel (libellé kind/mode), appUpdateRows (construction des lignes
 * de la liste des apps + mapping badge/état), historyRows (historique du
 * miroir), jobVerdictMessage (verdict → message/ton du panneau de suivi),
 * stepTimings (durées par étape du JSON timings, spec §15) + mapJobView
 * (timings/versions portés vers le bandeau).
 *
 * Usage : node frontend/tests/updates-center.mjs
 */
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';

// --- Chargement du module frontend (script à globales, pas un module ESM) ---
const modulePath = join(
    dirname(fileURLToPath(import.meta.url)),
    '..', 'public', 'js', 'modules', 'updates-model.js'
);

(0, eval)(
    readFileSync(modulePath, 'utf8')
    + `
;globalThis.__updatesCenterTest = { rollbackConfirmText, mapRollbackStatus,
    jobKindLabel, appUpdateRows, historyRows, jobVerdictMessage,
    mapJobView, pollShouldRun, stepTimings, semverGt, checkStale };`
);
const t = globalThis.__updatesCenterTest;
for (const [name, fn] of Object.entries(t)) {
    assert.equal(typeof fn, 'function', name + ' doit être une fonction après chargement du module');
}

// --- Chargement du module front du centre (script à globales) ---
// updates-center.js porte loadUpdatesCenter (le rechargement du centre) ;
// chargé après updates-model.js dont il consomme les fonctions pures.
const centerModulePath = join(
    dirname(fileURLToPath(import.meta.url)),
    '..', 'public', 'js', 'modules', 'updates-center.js'
);

(0, eval)(
    readFileSync(centerModulePath, 'utf8')
    + `
;globalThis.__updatesCenterLoad = { loadUpdatesCenter,
    setLoadInFlight: (v) => { ucLoadInFlight = v; } };`
);
const uc = globalThis.__updatesCenterLoad;

// ===== rollbackConfirmText : le texte EXACT de la spec §13 =====
//
// « la base et la configuration reviennent à l'état d'avant la mise à jour X ;
//   ce qui a été écrit depuis est perdu ; indisponibilité ~1-2 min »
// X = la version courante du composant (la cible de la mise à jour annulée).

const EXACT_X = '3.126.1';
const EXACT = "la base et la configuration reviennent à l'état d'avant la mise à jour "
    + EXACT_X + ' ; ce qui a été écrit depuis est perdu ; indisponibilité ~1-2 min';
assert.equal(t.rollbackConfirmText(EXACT_X), EXACT, 'texte de confirmation exact (spec §13, épinglé caractère par caractère)');
assert.ok(t.rollbackConfirmText(EXACT_X).startsWith("la base et la configuration reviennent à l'état d'avant la mise à jour 3.126.1 ;"));
assert.ok(t.rollbackConfirmText(EXACT_X).endsWith('indisponibilité ~1-2 min'));
// Version absente : jamais « undefined »/« null » dans le texte, squelette inchangé.
assert.equal(t.rollbackConfirmText(null), EXACT.replace(EXACT_X, 'inconnue'));
assert.equal(t.rollbackConfirmText(undefined), EXACT.replace(EXACT_X, 'inconnue'));
assert.equal(t.rollbackConfirmText(''), EXACT.replace(EXACT_X, 'inconnue'));
// Version avec préfixe v : rendue telle quelle (l'UI n'invente pas).
assert.ok(t.rollbackConfirmText('v2.1.0').includes('la mise à jour v2.1.0 ;'));

// ===== mapRollbackStatus : GET /updates/apps/{slug} → modèle front =====

assert.deepEqual(
    t.mapRollbackStatus({ can_rollback: true, rollback_target: '3.125.0' }),
    { canRollback: true, rollbackTarget: '3.125.0' }
);
assert.deepEqual(
    t.mapRollbackStatus({ can_rollback: false, rollback_target: null }),
    { canRollback: false, rollbackTarget: null }
);
// Installation (pas de version d'origine) : can_rollback vrai mais cible absente.
assert.deepEqual(
    t.mapRollbackStatus({ can_rollback: true, rollback_target: null }),
    { canRollback: true, rollbackTarget: null }
);
// Vue dégénérée : jamais de crash.
assert.deepEqual(t.mapRollbackStatus(null), { canRollback: false, rollbackTarget: null });
assert.deepEqual(t.mapRollbackStatus(undefined), { canRollback: false, rollbackTarget: null });
assert.deepEqual(t.mapRollbackStatus('nimportequoi'), { canRollback: false, rollbackTarget: null });

// ===== jobKindLabel : kind/mode → libellé français =====

assert.equal(t.jobKindLabel('app', 'update'), 'Mise à jour');
assert.equal(t.jobKindLabel('app', null), 'Mise à jour');
assert.equal(t.jobKindLabel('app', 'install'), 'Installation');
assert.equal(t.jobKindLabel('hub', null), 'Mise à jour du Hub');
assert.equal(t.jobKindLabel('rollback', null), 'Retour arrière');
assert.equal(t.jobKindLabel(undefined, undefined), 'Mise à jour');

// ===== appUpdateRows : construction des lignes de la liste des apps =====

function fiche(overrides) {
    return Object.assign({
        slug: 'x', name: 'X', version: '1.0.0',
        is_active: true, approval_status: 'approved',
        is_workshop: false, is_unmanaged: false, is_remote: false,
    }, overrides);
}

const apps = [
    fiche({ slug: 'alpha', name: 'Alpha', version: '1.0.0' }),
    fiche({ slug: 'bravo', name: 'Bravo', version: '2.0.0', is_workshop: true }),
    fiche({ slug: 'charlie', name: 'Charlie', version: '3.0.0', is_unmanaged: true }),
    fiche({ slug: 'delta', name: 'Delta', version: '4.0.0', is_remote: true }),
    fiche({ slug: 'echo', name: 'Echo', version: '5.0.0', approval_status: 'pending' }),
    fiche({ slug: 'fox', name: 'Fox', version: '6.0.0', is_active: false }),
];
const jobs = [
    { id: 'j1', kind: 'app', subject: 'alpha', state: 'running', step: 'switch',
      terminal: false, mode: 'update', verdict: null },
    { id: 'j2', kind: 'app', subject: 'bravo', state: 'blocked_host_step',
      terminal: false, remedy: 'sudo ./install.sh' },
    { id: 'j3', kind: 'app', subject: 'golf', state: 'succeeded', terminal: true,
      mode: 'update', verdict: { reason: 'updated', from_version: '0.9.0', to_version: '1.0.0' } },
];
const checks = {
    alpha: { update_available: true, current_version: '1.0.0', latest_version: '1.1.0' },
    charlie: { update_available: false },
};
const rollback = {
    alpha: { can_rollback: true, rollback_target: '0.9.9' },
    delta: { can_rollback: false, rollback_target: null },
};

const rows = t.appUpdateRows(apps, jobs, checks, rollback);
// echo (pending) et fox (inactive) sont exclus ; golf (job sans fiche) aussi.
assert.equal(rows.length, 4, 'les apps actives et approuvées seulement');
assert.ok(rows.every(r => ['alpha', 'bravo', 'charlie', 'delta'].includes(r.slug)));
// Tri alphabétique par nom.
assert.deepEqual(rows.map(r => r.slug), ['alpha', 'bravo', 'charlie', 'delta']);

const bySlug = {};
rows.forEach(r => { bySlug[r.slug] = r; });

// Job actif `running` : il PRIME sur le check GitHub — badge « En cours »,
// pas de bouton (anti double-soumission), indice de retour conservé.
assert.equal(bySlug.alpha.state.key, 'running');
assert.equal(bySlug.alpha.state.label, 'En cours');
assert.equal(bySlug.alpha.state.cls, 'bg-primary');
assert.equal(bySlug.alpha.updatable, false);
assert.equal(bySlug.alpha.canRollback, true);
assert.equal(bySlug.alpha.rollbackTarget, '0.9.9');
assert.equal(bySlug.alpha.currentVersion, '1.0.0');
// Pas de plan exposé par le job actif : la cible retombe sur le check
// GitHub (priorité plan > check — ce que le moteur installe fait foi).
assert.equal(bySlug.alpha.targetVersion, '1.1.0');

// Job actif `blocked_host_step` : « Étape hôte requise ».
assert.equal(bySlug.bravo.state.key, 'host');
assert.equal(bySlug.bravo.state.label, 'Étape hôte requise');
assert.equal(bySlug.bravo.state.cls, 'bg-warning text-dark');
assert.equal(bySlug.bravo.updatable, false);

// Fiche non gérée : badge « Non gérée », pas de mise à jour possible.
assert.equal(bySlug.charlie.state.key, 'unmanaged');
assert.equal(bySlug.charlie.state.label, 'Non gérée');
assert.equal(bySlug.charlie.updatable, false);
// check update_available=false sur une non gérée : le badge fiche prime quand même.
assert.equal(bySlug.charlie.state.key, 'unmanaged');

// Fiche distante : badge « Distante », pas de mise à jour possible.
assert.equal(bySlug.delta.state.key, 'remote');
assert.equal(bySlug.delta.state.label, 'Distante');
assert.equal(bySlug.delta.updatable, false);
assert.equal(bySlug.delta.canRollback, false);

// Atelier (bravo est AUSSI atelier mais son job actif prime) : sans job,
// le badge fiche « En atelier » s'applique.
const wsRows = t.appUpdateRows([fiche({ slug: 'ws', name: 'Ws', is_workshop: true })], [], {}, {});
assert.equal(wsRows[0].state.key, 'workshop');
assert.equal(wsRows[0].state.label, 'En atelier');
assert.equal(wsRows[0].state.cls, 'bg-info');
assert.equal(wsRows[0].updatable, false);

// App gérée, check « à mettre à jour » : badge warning + version → cible.
const updRows = t.appUpdateRows(
    [fiche({ slug: 'alpha', name: 'Alpha', version: '1.0.0' })],
    [], checks, {});
assert.equal(updRows[0].state.key, 'update');
assert.equal(updRows[0].state.label, 'À mettre à jour');
assert.equal(updRows[0].state.cls, 'bg-warning text-dark');
assert.equal(updRows[0].currentVersion, '1.0.0');
assert.equal(updRows[0].targetVersion, '1.1.0');
assert.equal(updRows[0].updatable, true);

// App gérée, check « à jour ».
const okRows = t.appUpdateRows(
    [fiche({ slug: 'alpha', name: 'Alpha', version: '1.0.0' })],
    [], { alpha: { update_available: false, latest_version: '1.0.0' } }, {});
assert.equal(okRows[0].state.key, 'ok');
assert.equal(okRows[0].state.label, 'À jour');
assert.equal(okRows[0].state.cls, 'bg-success');

// Check absent (sweep pas encore passé) : état inconnu, sobre, jamais un badge inventé.
const unkRows = t.appUpdateRows([fiche({ slug: 'alpha', name: 'Alpha' })], [], {}, {});
assert.equal(unkRows[0].state.key, 'unknown');
assert.equal(unkRows[0].state.label, 'État inconnu');
assert.ok(typeof unkRows[0].state.cls === 'string' && unkRows[0].state.cls.length > 0);
assert.equal(unkRows[0].targetVersion, null);

// La version courante d'une app mise à jour vient du miroir (verdict du
// dernier job réussi) quand elle est plus fraîche que la fiche.
const golfRows = t.appUpdateRows(
    [fiche({ slug: 'golf', name: 'Golf', version: '0.5.0' })], jobs, {}, {});
assert.equal(golfRows[0].currentVersion, '1.0.0', 'verdict to_version du miroir prime sur la fiche');

// Deux jobs réussis pour le même sujet : la liste miroir est triée du plus
// récent au plus ancien — la version courante est celle du job réussi LE
// PLUS RÉCENT (le plus ancien est périmé après plusieurs mises à jour).
const twoSucceeded = t.appUpdateRows(
    [fiche({ slug: 'golf', name: 'Golf', version: '0.5.0' })],
    [
        { id: 'j-recent', kind: 'app', subject: 'golf', state: 'succeeded',
          terminal: true, mode: 'update',
          verdict: { reason: 'updated', from_version: '1.0.0', to_version: '2.0.0' } },
        { id: 'j-ancien', kind: 'app', subject: 'golf', state: 'succeeded',
          terminal: true, mode: 'update',
          verdict: { reason: 'updated', from_version: '0.5.0', to_version: '1.0.0' } },
    ], {}, {});
assert.equal(twoSucceeded[0].currentVersion, '2.0.0',
    'deux jobs réussis : le plus RÉCENT de la fenêtre miroir fait foi (jamais le plus ancien)');
assert.equal(twoSucceeded[0].canRollback, false);

// Entrées dégénérées : rien ne casse.
assert.deepEqual(t.appUpdateRows([], [], {}, {}), []);
assert.deepEqual(t.appUpdateRows(null, null, null, null), []);
const weird = t.appUpdateRows([fiche({ slug: 'alpha' })], [{ subject: 'alpha', state: null, terminal: true }], null, null);
assert.equal(weird.length, 1);
assert.equal(weird[0].state.key, 'unknown');

// ===== historyRows : historique des jobs terminaux du miroir =====

const histJobs = [
    { id: 'a', kind: 'app', subject: 'alpha', state: 'succeeded', terminal: true,
      mode: 'update', created_at: '2026-12-09T09:00:00', finished_at: '2026-12-09T09:02:00',
      versions: { from: '1.0.0', to: '1.1.0' }, verdict: { reason: 'updated' } },
    { id: 'b', kind: 'hub', subject: 'hub', state: 'failed', terminal: true,
      created_at: '2026-12-09T08:00:00', finished_at: '2026-12-09T08:10:00' },
    { id: 'c', kind: 'rollback', subject: 'alpha', state: 'rolled_back', terminal: true },
    { id: 'e', kind: 'app', subject: 'bravo', state: 'succeeded', terminal: true,
      mode: 'install', created_at: '2026-12-08T10:00:00', finished_at: null },
    { id: 'd', kind: 'app', subject: 'alpha', state: 'running', terminal: false },
];
const hist = t.historyRows(histJobs);
assert.equal(hist.length, 4, 'les jobs terminaux seulement, ordre reçu conservé (récent d\'abord)');
assert.deepEqual(hist.map(r => r.id), ['a', 'b', 'c', 'e']);

const hA = hist[0];
assert.equal(hA.kindLabel, 'Mise à jour');
assert.equal(hA.subject, 'alpha');
assert.equal(hA.stateLabel, 'Réussie');
assert.equal(hA.stateClass, 'bg-success');
assert.equal(hA.fromVersion, '1.0.0');
assert.equal(hA.toVersion, '1.1.0');
assert.equal(hA.durationSec, 120);

const hB = hist[1];
assert.equal(hB.kindLabel, 'Mise à jour du Hub');
assert.equal(hB.subject, 'hub');
assert.equal(hB.stateLabel, 'Échec');
assert.equal(hB.stateClass, 'bg-danger');
assert.equal(hB.durationSec, 600);
assert.equal(hB.fromVersion, null);

assert.equal(hist[2].kindLabel, 'Retour arrière');
assert.equal(hist[2].stateLabel, 'Retour arrière effectué');

// Installation : kindLabel dédié ; durée absente (finished_at null) → null.
assert.equal(hist[3].kindLabel, 'Installation');
assert.equal(hist[3].durationSec, null);

// Entrées dégénérées : rien ne casse.
assert.deepEqual(t.historyRows([]), []);
assert.deepEqual(t.historyRows(null), []);
assert.deepEqual(t.historyRows([{ id: 'z', state: null, terminal: true }]).length, 1);

// ===== stepTimings : durées par étape du JSON timings (spec §15) =====
// « les six étapes avec état et durée » — UpdateJobView expose le JSON du
// miroir tel quel ; la fonction pure le traduit en lignes affichables.

const STEP_SECS = t.stepTimings({ prechecks: 3.0, fetch: 4.2, build: 61.0 });
assert.deepEqual(STEP_SECS.map(r => r.key), ['prechecks', 'fetch', 'build'],
    'l\'ordre des clés (ordre d\'exécution côté moteur) est conservé');
assert.deepEqual(STEP_SECS.map(r => r.label),
    ['Contrôles', 'Récupération', 'Construction'], 'étapes traduites');
assert.equal(STEP_SECS[0].sec, 3.0);
assert.equal(STEP_SECS[2].sec, 61.0);
// Étape inconnue du vocabulaire : label brut, jamais un crash.
const unknownStep = t.stepTimings({ etope_inconnue: 2 });
assert.equal(unknownStep[0].label, 'etope_inconnue');

// Forme timestamps {started, finished} ISO : durée déduite.
assert.deepEqual(
    t.stepTimings({ switch: { started: '2026-12-09T10:00:00Z',
                              finished: '2026-12-09T10:01:30Z' } }),
    [{ key: 'switch', label: 'Bascule', sec: 90 }]);

// Dégradation sobre : valeurs illisibles écartées, jamais un « NaN s ».
assert.deepEqual(t.stepTimings({ a: 0, b: -4, c: 'x', d: null,
                                 e: { started: 'bof' }, f: NaN }), [{ key: 'a', label: 'a', sec: 0 }],
    'seules les valeurs exploitables restent (0 s inclus)');
assert.deepEqual(t.stepTimings({}), []);
assert.deepEqual(t.stepTimings(null), []);
assert.deepEqual(t.stepTimings(undefined), []);
assert.deepEqual(t.stepTimings([1, 2]), []);
assert.deepEqual(t.stepTimings('nimportequoi'), []);

// ===== jobVerdictMessage : verdict → {title, body, tone} du panneau =====
// (l'affichage local du panneau de suivi ; les notifications admins sont
// celles du backend — UserMessage + SSE — jamais dupliquées ici)

const okMsg = t.jobVerdictMessage({ state: 'succeeded', kind: 'app', subject: 'alpha',
    verdict: { reason: 'updated', from_version: '1.0.0', to_version: '1.1.0' } });
assert.equal(okMsg.tone, 'success');
assert.ok(okMsg.body.includes('alpha'));
assert.ok(okMsg.body.includes('1.1.0'));

const hubMsg = t.jobVerdictMessage({ state: 'succeeded', kind: 'hub', subject: 'hub',
    verdict: { reason: 'updated', to_version: '3.127.0' } });
assert.equal(hubMsg.tone, 'success');
assert.ok(hubMsg.body.toLowerCase().includes('hub'));

const koMsg = t.jobVerdictMessage({ state: 'failed', kind: 'app', subject: 'alpha', remedy: 'voir les logs' });
assert.equal(koMsg.tone, 'danger');
assert.ok(koMsg.body.includes('voir les logs'), 'le remède est répété dans le corps');

const rbMsg = t.jobVerdictMessage({ state: 'rolled_back', kind: 'app', subject: 'alpha',
    verdict: { from_version: '1.0.0' } });
assert.equal(rbMsg.tone, 'danger');
assert.ok(rbMsg.body.includes('retour arrière'));
assert.ok(rbMsg.body.includes('1.0.0'), 'la version restaurée est citée');

const rbfMsg = t.jobVerdictMessage({ state: 'rollback_failed', kind: 'app', subject: 'alpha' });
assert.equal(rbfMsg.tone, 'danger');
assert.ok(rbfMsg.body.length > 0);

const cancelMsg = t.jobVerdictMessage({ state: 'cancelled', kind: 'app', subject: 'alpha' });
assert.equal(cancelMsg.tone, 'info');
assert.ok(cancelMsg.body.includes('annul'));

const hostMsg = t.jobVerdictMessage({ state: 'blocked_host_step', kind: 'app', subject: 'alpha',
    remedy: 'sudo ./install.sh' });
assert.equal(hostMsg.tone, 'warning');
assert.ok(hostMsg.body.includes('sudo ./install.sh'));

// Job non terminal : pas de verdict à afficher → null.
assert.equal(t.jobVerdictMessage({ state: 'running', kind: 'app', subject: 'alpha' }), null);
assert.equal(t.jobVerdictMessage(null), null);
assert.equal(t.jobVerdictMessage(undefined), null);

// ===== Garde de non-régression : le socle livraison 3 reste chargé =====
assert.equal(t.pollShouldRun('visible', 0), true);
assert.equal(t.mapJobView({ id: 'x', state: 'running', subject: 'alpha' }).stateClass, 'bg-primary');
// mapJobView porte timings/versions vers le bandeau de suivi (§15) —
// dict illisible → null (dégradation sobre côté ucRenderWatch).
assert.deepEqual(
    t.mapJobView({ id: 'x', state: 'running', subject: 'alpha',
                   timings: { fetch: 4.2 } }).timings, { fetch: 4.2 });
assert.equal(t.mapJobView({ id: 'x', state: 'running' }).timings, null);
assert.deepEqual(t.mapJobView({ id: 'x', state: 'running', timings: [] }).timings, null);

// ===== semverGt : comparaison semver PURE (jamais de levée) =====
//
// true si a > b, false si a <= b, null si incomparable (composant non
// numérique — pré-release, suffixe, vide — ou valeur non string). Les
// composants manquants sont padés à 0 (« 2 » vaut « 2.0.0 »).

assert.equal(t.semverGt('1.1.0', '1.0.0'), true, 'major supérieur');
assert.equal(t.semverGt('1.2.0', '1.1.9'), true, 'minor supérieur');
assert.equal(t.semverGt('1.0.1', '1.0.0'), true, 'patch supérieur');
assert.equal(t.semverGt('1.0.0', '1.0.0'), false, 'égale');
assert.equal(t.semverGt('0.9.0', '1.0.0'), false, 'inférieure');
assert.equal(t.semverGt('1.0', '1.0.0'), false, 'pad 0 : « 1.0 » vaut « 1.0.0 »');
assert.equal(t.semverGt('2', '1.9.9'), true, 'pad 0 : « 2 » vaut « 2.0.0 »');
assert.equal(t.semverGt('1.0.0-rc.1', '1.0.0'), null,
    'pré-release : composant non numérique → incomparable (null)');
assert.equal(t.semverGt('abc', '1.0.0'), null);
assert.equal(t.semverGt(null, '1.0.0'), null);
assert.equal(t.semverGt('1.0.0', undefined), null);
assert.equal(t.semverGt('1.0.0', '1.0.0-extra'), null);

// ===== checkStale : un check périmé est ignoré (miroir fait foi) =====
//
// Un check porte fetched_at (horodatage du check backend) ; si un job
// RÉUSSI du sujet a été mis à jour APRÈS ce check, la version courante
// a changé depuis : le check est périmé, l'UI ne doit rien en déduire.

const STALE_AT = '2026-12-09T10:00:00+00:00';
const staleProbe = { update_available: true, latest_version: '1.1.0',
                     source: 'tag', fetched_at: STALE_AT };

assert.equal(t.checkStale(staleProbe, []), false,
    'aucun job : le check n\'est pas périmé');
assert.equal(t.checkStale(staleProbe,
    [{ state: 'succeeded', terminal: true, updated_at: '2026-12-09T09:00:00' }]),
    false, 'job réussi ANTÉRIEUR au check : pas périmé');
assert.equal(t.checkStale(staleProbe,
    [{ state: 'succeeded', terminal: true, updated_at: '2026-12-10T08:00:00' }]),
    true, 'job réussi POSTÉRIEUR au check : périmé');
assert.equal(t.checkStale(staleProbe,
    [{ state: 'failed', terminal: true, updated_at: '2026-12-10T08:00:00' }]),
    false, 'job en échec postérieur : le check reste valable (rien n\'a changé)');
assert.equal(t.checkStale(staleProbe,
    [{ state: 'running', terminal: false, updated_at: '2026-12-10T08:00:00' }]),
    false, 'job actif (non réussi) : pas de péremption');
assert.equal(t.checkStale(staleProbe,
    [{ state: 'succeeded', terminal: true }]), false,
    'job réussi sans updated_at : pas de preuve de péremption');
assert.equal(t.checkStale({ update_available: true }, []), false,
    'check sans fetched_at : jamais jugé périmé');
assert.equal(t.checkStale(null, null), false, 'entrées dégénérées : pas périmé');

// I1 (revue T2+T3) — MÉLANGE AWARE/NAÏF : fetched_at d'un check est
// TOUJOURS offset-aware (apps_health sérialise « +00:00 » ; checked_at
// du démon porte l'offset local) tandis que updated_at du MIROIR est
// NAÏF UTC (le tzinfo est délesté à la sérialisation). Date.parse d'un
// naïf l'interprète en heure NAVIGATEUR : sans normalisation, le
// verdict de péremption dépend du fuseau — un check frais jugé périmé
// (« État inconnu » à tort pendant des heures) ou un check périmé raté
// (le défaut visé reste possible 1-2 h). Cas du ruling : fetched_at
// aware « +01:00 » (= 08:30 UTC) + job réussi naïf 10:00 UTC (> 08:30
// UTC) → le check DOIT être jugé périmé, QUELLE QUE SOIT la TZ de la
// machine (les DEUX chaînes sont normalisées UTC avant comparaison ;
// sous TZ=Asia/Kolkata ce cas était RATÉ avant la normalisation).
assert.equal(t.checkStale(
    { update_available: true, latest_version: '1.1.0', source: 'tag',
      fetched_at: '2026-12-10T09:30:00+01:00' },
    [{ state: 'succeeded', terminal: true,
       updated_at: '2026-12-10T10:00:00' }]),
    true, 'aware +01:00 (= 08:30 UTC) + job naïf UTC 10:00 : périmé — verdict indépendant de la TZ');

// ===== Gardes appUpdateRows : jamais de badge/bouton vers une cible ≤ courante =====

// Garde downgrade (source tag/release) : latest 0.9.0 < current 1.0.0 —
// le check suit aveuglément update_available (défaut C3) : interdit.
const dgRows = t.appUpdateRows(
    [fiche({ slug: 'alpha', name: 'Alpha', version: '1.0.0' })],
    [],
    { alpha: { update_available: true, latest_version: '0.9.0', source: 'tag',
               fetched_at: STALE_AT } },
    {});
assert.equal(dgRows[0].state.key, 'unknown',
    'downgrade prouvé (tag ≤ courant) : état inconnu, jamais le badge');
assert.notEqual(dgRows[0].state.key, 'update');
assert.equal(dgRows[0].targetVersion, null,
    'pas de cible vers une version antérieure');
assert.equal(dgRows[0].currentVersion, '1.0.0');

// Check périmé : fetched_at 2026-12-09, job réussi du sujet updated_at
// 2026-12-10 (la fiche a été re-versionnée hors centre) → ignoré.
const staleRows = t.appUpdateRows(
    [fiche({ slug: 'alpha', name: 'Alpha', version: '1.0.0' })],
    [{ id: 'j9', kind: 'app', subject: 'alpha', state: 'succeeded',
       terminal: true, mode: 'update', updated_at: '2026-12-10T08:00:00',
       verdict: { reason: 'updated', from_version: '1.0.0', to_version: '1.0.0' } }],
    { alpha: { update_available: true, latest_version: '1.1.0', source: 'tag',
               fetched_at: STALE_AT } },
    {});
assert.equal(staleRows[0].state.key, 'unknown',
    'check périmé par un job réussi plus récent : état inconnu');
assert.equal(staleRows[0].targetVersion, null);

// source "engine" fait foi (ruling 2) : le verdict git du moteur prime
// même si la cible parait inférieure à la version de la fiche qui
// ment — badge « À mettre à jour » CONSERVÉ, cible rendue.
const engineRows = t.appUpdateRows(
    [fiche({ slug: 'alpha', name: 'Alpha', version: '1.0.0' })],
    [],
    { alpha: { update_available: true, latest_version: '0.9.0', source: 'engine',
               fetched_at: STALE_AT } },
    {});
assert.equal(engineRows[0].state.key, 'update',
    'source engine : le verdict git fait foi, badge conservé');
assert.equal(engineRows[0].state.label, 'À mettre à jour');
assert.equal(engineRows[0].targetVersion, '0.9.0');
assert.equal(engineRows[0].updatable, true);

// semverGt incomparable (pré-release côté tags) : PAS de preuve de
// downgrade → le check n'est pas ignoré (on ne déduit rien de plus).
const incomparableRows = t.appUpdateRows(
    [fiche({ slug: 'alpha', name: 'Alpha', version: '1.0.0' })],
    [],
    { alpha: { update_available: true, latest_version: '1.1.0-rc.1', source: 'tag',
               fetched_at: STALE_AT } },
    {});
assert.equal(incomparableRows[0].state.key, 'update',
    'cible incomparable : pas de downgrade PROUVÉ, le check reste');

// « À jour » (update_available false) périmé : ignoré aussi — le miroir
// fait foi dans les deux sens.
const staleOkRows = t.appUpdateRows(
    [fiche({ slug: 'alpha', name: 'Alpha', version: '2.0.0' })],
    [{ id: 'j9', kind: 'app', subject: 'alpha', state: 'succeeded',
       terminal: true, mode: 'update', updated_at: '2026-12-10T08:00:00' }],
    { alpha: { update_available: false, latest_version: '1.0.0', source: 'tag',
               fetched_at: STALE_AT } },
    {});
assert.equal(staleOkRows[0].state.key, 'unknown',
    '« à jour » périmé : ignoré (le sujet a peut-être changé depuis)');

// Check SANS fetched_at (réponse d'un Hub ancien) : aucune péremption
// jugeable — le check reste valable, comportement inchangé.
const noFetchedRows = t.appUpdateRows(
    [fiche({ slug: 'alpha', name: 'Alpha', version: '1.0.0' })],
    [],
    { alpha: { update_available: true, latest_version: '1.1.0', source: 'tag' } },
    {});
assert.equal(noFetchedRows[0].state.key, 'update',
    'sans fetched_at : pas de péremption jugable, check inchangé');
assert.equal(noFetchedRows[0].targetVersion, '1.1.0');

// ===== loadUpdatesCenter : Promesse sur TOUS les chemins (early return inclus) =====
//
// Le rechargement post-verdict (ucFinishWatch) chaîne .then/.catch sur le
// retour de loadUpdatesCenter. Contrat épinglé (livraison 5, T4) : chaque
// appel rend une Promise — un retour undefined casserait la chaîne en
// TypeError et sauterait silencieusement le rechargement.
assert.equal(typeof uc.loadUpdatesCenter, 'function',
    'loadUpdatesCenter doit être une fonction après chargement du module');

// Chemin early-return (chargement déjà en cours, ucLoadInFlight) :
// Promise résolue — jamais un undefined sans .catch.
uc.setLoadInFlight(true);
const early = uc.loadUpdatesCenter(false);
assert.ok(early instanceof Promise,
    'early return → une Promise (avec .catch), jamais undefined');
assert.equal(typeof early.catch, 'function',
    'le retour du early return porte .catch (chaînable par ucFinishWatch)');

// Chemin nominal : la promesse reste chaînable (le harnais n'a ni api ni
// DOM — rejet attendu, avalé explicitement pour l'assertion de contrat).
// Revue T4 : remettre le drapeau à false, sinon cet appel reprend le
// early-return (garde L74) et n'exerce jamais le chemin nominal.
uc.setLoadInFlight(false);
const nominal = uc.loadUpdatesCenter(false)
    .catch(function () { /* harnais sans api : rejet attendu */ });
assert.ok(nominal instanceof Promise, 'appel nominal → une Promise');

console.log('updates-center.mjs : tout est vert (rollbackConfirmText exact §13, mapRollbackStatus, '
    + 'jobKindLabel, appUpdateRows, historyRows, jobVerdictMessage, stepTimings §15, '
    + 'semverGt + checkStale — gardes downgrade/périmé, engine fait foi, '
    + 'loadUpdatesCenter → Promise sur tous les chemins)');
