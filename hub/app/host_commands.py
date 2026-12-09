# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Commandes et fichiers du parc côté hôte — helpers partagés (livraison 3, tâche 9).

Corps déplacés tels quels depuis ``deploy_service.py`` (l'ancien moteur de
déploiement automatique, retiré par la même tâche : les apps passent
désormais par le moteur de mise à jour de l'hôte) — seuls les noms perdent
leur soulignement. Consommateurs : ``workshop_service`` (atelier),
``repo_access`` (préflight git), ``routes/network`` (diagnostic réseau).
Chaque importateur garde ses noms locaux (alias à l'import) : diff minimal
et points de monkeypatch des tests stables.
"""
import asyncio
import base64
import os
import re
import time
from pathlib import Path

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings

# Variantes de clés .env rencontrées dans le parc (parité hubctl _write_app_env).
ENV_VARIANTS: dict[str, list[str]] = {
    "APP_SLUG": ["APP_SLUG"],
    "API_PORT": ["API_PORT", "APP_PORT", "APP_PORT_API"],
    "FRONTEND_PORT": ["FRONTEND_PORT"],
    "FRONTEND_HTTPS_PORT": ["FRONTEND_HTTPS_PORT"],
    "HUB_HOST": ["HUB_HOST", "HUB_URL", "HUB_BASE_URL"],
    "APP_HOST": ["APP_HOST", "SERVER_IP", "HOST_IP"],
    "POSTGRES_PASSWORD": ["POSTGRES_PASSWORD"],
    "SECRETS_ENCRYPTION_KEY": ["SECRETS_ENCRYPTION_KEY"],
    # Le port API du HUB est servi en HTTP dans ce parc (HTTPS termine au
    # frontend 443) — les apps ne doivent jamais joindre l'API en https.
    "HUB_HTTPS_ENABLED": ["HUB_HTTPS_ENABLED"],
}

# Clés décisionnelles toujours présentes dans le .env final (« le HUB décide,
# l'app suit »). FRONTEND_HTTPS_PORT n'y figure pas : remplacée seulement si
# présente (le Makefile sync-env la pose sinon).
# - APP_SUBNET : parité hubctl _write_app_env — écrit dès le déploiement,
#   sinon `make build` échoue sur ${APP_SUBNET:?} avant le sync-env de l'app.
# - SECRETS_ENCRYPTION_KEY : générée uniquement à la création du .env ; si le
#   .env.example omet la clé, elle doit quand même être persistée.
ENSURE_KEYS = [
    "APP_SLUG", "API_PORT", "FRONTEND_PORT", "APP_SUBNET",
    "HUB_HOST", "APP_HOST", "HUB_HTTPS_ENABLED", "SECRETS_ENCRYPTION_KEY",
]

# Budget du health check par défaut (secondes) — celui de l'ancien pipeline
# de déploiement, conservé comme défaut de wait_healthy (l'atelier passe
# toujours son propre timeout).
TIMEOUT_HEALTH = 120


def build_env_values(slug: str, api_port: int, frontend_port: int, hub_host: str) -> dict[str, str]:
    """Valeurs décisionnelles canoniques injectées à chaque déploiement."""
    return {
        "APP_SLUG": slug,
        "API_PORT": str(api_port),
        "FRONTEND_PORT": str(frontend_port),
        "FRONTEND_HTTPS_PORT": str(frontend_port + 1),
        "HUB_HOST": hub_host,
        "APP_HOST": "",  # app colocalisée avec le HUB
        "HUB_HTTPS_ENABLED": "false",  # l'API du HUB est HTTP (HTTPS au frontend)
    }


def apply_env_values(env_path: Path, values: dict[str, str], ensure: list[str] | None = None) -> None:
    """Remplace dans le .env les variantes de chaque clé canonique.

    - Remplace TOUTES les occurrences des variantes (plusieurs fichiers du parc
      déclarent APP_PORT et APP_PORT_API ensemble).
    - Les clés de `ensure` (défaut ENSURE_KEYS) sont ajoutées en fin de fichier
      si aucune variante n'existe.
    - Si POSTGRES_PASSWORD ∈ values et qu'une ligne DATABASE_URL existe, le mot
      de passe dans l'URL est reconstruit.
    """
    ensure = ENSURE_KEYS if ensure is None else ensure
    lines = env_path.read_text().splitlines()

    for canonical, value in values.items():
        keys = ENV_VARIANTS.get(canonical, [canonical])
        pattern = re.compile(rf"^({'|'.join(re.escape(k) for k in keys)})\s*=.*$")
        found = False
        for i, line in enumerate(lines):
            m = pattern.match(line)
            if m:
                lines[i] = f"{m.group(1)}={value}"
                found = True
        if not found and canonical in ensure:
            lines.append(f"{canonical}={value}")

    text = "\n".join(lines) + "\n"

    if "POSTGRES_PASSWORD" in values:
        pwd = values["POSTGRES_PASSWORD"]
        text = re.sub(r"(://[^:/@\s]+:)[^@\s]*(@)", rf"\g<1>{pwd}\g<2>", text)

    env_path.write_text(text)


class DeployTimeout(Exception):
    pass


def get_apps_dir() -> Path:
    return Path(get_settings().apps_host_path)


def git_auth_args(token: str | None) -> list[str]:
    """Args git d'auth PAT — le token ne transite qu'en mémoire processus
    (extraheader), jamais en ligne de commande, jamais écrit sur disque."""
    if not token:
        return []
    basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    return ["-c", f"http.extraheader=Authorization: Basic {basic}"]


async def get_github_token(db: AsyncSession) -> str | None:
    from app.models import AppSetting
    settings = get_settings()
    if settings.github_token:
        return settings.github_token
    result = await db.execute(
        select(AppSetting.value).where(AppSetting.key == "github_token")
    )
    return result.scalar_one_or_none()


async def run_cmd(cmd: list[str], cwd: Path, timeout: int,
                  env_extra: dict[str, str] | None = None,
                  env_base: dict[str, str] | None = None) -> str:
    """Exécute cmd. env_extra surcharge l'env hérité ; env_base REMPLACE cet
    env hérité (défaut : os.environ) — utilisé pour ne pas fuiter l'env du
    conteneur hub dans les apps (cf. workshop_service._COMPOSE_ENV_ALLOWLIST)."""
    base = os.environ if env_base is None else env_base
    env = {**base, **(env_extra or {})}
    proc = await asyncio.create_subprocess_exec(
        *cmd, cwd=str(cwd), env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.communicate()
        raise DeployTimeout(f"Timeout ({timeout}s) sur : {cmd[0]}")
    output = out.decode(errors="replace")
    if proc.returncode != 0:
        raise RuntimeError(
            f"Échec ({proc.returncode}) de '{cmd[0]}':\n{output[-4000:]}"
        )
    return output


async def wait_healthy(api_port: int, timeout: int = TIMEOUT_HEALTH) -> bool:
    host = get_settings().get_hub_host()
    url = f"http://{host}:{api_port}/api/health"
    deadline = time.monotonic() + timeout
    async with httpx.AsyncClient(timeout=5) as client:
        while time.monotonic() < deadline:
            try:
                r = await client.get(url)
                if r.status_code == 200:
                    return True
            except httpx.HTTPError:
                pass
            await asyncio.sleep(3)
    return False
