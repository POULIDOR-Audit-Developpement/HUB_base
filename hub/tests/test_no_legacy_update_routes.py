# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Garde : l'interface legacy des mises à jour du Hub est bien partie.

La livraison 3 puis 4 ont remplacé l'ancienne proxy
`routes/system_update.py` (GET /api/admin/system/update-status,
POST /api/admin/system/update, GET /api/admin/system/update-job) par le
centre (`routes/updates.py` : GET /api/admin/updates/status,
POST /api/admin/updates/hub, POST /api/admin/apps/{slug}/rollback…) et
le module front `system-update.js` par `updates-center.js`. Ce garde
empêche toute réintroduction — code OU commentaire — des routes et du
module legacy dans `hub/app`, `frontend/public/js` ET
`frontend/public/index.html` (revue finale : le vecteur de régression
le plus plausible est un script tag ou un panneau réintroduit dans la
page elle-même) :

- les chemins legacy `/update-status`, `/update-job`, `/update/run`
  (les traits d'union sont les routes HUB legacy ; le moteur, lui,
  parle en slashs — /update/status, /update/job, /update/run côté
  hubctl — et ce vocabulaire-là reste légitime côté client Hub) ;
- toute référence au module front supprimé `system-update.js`
  (graphie script tag) ou `system_update.js` (graphie souligné).

HORS périmètre assumé : la route `GET /api/admin/system/stats` du
cockpit — conservée (URL identique), déplacée dans routes/updates.py —
ne mentionne aucun de ces chemins ; le CHANGELOG et les tests citent
encore l'histoire, ils ne sont pas scannés.
"""
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
HUB_APP_DIR = REPO_ROOT / "hub" / "app"
FRONTEND_JS_DIR = REPO_ROOT / "frontend" / "public" / "js"
# La page elle-même : le vecteur de régression le plus plausible est un
# script tag / panneau legacy réintroduit dans index.html (revue finale).
INDEX_HTML = REPO_ROOT / "frontend" / "public" / "index.html"

FORBIDDEN = (
    "/update-status",
    "/update-job",
    "/update/run",
    "system-update.js",
    "system_update.js",
)

SCANNED_SUFFIXES = (".py", ".js", ".html")


def _scanned_files():
    if (not HUB_APP_DIR.is_dir() or not FRONTEND_JS_DIR.is_dir()
            or not INDEX_HTML.is_file()):
        # allow_module_level requis : en docker (make test-docker) les
        # sources ne sont pas toutes copiées dans l'image (hub/Dockerfile
        # ne copie que app/, migrations/, pki.py — jamais frontend/).
        pytest.skip(
            f"dossiers introuvables: {HUB_APP_DIR}, {FRONTEND_JS_DIR}, "
            f"{INDEX_HTML}",
            allow_module_level=True)
    files = sorted(HUB_APP_DIR.rglob("*.py"))
    files += sorted(FRONTEND_JS_DIR.rglob("*.js"))
    files.append(INDEX_HTML)
    assert files, "aucun fichier source trouvé pour le garde legacy"
    return files


@pytest.mark.unit
@pytest.mark.parametrize(
    "forbidden", FORBIDDEN, ids=lambda s: s.replace("/", "_"))
def test_no_legacy_update_reference(forbidden):
    """Aucune référence aux routes/module legacy des mises à jour.

    Un seul assert par motif (paramétré) : l'échec nomme le motif fautif,
    le fichier et la ligne — la régression est localisée d'un coup d'œil.
    """
    offenders = []
    for path in _scanned_files():
        if path.suffix not in SCANNED_SUFFIXES:
            continue
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except UnicodeDecodeError:
            continue
        for no, line in enumerate(lines, start=1):
            if forbidden in line:
                offenders.append(f"{path.relative_to(REPO_ROOT)}:{no}: "
                                 f"{line.strip()[:100]}")
    assert not offenders, (
        f"référence legacy « {forbidden} » trouvée :\n"
        + "\n".join(offenders))
