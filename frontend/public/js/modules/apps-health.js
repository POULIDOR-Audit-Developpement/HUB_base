// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

/**
 * Hub Application — Apps Health Dashboard
 *
 * Remplace l'ancien module discovery.js.
 * Fonctions globales pour compatibilite avec les handlers HTML inline.
 */

// ─── Chargement principal ─────────────────────────────────────────────

// Skeletons de premier chargement — mêmes classes de colonnes et mêmes
// dimensions verrouillées (AHC2_*_MIN_HEIGHT) que les cartes réelles : le
// remplacement skeleton → cartes pending → cartes santé ne déplace RIEN.
// Rendu statique (blocs gris), zéro animation — cf. HUBCSS/docs/
// PERFORMANCE.md : la seule animation tolérée du design system est le
// fade du scrim de modale.
function renderAppsHealthSkeletons(count) {
    var n = count || 12;
    var col = [];
    for (var i = 0; i < n; i++) col.push(
        '<div class="col-6 col-md-4 col-lg-3 col-xl-2" data-skeleton="1">'
        + '<div style="position:relative;background:#fff;border:1px solid #e2e8f0;border-radius:10px;'
        + 'box-shadow:0 1px 2px rgba(15,23,42,.05);display:flex;flex-direction:column;min-height:' + AHC2_CARD_MIN_HEIGHT + ';">'
        + '<div style="background:linear-gradient(135deg,#f8fafc,#ffffff);border-radius:10px 10px 0 0;padding:8px 9px 7px;display:flex;gap:7px;align-items:center;">'
        + '<div style="width:26px;height:26px;border-radius:7px;background:#e2e8f0;flex:none;"></div>'
        + '<div style="min-width:0;flex:1;">'
        + '<div style="height:12px;width:70%;background:#e2e8f0;border-radius:4px;margin:1px 0 3px;"></div>'
        + '<div style="height:9px;width:45%;background:#f1f5f9;border-radius:4px;"></div>'
        + '</div></div>'
        + '<div style="padding:6px 9px 7px;min-height:' + AHC2_BODY_MIN_HEIGHT + ';">'
        + '<div style="display:flex;justify-content:space-between;gap:6px;padding:1.5px 0;">'
        + '<div style="height:9px;width:38%;background:#f1f5f9;border-radius:4px;"></div>'
        + '<div style="height:9px;width:26%;background:#f1f5f9;border-radius:4px;"></div></div>'
        + '<div style="display:flex;justify-content:space-between;gap:6px;padding:1.5px 0;">'
        + '<div style="height:9px;width:30%;background:#f1f5f9;border-radius:4px;"></div>'
        + '<div style="height:9px;width:34%;background:#f1f5f9;border-radius:4px;"></div></div>'
        + '</div>'
        + '<div style="margin-top:auto;padding:5px 34px 7px 9px;">'
        + '<div style="height:9px;width:55%;background:#f1f5f9;border-radius:4px;"></div></div>'
        + '</div></div>');
    return col.join('');
}

var _healthRenderSeq = 0;      // anti-course : le dernier loadAppsHealth gagne

async function loadAppsHealth() {
    const btn = document.getElementById('appsHealthRefreshBtn');
    btn.disabled = true;
    btn.innerHTML = '<span class="spinner-border spinner-border-sm me-1"></span>Sondage…';
    const seq = ++_healthRenderSeq;

    // 0) Cache de session : les dernières valeurs connues (réponse fraîche du
    //    précédent sondage complet, < TTL) s'affichent IMMÉDIATEMENT — pas
    //    d'état « checking », pas de skeletons. Le sondage complet suit et
    //    met à jour (hauteurs verrouillées : aucune replanification). En cas
    //    d'échec de sondage, ce cache reste le dernier état connu affiché.
    var cached = readCachedHealth();
    if (cached && seq === _healthRenderSeq) {
        await renderAppsHealth(cached.data, { from_cache_age_s: cached.age_s });
    }

    // 1) Premier affichage seulement (grille sans carte réelle rendue —
    //    loader initial ou vide, et AUCUN cache utilisable) : skeletons à
    //    dimensions réelles. Un re-sondage (bouton, SSE) garde l'existant :
    //    on ne remet JAMAIS des skeletons sur une grille déjà peuplée
    //    (anti-clignotement).
    var grid0 = document.getElementById('appsHealthGrid');
    if (!cached && grid0 && !grid0.querySelector('[data-slug]')) {
        grid0.innerHTML = renderAppsHealthSkeletons(12);
    }

    // 2) Rendu IMMÉDIAT (SANS cache utilisable) : liste des apps (lecture DB,
    //    rapide) en état « vérification… » — plus d'écran vide pendant le
    //    sondage du parc. Périmètre IDENTIQUE à /apps/health (is_active &&
    //    !is_unmanaged) : sinon les apps désactivées / non gérées s'affichent
    //    en « Sondage… » puis disparaissent au rendu final (flash de la
    //    grille au chargement).
    if (!cached) try {
        const listing = await api.getAllApps('false');
        const raw = Array.isArray(listing) ? listing : (listing.apps || []);
        const probeable = raw.filter(function (a) {
            return a.is_active !== false && a.is_unmanaged !== true;
        });
        const apps = probeable.map(function (a) {
            return { name: a.name, slug: a.slug, icon: a.icon, color: a.color,
                     is_system_app: a.is_system_app, version: a.version || a.app_version || '' };
        });
        // La liste rapide exclut les apps système — on rend la carte HUB aussi.
        if (!apps.some(function (a) { return a.slug === 'hub'; })) {
            apps.unshift({ name: 'Hub', slug: 'hub', icon: 'bi-grid-3x3-gap-fill',
                           color: '#495057', is_system_app: true, version: '' });
        }
        if (seq === _healthRenderSeq) renderAppsHealthPending(apps);
    } catch (e) {
        // Non bloquant : le sondage complet rendra les cartes de toute façon.
    }

    // 3) Sondage santé complet (long — timeouts des apps offline) → re-render
    //    en place + cache de session rafraîchi (renderAppsHealth).
    try {
        const result = await api.getAppsHealth();
        if (seq === _healthRenderSeq) await renderAppsHealth(result);
    } catch (error) {
        console.error('Erreur chargement health:', error);
        if (seq === _healthRenderSeq) {
            showToast('Erreur', 'Impossible de sonder les applications', 'danger');
        }
    } finally {
        btn.disabled = false;
        btn.innerHTML = '<i class="bi bi-arrow-clockwise me-1"></i>Rafraichir';
    }
}

// ─── Rendu intermédiaire (liste rapide, avant le sondage) ─────────────

