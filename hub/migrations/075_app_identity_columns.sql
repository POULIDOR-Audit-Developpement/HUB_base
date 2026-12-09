-- SPDX-License-Identifier: AGPL-3.0-or-later
-- Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

-- Migration 075 : identité d'une app sur l'hôte (colonnes de la table applications)
-- Spec 2026-12-06 (système de mise à jour), § 16 — livraison 3.
-- host_path : dossier réel de l'app sous APPS (le dossier peut différer du slug).
-- compose_project : projet Docker Compose réel (label com.docker.compose.project),
-- jamais un « -p <slug> » supposé.
-- remote_scheme : schéma de l'origine git (https | ssh | none sans dépôt).
-- Résolues par le Hub puis enregistrées sur la fiche, à la soumission d'un job
-- de mise à jour ou d'installation ou au scan d'adoption — jamais devinées par
-- le moteur. La résolution se fait toujours avant l'écriture.
-- Toutes nullable : NULL tant que l'identité n'a pas été résolue (app non
-- gérée, distante, atelier), et l'INSERT de la migration 026 ne les porte pas.
-- Idempotent : une installation neuve matérialise déjà ces colonnes via create_all
-- Aucun point-virgule dans les commentaires (le runner découpe le SQL dessus)

ALTER TABLE applications ADD COLUMN IF NOT EXISTS host_path VARCHAR(512);
ALTER TABLE applications ADD COLUMN IF NOT EXISTS compose_project VARCHAR(100);
ALTER TABLE applications ADD COLUMN IF NOT EXISTS remote_scheme VARCHAR(16);
