-- SPDX-License-Identifier: AGPL-3.0-or-later
-- Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

-- Migration 076 : historique des déploiements d'apps dans update_jobs
-- (livraison 3, tâche 9 — l'ancien moteur de déploiement est retiré).
-- Les apps passent désormais par le moteur de mise à jour de l'hôte, dont le
-- Hub miroite les jobs dans update_jobs (074). L'historique de l'ancienne
-- table app_deployments y est repris une fois pour toutes — le champ
-- « dernier déploiement » des réponses d'apps lit désormais ce miroir :
--   - id : préfixé « legacy- », jamais en collision avec l'identifiant du
--     moteur (AAAAMMJJ-HHMMSS-<kind>-<sujet>-<4 hex>)
--   - state : success → succeeded, failed → failed, tout le reste (pending,
--     running : jamais finis, souvent des crashs) → cancelled
--   - origin : « legacy », distinct de ui et cli
--   - created_at/started_at : le départ du déploiement, finished_at manquant
--     replacé au départ
-- Puis la table est retirée. Le modèle AppDeployment ne l'écrit plus
-- (create_all ne la matérialise plus) : sur installation neuve, la 056 la
-- crée vide plus tôt dans la série — cette migration reprend zéro ligne et
-- la retire.
-- Aucun point-virgule dans les commentaires (le runner découpe le SQL dessus).

INSERT INTO update_jobs (id, kind, subject, state, origin, created_at, started_at, finished_at)
SELECT 'legacy-' || id::text, 'app', app_slug,
       CASE status WHEN 'success' THEN 'succeeded'
                   WHEN 'failed'  THEN 'failed'
                   ELSE 'cancelled' END,
       'legacy',
       started_at,
       started_at,
       COALESCE(finished_at, started_at)
FROM app_deployments;

DROP TABLE IF EXISTS app_deployments;
