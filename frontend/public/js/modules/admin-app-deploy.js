// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

/**
 * Hub Application — suivi des jobs du moteur de mise à jour (livraison 3,
 * tâche 12).
 *
 * Le Hub est le seul interlocuteur : soumission (POST /api/admin/updates/
 * apps/{slug}[/install]) puis suivi par le MIROIR (listUpdateJobs), jamais
 * le démon hôte. Règle front : plan puis confirmation — un job en
 * `awaiting_approval` ouvre la modale de plan (planRows + champs pour les
 * clés `missing_required`, boutons Approuver / Annuler) ; `blocked_host_step`
 * affiche le remède + « Recontrôler » ; `interrupted` propose « Reprendre » ;
 * verdict → toast. Journal `<pre>` alimenté par updateJobLog.
 *
 * Un seul suivi à la fois (_jobWatch) : poll 2 s, SUSPENDU quand l'onglet
 * est caché (pollShouldRun), plafond 2 h. Fermer la modale n'interrompt
 * rien — un toast annonce le verdict.
 */

const JOB_POLL_MS = 2000;

let _jobWatch = null; // { jobId, slug, startedAt, timer, lastState, lastStep, logStep, planOpened, onChange, onFinish, resolve }

function _badgeHtml(badge) {
    return '<span class="badge ' + badge.cls + '">' + escapeHtml(badge.label) + '</span>';
}

// ── Modale de suivi ─────────────────────────────────────────────────────────

function _ensureJobModal() {
    let modalEl = document.getElementById('updateJobModal');
    if (!modalEl) {
        modalEl = document.createElement('div');
        modalEl.className = 'modal fade';
        modalEl.id = 'updateJobModal';
        modalEl.tabIndex = -1;
        modalEl.innerHTML = `
            <div class="modal-dialog modal-lg modal-dialog-scrollable">
                <div class="modal-content">
                    <div class="modal-header">
                        <h5 class="modal-title" id="jobWatchTitle"></h5>
                        <button type="button" class="btn-close" data-bs-dismiss="modal"></button>
                    </div>
                    <div class="modal-body">
                        <div class="d-flex align-items-center mb-2" id="jobWatchStatus"></div>
                        <div id="jobWatchActions"></div>
                        <pre id="jobWatchLog" class="bg-light border rounded p-2 font-monospace mb-0"
                             style="max-height:220px;overflow:auto;font-size:.75rem"></pre>
                    </div>
                    <div class="modal-footer">
                        <span class="small text-muted me-auto">Le suivi continue si vous fermez — un toast vous préviendra.</span>
                        <button type="button" class="btn btn-secondary" data-bs-dismiss="modal">Fermer</button>
                    </div>
                </div>
            </div>`;
        document.body.appendChild(modalEl);
        // PAS de stop du polling à la fermeture : le suivi continue en fond.
    }
    return modalEl;
}

function _renderJobModal(job) {
    const modalEl = _ensureJobModal();
    modalEl.querySelector('#jobWatchTitle').textContent =
        (job.mode === 'install' ? 'Installation de ' : 'Mise à jour de ') + (job.subject || '');
    const step = stepLabel(job.step);
    modalEl.querySelector('#jobWatchStatus').innerHTML =
        _badgeHtml({ label: job.stateLabel, cls: job.stateClass })
        + (step ? '<span class="text-muted small">' + escapeHtml(step) + '</span>' : '');

    // Actions contextuelles : remède d'étape hôte, reprise d'interruption.
    let actions = '';
    if (job.state === 'blocked_host_step') {
        actions = '<div class="alert alert-warning mb-2">'
            + '<strong>Étape hôte à faire sur la machine :</strong> '
            + escapeHtml(job.remedy || 'sudo ./install.sh')
            + ' — puis recontrôlez.</div>'
            + '<button type="button" class="btn btn-warning mb-2" id="jobRecheckBtn">Recontrôler</button>';
    } else if (job.state === 'interrupted') {
        actions = '<div class="alert alert-warning mb-2">Job interrompu (redémarrage du Hub ?) — reprenez-le.</div>'
            + '<button type="button" class="btn btn-warning mb-2" id="jobResumeBtn">Reprendre</button>';
    }
    const box = modalEl.querySelector('#jobWatchActions');
    box.innerHTML = actions;
    const recheckBtn = box.querySelector('#jobRecheckBtn');
    if (recheckBtn) {
        recheckBtn.addEventListener('click', async () => {
            recheckBtn.disabled = true;
            try {
                await api.recheckUpdateJob(job.id);
                showToast('Mise à jour', 'Recontrôle lancé — le moteur poursuit.', 'info');
            } catch (e) {
                recheckBtn.disabled = false;
                showToast('Mise à jour', e.message, 'danger');
            }
        });
    }
    const resumeBtn = box.querySelector('#jobResumeBtn');
    if (resumeBtn) {
        resumeBtn.addEventListener('click', async () => {
            resumeBtn.disabled = true;
            try {
                await api.resumeUpdateJob(job.id);
                showToast('Mise à jour', 'Reprise lancée — le moteur poursuit.', 'info');
            } catch (e) {
                resumeBtn.disabled = false;
                showToast('Mise à jour', e.message, 'danger');
            }
        });
    }
}

