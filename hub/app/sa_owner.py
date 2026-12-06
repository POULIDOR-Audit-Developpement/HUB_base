# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Convention de propriété d'un compte de service (SA).

Un SA est « propriétaire » d'une app quand son nom est l'une des formes
canoniques de l'app (`_sa_matches_owner_name`). La convention est lue par les
routes d'inscription (`routes/apps.py`), l'état des impasses M2M
(`m2m_heal.py`) et le nom du fichier de secrets (`routes/service_accounts.py`),
qui ne peuvent pas s'importer entre eux sans cycle : elle vit donc ici, sans
aucune dépendance de routage ni de base. `routes/apps.py` ré-exporte chacun
de ces noms pour les importations existantes.
"""
import re
from typing import Optional

from app.models import Application, ServiceAccount


def generate_slug(name: str) -> str:
    """Génère un slug à partir du nom"""
    slug = name.lower()
    slug = re.sub(r'[^a-z0-9]+', '-', slug)
    slug = slug.strip('-')
    return slug


def _sa_matches_owner_name(sa_name: str, app_slug: str, app_name: str) -> bool:
    """Le SA est propriétaire ssi son nom correspond EXACTEMENT à l'une des
    formes canoniques de l'app — JAMAIS par sous-chaîne.

    Formes reconnues (insensibles à la casse et aux variations d'espacements) :
      1. « SA - <App Name> » — convention posée à l'auto-registration ;
      2. le slug pur de l'app (SA nommé directement par le slug) ;
      3. forme slug-normalisée de (1).

    Historique : le matching par sous-chaîne (`app_slug in sa_name_lower`)
    faisait que le register de `exemple` rotait le secret de
    « SA - Exemple Paie » (app `exemple-paie`) — livré à la mauvaise
    stack, 401 en boucle sans issue self-service (V4, 15/11/2026 ; même
    classe que l'incident Philia Proxy → Exemple App 8). Les familles
    d'apps aux noms préfixés (exemple/exemple-paie/exemple-pec, autre-app-*,
    tiers-app-*) ne doivent jamais se voler leurs secrets entre elles.
    """
    sa_name_clean = (sa_name or "").strip().lower()
    canonical = f"sa - {app_name}".strip().lower()
    return (
        sa_name_clean == canonical
        or sa_name_clean == app_slug.strip().lower()
        or generate_slug(sa_name or "") == generate_slug(canonical)
    )


def _is_owner_service_account(app: Application, sa: ServiceAccount) -> bool:
    """Détermine si un service account est le SA propriétaire d'une application
    (égalité exacte des formes canoniques — cf. `_sa_matches_owner_name`)."""
    return _sa_matches_owner_name(sa.name, app.slug, app.name)


def is_owner_service_account(sa, app_slug: str, app_name: str) -> bool:
    """Un SA est 'propriétaire' d'une app s'il a été créé pour elle lors de
    l'auto-registration. Convention nominale partagée avec delete_app_cascade.
    Pour une app partagée, la relation N-N contient aussi les SA des autres
    apps (accès shared) — ils ne doivent JAMAIS être sélectionnés pour une
    rotation/recréation.

    Matching en égalité exacte (cf. `_sa_matches_owner_name`) — les
    sous-chaînes faisaient matcher des SA d'autres apps de la même famille
    nominale (exemple vs exemple-paie/exemple-pec)."""
    return _sa_matches_owner_name(sa.name, app_slug, app_name)


def _resolve_sa_owner_app(sa: ServiceAccount) -> Optional[Application]:
    """Résout l'app d'identité d'un service account, de façon déterministe.

    AN-1 (banc 2026-09-10) : `sa.applications[0]` sur une relation N-N non
    ordonnée livre une app arbitraire pour tout SA multi-apps. L'app
    retournée est donc :
    1. celle dont le SA est propriétaire (convention de nommage
       `_is_owner_service_account`) ;
    2. sinon son unique app liée (déterministe, pas d'ambiguïté) ;
    3. sinon None (multi-apps sans propriétaire identifiable → l'appelant
       doit refuser plutôt que livrer une app arbitraire).
    """
    apps = list(sa.applications or [])
    if not apps:
        return None
    owner_app = next(
        (app for app in apps if _is_owner_service_account(app, sa)),
        None,
    )
    if owner_app:
        return owner_app
    return apps[0] if len(apps) == 1 else None
