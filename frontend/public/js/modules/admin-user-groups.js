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

// ─── Modale Groupe (identité + droits attribués) ──────────────────

let _userGroupModalInstance = null;
let _userGroupModalSlug = null;   // null = création

/** Aperçu du slug sous le champ nom — figé en édition (le slug ne se renomme pas). */
function setUserGroupFormSlug() {
    if (_userGroupModalSlug) return;
    const label = document.getElementById('userGroupFormLabel').value.trim();
    const el = document.getElementById('userGroupFormSlugPreview');
    if (el) el.textContent = 'slug : ' + (slugify(label) || '—');
}

/** Bloc de chips d'un droit : valeurs enregistrées cochées (les supprimées
 *  sont marquées), puis les valeurs du droit non choisies, décochées. */
function _userGroupRightsBlockHtml(cat, selected) {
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
    return '<div class="pref-grp-bloc">'
        + '<div class="pref-grp-bloc-head"><span class="pref-cat-name">' + escapeHtml(cat.label) + '</span>'
        + inactiveBadge + userGroupAppsBadgesHtml(cat) + '</div>'
        + '<div class="pref-chips">' + chips + '</div>'
        + '</div>';
}

/**
 * Blocs de droits de la modale Groupe : un bloc par droit actif (utilisé ou
 * non par le groupe, triés par label), puis les droits du groupe devenus
 * inactifs (badge « Inactif »). Marquage identique à buildPrefFieldHTML
 * (input[data-category]) pour que collectTagsFromForm lise la sélection.
 */
function userGroupRightsBlocksHtml(rights, droits) {
    const stored = rights || {};
    const list = Array.isArray(droits) ? droits : [];
    const byLabel = (a, b) => String(a.label || '').localeCompare(String(b.label || ''));
    const active = list.filter(c => c.is_active !== false).slice().sort(byLabel);
    const inactiveUsed = list
        .filter(c => c.is_active === false && Array.isArray(stored[c.slug]))
        .slice().sort(byLabel);
    const ordered = active.concat(inactiveUsed);
    if (!ordered.length) return '';
    return ordered.map(cat => _userGroupRightsBlockHtml(cat, stored[cat.slug] || [])).join('');
}

/** Corps de la section ② : blocs de droits, ou état vide vers Catégories. */
function _renderUserGroupFormRights(rights) {
    const container = document.getElementById('userGroupFormRights');
    if (!container) return;
    if (!_userGroupDroits.length) {
        container.innerHTML = '<p class="text-muted mb-1">Aucune préférence en mode « Droit (admin) » — créez-en une dans l\'onglet Catégories pour pouvoir l\'accorder à ce groupe.</p>'
            + '<button type="button" class="btn btn-sm btn-outline-primary" data-action="goToTagCategoriesTab">'
            + '<i class="bi bi-arrow-right-square me-1"></i>Aller à l\'onglet Catégories</button>';
        return;
    }
    container.innerHTML = userGroupRightsBlocksHtml(rights, _userGroupDroits);
}

async function showUserGroupModal(slug) {
    const modalEl = document.getElementById('userGroupModal');
    if (!_userGroupModalInstance) _userGroupModalInstance = new bootstrap.Modal(modalEl);
    _userGroupModalSlug = slug || null;
    const saveBtn = document.getElementById('userGroupModalSaveBtn');

    document.getElementById('userGroupModalTitle').textContent =
        _userGroupModalSlug ? 'Modifier le groupe' : '＋ Nouveau groupe';
    if (saveBtn) saveBtn.textContent = _userGroupModalSlug ? 'Enregistrer' : 'Créer le groupe';
    document.getElementById('userGroupFormLabel').value = '';
    document.getElementById('userGroupFormDescription').value = '';
    document.getElementById('userGroupFormSlugPreview').textContent = 'slug : —';
    _renderUserGroupFormRights({});

    if (_userGroupModalSlug) {
        try {
            const g = await api.getUserGroup(_userGroupModalSlug);
            document.getElementById('userGroupModalTitle').textContent = 'Modifier : ' + g.name;
            document.getElementById('userGroupFormLabel').value = g.name;
            document.getElementById('userGroupFormDescription').value = g.description || '';
            // Slug figé en édition : c'est lui que les applications ont intégré.
            document.getElementById('userGroupFormSlugPreview').textContent = 'slug : ' + g.slug;
            _renderUserGroupFormRights(g.rights || {});
        } catch (error) {
            showToast('Erreur lors du chargement', error.message || '', 'danger');
            return;
        }
    }
    _userGroupModalInstance.show();
}