function renderAppsHealthPending(apps) {
    const sumEl = document.getElementById('appsHealthSummary');
    sumEl.innerHTML = '<span class="spinner-border spinner-border-sm me-1" style="width:11px;height:11px;"></span> Vérification de '
        + apps.length + ' apps en cours…';

    const grid = document.getElementById('appsHealthGrid');
    grid.innerHTML = apps.map(function (a) {
        var item = {
            name: a.name, slug: a.slug, icon: a.icon, color: a.color,
            is_system_app: a.is_system_app, status: 'checking',
        };
        _healthBySlug[a.slug] = item;
        return renderAppCard(item);
    }).join('');
    _applyHealthFilters();
}

// Cache des dernières données santé par slug — alimente les mises à jour
// ciblées SSE (updateAppsHealthCard) sans re-sonder l'API.
var _healthBySlug = {};

// Cache des bandeaux d'activité par carte — le contenu du bandeau est une
// fonction PURE de ce cache (_stateBannerHTML) : le re-render SSE d'une
// carte (updateAppsHealthCard) ou le re-sondage complet le restaure donc
// sans capture DOM fragile.
var _activityBySlug = {}; // slug -> { label, detail?, step?, total? }

// Cache de SESSION des dernières valeurs de santé — même philosophie que le
// centre « Mises à jour » (checks en session) : au rechargement de la page ou
// au re-sondage, les dernières valeurs connues s'affichent IMMÉDIATEMENT
// (pas d'état « checking », pas de skeletons), le sondage complet suit et
// met à jour. Écrit UNIQUEMENT sur une réponse fraîche du sondage complet ;
// en cas d'échec de sondage, le cache est conservé (dernier état connu).
var AHC2_CACHE_KEY = 'appsHealth.v1';
var AHC2_CACHE_TTL_MS = 10 * 60 * 1000; // au-delà : valeurs trop vieilles → comportement « premier chargement »

function cacheHealth(data) {
    try {
        sessionStorage.setItem(AHC2_CACHE_KEY, JSON.stringify({
            fetched_at: new Date().toISOString(),
            data: data,
        }));
    } catch (e) {
        // Quota dépassé / navigation privée : le cache est un confort, jamais
        // une dépendance — silencieux.
    }
}

function readCachedHealth() {
    try {
        var raw = sessionStorage.getItem(AHC2_CACHE_KEY);
        if (!raw) return null;
        var parsed = JSON.parse(raw);
        var ts = parsed && parsed.fetched_at ? Date.parse(parsed.fetched_at) : NaN;
        if (!Number.isFinite(ts) || (Date.now() - ts) > AHC2_CACHE_TTL_MS) return null;
        var data = parsed && parsed.data;
        if (!data || !Array.isArray(data.apps) || !data.apps.length || !data.summary) return null;
        return { data: data, age_s: Math.max(0, Math.round((Date.now() - ts) / 1000)) };
    } catch (e) {
        return null; // JSON corrompu / storage inaccessible : comportement standard
    }
}

// Stabilité layout (anti-CLS) : dimensions VERROUILLÉES des cartes santé,
// calées sur la hauteur NATURELLE du cas nominal max (online : corps 2 lignes
// = 51px, carte = 143px — mesuré en runtime). Le corps réserve ces 2 lignes
// quel que soit l'état (checking / stopped / aucune donnée) : le passage
// cartes pending → santé complète ne déplace plus rien, et le re-rendu SSE
// non plus. Les skeletons de premier chargement partagent ces valeurs
// (rendu statique, zéro animation — cf. HUBCSS/docs/PERFORMANCE.md).
var AHC2_BODY_MIN_HEIGHT = '51px';
var AHC2_CARD_MIN_HEIGHT = '143px';

// Helper global : l'activité est posée/levée par les fonctions déclencheuses
// (runAppAction, deployBranch) et par le polling du modal atelier
// (workshop-ui.js, chargé APRÈS ce fichier). Chaque écriture re-rend le
// bandeau de la carte concernée.
window.AppHealthActivity = {
    // Pose l'activité d'un slug (act = {label, detail?, step?, total?}).
    set: function (slug, act) {
        _activityBySlug[slug] = act || {};
        renderStateBanner(slug);
    },
    // Lève l'activité d'un slug — tout chemin de sortie d'une opération
    // doit passer ici (jamais de bandeau bloqué).
    clear: function (slug) {
        delete _activityBySlug[slug];
        renderStateBanner(slug);
    },
    // Activité en cours pour un slug (ou null) — garde anti double-clic.
    get: function (slug) {
        return _activityBySlug[slug] || null;
    },
};

async function renderAppsHealth(data, opts) {
    const fromCache = !!(opts && opts.from_cache_age_s != null);
    const summary = data.summary;
    const sumEl = document.getElementById('appsHealthSummary');
    sumEl.innerHTML =
        '<span style="color:#16a34a;">●</span> ' + summary.online + ' en ligne · ' +
        '<span style="color:#dc2626;">●</span> ' + summary.offline + ' hors ligne' +
        (summary.degraded > 0 ? ' · <span style="color:#f59e0b;">●</span> ' + summary.degraded + ' degrade' : '') +
        (summary.stopped > 0 ? ' · <span style="color:#94a3b8;">●</span> ' + summary.stopped + ' stoppée(s)' : '') +
        ' · ' + summary.total + ' apps' +
        (fromCache
            ? ' · <span title="Valeurs du cache de session — le sondage complet est en cours">il y a '
              + opts.from_cache_age_s + ' s</span>'
            : '') +
        '<span style="float:right;display:inline-block;font-size:9.5px;background:#eef2ff;color:#4338ca;'
        + 'border-radius:5px;padding:2px 6px;font-weight:600;">Live SSE · maj au changement</span>';

    // Alimente le cache par slug AVANT le rendu (les cartes ciblées SSE s'y réfèrent)
    _healthBySlug = {};
    (data.apps || []).forEach(function (a) { _healthBySlug[a.slug] = a; });

    const grid = document.getElementById('appsHealthGrid');
    grid.innerHTML = data.apps.map(app => renderAppCard(app)).join('');
    // Le filtre actif doit s'appliquer dès ce re-rendu complet (sinon la grille
    // réapparaît non filtrée jusqu'aux mises à jour SSE ciblées).
    _applyHealthFilters();

    // Cache de session : uniquement des données FRAÎCHES (réponse du sondage
    // complet). Un rendu depuis le cache ne réécrit pas fetched_at — l'âge
    // affiché reste exact.
    if (!fromCache) cacheHealth(data);

    // États atelier : rendus DIRECTEMENT par renderAppCard depuis le payload
    // agrégé (app.workshop) — plus de vague de N x GET /{slug}/workshop.
}

function formatUptime(seconds) {
    if (seconds == null || isNaN(seconds)) return '';
    var s = Math.floor(seconds);
    if (s < 60) return s + 's';
    if (s < 3600) return Math.floor(s / 60) + 'min';
    if (s < 86400) {
        var h = Math.floor(s / 3600);
        var m = Math.floor((s % 3600) / 60);
        return m > 0 ? h + 'h ' + m + 'min' : h + 'h';
    }
    return Math.floor(s / 86400) + 'j';
}

