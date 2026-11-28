// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

/**
 * Atelier (workshop) — bloc d'état + actions sur les cartes de la vue santé.
 * Contrat .workshop.env (hubctl v0.6.1) : WS_REF @ WS_COMMIT + version.
 * La modal de progression (openWorkshopModal) est définie dans ce module
 * et partagée par les 4 opérations (pattern admin-app-deploy.js).
 */
window._workshopStates = window._workshopStates || {};

async function loadWorkshopStates(slugs) {
    // Charge en parallèle l'état atelier de chaque slug. Les cartes ne rendent
    // PLUS le bloc au chargement (panneau fermé par défaut) : ici on remplit
    // le chip du footer + le panneau caché (#workshop-panel-<slug>).
    var results = await Promise.all(slugs.map(function(slug) {
        return api.getWorkshopState(slug).then(function(st) { return [slug, st]; })
            .catch(function() { return [slug, null]; });
    }));
    results.forEach(function(pair) {
        var slug = pair[0];
        var state = pair[1];
        window._workshopStates[slug] = state;
        _fillWorkshopChip(slug, state);
        var panel = document.getElementById('workshop-panel-' + slug);
        if (panel) panel.innerHTML = state ? renderWorkshopBlockInner(slug, state) : '';
        // Filtre « atelier actif » : tenir l'attribut data-ws de la carte à jour
        var col = document.querySelector('#appsHealthGrid > [data-slug="' + slug + '"]');
        if (col) {
            col.setAttribute('data-ws', (state && state.exists) ? '1' : '0');
            if (typeof _applyHealthFilters === 'function' && _healthFilterWs) _applyHealthFilters();
        }
    });
}

// Chip compact dans le footer de carte :
//  - atelier actif        → « Atelier » (indigo) title ref@commit ;
//  - pas d'atelier, git OK → « + Atelier » (neutre) pour garder l'accès création ;
//  - pas de remote git     → « Git » (neutre) pour garder l'accès configuration.
// Contenu du chip atelier (footer de carte), selon l'état :
//  - atelier actif        → « Atelier » (indigo) title ref@commit ;
//  - pas d'atelier, git OK → « + Atelier » (neutre) pour garder l'accès création ;
//  - pas de remote git     → « Git » (neutre) pour garder l'accès configuration.
// Fabrique partagée : _fillWorkshopChip (maj à la volée, opérations atelier)
// ET renderAppCard (apps-health.js) qui rend le chip directement depuis le
// payload /apps/health agrégé (app.workshop) — un seul rendu, plus de vagues.
// state inconnu (null) → placeholder « + Atelier » (largeur réservée).
function _workshopChipInner(slug, state) {
    if (state && state.exists) {
        var ref = state.ws_ref || '?';
        var commit = (state.ws_commit || '').slice(0, 8) || '?';
        return '<button data-action="toggleAtelierPanel" data-arg1="' + escapeHtml(slug) + '"'
            + ' title="Atelier actif (contrat .workshop.env) : ' + escapeHtml(ref) + ' @ ' + escapeHtml(commit) + ' — cliquer pour déplier"'
            + ' style="display:inline-block;font-size:8.5px;font-weight:700;background:#eef2ff;color:#4338ca;'
            + 'border:0;border-radius:5px;padding:2px 6px;cursor:pointer;">Atelier</button>';
    }
    if (state && state.git_ok) {
        return '<button data-action="toggleAtelierPanel" data-arg1="' + escapeHtml(slug) + '"'
            + ' title="Aucun atelier — cliquer pour créer (clone de DB, la prod n\'est pas touchée)"'
            + ' style="display:inline-block;font-size:8.5px;font-weight:600;background:#f1f5f9;color:#64748b;'
            + 'border:0;border-radius:5px;padding:2px 6px;cursor:pointer;">+ Atelier</button>';
    }
    if (state) {
        return '<button data-action="toggleAtelierPanel" data-arg1="' + escapeHtml(slug) + '"'
            + ' title="Pas de remote git configuré — cliquer pour configurer"'
            + ' style="display:inline-block;font-size:8.5px;font-weight:600;background:#f1f5f9;color:#64748b;'
            + 'border:0;border-radius:5px;padding:2px 6px;cursor:pointer;">Git</button>';
    }
    return '+ Atelier';
}