/** Ferme la modale Groupe et active l'onglet Catégories (créer un droit). */
function goToTagCategoriesTab() {
    if (_userGroupModalInstance) _userGroupModalInstance.hide();
    const tabBtn = document.querySelector('[data-bs-target="#tabTagCategories"]');
    if (tabBtn && typeof bootstrap !== 'undefined' && bootstrap.Tab) {
        bootstrap.Tab.getOrCreateInstance(tabBtn).show();
    }
}

async function handleSaveUserGroup() {
    const name = document.getElementById('userGroupFormLabel').value.trim();
    const description = document.getElementById('userGroupFormDescription').value.trim();
    if (!name) { showToast('Le nom du groupe est obligatoire', '', 'danger'); return; }
    const rights = collectTagsFromForm('#userGroupFormRights');
    try {
        if (_userGroupModalSlug) {
            await api.updateUserGroup(_userGroupModalSlug, { name, description: description || null, rights });
            showToast('Groupe mis à jour', '', 'success');
            _userGroupModalInstance.hide();
            await loadUserGroupsTab();
        } else {
            const slug = slugify(name);
            if (!slug) { showToast('Le nom ne permet pas de générer un identifiant valide', '', 'danger'); return; }
            await api.createUserGroup({ name, slug, description: description || null, rights });
            showToast('Groupe créé', '', 'success');
            _userGroupModalInstance.hide();
            await loadUserGroupsTab();
            // Après une création, la modale Membres s'ouvre directement.
            showUserGroupMembersModal(slug);
        }
    } catch (error) {
        showToast("Erreur lors de l'enregistrement", error.message || '', 'danger');
    }
}

async function deleteUserGroup(slug) {
    const group = _userGroups.find(g => g.slug === slug);
    const name = group ? group.name : slug;
    const count = group ? (group.member_count || 0) : 0;
    const warn = count > 0
        ? '\n\nLes ' + count + ' membres perdent les droits hérités de ce groupe à leur prochaine connexion.'
        : '';
    if (!confirm('Supprimer le groupe « ' + name + ' » ?' + warn)) return;
    try {
        await api.deleteUserGroup(slug);
        showToast('Groupe supprimé', '', 'success');
        loadUserGroupsTab();
    } catch (error) {
        showToast('Erreur lors de la suppression', error.message || '', 'danger');
    }
}

// ─── Modale Membres (cases à cocher, remplacement complet) ────────

let _userGroupMembersModalInstance = null;
let _userGroupMembersModalSlug = null;
let _userGroupMembersMemberIds = [];   // membres enregistrés côté serveur

/**
 * Lignes de la liste : case à cocher (value = identifiant), identifiant,
 * nom complet, chips des AUTRES groupes, mention « (membre) » pour l'état
 * enregistré. Aucun data-action sur les cases (le délégué click les
 * ignorerait) — le compteur passe par un listener change sur la liste.
 */
function userGroupMemberRowsHtml(users, memberIds, groupSlug, groupLabels) {
    const members = Array.isArray(memberIds) ? memberIds : [];
    const labels = groupLabels || {};
    const list = Array.isArray(users) ? users : [];
    if (!list.length) return '<div class="text-muted small mb-0">Aucun utilisateur.</div>';
    return list.map(u => {
        const isMember = members.includes(u.id);
        const fullName = String(u.full_name || '').trim();
        const search = normalizeSearch(String(u.username || '') + ' ' + fullName);
        const chips = (Array.isArray(u.groups) ? u.groups : [])
            .filter(slug => slug !== groupSlug)
            .map(slug => {
                const name = labels[slug] || slug;
                return '<span class="pref-chip-mini pref-chip-group" title="Groupe : '
                    + escapeAttr(name) + '">' + escapeHtml(name) + '</span>';
            }).join('');
        return '<label class="pref-grp-member-row d-flex align-items-center gap-2 py-1" '
            + 'data-search="' + escapeAttr(search) + '">'
            + '<input type="checkbox" class="form-check-input pref-grp-cb flex-shrink-0 m-0" '
            + 'value="' + escapeAttr(String(u.id)) + '"' + (isMember ? ' checked' : '') + '>'
            + '<span class="pref-user-name">' + escapeHtml(u.username) + '</span>'
            + (fullName ? '<span class="pref-user-sub">' + escapeHtml(fullName) + '</span>' : '')
            + chips
            + (isMember ? ' <span class="pref-grp-member-tag small text-muted">(membre)</span>' : '')
            + '</label>';
    }).join('');
}