// ─── Styles de la carte compacte (injectés une seule fois) ─────────────
// Le fichier reste en style inline ; seules les règles impossibles en
// inline (états hover/disabled, menu display, spinner keyframes) vivent ici.
// Zéro transition/animation hormis la rotation du spinner fonctionnel
// (indicateur d'action en cours, pas une déco — cf. PERFORMANCE).
function _injectHealthCardStyles() {
    if (document.getElementById('ahc2-styles')) return;
    var st = document.createElement('style');
    st.id = 'ahc2-styles';
    st.textContent =
        // Menu ⋯ : instantané (display none/block, aucune transition).
        // Ancré au coin bas-droit de la carte (au-dessus du bouton ⋯, lui-même
        // fixé au coin) — le flip vertical de _flipMenuInViewport l'abaisse
        // sous le bouton seulement s'il déborderait en haut du viewport.
        '.ahc2-menu{position:absolute;top:auto;bottom:30px;right:7px;z-index:60;min-width:158px;background:#fff;'
        + 'border:1px solid #e2e8f0;border-radius:9px;box-shadow:0 8px 24px rgba(15,23,42,.14);padding:4px;display:none;}'
        // Stabilité de layout : le corps réserve 2 lignes de métriques et le
        // footer 2 lignes de chips (slots cachés systématiques) — les vagues
        // de chargement (health → chips atelier) ne changent plus la hauteur
        // de carte, donc plus rien ne glisse sous un menu ouvert.
        + '.ahc2-body{min-height:44px;}'
        + '.ahc2-foot{min-height:47px;align-content:flex-start;}'
        // Bouton ⋯ : hors du flux du footer, fixé au coin bas-droit de la
        // carte — jamais wrappé seul sur une ligne.
        + '.ahc2-more{position:absolute;right:7px;bottom:4px;}'
        + '.ahc2-menu.open{display:block;}'
        + '.ahc2-menu button{display:flex;align-items:center;gap:8px;width:100%;text-align:left;background:none;border:0;'
        + 'border-radius:6px;padding:6px 8px;font-size:12px;color:#1e293b;cursor:pointer;}'
        + '.ahc2-menu button:hover{background:#f1f5f9;}'
        + '.ahc2-menu button.danger{color:#dc2626;}'
        + '.ahc2-menu button:disabled{color:#cbd5e1;cursor:not-allowed;}'
        + '.ahc2-menu button:disabled:hover{background:none;}'
        + '.ahc2-menu .sep{height:1px;background:#eef2f6;margin:4px 2px;}'
        + '.ahc2-menu .mi{width:14px;text-align:center;font-size:11px;flex:none;}'
        // Bouton ⋯ + état occupé
        + '.ahc2-more:hover{background:#f8fafc;color:#0f172a;}'
        + '.ahc2-more.loading{pointer-events:none;border-color:transparent;}'
        // Panneaux dépliants (atelier / branches) sous la carte
        + '.ahc2-panel{margin:0 9px 9px;border:1px solid #e2e8f0;border-radius:8px;background:#f8fafc;'
        + 'padding:8px 9px;font-size:11px;color:#475569;}'
        // Spinner fonctionnel (rotation uniquement)
        + '.ahc2-spinner{width:12px;height:12px;border:2px solid #cbd5e1;border-top-color:#4f46e5;border-radius:50%;'
        + 'animation:ahc-spin .9s linear infinite;}'
        + '@keyframes ahc-spin{to{transform:rotate(360deg);}}';
    document.head.appendChild(st);
}

// Ligne métrique compacte du corps de carte
function _cardLine(k, v, tone) {
    var color = tone === 'err' ? '#dc2626' : (tone === 'warn' ? '#d97706' : '#0f172a');
    return '<div style="display:flex;justify-content:space-between;gap:6px;font-size:10.5px;color:#475569;padding:1.5px 0;">'
        + '<span style="color:#94a3b8;flex:none;">' + escapeHtml(k) + '</span>'
        + '<span title="' + escapeHtml(v) + '" style="font-weight:600;color:' + color
        + ';font-variant-numeric:tabular-nums;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">'
        + escapeHtml(v) + '</span></div>';
}

// Carte : état du corps selon les données DISPONIBLES — plus aucun slot « — » fixe.
function _cardBodyLines(app) {
    var latency = app.latency_ms ? app.latency_ms + ' ms' : '';
    var uptime = formatUptime(app.uptime_seconds);
    var lines = [];
    if (app.status === 'checking') {
        lines.push(_cardLine('Sondage', 'en cours…'));
        return lines.join('');
    }
    // Un arrêt délibéré n'est pas une erreur : motif neutre gris (pas de rouge).
    if (app.status === 'stopped') {
        lines.push(_cardLine('État', 'Conteneurs arrêtés'));
        return lines.join('');
    }
    if (latency) lines.push(_cardLine('Latence', latency));
    if (uptime) lines.push(_cardLine('Uptime', uptime));
    if (app.error) {
        var short = String(app.error).split('\n')[0].substring(0, 60);
        lines.push(_cardLine('Erreur', short, 'err'));
    }
    // App joignable mais sans aucune donnée santé exploitable (pas d'endpoint
    // /health standard) — ne s'applique pas aux apps système (HUB auto-sondé).
    if (!lines.length) {
        lines.push(_cardLine('Santé', 'aucune donnée'));
    }
    return lines.join('');
}

// Carte : pastille dot colorée par statut avec halo (maquette .ahc2-dot)
function _cardDot(app) {
    var dot = {
        checking: { bg: '#cbd5e1', halo: '#f1f5f9', text: 'Vérification…' },
        online:   { bg: '#16a34a', halo: '#dcfce7', text: 'ONLINE' },
        offline:  { bg: '#dc2626', halo: '#fee2e2', text: 'OFFLINE' },
        degraded: { bg: '#d97706', halo: '#fef3c7', text: 'DEGRADED' },
        // Arrêt volontaire : gris neutre, jamais une couleur d'alerte.
        stopped:  { bg: '#94a3b8', halo: '#e2e8f0', text: 'STOPPÉE' },
    }[app.status] || { bg: '#cbd5e1', halo: '#f1f5f9', text: app.status || 'unknown' };
    var title = dot.text + (app.error ? ' — ' + String(app.error).split('\n')[0] : '');
    return '<span title="' + escapeHtml(title) + '" style="margin-left:auto;flex:none;width:10px;height:10px;border-radius:50%;'
        + 'background:' + dot.bg + ';box-shadow:0 0 0 3px ' + dot.halo + ';"></span>';
}

