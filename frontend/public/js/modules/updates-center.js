// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

/**
 * Hub Application — Centre de mises à jour (livraison 4, tâche 6).
 *
 * Vue « Mises à jour » de la page admin : carte Hub (version → cible,
 * badges d'état git, mise à jour du Hub via le moteur), liste des apps
 * (version → cible, badges, mise à jour, retour manuel), bandeau de suivi
 * partagé (alimenté par watchJob — modale, journal `<pre>`, durées par
 * étape quand le moteur les rend, poll 2 s, pause onglet caché),
 * historique (jobs terminaux du miroir, journal consultable) et badge navbar « mise à jour disponible » (porté par la
 * route STRICTE du centre — seule définition depuis le retrait du
 * module legacy system-update, livraison 4).
 *
 * Contrats (routes du centre, hub/app/routes/updates.py) :
 * - GET  /api/admin/updates/status?refresh=1 — passthrough STRICT du
 *   moteur {service:"ok", checked_at, meta, components} ; moteur
 *   injoignable ⇒ 503 VERBALISÉ (jamais un {"service":"unreachable"}
 *   inventé) : la carte Hub dégrade en erreur sobre, la liste des apps et
 *   l'historique (miroir + fiche) restent servis ;
 * - POST /api/admin/updates/hub — 202 UpdateJobView kind=hub, même flux
 *   que les apps : plan (awaiting_approval) → modale bloquante →
 *   Approuver/Annuler — le backend n'auto-approuve JAMAIS ; le suivi
 *   reprend après la recréation de hub-api (poll du miroir, erreurs
 *   transitoires avalées par watchJob) ;
 * - GET  /api/admin/updates/apps/{slug} — {can_rollback, rollback_target}
 *   lu du miroir (« hub » servi sans fiche) ;
 * - POST /api/admin/updates/apps/{slug}/rollback — {"confirm": true}
 *   obligatoire (modale de confirmation, texte EXACT de la spec §13 via
 *   rollbackConfirmText — updates-model.js) ; 409 verbalisé AFFICHÉ DANS
 *   LA MODALE, boutons réactivés : confirmable OU annulable, jamais de
 *   cul-de-sac.
 *
 * Composants : Bootstrap 5 + tokens locaux de style.css (point du badge
 * navbar = --vpn-amber), showToast, modales {backdrop:'static',
 * keyboard:false} pour les décisions bloquantes (pattern admin-app-deploy),
 * tables table-hover dans table-responsive, journal <pre>. AUCUNE
 * animation. Le front ne parle qu'au Hub (miroir), jamais au démon hôte ;
 * les notifications admins (verdict, étape hôte) sont celles du backend —
 * UserMessage + SSE (tâche 2) — jamais dupliquées ici.
 */

// ===== État du module =====

let ucStatus = null;        // dernière réponse /admin/updates/status (null = échec)
let ucStatusError = null;   // message verbalisé du dernier échec de statut (503…)
let ucApps = [];            // fiches (api.getAllApps('all')) — cache du dernier succès
let ucJobs = [];            // derniers jobs du miroir (limit 30)
let ucRollback = {};        // sujet → modèle mapRollbackStatus (hub + apps)
let ucChecks = {};          // slug → réponse /apps/{slug}/update-check (cache session)
let ucRowsBySlug = {};      // dernier rendu de appUpdateRows, par slug (clics)
let ucLoadInFlight = false; // garde anti-double-clic « Vérifier maintenant »
let ucChecksSwept = false;  // sweep des checks GitHub déjà lancé (session)
let ucChecksInFlight = false;
let ucRollbackInFlight = false;
let ucWatchJob = null;      // dernière vue de job suivie (bandeau de suivi)
let ucWatchTimer = null;    // tick 2 s du bandeau (durée écoulée) — data, pas animation
let ucRenderQueued = false; // coalescing des re-rendus des sweeps (Hub + Apps)

// Point du badge navbar : token local (style.css --vpn-amber), fallback
// orange fixe. Aucune animation — pastille statique.
const UC_DOT_COLOR = 'var(--vpn-amber, #d97706)';

// ===== Entrée : chargement des données du centre =====

/**
 * Charge et rend le centre. `force` ⇒ tout est forcé : statut du parc
 * purgé/rafraîchi (?refresh=1) ET sweep complet des checks (chacun avec
 * ?refresh=1) — réservé à « Vérifier maintenant » et au post-verdict ;
 * `statusRefresh` ⇒ seul le statut du parc est purgé/rafraîchi (post-job
 * hub réussi), SANS re-sweep des checks. L'ouverture de la vue est
 * servie par les caches TTL du Hub (statut 5 min, checks par slug
 * 15 min). Chaque source est indépendante (allSettled) : un échec de
 * statut n'efface ni la liste ni l'historique.
 */
async function loadUpdatesCenter(force, statusRefresh) {
    if (ucLoadInFlight) return;
    ucLoadInFlight = true;
    ucStatusError = null;
    const results = await Promise.allSettled([
        api.getUpdatesStatus(!!force || !!statusRefresh),
        api.getAllApps('all'),
        api.listUpdateJobs({ limit: 30 }),
        api.getAppUpdateInfo('hub'),
    ]);
    // Statut STRICT : 503 verbalisé → erreur sobre sur la carte Hub, les
    // autres sections (miroir + fiche) restent servies.
    if (results[0].status === 'fulfilled') {
        ucStatus = results[0].value;
    } else {
        ucStatus = null;
        ucStatusError = (results[0].reason && results[0].reason.message)
            || 'erreur inconnue';
    }
    if (results[1].status === 'fulfilled' && Array.isArray(results[1].value)) {
        ucApps = results[1].value;
    } // échec : le dernier cache reste affiché — jamais de liste vide inventée
    if (results[2].status === 'fulfilled' && results[2].value
            && Array.isArray(results[2].value.jobs)) {
        ucJobs = results[2].value.jobs;
    }
    if (results[3].status === 'fulfilled') {
        ucRollback.hub = results[3].value; // vue brute — mappée à la consommation
    } else {
        delete ucRollback.hub; // pas d'indice fiable → pas de bouton
    }
    renderUpdatesCenter();
    ucLoadInFlight = false;
    // Compléments non bloquants : indices de retour par app, checks GitHub.
    sweepUpdatesCenterRollback();
    sweepUpdatesCenterChecks(!!force);
}

/** data-action « Vérifier maintenant » : re-check forcé (statut + GitHub). */
function checkUpdatesCenterNow() {
    ucChecksSwept = false; // re-sweep complet demandé
    loadUpdatesCenter(true);
}

