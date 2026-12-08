# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""
Nom du fichier de secrets d'un compte de service (spec. 2026-12-06 § 6.5).

`regenerate_client_secret` nommait le fichier d'après `sa.applications[0].slug` :
la première app liée, dont l'ordre n'est pas garanti sur une relation N-N, et
qui peut être celle d'un AUTRE compte (app partagée). Le fichier de l'autre
app était alors écrasé avec les identifiants de ce compte.

Désormais, pour `regenerate_client_secret` :
- le fichier porte le nom d'une app liée dont le compte est propriétaire au sens
  de la convention de nom, et d'elle seule : un compte qui n'est propriétaire
  d'aucune de ses apps, même lié à une seule, ne prend pas le nom canonique de
  cette app et reçoit `sa_id<id>` ;
- sans app liée, pas de fichier (`secrets_file` null).

Et `save_service_account_credentials` n'écrase jamais un fichier dont le
`CLIENT_ID` est celui d'un autre compte, ni un fichier qu'on ne peut pas
identifier : les identifiants vont alors dans `sa_cid_<client_id>.env`, avec un
avertissement qui ne journalise jamais le secret.
"""
import logging
import re

import pytest
from sqlalchemy import select

from app.models import Application, ServiceAccount, AuditLog
from app.routes.service_accounts import decrypt_secret, save_service_account_credentials
from tests.conftest import get_auth_header


async def _seed_owner_sa(session):
    """Compte propriétaire d'une app liée (convention de nom) : le cas nominal
    de la rotation — le fichier de secrets porte le slug de l'app."""
    bal = Application(name="Facturation Pro", slug="facturation-pro", api_url="http://localhost:8000")
    sa = ServiceAccount(name="SA - Facturation Pro", client_id="sa_bal00000000000000000000001",
                        client_secret_hash="x", is_active=True)
    sa.applications.append(bal)
    session.add_all([bal, sa])
    await session.commit()
    return sa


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
    # La cible est bien réécrite : elle porte le secret de la seconde écriture
    content = (tmp_path / "sa_doc-ia.env").read_text()
    written = re.search(r"^CLIENT_SECRET=(.+)$", content, re.M).group(1).strip()
    assert decrypt_secret(written) == "nouveau"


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

    # Tout le journal du module, à partir de DEBUG : l'absence du secret est
    # prouvée pour chaque enregistrement, pas seulement pour les avertissements
    with caplog.at_level(logging.DEBUG, logger="app.routes.service_accounts"):
        path = save_service_account_credentials("doc-ia", "sa_moi", "le-secret")

    assert path == str(tmp_path / "sa_cid_sa_moi.env")
    warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    # L'avertissement de dérivation est le seul à citer la cible refusée
    derivation = [m for m in warnings if str(tmp_path / "sa_doc-ia.env") in m]
    assert len(derivation) == 1, warnings
    assert str(tmp_path / "sa_cid_sa_moi.env") in derivation[0]
    assert "sa_moi" in derivation[0]
    assert "le-secret" not in caplog.text


def test_save_derivation_filters_client_id_like_the_target_name(tmp_path, monkeypatch):
    """Le nom dérivé filtre le `client_id` comme la cible filtre le nom : un
    identifiant malformé (donnée restaurée) ne construit pas un chemin inattendu."""
    monkeypatch.setattr("app.routes.service_accounts.SECRETS_DIR", tmp_path)
    (tmp_path / "sa_doc-ia.env").write_text("CLIENT_ID=sa_autre\n")

    path = save_service_account_credentials("doc-ia", "SA_Moi/Autre", "le-secret")

    assert path == str(tmp_path / "sa_cid_sa_moi_autre.env")
    assert "CLIENT_ID=SA_Moi/Autre" in (tmp_path / "sa_cid_sa_moi_autre.env").read_text()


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
async def test_regenerate_secret_single_app_not_owned_uses_sa_id(client, admin_token, async_session, tmp_path, monkeypatch):
    """Compte lié à une SEULE app dont il n'est pas propriétaire au sens de la
    convention de nom : il n'occupe pas le nom canonique de cette app."""
    monkeypatch.setattr("app.routes.service_accounts.SECRETS_DIR", tmp_path)
    bal = Application(name="Facturation Pro", slug="facturation-pro", api_url="http://localhost:8000")
    sa = ServiceAccount(name="SA - Libre", client_id="sa_libre000000000000000000001",
                        client_secret_hash="x", is_active=True)
    sa.applications.append(bal)                    # lié à une seule app, propriétaire d'aucune
    async_session.add_all([bal, sa])
    await async_session.commit()

    response = await client.post(f"/api/service-accounts/{sa.id}/regenerate-secret", headers=get_auth_header(admin_token))

    assert response.status_code == 200
    assert response.json()["secrets_file"] == str(tmp_path / f"sa_sa_id{sa.id}.env")
    # Ce fichier existe, et lui seul : `sa_facturation-pro.env` n'est pas créé
    # (le trousseau JWT de test est semé ailleurs dans tmp_path, hors `.env`)
    assert sorted(p.name for p in tmp_path.glob("*.env")) == [f"sa_sa_id{sa.id}.env"]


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


@pytest.mark.asyncio
async def test_regenerate_secret_without_app_writes_no_file(client, admin_token, async_session, tmp_path, monkeypatch):
    """Comportement délibéré : un compte sans application liée n'a pas de fichier
    de secrets — `secrets_file` null, rien d'écrit."""
    monkeypatch.setattr("app.routes.service_accounts.SECRETS_DIR", tmp_path)
    sa = ServiceAccount(name="SA - Sans App", client_id="sa_sansapp00000000000000000001",
                        client_secret_hash="x", is_active=True)
    async_session.add(sa)
    await async_session.commit()

    response = await client.post(f"/api/service-accounts/{sa.id}/regenerate-secret", headers=get_auth_header(admin_token))

    assert response.status_code == 200
    assert response.json()["secrets_file"] is None
    assert not list(tmp_path.glob("*.env"))


@pytest.mark.asyncio
async def test_regenerate_secret_delegates_to_rotate_sa_secret(client, admin_token, async_session, tmp_path, monkeypatch):
    """Filet de l'extraction de `rotate_sa_secret` : la factorisation ne change
    rien au comportement observable du endpoint (hash renouvelé en base,
    audit `sa_secret_regenerated` unique)."""
    monkeypatch.setattr("app.routes.service_accounts.SECRETS_DIR", tmp_path)
    sa = await _seed_owner_sa(async_session)
    before = sa.client_secret_hash
    response = await client.post(f"/api/service-accounts/{sa.id}/regenerate-secret", headers=get_auth_header(admin_token))
    assert response.status_code == 200
    await async_session.refresh(sa)
    assert sa.client_secret_hash != before
    actions = [a.action for a in (await async_session.execute(select(AuditLog))).scalars().all()]
    assert actions.count("sa_secret_regenerated") == 1
