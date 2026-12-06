# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""
Nom du fichier de secrets d'un compte de service (spec. 2026-12-06 § 6.5).

`regenerate_client_secret` nommait le fichier d'après `sa.applications[0].slug` :
la première app liée, dont l'ordre n'est pas garanti sur une relation N-N, et
qui peut être celle d'un AUTRE compte (app partagée). Le fichier de l'autre
app était alors écrasé avec les identifiants de ce compte.

Désormais : le fichier porte le nom de l'app propriétaire au sens de la
convention de nom, à défaut `sa_id<id>` ; et `save_service_account_credentials`
n'écrase jamais un fichier dont le `CLIENT_ID` est celui d'un autre compte —
les identifiants vont alors dans `sa_cid_<client_id>.env`, avec un
avertissement qui ne journalise jamais le secret.
"""
import logging
import re

import pytest

from app.models import Application, ServiceAccount
from app.routes.service_accounts import decrypt_secret, save_service_account_credentials
from tests.conftest import get_auth_header


def test_save_never_overwrites_another_accounts_file(tmp_path, monkeypatch):
    monkeypatch.setattr("app.routes.service_accounts.SECRETS_DIR", tmp_path)
    (tmp_path / "sa_doc-ia.env").write_text("CLIENT_ID=sa_autre\n")
    path = save_service_account_credentials("doc-ia", "sa_moi", "le-secret")
    assert path == str(tmp_path / "sa_cid_sa_moi.env")
    assert "CLIENT_ID=sa_autre" in (tmp_path / "sa_doc-ia.env").read_text()


def test_save_overwrites_same_account_file(tmp_path, monkeypatch):
    monkeypatch.setattr("app.routes.service_accounts.SECRETS_DIR", tmp_path)
    save_service_account_credentials("doc-ia", "sa_moi", "ancien")
    path = save_service_account_credentials("doc-ia", "sa_moi", "nouveau")
    assert path == str(tmp_path / "sa_doc-ia.env")


@pytest.mark.parametrize(
    "contenu",
    [
        "# Écrit à la main, sans identifiant\nCLIENT_SECRET=inconnu\n",
        "CLIENT_ID=\nCLIENT_SECRET=inconnu\n",
    ],
    ids=["sans_ligne_client_id", "client_id_vide"],
)
def test_save_never_overwrites_unidentified_file(tmp_path, monkeypatch, contenu):
    """La cible existe mais ne porte aucune ligne `CLIENT_ID=` lisible : on
    n'écrase pas ce qu'on ne peut pas identifier."""
    monkeypatch.setattr("app.routes.service_accounts.SECRETS_DIR", tmp_path)
    (tmp_path / "sa_doc-ia.env").write_text(contenu)

    path = save_service_account_credentials("doc-ia", "sa_moi", "le-secret")

    assert path == str(tmp_path / "sa_cid_sa_moi.env")
    assert (tmp_path / "sa_doc-ia.env").read_text() == contenu
    derived = (tmp_path / "sa_cid_sa_moi.env").read_text()
    assert "CLIENT_ID=sa_moi" in derived
    written = re.search(r"^CLIENT_SECRET=(.+)$", derived, re.M).group(1).strip()
    assert decrypt_secret(written) == "le-secret"


def test_save_derivation_warns_without_logging_secret(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr("app.routes.service_accounts.SECRETS_DIR", tmp_path)
    (tmp_path / "sa_doc-ia.env").write_text("CLIENT_ID=sa_autre\n")

    with caplog.at_level(logging.WARNING, logger="app.routes.service_accounts"):
        path = save_service_account_credentials("doc-ia", "sa_moi", "le-secret")

    assert path == str(tmp_path / "sa_cid_sa_moi.env")
    warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    # L'avertissement de dérivation est le seul à citer la cible refusée
    derivation = [m for m in warnings if str(tmp_path / "sa_doc-ia.env") in m]
    assert len(derivation) == 1, warnings
    assert str(tmp_path / "sa_cid_sa_moi.env") in derivation[0]
    assert "sa_moi" in derivation[0]
    assert "le-secret" not in caplog.text


@pytest.mark.asyncio
async def test_regenerate_secret_names_file_after_owner_app(client, admin_token, async_session, tmp_path, monkeypatch):
    monkeypatch.setattr("app.routes.service_accounts.SECRETS_DIR", tmp_path)
    doc_ia = Application(name="Doc IA", slug="doc-ia", api_url="http://localhost:8000")
    bal = Application(name="Facturation Pro", slug="facturation-pro", api_url="http://localhost:8000")
    sa = ServiceAccount(name="SA - Facturation Pro", client_id="sa_bal00000000000000000000001",
                        client_secret_hash="x", is_active=True)
    sa.applications.extend([doc_ia, bal])          # « doc-ia » en premier, mais le compte appartient à « facturation-pro »
    async_session.add_all([doc_ia, bal, sa])
    await async_session.commit()
    response = await client.post(f"/api/service-accounts/{sa.id}/regenerate-secret", headers=get_auth_header(admin_token))
    assert response.status_code == 200
    assert response.json()["secrets_file"] == str(tmp_path / "sa_facturation-pro.env")


@pytest.mark.asyncio
async def test_regenerate_secret_without_owner_uses_sa_id(client, admin_token, async_session, tmp_path, monkeypatch):
    monkeypatch.setattr("app.routes.service_accounts.SECRETS_DIR", tmp_path)
    doc_ia = Application(name="Doc IA", slug="doc-ia", api_url="http://localhost:8000")
    bal = Application(name="Facturation Pro", slug="facturation-pro", api_url="http://localhost:8000")
    sa = ServiceAccount(name="SA - Libre", client_id="sa_libre000000000000000000001",
                        client_secret_hash="x", is_active=True)
    sa.applications.extend([doc_ia, bal])          # lié à deux apps, propriétaire d'aucune
    async_session.add_all([doc_ia, bal, sa])
    await async_session.commit()
    response = await client.post(f"/api/service-accounts/{sa.id}/regenerate-secret", headers=get_auth_header(admin_token))
    assert response.status_code == 200
    assert response.json()["secrets_file"] == str(tmp_path / f"sa_sa_id{sa.id}.env")


@pytest.mark.asyncio
async def test_regenerate_secret_keeps_file_of_another_account(client, admin_token, async_session, tmp_path, monkeypatch):
    """L'app propriétaire est trouvée, mais son fichier existe déjà pour un autre
    compte : il n'est jamais écrasé, et la réponse rend le chemin dérivé."""
    monkeypatch.setattr("app.routes.service_accounts.SECRETS_DIR", tmp_path)
    (tmp_path / "sa_facturation-pro.env").write_text("CLIENT_ID=sa_autre\n")
    bal = Application(name="Facturation Pro", slug="facturation-pro", api_url="http://localhost:8000")
    sa = ServiceAccount(name="SA - Facturation Pro", client_id="sa_bal00000000000000000000001",
                        client_secret_hash="x", is_active=True)
    sa.applications.append(bal)
    async_session.add_all([bal, sa])
    await async_session.commit()

    response = await client.post(f"/api/service-accounts/{sa.id}/regenerate-secret", headers=get_auth_header(admin_token))

    assert response.status_code == 200
    assert response.json()["secrets_file"] == str(tmp_path / "sa_cid_sa_bal00000000000000000000001.env")
    assert (tmp_path / "sa_facturation-pro.env").read_text() == "CLIENT_ID=sa_autre\n"