// ===== Rendu =====

function renderUpdatesCenter() {
    renderCenterHub();
    renderCenterApps();
    renderCenterHistory();
}

/** Date ISO du backend affichée en local ; valeur brute si non parsable. */
function ucDate(iso) {
    if (iso === null || iso === undefined || iso === '') return '';
    const parsed = (typeof parseUTCDate === 'function')
        ? parseUTCDate(iso) : new Date(iso);
    return (parsed && !Number.isNaN(parsed.getTime()))
        ? parsed.toLocaleString('fr-FR') : String(iso);
}

/** Durée en secondes → format court (réutilise le formateur global). */
function ucDuration(seconds) {
    if (!Number.isFinite(seconds) || seconds === null) return '—';
    return (typeof formatBackupDuration === 'function')
        ? formatBackupDuration(seconds) : String(seconds) + ' s';
}

/** Durée écoulée (ms) d'un job, depuis created_at jusqu'à finished_at
 * (job terminal) ou maintenant (job actif). Horodatages illisibles → null. */
function ucElapsedMs(job) {
    if (!job || !job.created_at) return null;
    const start = parseUTCDate(job.created_at);
    if (!start || Number.isNaN(start.getTime())) return null;
    let end = Date.now();
    if (job.finished_at) {
        const finished = parseUTCDate(job.finished_at);
        if (finished && !Number.isNaN(finished.getTime())) end = finished.getTime();
    }
    return Math.max(0, end - start.getTime());
}

/** Badge HUBCSS {label, cls} → HTML échappé. */
function ucBadgeHtml(badge) {
    return '<span class="badge ' + escapeAttr(badge.cls) + '">'
        + escapeHtml(badge.label) + '</span>';
}

// ===== Présentation cockpit (uc-*) =====
//
// Traduction des clés d'état du modèle pur en teintes de pilule cockpit
// (hub-status-badge ok/warn/err ; muted par défaut). Le modèle reste la
// source des labels {key,label,cls} — le cls Bootstrap n'est plus consommé
// par le rendu, les labels si.

/** Clé d'état d'app (appRowState) → teinte de pilule cockpit. */
function ucPillClass(stateKey) {
    switch (stateKey) {
        case 'host': return 'warn';
        case 'update': return 'warn';
        case 'ok': return 'ok';
        default: return 'muted'; // running, workshop, unmanaged, remote, unknown
    }
}

/** État de job (moteur) → teinte de pilule cockpit ; inconnu → muted. */
function ucJobPillClass(jobState) {
    switch (jobState) {
        case 'succeeded': return 'ok';
        case 'failed':
        case 'rolled_back':
        case 'rollback_failed': return 'err';
        case 'awaiting_approval':
        case 'blocked_host_step':
        case 'rolling_back':
        case 'interrupted': return 'warn';
        default: return 'muted'; // running, preparing, queued, cancelled, inconnu
    }
}

/** Pilule cockpit : clé d'état + label du modèle → HTML échappé. */
function ucPillHtml(stateKey, label) {
    return '<span class="hub-status-badge ' + ucPillClass(stateKey) + '">'
        + escapeHtml(label) + '</span>';
}

/** Ligne de versions « vX → vY » — texte simple échappé (hub-desc) ;
 * cible absente → version seule, courante absente → « v? » (l'UI n'invente pas). */
function ucVerLine(current, target) {
    const cur = (current === null || current === undefined || current === '')
        ? '?' : String(current);
    let line = 'v' + escapeHtml(cur);
    if (target !== null && target !== undefined && target !== '') {
        line += ' → v' + escapeHtml(String(target));
    }
    return line;
}

/** Compteurs de la carte Apps (langage cockpit) : updatable = lignes
 * « à mettre à jour », managed = gérées (updatable, à jour ou étape hôte),
 * side = atelier / non gérée / distante / inconnu. */
function ucAppCounters(rows) {
    const list = Array.isArray(rows) ? rows : [];
    const total = list.length;
    const updatable = list.filter(function (r) {
        return r && r.state && r.state.key === 'update';
    }).length;
    const managed = list.filter(function (r) {
        return r && (r.updatable
            || (r.state && (r.state.key === 'ok' || r.state.key === 'host')));
    }).length;
    return { updatable: updatable, total: total, managed: managed, side: total - managed };
}

/** Le hub est-il « à mettre à jour » (méta OU un composant du socle) ? */
function updatesAvailableAnywhere(data) {
    if (!data || typeof data !== 'object') return false;
    if (data.meta && data.meta.update_available) return true;
    const components = data.components || {};
    return Object.keys(components).some(function (relPath) {
        return components[relPath] && components[relPath].update_available;
    });
}

/** Le job actif d'un sujet (miroir), ou null. */
function ucActiveJob(subject) {
    return ucJobs.find(function (j) {
        return j && j.subject === subject && !j.terminal;
    }) || null;
}

