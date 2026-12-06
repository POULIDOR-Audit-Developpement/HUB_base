-- SPDX-License-Identifier: AGPL-3.0-or-later
-- Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

-- Migration 073 : état persistant des impasses M2M (table m2m_heal_state)
-- Spec 2026-12-06 (auto-réparation des identifiants M2M orphelins), livraison 2.
-- Une ligne par app : compteur de refus « jeton absent » de la porte de
-- ré-inscription, horodatages de l'impasse et des réparations, secret régénéré
-- en attente de poussée (forme chiffrée). La ligne suit son app (ON DELETE
-- CASCADE) : c'est un état reconstitué par les refus, jamais restauré.
-- Idempotent : une installation neuve matérialise déjà cette table via create_all
-- Aucun point-virgule dans les commentaires (le runner découpe le SQL dessus)

CREATE TABLE IF NOT EXISTS m2m_heal_state (
    app_slug            VARCHAR(50) PRIMARY KEY REFERENCES applications(slug) ON DELETE CASCADE,
    refusals            INTEGER NOT NULL DEFAULT 0,
    orphan_since        TIMESTAMP,
    last_refusal_at     TIMESTAMP,
    last_refusal_ip     VARCHAR(45),
    last_heal_at        TIMESTAMP,
    heal_times          TEXT NOT NULL DEFAULT '[]',
    gave_up_at          TIMESTAMP,
    last_error          VARCHAR(64),
    pending_secret_enc  TEXT,
    pending_since       TIMESTAMP
);
