# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Routage par noms — cert dédié signé CA pour chaque service routé HORS zone.

Un RoutedService peut porter un FQDN libre hors zone hub (ex. domaine public
externe) : le wildcard *.<zone> ne couvre pas ce nom et les clients verraient
un mismatch TLS. Chaque entrée hors zone reçoit donc son propre cert
(CN=SAN=fqdn exact, aucune fuite des domaines hub), signé par la CA interne,
émis au publish() de façon idempotente via pki.ensure_server_cert dans
certs/server/<fqdn-aux-points-tirets>/ (ex. services.exemple.org → services-exemple-org)
— visible côté nginx via le montage ./certs → /etc/nginx/ssl. Le vhost SNI
correspondant pointe ce dossier ; les entrées in zone restent au wildcard, à
l'octet près (cf. test_routing_render, référence golden inchangée).

render_vhosts reste PUR : aucune émission dans les rendus ; une entrée hors
zone au fqdn invalide ne produit NI vhost NI émission (même discipline que le
refus de proxy_pass), et publish() n'émet rien pour les entrées in zone.
"""

import logging
import shutil
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives.asymmetric import padding

import app.routing_service as rs
import pki
from app.config import get_settings
from app.models import AppSetting, Application, RoutedService
from app.routing_service import render_vhosts

ZONE = "hub.example.lan"
HUB_HOST = "192.0.2.10"
WILDCARD_DIR = "/etc/nginx/ssl/server/hub-dns-wildcard"
# Domaine public externe, hors zone hub — l'exemple canonique du design.
FQDN_HORS_ZONE = "services.exemple.org"
NAME_HORS_ZONE = "services-exemple-org"


# ---------------------------------------------------------------- dérivation


def test_cert_name_for_fqdn_replaces_dots_with_dashes():
    assert pki.cert_name_for_fqdn(FQDN_HORS_ZONE) == NAME_HORS_ZONE


def test_cert_name_for_fqdn_normalizes_case_blanks_and_trailing_dot():
    assert pki.cert_name_for_fqdn("  Services.Exemple.Org.  ") == NAME_HORS_ZONE


def test_cert_name_for_fqdn_accepts_single_label_and_many_labels():
    assert pki.cert_name_for_fqdn("intranet") == "intranet"
    assert pki.cert_name_for_fqdn("svc.interne.example.lan") == "svc-interne-example-lan"


@pytest.mark.parametrize("fqdn", [
    pytest.param("", id="vide"),
    pytest.param("   ", id="blancs"),
    pytest.param(None, id="absent"),
    pytest.param("foo_bar.example.org", id="underscore"),
    pytest.param("-bad.example.org", id="tiret-initial-de-label"),
    pytest.param("bad-.example.org", id="tiret-final-de-label"),
    pytest.param("proxé.example.org", id="non-ascii"),
    pytest.param("proxy test.lan", id="espace"),
    pytest.param("proxy\n.example.org", id="retour-ligne"),
    pytest.param("[2001:db8::1]", id="ipv6-entre-crochets"),
    pytest.param("2001:db8::1", id="ipv6-nu"),
    pytest.param("a" * 64 + ".example.org", id="label-trop-long"),
    pytest.param(("x" * 20 + ".") * 4 + "example.org", id="nom-de-dossier-derive-trop-long"),
])
def test_cert_name_for_fqdn_refuses(fqdn):
    """Jamais d'émission pour un nom douteux : ValueError avant toute écriture."""
    with pytest.raises(ValueError):
        pki.cert_name_for_fqdn(fqdn)


# ------------------------------------------------------- chemin nginx dédié


def test_dedicated_cert_dir_is_derived_from_fqdn():
    assert rs._dedicated_cert_dir(FQDN_HORS_ZONE) == (
        "/etc/nginx/ssl/server/services-exemple-org"
    )


def test_dedicated_cert_dir_refuses_invalid_fqdn():
    with pytest.raises(ValueError):
        rs._dedicated_cert_dir("foo_bar.example.org")


# --------------------------------------------------------- rendus (purs)


def _entry(kind="service", dns_name=FQDN_HORS_ZONE, in_zone=False, fqdn=None,
           proxy_pass="https://host.docker.internal:4443") -> dict:
    return {
        "kind": kind, "ref": "Ref " + dns_name, "dns_name": dns_name,
        "fqdn": fqdn or dns_name, "in_zone": in_zone, "ip": HUB_HOST,
        "proxy_pass": proxy_pass, "is_workshop": False,
        "is_active": True, "enabled": True,
    }


