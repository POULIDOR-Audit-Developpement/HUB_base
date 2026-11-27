import pytest
from sqlalchemy.ext.asyncio import AsyncSession
from app.models import AppSetting, User
from app.rights import GROUPS_CLAIM_KEY
from tests.conftest import get_auth_header
from tests.test_api_auth import decode_jwt_payload
from tests.rights_helpers import seed_droit_and_group

EXPECTED = {"role-exemple": ["saisie"], GROUPS_CLAIM_KEY: ["comptables"]}


@pytest.fixture(autouse=True)
async def _ensure_account_requests_enabled(async_session: AsyncSession):
    """Injecte le setting account_requests_enabled=true pour tous les tests.

    Reprise de la fixture autouse de tests/test_account_requests.py : sans elle,
    la soumission de demande de compte renvoie 403 (setting absent)."""
    async_session.add(AppSetting(key="account_requests_enabled", value="true"))
    await async_session.commit()


@pytest.mark.asyncio
async def test_password_grant_carries_rights_and_groups(client, async_session, test_user):
    await seed_droit_and_group(async_session, test_user)
    response = await client.post("/api/auth/token", data={
        "grant_type": "password", "username": "testuser", "password": "testpass123"})
    assert response.status_code == 200
    assert decode_jwt_payload(response.json()["access_token"])["tags"] == EXPECTED


@pytest.mark.asyncio
async def test_launch_token_carries_rights_and_groups(client, async_session, user_with_app_access):
    from app.auth import create_access_token
    user, app = user_with_app_access
    await seed_droit_and_group(async_session, user)
    token, _, _ = create_access_token(username=user.username, apps={})
    response = await client.post(f"/api/auth/apps/{app.slug}/launch", headers=get_auth_header(token))
    assert response.status_code == 200
    assert decode_jwt_payload(response.json()["access_token"])["tags"] == EXPECTED


@pytest.mark.asyncio
async def test_sso_token_carries_rights_and_groups(client, async_session, user_with_app_access):
    user, app = user_with_app_access
    await seed_droit_and_group(async_session, user)
    response = await client.post("/api/auth/sso", data={
        "username": user.username, "password": "testpass123", "app_slug": app.slug}, follow_redirects=False)
    assert response.status_code == 303
    token = response.headers["Location"].split("access_token=")[1].split("&")[0]
    assert decode_jwt_payload(token)["tags"] == EXPECTED


@pytest.mark.asyncio
async def test_refresh_endpoints_carry_rights_and_groups(client, async_session, test_user):
    await seed_droit_and_group(async_session, test_user)
    login = await client.post("/api/auth/token", data={
        "grant_type": "password", "username": "testuser", "password": "testpass123"})
    refresh_a = login.json()["refresh_token"]
    via_json = await client.post("/api/auth/token/refresh", json={"refresh_token": refresh_a})
    assert via_json.status_code == 200
    assert decode_jwt_payload(via_json.json()["access_token"])["tags"] == EXPECTED
    via_grant = await client.post("/api/auth/token", data={
        "grant_type": "refresh_token", "refresh_token": via_json.json()["refresh_token"]})
    assert via_grant.status_code == 200
    assert decode_jwt_payload(via_grant.json()["access_token"])["tags"] == EXPECTED


@pytest.mark.asyncio
async def test_auto_login_carries_rights_and_groups(client, async_session, admin_user, admin_token):
    from sqlalchemy import select
    from tests.test_account_requests import submit_request
    resp = await submit_request(client, username="autologin.droit")
    rid, polling_token = resp.json()["request_id"], resp.json()["polling_token"]
    await client.post(f"/api/account-requests/{rid}/approve", json={}, headers=get_auth_header(admin_token))
    poll = await client.get(f"/api/account-requests/{rid}/status", params={"token": polling_token})
    new_user = (await async_session.execute(select(User).where(User.username == "autologin.droit"))).scalar_one()
    await seed_droit_and_group(async_session, new_user)
    login = await client.post("/api/account-requests/auto-login",
                              json={"auto_login_token": poll.json()["auto_login_token"]})
    assert login.status_code == 200
    assert decode_jwt_payload(login.json()["access_token"])["tags"] == EXPECTED


@pytest.mark.asyncio
async def test_login_redirect_carries_rights_and_groups(client, async_session, test_user):
    await seed_droit_and_group(async_session, test_user)
    response = await client.post("/api/auth/login", json={
        "username": "testuser", "password": "testpass123", "redirect_to": "/x"}, follow_redirects=False)
    assert response.status_code == 303, response.text
    token = response.headers["Location"].split("access_token=")[1].split("&")[0]
    assert decode_jwt_payload(token)["tags"] == EXPECTED


@pytest.mark.asyncio
async def test_user_without_rights_or_groups_keeps_today_claims(client, async_session, test_user):
    response = await client.post("/api/auth/token", data={
        "grant_type": "password", "username": "testuser", "password": "testpass123"})
    payload = decode_jwt_payload(response.json()["access_token"])
    assert "tags" not in payload            # comportement actuel : claim absent quand vide