function renderCenterHub() {
    const box = document.getElementById('updatesCenterHubCard');
    if (!box) return;
    const hubActive = ucActiveJob('hub');

    // Moteur injoignable (503 verbalisé) : encart cockpit SOBRE — aucun
    // bouton (pas de « cliquable pour rien »), liste et historique (miroir)
    // inchangés. Jamais d'état inventé.
    if (!ucStatus) {
        box.innerHTML = '<div class="card border-0 shadow-sm hub-card">'
            + '<div class="cockpit-unreachable">'
            + '<div class="cockpit-unreachable-title">' + hubIcon('server')
            + 'Statut du parc indisponible</div>'
            + '<div class="cockpit-unreachable-hint">'
            + escapeHtml(ucStatusError || 'erreur inconnue')
            + ' — vérifier le démon hubctl-update. La liste des applications '
            + 'et l\'historique (miroir du Hub) restent disponibles.</div>'
            + '</div></div>';
        return;
    }

    const meta = ucStatus.meta || {};
    const anyAvailable = updatesAvailableAnywhere(ucStatus);
    const rb = ucRollback.hub || null;
    const hubRollback = mapRollbackStatus(rb);

    // Pilule d'en-tête — priorité drifted > error > dirty > host > update > ok.
    function headPill(cls, label) {
        return '<span class="hub-status-badge ' + cls + ' ms-auto">'
            + escapeHtml(label) + '</span>';
    }
    let headPillHtml;
    if (Array.isArray(meta.drifted) && meta.drifted.length) {
        headPillHtml = headPill('err', 'Divergé');
    } else if (meta.error) {
        headPillHtml = headPill('err', 'Erreur');
    } else if (meta.dirty) {
        headPillHtml = headPill('warn', 'Arbre sale');
    } else if (hubActive && hubActive.state === 'blocked_host_step') {
        headPillHtml = headPill('warn', 'Étape hôte requise');
    } else if (anyAvailable) {
        headPillHtml = headPill('warn', 'Mise à jour dispo');
    } else {
        headPillHtml = headPill('ok', 'À jour');
    }

    // Remèdes textuels (pattern legacy : arbre sale, fetch en échec).
    const remedies = [];
    if (meta.dirty) {
        remedies.push("committer ou nettoyer l'arbre du dépôt avant la mise à jour");
    }
    if (meta.error) {
        remedies.push(String(meta.error) + ' — vérifier l\'accès réseau/git du serveur');
    }

    // Lignes d'alerte (≤ 1 git + 1 hôte + 3 apps + surplus) — cockpit-alerts.
    const alerts = [];
    if (remedies.length) {
        remedies.forEach(function (line) {
            alerts.push({ tone: 'warn', icon: 'triangle-alert', text: line });
        });
    } else {
        alerts.push({ tone: 'ok', icon: 'check', text: 'Dépôt git cohérent' });
    }
    // Étape hôte requise : remède verbatim (même libellé que le bandeau de
    // suivi — l'admin sait quoi faire sur la machine avant de recontrôler).
    if (hubActive && hubActive.state === 'blocked_host_step' && hubActive.remedy) {
        alerts.push({
            tone: 'warn', icon: 'terminal',
            html: 'À faire sur la machine : <code>' + escapeHtml(hubActive.remedy)
                + '</code> — puis « Recontrôler » dans la modale de suivi.',
        });
    }
    // Apps en attente (≤ 3 lignes), surplus en muet — jamais de mur de texte.
    const appRows = appUpdateRows(ucApps, ucJobs, ucChecks, ucRollback);
    const counters = ucAppCounters(appRows);
    const pendingApps = appRows.filter(function (r) {
        return r.state && r.state.key === 'update';
    });
    pendingApps.slice(0, 3).forEach(function (r) {
        alerts.push({
            tone: 'warn', icon: 'triangle-alert',
            text: r.name + ' : v' + (r.targetVersion || '?') + ' disponible (v'
                + (r.currentVersion || '?') + ' installée)',
        });
    });
    if (pendingApps.length > 3) {
        alerts.push({
            tone: 'muted', icon: 'layers',
            text: '… et ' + (pendingApps.length - 3) + ' autres apps à mettre à jour',
        });
    }
    const alertsHtml = alerts.map(function (a) {
        const body = a.html || escapeHtml(a.text);
        return '<div class="cockpit-alert ' + a.tone + '">' + hubIcon(a.icon)
            + '<span>' + body + '</span></div>';
    }).join('');

    // Section version : valeur XL + détail sobre (segments absents omis).
    const checkedAt = ucDate(ucStatus.checked_at);
    const detailParts = [];
    if (meta.version_target) {
        detailParts.push('cible v' + escapeHtml(String(meta.version_target)));
    }
    if (meta.branch) {
        detailParts.push('branche <code>' + escapeHtml(String(meta.branch)) + '</code>');
    }
    if (checkedAt) {
        detailParts.push('vérifié le ' + escapeHtml(checkedAt));
    }
    if (typeof meta.commits_behind === 'number' && meta.commits_behind > 0) {
        detailParts.push(escapeHtml(String(meta.commits_behind)) + ' commit(s) de retard');
    }
    if (meta.deployment) {
        detailParts.push('en attente de release du méta');
    }

    // KPI 2×2 (branch, retard git, dernière vérif, apps à mettre à jour —
    // cf. écarts acceptés : pas de version socle exposée par le moteur).
    function kpi(icon, label, value) {
        return '<div class="cockpit-kpi"><div class="cockpit-kpi-label">'
            + hubIcon(icon) + label + '</div>'
            + '<div class="cockpit-kpi-value">' + value + '</div></div>';
    }
    const behindValue = (typeof meta.commits_behind === 'number')
        ? meta.commits_behind : null;
    const kpis = '<div class="cockpit-kpis">'
        + kpi('workflow', 'Branche', escapeHtml(String(meta.branch || '—')))
        + kpi('activity', 'Retard git',
            behindValue === null ? '—'
                : escapeHtml(String(behindValue)) + ' commit(s)')
        + kpi('clock', 'Dernière vérif', checkedAt ? escapeHtml(checkedAt) : '—')
        + kpi('layers', 'Apps à mettre à jour',
            escapeHtml(String(counters.updatable)) + ' / '
            + escapeHtml(String(counters.total)))
        + '</div>';

    // Actions : boutons + sous-titre exact du bandeau titre supprimé
    // (Task 2) — le hint contextuel vit désormais dans le title du bouton.
    const hubBtnDisabled = hubActive || !anyAvailable;
    const hint = hubActive
        ? 'Mise à jour du Hub en cours — suivi ci-dessous.'
        : (anyAvailable
            ? 'Le Hub sera redémarré pendant la mise à jour — le suivi reprend après.'
            : 'Tout est à jour.');

    const actions = '<div class="uc-actions">'
        + '<button type="button" class="uc-btn primary"'
        + ' data-action="startUpdatesCenterHub"'
        + (hubBtnDisabled ? ' disabled' : '')
        + ' title="' + escapeAttr(hint) + '">'
        + hubIcon('refresh-cw') + 'Mettre à jour le Hub</button>'
        + '<button type="button" class="uc-btn ghost"'
        + ' data-action="checkUpdatesCenterNow">'
        + hubIcon('refresh-cw') + 'Vérifier maintenant</button>'
        + (hubRollback.canRollback
            ? '<button type="button" class="uc-btn warn"'
                + ' data-action="rollbackCenterSubject" data-args="hub"'
                + (hubActive ? ' disabled' : '') + '>'
                + hubIcon('rotate-ccw') + 'Retour arrière…</button>'
            : '')
        + '<span class="uc-meta">'
        + 'Hub, socle et applications — le moteur propose un plan, aucune '
        + 'action avant confirmation ; le retour manuel restaure l\'état '
        + 'd\'avant la dernière mise à jour réussie</span>'
        + '</div>';

    box.innerHTML = '<div class="card border-0 shadow-sm hub-card">'
        + '<div class="hub-card-head">' + hubIcon('server')
        + escapeHtml(String(meta.name || 'Parc POULIDOR')) + ' — le Hub'
        + headPillHtml
        + '</div>'
        + '<div class="cockpit-section">'
        + '<div class="cockpit-metric-head">' + hubIcon('refresh-cw')
        + '<span class="cockpit-metric-label">Version installée</span>'
        + '<span class="cockpit-value-lg">v'
        + escapeHtml(String(meta.version || '?')) + '</span>'
        + '</div>'
        + (detailParts.length
            ? '<div class="cockpit-value-detail">' + detailParts.join(' · ') + '</div>'
            : '')
        + '</div>'
        + kpis
        + '<div class="cockpit-alerts">' + alertsHtml + '</div>'
        + actions
        + '</div>';
}