def test_render_vhosts_out_of_zone_service_points_to_dedicated_cert():
    vhosts = render_vhosts([_entry()], ZONE, WILDCARD_DIR)
    vh = vhosts[f"{FQDN_HORS_ZONE}.conf"]
    assert "server_name services.exemple.org;" in vh
    assert "ssl_certificate     /etc/nginx/ssl/server/services-exemple-org/server.crt;" in vh
    assert "ssl_certificate_key /etc/nginx/ssl/server/services-exemple-org/server.key;" in vh
    assert WILDCARD_DIR not in vh  # le wildcard ne couvre pas ce nom : jamais


def test_render_vhosts_in_zone_entries_keep_wildcard():
    entries = [
        _entry(kind="app", dns_name="mon-app", fqdn=f"mon-app.{ZONE}", in_zone=True),
        _entry(dns_name=f"compta.{ZONE}", fqdn=f"compta.{ZONE}", in_zone=True),
    ]
    vhosts = render_vhosts(entries, ZONE, WILDCARD_DIR)
    assert set(vhosts) == {"mon-app.conf", f"compta.{ZONE}.conf"}
    for vh in vhosts.values():
        assert f"ssl_certificate     {WILDCARD_DIR}/server.crt;" in vh
        assert f"ssl_certificate_key {WILDCARD_DIR}/server.key;" in vh


def test_render_vhosts_mixed_entries_each_use_their_own_cert():
    entries = [
        _entry(kind="app", dns_name="mon-app", fqdn=f"mon-app.{ZONE}", in_zone=True),
        _entry(),  # service hors zone
    ]
    vhosts = render_vhosts(entries, ZONE, WILDCARD_DIR)
    assert WILDCARD_DIR in vhosts["mon-app.conf"]
    assert WILDCARD_DIR not in vhosts[f"{FQDN_HORS_ZONE}.conf"]


def test_render_vhosts_skips_out_of_zone_entry_with_invalid_fqdn(caplog):
    """Fqdn hors zone invalide : ni vhost ni cert — même discipline que le
    refus de proxy_pass (un refus ne produit JAMAIS de vhost)."""
    entries = [
        _entry(kind="app", dns_name="mon-app", fqdn=f"mon-app.{ZONE}", in_zone=True),
        _entry(dns_name="foo_bar.example.org"),
    ]
    with caplog.at_level(logging.WARNING, logger="app.routing_service"):
        vhosts = render_vhosts(entries, ZONE, WILDCARD_DIR)

    assert set(vhosts) == {"mon-app.conf"}
    assert all("foo_bar" not in vh for vh in vhosts.values())
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "Ref foo_bar.example.org" in warnings[0]  # le ref est cité (valeur sûre)
    assert "\n" not in warnings[0]  # une seule ligne ; le fqdn part en repr() tronqué


# ------------------------------------------------------------ publication


@pytest.fixture
def dirs(tmp_path, settings):
    """cf. test_routing_publish : publication + certs redirigés vers tmp_path
    (CA fraîche, RSA 2048), resync du singleton pki, restauration finale."""
    s = get_settings()
    saved = (s.routing_dns_dir, s.routing_gateway_dir, s.certs_dir, s.pki_key_size)
    s.routing_dns_dir = str(tmp_path / "dns")
    s.routing_gateway_dir = str(tmp_path / "gateway")
    s.certs_dir = str(tmp_path / "certs")
    s.pki_key_size = 2048
    pki.settings = s
    pki.init_ca(force=True)
    yield s
    s.routing_dns_dir, s.routing_gateway_dir, s.certs_dir, s.pki_key_size = saved
    pki.settings = s


@pytest.fixture
def fake_docker(monkeypatch):
    """Client Docker enregistrant les reloads (cf. test_routing_publish)."""
    calls: list[tuple[str, str]] = []

    class FakeContainers:
        def get(self, name):
            container = type("C", (), {})()

            def exec_run(cmd, **kw):
                calls.append((name, cmd))
                return 0, b""

            container.exec_run = exec_run
            return container

    class FakeClient:
        containers = FakeContainers()

    monkeypatch.setattr(rs, "_get_docker_client", lambda: FakeClient())
    return calls


async def _seed(session):
    """Une app (toujours in zone), un service in zone, un service hors zone."""
    session.add(AppSetting(key="hub_dns_zone", value=ZONE))
    session.add(Application(
        name="Mon App", slug="mon-app", api_url=f"http://{HUB_HOST}:9001",
        frontend_url=f"http://{HUB_HOST}:4201", dns_name="mon-app"))
    session.add_all([
        RoutedService(name="Externe", dns_name=FQDN_HORS_ZONE,
                      target_url="https://host.docker.internal:4443"),
        RoutedService(name="Interne", dns_name=f"compta.{ZONE}",
                      target_url=f"http://{HUB_HOST}:8080"),
    ])
    await session.commit()


