// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

/**
 * admin-user-tags.js
 * Module admin pour la gestion des préférences utilisateur.
 * Refonte « dense pro » (maquettes validées) : tables compactes avec toolbar
 * de filtres côté client (aucune animation — re-render innerHTML ciblé),
 * modale de création/édition en sections ①②③, passerelle ★ dans la modale
 * d'édition d'un utilisateur.
 */

// ─── État module (persiste entre les re-renders, aucun stockage externe) ──

// Onglet Catégories
let _adminCategories = [];        // dernières catégories chargées
let _adminCatSearchTerm = '';     // filtre client courant (label/slug)
let _adminCatSearchTimer = null;  // debounce ~200 ms
let _tagFormAppIds = [];          // « Applications concernées » de la modale (ids)
let _tagFormAppOptions = [];      // cache {id, name, slug} pour libeller les chips
// « Groupes concernés » de la modale catégorie (mode Droit) — cf. spec
// 2026-11-29-groupes-concernes-categorie : l'état vit dans la modale et
// l'application sur les groupes est différée au save (slug requis côté
// serveur pour la validation des valeurs).
let _tagFormGroupRights = {};         // état du form {groupSlug: [valeurs cochées]}
let _tagFormGroupRightsOriginal = {}; // copie d'hydratation (diff au save)
let _tagFormGroupOptions = [];        // cache api.getUserGroups() (fail-soft → [])

// Onglet Utilisateurs
const _adminUsersState = {
    users: [],        // dernières données GET /tags/users
    search: '',       // filtre client (nom + username)
    primary: 'all',   // all | with | without
    prefs: 'all',     // all | with | without
    group: 'all',     // all | slug de groupe
    sortKey: 'username', // username | primary
    sortDir: 'asc',   // asc | desc
    page: 1,
    pageSize: 50,     // pagination client 50/page
};
let _adminUsersSearchTimer = null; // debounce ~200 ms

// Palette d'avatars (déterministe par hash du username — maquettes validées)
const _ADMIN_AVATAR_COLORS = [
    '#2563eb', '#7c3aed', '#0891b2', '#ea580c',
    '#059669', '#d97706', '#db2777', '#4f46e5',
];

// ─── Chargement (onglet Catégories) ───────────────────────────────

async function loadUserTagsAdmin() {
    try {
        const [catsData, users] = await Promise.all([
            api.getTagCategories(),
            // « renseignés » nécessite les users : si cet appel échoue, on
            // garde quand même la table des catégories fonctionnelle.
            api.getUsersWithTags().catch(() => []),
        ]);
        const categories = catsData.categories || [];
        _adminCategories = categories;
        _adminUsersState.users = Array.isArray(users) ? users : [];
        renderTagCategoriesTable(categories);
        updateTagStats(categories, _adminUsersState.users);
    } catch (error) {
        console.error('Erreur chargement préférences:', error);
        document.getElementById('adminUserTagsTable').innerHTML =
            '<div class="data-error">Erreur lors du chargement</div>';
    }
}

/** Stats discrètes de la toolbar : « X/Y actives · ★ Z · n/total renseignés ». */
function updateTagStats(categories, users) {
    const el = document.getElementById('tagCatStats');
    if (!el) return;
    const total = categories.length;
    const active = categories.filter(c => c.is_active).length;
    const primary = categories.filter(c => c.primary_enabled).length;
    const list = Array.isArray(users) ? users : [];
    const filled = list.filter(u => _adminUserHasTags(u)).length;
    el.textContent = active + '/' + total + ' actives · ★ ' + primary +
        ' · ' + filled + '/' + list.length + ' renseignés';
}

// ─── Slug auto-généré ─────────────────────────────────────────────

function slugify(text) {
    return text
        .toString()
        .normalize('NFD')
        .replace(/[\u0300-\u036f]/g, '') // enlever les accents
        .toLowerCase()
        .replace(/[^a-z0-9]+/g, '-')
        .replace(/^-+|-+$/g, '')
        .substring(0, 80);
}

/** Aperçu live du slug sous le champ nom (modale de création/édition). */
function updateTagFormSlug() {
    const label = document.getElementById('tagFormLabel').value.trim();
    const el = document.getElementById('tagFormSlugPreview');
    if (el) el.textContent = 'slug : ' + (slugify(label) || '—');
}

// ─── Contrôle segmenté Unique | Multiples ─────────────────────────
// L'état reste porté par la checkbox cachée #tagFormIsMultiple : la logique
// de sauvegarde (handleSaveTagCategory) et le pré-remplissage ne changent pas.

function setTagFormMultiple(el, val) {
    const cb = document.getElementById('tagFormIsMultiple');
    if (cb) cb.checked = (val === 1 || val === '1' || val === true);
    _syncTagFormMultipleUI();
}

function _syncTagFormMultipleUI() {
    const cb = document.getElementById('tagFormIsMultiple');
    const multiple = !!(cb && cb.checked);
    const uniqueBtn = document.getElementById('tagSegUnique');
    const multipleBtn = document.getElementById('tagSegMultiple');
    if (uniqueBtn) uniqueBtn.setAttribute('aria-pressed', String(!multiple));
    if (multipleBtn) multipleBtn.setAttribute('aria-pressed', String(multiple));
}

// ─── Contrôle segmenté Libre | Droit (admin) ──────────────────────
// L'état est porté par l'input caché #tagFormAssignment ("user" | "admin") :
// même principe que #tagFormIsMultiple pour le type de choix. En « Droit »,
// type de choix, ★ et le switch d'onboarding optionnel disparaissent au
// profit des « Applications concernées ».

function setTagFormAssignment(el, val) {
    const state = document.getElementById('tagFormAssignment');
    if (state) state.value = (val === 'admin') ? 'admin' : 'user';
    _syncTagFormAssignmentUI();
}

function _syncTagFormAssignmentUI() {
    const state = document.getElementById('tagFormAssignment');
    const admin = !!(state && state.value === 'admin');
    const libreBtn = document.getElementById('tagSegLibre');
    const droitBtn = document.getElementById('tagSegDroit');
    if (libreBtn) libreBtn.setAttribute('aria-pressed', String(!admin));
    if (droitBtn) droitBtn.setAttribute('aria-pressed', String(admin));
    const multipleGroup = document.getElementById('tagFormMultipleGroup');
    const primaryGroup = document.getElementById('tagFormPrimaryGroup');
    const optionalGroup = document.getElementById('tagFormOptionalGroup');
    const droitGroup = document.getElementById('tagFormDroitGroup');
    if (multipleGroup) multipleGroup.classList.toggle('d-none', admin);
    if (primaryGroup) primaryGroup.classList.toggle('d-none', admin);
    if (optionalGroup) optionalGroup.classList.toggle('d-none', admin);
    if (droitGroup) droitGroup.classList.toggle('d-none', !admin);
    // Aide figée quand la catégorie est utilisée (posé par showTagCategoryModal).
    const hint = document.getElementById('tagFormAttributionHint');
    if (hint && !hint.dataset.locked) {
        hint.textContent = admin
            ? 'Attribué par un admin seulement — via un groupe ou la fiche d\'un utilisateur. Jamais affiché dans « Mes préférences » ni dans la popup d\'onboarding.'
            : 'Chacun choisit ses valeurs dans « Mes préférences ».';
    }
}

/** Verrou du segmenté Attribution : figé dès que la catégorie sert (R3). */
function _setTagFormSegDisabled(locked) {
    ['tagSegLibre', 'tagSegDroit'].forEach(id => {
        const btn = document.getElementById(id);
        if (btn) btn.disabled = locked;
    });
}

/** Select « Lier une application » (change) : ajoute l'app aux chips. */
function addTagFormApp(el) {
    const id = parseInt(el && el.value, 10);
    if (!Number.isFinite(id)) return;
    if (!_tagFormAppIds.some(x => String(x) === String(id))) {
        _tagFormAppIds.push(id);
        renderTagFormApps();
    }
    el.value = '';
}

/** Croix d'une chip d'application : retire l'app des chips. */
function removeTagFormApp(el, appId) {
    _tagFormAppIds = _tagFormAppIds.filter(x => String(x) !== String(appId));
    renderTagFormApps();
}