// ── Modale de plan (awaiting_approval — plan puis confirmation) ─────────────

function _ensurePlanModal() {
    let modalEl = document.getElementById('updatePlanModal');
    if (!modalEl) {
        modalEl = document.createElement('div');
        modalEl.className = 'modal fade';
        modalEl.id = 'updatePlanModal';
        modalEl.tabIndex = -1;
        // Décision BLOQUANTE (« plan puis confirmation ») : pas de croix, pas
        // d'Échap, pas de clic extérieur — la modale ne se ferme qu'après
        // Approuver ou Annuler le job (les deux boutons du footer). La config
        // est posée EN DUR à l'instanciation (au-dessous) ET en attributs :
        // elle ne dépend ni du DOM ni d'une instanciation antérieure.
        modalEl.innerHTML = `
            <div class="modal-dialog modal-lg modal-dialog-scrollable">
                <div class="modal-content">
                    <div class="modal-header">
                        <h5 class="modal-title"><i class="bi bi-clipboard-check me-2"></i>Plan proposé par le moteur</h5>
                    </div>
                    <div class="modal-body">
                        <p class="mb-2">Aucune action n'est menée avant votre confirmation. Vérifiez le plan ci-dessous.</p>
                        <div id="updatePlanRows"></div>
                        <div id="updatePlanInputs"></div>
                    </div>
                    <div class="modal-footer">
                        <button type="button" class="btn btn-outline-danger" id="updatePlanCancel">Annuler le job</button>
                        <button type="button" class="btn btn-primary" id="updatePlanApprove">Approuver</button>
                    </div>
                </div>
            </div>`;
        document.body.appendChild(modalEl);
    }
    return modalEl;
}

function _showPlanModal(job) {
    const modalEl = _ensurePlanModal();
    const rows = planRows(job.plan);
    modalEl.querySelector('#updatePlanRows').innerHTML = rows.length
        ? '<table class="table table-sm mb-2"><tbody>' + rows.map(r =>
            '<tr><td class="text-muted" style="width:38%">' + escapeHtml(r.label)
            + '</td><td>' + escapeHtml(r.value) + '</td></tr>').join('')
            + '</tbody></table>'
        : '<p class="text-muted">Le moteur n\'expose pas de détail de plan pour ce job.</p>';

    // Un champ de saisie pour chaque clé .env à compléter (missing_required) :
    // les valeurs voyagent dans approve {values} — non secrètes (le moteur
    // refuse tout secret dans la demande). Les clés passent en contexte
    // d'ATTRIBUT (for=, id=, data-plan-key=) : escapeAttr (convention
    // utils.js — escapeHtml ne neutralise pas les guillemets).
    const missing = rows.filter(r => r.label === '.env à compléter').map(r => r.value);
    const inputsBox = modalEl.querySelector('#updatePlanInputs');
    inputsBox.innerHTML = missing.length
        ? '<div class="border rounded p-2 mb-2"><div class="fw-bold small mb-2">Clés .env à compléter :</div>'
            + missing.map(k => '<label class="form-label small mb-0" for="planInput_' + escapeAttr(k) + '">'
                + escapeHtml(k) + '</label>'
                + '<input class="form-control form-control-sm mb-2" type="text" id="planInput_'
                + escapeAttr(k) + '" data-plan-key="' + escapeAttr(k) + '">').join('')
            + '</div>'
        : '';

    const approveBtn = modalEl.querySelector('#updatePlanApprove');
    const cancelBtn = modalEl.querySelector('#updatePlanCancel');

    approveBtn.onclick = async () => {
        const values = {};
        inputsBox.querySelectorAll('input[data-plan-key]').forEach(inp => {
            if (inp.value.trim()) values[inp.getAttribute('data-plan-key')] = inp.value.trim();
        });
        approveBtn.disabled = true;
        try {
            await api.approveUpdateJob(job.id, values);
            bootstrap.Modal.getOrCreateInstance(modalEl).hide();
            showToast('Mise à jour', 'Plan approuvé — le moteur poursuit le job.', 'success');
        } catch (e) {
            approveBtn.disabled = false;
            showToast('Mise à jour', e.message, 'danger');
        }
    };
    cancelBtn.onclick = async () => {
        cancelBtn.disabled = true;
        try {
            await api.cancelUpdateJob(job.id);
            bootstrap.Modal.getOrCreateInstance(modalEl).hide();
            showToast('Mise à jour', 'Annulation demandée — le moteur arrête le job.', 'info');
        } catch (e) {
            cancelBtn.disabled = false;
            showToast('Mise à jour', e.message, 'danger');
        }
    };
    // Instanciation explicite : décision bloquante — pas d'Échap, pas de
    // clic extérieur (cf. commentaire de _ensurePlanModal).
    bootstrap.Modal.getOrCreateInstance(
        modalEl, { backdrop: 'static', keyboard: false }).show();
}