function renderCenterApps() {
    const box = document.getElementById('updatesCenterApps');
    if (!box) return;
    // Les sweeps de statut re-rendent la liste en rafale : le re-render
    // recrée .uc-scroll (innerHTML) — la position de lecture est capturée
    // puis restaurée, la liste ne saute jamais en haut toute seule.
    const prevScroll = box.querySelector('.uc-scroll');
    const prevScrollTop = prevScroll ? prevScroll.scrollTop : 0;
    const rows = appUpdateRows(ucApps, ucJobs, ucChecks, ucRollback);
    ucRowsBySlug = {};
    rows.forEach(function (r) { ucRowsBySlug[r.slug] = r; });
    const counters = ucAppCounters(rows);

    // Pilule d'en-tête : compteur d'attente (warn) ou « toutes à jour » (ok) ;
    // sans app gérée → muet sobre.
    let headPillHtml;
    if (!rows.length) {
        headPillHtml = '<span class="hub-status-badge ms-auto">0 app gérée</span>';
    } else if (counters.updatable > 0) {
        headPillHtml = '<span class="hub-status-badge warn ms-auto">'
            + escapeHtml(String(counters.updatable)) + ' à mettre à jour · '
            + escapeHtml(String(counters.total)) + ' apps</span>';
    } else {
        headPillHtml = '<span class="hub-status-badge ok ms-auto">Toutes à jour · '
            + escapeHtml(String(counters.total)) + ' apps</span>';
    }

    if (!rows.length) {
        box.innerHTML = '<div class="card border-0 shadow-sm hub-card">'
            + '<div class="hub-card-head">' + hubIcon('box') + 'Applications du parc'
            + headPillHtml + '</div>'
            + '<div class="uc-empty">' + hubIcon('check')
            + '<div>Aucune application gérée</div></div>'
            + '</div>';
        return;
    }

    const body = rows.map(function (r) {
        const actions = [];
        if (r.updatable) {
            actions.push('<button type="button" class="uc-btn sm primary"'
                + ' data-action="updateCenterApp" data-args="' + escapeAttr(r.slug) + '"'
                + ' title="Le moteur propose un plan avant toute action">'
                + 'Mettre à jour</button>');
        }
        if (r.canRollback) {
            actions.push('<button type="button" class="uc-btn sm warn icon"'
                + ' data-action="rollbackCenterSubject" data-args="'
                + escapeAttr(r.slug) + '"'
                + ' title="Retour arrière"'
                + (ucActiveJob(r.slug) ? ' disabled' : '') + '>'
                + hubIcon('rotate-ccw') + '</button>');
        }
        return '<div class="hub-row uc-row">'
            + hubIcon('box', 'hub-row-icon')
            + '<div class="hub-main flex-grow-1">'
            + '<div class="hub-name">' + escapeHtml(String(r.name)) + '</div>'
            + '<div class="hub-desc">'
            + ucVerLine(r.currentVersion, r.targetVersion) + '</div>'
            + '</div>'
            + ucPillHtml(r.state.key, r.state.label)
            + (actions.length ? actions.join('') : hubIcon('chevron-right', 'hub-chevron'))
            + '</div>';
    }).join('');

    // Pied : compteurs gérées / atelier-distantes — « Vérifier maintenant »
    // vit dans la carte Hub (écarts acceptés, un seul endroit).
    const footer = (counters.side > 0)
        ? '<div class="uc-actions bordered"><span class="uc-meta">'
            + escapeHtml(String(counters.managed)) + ' gérées · '
            + escapeHtml(String(counters.side)) + ' atelier/distantes</span></div>'
        : '';

    box.innerHTML = '<div class="card border-0 shadow-sm hub-card">'
        + '<div class="hub-card-head">' + hubIcon('box') + 'Applications du parc'
        + headPillHtml + '</div>'
        + '<div class="uc-scroll">' + body + '</div>'
        + footer
        + '</div>';
    // Restauration de la position de lecture (clamp natif si la liste a
    // rétréci) — sans effet au premier rendu (prevScrollTop = 0).
    if (prevScrollTop > 0) {
        const scroll = box.querySelector('.uc-scroll');
        if (scroll) scroll.scrollTop = prevScrollTop;
    }
}

// Fenêtre de coalescing des re-rendus des sweeps : une réponse de pool ne
// re-rend pas immédiatement — les réponses en rafale (38 apps × pools
// rollback + checks) produisent UN rendu par fenêtre de 150 ms au lieu
// d'autant de re-rendus innerHTML consécutifs (perf + stabilité visuelle).
const UC_RENDER_THROTTLE_MS = 150;

/**
 * Re-rendu coalescé des cartes Hub + Apps — appelé par les sweeps
 * (rollback, checks) et les re-checks unitaires de fin de job. Les DEUX
 * cartes sont re-rendues : le KPI « Apps à mettre à jour » et les alertes
 * d'apps en attente de la carte Hub sortent des mêmes globals
 * (ucChecks/ucRollback) que le badge de la liste — ne re-rendre que la
 * liste désynchronisait la gauche (0 / 38 figé) et la droite (badge frais).
 */
function ucQueueCenterRender() {
    if (ucRenderQueued) return;
    ucRenderQueued = true;
    setTimeout(function () {
        ucRenderQueued = false;
        renderCenterHub();
        renderCenterApps();
    }, UC_RENDER_THROTTLE_MS);
}

