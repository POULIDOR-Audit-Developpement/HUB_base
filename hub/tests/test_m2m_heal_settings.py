# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""
Réglages de l'auto-réparation des identifiants M2M orphelins — valeurs par défaut.

Ces quatre champs (spec 2026-12-06, livraison 2) sont lus par l'évaluation des
impasses (min_refusals, liveness_s), le vérificateur d'alertes (alert_after_s)
et la tâche périodique d'évaluation (tick_s). Ils parviennent au conteneur
hub-api par le bloc `environment` de docker-compose.yml et sont documentés
dans .env.example.
"""


def test_m2m_autoheal_defaults(settings):
    assert settings.m2m_autoheal_min_refusals == 3
    assert settings.m2m_autoheal_liveness_s == 3600
    assert settings.m2m_autoheal_alert_after_s == 600
    assert settings.m2m_autoheal_tick_s == 60