// Bandeau d'état d'une carte — zone UNIQUE entre corps et panneaux : le
// bandeau d'activité (bleu) si une activité est posée sur le slug, sinon rien.
// Vide : slot caché (display:none) — zéro impact layout, le footer ne wrappe
// jamais différemment entre le premier rendu et le remplissage du cache.
function _stateBannerHTML(slug) {
    var act = _activityBySlug[slug];
    if (!act) {
        return '<div id="state-banner-' + slug + '" style="display:none;"></div>';
    }
    // Bandeau d'activité (bleu) : spinner + libellé + détail optionnel
    // + progression « n/total » + barre statique (step/total présents seulement).
    var bar = '';
    if (act.step != null && act.total) {
        var pct = Math.round((act.step / act.total) * 100);
        bar = '<div style="display:flex;align-items:center;gap:6px;margin-top:3px;">'
            + '<div style="flex:1;height:4px;background:#bfdbfe;border-radius:2px;overflow:hidden;">'
            + '<div style="width:' + escapeHtml(String(pct)) + '%;height:100%;background:#2563eb;"></div></div>'
            + '<span style="flex:none;font-size:9px;font-weight:700;color:#1d4ed8;font-variant-numeric:tabular-nums;">'
            + escapeHtml(String(act.step)) + '/' + escapeHtml(String(act.total)) + '</span></div>';
    }
    var inner = '<div style="margin:0 9px 6px;background:#eff6ff;border:1px solid #bfdbfe;border-radius:8px;padding:6px 8px;">'
        + '<div style="display:flex;align-items:center;gap:7px;">'
        + '<span class="ahc2-spinner" style="flex:none;"></span>'
        + '<span style="min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font-size:10.5px;font-weight:700;color:#1d4ed8;">'
        + escapeHtml(act.label || '') + '</span></div>'
        + (act.detail
            ? '<div style="padding-left:19px;margin-top:2px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font-size:9.5px;color:#3b82f6;">'
              + escapeHtml(act.detail) + '</div>'
            : '')
        + bar
        + '</div>';
    return '<div id="state-banner-' + slug + '">' + inner + '</div>';
}

// Re-rend le bandeau d'activité d'une carte (slot #state-banner-<slug>) et
// resynchronise la visibilité de la version du footer (appver-<slug>) :
// visible seulement si la version réelle (data-real="1") est présente —
// un slot réservé caché (placeholder v0.0.0, sans data-real) ne doit
// jamais devenir visible.
function renderStateBanner(slug) {
    var slot = document.getElementById('state-banner-' + slug);
    if (slot) slot.outerHTML = _stateBannerHTML(slug);
    var ver = document.getElementById('appver-' + slug);
    if (ver) ver.style.visibility = ver.getAttribute('data-real') ? '' : 'hidden';
}

function renderAppCard(app) {
    _injectHealthCardStyles();
    var isSystemApp = app.is_system_app === true || app.slug === 'hub';

    // Carte compacte (maquette validée « après ») : 6 par ligne ≥1200px,
    // en-tête resserré + pastille dot, corps à données présentes seulement.
    // App volontairement arrêtée : tête en tons neutres gris — pas une erreur.
    var headGrad = {
        checking: 'linear-gradient(135deg,#f8fafc,#ffffff)',
        online:   'linear-gradient(135deg,#e9f9f0,#d8f3e5)',
        offline:  'linear-gradient(135deg,#fee9e7,#fde3e3)',
        degraded: 'linear-gradient(135deg,#fef4d6,#fdeebc)',
        stopped:  'linear-gradient(135deg,#f1f5f9,#e9eef3)',
    }[app.status] || 'linear-gradient(135deg,#f8fafc,#ffffff)';

    var icon = escapeHtml(app.icon || 'bi-app');
    var color = escapeHtml(app.color || '#6c757d');
    var name = escapeHtml(app.name);
    var slug = escapeHtml(app.slug);
    var version = app.version || '';

    var hubLabel = app.hub_connected === true ? 'Hub ✓'
        : (app.hub_connected === false ? 'Hub ✗' : 'Hub —');

    // Badge « Système » (chip indigo) — dans le footer, comme la maquette.
    var systemChip = isSystemApp
        ? '<span title="Application système (noyau HUB)" style="display:inline-block;font-size:8.5px;font-weight:700;'
          + 'background:#eef2ff;color:#4338ca;border-radius:5px;padding:2px 6px;">SYSTÈME</span><span style="color:#cbd5e1;">·</span>'
        : '';

    // Version courante — slot réservé si inconnue au premier rendu (vague
    // /apps/all) : largeur fixe cachée, la vraie version arrive avec /health.
    var versionSpan = version
        ? '<span id="appver-' + slug + '" data-real="1" title="Version déployée">v' + escapeHtml(version) + '</span><span style="color:#cbd5e1;">·</span>'
        : '<span id="appver-' + slug + '" style="visibility:hidden;">v0.0.0·</span>';

    // Bandeau d'activité — rendu depuis le cache module, inséré entre le
    // corps et les panneaux (voir _stateBannerHTML).
    var stateBanner = _stateBannerHTML(slug);

    // Compteur de conteneurs — slot RÉSERVÉ (placeholder caché de largeur max)
    // tant que le backend ne le fournit pas : la composition du footer est
    // identique du premier rendu au remplissage, le wrap ne change jamais.
    var contSpan = (app.containers_count != null)
        ? '<span style="color:#cbd5e1;">·</span><span title="Conteneurs de l\'application">' + escapeHtml(String(app.containers_count)) + ' cont.</span>'
        : '<span style="visibility:hidden;">·99 cont.</span>';

    // Chip atelier — rendu DIRECT depuis le payload agrégé (app.workshop,
    // champ ajouté à /apps/health) : plus de N x GET /{slug}/workshop après
    // le rendu. Placeholder caché si état absent/inconnu (stabilité layout).
    var wsState = (!isSystemApp && app.workshop && typeof app.workshop === 'object') ? app.workshop : null;
    var wsChip = isSystemApp ? ''
        : '<span id="ws-chip-' + slug + '"' + (wsState ? '' : ' style="visibility:hidden;"') + '>'
        + (wsState && typeof _workshopChipInner === 'function' ? _workshopChipInner(slug, wsState) : '+ Atelier')
        + '</span>';
    var wsPanel = isSystemApp ? ''
        : '<div id="workshop-panel-' + slug + '" class="ahc2-panel" style="display:none;"></div>';

    // Panneau branches — chargé à la demande par toggleBranches (jamais au rendu)
    var branchPanel = isSystemApp ? ''
        : '<div id="branch-panel-' + slug + '" class="ahc2-panel" style="display:none;"></div>';

    // Menu ⋯ unique (dropdown vanilla, instantané) — absent pour les apps système.
    // Items activés selon le statut : Démarrer si stopped|offline ; Arrêter +
    // Redémarrer + Socle si online|degraded ; Logs / Branches toujours.
    var moreMenu = '';
    if (!isSystemApp) {
        var st = app.status || 'checking';
        var canStart = (st === 'stopped' || st === 'offline');
        var canStopRestart = (st === 'online' || st === 'degraded');
        var dis = function (ok) { return ok ? '' : ' disabled'; };
        moreMenu =
            '<button type="button" class="ahc2-more" id="moreBtn_' + slug + '" data-action="toggleHealthMenu" data-args="$el"'
            + ' title="Actions" aria-label="Actions" aria-haspopup="true" aria-expanded="false"'
            + ' style="width:22px;height:20px;border:1px solid #e2e8f0;background:#fff;border-radius:6px;'
            + 'font-size:12px;line-height:1;color:#64748b;cursor:pointer;display:flex;align-items:center;justify-content:center;padding:0;flex:none;">⋯</button>'
            + '<div class="ahc2-menu" id="health-menu-' + slug + '" role="menu">'
            + '<button role="menuitem"' + dis(canStart) + ' data-action="runAppAction" data-arg1="' + slug + '" data-arg2="start"><span class="mi">▶</span> Démarrer</button>'
            + '<button role="menuitem" class="danger"' + dis(canStopRestart) + ' data-action="runAppAction" data-arg1="' + slug + '" data-arg2="stop"><span class="mi">■</span> Arrêter</button>'
            + '<button role="menuitem"' + dis(canStopRestart) + ' data-action="runAppAction" data-arg1="' + slug + '" data-arg2="restart"><span class="mi">⟳</span> Redémarrer</button>'
            + '<div class="sep"></div>'
            + '<button role="menuitem" data-action="showLogs" data-arg1="' + slug + '"><span class="mi">📋</span> Logs</button>'
            + '<button role="menuitem"' + dis(canStopRestart) + ' data-action="socleCheck" data-arg1="' + slug + '"><span class="mi">🩺</span> Socle</button>'
            + '<button role="menuitem" data-action="toggleBranches" data-arg1="' + slug + '"><span class="mi">🌿</span> Branches</button>'
            + '</div>';
    }

    return (
        '<div class="col-6 col-md-4 col-lg-3 col-xl-2" data-slug="' + slug + '"' +
        ' data-status="' + escapeHtml(app.status || 'checking') + '"' +
        ' data-ws="' + (wsState && wsState.exists ? '1' : '0') + '"' +
        ' data-search="' + escapeHtml((app.name + ' ' + app.slug).toLowerCase()) + '">' +
        '<div style="position:relative;background:#fff;border:1px solid #e2e8f0;border-radius:10px;box-shadow:0 1px 2px rgba(15,23,42,.05);display:flex;flex-direction:column;height:100%;min-height:' + AHC2_CARD_MIN_HEIGHT + ';overflow:visible;">' +
            '<div style="background:' + headGrad + ';border-radius:10px 10px 0 0;padding:8px 9px 7px;display:flex;gap:7px;align-items:center;">' +
                '<div style="width:26px;height:26px;border-radius:7px;background:' + color + ';display:flex;align-items:center;justify-content:center;color:#fff;font-size:12px;flex:none;">' +
                    '<i class="bi ' + icon + '"></i>' +
                '</div>' +
                '<div style="min-width:0;">' +
                    '<div style="font-size:12px;font-weight:700;color:#0f172a;line-height:1.2;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">' + name + '</div>' +
                    '<div style="display:block;font-size:9.5px;font-weight:500;color:#64748b;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">' + slug + '</div>' +
                '</div>' +
                _cardDot(app) +
            '</div>' +
            '<div class="ahc2-body" id="appbody-' + slug + '" style="padding:6px 9px 7px;min-height:' + AHC2_BODY_MIN_HEIGHT + ';">' +
                _cardBodyLines(app) +
            '</div>' +
            stateBanner +
            wsPanel +
            branchPanel +
            '<div class="ahc2-foot" style="margin-top:auto;padding:5px 34px 7px 9px;display:flex;align-items:center;flex-wrap:wrap;font-size:9.5px;color:#94a3b8;gap:4px;">' +
                systemChip +
                versionSpan +
                '<span title="Intégration Hub">' + hubLabel + '</span>' +
                contSpan +
                wsChip +
                moreMenu +
            '</div>' +
        '</div>' +
        '</div>'
    );
}

