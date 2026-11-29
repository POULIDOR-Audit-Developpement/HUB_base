-- 072 : préférence « ignorable » (spec 2026-11-29)
-- onboarding_optional : une catégorie optionnelle ne déclenche pas la popup
-- d'onboarding (raisons newcat/onboarding), tout en restant remplissable
-- dans « Mes préférences ». Défaut false = comportement actuel inchangé.
-- Idempotent : fresh install matérialise déjà cette colonne via create_all.

ALTER TABLE tag_categories ADD COLUMN IF NOT EXISTS onboarding_optional BOOLEAN NOT NULL DEFAULT false;