function _fillWorkshopChip(slug, state) {
    var chip = document.getElementById('ws-chip-' + slug);
    if (!chip) return;
    // Slot réservé : la carte rend un placeholder caché (visibility:hidden,
    // largeur « + Atelier ») pour la stabilité du layout — ici on le remplit
    // via la fabrique et on le rend visible (plus de display:none).
    chip.innerHTML = _workshopChipInner(slug, state);
    chip.style.visibility = state ? '' : 'hidden';
}

// Ouvre/ferme le panneau atelier sous la carte (fermé par défaut).
// Fallback : si le panneau est vide (états pas encore chargés), recharge l'état.
async function toggleAtelierPanel(slug) {
    var panel = document.getElementById('workshop-panel-' + slug);
    if (!panel) return;
    if (panel.style.display !== 'none') { panel.style.display = 'none'; return; }
    panel.style.display = '';
    if (!panel.innerHTML.trim()) {
        var st = window._workshopStates[slug];
        if (!st) {
            try { st = await api.getWorkshopState(slug); window._workshopStates[slug] = st; }
            catch (e) { st = null; }
            _fillWorkshopChip(slug, st);
        }
        if (st) panel.innerHTML = renderWorkshopBlockInner(slug, st);
    }
}

function _renderGitConfigButton(slug) {
    return '<button data-action="showGitConfigModal" data-arg1="' + escapeHtml(slug) + '"'
        + ' class="btn btn-sm btn-outline-secondary py-0 px-2" style="font-size:11px;"'
        + ' title="Renseigner l\'URL du dépôt git (HTTPS) pour activer l\'atelier">'
        + 'Configurer le dépôt git</button>';
}

function renderWorkshopBlockInner(slug, state) {
    if (!state.exists) {
        if (!state.git_ok) return _renderGitConfigButton(slug);
        return '<button data-action="createWorkshopUI" data-arg1="' + escapeHtml(slug) + '"'
            + ' class="btn btn-sm btn-outline-secondary py-0 px-2" style="font-size:11px;">'
            + 'Créer l\'atelier</button>';
    }
    var ref = state.ws_ref || '?';
    var commit = (state.ws_commit || '').slice(0, 8) || '?';
    var version = state.version ? ' · ' + escapeHtml(state.version) : '';
    var busy = state.active_operation ? ' disabled' : '';
    // Sans remote git (cas dégénéré, ex. canari) : maj/ship impossibles —
    // boutons désactivés avec explication, seule la suppression reste active.
    var noGit = state.git_ok ? '' : ' disabled title="Impossible : cette app n\'a pas de repo git avec remote origin"';
    var noGitNote = state.git_ok ? '' :
        '<div class="text-muted" style="font-size:10px;">Sans remote git : mise à jour et déploiement indisponibles.</div>'
        + _renderGitConfigButton(slug);
    return '<span class="badge text-bg-secondary" title="Atelier actif (contrat .workshop.env) : '
        + escapeHtml(ref) + ' @ ' + escapeHtml(commit) + escapeHtml(version) + '"'
        + ' style="display:block;max-width:100%;overflow:hidden;text-overflow:ellipsis;margin:0 0 4px;">'
        + 'Atelier : ' + escapeHtml(ref) + ' @ ' + escapeHtml(commit) + version + '</span>'
        + noGitNote
        + '<div style="display:flex;gap:5px;margin-top:4px;">'
        + '<button data-action="updateWorkshopUI" data-arg1="' + escapeHtml(slug) + '"' + busy + noGit
        + ' class="btn btn-sm btn-outline-primary py-0" aria-label="Mettre à jour l\'atelier"'
        + ' style="width:28px;height:24px;display:inline-flex;align-items:center;justify-content:center;font-size:12px;padding:0;"'
        + ' title="Mettre à jour : récupérer origin/main et rebuild l\'atelier (clone de DB)"><i class="bi bi-arrow-repeat"></i></button>'
        + '<button data-action="shipWorkshopUI" data-arg1="' + escapeHtml(slug) + '"' + busy + noGit
        + ' class="btn btn-sm btn-outline-success py-0" aria-label="Déployer en prod"'
        + ' style="width:28px;height:24px;display:inline-flex;align-items:center;justify-content:center;font-size:12px;padding:0;"'
        + ' title="Déployer en prod : origin/main validé en atelier, puis suppression de l\'atelier"><i class="bi bi-rocket-takeoff"></i></button>'
        + '<button data-action="removeWorkshopUI" data-arg1="' + escapeHtml(slug) + '"' + busy
        + ' class="btn btn-sm btn-outline-danger py-0" aria-label="Supprimer l\'atelier"'
        + ' style="width:28px;height:24px;display:inline-flex;align-items:center;justify-content:center;font-size:12px;padding:0;"'
        + ' title="Supprimer l\'atelier (down -v : conteneurs + volume cloné)"><i class="bi bi-trash"></i></button>'
        + '</div>';
}