// ─── Branches (lookup à la demande → atelier) ─────────────────────────

var _branchesCache = {};      // slug -> { ts, data } (cache client 30 s)
var _BRANCHES_TTL_MS = 30000;

async function toggleBranches(slug) {
    var panel = document.getElementById('branch-panel-' + slug);
    if (!panel) return;
    if (panel.style.display !== 'none') { panel.style.display = 'none'; return; }
    panel.style.display = '';
    var cached = _branchesCache[slug];
    if (cached && Date.now() - cached.ts < _BRANCHES_TTL_MS) {
        _renderBranchPanel(slug, cached.data, true);
        return;
    }
    await refreshBranches(slug);
}

async function refreshBranches(slug) {
    var panel = document.getElementById('branch-panel-' + slug);
    if (!panel) return;
    panel.innerHTML = '<div style="padding:8px;background:#f8fafc;border:1px dashed #cbd5e1;border-radius:6px;font-size:11.5px;color:#64748b;display:flex;align-items:center;gap:8px;">'
        + '<span class="spinner-border spinner-border-sm" style="width:12px;height:12px;color:#7c3aed;"></span>'
        + 'Chargement des branches…</div>';
    try {
        var data = await api.getAppBranches(slug);
        _branchesCache[slug] = { ts: Date.now(), data: data };
        _renderBranchPanel(slug, data, false);
    } catch (e) {
        panel.innerHTML = '<div style="font-size:11.5px;color:#b91c1c;background:#fef2f2;border-radius:6px;padding:6px 8px;">'
            + escapeHtml(e.message || 'Erreur inconnue') + '</div>';
    }
}

