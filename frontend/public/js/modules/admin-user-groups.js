// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

/**
 * admin-user-groups.js
 * Onglet « Groupes » de la page Préférences (réservé aux admins) :
 * table dense des groupes d'utilisateurs (recherche + filtre par droit,
 * tri par nom), modale Groupe (identité + droits attribués) et modale
 * Membres (cases à cocher, remplacement complet côté serveur).
 * Aucune animation — re-render innerHTML ciblé, mêmes conventions que
 * admin-user-tags.js (dense pro). Le module ne touche pas au DOM au
 * chargement : tout part de loadUserGroupsTab (délégation data-action).
 *
 * Dépendances globales : api (api.js), escapeHtml/escapeAttr/normalizeSearch
 * (user-tags.js), showToast (toasts-modals.js), _adminAvatarInitials /
 * _adminAvatarColor (admin-user-tags.js, chargé avant ce module), bootstrap.
 */

// ─── État module (persiste entre les re-renders, aucun stockage externe) ──

let _userGroups = [];         // GET /api/user-groups
let _userGroupsUsers = [];    // GET /api/tags/users
let _userGroupLabels = {};    // slug de groupe → nom
let _userGroupDroits = [];    // catégories assignment === "admin" (actives ou non), triées par label
let _userGroupsSearchTerm = '';   // filtre client courant (nom/slug/description)
let _userGroupsSearchTimer = null;  // debounce ~200 ms
let _userGroupsDroitFilter = 'all'; // all | slug de droit | tag-seul

// ─── Chargement de l'onglet ───────────────────────────────────────

async function loadUserGroupsTab() {
    try {
        const [groupsData, users, catsData] = await Promise.all([
            api.getUserGroups(),
            api.getUsersWithTags(),
            api.getTagCategories(),
        ]);
        _userGroups = Array.isArray(groupsData) ? groupsData : [];
        _userGroupsUsers = Array.isArray(users) ? users : [];
        const cats = (catsData && catsData.categories) || [];
        _userGroupDroits = cats
            .filter(c => c.assignment === 'admin')
            .sort((a, b) => String(a.label || '').localeCompare(String(b.label || '')));
        _userGroupLabels = {};
        _userGroups.forEach(g => { _userGroupLabels[g.slug] = g.name; });
        populateUserGroupDroitFilter();
        renderUserGroupsTable();
    } catch (error) {
        console.error('Erreur chargement groupes:', error);
        const container = document.getElementById('adminUserGroupsTable');
        if (container) container.innerHTML = '<div class="data-error">Erreur lors du chargement</div>';
    }
}

/** Labels des droits (slug de catégorie admin → label), dérivés de l'état. */
function _userGroupDroitLabels() {
    const labels = {};
    _userGroupDroits.forEach(c => { labels[c.slug] = c.label; });
    return labels;
}

/** Select « Droit » : Tous, une option par droit, puis Tag seul (sélection conservée). */
function populateUserGroupDroitFilter() {
    const select = document.getElementById('tagGroupsFilterDroit');
    if (!select) return;
    const current = _userGroupsDroitFilter || 'all';
    const options = ['<option value="all">Droit : Tous</option>'];
    _userGroupDroits.forEach(c => {
        options.push('<option value="' + escapeAttr(c.slug) + '">' + escapeHtml(c.label) + '</option>');
    });
    options.push('<option value="tag-seul">Tag seul</option>');
    select.innerHTML = options.join('');
    const values = [...select.options].map(o => o.value);
    _userGroupsDroitFilter = values.includes(current) ? current : 'all';
    select.value = _userGroupsDroitFilter;
}

// ─── Filtres (délégation data-action) ─────────────────────────────

/** Recherche légère (debounce 200 ms, filtre client nom + slug + description). */
function filterAdminUserGroups(el) {
    clearTimeout(_userGroupsSearchTimer);
    _userGroupsSearchTimer = setTimeout(() => {
        _userGroupsSearchTerm = el ? el.value : '';
        renderUserGroupsTable();
    }, 200);
}