function renderCenterHistory() {
    const box = document.getElementById('updatesCenterHistory');
    if (!box) return;
    const rows = historyRows(ucJobs);
    if (!rows.length) {
        box.innerHTML = '<div class="card border-0 shadow-sm hub-card">'
            + '<div class="hub-card-head">' + hubIcon('history') + 'Historique</div>'
            + '<div class="uc-empty">' + hubIcon('check')
            + '<div>Aucun job enregistré</div></div>'
            + '</div>';
        return;
    }
    const body = rows.map(function (r) {
        // Segments absents omis (versions, date, durée) — jamais de « — »
        // en cascade : la ligne reste courte et lisible.
        const segments = [];
        if (r.fromVersion || r.toVersion) {
            segments.push(ucVerLine(r.fromVersion || '?', r.toVersion));
        }
        const when = ucDate(r.finishedAt);
        if (when) segments.push(escapeHtml(when));
        if (r.durationSec !== null && r.durationSec !== undefined) {
            segments.push(escapeHtml(ucDuration(r.durationSec)));
        }
        return '<div class="hub-row uc-row">'
            + hubIcon('history', 'hub-row-icon')
            + '<div class="hub-main flex-grow-1">'
            + '<div class="hub-name">' + escapeHtml(r.kindLabel) + '</div>'
            + '<div class="hub-desc">'
            + (segments.join(' · ') || '—') + '</div>'
            + '</div>'
            + '<span class="hub-status-badge ' + ucJobPillClass(r.state) + '">'
            + escapeHtml(r.stateLabel) + '</span>'
            + '<button type="button" class="uc-btn sm ghost"'
            + ' data-action="showCenterJournal" data-args="' + escapeAttr(r.id) + '">'
            + 'Journal</button>'
            + '</div>';
    }).join('');

    box.innerHTML = '<div class="card border-0 shadow-sm hub-card">'
        + '<div class="hub-card-head">' + hubIcon('history') + 'Historique'
        + '<span class="hub-status-badge ms-auto">' + escapeHtml(String(rows.length))
        + ' derniers jobs</span></div>'
        + '<div class="uc-scroll">' + body + '</div>'
        + '</div>';
}

// ===== Bandeau de suivi partagé =====
//
// Alimenté par watchJob (admin-app-deploy.js) — le panneau « suivi » du
// centre reflète le job courant : badge, étape, durée écoulée, verdict +
// remède. La modale partagée reste le lieu du journal en direct et des
// actions (recontrôler, reprendre) ; les toasts de verdict restent ceux de
// watchJob (aucune duplication).

function ucShowWatch(job) {
    if (!job || !job.id) return;
    ucWatchJob = job;
    if (!ucWatchTimer && !job.terminal) {
        ucWatchTimer = setInterval(ucTickWatch, 2000);
    }
    ucRenderWatch();
}

/** Tick du bandeau : rafraîchit la durée — aucune écriture DOM si la vue
 * est cachée (l'onglet ou l'outil n'est pas affiché). */
function ucTickWatch() {
    const pane = document.getElementById('tabSystemUpdates');
    if (pane && pane.classList.contains('d-none')) return;
    if (!ucWatchJob || ucWatchJob.terminal) { ucStopWatchTick(); return; }
    ucRenderWatch();
}

function ucStopWatchTick() {
    if (ucWatchTimer) {
        clearInterval(ucWatchTimer);
        ucWatchTimer = null;
    }
}

function ucRenderWatch() {
    const strip = document.getElementById('updatesCenterWatch');
    if (!strip || !ucWatchJob) return;
    const job = ucWatchJob;
    const elapsed = ucElapsedMs(job);
    // Durées par étape (spec §15 : « les six étapes avec état et durée »)
    // — le JSON timings du miroir, traduit par stepTimings ; rien quand
    // le moteur n'en rend pas encore (dégradation sobre : seule la durée
    // globale reste affichée dans l'en-tête).
    const stepTimes = stepTimings(job.timings);
    const steps = stepTimes.map(function (t) {
        return '<div class="uc-step ok">' + hubIcon('check')
            + '<span>' + escapeHtml(t.label || t.key) + '</span>'
            + '<span class="uc-dur">' + escapeHtml(ucDuration(t.sec)) + '</span></div>';
    });
    // Étape courante (job non terminal) : ligne warn « en cours… ».
    const currentStep = stepLabel(job.step);
    if (currentStep && !job.terminal) {
        steps.push('<div class="uc-step warn">' + hubIcon('refresh-cw')
            + '<span>' + escapeHtml(currentStep) + '</span>'
            + '<span class="uc-dur run">en cours…</span></div>');
    }
    // Remède hôte (blocked_host_step) : libellé verbatim conservé — l'admin
    // sait quoi faire sur la machine, puis recontrôle dans la modale partagée.
    if (job.remedy) {
        steps.push('<div class="uc-step muted">À faire sur la machine : <code>'
            + escapeHtml(job.remedy)
            + '</code> — puis « Recontrôler » dans la modale de suivi.</div>');
    }

    let html = '<div class="card border-0 shadow-sm hub-card">'
        + '<div class="cockpit-note warn">' + hubIcon('refresh-cw')
        + '<span>Suivi — ' + escapeHtml(jobKindLabel(job.kind, job.mode))
        + (job.subject ? ' · ' + escapeHtml(String(job.subject)) : '')
        + '</span>'
        + '<span class="ms-auto">' + escapeHtml(job.stateLabel)
        + (elapsed !== null
            ? ' · ' + escapeHtml(ucDuration(Math.round(elapsed / 1000)))
            : '')
        + '</span>'
        + '</div>'
        + '<div class="uc-steps">' + steps.join('');

    // Verdict (mapping pur jobVerdictMessage — les notifications admins
    // restent celles du backend via SSE) : une ligne cockpit-alert tonée.
    const message = jobVerdictMessage(job);
    if (message) {
        const alertCls = {
            success: 'ok', danger: 'err', warning: 'warn', info: 'muted',
        }[message.tone] || 'muted';
        const alertIcon = {
            ok: 'check', err: 'triangle-alert',
            warn: 'triangle-alert', muted: 'info',
        }[alertCls] || 'info';
        html += '<div class="cockpit-alert ' + alertCls + '">' + hubIcon(alertIcon)
            + '<span><strong>' + escapeHtml(message.title) + '</strong> — '
            + escapeHtml(message.body) + '</span></div>';
    }
    html += '</div>';

    // Hub mis à jour avec succès : le navigateur tourne encore sur le
    // bundle précédent — proposer le rechargement (comportement legacy).
    if (job.isSuccess && job.kind === 'hub') {
        html += '<div class="uc-actions">'
            + '<span class="uc-meta">Rechargez la page pour repartir sur un état sain.</span>'
            + '<button type="button" class="uc-btn ghost" data-action="reloadHubPage">'
            + 'Recharger maintenant</button></div>';
    }
    html += '</div>';
    strip.innerHTML = html;
    strip.classList.remove('d-none');
    if (job.terminal) ucStopWatchTick();
}