// ── Suivi (poll miroir) ─────────────────────────────────────────────────────

function _toastVerdict(slug, job, isInstall) {
    const action = isInstall ? 'Installation' : 'Mise à jour';
    if (job.isSuccess) {
        showToast(action, slug + (isInstall ? ' est installée.' : ' est à jour.'), 'success');
    } else if (job.state === 'cancelled') {
        showToast(action, slug + ' : job annulé — rien n\'a été modifié.', 'info');
    } else if (job.state === 'rolled_back') {
        showToast(action, slug + ' : échec, retour arrière effectué — l\'app est restée en ' + (job.verdict && job.verdict.from_version ? job.verdict.from_version : 'version précédente') + '.', 'danger');
    } else if (job.isFailure) {
        showToast(action, slug + ' : échec' + (job.remedy ? ' — ' + job.remedy : '') + '.', 'danger');
    }
}

function _endWatch(w, job) {
    if (_jobWatch === w) _jobWatch = null;
    if (w.timer) clearInterval(w.timer);
    if (typeof w.onFinish === 'function') {
        try { w.onFinish(job); } catch (e) { /* callback d'affichage : jamais bloquant */ }
    }
    if (w.resolve) w.resolve(job || null);
}

async function _pollJobLog(w, job) {
    // Journal incrémental du <pre> : /log seul (fix mineurs 09/12a — /events
    // ne sert qu'aux changements d'état et redondait avec le journal), lu à
    // CHAQUE tick avec le curseur next_offset ; changement d'étape → retour
    // au début du journal de la nouvelle étape, préfixé une seule fois.
    try {
        const step = job.step || '';
        const stepChanged = step !== w.logStep;
        if (stepChanged) { w.logStep = step; w.logOffset = 0; }
        const data = await api.updateJobLog(w.jobId, step, w.logOffset || 0);
        const lines = (data && Array.isArray(data.lines)) ? data.lines : [];
        const next = Number(data && data.next_offset);
        w.logOffset = Number.isFinite(next) ? next : (w.logOffset || 0) + lines.length;
        if (!lines.length) return;
        const pre = document.getElementById('jobWatchLog');
        if (!pre || !_jobWatch || _jobWatch.jobId !== w.jobId) return;
        const text = lines.map(l => (typeof l === 'string')
            ? l : (((l && (l.message || l.msg)) != null) ? String(l.message || l.msg) : JSON.stringify(l))).join('\n');
        if (!text) return;
        pre.textContent += (pre.textContent ? '\n' : '')
            + (stepChanged && step ? '[' + step + '] ' : '') + text;
        pre.scrollTop = pre.scrollHeight;
    } catch (e) { /* journal pas encore écrit pour cette étape : au tick suivant */ }
}