/** Chips retirables des applications concernées (bouton ➕ du select inchangé). */
function renderTagFormApps() {
    const container = document.getElementById('tagFormApps');
    if (!container) return;
    if (!_tagFormAppIds.length) {
        container.innerHTML = '<span class="pref-cat-none">Aucune application liée — droit envoyé à toutes</span>';
        return;
    }
    container.innerHTML = _tagFormAppIds.map(id => {
        const app = _tagFormAppOptions.find(a => String(a.id) === String(id));
        const name = app ? app.name : ('app #' + id);
        return '<span class="badge bg-white border pref-grp-app">' + escapeHtml(name)
            + '<button type="button" class="btn btn-link p-0 ms-1 align-baseline" data-action="removeTagFormApp" data-arg1="$el" data-arg2="' + escapeAttr(String(id)) + '" title="Retirer cette application" aria-label="Retirer l\'application ' + escapeAttr(name) + '"><i class="bi bi-x-lg" aria-hidden="true"></i></button></span>';
    }).join('');
}

// ─── « Groupes concernés » (modale catégorie, mode Droit) ─────────
// Rétro-lien éditable : les groupes accordant ce droit sont listés avec leurs
// valeurs (chips), modifiables ici ; l'application sur les groupes (PATCH
// /api/user-groups/{slug}, remplacement complet des droits) est différée au
// clic sur « Créer/Enregistrer » — cf. _applyTagFormGroupRights.

/** Valeurs courantes de la catégorie : parse live de #tagFormValues. */
function _tagFormGroupValueOptions() {
    const el = document.getElementById('tagFormValues');
    const raw = (el && typeof el.value === 'string') ? el.value : '';
    return raw ? raw.split('\n').map(v => v.trim()).filter(Boolean) : [];
}

/**
 * Rendu de la section : un bloc par groupe lié (tête nom + « tout cocher » +
 * ✕), chips de valeurs (persistées cochées en premier, obsolètes marquées
 * « (valeur supprimée) », puis les valeurs courantes non cochées), et le
 * picker « Lier un groupe… » peuplé avec les groupes non liés (tri par nom).
 */
function renderTagFormGroupRights() {
    const container = document.getElementById('tagFormGroupRights');
    if (!container) return;
    const slugs = Object.keys(_tagFormGroupRights);
    const valueOptions = _tagFormGroupValueOptions();
    if (!slugs.length) {
        container.innerHTML = '<span class="pref-cat-none">Aucun groupe lié — le droit s\'accorde individuellement ou via « Lier un groupe… »</span>';
    } else {
        container.innerHTML = slugs.map(slug => {
            const group = _tagFormGroupOptions.find(g => g && g.slug === slug);
            const name = (group && (group.name || group.slug)) || slug;
            const linked = Array.isArray(_tagFormGroupRights[slug]) ? _tagFormGroupRights[slug] : [];
            const chip = (val, checked, obsolete) => {
                const cls = 'pref-chip' + (obsolete ? ' pref-chip-obsolete' : '');
                const text = obsolete
                    ? escapeHtml(val) + ' <span class="pref-grp-obsolete-hint">(valeur supprimée)</span>'
                    : escapeHtml(val);
                return '<label class="' + cls + '">'
                    + '<input type="checkbox" data-group="' + escapeAttr(slug) + '" value="' + escapeAttr(val) + '"' + (checked ? ' checked' : '') + (obsolete ? ' data-obsolete="1"' : '') + '>'
                    + '<i class="bi bi-check-lg pref-chip-check" aria-hidden="true"></i><span>' + text + '</span></label>';
            };
            // Valeurs persistées d'abord (cochées — obsolètes incluses : purge
            // silencieuse interdite), puis les valeurs courantes non cochées.
            const chips = linked.map(v => chip(v, true, !valueOptions.includes(v))).join('')
                + valueOptions.filter(v => !linked.includes(v)).map(v => chip(v, false, false)).join('');
            return '<div class="pref-grp-bloc">'
                + '<div class="pref-grp-bloc-head"><span class="pref-cat-name">' + escapeHtml(name) + '</span>'
                + '<button type="button" class="btn btn-link p-0 ms-1" data-action="toggleTagFormGroupAll" data-arg1="$el" data-arg2="' + escapeAttr(slug) + '" title="Tout cocher / tout décocher les valeurs de ce groupe">tout cocher</button>'
                + '<button type="button" class="btn btn-link p-0 ms-1 align-baseline" data-action="removeTagFormGroup" data-arg1="$el" data-arg2="' + escapeAttr(slug) + '" title="Retirer ce groupe" aria-label="Retirer le groupe ' + escapeAttr(name) + '"><i class="bi bi-x-lg" aria-hidden="true"></i></button></div>'
                + '<div class="pref-chips">' + chips + '</div>'
                + '</div>';
        }).join('');
    }
    const picker = document.getElementById('tagFormGroupPicker');
    if (picker) {
        const free = _tagFormGroupOptions
            .filter(g => g && g.slug && !(g.slug in _tagFormGroupRights))
            .slice().sort((a, b) => String(a.name || '').localeCompare(String(b.name || '')));
        picker.innerHTML = '<option value="">Lier un groupe…</option>'
            + free.map(g => '<option value="' + escapeAttr(g.slug) + '">' + escapeHtml(g.name || g.slug) + '</option>').join('');
    }
}

/** Select « Lier un groupe… » (change) : lie le groupe avec zéro valeur. */
function addGroupFormGroup(el) {
    const slug = (el && el.value) ? String(el.value).trim() : '';
    if (!slug) return;
    if (_tagFormGroupRights[slug] !== undefined) return; // déjà lié
    _tagFormGroupRights[slug] = [];
    renderTagFormGroupRights();
    el.value = '';
}

/** ✕ d'un groupe : retire le groupe de CE droit (confirm si valeurs persistées). */
function removeTagFormGroup(el, slug) {
    if (!slug || _tagFormGroupRights[slug] === undefined) return;
    const persisted = _tagFormGroupRightsOriginal[slug];
    if (Array.isArray(persisted) && persisted.length) {
        const group = _tagFormGroupOptions.find(g => g && g.slug === slug);
        const name = (group && (group.name || group.slug)) || slug;
        const confirmed = (typeof window !== 'undefined' && typeof window.confirm === 'function')
            ? !!window.confirm('Retirer le groupe « ' + name + ' » de ce droit ? Ses membres perdront ces valeurs héritées.')
            : true;
        if (!confirmed) return;
    }
    delete _tagFormGroupRights[slug];
    renderTagFormGroupRights();
}

/** Cases à cocher d'un groupe dans la section (DOM réel seulement). */
function _tagFormGroupBoxes(container, slug) {
    if (!container || typeof container.querySelectorAll !== 'function') return [];
    return Array.from(container.querySelectorAll('input[type="checkbox"][data-group]'))
        .filter(b => b.getAttribute && b.getAttribute('data-group') === slug);
}

/** Raccourci « tout cocher » : bascule toutes les valeurs non obsolètes. */
function toggleTagFormGroupAll(el, slug) {
    if (!slug || _tagFormGroupRights[slug] === undefined) return;
    const container = document.getElementById('tagFormGroupRights');
    const boxes = _tagFormGroupBoxes(container, slug);
    if (boxes.length) {
        const live = boxes.filter(b => !b.getAttribute('data-obsolete'));
        const checkAll = live.some(b => !b.checked); // un seul décoché → tout cocher
        boxes.forEach(b => {
            if (b.getAttribute('data-obsolete')) return; // obsolètes inchangées
            b.checked = checkAll;
        });
        _tagFormGroupRights[slug] = boxes.filter(b => b.checked).map(b => String(b.value));
    } else {
        // Sans DOM réel (tests) : bascule sur les valeurs courantes.
        const vals = _tagFormGroupValueOptions();
        const allIn = vals.length > 0 && vals.every(v => _tagFormGroupRights[slug].includes(v));
        _tagFormGroupRights[slug] = allIn ? [] : vals.slice();
    }
    renderTagFormGroupRights();
}

/**
 * État cochés par groupe depuis la section (source de vérité au save). Les
 * groupes de l'état sans aucune case cochée restent présents avec [] : la
 * validation « au moins une valeur » doit les voir. Les valeurs obsolètes
 * cochées sont incluses (conservées dans le payload).
 */
function _collectTagFormGroupRights() {
    const container = document.getElementById('tagFormGroupRights');
    if (!container || typeof container.querySelectorAll !== 'function') {
        return Object.fromEntries(Object.entries(_tagFormGroupRights).map(([s, v]) => [s, Array.isArray(v) ? v.slice() : []]));
    }
    const collected = {};
    container.querySelectorAll('input[type="checkbox"][data-group]').forEach(box => {
        if (!box.checked) return;
        const slug = box.getAttribute('data-group');
        (collected[slug] = collected[slug] || []).push(String(box.value));
    });
    Object.keys(_tagFormGroupRights).forEach(slug => {
        if (!(slug in collected)) collected[slug] = [];
    });
    return collected;
}