function _renderBranchPanel(slug, data, fromCache) {
    var panel = document.getElementById('branch-panel-' + slug);
    if (!panel) return;
    if (!data.ok) {
        var hint = data.repo_configured ? ''
            : ' <button data-action="showGitConfigModal" data-arg1="' + escapeHtml(slug) + '"'
              + ' class="btn btn-sm btn-outline-secondary py-0 px-2" style="font-size:10px;">Configurer le dépôt git</button>';
        panel.innerHTML = '<div style="font-size:11.5px;color:#92400e;background:#fffbeb;border:1px solid #fcd34d;border-radius:6px;padding:6px 8px;">'
            + escapeHtml(data.error || 'Branches indisponibles.') + hint + '</div>';
        return;
    }
    var options = data.branches.map(function (b) {
        var label = b.name + (b.name === data.default_branch ? '  (défaut)' : '');
        return '<option value="' + escapeHtml(b.name) + '">' + escapeHtml(label) + '</option>';
    }).join('');
    var cachedNote = fromCache ? ' · cache' : '';
    panel.innerHTML =
        '<div style="padding:9px 10px;background:#f8fafc;border:1px solid #e2e8f0;border-radius:6px;">'
        + '<div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:6px;">'
            + '<span style="font-size:10px;font-weight:700;color:#7c3aed;text-transform:uppercase;letter-spacing:.6px;">🌿 Branche → atelier</span>'
            + '<span data-action="refreshBranches" data-arg1="' + escapeHtml(slug) + '" role="button" title="Rafraîchir les branches" style="font-size:11px;color:#94a3b8;cursor:pointer;">↻' + cachedNote + '</span>'
        + '</div>'
        + '<div style="display:flex;gap:6px;">'
            + '<select id="branch-select-' + escapeHtml(slug) + '" class="form-select form-select-sm" style="font-size:12px;">' + options + '</select>'
            + '<button data-action="deployBranch" data-arg1="' + escapeHtml(slug) + '"'
            + ' class="btn btn-sm" style="background:#16a34a;border-color:#16a34a;color:#fff;font-weight:600;padding:3px 10px;font-size:11px;white-space:nowrap;"'
            + ' title="Envoyer cette branche dans l\'atelier (clone de DB, la prod n\'est pas touchée)">Déployer ▸</button>'
        + '</div>'
        + '<div style="font-size:10px;color:#94a3b8;margin-top:5px;">La branche part en atelier pour validation — la prod ne reçoit que du main (ship).</div>'
        + '</div>';
}

async function deployBranch(slug) {
    var sel = document.getElementById('branch-select-' + slug);
    var ref = sel ? sel.value : '';
    if (!ref) return;
    var st = window._workshopStates[slug];
    if (!st) {
        try { st = await api.getWorkshopState(slug); window._workshopStates[slug] = st; }
        catch (e) { st = { exists: false }; }
    }
    var operation = st.exists ? 'update' : 'create';
    try {
        // Bandeau d'activité dès le lancement (la création/màj d'atelier peut
        // prendre plusieurs secondes avant l'ouverture du modal de suivi).
        AppHealthActivity.set(slug, { label: 'Déploiement de la branche…' });
        var result = (operation === 'update')
            ? await api.updateWorkshop(slug, ref)
            : await api.createWorkshop(slug, ref);
        var panel = document.getElementById('branch-panel-' + slug);
        if (panel) panel.style.display = 'none';
        // Le polling du modal atelier prend le relais de l'activité
        // (workshop-ui.js) — on lève la nôtre AVANT l'ouverture du modal.
        AppHealthActivity.clear(slug);
        openWorkshopModal(slug, operation, result.operation_id);
    } catch (e) {
        AppHealthActivity.clear(slug);
        showToast('Atelier', e.message, 'danger');
    }
}

// ─── Socle-check (rapport d'intégration hub↔app) ──────────────────────

// Statuts des contrôles — mêmes pastilles/couleurs que la vue (#16a34a/#f59e0b/#dc2626)
var _SOCLE_STATUS = {
    pass: { color: '#16a34a' },
    warn: { color: '#f59e0b' },
    fail: { color: '#dc2626' },
};

function _socleScoreColor(passed) {
    return passed >= 7 ? '#16a34a' : (passed >= 4 ? '#f59e0b' : '#dc2626');
}

function _renderSocleReport(report) {
    var rows = (report.controls || []).map(function (c) {
        var st = _SOCLE_STATUS[c.status] || { color: '#9ca3af' };
        return '<div style="display:flex;align-items:baseline;gap:8px;padding:8px 0;border-bottom:1px solid #f1f5f9;">' +
            '<span style="color:' + st.color + ';font-size:13px;flex:none;">●</span>' +
            '<div style="flex:1;min-width:0;">' +
                '<div style="font-size:13px;font-weight:600;color:#0f172a;">' + escapeHtml(c.label || c.id || '') + '</div>' +
                '<div style="font-size:11.5px;color:#64748b;word-break:break-word;">' + escapeHtml(c.detail || '') + '</div>' +
            '</div>' +
            '<span style="flex:none;font-size:10.5px;color:#94a3b8;white-space:nowrap;">' +
                (c.duration_ms != null ? c.duration_ms + ' ms' : '') + '</span>' +
        '</div>';
    }).join('');

    return '<div style="display:flex;align-items:center;gap:12px;margin-bottom:4px;">' +
            '<span style="background:' + _socleScoreColor(report.passed) + ';color:#fff;font-size:13px;font-weight:700;padding:4px 10px;border-radius:6px;">' +
                escapeHtml(report.score || (report.passed + '/' + report.total)) + '</span>' +
            '<span style="font-size:12px;color:#334155;">app <strong>' + escapeHtml(report.app_version || '—') + '</strong>' +
                ' · hub <strong>' + escapeHtml(report.hub_version || '—') + '</strong></span>' +
            '<span style="margin-left:auto;font-size:11px;color:#94a3b8;">' +
                (report.total_ms != null ? report.total_ms + ' ms' : '') + '</span>' +
        '</div>' +
        '<div>' + rows + '</div>';
}

async function socleCheck(slug) {
    var btn = document.getElementById('socleCheckBtn_' + slug);
    if (btn) {
        btn.disabled = true;
        btn.innerHTML = '<span class="spinner-border spinner-border-sm"></span>';
    }
    var modal = _showModal('Contrôle du socle — ' + slug,
        '<div class="text-center py-4"><div class="spinner-border spinner-border-sm"></div> Contrôles en cours (jusqu\'à ~35 s)…</div>');
    try {
        var report = await api.socleCheck(slug);
        modal.querySelector('.modal-body').innerHTML = _renderSocleReport(report);
    } catch (error) {
        modal.querySelector('.modal-body').innerHTML =
            '<div class="alert alert-danger mb-0">Erreur : ' + escapeHtml(error.message) + '</div>';
    } finally {
        if (btn) {
            btn.disabled = false;
            btn.innerHTML = '🩺';
        }
    }
}

// ─── Actions runtime unifiées (start / stop / restart) ─────────────────
// Un seul point d'entrée runAppAction(slug, action) : confirmations, état
// « occupé » (spinner sur ⋯ + carte atténuée + bandeau d'activité), toast
// résultat PAR CONTENEUR (contrat containers: [{name, ok, state}]), puis
// re-sonde immédiate + confirmation à +5 s. L'anti-course _healthRenderSeq
// de loadAppsHealth fait foi sur les re-rendus concurrents.

var _RUN_ACTIONS = {
    start: {
        api: 'startApp', label: 'Démarrage', past: 'démarrés',
        confirm: function (slug) { return confirm('Démarrer ' + slug + ' ?'); },
    },
    stop: {
        api: 'stopApp', label: 'Arrêt', past: 'arrêtés',
        confirm: function (slug) { return confirm('Arrêter ' + slug + ' ? Cette action rendra l\'application indisponible.'); },
    },
    restart: {
        api: 'restartApp', label: 'Redémarrage', past: 'redémarrés',
        // Confirmation alignée sur start/stop : le misclick (menu déplacé par
        // un re-rendu, doigt qui dérape) ne doit jamais redémarrer une app
        // en production sans étape annulable.
        confirm: function (slug) { return confirm('Redémarrer ' + slug + ' ? L\'application sera indisponible quelques instants.'); },
    },
};