/** Select « Droit » : filtrage immédiat. */
function filterAdminUserGroupsDroit(el) {
    _userGroupsDroitFilter = (el && el.value) || 'all';
    renderUserGroupsTable();
}

// ─── Fonctions pures de rendu ─────────────────────────────────────

/** Entrées de droits non vides d'un groupe, dans l'ordre d'enregistrement. */
function _userGroupRightEntries(group) {
    return Object.entries((group && group.rights) || {})
        .filter(([, vals]) => Array.isArray(vals) && vals.length > 0);
}

/**
 * Filtre client des groupes : recherche (nom, slug, description, insensible
 * à la casse et aux accents) + filtre par droit (all | slug | tag-seul).
 */
function userGroupsFilter(groups, search, droitSlug) {
    const q = normalizeSearch(search);
    return (Array.isArray(groups) ? groups : []).filter(g => {
        if (q) {
            const hay = normalizeSearch(
                String(g.name || '') + ' ' + String(g.slug || '') + ' ' + String(g.description || ''));
            if (!hay.includes(q)) return false;
        }
        if (droitSlug === 'tag-seul') return _userGroupRightEntries(g).length === 0;
        if (droitSlug && droitSlug !== 'all') {
            return _userGroupRightEntries(g).some(([slug]) => slug === droitSlug);
        }
        return true;
    });
}

/** Stats discrètes de la toolbar : « N groupes · M droits déclarés · K/T utilisateurs groupés ». */
function userGroupsStats(groups, users, droitCategories) {
    const g = Array.isArray(groups) ? groups : [];
    const u = Array.isArray(users) ? users : [];
    const d = Array.isArray(droitCategories) ? droitCategories : [];
    const grouped = u.filter(x => Array.isArray(x.groups) && x.groups.length > 0).length;
    return g.length + ' groupes · ' + d.length + ' droits déclarés · '
        + grouped + '/' + u.length + ' utilisateurs groupés';
}

/**
 * Chips « Droits attribués » d'une ligne : label : valeurs avec cadenas,
 * trois au plus puis +N ; sans droit : « Tag seul — … ».
 */
function userGroupRightsChipsHtml(group, droitLabels) {
    const labels = droitLabels || {};
    const entries = _userGroupRightEntries(group);
    if (!entries.length) {
        return '<span class="pref-cat-none">Tag seul — l\'application teste la présence du tag</span>';
    }
    let html = entries.slice(0, 3).map(([slug, vals]) => {
        const full = (labels[slug] || slug) + ' : ' + vals.join(', ');
        return '<span class="pref-chip-mini pref-chip-group" title="' + escapeAttr(full) + '">'
            + '<i class="bi bi-lock pref-grp-lock"></i>' + escapeHtml(full) + '</span>';
    }).join('');
    if (entries.length > 3) {
        const more = entries.length - 3;
        html += '<span class="pref-chip-mini" title="' + more + ' autre(s) droit(s)">+' + more + '</span>';
    }
    return html;
}

/** Badges des applications liées aux droits du groupe ; « — » si aucune. */
function userGroupAppsBadgesHtml(group) {
    const apps = (group && Array.isArray(group.apps)) ? group.apps : [];
    if (!apps.length) return '<span class="pref-cat-none">—</span>';
    return apps.map(a => {
        const name = String((a && (a.name || a.slug)) || '?');
        return '<span class="badge bg-white border pref-grp-app">' + escapeHtml(name) + '</span>';
    }).join('');
}

/**
 * Pile d'avatars de la colonne Membres : trois avatars au plus (membres
 * connus, triés par identifiant), « +N » pour le reste, puis le total.
 */
