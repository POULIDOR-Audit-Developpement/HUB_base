-- SPDX-License-Identifier: AGPL-3.0-or-later
-- Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

-- Migration 071: droits (attribution admin) et groupes d'utilisateurs
-- Idempotent : une installation neuve matérialise déjà ces objets via create_all
-- Aucun point-virgule dans les commentaires (le runner découpe le SQL dessus)

ALTER TABLE tag_categories ADD COLUMN IF NOT EXISTS assignment VARCHAR(20) NOT NULL DEFAULT 'user';

CREATE TABLE IF NOT EXISTS tag_category_apps (
    category_id INTEGER NOT NULL REFERENCES tag_categories(id) ON DELETE CASCADE,
    app_id      INTEGER NOT NULL REFERENCES applications(id) ON DELETE CASCADE,
    PRIMARY KEY (category_id, app_id)
);

CREATE INDEX IF NOT EXISTS ix_tag_category_apps_app_id ON tag_category_apps (app_id);

CREATE TABLE IF NOT EXISTS user_groups (
    id          SERIAL PRIMARY KEY,
    slug        VARCHAR(80) NOT NULL UNIQUE,
    name        VARCHAR(100) NOT NULL UNIQUE,
    description TEXT,
    created_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS user_group_members (
    group_id   INTEGER NOT NULL REFERENCES user_groups(id) ON DELETE CASCADE,
    user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (group_id, user_id)
);

CREATE INDEX IF NOT EXISTS ix_user_group_members_group_id ON user_group_members (group_id);
CREATE INDEX IF NOT EXISTS ix_user_group_members_user_id ON user_group_members (user_id);

CREATE TABLE IF NOT EXISTS user_group_rights (
    id          SERIAL PRIMARY KEY,
    group_id    INTEGER NOT NULL REFERENCES user_groups(id) ON DELETE CASCADE,
    category_id INTEGER NOT NULL REFERENCES tag_categories(id) ON DELETE CASCADE,
    value       VARCHAR(255) NOT NULL,
    created_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS ix_user_group_rights_group_id ON user_group_rights (group_id);
CREATE INDEX IF NOT EXISTS ix_user_group_rights_category_id ON user_group_rights (category_id);
CREATE UNIQUE INDEX IF NOT EXISTS uq_user_group_rights_group_category_value ON user_group_rights (group_id, category_id, value);