/** Rend la liste complète (une fois par ouverture) puis met à jour le compteur. */
function _renderUserGroupMembersList() {
    const listEl = document.getElementById('userGroupMembersList');
    if (!listEl) return;
    const sorted = _userGroupsUsers.slice()
        .sort((a, b) => String(a.username || '').localeCompare(String(b.username || '')));
    listEl.innerHTML = userGroupMemberRowsHtml(sorted, _userGroupMembersMemberIds,
        _userGroupMembersModalSlug, _userGroupLabels);
    updateUserGroupMembersCount();
}

async function showUserGroupMembersModal(slug) {
    const modalEl = document.getElementById('userGroupMembersModal');
    if (!_userGroupMembersModalInstance) {
        _userGroupMembersModalInstance = new bootstrap.Modal(modalEl);
        const list = document.getElementById('userGroupMembersList');
        // Une seule liaison : toute case cochée/décochée met à jour le libellé.
        if (list && !list.dataset.prefBound) {
            list.dataset.prefBound = '1';
            list.addEventListener('change', () => updateUserGroupMembersCount());
        }
    }
    _userGroupMembersModalSlug = slug;
    _userGroupMembersMemberIds = [];
    document.getElementById('userGroupMembersName').textContent = _userGroupLabels[slug] || slug;
    const searchEl = document.getElementById('userGroupMembersSearch');
    if (searchEl) searchEl.value = '';
    const listEl = document.getElementById('userGroupMembersList');
    listEl.innerHTML = '<div class="text-muted small mb-0">Chargement…</div>';
    _userGroupMembersModalInstance.show();
    try {
        // _userGroupsUsers peut être vide (onglet Utilisateurs jamais ouvert).
        if (!_userGroupsUsers.length) {
            const users = await api.getUsersWithTags();
            _userGroupsUsers = Array.isArray(users) ? users : [];
        }
        const detail = await api.getUserGroup(slug);
        _userGroupMembersMemberIds = (detail.members || []).map(m => m.user_id);
        _renderUserGroupMembersList();
    } catch (error) {
        listEl.innerHTML = '<div class="text-danger small mb-0">Erreur lors du chargement.</div>';
    }
}

/** Filtre immédiat (identifiant + nom complet, insensible aux accents) :
 *  bascule d-none sur les lignes — l'état coché des lignes cachées est
 *  conservé pour l'envoi complet. */
function filterUserGroupMembers(el) {
    const list = document.getElementById('userGroupMembersList');
    if (!list) return;
    const q = normalizeSearch(el ? el.value : '');
    list.querySelectorAll('.pref-grp-member-row').forEach(row => {
        const hay = row.getAttribute('data-search') || '';
        row.classList.toggle('d-none', !!q && !hay.includes(q));
    });
}

/** Libellé du bouton d'enregistrement : « Enregistrer · N membres ». */
function updateUserGroupMembersCount() {
    const label = document.getElementById('userGroupMembersSaveLabel');
    if (!label) return;
    const list = document.getElementById('userGroupMembersList');
    const checked = list ? list.querySelectorAll('.pref-grp-cb:checked').length : 0;
    label.textContent = 'Enregistrer · ' + checked + ' membre' + (checked > 1 ? 's' : '');
}

async function handleSaveUserGroupMembers() {
    if (!_userGroupMembersModalSlug) return;
    const list = document.getElementById('userGroupMembersList');
    // L'envoi remplace la liste complète : toutes les cases cochées comptent,
    // y compris celles cachées par le filtre (état conservé dans le DOM).
    const ids = [...(list ? list.querySelectorAll('.pref-grp-cb:checked') : [])]
        .map(i => parseInt(i.value, 10)).filter(Number.isFinite);
    try {
        const result = await api.setUserGroupMembers(_userGroupMembersModalSlug, ids);
        const added = result && Array.isArray(result.added) ? result.added.length : 0;
        const removed = result && Array.isArray(result.removed) ? result.removed.length : 0;
        showToast('Membres du groupe', added + ' ajout(s), ' + removed + ' retrait(s)', 'success');
        _userGroupMembersModalInstance.hide();
        loadUserGroupsTab();
        loadAdminTagUsers();
    } catch (error) {
        showToast("Erreur lors de l'enregistrement", error.message || '', 'danger');
    }
}