/** data-action du rechargement post-mise à jour du Hub. */
function reloadHubPage() {
    try { window.location.hash = 'admin'; } catch (e) { /* hash refusé */ }
    window.location.reload();
}

/** Suit un job soumis depuis le centre (modale de plan, journal, verdict).
 * La vue est mappée AVANT le suivi : le premier rendu de la modale partagée
 * porte un badge correct (mapJobView pré-calque stateLabel/stateClass). */
function watchCenterJob(view) {
    return watchJob(mapJobView(view), {
        onChange: function (job) { ucShowWatch(job); },
        onFinish: function (job) { ucFinishWatch(job); },
    });
}

/** Fin d'un suivi lancé du centre : données périmées → rechargement sobre. */
function ucFinishWatch(job) {
    ucShowWatch(job);
    if (job && job.subject) {
        delete ucChecks[job.subject]; // la version a changé : check périmé
        delete ucRollback[job.subject]; // l'indice de retour a peut-être changé
        if (typeof api !== 'undefined' && job.subject !== 'hub') {
            api.checkUpdate(job.subject, true).then(function (update) {
                if (update && typeof update === 'object') {
                    ucChecks[job.subject] = update;
                    ucQueueCenterRender();
                }
            }).catch(function () { /* silencieux : « Vérifier maintenant » refera le sweep */ });
        }
    }
    if (job && job.isSuccess && job.kind === 'hub'
            && typeof updateHubVersionBadge === 'function') {
        updateHubVersionBadge(); // le Hub vient (probablement) de changer de version
    }
    // Job hub réussi : les versions du méta et des composants viennent de
    // changer ⇒ statut du parc purgé/rafraîchi (?refresh=1 — le cache TTL
    // Hub en aurait servi une copie 5 min). Les autres fins de job
    // conservent le cache (rien de hub n'a bougé). SANS re-sweep complet
    // des checks dans tous les cas : le sujet vient d'être re-checké
    // unitairement ci-dessus.
    loadUpdatesCenter(false, !!(job && job.isSuccess && job.kind === 'hub'))
        .then(function () {
            // Statut frais du centre : le badge navbar suit — retiré si la
            // mise à jour n'est plus disponible (jamais un badge one-shot).
            // Sonde échouée (ucStatus null, 503) → silencieux : l'état
            // affiché reste le dernier connu.
            if (ucStatus) applySystemUpdateBadge(ucStatus);
        })
        .catch(function () { /* rendu courant conservé */ });
}

// ===== Actions : mise à jour du Hub et des apps =====

/** data-action « Mettre à jour le Hub » : soumission puis suivi — la
 * modale de plan (awaiting_approval) est la confirmation ; le backend
 * n'auto-approuve jamais. 409/422/503 verbalisés en toast. */
async function startUpdatesCenterHub() {
    const btn = document.querySelector('#updatesCenterHubCard [data-action="startUpdatesCenterHub"]');
    if (btn && btn.disabled) return; // anti double-clic
    let view;
    try {
        view = await api.submitHubUpdate(); // 202 UpdateJobView kind=hub
    } catch (error) {
        // 409 « déjà en cours » (autre admin / autre onglet) : on s'y
        // rattache plutôt que de rester bloqué (pattern legacy).
        const msg = (error && error.message) || '';
        if (/d[eé]j[aà]\s+en\s+cours/i.test(msg)) {
            const active = ucActiveJob('hub');
            if (active) {
                showToast('Mise à jour', 'Une mise à jour du Hub est déjà en cours — suivi rattaché.', 'warning');
                return watchCenterJob(active);
            }
        }
        showToast('Mise à jour', msg || 'Erreur inconnue', 'warning');
        return;
    }
    showToast('Mise à jour', 'Plan du moteur en attente — confirmez dans la modale.', 'info');
    return watchCenterJob(view);
}

/** data-action « Mettre à jour » d'une ligne d'app (data-args = slug). */
async function updateCenterApp(slug) {
    const row = ucRowsBySlug[slug];
    if (row && !row.updatable) return; // job actif ou fiche non gérable
    let view;
    try {
        view = await api.submitAppUpdate(slug); // 202 UpdateJobView ; refus → throw
    } catch (error) {
        // 409 « déjà en cours » pour ce sujet : rattachement au job actif.
        const msg = (error && error.message) || '';
        if (/d[eé]j[aà]\s+en\s+cours/i.test(msg)) {
            const active = ucActiveJob(slug);
            if (active) {
                showToast('Mise à jour', slug + ' : job déjà en cours — suivi rattaché.', 'warning');
                return watchCenterJob(active);
            }
        }
        showToast('Mise à jour', msg || 'Erreur inconnue', 'warning');
        return;
    }
    return watchCenterJob(view);
}

// ===== Retour manuel : modale de confirmation (spec §13) =====
//
// Décision BLOQUANTE mais SANS CUL-DE-SAC : pas de croix ni d'Échap
// (pattern {backdrop:'static', keyboard:false}), MAIS les deux boutons du
// footer restent fonctionnels en permanence — un refus du backend (409
// « sans point conservé »…) s'affiche DANS la modale et réactive les
// boutons : confirmable OU annulable, jamais coincé.

function _ensureRollbackModal() {
    let modalEl = document.getElementById('updatesRollbackModal');
    if (!modalEl) {
        modalEl = document.createElement('div');
        modalEl.className = 'modal fade';
        modalEl.id = 'updatesRollbackModal';
        modalEl.tabIndex = -1;
        modalEl.innerHTML = `
            <div class="modal-dialog">
                <div class="modal-content uc-modal">
                    <div class="hub-card-head">
                        ${hubIcon('rotate-ccw')}
                        <h5 class="modal-title mb-0" id="updatesRollbackTitle"></h5>
                    </div>
                    <div class="cockpit-section">
                        <span id="updatesRollbackTarget" class="uc-meta"></span>
                        <div id="updatesRollbackText" class="uc-step warn mt-2"></div>
                        <div class="alert alert-danger d-none mb-0 mt-2" id="updatesRollbackError"></div>
                    </div>
                    <div class="uc-actions uc-modalfoot">
                        <button type="button" class="uc-btn ghost" id="updatesRollbackCancel">Annuler</button>
                        <button type="button" class="uc-btn warn" id="updatesRollbackConfirm">
                            ${hubIcon('rotate-ccw')}Confirmer le retour arrière</button>
                    </div>
                </div>
            </div>`;
        document.body.appendChild(modalEl);
    }
    return modalEl;
}

