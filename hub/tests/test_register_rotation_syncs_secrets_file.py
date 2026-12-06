# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""
La rotation de secret du register doit synchroniser `sa_<slug>.env`.

Incident du 04/12/2026 (prod) : le ré-enregistrement avec le jeton du
propriétaire SANS marqueur idempotent régénère le secret (hash posé en DB)
mais n'écrit jamais le fichier secrets — le fichier garde l'ancien secret :
`verify_password(fichier, hash DB)` renvoie False et le mint M2M répond 401,
l'app reste « hors ligne » côté Hub. Le chemin T1 voisin (SA recréé), lui,
écrit le fichier : même contrat exigé ici (parité).
"""
from pathlib import Path
from unittest.mock import patch

from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import get_password_hash, verify_password
from app.models import Application, ServiceAccount, service_account_app_access
from app.routes.service_accounts import read_service_account_credentials


async def test_rotation_register_synchronise_le_fichier_secrets(
    client: AsyncClient, async_session: AsyncSession, tmp_path: Path, monkeypatch
):
    # Le fichier secrets doit s'écrire dans tmp_path (jamais /code/secrets)
    monkeypatch.setattr("app.routes.service_accounts.SECRETS_DIR", tmp_path)

    app = Application(
        name="Rotation App",
        slug="rotation-app",
        api_url="http://localhost:8000",
        is_active=True,
    )
    async_session.add(app)
    await async_session.flush()
    sa = ServiceAccount(
        name="SA - Rotation App",
        client_id="rotation_client_id_1",
        client_secret_hash=get_password_hash("secret_S1"),
        is_active=True,
    )
    async_session.add(sa)
    await async_session.flush()
    await async_session.execute(
        service_account_app_access.insert().values(
            service_account_id=sa.id, app_id=app.id
        )
    )
    await async_session.commit()

    mint = await client.post(
        "/api/auth/token",
        data={
            "grant_type": "client_credentials",
            "client_id": "rotation_client_id_1",
            "client_secret": "secret_S1",
        },
    )
    assert mint.status_code == 200, f"{mint.status_code}: {mint.text}"
    owner_token = mint.json()["access_token"]

    # Re-register avec le jeton du propriétaire, SANS le marqueur idempotent
    # → branche « rotation » du register
    with patch("app.routes.apps.is_docker_network_ip", return_value=True):
        response = await client.post(
            "/api/apps/register",
            json={"slug": "rotation-app", "api_port": 8080, "frontend_port": 3000},
            headers={"Authorization": f"Bearer {owner_token}"},
        )
    assert response.status_code == 200, f"{response.status_code}: {response.text}"
    data = response.json()
    assert data["is_new"] is False
    rotated_secret = data["credentials"]["client_secret"]

    # Le fichier secrets doit contenir le secret ROTÉ (parité avec le T1), relu
    # par le chemin de production : dès que SECRETS_ENCRYPTION_KEY est définie,
    # le fichier stocke le secret CHIFFRÉ (`ENC:…`, Fernet) — en clair sinon.
    # Le déchiffrer à la main en retirant le préfixe `ENC:` ne déchiffre rien
    # (decrypt_secret n'agit que sur un secret préfixé) : le test échouait alors
    # sur tout déploiement réel.
    env_file = tmp_path / "sa_rotation-app.env"
    assert env_file.exists(), "la rotation doit écrire sa_<slug>.env (parité T1)"
    stored = read_service_account_credentials("rotation-app")
    assert stored is not None, "le fichier écrit par la rotation doit se relire"
    file_client_id, file_secret = stored["client_id"], stored["client_secret"]
    assert file_secret == rotated_secret, (
        "le fichier secrets doit contenir le secret retourné par le register"
    )

    # Cohérence DB : le hash en DB correspond au secret du fichier
    async_session.expire_all()
    sa_db = (
        await async_session.execute(
            select(ServiceAccount).where(
                ServiceAccount.client_id == file_client_id
            )
        )
    ).scalar_one()
    assert verify_password(file_secret, sa_db.client_secret_hash), (
        "le hash DB doit correspondre au secret du fichier secrets"
    )
