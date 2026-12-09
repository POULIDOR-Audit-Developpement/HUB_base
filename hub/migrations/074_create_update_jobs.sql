-- SPDX-License-Identifier: AGPL-3.0-or-later
-- Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

-- Migration 074 : table miroir update_jobs (jobs du moteur de mise à jour de l'hôte)
-- Spec 2026-12-06 (système de mise à jour), § 14 — livraison 3.
-- hub-api devient client du moteur (hubctl-update.service) : la source de
-- vérité d'un job reste le journal de l'hôte, cette table n'en est que le
-- miroir, alimenté par la tâche de fond de synchronisation et lue par l'UI.
-- Identifiant = celui du moteur (AAAAMMJJ-HHMMSS-<kind>-<sujet>-<4 hex>),
-- 75 caractères au plus (22 + kind + slug de 50) : colonne de 80.
-- Pas de FK : le sujet d'un job est un slug d'app ou « hub », cohérent avec
-- app_deployments.
-- La table app_deployments n'est PAS touchée ici — des routes la lisent
-- encore. Son historique est migré puis la table retirée par la migration 076.
-- Idempotent : une installation neuve matérialise déjà cette table via create_all
-- (mêmes colonnes, mêmes index : ix_<table>_<colonne>, gardé par test)
-- Aucun point-virgule dans les commentaires (le runner découpe le SQL dessus)

CREATE TABLE IF NOT EXISTS update_jobs (
    id             VARCHAR(80) PRIMARY KEY,
    kind           VARCHAR(10) NOT NULL,
    subject        VARCHAR(100) NOT NULL,
    state          VARCHAR(24) NOT NULL,
    step           VARCHAR(32),
    plan           JSON,
    verdict        JSON,
    versions       JSON,
    timings        JSON,
    mode           VARCHAR(16),
    origin         VARCHAR(16),
    triggered_by   VARCHAR(100),
    switch_started BOOLEAN NOT NULL DEFAULT FALSE,
    created_at     TIMESTAMP,
    updated_at     TIMESTAMP,
    started_at     TIMESTAMP,
    finished_at    TIMESTAMP
);

CREATE INDEX IF NOT EXISTS ix_update_jobs_subject ON update_jobs (subject);
CREATE INDEX IF NOT EXISTS ix_update_jobs_state ON update_jobs (state);