/** data-action « Retour arrière… » (data-args = sujet : « hub » ou slug). */
function rollbackCenterSubject(subject) {
    const isHub = subject === 'hub';
    const row = ucRowsBySlug[subject];
    if (!isHub && row && ucActiveJob(subject)) return; // job actif : pas maintenant
    // Vue brute stockée, mappée à la lecture (appUpdateRows fait pareil).
    const rb = mapRollbackStatus(ucRollback[subject]);
    if (!rb.canRollback) return; // bouton visible ⇒ indice vrai ; garde prudente
    const label = isHub ? 'le Hub' : ((row && row.name) || subject);
    const currentVersion = isHub
        ? (ucStatus && ucStatus.meta && ucStatus.meta.version) || null
        : (row && row.currentVersion) || null;
    _openRollbackModal(subject, label, currentVersion, rb.rollbackTarget);
}

function _openRollbackModal(subject, label, currentVersion, rollbackTarget) {
    const modalEl = _ensureRollbackModal();
    modalEl.querySelector('#updatesRollbackTitle').textContent =
        'Retour arrière — ' + label;
    // Le texte EXACT de la spec §13 (rollbackConfirmText, épinglé par le
    // test) : X = la version courante du composant, affichée par le centre.
    modalEl.querySelector('#updatesRollbackText').textContent =
        rollbackConfirmText(currentVersion);
    modalEl.querySelector('#updatesRollbackTarget').textContent = rollbackTarget
        ? ('Version restaurée : v' + rollbackTarget + '.')
        : 'Version restaurée inconnue (l\'UI n\'invente pas).';

    const confirmBtn = modalEl.querySelector('#updatesRollbackConfirm');
    const cancelBtn = modalEl.querySelector('#updatesRollbackCancel');
    const errorBox = modalEl.querySelector('#updatesRollbackError');
    errorBox.classList.add('d-none');
    confirmBtn.disabled = false;
    cancelBtn.disabled = false;

    // Annuler : toujours possible — la seule porte de sortie non destructive.
    cancelBtn.onclick = function () {
        bootstrap.Modal.getOrCreateInstance(modalEl).hide();
    };
    // Confirmer : POST {"confirm": true} — tout refus (409 sans point
    // conservé, point disparu du disque, file occupée) s'affiche ICI et
    // réactive les boutons : jamais de cul-de-sac.
    confirmBtn.onclick = async function () {
        confirmBtn.disabled = true;
        cancelBtn.disabled = true;
        errorBox.classList.add('d-none');
        let view;
        try {
            view = await api.rollbackAppUpdate(subject); // 202 UpdateJobView kind=rollback
        } catch (error) {
            errorBox.textContent = (error && error.message)
                || 'Erreur inconnue — le retour n\'a pas été lancé.';
            errorBox.classList.remove('d-none');
            confirmBtn.disabled = false;
            cancelBtn.disabled = false;
            return;
        }
        bootstrap.Modal.getOrCreateInstance(modalEl).hide();
        showToast('Retour arrière', 'Restauration lancée — suivi dans le panneau.', 'info');
        watchCenterJob(view);
    };
    // Décision bloquante : pas d'Échap, pas de clic extérieur (pattern
    // admin-app-deploy.js) — mais les DEUX boutons du footer répondent
    // toujours (confirmable OU annulable, cf. en-tête du module).
    bootstrap.Modal.getOrCreateInstance(
        modalEl, { backdrop: 'static', keyboard: false }).show();
}

// ===== Historique : journal consultable =====

function _ensureJournalModal() {
    let modalEl = document.getElementById('updatesJournalModal');
    if (!modalEl) {
        modalEl = document.createElement('div');
        modalEl.className = 'modal fade';
        modalEl.id = 'updatesJournalModal';
        modalEl.tabIndex = -1;
        modalEl.innerHTML = `
            <div class="modal-dialog modal-lg modal-dialog-scrollable">
                <div class="modal-content uc-modal">
                    <div class="hub-card-head">
                        ${hubIcon('terminal')}
                        <h5 class="modal-title mb-0" id="updatesJournalTitle"></h5>
                        <span id="updatesJournalVerdict" class="hub-status-badge ms-auto d-none"></span>
                        <button type="button" class="btn-close" data-bs-dismiss="modal" aria-label="Fermer"></button>
                    </div>
                    <div class="cockpit-section">
                        <div id="updatesJournalMeta" class="uc-meta"></div>
                    </div>
                    <pre id="updatesJournalLog" class="uc-log"></pre>
                    <div class="uc-actions uc-modalfoot">
                        <button type="button" class="uc-btn ghost" data-bs-dismiss="modal">Fermer</button>
                    </div>
                </div>
            </div>`;
        document.body.appendChild(modalEl);
    }
    return modalEl;
}

/** data-action « Journal » de l'historique (data-args = id de job). */
async function showCenterJournal(jobId) {
    const modalEl = _ensureJournalModal();
    const job = ucJobs.find(function (j) { return j && j.id === jobId; });
    modalEl.querySelector('#updatesJournalTitle').textContent =
        'Journal — ' + jobKindLabel(job && job.kind, job && job.mode)
        + ' ' + String((job && job.subject) || '');
    modalEl.querySelector('#updatesJournalMeta').textContent = job
        ? (ucDate(job.created_at) + (job.finished_at ? ' → ' + ucDate(job.finished_at) : ''))
        : '';
    // Pilule verdict de l'en-tête (habillage cockpit) : teinte ucJobPillClass,
    // label du modèle — masquée sans job (l'UI n'invente pas).
    const verdictPill = modalEl.querySelector('#updatesJournalVerdict');
    if (verdictPill) {
        verdictPill.className = 'hub-status-badge ms-auto d-none';
        verdictPill.textContent = '';
        if (job) {
            verdictPill.className = 'hub-status-badge ms-auto '
                + ucJobPillClass(job.state);
            verdictPill.textContent = jobBadge(job.state).label;
        }
    }
    const pre = modalEl.querySelector('#updatesJournalLog');
    pre.textContent = 'Chargement du journal…';
    bootstrap.Modal.getOrCreateInstance(modalEl).show();
    try {
        // Journal de la DERNIÈRE étape du job (le contrat /log sert une
        // étape à la fois ; le verdict complet reste dans la ligne
        // d'historique et la vue du job).
        const data = await api.updateJobLog(jobId, (job && job.step) || '', 0);
        const lines = (data && Array.isArray(data.lines)) ? data.lines : [];
        pre.textContent = lines.length
            ? lines.map(function (l) {
                return (typeof l === 'string') ? l
                    : (((l && (l.message || l.msg)) != null) ? String(l.message || l.msg) : JSON.stringify(l));
            }).join('\n')
            : 'Journal vide pour la dernière étape'
                + (job && job.step ? ' (' + stepLabel(job.step) + ')' : '') + '.';
    } catch (error) {
        pre.textContent = 'Journal indisponible : '
            + ((error && error.message) || 'erreur inconnue');
    }
}

