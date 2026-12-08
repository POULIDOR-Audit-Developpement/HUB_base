# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""
Réglages de l'auto-réparation des identifiants M2M orphelins — valeurs par défaut.

Les quatre champs de la livraison 2 (spec 2026-12-06) sont lus par l'évaluation
des impasses (min_refusals, liveness_s), le vérificateur d'alertes
(alert_after_s) et la tâche périodique d'évaluation (tick_s) ; les six de la
livraison 3 pilotent la réparation elle-même (interrupteur, redémarrage, délai
d'adoption, cadence, espacement). Ils parviennent au conteneur hub-api par le
bloc `environment` de docker-compose.yml et sont documentés dans .env.example.
"""
from app.config import Settings

_M2M_AUTOHEAL_VARS = (
    "M2M_AUTOHEAL_MIN_REFUSALS",
    "M2M_AUTOHEAL_LIVENESS_S",
    "M2M_AUTOHEAL_ALERT_AFTER_S",
    "M2M_AUTOHEAL_TICK_S",
)

# Les six de la réparation : même parade. Lu sur le singleton `get_settings()`
# (héritant de l'environnement du processus), ce test était faux sur tout
# poste qui exporte ces variables dans son shell.
_M2M_AUTOHEAL_REPAIR_VARS = (
    "M2M_AUTOHEAL_ENABLED",
    "M2M_AUTOHEAL_RESTART",
    "M2M_AUTOHEAL_ADOPT_TIMEOUT_S",
    "M2M_AUTOHEAL_PER_HOUR",
    "M2M_AUTOHEAL_PER_DAY",
    "M2M_AUTOHEAL_SPACING_S",
)


def test_m2m_autoheal_defaults(monkeypatch):
    """Les DÉFAUTS, quel que soit l'environnement qui lance la suite : les quatre
    variables sont retirées de l'environnement du test et `Settings` est instancié
    frais, sans lire de fichier `.env` (pydantic-settings en lit un dans le
    répertoire courant). Lu sur le singleton `get_settings()`, héritant de
    l'environnement, ce test échouait dès qu'un déploiement personnalisait un
    seuil."""
    for variable in _M2M_AUTOHEAL_VARS:
        monkeypatch.delenv(variable, raising=False)
    settings = Settings(_env_file=None)
    assert settings.m2m_autoheal_min_refusals == 3
    assert settings.m2m_autoheal_liveness_s == 3600
    assert settings.m2m_autoheal_alert_after_s == 600
    assert settings.m2m_autoheal_tick_s == 60


def test_m2m_autoheal_repair_defaults(monkeypatch):
    """Même preuve pour les six réglages de la réparation : les variables
    sont retirées de l'environnement du test et `Settings` est instancié
    frais, sans lire de fichier `.env`."""
    for variable in _M2M_AUTOHEAL_REPAIR_VARS:
        monkeypatch.delenv(variable, raising=False)
    settings = Settings(_env_file=None)
    assert settings.m2m_autoheal_enabled is False
    assert settings.m2m_autoheal_restart is False
    assert settings.m2m_autoheal_adopt_timeout_s == 420
    assert (settings.m2m_autoheal_per_hour, settings.m2m_autoheal_per_day, settings.m2m_autoheal_spacing_s) == (1, 3, 10)