async function createWorkshopUI(slug) {
    if (!confirm('Créer l\'atelier de ' + slug + ' ?\n(clone de la DB de prod + 2e instance sur ports dédiés)')) return;
    await _triggerWorkshopOp(slug, 'create');
}

async function updateWorkshopUI(slug) {
    if (!confirm('Mettre à jour l\'atelier de ' + slug + ' sur origin/main ?\n(git fetch + rebuild — les migrations rejouent sur le clone de DB, la prod n\'est pas touchée)')) return;
    await _triggerWorkshopOp(slug, 'update');
}

async function shipWorkshopUI(slug) {
    var st = window._workshopStates[slug] || {};
    var commit = (st.ws_commit || '').slice(0, 8) || '?';
    if (!confirm('Déployer en production ?\n\nCommit testé en atelier : ' + commit
        + '\nLa prod passera sur origin/main @ ' + commit
        + ' et l\'atelier sera SUPPRIMÉ après un déploiement réussi.')) return;
    await _triggerWorkshopOp(slug, 'ship');
}

async function removeWorkshopUI(slug) {
    if (!confirm('Supprimer l\'atelier de ' + slug + ' ?\n\nATTENTION : down -v — conteneurs ET volume de DB cloné supprimés (la prod n\'est pas touchée).')) return;
    await _triggerWorkshopOp(slug, 'remove');
}

async function _triggerWorkshopOp(slug, operation, ref) {
    try {
        var result;
        if (operation === 'create') result = await api.createWorkshop(slug, ref);
        else if (operation === 'update') result = await api.updateWorkshop(slug, ref);
        else if (operation === 'ship') result = await api.shipWorkshop(slug);
        else result = await api.removeWorkshop(slug);
        openWorkshopModal(slug, operation, result.operation_id);
    } catch (error) {
        showToast('Atelier', error.message, 'danger');
    }
}

// ─── Modal de progression (pattern admin-app-deploy.js) ───────────────

var WORKSHOP_STEPS = {
    create: [
        { key: 'allocate', label: 'Ports + subnet atelier' },
        { key: 'clone-db', label: 'Clone de la DB de prod' },
        { key: 'build', label: 'Build de l\'atelier' },
        { key: 'up', label: 'Démarrage de l\'atelier' },
        { key: 'health', label: 'Santé de l\'atelier' }
    ],
    update: [
        { key: 'fetch', label: 'git fetch origin' },
        { key: 'checkout', label: 'Checkout du commit' },
        { key: 'build', label: 'Rebuild de l\'atelier' },
        { key: 'up', label: 'Redémarrage de l\'atelier' },
        { key: 'health', label: 'Santé de l\'atelier' }
    ],
    ship: [
        { key: 'guards', label: 'Garde-fous (atelier sain, commit testé)' },
        { key: 'build', label: 'Build prod' },
        { key: 'up', label: 'Démarrage prod' },
        { key: 'health', label: 'Santé prod' },
        { key: 'cleanup', label: 'Suppression de l\'atelier' }
    ],
    remove: [
        { key: 'down', label: 'down -v (conteneurs + volume cloné)' },
        { key: 'cleanup', label: 'Suppression de la config' }
    ]
};
var WORKSHOP_POLL_MS = 2000;
var WORKSHOP_MAX_WAIT_MS = 20 * 60 * 1000;
var WORKSHOP_POLL_MAX_ERRORS = 5;
var WORKSHOP_LABELS = {
    create: 'Création de l\'atelier', update: 'Mise à jour de l\'atelier',
    ship: 'Déploiement en production', remove: 'Suppression de l\'atelier'
};
var _workshopPollTimer = null;
var _workshopPollErrors = 0;
// Slug de l'opération atelier suivie — closeWorkshopModal lève l'activité
// App Santé correspondante même si le timer a déjà été arrêté (succès/échec).
var _workshopPollSlug = null;