function userGroupMembersHtml(group, users) {
    const total = (group && group.member_count) || 0;
    if (!total) return '<span class="pref-cat-none">—</span>';
    const slug = (group && group.slug) || '';
    const known = (Array.isArray(users) ? users : [])
        .filter(u => Array.isArray(u.groups) && u.groups.includes(slug))
        .sort((a, b) => String(a.username || '').localeCompare(String(b.username || '')));
    const shown = known.slice(0, 3);
    let html = '<span class="pref-grp-stack">'
        + shown.map(u =>
            '<span class="pref-grp-av' + (shown.indexOf(u) === 0 ? ' pref-grp-av-first' : '')
            + '" style="background:' + _adminAvatarColor(u.username)
            + '" title="' + escapeAttr(u.username) + '">'
            + escapeHtml(_adminAvatarInitials(u.username, u.full_name)) + '</span>'
        ).join('');
    const hidden = total - shown.length;
    if (hidden > 0) html += '<span class="pref-grp-av-more">+' + hidden + '</span>';
    html += '</span><span class="pref-grp-n" title="' + total + ' membre' + (total > 1 ? 's' : '') + '">'
        + total + '</span>';
    return html;
}

// ─── Rendu table Groupes (dense, filtre client, tri par nom) ──────

function renderUserGroupsTable() {
    const container = document.getElementById('adminUserGroupsTable');
    if (!container) return;
    const statsEl = document.getElementById('tagGroupsStats');
    if (statsEl) statsEl.textContent = userGroupsStats(_userGroups, _userGroupsUsers, _userGroupDroits);

    if (!_userGroups.length) {
        container.innerHTML = '<div class="data-empty">Aucun groupe</div>';
        return;
    }
    const filtered = userGroupsFilter(_userGroups, _userGroupsSearchTerm, _userGroupsDroitFilter);
    if (!filtered.length) {
        container.innerHTML = '<div class="data-empty">Aucun groupe ne correspond à la recherche</div>';
        return;
    }
    const sorted = filtered.slice()
        .sort((a, b) => String(a.name || '').localeCompare(String(b.name || '')));
    const droitLabels = _userGroupDroitLabels();

    const rows = sorted.map(g => `
        <tr>
            <td>
                <div class="pref-cat-name">${escapeHtml(g.name)}</div>
                <div class="pref-grp-tag"><i class="bi bi-tags me-1"></i>${escapeHtml(g.slug)}</div>
            </td>
            <td>${userGroupRightsChipsHtml(g, droitLabels)}</td>
            <td>${userGroupAppsBadgesHtml(g)}</td>
            <td><button class="btn btn-link btn-sm p-0 text-start" data-action="showUserGroupMembersModal" data-arg1="${escapeAttr(g.slug)}" title="Gérer les membres">${userGroupMembersHtml(g, _userGroupsUsers)}</button></td>
            <td class="text-nowrap">
                <button class="btn btn-sm btn-outline-secondary me-1" data-action="showUserGroupModal" data-arg1="${escapeAttr(g.slug)}" title="Modifier" aria-label="Modifier le groupe ${escapeAttr(g.name)}"><i class="bi bi-pencil"></i></button>
                <button class="btn btn-sm btn-outline-primary me-1" data-action="showUserGroupMembersModal" data-arg1="${escapeAttr(g.slug)}" title="Membres" aria-label="Gérer les membres de ${escapeAttr(g.name)}"><i class="bi bi-person-plus"></i></button>
                <button class="btn btn-sm btn-outline-danger" data-action="deleteUserGroup" data-arg1="${escapeAttr(g.slug)}" title="Supprimer" aria-label="Supprimer le groupe ${escapeAttr(g.name)}"><i class="bi bi-trash"></i></button>
            </td>
        </tr>
    `).join('');
    container.innerHTML = `
        <table class="table table-striped table-hover align-middle mb-0 pref-table">
            <thead><tr><th scope="col">Groupe · tag</th><th scope="col">Droits attribués</th><th scope="col">Apps concernées</th><th scope="col">Membres</th><th scope="col">Actions</th></tr></thead>
            <tbody>${rows}</tbody>
        </table>`;
}
