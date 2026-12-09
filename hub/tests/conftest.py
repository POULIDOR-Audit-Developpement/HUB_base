# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""
Configuration pytest et fixtures pour les tests du Hub
"""
import warnings
# Supprimer le DeprecationWarning de passlib/crypt (lib tierce, pas de fix disponible)
warnings.filterwarnings("ignore", message="'crypt' is deprecated", category=DeprecationWarning)

import pytest
import asyncio
from typing import AsyncGenerator, Generator
from datetime import datetime, timedelta
from unittest.mock import patch, MagicMock

from httpx import AsyncClient, ASGITransport
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession, async_sessionmaker

from app.main import app
from app.database import Base, get_db
from app.models import User, Application, UserAppRole, ServiceAccount, RefreshToken
from app.auth import get_password_hash, create_access_token
from app.config import get_settings


@pytest.fixture(autouse=True)
def reset_rate_limiter():
    """Réinitialise les rate limiters entre chaque test"""
    from app.routes.auth import _login_attempts, _recover_attempts, _m2m_attempts
    from app.routes.oidc import _token_failures
    _login_attempts.clear()
    _recover_attempts.clear()
    _m2m_attempts.clear()
    _token_failures.clear()
    yield
    _login_attempts.clear()
    _recover_attempts.clear()
    _m2m_attempts.clear()
    _token_failures.clear()


@pytest.fixture(autouse=True)
def _isolated_jwt_keyring(tmp_path, monkeypatch):
    """Isole le trousseau JWT multi-kid pour CHAQUE test (jamais les vrais secrets/).

    Depuis la signature par trousseau (jwt_keyring), tout test qui émet un JWT
    sans fixture dédiée lirait `secrets/jwt_keys/` — absent sur l'hôte de test
    (le seed au démarrage du conteneur est fail-closed). On seede donc un
    trousseau jetable dans tmp_path à partir d'une COPIE en lecture de la paire
    legacy réelle : les tokens restent signés par la même clé que
    `settings.jwt_public_key` (mis en cache au chargement), kid = hub-jwt-key-1
    tant qu'aucune rotation n'a lieu. Les tests du trousseau lui-même
    (test_jwt_keyring.isolated_keyring) re-patchent par-dessus sans conflit.
    """
    import app.config as cfg
    from app import jwt_keyring

    secrets_dir = tmp_path / "secrets_keyring"
    secrets_dir.mkdir()
    (secrets_dir / "jwt_private_key.pem").write_text(get_settings().jwt_private_key)
    (secrets_dir / "jwt_public_key.pem").write_text(get_settings().jwt_public_key)
    monkeypatch.setattr(cfg, "_SECRETS_DIR", secrets_dir)
    monkeypatch.setattr(jwt_keyring, "_KEYRING_DIR", secrets_dir / "jwt_keys")
    jwt_keyring.reload()
    jwt_keyring.ensure_seeded()
    yield
    jwt_keyring.reload()


@pytest.fixture(autouse=True)
def _hub_host_locality_neutralized(monkeypatch):
    """Comportement par défaut des tests : une IP configurée est toujours servie.

    get_hub_host() ignore désormais une IP configurée absente des interfaces
    locales (Hub déplacé/cloné — cf. test_hub_host_locality.py). La plupart des
    tests existants configurent des IP de documentation (RFC 5737) pour tester
    la MÉCANIQUE (SAN, propagation, VPN, env/DB) : on force _is_local_ip=True
    pour neutraliser le fallback. Les tests de localité surchargent à False.
    """
    monkeypatch.setattr("app.config._is_local_ip", lambda ip: True)


@pytest.fixture(autouse=True)
def _project_network_scan_neutralized(monkeypatch):
    """Par défaut, aucun réseau Docker de projet n'est visible des tests.

    La réconciliation subnet du pipeline de déploiement lit le démon Docker
    local : sans neutralisation, un réseau réel labellisé comme le slug d'un
    test (ex. exemple-app) fausserait les assertions de manière dépendante de
    l'environnement. Les tests de réconciliation surchargent ce patch.
    """
    monkeypatch.setattr(
        "app.port_allocator.docker_scanner.get_project_network_subnets",
        lambda project: set(),
    )


@pytest.fixture(autouse=True)
def _health_checker_docker_neutralized(monkeypatch):
    """Par défaut, les helpers Docker de health_checker ne voient AUCUN conteneur.

    _list_all_containers retourne None (= Docker indisponible : get_container_state
    → None, count_containers_batch → None, find_containers_for_app → []). Sans
    cette neutralisation, tout test qui appelle GET /api/apps/health sans patcher
    count_containers_batch liste le Docker RÉEL de l'hôte (is_available=True sur
    le parc) : appels sync bloquants dans la loop + fuites d'environnement dans
    les assertions (68 conteneurs réels par requête mesurés — 2026-11-22, ce
    biais de charge faisait perdre une course de visibilité async latente à
    test_app_replace en run séquentiel). Les tests qui veulent un état Docker
    précis patchent explicitement get_container_state / find_containers_for_app /
    count_containers_batch (convention existante des fichiers de test health).
    """
    monkeypatch.setattr("app.health_checker._list_all_containers", lambda: None)


@pytest.fixture(autouse=True)
def _ws_containers_neutralized(monkeypatch):
    """Par défaut, _ws_containers_remaining ne voit AUCUN conteneur (False).

    Sans neutralisation, les opérations atelier (remove/ship) liraient le
    démon Docker RÉEL de l'hôte : un conteneur résiduel d'un vrai projet
    fausserait les assertions, et un docker CLI absent (→ True « prudent »)
    ferait échouer tous les remove/ship nominaux. Convention conftest
    (cf. _health_checker_docker_neutralized) : les tests anti-zombie
    surchargent explicitement ce patch (lambda slug: True).
    """
    monkeypatch.setattr("app.workshop_service._ws_containers_remaining",
                        lambda slug: False)


@pytest.fixture(autouse=True)
def _ws_volumes_neutralized(monkeypatch):
    """Par défaut, _ws_remove_leftover_volumes ne voit AUCUN volume ([]).

    Sans neutralisation, les opérations atelier (remove/ship) lanceraient
    `docker volume ls`/`volume rm` RÉELS (subprocess sync dans la loop +
    fuite d'environnement, cf. _ws_containers_neutralized — un volume réel
    préfixé comme un slug de test serait SUPPRIMÉ du démon hôte). Convention
    conftest : les tests de purge surchargent explicitement ce patch (helper
    réel via la réf. capturée _real_ws_remove_leftover_volumes, ou fake
    listant des volumes précis).
    """

    async def _no_leftover_volumes(slug):
        return []

    monkeypatch.setattr("app.workshop_service._ws_remove_leftover_volumes",
                        _no_leftover_volumes)


@pytest.fixture(autouse=True)
def _docker_daemon_unreachable(monkeypatch):
    """Aucun test n'atteint le démon Docker réel : DOCKER_HOST vise un port fermé.

    Incident du 06/12/2026 (serveur de production) : chaque suite complète
    redémarrant `hub-wireguard`, le VPN de PRODUCTION. Huit suites ce jour-là =
    huit redémarrages du conteneur ; idem les 3 et 4 décembre (autres sessions).
    Cause : `tests/test_vpn.py::TestVpnToggle::test_toggle_enable` ne simule que
    `_ensure_wireguard_container_running` ; `_regenerate_and_sync()` appelle alors
    le VRAI démon — `docker.from_env()` dans `routes/vpn.py` :
    `_docker_exec("hub-wireguard", ["wg", "show", "wg0", "listen-port"])`, puis
    `_restart_wireguard_interface()` → `_docker_restart("hub-wireguard")` — par le
    socket Unix de l'hôte comme par le proxy de socket d'une pile de test.

    `tcp://127.0.0.1:1` (port fermé) : refus de connexion immédiat. La variable
    est posée pour CHAQUE test et `docker.from_env()` la lit à chaque appel : tout
    client Docker créé pendant un test vise le port fermé, quel que soit
    l'environnement qui lance la suite. Un test qui a besoin d'un démon le simule
    (convention des fixtures `_health_checker_docker_neutralized` et voisines) ou
    pose son propre `DOCKER_HOST` par-dessus.
    Portée fonction : une fixture de portée module ou session, elle, s'exécute
    AVANT cette parade — aucune n'appelle Docker à ce jour, à ne pas oublier si
    une devait le faire.
    """
    monkeypatch.setenv("DOCKER_HOST", "tcp://127.0.0.1:1")


# Champs Settings mutés par certains tests ; sauvegardés puis restaurés par la
# fixture `settings`.
_SETTINGS_FIELDS_TO_SNAPSHOT = (
    "hub_host",
    "github_token",
    "oidc_issuer",
    "oidc_email_template",
    "oidc_id_token_ttl_minutes",
    "oidc_access_token_ttl_minutes",
    "oidc_backchannel_logout_enabled",
    "oidc_slo_enabled",
    "oidc_slo_iframe_timeout_ms",
    # m2m_autoheal_* : mutés par les tests de la tâche périodique d'auto-réparation M2M
    "m2m_autoheal_min_refusals",
    "m2m_autoheal_liveness_s",
    "m2m_autoheal_alert_after_s",
    "m2m_autoheal_tick_s",
    # Livraison 3 : mutés par les tests d'orchestration de la réparation M2M
    # (interrupteur, redémarrage, délai d'adoption, cadence, espacement) et
    # par test_push_denied_keeps_pending_secret (clé de chiffrement des
    # secrets en attente).
    "m2m_autoheal_enabled",
    "m2m_autoheal_restart",
    "m2m_autoheal_adopt_timeout_s",
    "m2m_autoheal_per_hour",
    "m2m_autoheal_per_day",
    "m2m_autoheal_spacing_s",
    "secrets_encryption_key",
)


@pytest.fixture
def settings():
    """Expose le singleton get_settings() et restaure les champs mutés par les tests.

    Les tests OIDC modifient en place des attributs (oidc_issuer, oidc_email_template,
    etc.) sur le singleton lru_cache. On snapshot ces champs avant le test et on les
    restaure après pour éviter toute fuite d'état entre tests. hub_host y figure
    aussi : muté par les tests VPN/localité, sinon l'IP du .env réel (ou la valeur
    fuie par un test précédent) traverse les frontières de test. github_token :
    muté sans restauration par test_github_catalog (TestRefresh) — sa fuite faisait
    gagner le champ env sur la valeur DB dans test_workshop_service
    (host_commands.get_github_token) ; masquée jusqu'à 3.88.1 par le
    get_settings.cache_clear() de test_vpn, exposée depuis sa suppression.
    """
    s = get_settings()
    snapshot = {field: getattr(s, field) for field in _SETTINGS_FIELDS_TO_SNAPSHOT}
    yield s
    for field, original in snapshot.items():
        setattr(s, field, original)


# Configuration de test
TEST_DATABASE_URL = "sqlite+aiosqlite:///:memory:"


@pytest.fixture(scope="session")
def event_loop() -> Generator:
    """Crée un event loop pour toute la session de test"""
    loop = asyncio.get_event_loop_policy().new_event_loop()
    yield loop
    loop.close()


@pytest.fixture(scope="function")
async def async_engine():
    """Crée un engine de test avec SQLite en mémoire"""
    engine = create_async_engine(
        TEST_DATABASE_URL,
        echo=False,
        future=True
    )
    
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    
    yield engine
    
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
    
    await engine.dispose()


@pytest.fixture(scope="function")
async def async_session(async_engine) -> AsyncGenerator[AsyncSession, None]:
    """Crée une session de test"""
    async_session_maker = async_sessionmaker(
        async_engine,
        class_=AsyncSession,
        expire_on_commit=False
    )
    
    async with async_session_maker() as session:
        yield session


@pytest.fixture(autouse=True)
def _patch_session_maker(async_engine, monkeypatch):
    """Redirige async_session_maker vers la DB de test.
    Les chemins 'background' (SSE, cleanup) ouvrent leur propre session via
    app.database.async_session_maker — sans ce patch ils écriraient dans la
    base réelle du conteneur au lieu de la SQLite de test."""
    from sqlalchemy.ext.asyncio import async_sessionmaker
    import app.database as database
    maker = async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)
    monkeypatch.setattr(database, "async_session_maker", maker)
    yield


@pytest.fixture(autouse=True)
def _stop_session_cleanup_task():
    """Annule la tâche de cleanup des sessions après chaque test.
    En prod, cette tâche vit de `lifespan` à `force_stop_cleanup_task` (main.py).
    En test, la loop est session-scopée : si un test démarre le cleanup via
    /api/events/stream, la tâche immortelle survit au test et bloque le
    finalizer pytest-asyncio (hang sur le drop_all de la fixture async_engine)."""
    yield
    from app.routes.events import force_stop_cleanup_task
    force_stop_cleanup_task()


@pytest.fixture(autouse=True)
def _quiet_update_engine(monkeypatch):
    """Le moteur de mise à jour n'est JAMAIS appelé pour de vrai en test :
    ``update_jobs_mirror.get_engine`` rend un client fictif sans job actif
    (garde-fou atelier ↔ moteur, livraison 3 tâche 11 ; boucle miroir).
    Les tests qui scriptent des jobs surchargent eux-mêmes
    ``app.update_jobs_mirror.get_engine`` (pattern _FakeEngine de
    test_workshop_service)."""
    from app import update_jobs_mirror as _mirror

    class _QuietEngine:
        async def list_jobs(self, *, active=False, compact=True):
            return []

    monkeypatch.setattr(_mirror, "get_engine", lambda: _QuietEngine())


@pytest.fixture(scope="function")
async def client(async_engine, async_session) -> AsyncGenerator[AsyncClient, None]:
    """Client HTTP de test avec base de données en mémoire"""
    
    async def override_get_db():
        yield async_session
    
    app.dependency_overrides[get_db] = override_get_db
    
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac
    
    app.dependency_overrides.clear()


@pytest.fixture
def no_publish(monkeypatch):
    """Neutralise la publication routing (regenerate) — compteur d'appels.

    Patche la source (app.routing_service.regenerate — résolue par les hooks à
    import local : apps.py, host_commands.py, main.py) ET la référence du
    router (app.routes.routing.regenerate). Fixture conftest partagée."""
    calls = {"n": 0}

    async def fake_regenerate():
        calls["n"] += 1

    monkeypatch.setattr("app.routing_service.regenerate", fake_regenerate)
    monkeypatch.setattr("app.routes.routing.regenerate", fake_regenerate)
    return calls


@pytest.fixture
async def test_user(async_session: AsyncSession) -> User:
    """Crée un utilisateur de test standard"""
    user = User(
        username="testuser",
        email="test@example.com",
        hashed_password=get_password_hash("testpass123"),
        is_active=True,
        is_admin=False
    )
    async_session.add(user)
    await async_session.commit()
    await async_session.refresh(user)
    return user


@pytest.fixture
async def admin_user(async_session: AsyncSession) -> User:
    """Crée un utilisateur admin de test"""
    admin = User(
        username="admin",
        email="admin@example.com",
        hashed_password=get_password_hash("admin123"),
        is_active=True,
        is_admin=True
    )
    async_session.add(admin)
    await async_session.commit()
    await async_session.refresh(admin)
    return admin


@pytest.fixture
async def test_app(async_session: AsyncSession) -> Application:
    """Crée une application de test"""
    application = Application(
        name="Test App",
        slug="test-app",
        description="Application de test",
        icon="bi-gear",
        color="#007bff",
        api_url="http://localhost:8001",
        frontend_url="http://localhost:3001",
        callback_url="http://localhost:3001/callback",
        is_active=True,
        requires_auth=True
    )
    async_session.add(application)
    await async_session.commit()
    await async_session.refresh(application)
    return application


@pytest.fixture
async def other_app(async_session: AsyncSession) -> Application:
    """Seconde application de test pour les scenarios multi-apps."""
    app = Application(
        name="Other App",
        slug="other-app",
        description="Deuxieme application",
        icon="bi-gear",
        color="#6c757d",
        api_url="http://localhost:8002",
        frontend_url="http://localhost:3002",
        callback_url="http://localhost:3002/callback",
        is_active=True,
        requires_auth=True,
    )
    async_session.add(app)
    await async_session.commit()
    await async_session.refresh(app)
    return app


@pytest.fixture
async def user_with_app_access(
    async_session: AsyncSession,
    test_user: User,
    test_app: Application
) -> tuple[User, Application]:
    """Crée un utilisateur avec accès à une application"""
    user_app_role = UserAppRole(
        user_id=test_user.id,
        app_id=test_app.id,
        role="user"
    )
    async_session.add(user_app_role)
    await async_session.commit()
    
    # Rafraîchir les objets
    await async_session.refresh(test_user)
    await async_session.refresh(test_app)
    
    return test_user, test_app


@pytest.fixture
async def admin_with_app(
    async_session: AsyncSession,
    admin_user: User,
    test_app: Application
) -> tuple[User, Application]:
    """Crée un admin avec accès admin à une application"""
    user_app_role = UserAppRole(
        user_id=admin_user.id,
        app_id=test_app.id,
        role="admin"
    )
    async_session.add(user_app_role)
    await async_session.commit()
    
    await async_session.refresh(admin_user)
    return admin_user, test_app


@pytest.fixture
def user_token(test_user: User) -> str:
    """Génère un token pour l'utilisateur de test"""
    token, _, _ = create_access_token(
        username=test_user.username,
        apps={}
    )
    return token