function _renderWorkshopSteps(steps, current, status) {
    var idx = -1;
    for (var i = 0; i < steps.length; i++) {
        if (steps[i].key === current) { idx = i; break; }
    }
    if (status === 'success') idx = steps.length;
    var html = '<div class="mb-2">';
    steps.forEach(function(step, i) {
        var icon = '<span>○</span>';
        if (status === 'failed' && i === idx) icon = '<span class="text-danger">✗</span>';
        else if (i < idx) icon = '<span class="text-success">✓</span>';
        else if (i === idx) icon = '<span class="spinner-border spinner-border-sm"></span>';
        html += '<div>' + icon + ' ' + escapeHtml(step.label) + '</div>';
    });
    return html + '</div>';
}

function _renderWorkshopBody(slug, operation, payload) {
    var steps = WORKSHOP_STEPS[operation] || [];
    var cur = payload && payload.current;
    var html = '<h6>' + escapeHtml(slug) + ' — ' + WORKSHOP_LABELS[operation] + '</h6>';
    if (!cur) return html + '<div class="text-muted">Aucune opération en cours.</div>';
    html += _renderWorkshopSteps(steps, cur.current_step, cur.status);
    if (cur.status === 'failed') {
        html += '<div class="alert alert-danger py-1">Opération échouée — détails dans les logs ci-dessous.</div>';
    } else if (cur.status === 'success') {
        html += '<div class="alert alert-success py-1">Opération réussie.</div>';
    }
    if (cur.logs) {
        html += '<pre class="bg-dark text-light p-2" style="max-height:260px;overflow:auto;font-size:11px;">'
            + escapeHtml(cur.logs) + '</pre>';
    }
    return html;
}

function closeWorkshopModal() {
    if (_workshopPollTimer) { clearInterval(_workshopPollTimer); _workshopPollTimer = null; }
    // Fermer le modal est un chemin de sortie de l'opération : lève le bandeau
    // d'activité de la vignette (apps-health.js) quoi qu'il arrive.
    if (_workshopPollSlug && typeof window.AppHealthActivity === 'object') {
        window.AppHealthActivity.clear(_workshopPollSlug);
        _workshopPollSlug = null;
    }
    var m = document.getElementById('appsHealthModal');
    if (m) m.remove();
}

function openWorkshopModal(slug, operation, operationId) {
    var title = WORKSHOP_LABELS[operation] || 'Atelier';
    var modal = _showModal(title, '<div class="text-center"><span class="spinner-border"></span></div>');
    var startedAt = Date.now();
    if (_workshopPollTimer) clearInterval(_workshopPollTimer);
    _workshopPollErrors = 0;
    // Suivi du slug pour closeWorkshopModal (levée du bandeau App Santé).
    _workshopPollSlug = slug;
    _workshopPollTimer = setInterval(async function() {
        if (!document.getElementById('appsHealthModal')) {
            clearInterval(_workshopPollTimer);
            _workshopPollTimer = null;
            // Modal disparu (fermé autrement) : la vignette ne doit pas
            // garder un bandeau d'activité orphelin.
            if (typeof window.AppHealthActivity === 'object') window.AppHealthActivity.clear(slug);
            return;
        }
        try {
            var payload = await api.getWorkshopStatus(slug);
            _workshopPollErrors = 0;
            var cur = payload && payload.current;
            var body = _renderWorkshopBody(slug, operation, payload);
            var bodyEl = modal.querySelector('.modal-body');
            if (bodyEl) bodyEl.innerHTML = body + '<button class="btn btn-sm btn-secondary" data-action="closeWorkshopModal">Fermer</button>';
            if (cur && (cur.status === 'success' || cur.status === 'failed')) {
                clearInterval(_workshopPollTimer); _workshopPollTimer = null;
                // Fin de l'opération : lève le bandeau d'activité de la vignette.
                if (typeof window.AppHealthActivity === 'object') window.AppHealthActivity.clear(slug);
                if (typeof loadAppsHealth === 'function') loadAppsHealth();
                if (cur.status === 'success') {
                    showToast('Atelier', WORKSHOP_LABELS[operation] + ' : succès', 'success');
                } else {
                    showToast('Atelier', WORKSHOP_LABELS[operation] + ' : échec', 'danger');
                }
            } else if (cur) {
                // Opération en cours : le bandeau d'activité de la vignette App
                // Santé suit la même progression que le modal (étape courante →
                // « n/total » + barre ; étape inconnue → sans step/total).
                if (typeof window.AppHealthActivity === 'object') {
                    var steps = WORKSHOP_STEPS[operation] || [];
                    var idx = -1;
                    for (var i = 0; i < steps.length; i++) {
                        if (steps[i].key === cur.current_step) { idx = i; break; }
                    }
                    var act = { label: (WORKSHOP_LABELS[operation] || 'Atelier') + '…' };
                    if (idx >= 0) {
                        act.detail = steps[idx].label;
                        act.step = idx + 1;
                        act.total = steps.length;
                    } else if (cur.current_step) {
                        act.detail = cur.current_step;
                    }
                    window.AppHealthActivity.set(slug, act);
                }
            }
            if (Date.now() - startedAt > WORKSHOP_MAX_WAIT_MS) {
                clearInterval(_workshopPollTimer); _workshopPollTimer = null;
                // Suivi abandonné : lève le bandeau (l'opération continue côté
                // backend mais n'est plus suivie ici).
                if (typeof window.AppHealthActivity === 'object') window.AppHealthActivity.clear(slug);
                showToast('Atelier', 'Suivi interrompu après 20 min — vérifiez le statut manuellement.', 'warning');
            }
        } catch (e) {
            _workshopPollErrors++;
            if (_workshopPollErrors >= WORKSHOP_POLL_MAX_ERRORS) {
                clearInterval(_workshopPollTimer);
                _workshopPollTimer = null;
                // Suivi arrêté faute de réponses : lève le bandeau.
                if (typeof window.AppHealthActivity === 'object') window.AppHealthActivity.clear(slug);
                showToast('Atelier', 'Erreur de suivi : ' + e.message, 'danger');
            }
        }
    }, WORKSHOP_POLL_MS);
}