function _cssEscape(s) {
    if (window.CSS && CSS.escape) return CSS.escape(s);
    return String(s).replace(/[^a-zA-Z0-9_-]/g, '\\$&');
}

// Toast de résultat : PAR CONTENEUR si la réponse porte `containers`,
// sinon repli sur les contrats legacy ({message, ok} / {container_name, status}).
function _toastActionByContainer(action, slug, result) {
    var spec = _RUN_ACTIONS[action] || {};
    var title = spec.label || 'Action';
    var containers = result && Array.isArray(result.containers) ? result.containers : null;
    if (containers && containers.length) {
        var ok = containers.filter(function (c) { return c && c.ok; });
        if (ok.length === containers.length) {
            showToast(title, ok.length + '/' + containers.length + ' conteneurs ' + (spec.past || 'traités') + ' — ' + slug, 'success');
        } else {
            var fails = containers.filter(function (c) { return !c || !c.ok; })
                .map(function (c) { return (c && c.name ? c.name : '?') + (c && c.state ? ' (' + c.state + ')' : ''); })
                .join(', ');
            showToast(title, ok.length + '/' + containers.length + ' conteneurs ' + (spec.past || 'traités') + ' — échec : ' + fails, 'danger');
        }
        return;
    }
    if (!result) { showToast(title, slug, 'info'); return; }
    if (result.message) showToast(title, result.message, result.ok === false ? 'danger' : 'success');
    else if (result.container_name) showToast(title, result.container_name + ': ' + result.status, 'success');
    else showToast(title, slug, 'info');
}

async function runAppAction(slug, action) {
    var spec = _RUN_ACTIONS[action];
    if (!spec) return;
    var btn = document.getElementById('moreBtn_' + slug);
    if (btn && btn.classList.contains('loading')) return; // anti double-clic
    if (spec.confirm && !spec.confirm(slug)) return;
    // Bandeau d'activité sur la carte : visible immédiatement après confirm,
    // avant même le premier retour réseau (remplace l'ancienne ligne « Action… »).
    AppHealthActivity.set(slug, { label: spec.label + '…' });
    _closeAllHealthMenus();

    // État « occupé » : spinner sur le bouton ⋯ (rotation seule — indicateur
    // fonctionnel), carte légèrement atténuée ; le bandeau d'activité est
    // déjà posé ci-dessus (re-rendu par les caches, survit aux re-rendus SSE).
    var col = document.querySelector('#appsHealthGrid > [data-slug="' + _cssEscape(slug) + '"]');
    if (btn) { btn.classList.add('loading'); btn.innerHTML = '<span class="ahc2-spinner"></span>'; btn.title = 'Action en cours'; }
    if (col) col.style.opacity = '.75';

    try {
        var result = await api[spec.api](slug);
        _toastActionByContainer(action, slug, result);
        if (!result || result.ok !== false) {
            // Re-sonde IMMÉDIATE + confirmation à +5 s (l'état docker peut
            // encore basculer) — remplace l'ancien setTimeout 3 s à l'aveugle.
            loadAppsHealth();
            setTimeout(function () { loadAppsHealth(); }, 5000);
        }
    } catch (error) {
        // Erreur réseau / refus API : toast danger avec le message renvoyé.
        showToast('Erreur', (error && error.message) || 'Erreur inconnue', 'danger');
    } finally {
        // Bandeau levé EN PREMIER : tout chemin de sortie doit le faire
        // disparaître, avant la restauration du bouton.
        AppHealthActivity.clear(slug);
        // En succès le re-sonde re-rend la grille (carte neuve) ; en échec on
        // restaure le bouton pour ne pas laisser la carte bloquée « occupée ».
        if (btn) { btn.classList.remove('loading'); btn.innerHTML = '⋯'; btn.title = 'Actions'; }
        if (col) col.style.opacity = '';
    }
}

async function showLogs(slug) {
    var modal = _showModal('Logs — ' + slug, '<div class="text-center py-4"><div class="spinner-border spinner-border-sm"></div> Chargement…</div>');
    try {
        var result = await api.getAppLogs(slug, 150, 'api');
        var lines = result.lines || '(aucun log)';
        modal.querySelector('.modal-body').innerHTML =
            '<pre style="font-size:11px;line-height:1.4;max-height:60vh;overflow:auto;background:#1e293b;color:#e2e8f0;padding:12px;border-radius:6px;">' + escapeHtml(lines) + '</pre>';
    } catch (error) {
        modal.querySelector('.modal-body').innerHTML =
            '<div class="alert alert-danger">Erreur: ' + escapeHtml(error.message) + '</div>';
    }
}

/**
 * Ferme le modal de santé des apps (data-action du btn-close du modal généré)
 */
function closeAppsHealthModal() {
    var modal = document.getElementById('appsHealthModal');
    if (modal) modal.remove();
}

// ─── Modal utilitaire ─────────────────────────────────────────────────

function _showModal(title, bodyHtml) {
    // Supprime un eventuel modal precedent
    var existing = document.getElementById('appsHealthModal');
    if (existing) existing.remove();

    var html =
        '<div class="modal fade show" id="appsHealthModal" tabindex="-1" style="display:block;background:rgba(0,0,0,0.5);">' +
        '<div class="modal-dialog modal-lg modal-dialog-scrollable">' +
        '<div class="modal-content">' +
        '<div class="modal-header">' +
        '<h5 class="modal-title">' + escapeHtml(title) + '</h5>' +
        '<button type="button" class="btn-close" data-action="closeAppsHealthModal"></button>' +
        '</div>' +
        '<div class="modal-body">' + bodyHtml + '</div>' +
        '</div></div></div>';

    var div = document.createElement('div');
    div.innerHTML = html;
    document.body.appendChild(div.firstElementChild);
    return document.getElementById('appsHealthModal');
}

// ─── Mise à jour ciblée d'une carte (SSE app_health_changed) ──────────
// Payload émis par le checker (hub/app/health_checker.py:295-301) :
//   { slug, name, health_status: 'healthy'|'unhealthy'|...,
//     previous_status, error }
// Tolère aussi les valeurs display (online/offline/degraded/stopped) et un
// healthItem complet portant status/latency_ms/uptime_seconds/containers_count.
// Ne touche QUE la carte du slug : pas de re-render de la grille, pas d'API.
var _SSE_STATUS_MAP = {
    healthy: 'online', online: 'online',
    unhealthy: 'offline', offline: 'offline',
    degraded: 'degraded', stopped: 'stopped',
};

