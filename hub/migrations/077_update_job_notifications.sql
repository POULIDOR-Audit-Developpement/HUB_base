-- SPDX-License-Identifier: AGPL-3.0-or-later
-- Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

-- Migration 077 : notification du verdict aux admins + point de restauration
-- (système de mise à jour, livraison 4, tâche 2).
-- notified : verdict (ou entrée dans blocked_host_step) déjà notifié aux
-- admins — une seule notification par job, drapeau posé par le miroir à la
-- transition. NOT NULL à défaut serveur false : les lignes migrées par la
-- 076 naissent non notifiées, un INSERT SQL nu qui omet la colonne reste
-- accepté.
-- restore_point : chemin du manifeste du point de restauration, tel que le
-- moteur le rend (né avec la tâche 3). Le retour manuel le lit.
-- rollback_tags : étiquettes des images conservées pour le retour manuel.
-- Idempotent (IF NOT EXISTS) : une installation neuve matérialise déjà ces
-- colonnes via create_all, le modèle les déclare en bout de table (bout où
-- ALTER les pose).
-- Aucun point-virgule dans les commentaires (le runner découpe le SQL dessus)

ALTER TABLE update_jobs ADD COLUMN IF NOT EXISTS notified BOOLEAN NOT NULL DEFAULT false;
ALTER TABLE update_jobs ADD COLUMN IF NOT EXISTS restore_point TEXT;
ALTER TABLE update_jobs ADD COLUMN IF NOT EXISTS rollback_tags JSON;