/** Sync DOM → état au changement d'une chip (les re-renders gardent la saisie). */
function _bindTagFormGroupRights() {
    const container = document.getElementById('tagFormGroupRights');
    if (!container || typeof container.addEventListener !== 'function' || container.dataset.prefGroupBound) return;
    container.dataset.prefGroupBound = '1';
    container.addEventListener('change', e => {
        const box = e && e.target;
        if (!box || typeof box.matches !== 'function' || !box.matches('input[type="checkbox"][data-group]')) return;
        const slug = box.getAttribute && box.getAttribute('data-group');
        if (!slug || !(slug in _tagFormGroupRights)) return;
        _tagFormGroupRights[slug] = _collectTagFormGroupRights()[slug] || [];
    });
}

// ─── Rendu table Catégories (dense, filtre client) ────────────────

/** Badge « Attribution » (pur) : Libre, ou Droit · app / N apps / toutes. */
function tagAttributionBadgeHtml(cat) {
    const assignment = (cat && cat.assignment) === 'admin' ? 'admin' : 'user';
    if (assignment !== 'admin') {
        return '<span class="pref-badge pref-badge-unique">Libre</span>';
    }
    const apps = (cat && Array.isArray(cat.apps)) ? cat.apps : [];
    const names = apps.map(a => String((a && (a.name || a.slug)) || '?'));
    // Groupes accordant ce droit (compte exposé par in_use.groups) :
    // suffixe « · M groupe(s) » seulement si M > 0.
    const groupsCount = (cat && cat.in_use && cat.in_use.groups) || 0;
    const groupSuffix = groupsCount > 0
        ? ' · ' + groupsCount + (groupsCount > 1 ? ' groupes' : ' groupe')
        : '';
    const groupTitle = groupsCount > 0
        ? ' — accordé par ' + groupsCount + (groupsCount > 1 ? ' groupes' : ' groupe')
        : '';
    const label = apps.length === 0
        ? 'Droit · toutes'
        : apps.length === 1
            ? 'Droit · ' + names[0]
            : 'Droit · ' + apps.length + ' apps';
    const title = apps.length === 0
        ? 'Droit (admin) — envoyé à toutes les applications'
        : 'Droit (admin) — applications concernées : ' + names.join(', ');
    const fullLabel = label + groupSuffix;
    const fullTitle = title + groupTitle;
    // Title d'attribut : sémantique escapeHtml (liste lisible, < neutralisé)
    // + neutralisation des guillemets pour rester dans l'attribut.
    const titleAttr = escapeHtml(fullTitle).replace(/"/g, '&quot;');
    return '<span class="pref-badge pref-badge-dark" title="' + titleAttr + '">'
        + '<i class="bi bi-lock me-1" aria-hidden="true"></i>' + escapeHtml(fullLabel) + '</span>';
}

function renderTagCategoriesTable(categories) {
    const container = document.getElementById('adminUserTagsTable');
    if (!container) return;
    if (!categories.length) {
        container.innerHTML = '<div class="data-empty">Aucune préférence définie</div>';
        return;
    }
    const q = normalizeSearch(_adminCatSearchTerm);
    const filtered = q
        ? categories.filter(c =>
            normalizeSearch(c.label).includes(q) || normalizeSearch(c.slug).includes(q))
        : categories;
    if (!filtered.length) {
        container.innerHTML = '<div class="data-empty">Aucune préférence ne correspond à la recherche</div>';
        return;
    }
    const rows = filtered.map(cat => {
        const syncBtn = cat.source === 'm2m'
            ? `<button class="btn btn-sm btn-outline-primary me-1" data-action="handleImportTagM2m" data-arg1="${escapeAttr(cat.slug)}" title="Synchroniser depuis l'application"><i class="bi bi-arrow-repeat"></i></button>`
            : '';
        const appRef = cat.source_app_name || cat.source_app_id;
        const sourceBadge = cat.source === 'm2m'
            ? `<span class="pref-badge pref-badge-m2m" title="Synchronisée M2M${appRef ? ' — ' + escapeHtml(String(appRef)) : ''}">M2M · ${escapeHtml(appRef ? String(appRef) : '?')}</span>`
            : '<span class="pref-badge pref-badge-manual">Manuel</span>';
        return `
        <tr>
            <td>
                <div class="pref-cat-name">${escapeHtml(cat.label)}</div>
                <div class="pref-cat-slug">${escapeHtml(cat.slug)}</div>
            </td>
            <td>${cat.is_multiple
                ? '<span class="pref-badge pref-badge-multi">Multiples</span>'
                : '<span class="pref-badge pref-badge-unique">Unique</span>'
            }${cat.onboarding_optional ? ' <span class="pref-badge pref-badge-manual" title="Ne déclenche pas la popup d\'onboarding">Optionnelle</span>' : ''}</td>
            <td>${cat.primary_enabled
                ? '<span class="pref-badge pref-badge-star" title="Secteur principal autorisé">★ Activé</span>'
                : '<span class="pref-cat-none">—</span>'}</td>
            <td>${sourceBadge}</td>
            <td class="pref-num">${(cat.values || []).length}</td>
            <td>${cat.is_active
                ? '<span class="pref-badge pref-badge-on">Actif</span>'
                : '<span class="pref-badge pref-badge-off">Inactif</span>'}</td>
            <td>${tagAttributionBadgeHtml(cat)}</td>
            <td class="text-nowrap">
                ${syncBtn}
                <button class="btn btn-sm btn-outline-secondary me-1" data-action="showTagCategoryModal" data-arg1="${escapeAttr(cat.slug)}" title="Modifier"><i class="bi bi-pencil"></i></button>
                <button class="btn btn-sm btn-outline-danger" data-action="deleteTagCategory" data-arg1="${escapeAttr(cat.slug)}" title="Supprimer"><i class="bi bi-trash"></i></button>
            </td>
        </tr>
    `}).join('');
    container.innerHTML = `
        <table class="table table-striped table-hover align-middle mb-0 pref-table">
            <thead><tr><th scope="col">Préférence</th><th scope="col">Type</th><th scope="col">★ Principal</th><th scope="col">Source</th><th scope="col">Choix</th><th scope="col">Statut</th><th scope="col">Attribution</th><th scope="col">Actions</th></tr></thead>
            <tbody>${rows}</tbody>
        </table>`;
}

/** Recherche légère de l'onglet Catégories (debounce 200 ms, filtre client). */
function filterAdminTagCategories(el) {
    clearTimeout(_adminCatSearchTimer);
    _adminCatSearchTimer = setTimeout(() => {
        _adminCatSearchTerm = el ? el.value : '';
        renderTagCategoriesTable(_adminCategories);
    }, 200);
}

// ─── Modal CRUD (sections ①②③) ───────────────────────────────────

let tagModalInstance = null;

async function showTagCategoryModal(slug) {
    const modalEl = document.getElementById('tagCategoryModal');
    if (!tagModalInstance) tagModalInstance = new bootstrap.Modal(modalEl);

    document.getElementById('tagModalTitle').textContent = '＋ Nouvelle préférence';
    const saveBtn = document.getElementById('tagModalSaveBtn');
    if (saveBtn) saveBtn.textContent = 'Créer la préférence';
    document.getElementById('tagFormLabel').value = '';
    document.getElementById('tagFormIsMultiple').checked = false;
    document.getElementById('tagFormPrimaryEnabled').checked = false;
    document.getElementById('tagFormOnboardingOptional').checked = false;
    document.getElementById('tagFormSourceCsv').checked = true;
    document.getElementById('tagFormSourceM2m').checked = false;
    document.getElementById('tagFormSourceApp').value = '';
    document.getElementById('tagFormSourceAppGroup').classList.add('d-none');
    document.getElementById('tagFormM2mTable').innerHTML = '<option value="">-- Choisir --</option>';
    document.getElementById('tagFormM2mColumn').innerHTML = '<option value="">-- Choisir --</option>';
    document.getElementById('tagFormTableColGroup').classList.add('d-none');
    document.getElementById('tagFormValues').value = '';
    // Attribution : Libre par défaut, apps vidées, segmenté réactivé.
    const assignmentState = document.getElementById('tagFormAssignment');
    if (assignmentState) assignmentState.value = 'user';
    _tagFormAppIds = [];
    const attrHint = document.getElementById('tagFormAttributionHint');
    if (attrHint) delete attrHint.dataset.locked;
    _setTagFormSegDisabled(false);
    // « Groupes concernés » : état réinitialisé à chaque ouverture.
    _tagFormGroupRights = {};
    _tagFormGroupRightsOriginal = {};
    renderTagFormApps();
    updateTagFormSlug();
    _syncTagFormMultipleUI();
    _syncTagFormAssignmentUI();

    await loadSourceAppsDropdown();

    // Cache des groupes (fail-soft) : si l'appel échoue, la modale s'ouvre
    // quand même avec la section en état « indisponible » (aucun crash, la
    // sauvegarde catégorie reste possible).
    try {
        const groups = await api.getUserGroups();
        _tagFormGroupOptions = Array.isArray(groups) ? groups : [];
    } catch (e) {
        _tagFormGroupOptions = [];
    }
    _bindTagFormGroupRights();
    renderTagFormGroupRights();

    if (slug) {
        try {
            const data = await api.getTagCategories();
            const cat = (data.categories || []).find(c => c.slug === slug);
            if (cat) {
                document.getElementById('tagModalTitle').textContent = 'Modifier : ' + cat.label;
                if (saveBtn) saveBtn.textContent = 'Enregistrer';
                document.getElementById('tagFormLabel').value = cat.label;
                document.getElementById('tagFormIsMultiple').checked = cat.is_multiple;
                document.getElementById('tagFormPrimaryEnabled').checked = !!cat.primary_enabled;
                document.getElementById('tagFormOnboardingOptional').checked = !!cat.onboarding_optional;
                if (cat.source === 'm2m') {
                    document.getElementById('tagFormSourceM2m').checked = true;
                    document.getElementById('tagFormSourceAppGroup').classList.remove('d-none');
                    document.getElementById('tagFormSourceApp').value = cat.source_app_id || '';
                }
                document.getElementById('tagFormValues').value = (cat.values || []).join('\n');
                // Attribution : segmenté sur cat.assignment, chips des apps liées ;
                // figé si la catégorie est utilisée (R3 — 409 serveur sinon).
                const editAssignment = document.getElementById('tagFormAssignment');
                if (editAssignment) editAssignment.value = (cat.assignment === 'admin') ? 'admin' : 'user';
                _tagFormAppIds = (cat.apps || []).map(a => a.id);
                (cat.apps || []).forEach(a => {
                    if (!_tagFormAppOptions.some(o => String(o.id) === String(a.id))) _tagFormAppOptions.push(a);
                });
                // Hydratation des groupes accordant déjà ce droit : valeurs
                // persistées obsolètes incluses (purge silencieuse interdite).
                // Copie profonde pour le diff au save (voir _applyTagFormGroupRights).
                _tagFormGroupRights = {};
                (_tagFormGroupOptions || []).forEach(g => {
                    if (g && g.rights && Array.isArray(g.rights[cat.slug])) {
                        _tagFormGroupRights[g.slug] = g.rights[cat.slug].slice();
                    }
                });
                _tagFormGroupRightsOriginal = Object.fromEntries(
                    Object.entries(_tagFormGroupRights).map(([s, v]) => [s, v.slice()])
                );
                renderTagFormGroupRights();
                const inUse = !!(cat.in_use && ((cat.in_use.users || 0) > 0 || (cat.in_use.groups || 0) > 0));
                _setTagFormSegDisabled(inUse);
                const editHint = document.getElementById('tagFormAttributionHint');
                if (editHint) {
                    if (inUse) {
                        editHint.dataset.locked = '1';
                        editHint.textContent = 'Attribution non modifiable : cette catégorie est utilisée.';
                    } else {
                        delete editHint.dataset.locked;
                    }
                }
                renderTagFormApps();
                updateTagFormSlug();
                _syncTagFormMultipleUI();
                _syncTagFormAssignmentUI();
                toggleTagSource();
            }
        } catch (e) {
            showToast('Erreur lors du chargement', 'danger');
            return;
        }
    } else {
        toggleTagSource();
    }

    const csvBtn = document.getElementById('btnImportCsvTag');
    if (csvBtn) csvBtn.onclick = () => handleImportTagCsv(slug);

    const syncBtn = document.getElementById('btnSyncM2m');
    if (syncBtn) syncBtn.onclick = () => handleSyncM2mFromModal(slug);

    tagModalInstance.show();
}

async function loadSourceAppsDropdown() {
    try {
        const apps = await api.getAllApps();
        _tagFormAppOptions = Array.isArray(apps) ? apps : [];
        const select = document.getElementById('tagFormSourceApp');
        select.innerHTML = '<option value="">-- Sélectionner une app --</option>';
        _tagFormAppOptions.forEach(app => {
            select.innerHTML += `<option value="${app.id}">${escapeHtml(app.name)} (${escapeHtml(app.slug)})</option>`;
        });
        // Sélecteur « Applications concernées » d'un droit (cf. #tagFormDroitGroup).
        const picker = document.getElementById('tagFormAppPicker');
        if (picker) {
            picker.innerHTML = '<option value="">Lier une application…</option>';
            _tagFormAppOptions.forEach(app => {
                picker.innerHTML += `<option value="${app.id}">${escapeHtml(app.name)}</option>`;
            });
        }
        renderTagFormApps();
    } catch (e) {
        console.warn('Impossible de charger les apps:', e);
    }
}

async function discoverSourceTables() {
    const appId = parseInt(document.getElementById('tagFormSourceApp').value) || null;
    if (!appId) { showToast('Sélectionnez d\'abord une application', 'danger'); return; }

    const tableSelect = document.getElementById('tagFormM2mTable');
    const colSelect = document.getElementById('tagFormM2mColumn');
    const group = document.getElementById('tagFormTableColGroup');

    tableSelect.innerHTML = '<option value="">Chargement...</option>';
    colSelect.innerHTML = '<option value="">-- Choisir --</option>';
    group.classList.remove('d-none');

    try {
        const data = await api.discoverSourceTables(appId);
        const tables = data.tables || [];
        tableSelect.innerHTML = '<option value="">-- Choisir --</option>' +
            tables.map(t => `<option value="${t}">${t}</option>`).join('');
        if (tables.length === 0) showToast('Aucune table trouvée dans cette application', 'warning');
    } catch (error) {
        tableSelect.innerHTML = '<option value="">Erreur</option>';
        showToast(error.message || 'Impossible de découvrir les tables', 'danger');
    }
}

async function discoverSourceColumns() {
    const appId = parseInt(document.getElementById('tagFormSourceApp').value) || null;
    const table = document.getElementById('tagFormM2mTable').value;
    if (!appId || !table) return;

    const colSelect = document.getElementById('tagFormM2mColumn');
    colSelect.innerHTML = '<option value="">Chargement...</option>';

    try {
        const data = await api.discoverSourceColumns(appId, table);
        const columns = data.columns || [];
        colSelect.innerHTML = '<option value="">-- Choisir --</option>' +
            columns.map(c => `<option value="${c}">${c}</option>`).join('');
    } catch (error) {
        colSelect.innerHTML = '<option value="">Erreur</option>';
        showToast(error.message || 'Impossible de découvrir les colonnes', 'danger');
    }
}

function toggleTagSource() {
    const isM2m = document.getElementById('tagFormSourceM2m').checked;
    document.getElementById('tagFormSourceAppGroup').classList.toggle('d-none', !isM2m);
    document.getElementById('tagFormValuesGroup').classList.toggle('d-none', isM2m);
}

/**
 * Application différée des « Groupes concernés » — appelée APRÈS le succès de
 * la sauvegarde catégorie (le slug doit exister côté serveur pour la
 * validation des valeurs). Un PATCH /api/user-groups/{slug} par groupe
 * modifié, avec `rights` en remplacement complet construit depuis les droits
 * courants du groupe (les autres catégories sont préservées) ; les valeurs
 * persistées obsolètes sont conservées telles quelles.
 * Jamais throw : échecs collectés dans `failed` (noms), toast par le caller.
 * @returns {Promise<{applied: number, failed: string[], blocked?: string}>}
 */
async function _applyTagFormGroupRights(categorieSlug) {
    // Verrou métier : un groupe lié doit garder au moins une valeur —
    // bloqué AVANT toute écriture.
    for (const [gSlug, vals] of Object.entries(_tagFormGroupRights)) {
        if (!Array.isArray(vals) || vals.length === 0) {
            const g = _tagFormGroupOptions.find(o => o && o.slug === gSlug);
            return { applied: 0, failed: [], blocked: (g && (g.name || g.slug)) || gSlug };
        }
    }
    const result = { applied: 0, failed: [] };
    // Diff sur l'UNION des clés : un groupe présent dans l'original mais absent
    // de l'état = détaché (entrée du droit supprimée des droits du groupe).
    const slugs = [...new Set([
        ...Object.keys(_tagFormGroupRights),
        ...Object.keys(_tagFormGroupRightsOriginal),
    ])];
    for (const gSlug of slugs) {
        const wanted = _tagFormGroupRights[gSlug];
        const before = _tagFormGroupRightsOriginal[gSlug];
        const a = Array.isArray(wanted) ? wanted.slice().sort() : [];
        const b = Array.isArray(before) ? before.slice().sort() : [];
        if (JSON.stringify(a) === JSON.stringify(b)) continue; // inchangé
        const group = _tagFormGroupOptions.find(g => g && g.slug === gSlug);
        const name = (group && (group.name || group.slug)) || gSlug;
        try {
            // Remplacement complet : copie des droits courants du groupe, on
            // ne remplace que l'entrée de CE droit (détaché → clé supprimée).
            const rights = { ...((group && group.rights) || {}) };
            if (a.length) rights[categorieSlug] = wanted.slice();
            else delete rights[categorieSlug];
            await api.updateUserGroup(gSlug, { rights });
            result.applied++;
        } catch (e) {
            result.failed.push(name); // les autres groupes continuent
        }
    }
    return result;
}

async function handleSaveTagCategory() {
    const label = document.getElementById('tagFormLabel').value.trim();
    const isMultiple = document.getElementById('tagFormIsMultiple').checked;
    const primaryEnabled = document.getElementById('tagFormPrimaryEnabled').checked;
    const onboardingOptional = document.getElementById('tagFormOnboardingOptional').checked;
    const source = document.getElementById('tagFormSourceM2m').checked ? 'm2m' : 'csv';
    const sourceAppId = source === 'm2m' ? parseInt(document.getElementById('tagFormSourceApp').value) || null : null;
    const m2mTable = source === 'm2m' ? document.getElementById('tagFormM2mTable').value : '';
    const m2mColumn = source === 'm2m' ? document.getElementById('tagFormM2mColumn').value : '';
    const m2mEndpoint = (m2mTable && m2mColumn)
        ? `/api/hub/data/values?table=${encodeURIComponent(m2mTable)}&column=${encodeURIComponent(m2mColumn)}`
        : (source === 'm2m' ? '/api/hub/data/values' : null);
    const valuesRaw = document.getElementById('tagFormValues').value.trim();
    const values = valuesRaw ? valuesRaw.split('\n').map(v => v.trim()).filter(v => v) : [];
    const assignmentState = document.getElementById('tagFormAssignment');
    const assignment = (assignmentState && assignmentState.value === 'admin') ? 'admin' : 'user';

    if (!label) { showToast('Le nom de la préférence est obligatoire', 'danger'); return; }

    // « Groupes concernés » : sync DOM → état puis verrou précoce — un groupe
    // lié doit garder au moins une valeur cochée. Validation AVANT tout appel
    // d'écriture (catégorie non créée, groupe non modifié).
    if (assignment === 'admin') {
        _tagFormGroupRights = _collectTagFormGroupRights();
        const emptyGroup = Object.keys(_tagFormGroupRights).find(gSlug => {
            const vals = _tagFormGroupRights[gSlug];
            return !Array.isArray(vals) || vals.length === 0;
        });
        if (emptyGroup) {
            const g = _tagFormGroupOptions.find(o => o && o.slug === emptyGroup);
            showToast('Cochez au moins une valeur pour le groupe « ' + ((g && (g.name || g.slug)) || emptyGroup) + ' »', 'danger');
            return;
        }
    }

    try {
        const existingData = await api.getTagCategories();
        const existing = (existingData.categories || []).find(c => c.label === label);
        const slug = existing ? existing.slug : slugify(label);

        if (existing) {
            const updateData = { label, is_multiple: isMultiple, values, is_active: existing.is_active, primary_enabled: primaryEnabled, onboarding_optional: onboardingOptional };
            if (source === 'm2m') updateData.m2m_endpoint = m2mEndpoint;
            // Attribution et applications concernées : envoyées seulement si
            // changées (toute présence est auditee et remplacee côté serveur).
            if (assignment !== (existing.assignment || 'user')) updateData.assignment = assignment;
            const currentIds = (existing.apps || []).map(a => a.id).slice().sort((a, b) => a - b);
            const wantedIds = _tagFormAppIds.slice().sort((a, b) => a - b);
            if (JSON.stringify(currentIds) !== JSON.stringify(wantedIds)) updateData.app_ids = _tagFormAppIds;
            await api.updateTagCategory(slug, updateData);
            showToast('Préférence mise à jour', 'success');
        } else {
            if (!slug) { showToast('Le nom ne permet pas de générer un identifiant valide', 'danger'); return; }
            // m2m_endpoint: str non-Optional côté backend (default '/api/tags/export')
            // — ne pas envoyer la clé quand elle est nulle (source csv), sinon 422.
            const payload = { slug, label, is_multiple: isMultiple, source, source_app_id: sourceAppId, values, primary_enabled: primaryEnabled, onboarding_optional: onboardingOptional, assignment, app_ids: _tagFormAppIds };
            if (m2mEndpoint) payload.m2m_endpoint = m2mEndpoint;
            await api.createTagCategory(payload);
            showToast('Préférence créée', 'success');
        }
        // Groupes concernés : application APRÈS le succès de la sauvegarde
        // catégorie (create OU update). Échec sur un groupe → toast nominatif,
        // les autres groupes continuent ; la catégorie reste sauvegardée.
        if (assignment === 'admin') {
            const res = await _applyTagFormGroupRights(slug);
            if (res.blocked) {
                showToast('Cochez au moins une valeur pour le groupe « ' + res.blocked + ' » — groupes non modifiés', 'warning');
            } else if (res.failed.length) {
                showToast('Valeurs du groupe non enregistrées pour : ' + res.failed.join(', '), 'warning');
            }
        }
        tagModalInstance.hide();
        loadUserTagsAdmin();
    } catch (error) {
        showToast(error.message || 'Erreur lors de l\'enregistrement', 'danger');
    }
}

async function deleteTagCategory(slug) {
    // Groupes qui accordent ce droit : leurs droits hérités disparaîtraient.
    const cat = _adminCategories.find(c => c.slug === slug);
    const groupsCount = (cat && cat.in_use && cat.in_use.groups) || 0;
    const warn = groupsCount > 0
        ? ' Utilisée par ' + groupsCount + (groupsCount > 1 ? ' groupes' : ' groupe')
          + ' : leurs droits hérités seront retirés.'
        : '';
    if (!confirm('Supprimer cette préférence ? Les choix des utilisateurs seront perdus.' + warn)) return;
    try {
        await api.deleteTagCategory(slug);
        showToast('Préférence supprimée', 'success');
        loadUserTagsAdmin();
    } catch (error) {
        showToast(error.message || 'Erreur lors de la suppression', 'danger');
    }
}

// ─── Import CSV/M2M ───────────────────────────────────────────────

function handleImportTagCsv(slug) {
    const input = document.createElement('input');
    input.type = 'file';
    input.accept = '.csv,.txt';
    input.onchange = async (e) => {
        const file = e.target.files[0];
        if (!file) return;
        try {
            const result = await api.importTagCsv(slug, file, 'replace');
            showToast(result.values.length + ' choix importés', 'success');
            loadUserTagsAdmin();
        } catch (error) {
            showToast(error.message || 'Erreur lors de l\'import', 'danger');
        }
    };
    input.click();
}

async function handleImportTagM2m(slug) {
    try {
        const result = await api.importTagM2m(slug);
        showToast(result.values.length + ' choix importés depuis l\'application', 'success');
        loadUserTagsAdmin();
    } catch (error) {
        showToast(error.message || 'Erreur lors de la synchronisation', 'danger');
    }
}

async function handleSyncM2mFromModal(slug) {
    // Si on édite une catégorie existante, sauvegarder d'abord puis sync.
    // La sauvegarde bascule AUSSI la source en m2m (source, source_app_id,
    // m2m_endpoint) — sinon l'import échoue en 400 « pas configurée en
    // source M2M » sur une catégorie restée en CSV.
    if (slug) {
        const label = document.getElementById('tagFormLabel').value.trim();
        const isMultiple = document.getElementById('tagFormIsMultiple').checked;
        const primaryEnabled = document.getElementById('tagFormPrimaryEnabled').checked;
        const sourceAppId = parseInt(document.getElementById('tagFormSourceApp').value) || null;
        const m2mTable = document.getElementById('tagFormM2mTable').value;
        const m2mColumn = document.getElementById('tagFormM2mColumn').value;
        if (!label) { showToast('Saisissez d\'abord un nom de préférence', 'danger'); return; }
        if (!sourceAppId) { showToast('Sélectionnez d\'abord une application source', 'danger'); return; }
        if (!m2mTable || !m2mColumn) { showToast('Sélectionnez une table et une colonne (cliquez sur  🔍  pour découvrir)', 'danger'); return; }
        const m2mEndpoint = `/api/hub/data/values?table=${encodeURIComponent(m2mTable)}&column=${encodeURIComponent(m2mColumn)}`;
        try {
            await api.updateTagCategory(slug, {
                label, is_multiple: isMultiple, is_active: true,
                source: 'm2m', source_app_id: sourceAppId, m2m_endpoint: m2mEndpoint,
                primary_enabled: primaryEnabled,
            });
        } catch (e) { /* sauvegarde échouée, on tente quand même la sync */ }
        await handleImportTagM2m(slug);
        try {
            const data = await api.getTagCategories();
            const cat = (data.categories || []).find(c => c.slug === slug);
            if (cat) document.getElementById('tagFormValues').value = (cat.values || []).join('\n');
        } catch (e) { /* ignore */ }
        return;
    }
    // Si c'est une création, sauvegarder d'abord puis sync
    const label = document.getElementById('tagFormLabel').value.trim();
    if (!label) { showToast('Saisissez d\'abord un nom de préférence', 'danger'); return; }
    try {
        const isMultiple = document.getElementById('tagFormIsMultiple').checked;
        const primaryEnabled = document.getElementById('tagFormPrimaryEnabled').checked;
        const sourceAppId = parseInt(document.getElementById('tagFormSourceApp').value) || null;
        const m2mTable = document.getElementById('tagFormM2mTable').value;
        const m2mColumn = document.getElementById('tagFormM2mColumn').value;
        if (!sourceAppId) { showToast('Sélectionnez d\'abord une application source', 'danger'); return; }
        if (!m2mTable || !m2mColumn) { showToast('Sélectionnez une table et une colonne (cliquez sur  🔍  pour découvrir)', 'danger'); return; }
        const m2mEndpoint = `/api/hub/data/values?table=${encodeURIComponent(m2mTable)}&column=${encodeURIComponent(m2mColumn)}`;
        const newSlug = slugify(label);
        await api.createTagCategory({ slug: newSlug, label, is_multiple: isMultiple, source: 'm2m', source_app_id: sourceAppId, m2m_endpoint: m2mEndpoint, values: [], primary_enabled: primaryEnabled });
        showToast('Préférence créée, synchronisation en cours...', 'success');
        await handleImportTagM2m(newSlug);
        tagModalInstance.hide();
    } catch (error) {
        showToast(error.message || 'Erreur', 'danger');
    }
}

// ─── Mes préférences (sélection personnelle, autosave) ────────────

async function loadAdminMyTags() {
    try {
        const [categoriesData, myTagsData] = await Promise.all([
            api.getActiveTagCategories(), api.getMyTags()
        ]);
        renderPrefsPage(categoriesData.categories || [], myTagsData.tags || {}, myTagsData.primary || {});
    } catch (error) {
        console.error('Erreur chargement préférences:', error);
        const sections = document.getElementById('prefSections');
        if (sections) sections.innerHTML = '<div class="data-error">Erreur lors du chargement de vos préférences.</div>';
    }
}

// ─── Onglet Utilisateurs (table dense : filtres, tri, pagination) ──

let _tagCategoryLabels = {};

/** Primaire d'un user : {slug: value} — rendu défensif (undefined → ''). */
function _adminUserPrimaryValue(u) {
    const primary = (u && u.primary && typeof u.primary === 'object') ? u.primary : {};
    const entry = Object.entries(primary).find(([, v]) => v !== undefined && v !== null && String(v).trim() !== '');
    return entry ? String(entry[1]) : '';
}

/** Au moins une entrée non vide dans tags. */
function _adminUserHasTags(u) {
    return Object.values((u && u.tags) || {}).some(v => Array.isArray(v) && v.length > 0);
}

/**
 * Chips « Groupes » d'une ligne utilisateur (pur) : libellés des groupes,
 * trois au plus puis +N ; « — » si aucun. Les labels viennent de
 * _userGroupLabels (admin-user-groups.js), passés en argument.
 */
function userGroupsChipsHtml(user, groupLabels) {
    const labels = groupLabels || {};
    const slugs = (user && Array.isArray(user.groups)) ? user.groups : [];
    if (!slugs.length) return '<span class="pref-cat-none">—</span>';
    let html = slugs.slice(0, 3).map(slug => {
        const name = labels[slug] || slug;
        return '<span class="pref-chip-mini pref-chip-group" title="Groupe : ' + escapeAttr(name) + '">'
            + escapeHtml(name) + '</span>';
    }).join('');
    if (slugs.length > 3) {
        const more = slugs.length - 3;
        html += '<span class="pref-chip-mini" title="' + more + ' autre(s) groupe(s)">+' + more + '</span>';
    }
    return html;
}

/** Nom complet affiché en sous-texte (champs tolérés : full_name | name). */
function _adminUserFullName(u) {
    return (u && (u.full_name || u.name)) || '';
}

/** Initiales d'avatar : nom complet sinon username (ex. « VP »). */
function _adminAvatarInitials(username, fullName) {
    const src = String(fullName || '').trim() || String(username || '?');
    const parts = src.split(/[\s._-]+/).filter(Boolean);
    const ini = parts.length >= 2 ? (parts[0][0] + parts[1][0]) : src.slice(0, 2);
    return (ini || '?').toUpperCase();
}

/** Couleur d'avatar déterministe (hash simple du username). */
function _adminAvatarColor(seed) {
    const s = String(seed || '?');
    let h = 0;
    for (let i = 0; i < s.length; i++) h = (h * 31 + s.charCodeAt(i)) >>> 0;
    return _ADMIN_AVATAR_COLORS[h % _ADMIN_AVATAR_COLORS.length];
}

/** Filtres → tri client → liste complète (sans pagination). */
function _adminFilteredSortedUsers() {
    const s = _adminUsersState;
    const q = normalizeSearch(s.search);
    const list = s.users.filter(u => {
        if (q) {
            const hay = normalizeSearch(String(u.username || '') + ' ' + _adminUserFullName(u));
            if (!hay.includes(q)) return false;
        }
        const hasPrimary = !!_adminUserPrimaryValue(u);
        if (s.primary === 'with' && !hasPrimary) return false;
        if (s.primary === 'without' && hasPrimary) return false;
        const hasTags = _adminUserHasTags(u);
        if (s.prefs === 'with' && !hasTags) return false;
        if (s.prefs === 'without' && hasTags) return false;
        if (s.group && s.group !== 'all') {
            const inGroup = Array.isArray(u.groups) && u.groups.includes(s.group);
            if (!inGroup) return false;
        }
        return true;
    });
    const dir = s.sortDir === 'desc' ? -1 : 1;
    list.sort((a, b) => {
        const va = (s.sortKey === 'primary' ? _adminUserPrimaryValue(a) : String(a.username || '')).toLowerCase();
        const vb = (s.sortKey === 'primary' ? _adminUserPrimaryValue(b) : String(b.username || '')).toLowerCase();
        return va < vb ? -dir : va > vb ? dir : 0;
    });
    return list;
}

/** Fenêtre de pages compacte (≤ 7 : tout ; sinon 1 … c-1 c c+1 … n). */
function _adminPagerPages(cur, total) {
    if (total <= 7) return Array.from({ length: total }, (_, i) => i + 1);
    const pages = [1];
    const from = Math.max(2, cur - 1);
    const to = Math.min(total - 1, cur + 1);
    if (from > 2) pages.push('…');
    for (let p = from; p <= to; p++) pages.push(p);
    if (to < total - 1) pages.push('…');
    pages.push(total);
    return pages;
}

async function loadAdminTagUsers() {
    const container = document.getElementById('adminTagUsersTable');
    if (!container) return;
    try {
        const [users, categoriesData, groupsData] = await Promise.all([
            api.getUsersWithTags(), api.getTagCategories(), api.getUserGroups()
        ]);
        _tagCategoryLabels = {};
        (categoriesData.categories || []).forEach(c => { _tagCategoryLabels[c.slug] = c.label; });
        // Labels des groupes : variable déclarée dans admin-user-groups.js
        // (tâche 8) — remplie ici pour les chips et la modale Membres.
        const groups = Array.isArray(groupsData) ? groupsData : [];
        _userGroupLabels = {};
        groups.forEach(g => { _userGroupLabels[g.slug] = g.name; });
        populateUserGroupFilter(groups);
        _adminUsersState.users = Array.isArray(users) ? users : [];
        _adminUsersState.page = 1;
        renderAdminTagUsersTable();
    } catch (error) {
        console.error('Erreur chargement utilisateurs tags:', error);
        container.innerHTML = '<div class="data-error">Erreur lors du chargement</div>';
    }
}

/** Select « Groupe » de la toolbar : Tous, puis une option par groupe (tri par nom). */
function populateUserGroupFilter(groups) {
    const select = document.getElementById('tagUsersFilterGroup');
    if (!select) return;
    const current = _adminUsersState.group || 'all';
    const list = (Array.isArray(groups) ? groups : []).slice()
        .sort((a, b) => String(a.name || '').localeCompare(String(b.name || '')));
    const options = ['<option value="all">Groupe : Tous</option>'];
    list.forEach(g => {
        options.push('<option value="' + escapeAttr(g.slug) + '">' + escapeHtml(g.name) + '</option>');
    });
    select.innerHTML = options.join('');
    const values = [...select.options].map(o => o.value);
    _adminUsersState.group = values.includes(current) ? current : 'all';
    select.value = _adminUsersState.group;
}

/** Recherche utilisateurs (debounce 200 ms, filtre client nom + username). */
function filterAdminTagUsers(el) {
    clearTimeout(_adminUsersSearchTimer);
    _adminUsersSearchTimer = setTimeout(() => {
        _adminUsersState.search = el ? el.value : '';
        _adminUsersState.page = 1;
        renderAdminTagUsersTable();
    }, 200);
}

function filterAdminTagUsersPrimary(el) {
    _adminUsersState.primary = (el && el.value) || 'all';
    _adminUsersState.page = 1;
    renderAdminTagUsersTable();
}

function filterAdminTagUsersPrefs(el) {
    _adminUsersState.prefs = (el && el.value) || 'all';
    _adminUsersState.page = 1;
    renderAdminTagUsersTable();
}

function filterAdminTagUsersGroup(el) {
    _adminUsersState.group = (el && el.value) || 'all';
    _adminUsersState.page = 1;
    renderAdminTagUsersTable();
}

/** Tri client au clic th « Utilisateur » / « Secteur principal » (asc/desc). */
function adminTagUsersSort(el, key) {
    const s = _adminUsersState;
    if (s.sortKey === key) {
        s.sortDir = s.sortDir === 'asc' ? 'desc' : 'asc';
    } else {
        s.sortKey = key;
        s.sortDir = 'asc';
    }
    s.page = 1;
    renderAdminTagUsersTable();
}

function adminTagUsersPage(el, arg) {
    if (arg === 'prev') _adminUsersState.page--;
    else if (arg === 'next') _adminUsersState.page++;
    else _adminUsersState.page = parseInt(arg, 10) || 1;
    renderAdminTagUsersTable();
}

function renderAdminTagUsersTable() {
    const container = document.getElementById('adminTagUsersTable');
    if (!container) return;
    const countEl = document.getElementById('tagUsersCount');
    const count = _adminUsersState.users.length;

    if (!count) {
        if (countEl) countEl.textContent = '0 utilisateur';
        container.innerHTML = '<div class="data-empty">Aucun utilisateur</div>';
        return;
    }

    const list = _adminFilteredSortedUsers();
    if (countEl) countEl.textContent = list.length + ' utilisateur' + (list.length > 1 ? 's' : '');
    if (!list.length) {
        container.innerHTML = '<div class="data-empty">Aucun utilisateur ne correspond aux filtres</div>';
        return;
    }

    const s = _adminUsersState;
    const totalPages = Math.max(1, Math.ceil(list.length / s.pageSize));
    s.page = Math.min(Math.max(1, s.page), totalPages);
    const start = (s.page - 1) * s.pageSize;
    const pageUsers = list.slice(start, start + s.pageSize);

    const sortArrow = key => key === s.sortKey ? (s.sortDir === 'asc' ? ' ▲' : ' ▼') : '';
    const ariaSort = key => key === s.sortKey ? (s.sortDir === 'asc' ? 'ascending' : 'descending') : 'none';

    const rows = pageUsers.map(u => {
        const name = _adminUserFullName(u);
        const primaryVal = _adminUserPrimaryValue(u);
        const primaryCell = primaryVal
            ? `<span class="pref-badge pref-badge-primary" title="Secteur principal">★ ${escapeHtml(primaryVal)}</span>`
            : '<span class="pref-badge pref-badge-none" title="Pas de secteur principal">— aucun</span>';
        const entries = Object.entries((u && u.tags) || {}).filter(([, vals]) => Array.isArray(vals) && vals.length > 0);
        let chips;
        if (!entries.length) {
            chips = '<span class="pref-cat-none">Aucune préférence</span>';
        } else {
            chips = entries.slice(0, 3).map(([slug, vals]) => {
                const label = _tagCategoryLabels[slug] || slug;
                const full = label + ' : ' + vals.join(', ');
                return `<span class="pref-chip-mini" title="${escapeAttr(full)}">${escapeHtml(full)}</span>`;
            }).join('');
            if (entries.length > 3) {
                chips += `<span class="pref-chip-mini" title="${entries.length - 3} autre(s) préférence(s)">+${entries.length - 3}</span>`;
            }
        }
        return `<tr>
            <td><div class="pref-user-cell">
                <span class="pref-avatar" style="background:${_adminAvatarColor(u.username)}" aria-hidden="true">${escapeHtml(_adminAvatarInitials(u.username, name))}</span>
                <span class="pref-user-meta">
                    <span class="pref-user-name">${escapeHtml(u.username)}</span>
                    ${name ? `<span class="pref-user-sub">${escapeHtml(name)}</span>` : ''}
                </span>
            </div></td>
            <td>${primaryCell}</td>
            <td>${chips}</td>
            <td>${userGroupsChipsHtml(u, _userGroupLabels)}</td>
            <td class="text-nowrap"><button class="btn btn-sm btn-outline-primary" data-action="showUserTagsModal" data-arg1="${escapeAttr(u.username)}" title="Modifier les préférences de ${escapeAttr(u.username)}"><i class="bi bi-pencil me-1"></i>Modifier</button></td>
        </tr>`;
    }).join('');

    const pages = _adminPagerPages(s.page, totalPages);
    const pager = `<div class="pref-pager">
        <span>${start + 1}–${start + pageUsers.length} sur ${list.length}</span>
        <span class="pref-pager-pages">
            <button type="button" class="pref-pager-btn" data-action="adminTagUsersPage" data-arg1="$el" data-arg2="prev" title="Page précédente"${s.page <= 1 ? ' disabled' : ''}>‹</button>
            ${pages.map(p => p === '…'
                ? '<span class="pref-pager-ellipsis">…</span>'
                : `<button type="button" class="pref-pager-btn${p === s.page ? ' active' : ''}" data-action="adminTagUsersPage" data-arg1="$el" data-arg2="${p}" title="Page ${p}"${p === s.page ? ' aria-current="page"' : ''}>${p}</button>`
            ).join('')}
            <button type="button" class="pref-pager-btn" data-action="adminTagUsersPage" data-arg1="$el" data-arg2="next" title="Page suivante"${s.page >= totalPages ? ' disabled' : ''}>›</button>
        </span>
    </div>`;

    container.innerHTML = `
        <table class="table table-striped table-hover align-middle mb-0 pref-table">
            <thead><tr>
                <th scope="col" class="pref-th-sort" data-action="adminTagUsersSort" data-arg1="$el" data-arg2="username" aria-sort="${ariaSort('username')}" title="Trier par utilisateur">Utilisateur${sortArrow('username')}</th>
                <th scope="col" class="pref-th-sort" data-action="adminTagUsersSort" data-arg1="$el" data-arg2="primary" aria-sort="${ariaSort('primary')}" title="Trier par secteur principal">Secteur principal ★${sortArrow('primary')}</th>
                <th scope="col">Préférences</th>
                <th scope="col">Groupes</th>
                <th scope="col">Actions</th>
            </tr></thead>
            <tbody>${rows}</tbody>
        </table>
        ${pager}`;
}

// ─── Modale d'édition des préférences d'un utilisateur ────────────

let _userTagsModalInstance = null;
let _userTagsModalTarget = null;

// Clé réservée du sélecteur de groupes dans le form (le slug voyage dans
// tags côté client, puis est sorti du payload pour l'envoi en `groups`).
const USER_GROUPS_PICKER_SLUG = 'hub:groupes';

/**
 * Sélecteur de groupes (pur) : délègue à buildPrefFieldHTML avec les slugs
 * comme valeurs et les noms comme libellés, sous l'id-prefixe utmGroups.
 */
function userGroupPickerHtml(groups, selected) {
    const list = (Array.isArray(groups) ? groups : []).filter(g => g && g.slug);
    const sel = Array.isArray(selected) ? selected : [];
    const slugs = list.map(g => g.slug);
    const slugToName = {};
    list.forEach(g => { slugToName[g.slug] = g.name || g.slug; });
    return buildPrefFieldHTML(
        { slug: USER_GROUPS_PICKER_SLUG, label: 'Groupes', is_multiple: true, values: slugs },
        sel, 'utmGroups', slugToName
    );
}

/**
 * Bloc de chips d'un droit direct : valeurs enregistrées cochées (les
 * supprimées restent cochées, marquées « valeur supprimée »), puis les
 * valeurs du droit non choisies, décochées. Même règle d'affichage que la
 * modale Groupe (§11.3) ; à l'enregistrement, les valeurs obsolètes sont
 * écartées par le serveur (ignore).
 */
function _userDirectRightsBlockHtml(cat, selected) {
    const sel = Array.isArray(selected) ? selected : [];
    const values = cat.values || [];
    const chip = (val, checked, obsolete) => {
        const cls = 'pref-chip' + (obsolete ? ' pref-chip-obsolete' : '');
        const text = obsolete
            ? escapeHtml(val) + ' <span class="pref-grp-obsolete-hint">(valeur supprimée)</span>'
            : escapeHtml(val);
        return '<label class="' + cls + '">'
            + '<input type="checkbox" data-category="' + escapeAttr(cat.slug) + '" value="' + escapeAttr(val) + '"' + (checked ? ' checked' : '') + '>'
            + '<i class="bi bi-check-lg pref-chip-check" aria-hidden="true"></i><span>' + text + '</span></label>';
    };
    const chips = sel.map(v => chip(v, true, !values.includes(v))).join('')
        + values.filter(v => !sel.includes(v)).map(v => chip(v, false, false)).join('');
    const inactiveBadge = cat.is_active === false
        ? ' <span class="pref-badge pref-badge-off" title="Droit désactivé">Inactif</span>'
        : '';
    const apps = Array.isArray(cat.apps) ? cat.apps : [];
    const appBadges = apps.map(a =>
        '<span class="badge bg-white border pref-grp-app">'
        + escapeHtml(String((a && (a.name || a.slug)) || '?')) + '</span>').join('');
    return '<div class="pref-grp-bloc">'
        + '<div class="pref-grp-bloc-head"><span class="pref-cat-name">' + escapeHtml(cat.label) + '</span>'
        + inactiveBadge + appBadges + '</div>'
        + '<div class="pref-chips">' + chips + '</div>'
        + '</div>';
}

/**
 * Blocs « Droits attribués (admin) » (pur) : titre verrouillé, droits
 * hérités des groupes en lecture seule (aucun <input>), puis attribution
 * directe cochable (un bloc par droit). Vide si aucun droit déclaré.
 */
function userRightsHtml(droits, direct, inherited, groupLabels) {
    const list = Array.isArray(droits) ? droits : [];
    if (!list.length) return '';
    const stored = direct || {};
    const inheritedMap = inherited || {};
    const groupNames = groupLabels || {};
    const byLabel = (a, b) => String(a.label || '').localeCompare(String(b.label || ''));
    const active = list.filter(c => c.is_active !== false).slice().sort(byLabel);
    const inactiveUsed = list
        .filter(c => c.is_active === false && Array.isArray(stored[c.slug]))
        .slice().sort(byLabel);
    const ordered = active.concat(inactiveUsed);
    if (!ordered.length) return '';

    const droitLabel = slug => {
        const cat = list.find(c => c.slug === slug);
        return (cat && cat.label) || groupNames[slug] || slug;
    };
    const inheritedEntries = Object.entries(inheritedMap)
        .filter(([, vals]) => Array.isArray(vals) && vals.length > 0);

    let html = '<div class="pref-grp-droits">'
        + '<div class="pref-section-title"><i class="bi bi-lock me-1" aria-hidden="true"></i>Droits attribués (admin)</div>'
        + '<div class="text-secondary small mb-1">Hérités des groupes — non modifiables ici</div>';
    html += inheritedEntries.length
        ? '<div class="pref-grp-inherited">'
            + inheritedEntries.map(([slug, vals]) => {
                const full = droitLabel(slug) + ' : ' + vals.join(', ');
                return '<span class="pref-chip-mini pref-chip-group" title="Droit hérité d\'un groupe">'
                    + '<i class="bi bi-lock pref-grp-lock"></i>' + escapeHtml(full) + '</span>';
            }).join('')
            + '</div>'
        : '<p class="text-muted small mb-2">Aucun droit hérité d\'un groupe.</p>';
    html += '<div class="text-secondary small mb-1 mt-2">Attribution directe — s\'ajoute aux droits hérités</div>'
        + ordered.map(cat => _userDirectRightsBlockHtml(cat, stored[cat.slug] || [])).join('')
        + '</div>';
    return html;
}

/** Listener unique : reconstruction des radios ★ quand les chips changent. */
function _bindUserTagsModalRebuild() {
    const fields = document.getElementById('userTagsModalFields');
    if (!fields || fields.dataset.prefBound) return;
    fields.dataset.prefBound = '1';
    fields.addEventListener('change', (e) => {
        if (e.target.matches('input[data-category]')) prefRebuildPrimaryAround(e.target);
    });
}

async function showUserTagsModal(username) {
    const modalEl = document.getElementById('userTagsModal');
    if (!_userTagsModalInstance) {
        _userTagsModalInstance = new bootstrap.Modal(modalEl);
        _bindUserTagsModalRebuild();
    }
    _userTagsModalTarget = username;
    document.getElementById('userTagsModalUsername').textContent = username;
    document.getElementById('userTagsModalFields').innerHTML = '<p class="text-muted">Chargement...</p>';
    _userTagsModalInstance.show();
    try {
        const [activeData, allData, groupsData, userTagsData] = await Promise.all([
            api.getActiveTagCategories(),
            api.getTagCategories(),
            api.getUserGroups(),
            api.getUserTags(username),
        ]);
        const libres = activeData.categories || [];       // catégories libres actives (le serveur filtre déjà)
        const allCats = (allData && allData.categories) || [];
        const droits = allCats.filter(c => c.assignment === 'admin');
        const groups = Array.isArray(groupsData) ? groupsData : [];
        const userTags = userTagsData.tags || {};
        const userPrimary = userTagsData.primary || {};
        const selectedGroups = Array.isArray(userTagsData.groups) ? userTagsData.groups : [];
        // Droits directs enregistrés = entrées de tags pour les catégories Droit.
        const direct = {};
        droits.forEach(c => {
            if (Array.isArray(userTags[c.slug])) direct[c.slug] = userTags[c.slug];
        });
        const groupLabels = {};
        groups.forEach(g => { groupLabels[g.slug] = g.name; });

        if (!libres.length && !droits.length && !groups.length) {
            document.getElementById('userTagsModalFields').innerHTML =
                '<p class="text-muted mb-0">Aucune préférence disponible. Créez-en d\'abord dans l\'onglet Catégories.</p>';
            return;
        }
        // Groupes (sélecteur), droits attribués (hérités verrouillés + directs),
        // puis les préférences libres comme aujourd'hui. Passerelle ★ inchangée :
        // le primary du user est passé au helper partagé buildTagsFormHTML.
        const sections = '<div data-pref-root="1">'
            + (groups.length
                ? '<div class="pref-section-title">Groupes</div>'
                    + userGroupPickerHtml(groups, selectedGroups)
                : '')
            + userRightsHtml(droits, direct, userTagsData.inherited || {}, groupLabels)
            + buildTagsFormHTML(libres, userTags, 'utm', userPrimary)
            + '</div>';
        document.getElementById('userTagsModalFields').innerHTML = sections;
    } catch (error) {
        document.getElementById('userTagsModalFields').innerHTML = '<p class="text-danger mb-0">Erreur lors du chargement.</p>';
    }
}

async function handleSaveUserTagsModal() {
    if (!_userTagsModalTarget) return;
    const fieldsRoot = document.getElementById('userTagsModalFields');
    // collectTagsFromForm ignore les radios ★ (data-primary-category) ;
    // collectPrimaryFromForm les lit. Le sélecteur de groupes émet une entrée
    // tags[hub:groupes] : sortie du payload et envoyée en `groups` (le serveur
    // remplace complètement les appartenances quand `groups` est fourni).
    const tags = collectTagsFromForm('#userTagsModalFields');
    const groups = tags[USER_GROUPS_PICKER_SLUG] || [];
    delete tags[USER_GROUPS_PICKER_SLUG];
    const primary = fieldsRoot ? collectPrimaryFromForm(fieldsRoot) : {};
    try {
        await api.setUserTags(_userTagsModalTarget, { tags, primary, groups });
        showToast('Préférences de ' + _userTagsModalTarget + ' mises à jour', 'success');
        _userTagsModalInstance.hide();
        loadAdminTagUsers();
    } catch (error) {
        showToast(error.message || 'Erreur lors de l\'enregistrement', 'danger');
    }
}