// ===== Sweeps non bloquants (indices de retour, checks GitHub) =====

/** Indices « retour manuel » de chaque app du centre — le miroir répond
 * une lecture locale par sujet (pas d'appel moteur). Pool 6, silencieux :
 * un échec laisse l'absence de bouton (l'UI n'invente pas un retour). */
function sweepUpdatesCenterRollback() {
    if (ucRollbackInFlight) return;
    const slugs = (Array.isArray(ucApps) ? ucApps : [])
        .filter(function (a) {
            return a && a.slug && a.is_active !== false
                && a.approval_status !== 'pending' && a.approval_status !== 'rejected';
        })
        .map(function (a) { return a.slug; });
    if (!slugs.length) return;
    ucRollbackInFlight = true;
    let next = 0;
    async function worker() {
        while (next < slugs.length) {
            const slug = slugs[next++];
            try {
                const view = await api.getAppUpdateInfo(slug);
                ucRollback[slug] = view; // vue brute — mappée à la consommation
            } catch (error) {
                delete ucRollback[slug]; // 404 app inconnue, panne… : pas de bouton
            }
            ucQueueCenterRender();
        }
        ucRollbackInFlight = false;
    }
    const workers = [];
    for (let w = 0; w < 6 && w < slugs.length; w++) workers.push(worker());
    Promise.all(workers).catch(function () { ucRollbackInFlight = false; });
}

/** Checks GitHub (version → cible par app) — pattern apps-health :
 * pool de 4, cache session, non bloquant ; `refresh` ⇒ ?refresh=1 sur
 * chaque check (bypass du cache TTL Hub par slug). Toute réponse VALIDE
 * remplace le cache, une erreur garde le dernier état connu. */
function sweepUpdatesCenterChecks(refresh) {
    if (ucChecksInFlight) return;
    if (!refresh && ucChecksSwept) { ucQueueCenterRender(); return; } // cache session
    ucChecksSwept = true;
    const candidates = (Array.isArray(ucApps) ? ucApps : [])
        .filter(function (a) {
            return a && a.slug && a.is_active !== false
                && a.approval_status !== 'pending' && a.approval_status !== 'rejected'
                && !a.is_workshop && !a.is_unmanaged && !a.is_remote;
        });
    if (!candidates.length) return;
    ucChecksInFlight = true;
    let next = 0;
    async function worker() {
        while (next < candidates.length) {
            const app = candidates[next++];
            try {
                const update = await api.checkUpdate(app.slug, refresh);
                if (update && typeof update === 'object') {
                    ucChecks[app.slug] = update;
                    ucQueueCenterRender();
                }
            } catch (error) { /* silencieux — le check reste non bloquant */ }
        }
        ucChecksInFlight = false;
    }
    for (let w = 0; w < 4 && w < candidates.length; w++) worker();
}

// ===== Badge navbar « mise à jour disponible » =====
//
// Repointé sur la route STRICTE du centre (GET /api/admin/updates/status) :
// moteur injoignable ⇒ 503 → badge silencieux (jamais un état inventé).
// Le point suit la sonde : retiré quand plus de mise à jour (fin de
// ucFinishWatch re-évalue sur le statut frais du centre) — plus jamais un
// badge one-shot. Seule définition depuis le retrait du module front
// legacy (livraison 4) — appelé par showDashboard() (auth-navigation.js)
// après le chargement de currentUser.

/**
 * Badge navbar « mise à jour disponible » (admins only) : interroge le
 * statut du centre une fois, appelé par showDashboard() APRÈS le chargement
 * de currentUser. Le point SUIT la sonde : disponible → injecté ; plus
 * disponible → retiré (jamais un badge one-shot qui survit à la mise à
 * jour qu'il annonçait). Fetch échoué (503 verbalisé côté route, session
 * expirée…) ⇒ silencieux : l'état affiché reste le dernier connu, aucun
 * retrait sur une panne (comportement voulu — revue finale).
 */
async function initSystemUpdateBadge() {
    if (typeof currentUser === 'undefined' || !currentUser?.is_admin) return;
    if (typeof api === 'undefined' || !api.token) return;
    let data;
    try {
        data = await api.getUpdatesStatus(); // STRICT : 503 → throw → silencieux
    } catch (error) {
        return;
    }
    applySystemUpdateBadge(data);
}

/** Le point orange suit la sonde : disponible → affiché, sinon retiré. */
function applySystemUpdateBadge(data) {
    if (updatesAvailableAnywhere(data)) showSystemUpdateBadgeDot();
    else removeSystemUpdateBadgeDot();
}

/** Retire le point orange et masque le slot vide (idempotent). */
function removeSystemUpdateBadgeDot() {
    const slot = document.getElementById('systemUpdateBadgeSlot');
    if (!slot) return;
    while (slot.firstChild) slot.removeChild(slot.firstChild);
    slot.classList.add('d-none');
}

/** Injecte le point orange cliquable dans le slot navbar (une seule fois). */
function showSystemUpdateBadgeDot() {
    const slot = document.getElementById('systemUpdateBadgeSlot');
    if (!slot || slot.childElementCount > 0) return;
    const dot = document.createElement('span');
    dot.setAttribute('data-action', 'openSystemUpdatesTab');
    dot.setAttribute('role', 'button');
    dot.setAttribute('aria-label', 'Mise à jour du Hub et du socle disponible');
    dot.setAttribute('title', 'Mise à jour du Hub/socle disponible — cliquez pour ouvrir le centre de mises à jour');
    dot.style.display = 'inline-block';
    dot.style.width = '10px';
    dot.style.height = '10px';
    dot.style.borderRadius = '50%';
    dot.style.background = UC_DOT_COLOR;
    dot.style.cursor = 'pointer';
    slot.classList.remove('d-none');
    slot.appendChild(dot);
}

/** data-action du point navbar : ouvre la page admin sur le centre. */
function openSystemUpdatesTab() {
    if (typeof showPage === 'function') showPage('admin');
    // Vue outil du hub cockpit : openHubTool déclenche loadUpdatesCenter(false).
    if (typeof openHubTool === 'function') openHubTool('updates');
}