async function _jobTick() {
    const w = _jobWatch;
    if (!w) return;
    if (!pollShouldRun(document.visibilityState, Date.now() - w.startedAt)) {
        // Onglet caché : polling suspendu — mais le plafond de 2 h compte le
        // temps RÉEL (startedAt fixe) : le temps passé caché le consomme.
        // Visible et plafond dépassé : abandon du SUIVI — le job, lui,
        // continue.
        if (document.visibilityState === 'visible') {
            const slug = w.slug;
            _endWatch(w, null);
            showToast('Suivi arrêté', slug + ' : suivi dépassé (2 h) — le job continue côté moteur.', 'warning');
        }
        return;
    }
    let job;
    try {
        const data = await api.listUpdateJobs({ subject: w.slug, limit: 25 });
        const mine = ((data && data.jobs) || []).find(j => j && j.id === w.jobId);
        // Le job a quitté les actifs (verdict entre deux polls) : vue complète.
        job = mapJobView(mine || await api.getUpdateJob(w.jobId));
    } catch (e) { return; } // erreur transitoire : retentée au tick suivant
    if (!job || !job.id || _jobWatch !== w) return;

    // Journal en direct : le <pre> ne rend que /log (incrémental à chaque
    // changement d'étape) — JAMAIS /events : le journal de l'étape porte déjà
    // ces lignes, les redonder ici faisait deux fois le même texte
    // (fix mineurs 09/12a ; les événements ne servent qu'aux changements
    // d'état, portés par la vue du job ci-dessous).
    _renderJobModal(job);
    await _pollJobLog(w, job);
    if (job.state !== w.lastState || job.step !== w.lastStep) {
        const step = stepLabel(job.step);
        if (step && !job.terminal) showToast(w.slug, step, 'info');
        w.lastState = job.state;
        w.lastStep = job.step;
        if (typeof w.onChange === 'function') {
            try { w.onChange(job); } catch (e) { /* callback d'affichage */ }
        }
    }
    if (job.isAwaitingApproval && !w.planOpened) {
        w.planOpened = true;
        _showPlanModal(job);
    }
    if (job.terminal) {
        const slug = w.slug;
        const onChange = w.onChange;
        // Modale de plan orpheline (fix mineurs 09/12b) : le job a passé le
        // verdict pendant l'attente d'approbation (annulé côté moteur, échec,
        // décision d'un autre admin) — la modale bloquante ne doit pas rester
        // ouverte sur un job terminé : fermée ici, le verdict part en toast
        // (ci-dessous). Hide() sur une modale déjà fermée : sans effet.
        if (w.planOpened) {
            const planEl = document.getElementById('updatePlanModal');
            if (planEl) bootstrap.Modal.getOrCreateInstance(planEl).hide();
        }
        _toastVerdict(slug, job, job.mode === 'install');
        _endWatch(w, job);
        if (typeof onChange === 'function') {
            try { onChange(job); } catch (e) { /* callback d'affichage */ }
        }
    }
}

/**
 * Suit un job soumis (poll du miroir 2 s, pause onglet caché, plafond 2 h).
 * opts : {onChange(job), onFinish(job)} — callbacks d'affichage (bandeau
 * d'activité, rechargements) : jamais bloquants. Rend une Promise résolue
 * avec la vue finale (ou null si le suivi est abandonné au plafond).
 */
function watchJob(view, opts) {
    opts = opts || {};
    // Un seul suivi à la fois : le nouveau remplace l'ancien (qui continue
    // côté moteur — le verdict de l'ancien ne sera plus toasté).
    if (_jobWatch) _endWatch(_jobWatch, null);
    if (!view || !view.id) return Promise.resolve(null);
    _jobWatch = {
        jobId: view.id, slug: view.subject || '', startedAt: Date.now(),
        timer: null, lastState: view.state, lastStep: view.step,
        logStep: undefined, planOpened: false,
        onChange: opts.onChange, onFinish: opts.onFinish, resolve: null,
    };
    // Le journal du job précédent ne doit jamais se mélanger au courant.
    const previousLog = document.getElementById('jobWatchLog');
    if (previousLog) previousLog.textContent = '';
    _renderJobModal(view);
    bootstrap.Modal.getOrCreateInstance(_ensureJobModal()).show();
    const p = new Promise(resolve => { if (_jobWatch) _jobWatch.resolve = resolve; });
    _jobWatch.timer = setInterval(_jobTick, JOB_POLL_MS);
    _jobTick();
    return p;
}

/** Soumet la mise à jour d'une app puis la suit. Rend la vue finale (ou null). */
async function triggerDeploy(slug, opts) {
    let view;
    try {
        view = await api.submitAppUpdate(slug); // 202 UpdateJobView ; 422/409/503 → throw
    } catch (e) {
        showToast('Mise à jour', e.message, 'warning');
        return null;
    }
    return watchJob(view, opts);
}

/** Soumet l'installation d'une app du catalogue puis la suit (idem). */
async function triggerInstall(slug, opts) {
    let view;
    try {
        view = await api.submitAppInstall(slug); // 202 UpdateJobView ; refus → throw
    } catch (e) {
        showToast('Installation', e.message, 'warning');
        return null;
    }
    return watchJob(view, opts);
}