@pytest.mark.asyncio
async def test_publish_emits_dedicated_cert_only_for_out_of_zone_entries(
        async_session, dirs, fake_docker, monkeypatch):
    """ensure_server_cert : exactement les entrées hors zone — jamais l'app ni
    le service in zone (couverts par le wildcard, aucune émission dédiée)."""
    await _seed(async_session)
    emitted: list[str] = []

    def fake_ensure(fqdn, *a, **k):  # contrat réel : fonction synchrone (to_thread)
        emitted.append(fqdn)
        return {"cn": fqdn}

    monkeypatch.setattr(pki, "ensure_server_cert", fake_ensure)
    await rs.publish()

    assert emitted == [FQDN_HORS_ZONE]


@pytest.mark.asyncio
async def test_publish_writes_dedicated_cert_and_vhost_references_it(
        async_session, dirs, fake_docker):
    """Bout en bout : cert dédié réel (CN=SAN exact, signé CA) + vhost SNI qui
    pointe son dossier ; l'app in zone reste au wildcard."""
    await _seed(async_session)
    await rs.publish()

    crt = Path(dirs.certs_dir, "server", NAME_HORS_ZONE, "server.crt")
    key = Path(dirs.certs_dir, "server", NAME_HORS_ZONE, "server.key")
    assert crt.exists() and key.exists()
    cert = x509.load_pem_x509_certificate(crt.read_bytes())
    cn = cert.subject.get_attributes_for_oid(x509.NameOID.COMMON_NAME)[0].value
    assert cn == FQDN_HORS_ZONE
    san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    # SAN exactement le fqdn : aucune fuite des domaines hub ni de l'IP
    assert san.get_values_for_type(x509.DNSName) == [FQDN_HORS_ZONE]
    ca = x509.load_pem_x509_certificate(Path(dirs.certs_dir, "ca", "ca.crt").read_bytes())
    ca.public_key().verify(cert.signature, cert.tbs_certificate_bytes,
                           padding.PKCS1v15(), cert.signature_hash_algorithm)

    vhost = Path(dirs.routing_gateway_dir, f"{FQDN_HORS_ZONE}.conf").read_text()
    assert f"ssl_certificate     /etc/nginx/ssl/server/{NAME_HORS_ZONE}/server.crt;" in vhost
    app_vhost = Path(dirs.routing_gateway_dir, "mon-app.conf").read_text()
    assert f"{WILDCARD_DIR}/server.crt" in app_vhost


@pytest.mark.asyncio
async def test_publish_dedicated_cert_failure_rolls_back_and_persists_error(
        async_session, dirs, fake_docker, monkeypatch):
    """L'émission dedicated passe par le try/except existant : rollback +
    routing_last_error + RoutingPublishError (review I7)."""
    await _seed(async_session)

    def _boom(fqdn, *a, **k):
        raise FileNotFoundError("CA absente simulée")

    monkeypatch.setattr(pki, "ensure_server_cert", _boom)
    with pytest.raises(rs.RoutingPublishError):
        await rs.publish()

    err = await async_session.get(AppSetting, "routing_last_error")
    assert err is not None and "CA absente" in (err.value or "")
    assert not Path(dirs.routing_gateway_dir, f"{FQDN_HORS_ZONE}.conf").exists()


@pytest.mark.asyncio
async def test_publish_skips_out_of_zone_entry_with_invalid_fqdn(
        async_session, dirs, fake_docker, monkeypatch):
    """Fqdn invalide en base (ligne directe/legacy) : ni émission ni vhost,
    la publication des AUTRES entrées continue."""
    await _seed(async_session)
    async_session.add(RoutedService(name="Pourri", dns_name="foo_bar.example.org",
                                    target_url="http://192.0.2.99:80"))
    await async_session.commit()
    emitted: list[str] = []

    def fake_ensure(fqdn, *a, **k):  # contrat réel : fonction synchrone (to_thread)
        emitted.append(fqdn)
        return {"cn": fqdn}

    monkeypatch.setattr(pki, "ensure_server_cert", fake_ensure)
    await rs.publish()  # ne lève pas

    assert emitted == [FQDN_HORS_ZONE]  # le fqdn invalide n'a déclenché aucune émission
    vhosts = {f.name for f in Path(dirs.routing_gateway_dir).iterdir()}
    assert f"{FQDN_HORS_ZONE}.conf" in vhosts
    assert not any("foo_bar" in name for name in vhosts)


