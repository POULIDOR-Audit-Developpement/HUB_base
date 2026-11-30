# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Aucun événement de télémétrie ne doit plus être émis (design §5, règle §4.1).

Types supprimés à la source (la collecte interne — AuditLog, ErrorLog,
segments de présence, sessions — reste inchangée, seuls les push SSE
disparaissent) :
- audit_updated (fin des push d'activité d'audit) ;
- active_users_changed (fin du push de présence) ;
- stats_updated (fin du push périodique de compteurs).

Le spy branche `notify_event` à la SOURCE (app.routes.events) — les helpers
d'émission l'importent en différé — et sur la référence importée au chargement
par app.routes.auth (sites d'émission directs).
"""
import pytest

from tests.conftest import get_auth_header

TELEMETRY_TYPES = {"audit_updated", "active_users_changed", "stats_updated"}

# users_updated : type supprimé (design §5 « SUPPRIMER », front purgé par le
# groupe F — zéro handler) : plus aucune émission, ni broadcast ni ciblé.
REMOVED_TYPES = {"users_updated"}

# Contrat complet du chantier : aucun type supprimé émis nulle part.
FORBIDDEN = TELEMETRY_TYPES | REMOVED_TYPES


def make_spy(monkeypatch):
    """Capture toute émission notify_event OU broadcast_event, où que le
    module l'importe (filet anti-broadcast : un push direct en broadcast ne
    doit pas échapper aux tests de non-émission)."""
    emissions = []

    async def _spy_broadcast(event_type, data=None):
        emissions.append((event_type, data))

    def _spy(event_type, data=None):
        emissions.append((event_type, data))

    monkeypatch.setattr("app.routes.events.notify_event", _spy)
    monkeypatch.setattr("app.routes.events.broadcast_event", _spy_broadcast)
    # auth.py importait notify_event au chargement du module : patcher aussi sa
    # référence locale tant qu'elle existe (raising=False : après suppression
    # des sites directs, auth n'importe plus le symbole).
    monkeypatch.setattr("app.routes.auth.notify_event", _spy, raising=False)
    return emissions


def assert_no_telemetry(emissions):
    leaked = [(t, d) for t, d in emissions if t in FORBIDDEN]
    assert leaked == [], f"Événements de télémétrie émis : {leaked}"


async def _login(client, username="testuser", password="testpass123"):
    return await client.post(
        "/api/auth/token",
        data={"grant_type": "password", "username": username, "password": password},
    )


@pytest.mark.asyncio
async def test_login_n_emet_pas_de_telemetrie(client, test_user, monkeypatch):
    emissions = make_spy(monkeypatch)
    r = await _login(client)
    assert r.status_code == 200
    assert_no_telemetry(emissions)


@pytest.mark.asyncio
async def test_change_password_n_emet_pas_de_telemetrie(client, user_token, monkeypatch):
    emissions = make_spy(monkeypatch)
    r = await client.put(
        "/api/auth/change-password",
        json={"current_password": "testpass123", "new_password": "newpass456"},
        headers=get_auth_header(user_token),
    )
    assert r.status_code == 200
    assert_no_telemetry(emissions)


@pytest.mark.asyncio
async def test_recover_reset_n_emet_pas_de_telemetrie(client, test_user, admin_token, monkeypatch):
    emissions = make_spy(monkeypatch)
    gen = await client.post(
        f"/api/users/{test_user.id}/password-reset-code",
        headers=get_auth_header(admin_token),
    )
    assert gen.status_code == 200
    verify = await client.post(
        "/api/auth/recover/verify",
        json={"username": "testuser", "reset_code": gen.json()["code"]},
    )
    assert verify.status_code == 200
    r = await client.post(
        "/api/auth/recover/reset",
        json={
            "username": "testuser",
            "reset_token": verify.json()["reset_token"],
            "new_password": "newpass456",
        },
    )
    assert r.status_code == 200
    assert_no_telemetry(emissions)


@pytest.mark.asyncio
async def test_logout_n_emet_pas_de_telemetrie(client, user_token, monkeypatch):
    login = await _login(client)
    assert login.status_code == 200
    emissions = make_spy(monkeypatch)
    r = await client.post("/api/auth/logout", headers=get_auth_header(user_token))
    assert r.status_code == 200
    assert_no_telemetry(emissions)


@pytest.mark.asyncio
async def test_touch_app_presence_n_emet_pas_active_users_changed(
    async_session, test_user, monkeypatch
):
    """Ouverture de segment de présence : le tracking DB reste intact, mais
    aucun push SSE active_users_changed ne part (design §5)."""
    from app.models import UserSession, utcnow
    from app.usage_tracking import touch_app_presence

    emissions = make_spy(monkeypatch)
    session = UserSession(user_id=test_user.id, login_at=utcnow(), last_activity_at=utcnow())
    async_session.add(session)
    await async_session.commit()
    await async_session.refresh(session)

    assert await touch_app_presence(async_session, session, "test-app") is True
    assert_no_telemetry(emissions)


# ===========================================================================
# Task 9 : événements snapshot_* supprimés (zéro consommateur front —
# la progression snapshot reste par polling, design §5)
# ===========================================================================

SNAPSHOT_EVENTS = {"snapshot_created", "snapshot_config_updated", "snapshot_deleted"}


@pytest.mark.asyncio
async def test_routes_snapshots_n_emettent_plus_aucun_evenement(
    client, admin_token, async_session, monkeypatch
):
    """Les trois routes snapshot (création, config, suppression) n'émettent
    plus AUCUN événement SSE. Le spy branche notify_event ET broadcast_event
    à la source (app.routes.events — le helper _broadcast importait
    broadcast_event en différé)."""
    import app.routes.events as events_mod
    from app.models import AppSetting

    emissions = []

    async def fake_broadcast(event_type, data=None):
        emissions.append((event_type, data))

    def fake_notify(event_type, data=None):
        emissions.append((event_type, data))

    monkeypatch.setattr(events_mod, "broadcast_event", fake_broadcast)
    monkeypatch.setattr(events_mod, "notify_event", fake_notify)

    # La tâche de fond de création appelle create_snapshot : neutralisé (le
    # test concerne les push SSE, pas le moteur de snapshot).
    async def fake_create_snapshot(db, **kwargs):
        return None

    monkeypatch.setattr("app.snapshot_engine.create_snapshot", fake_create_snapshot)

    # Config snapshot minimale (pattern test_snapshots.py).
    for key, value in {
        "snapshot_cron": "",
        "snapshot_retention_max": "3",
        "snapshot_retention_min_age_hours": "0",
        "s3_endpoint": "",
        "s3_bucket": "test-bucket",
        "s3_region": "eu-west-1",
        "s3_access_key": "",
        "s3_secret_key": "",
        "s3_prefix": "test/",
    }.items():
        async_session.add(AppSetting(key=key, value=value))
    await async_session.commit()

    headers = get_auth_header(admin_token)

    # 1) Création (site snapshot_created)
    r_create = await client.post("/api/admin/snapshots/", headers=headers)
    assert r_create.status_code == 202, r_create.text

    # 2) Mise à jour de config (site snapshot_config_updated)
    r_config = await client.put(
        "/api/admin/snapshots/config",
        headers=headers,
        json={"snapshot_retention_max": 5},
    )
    assert r_config.status_code == 200, r_config.text

    # 3) Suppression du snapshot créé (site snapshot_deleted)
    sid = r_create.json()["snapshot_id"]
    r_delete = await client.delete(f"/api/admin/snapshots/{sid}", headers=headers)
    assert r_delete.status_code == 200, r_delete.text

    leaked = [(t, d) for t, d in emissions if t in SNAPSHOT_EVENTS]
    assert leaked == [], f"Événements snapshot_* encore émis : {leaked}"


# ===========================================================================
# Task 11 : événement profiles_updated supprimé (aucun handler front —
# design §5). Les user_permissions_changed ciblés (groupe C) ne sont PAS
# concernés et restent en place dans profiles.py.
# ===========================================================================

@pytest.mark.asyncio
async def test_crud_profil_n_emet_plus_profiles_updated(
    client, admin_token, monkeypatch
):
    """Cycle complet CRUD profil (création, mise à jour, suppression) :
    aucun push SSE profiles_updated ne part (spy sur la référence locale de
    app.routes.profiles + le filet app.routes.events)."""
    import app.routes.events as events_mod
    import app.routes.profiles as profiles_mod

    emissions = []

    def fake_notify(event_type, data=None):
        emissions.append((event_type, data))

    async def fake_broadcast(event_type, data=None):
        emissions.append((event_type, data))

    # profiles.py importait notify_event au chargement : patcher sa référence
    # locale tant qu'elle existe (raising=False : après suppression des sites,
    # profiles n'importe plus le symbole) + la source.
    monkeypatch.setattr(profiles_mod, "notify_event", fake_notify, raising=False)
    monkeypatch.setattr(events_mod, "broadcast_event", fake_broadcast)
    monkeypatch.setattr(events_mod, "notify_event", fake_notify)

    headers = get_auth_header(admin_token)

    # Création (site profiles_updated action=created)
    r_create = await client.post(
        "/api/profiles/",
        headers=headers,
        json={"name": "Profil SSE T11", "description": "Cycle CRUD"},
    )
    assert r_create.status_code == 201, r_create.text
    profile_id = r_create.json()["id"]

    # Mise à jour (site profiles_updated action=updated)
    r_update = await client.put(
        f"/api/profiles/{profile_id}",
        headers=headers,
        json={"description": "Mise a jour"},
    )
    assert r_update.status_code == 200, r_update.text

    # Suppression (site profiles_updated action=deleted)
    r_delete = await client.delete(f"/api/profiles/{profile_id}", headers=headers)
    assert r_delete.status_code == 204, r_delete.text

    leaked = [(t, d) for t, d in emissions if t == "profiles_updated"]
    assert leaked == [], f"profiles_updated encore émis : {leaked}"


# ===========================================================================
# Filet anti-broadcast (ledger, revue groupe B) : le spy doit aussi brancher
# broadcast_event à la source — un futur broadcast_event("audit_updated", …)
# direct ne doit pas échapper aux tests de non-émission.
# ===========================================================================

@pytest.mark.asyncio
async def test_filet_capture_les_broadcast_event_directs(monkeypatch):
    """Meta-test du filet : un broadcast_event("audit_updated") direct doit
    atterrir dans le spy et être signalé par assert_no_telemetry."""
    import app.routes.events as events_mod

    emissions = make_spy(monkeypatch)
    await events_mod.broadcast_event("audit_updated", {"app_slug": "x"})

    with pytest.raises(AssertionError, match="audit_updated"):
        assert_no_telemetry(emissions)


# ===========================================================================
# Task A (groupe C, extension G) : users_updated supprimé à la source.
# Les 11 sites d'émission (users.py ×10, account_requests.py ×1) disparaissent ;
# la vue users se rafraîchit au chargement / bouton refresh (anti-goal zéro
# polling). Le compteur users_updated de schemas.py est un champ distinct,
# hors périmètre.
# ===========================================================================

@pytest.mark.asyncio
async def test_crud_user_n_emet_plus_users_updated(client, admin_token, monkeypatch):
    """Cycle admin utilisateur (création, mise à jour, suppression) : aucun
    push SSE users_updated ne part — ni broadcast, ni import orphelin qui
    réintroduirait le type."""
    import app.routes.users as users_mod
    import app.routes.events as events_mod

    emissions = []

    def fake_notify(event_type, data=None):
        emissions.append((event_type, data))

    async def fake_broadcast(event_type, data=None):
        emissions.append((event_type, data))

    # users.py référence locale tant qu'elle existe (raising=False : après
    # suppression des sites, le module n'importe plus le symbole) + la source.
    monkeypatch.setattr(users_mod, "notify_event", fake_notify, raising=False)
    monkeypatch.setattr(events_mod, "notify_event", fake_notify)
    monkeypatch.setattr(events_mod, "broadcast_event", fake_broadcast)

    headers = get_auth_header(admin_token)

    r_create = await client.post(
        "/api/users/",
        headers=headers,
        json={
            "username": "sseuser",
            "email": "sseuser@example.com",
            "password": "passw0rd123",
        },
    )
    assert r_create.status_code == 201, r_create.text
    user_id = r_create.json()["id"]

    r_update = await client.patch(
        f"/api/users/{user_id}",
        headers=headers,
        json={"prenom": "SSE"},
    )
    assert r_update.status_code == 200, r_update.text

    r_delete = await client.delete(f"/api/users/{user_id}", headers=headers)
    assert r_delete.status_code == 204, r_delete.text

    leaked = [(t, d) for t, d in emissions if t == "users_updated"]
    assert leaked == [], f"users_updated encore émis : {leaked}"