function updateAppsHealthCard(slug, healthItem) {
    if (!slug) return;
    var section = document.getElementById('appsHealthSection');
    if (!section || section.classList.contains('d-none')) return; // vue non visible
    var col = document.querySelector('#appsHealthGrid > [data-slug="' + _cssEscape(slug) + '"]');
    if (!col) return; // app filtrée/absente de la vue : silence
    var btn = document.getElementById('moreBtn_' + slug);
    if (btn && btn.classList.contains('loading')) return; // action en cours : le re-sonde rafraîchira

    var data = _healthBySlug[slug];
    if (!data) return;
    var raw = (healthItem && (healthItem.health_status || healthItem.status)) || '';
    var newStatus = _SSE_STATUS_MAP[raw];
    if (!newStatus) return; // valeur inconnue : ne rien casser

    data.status = newStatus;
    if (healthItem && healthItem.error !== undefined) data.error = healthItem.error;
    if (healthItem && healthItem.containers_count !== undefined) data.containers_count = healthItem.containers_count;
    if (healthItem && healthItem.latency_ms !== undefined) data.latency_ms = healthItem.latency_ms;
    if (healthItem && healthItem.uptime_seconds !== undefined) data.uptime_seconds = healthItem.uptime_seconds;
    // Offline/arrêtée : les métriques précédentes ne sont plus valables et le
    // payload SSE ne les porte pas — on les retire (la carte affiche l'erreur).
    if (newStatus === 'offline' || newStatus === 'stopped') {
        data.latency_ms = null;
        data.uptime_seconds = null;
    }

    // États à préserver (le re-render d'une carte les recrée fermés/vides) :
    // panneaux branch/atelier, chip atelier, data-ws. Le bandeau d'activité
    // n'a PAS besoin de capture : renderAppCard le recrée depuis le cache
    // _activityBySlug.
    // visibility fait partie de l'état : les slots réservés (placeholders
    // cachés) sont différenciés des chips réellement remplis.
    function _capture(id) {
        var el = document.getElementById(id);
        return (el && col.contains(el)) ? { display: el.style.display, visibility: el.style.visibility, html: el.innerHTML } : null;
    }
    var branchState = _capture('branch-panel-' + slug);
    var wsState = _capture('workshop-panel-' + slug);
    var wsChipState = _capture('ws-chip-' + slug);
    var wsAttr = col.getAttribute('data-ws');

    var tmp = document.createElement('div');
    tmp.innerHTML = renderAppCard(data);
    var newCol = tmp.firstElementChild;
    col.replaceWith(newCol);

    function _restore(id, state) {
        var el = document.getElementById(id);
        if (!el || state === null) return;
        el.innerHTML = state.html;
        el.style.display = state.display;
        el.style.visibility = state.visibility;
    }
    _restore('branch-panel-' + slug, branchState);
    _restore('workshop-panel-' + slug, wsState);
    _restore('ws-chip-' + slug, wsChipState);
    newCol.setAttribute('data-ws', wsAttr || '0');

    // Le filtre statut actif peut désormais cacher/montrer cette carte.
    if (typeof _applyHealthFilters === 'function') _applyHealthFilters();
}

// ─── Filtres (client-side, instantanés) ───────────────────────────────

var _healthFilterText = '';
var _healthFilterStatus = 'all';
var _healthFilterWs = false;

function filterAppsHealth(input) {
    _healthFilterText = (input.value || '').trim().toLowerCase();
    _applyHealthFilters();
}

function filterAppsHealthStatus(status, el) {
    _healthFilterStatus = status;
    var group = document.getElementById('appsHealthStatusGroup');
    if (group) {
        Array.prototype.forEach.call(group.querySelectorAll('button'), function (b) {
            b.classList.toggle('active', b === el);
        });
    }
    _applyHealthFilters();
}

function filterAppsHealthWs(el) {
    _healthFilterWs = !!el.checked;
    _applyHealthFilters();
}

function _applyHealthFilters() {
    var cols = document.querySelectorAll('#appsHealthGrid > [data-slug]');
    Array.prototype.forEach.call(cols, function (col) {
        var okStatus = (_healthFilterStatus === 'all' || col.getAttribute('data-status') === _healthFilterStatus);
        var okWs = (!_healthFilterWs || col.getAttribute('data-ws') === '1');
        var okText = (!_healthFilterText || (col.getAttribute('data-search') || '').indexOf(_healthFilterText) !== -1);
        col.style.display = (okStatus && okWs && okText) ? '' : 'none';
    });
}

// ─── Menu ⋯ (dropdown vanilla, SANS dépendance Bootstrap JS) ──────────
// Instantané : display none/block via la classe .open — zéro transition.
// Refermé par le clic extérieur (listener document ci-dessous) ou au
// déclenchement d'une action.

function _closeAllHealthMenus() {
    var open = document.querySelectorAll('.ahc2-menu.open');
    Array.prototype.forEach.call(open, function (m) {
        m.classList.remove('open');
        var foot = m.parentElement;
        var btn = foot ? foot.querySelector('.ahc2-more') : null;
        if (btn) btn.setAttribute('aria-expanded', 'false');
    });
}

// Le menu (min-width 158px) doit rester dans le viewport. Le bouton ⋯ vit
// désormais au coin bas-droit de la carte : le menu s'ouvre vers le HAUT par
// défaut (bottom:30px, CSS) ; flip vers le bas seulement s'il déborderait en
// haut du viewport. Flip horizontal inchangé (bord gauche de la carte).
function _flipMenuInViewport(menu) {
    menu.style.left = ''; menu.style.right = ''; menu.style.top = ''; menu.style.bottom = '';
    var r = menu.getBoundingClientRect();
    var vw = window.innerWidth || document.documentElement.clientWidth;
    if (r.top < 8) { menu.style.top = '30px'; menu.style.bottom = 'auto'; }
    if (r.left < 8 && r.right <= vw - 8) { menu.style.left = '7px'; menu.style.right = 'auto'; }
}

function toggleHealthMenu(btn) {
    if (!btn || btn.classList.contains('loading')) return;
    var foot = btn.parentElement;
    var menu = foot ? foot.querySelector('.ahc2-menu') : null;
    if (!menu) return;
    var wasOpen = menu.classList.contains('open');
    _closeAllHealthMenus();
    if (wasOpen) return;
    menu.classList.add('open');
    btn.setAttribute('aria-expanded', 'true');
    _flipMenuInViewport(menu);
}

// Fermeture : clic sur un item (l'action est dispatchée par le délégué
// data-action d'app.js — ordre des listeners indifférent ici, la fermeture
// ne retire aucun élément du DOM) ou clic n'importe où ailleurs. Les clics
// sur le bouton ⋯ lui-même sont ignorés : toggleHealthMenu bascule.
(function () {
    document.addEventListener('click', function (e) {
        if (e.target.closest('.ahc2-more')) return;
        if (!document.querySelector('.ahc2-menu.open')) return;
        _closeAllHealthMenus();
    });
})();