@pytest.mark.asyncio
async def test_publish_empty_zone_emits_no_dedicated_cert(
        async_session, dirs, fake_docker, monkeypatch):
    """Zone vide : pas de vhosts du tout (inchangé) → aucune émission, ni
    wildcard ni dédiée."""
    async_session.add(AppSetting(key="hub_dns_zone", value=""))
    async_session.add(RoutedService(name="Externe", dns_name=FQDN_HORS_ZONE,
                                    target_url="https://host.docker.internal:4443"))
    await async_session.commit()
    wildcard_calls: list[str] = []
    emitted: list[str] = []
    monkeypatch.setattr(pki, "ensure_wildcard_cert",
                        lambda zone: wildcard_calls.append(zone))
    monkeypatch.setattr(pki, "ensure_server_cert",
                        lambda fqdn, *a, **k: emitted.append(fqdn))

    await rs.publish()

    assert wildcard_calls == []
    assert emitted == []
    assert list(Path(dirs.routing_gateway_dir).glob("*")) == []


# ------------------------------------------------- ensure_server_cert (PKI)


@pytest.fixture
def certs_tmp(tmp_path):
    """cf. test_pki_wildcard : certs dans tmp_path (CA fraîche, RSA 2048)."""
    s = get_settings()
    saved = (s.certs_dir, s.pki_key_size)
    s.certs_dir = str(tmp_path / "certs")
    s.pki_key_size = 2048
    pki.settings = s
    pki.init_ca(force=True)
    yield Path(s.certs_dir)
    s.certs_dir, s.pki_key_size = saved
    pki.settings = s


def test_ensure_server_cert_creates_dedicated_signed_cert(certs_tmp):
    info = pki.ensure_server_cert(FQDN_HORS_ZONE)

    crt = certs_tmp / "server" / NAME_HORS_ZONE / "server.crt"
    key = certs_tmp / "server" / NAME_HORS_ZONE / "server.key"
    assert crt.exists() and key.exists()
    # Clé privée TLS lisible par le groupe nginx (même règle que les autres certs)
    assert oct(key.stat().st_mode & 0o777) == "0o640"
    cert = x509.load_pem_x509_certificate(crt.read_bytes())
    cn = cert.subject.get_attributes_for_oid(x509.NameOID.COMMON_NAME)[0].value
    assert cn == FQDN_HORS_ZONE
    san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    assert san.get_values_for_type(x509.DNSName) == [FQDN_HORS_ZONE]
    ca = x509.load_pem_x509_certificate((certs_tmp / "ca" / "ca.crt").read_bytes())
    ca.public_key().verify(cert.signature, cert.tbs_certificate_bytes,
                           padding.PKCS1v15(), cert.signature_hash_algorithm)
    assert info["cn"] == FQDN_HORS_ZONE


def test_ensure_server_cert_is_idempotent(certs_tmp):
    """2e appel sans changement : le cert déjà généré est conservé (pas de
    réémission — même sémantique que les autres certs serveur)."""
    first = pki.ensure_server_cert(FQDN_HORS_ZONE)
    crt = certs_tmp / "server" / NAME_HORS_ZONE / "server.crt"
    serial_first = x509.load_pem_x509_certificate(crt.read_bytes()).serial_number

    second = pki.ensure_server_cert(FQDN_HORS_ZONE)
    serial_second = x509.load_pem_x509_certificate(crt.read_bytes()).serial_number

    assert serial_first == serial_second
    assert second["cn"] == first["cn"]


def test_ensure_server_cert_refuses_invalid_fqdn_without_writing(certs_tmp):
    with pytest.raises(ValueError):
        pki.ensure_server_cert("foo_bar.example.org")
    serveur = certs_tmp / "server"
    assert not serveur.exists() or list(serveur.iterdir()) == []


def test_ensure_server_cert_uses_certs_root_when_given(tmp_path, certs_tmp):
    """certs_root explicite : toute la racine (CA comprise) est remplacée —
    la racine par défaut reste intacte."""
    root = tmp_path / "racine-alternee"
    shutil.copytree(certs_tmp, root)

    info = pki.ensure_server_cert(FQDN_HORS_ZONE, certs_root=root)

    assert (root / "server" / NAME_HORS_ZONE / "server.crt").exists()
    assert not (certs_tmp / "server" / NAME_HORS_ZONE).exists()
    assert info["cn"] == FQDN_HORS_ZONE