@pytest.fixture
def admin_token(admin_user: User) -> str:
    """Génère un token pour l'admin"""
    token, _, _ = create_access_token(
        username=admin_user.username,
        apps={}
    )
    return token


@pytest.fixture
async def service_account(async_session: AsyncSession, test_app: Application) -> ServiceAccount:
    """Crée un service account de test"""
    from sqlalchemy import select
    from sqlalchemy.orm import selectinload
    from app.models import service_account_app_access
    
    sa = ServiceAccount(
        name="Test Service Account",
        client_id="sa_test123456789",
        client_secret_hash=get_password_hash("secret123"),
        description="Service account de test",
        is_active=True
    )
    async_session.add(sa)
    await async_session.commit()
    await async_session.refresh(sa)
    
    # Associer à l'app de test via insert direct
    await async_session.execute(
        service_account_app_access.insert().values(
            service_account_id=sa.id,
            app_id=test_app.id
        )
    )
    await async_session.commit()

    # Reload avec eager loading pour que sa.applications soit disponible
    result = await async_session.execute(
        select(ServiceAccount).options(selectinload(ServiceAccount.applications)).where(ServiceAccount.id == sa.id)
    )
    sa = result.scalar_one()
    
    return sa


# ===== Helpers =====

def get_auth_header(token: str) -> dict:
    """Retourne le header d'authentification"""
    return {"Authorization": f"Bearer {token}"}


async def create_test_user_with_token(
    session: AsyncSession,
    username: str,
    is_admin: bool = False
) -> tuple[User, str]:
    """Helper pour créer un utilisateur et son token"""
    user = User(
        username=username,
        email=f"{username}@test.com",
        hashed_password=get_password_hash("password123"),
        is_active=True,
        is_admin=is_admin
    )
    session.add(user)
    await session.commit()
    await session.refresh(user)
    
    token, _, _ = create_access_token(
        username=user.username,
        apps={}
    )
    
    return user, token