// ─── Configuration du dépôt git (modale) ──────────────────────────────

async function showGitConfigModal(slug) {
    var st = window._workshopStates[slug] || {};
    var current = st.git_repo_url || '';
    var modal = _showModal('Configurer le dépôt git — ' + slug,
        '<div class="mb-2 text-muted" style="font-size:12px;">L\'URL est enregistrée dans l\'app et configurée comme remote <code>origin</code> du dépôt local (APPS/' + escapeHtml(slug) + '). SSH non supporté — utilisez HTTPS.</div>'
        + '<input type="text" class="form-control" id="gitConfigUrl" placeholder="https://github.com/org/repo.git" value="' + escapeHtml(current) + '">'
        + '<div id="gitConfigResult" class="mt-2" style="font-size:12px;"></div>'
        + '<div class="mt-3 d-flex gap-2">'
        + '<button class="btn btn-sm btn-primary" data-action="saveGitConfig" data-arg1="' + escapeHtml(slug) + '">Enregistrer et tester</button>'
        + '<button class="btn btn-sm btn-secondary" data-action="closeWorkshopModal">Fermer</button>'
        + '</div>');
    modal.querySelector('#gitConfigUrl').focus();
}

async function saveGitConfig(slug) {
    var input = document.getElementById('gitConfigUrl');
    var result = document.getElementById('gitConfigResult');
    if (!input || !result) return;
    var url = input.value.trim();
    if (!url) { result.innerHTML = '<span class="text-danger">URL requise.</span>'; return; }
    result.innerHTML = '<span class="spinner-border spinner-border-sm"></span> Test en cours…';
    try {
        var r = await api.configureGit(slug, url);
        if (r.ok) {
            result.innerHTML = '<span class="text-success">✓ ' + escapeHtml(r.message) + '</span>';
            setTimeout(function() {
                closeWorkshopModal();
                showToast('Dépôt git', 'Configuré : ' + slug, 'success');
                if (typeof loadAppsHealth === 'function') loadAppsHealth();
            }, 1200);
        } else {
            result.innerHTML = '<div class="alert alert-danger py-1 mb-0">' + escapeHtml(r.message)
                + '</div><div class="text-muted mt-1">L\'URL est enregistrée — vérifiez le token GitHub (PAT) ou l\'URL, puis réessayez.</div>';
        }
    } catch (error) {
        result.innerHTML = '<div class="alert alert-danger py-1 mb-0">' + escapeHtml(error.message) + '</div>';
    }
}
