# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""
Routes de gestion des Service Accounts (M2M Authentication)
"""
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from sqlalchemy.orm import selectinload
from typing import List, Optional
from pathlib import Path
import re
import logging
import base64

from app.database import get_db
from app.routes.events import notify_event
from app.routes.audit import log_action
from app.m2m_scope import grant_shared_apps_to_sa
from app.models import ServiceAccount, Application, utcnow
from app.sa_owner import is_owner_service_account
from app.schemas import (
    ServiceAccountCreate,
    ServiceAccountUpdate,
    ServiceAccountResponse,
    ServiceAccountCreated
)
from app.auth import get_current_admin, get_password_hash, get_settings

router = APIRouter(prefix="/api/service-accounts", tags=["Service Accounts"])

# Répertoire des secrets pour les service accounts (en écriture)
SECRETS_DIR = Path("/code/secrets/service_accounts")
logger = logging.getLogger(__name__)
settings = get_settings()


# ===== Chiffrement des secrets =====

def get_fernet_cipher():
    """
    Retourne une instance Fernet pour chiffrer/déchiffrer les secrets.
    Retourne None si la clé n'est pas configurée.
    """
    if not settings.secrets_encryption_key:
        return None
    
    try:
        from cryptography.fernet import Fernet
        return Fernet(settings.secrets_encryption_key.encode())
    except Exception as e:
        logger.warning(f"⚠️ Impossible d'initialiser le chiffrement Fernet: {e}")
        return None


def encrypt_secret(secret: str) -> str:
    """
    Chiffre un secret avec Fernet si la clé est configurée.
    Retourne le secret en clair si pas de clé.
    
    Format chiffré: ENC:base64_encrypted_data
    """
    cipher = get_fernet_cipher()
    if not cipher:
        return secret
    
    try:
        encrypted = cipher.encrypt(secret.encode())
        return f"ENC:{encrypted.decode()}"
    except Exception as e:
        logger.warning(f"⚠️ Échec du chiffrement: {e}")
        return secret


def decrypt_secret(encrypted_secret: str) -> str:
    """
    Déchiffre un secret si il est préfixé par 'ENC:'.
    Retourne le secret tel quel si non chiffré.
    """
    if not encrypted_secret.startswith("ENC:"):
        return encrypted_secret
    
    cipher = get_fernet_cipher()
    if not cipher:
        logger.warning("⚠️ Secret chiffré trouvé mais pas de clé de déchiffrement configurée")
        return encrypted_secret
    
    try:
        encrypted_data = encrypted_secret[4:]  # Enlever "ENC:"
        decrypted = cipher.decrypt(encrypted_data.encode())
        return decrypted.decode()
    except Exception as e:
        logger.warning(f"⚠️ Échec du déchiffrement: {e}")
        return encrypted_secret


def delete_service_account_credentials(name: str) -> bool:
    """
    Supprime le fichier .env des credentials d'un service account.
    
    Args:
        name: Nom/slug du service account (utilisé pour construire le nom du fichier)
    
    Returns:
        True si le fichier a été supprimé, False sinon
    """
    try:
        # Même logique de nommage que save_service_account_credentials
        safe_name = re.sub(r'[^a-z0-9_-]', '_', name.lower())
        filename = SECRETS_DIR / f"sa_{safe_name}.env"
        
        if filename.exists():
            filename.unlink()
            logger.info(f"🗑️ Fichier credentials supprimé: {filename}")
            return True
        else:
            logger.debug(f"Fichier credentials non trouvé (déjà supprimé?): {filename}")
            return False
    except Exception as e:
        logger.warning(f"⚠️ Impossible de supprimer le fichier credentials: {e}")
        return False


def _stored_client_id(filename: Path) -> Optional[str]:
    """
    Rend le `CLIENT_ID` porté par un fichier de credentials existant.

    None si le fichier n'existe pas, ne peut pas être lu, ou ne porte aucune
    ligne `CLIENT_ID=` exploitable (valeur absente ou vide) : on ne sait alors
    pas à quel compte il appartient.
    """
    if not filename.exists():
        return None

    try:
        for line in filename.read_text().splitlines():
            line = line.strip()
            if line.startswith("CLIENT_ID="):
                return line.split("=", 1)[1].strip() or None
    except Exception as e:
        logger.warning(f"⚠️ Impossible de lire le CLIENT_ID de {filename}: {e}")

    return None


def save_service_account_credentials(name: str, client_id: str, client_secret: str, app_slugs: list = None) -> Optional[str]:
    """
    Sauvegarde automatiquement les credentials d'un service account dans un fichier .env
    
    Le fichier sera créé dans /code/secrets/sa_<name>.env
    
    SÉCURITÉ: Si SECRETS_ENCRYPTION_KEY est configurée, le client_secret sera chiffré
    avec Fernet et préfixé par 'ENC:'. Sinon, il sera stocké en clair.

    La cible n'est jamais écrasée si elle existe déjà pour un autre compte
    (son `CLIENT_ID` diffère, ou elle n'en porte aucun de lisible) : les
    credentials sont alors écrits dans `sa_cid_<client_id>.env` (identifiant
    filtré comme `name`), chemin renvoyé à la place. Le même compte (rotation)
    écrase normalement son fichier.
    """
    try:
        # Créer le répertoire si nécessaire
        SECRETS_DIR.mkdir(parents=True, exist_ok=True)
        
        # Nettoyer le nom pour le fichier (slug)
        safe_name = re.sub(r'[^a-z0-9_-]', '_', name.lower())
        filename = SECRETS_DIR / f"sa_{safe_name}.env"
        
        # Garde de non-écrasement : un fichier peut porter le nom d'une autre app
        # (app partagée, compte recréé) — on ne l'écrase jamais avec les identifiants
        # d'un autre compte, ni ce qu'on ne peut pas identifier. Le secret ne figure
        # jamais dans les journaux : chemins et client_id seulement.
        if filename.exists():
            stored_client_id = _stored_client_id(filename)
            if stored_client_id != client_id:
                target = filename
                # Même filtre que la cible : un client_id malformé (donnée restaurée)
                # ne doit pas construire un chemin inattendu.
                safe_client_id = re.sub(r'[^a-z0-9_-]', '_', client_id.lower())
                filename = SECRETS_DIR / f"sa_cid_{safe_client_id}.env"
                account = (
                    f"du compte {stored_client_id}" if stored_client_id
                    else "d'un compte non identifiable (CLIENT_ID absent ou illisible)"
                )
                logger.warning(
                    f"⚠️ {target} non écrasé : fichier {account} ; "
                    f"credentials du compte {client_id} → écriture dans {filename}"
                )

        # Chiffrer le client_secret si la clé est configurée
        encrypted_secret = encrypt_secret(client_secret)
        is_encrypted = encrypted_secret.startswith("ENC:")
        
        # Contenu du fichier
        content = f"""# Service Account: {name}
# Généré automatiquement - NE PAS COMMITER CE FICHIER !
# Ajoutez secrets/sa_*.env à votre .gitignore
"""
        if is_encrypted:
            content += "# 🔐 CLIENT_SECRET est chiffré avec Fernet\n"
        else:
            content += "# ⚠️ CLIENT_SECRET est en CLAIR - Configurez SECRETS_ENCRYPTION_KEY pour le chiffrer\n"
        
        content += f"""
CLIENT_ID={client_id}
CLIENT_SECRET={encrypted_secret}
"""
        if app_slugs:
            content += f"# Applications autorisées: {', '.join(app_slugs)}\n"
        
        filename.write_text(content)
        filename.chmod(0o600)
        
        if is_encrypted:
            logger.info(f"✅ Credentials sauvegardés (chiffrés) dans {filename}")
        else:
            logger.warning(f"⚠️ Credentials sauvegardés EN CLAIR dans {filename} (configurez SECRETS_ENCRYPTION_KEY)")
        
        return str(filename)
    except Exception as e:
        logger.warning(f"⚠️ Impossible de sauvegarder les credentials: {e}")
        return None


def read_service_account_credentials(name: str) -> Optional[dict]:
    """
    Lit et déchiffre les credentials d'un service account depuis un fichier .env
    
    Returns:
        dict avec client_id et client_secret (déchiffré) ou None si non trouvé
    """
    try:
        safe_name = re.sub(r'[^a-z0-9_-]', '_', name.lower())
        filename = SECRETS_DIR / f"sa_{safe_name}.env"
        
        if not filename.exists():
            return None
        
        content = filename.read_text()
        credentials = {}
        
        for line in content.splitlines():
            line = line.strip()
            if line.startswith("CLIENT_ID="):
                credentials["client_id"] = line.split("=", 1)[1]
            elif line.startswith("CLIENT_SECRET="):
                encrypted_secret = line.split("=", 1)[1]
                credentials["client_secret"] = decrypt_secret(encrypted_secret)
        
        return credentials if "client_id" in credentials else None
    except Exception as e:
        logger.warning(f"⚠️ Impossible de lire les credentials: {e}")
        return None


@router.get("/", response_model=List[ServiceAccountResponse])
async def list_service_accounts(
    db: AsyncSession = Depends(get_db),
    _admin = Depends(get_current_admin)
):
    """Liste tous les service accounts (admin uniquement)"""
    result = await db.execute(
        select(ServiceAccount)
        .options(selectinload(ServiceAccount.applications))
        .order_by(ServiceAccount.name)
    )
    return result.scalars().all()


@router.get("/status")
async def get_service_accounts_status(
    db: AsyncSession = Depends(get_db),
    _admin = Depends(get_current_admin)
):
    """
    🔍 Vérifie le statut des Service Accounts (admin uniquement).
    
    Pour chaque SA, vérifie :
    - Si le fichier de credentials existe
    - Si les credentials sont valides (test d'authentification)
    """
    from datetime import datetime, timezone
    
    result = await db.execute(
        select(ServiceAccount)
        .options(selectinload(ServiceAccount.applications))
        .order_by(ServiceAccount.name)
    )
    service_accounts = result.scalars().all()
    
    status_results = []
    
    for sa in service_accounts:
        status_data = {
            "id": sa.id,
            "name": sa.name,
            "client_id": sa.client_id,
            "is_active": sa.is_active,
            "applications": [{"id": app.id, "slug": app.slug, "name": app.name} for app in sa.applications],
            "last_used_at": sa.last_used_at.isoformat() if sa.last_used_at else None,
            "credentials_file": None,
            "credentials_status": "unknown",
            "last_check": utcnow().isoformat()
        }
        
        # Vérifier si le fichier credentials existe
        if sa.applications:
            app_slug = sa.applications[0].slug
            safe_name = re.sub(r'[^a-z0-9_-]', '_', app_slug.lower())
            credentials_path = SECRETS_DIR / f"sa_{safe_name}.env"
            
            if credentials_path.exists():
                status_data["credentials_file"] = str(credentials_path)
                status_data["credentials_status"] = "file_exists"
            else:
                status_data["credentials_status"] = "file_missing"
        else:
            status_data["credentials_status"] = "no_app"
        
        status_results.append(status_data)
    
    # Statistiques
    active_count = sum(1 for s in status_results if s["is_active"])
    file_exists_count = sum(1 for s in status_results if s["credentials_status"] == "file_exists")
    
    return {
        "service_accounts": status_results,
        "summary": {
            "total": len(status_results),
            "active": active_count,
            "inactive": len(status_results) - active_count,
            "with_credentials": file_exists_count,
            "missing_credentials": len(status_results) - file_exists_count
        },
        "timestamp": utcnow().isoformat()
    }


@router.get("/{service_account_id}", response_model=ServiceAccountResponse)
async def get_service_account(
    service_account_id: int,
    db: AsyncSession = Depends(get_db),
    _admin = Depends(get_current_admin)
):
    """Récupère un service account par son ID (admin uniquement)"""
    result = await db.execute(
        select(ServiceAccount)
        .options(selectinload(ServiceAccount.applications))
        .where(ServiceAccount.id == service_account_id)
    )
    sa = result.scalar_one_or_none()
    
    if not sa:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Service account non trouvé"
        )
    
    return sa


@router.post("/", response_model=ServiceAccountCreated, status_code=status.HTTP_201_CREATED)
async def create_service_account(
    sa_data: ServiceAccountCreate,
    db: AsyncSession = Depends(get_db),
    _admin = Depends(get_current_admin)
):
    """
    Crée un nouveau service account (admin uniquement).
    
    Les credentials sont automatiquement sauvegardés dans /code/secrets/sa_<name>.env
    """
    # Générer les credentials
    client_id = ServiceAccount.generate_client_id()
    client_secret = ServiceAccount.generate_client_secret()
    
    # Créer le service account
    sa = ServiceAccount(
        name=sa_data.name,
        description=sa_data.description,
        client_id=client_id,
        client_secret_hash=get_password_hash(client_secret)
    )
    
    # Assigner les applications si spécifiées
    app_slugs = []
    if sa_data.app_ids:
        result = await db.execute(
            select(Application).where(Application.id.in_(sa_data.app_ids))
        )
        apps = result.scalars().all()
        sa.applications = list(apps)
        app_slugs = [app.slug for app in apps]
    
    # AN-2 : services partagés avec parité de contexte atelier (helper central)
    app_slugs.extend(await grant_shared_apps_to_sa(db, sa))
    
    db.add(sa)
    await db.commit()
    await db.refresh(sa)
    
    # 💾 Sauvegarder automatiquement les credentials
    secrets_file = save_service_account_credentials(
        name=sa_data.name,
        client_id=client_id,
        client_secret=client_secret,
        app_slugs=app_slugs
    )
    
    # Recharger avec les relations
    result = await db.execute(
        select(ServiceAccount)
        .options(selectinload(ServiceAccount.applications))
        .where(ServiceAccount.id == sa.id)
    )
    sa = result.scalar_one()
    
    # Notifier les clients SSE du nouveau service account
    notify_event("service_accounts_updated", {"action": "created", "sa_id": sa.id, "sa_name": sa.name})
    
    # Retourner avec le secret en clair (une seule fois!)
    return ServiceAccountCreated(
        id=sa.id,
        name=sa.name,
        description=sa.description,
        client_id=sa.client_id,
        client_secret=client_secret,
        secrets_file=secrets_file,  # 📁 Indique où les credentials sont sauvegardés
        is_active=sa.is_active,
        can_admin_read=sa.can_admin_read,
        created_at=sa.created_at,
        last_used_at=sa.last_used_at,
        applications=[
            {"id": app.id, "name": app.name, "slug": app.slug, "icon": app.icon, "color": app.color}
            for app in sa.applications
        ]
    )


@router.put("/{service_account_id}", response_model=ServiceAccountResponse)
async def update_service_account(
    service_account_id: int,
    sa_data: ServiceAccountUpdate,
    db: AsyncSession = Depends(get_db),
    admin = Depends(get_current_admin)
):
    """Met à jour un service account (admin uniquement)"""
    result = await db.execute(
        select(ServiceAccount)
        .options(selectinload(ServiceAccount.applications))
        .where(ServiceAccount.id == service_account_id)
    )
    sa = result.scalar_one_or_none()
    
    if not sa:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Service account non trouvé"
        )
    
    update_data = sa_data.model_dump(exclude_unset=True)
    old_admin_read = bool(sa.can_admin_read)
    old_is_active = bool(sa.is_active)
    for field, value in update_data.items():
        setattr(sa, field, value)
    
    await db.commit()
    # Refresh ciblé sur les colonnes : un refresh complet expirerait la relation
    # `applications` (lazy="raise") chargée par selectinload et casserait la sérialisation.
    await db.refresh(sa, attribute_names=["name", "description", "is_active", "can_admin_read"])
    
    # Audit grant/revoke du lecture admin M2M
    if "can_admin_read" in update_data and bool(sa.can_admin_read) != old_admin_read:
        await log_action(
            db=db, user_id=admin.id,
            action="sa_admin_read_granted" if sa.can_admin_read else "sa_admin_read_revoked",
            target=sa.name, service_account_id=sa.id,
        )
        await db.commit()

    # Audit activation/désactivation (incidents 09/11 et 16/11/2026 : SAs
    # désactivés sans trace — non imputables).
    if "is_active" in update_data and bool(sa.is_active) != old_is_active:
        await log_action(
            db=db, user_id=admin.id,
            action="sa_reactivated" if sa.is_active else "sa_deactivated",
            target=sa.name, service_account_id=sa.id,
        )
        await db.commit()
    
    # Notifier les clients SSE de la modification
    notify_event("service_accounts_updated", {"action": "updated", "sa_id": sa.id, "sa_name": sa.name})
    
    return sa


@router.delete("/{service_account_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_service_account(
    service_account_id: int,
    db: AsyncSession = Depends(get_db),
    admin = Depends(get_current_admin)
):
    """Supprime un service account (admin uniquement)"""
    result = await db.execute(
        select(ServiceAccount).where(ServiceAccount.id == service_account_id)
    )
    sa = result.scalar_one_or_none()
    
    if not sa:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Service account non trouvé"
        )
    
    sa_name = sa.name  # Sauvegarder avant suppression
    # Audit AVANT la suppression (incident 16/11/2026 : SA d'une application
    # supprimé sans aucune trace — la FK audit_logs mettra la ref à NULL,
    # l'action reste imputable via target/details).
    await log_action(
        db=db, user_id=admin.id,
        action="sa_deleted",
        target=sa_name,
        service_account_id=None,
        details=f"Suppression du SA #{service_account_id} — client_id {sa.client_id}",
    )
    await db.delete(sa)
    await db.commit()
    
    # Notifier les clients SSE de la suppression
    notify_event("service_accounts_updated", {"action": "deleted", "sa_id": service_account_id, "sa_name": sa_name})


def _write_credentials_file(sa: ServiceAccount, new_secret: str) -> Optional[str]:
    """Copie chiffrée des identifiants après rotation, avec le nommage de la
    livraison 2. Rend le chemin écrit, None sans application liée.

    Nom : une app liée dont le compte est propriétaire AU SENS DE LA CONVENTION DE
    NOM, et elle seule ; à défaut `sa_id<id>`. Ni `applications[0]` (ordre non
    garanti, app possiblement celle d'un autre compte), ni l'app unique d'un compte
    qui n'en est pas propriétaire : il occuperait le nom canonique de l'app —
    la garde de `save_service_account_credentials` empêche d'écraser, pas d'occuper.
    """
    if not sa.applications:
        return None
    owner = next(
        (app for app in sa.applications if is_owner_service_account(sa, app.slug, app.name)),
        None,
    )
    app_slugs = [app.slug for app in sa.applications]
    secrets_file = save_service_account_credentials(
        name=owner.slug if owner else f"sa_id{sa.id}",
        client_id=sa.client_id,
        client_secret=new_secret,
        app_slugs=app_slugs
    )
    logger.info(f"🔄 Secret régénéré pour SA '{sa.name}', fichier mis à jour: {secrets_file}")
    return secrets_file


async def rotate_sa_secret(db: AsyncSession, sa: ServiceAccount, *, details: str, user_id: int | None = None) -> str:
    """Rotation du client_secret d'un service account (partagée par le endpoint
    admin et la réparation automatique M2M).

    Nouveau secret (`ServiceAccount.generate_client_secret()`), hash en base
    (commit), copie chiffrée dans le fichier de credentials avec le nommage de
    la livraison 2 (`_write_credentials_file`), audit `sa_secret_regenerated`
    (commit). Rend le nouveau secret en clair — à ne présenter qu'UNE SEULE
    FOIS.

    `sa.applications` doit être chargée avant l'appel (selectinload) : la copie
    la lit et la relation est lazy="raise".

    Le chemin réellement écrit (dérivation `sa_cid_*` comprise — seule
    `save_service_account_credentials` décide de la cible) est posé sur
    l'attribut transient `sa._secrets_file`, hors base : `regenerate_client_secret`
    le restitue tel quel dans sa réponse, sans re-dériver le nommage ni réécrire
    le fichier.
    """
    # Générer un nouveau secret
    new_secret = ServiceAccount.generate_client_secret()
    sa.client_secret_hash = get_password_hash(new_secret)
    
    await db.commit()
    
    secrets_file = _write_credentials_file(sa, new_secret)
    # Chemin réel pour la réponse du endpoint (None sans app liée)
    sa._secrets_file = secrets_file

    # Audit de la rotation (l'ancien secret est invalidé immédiatement :
    # opération sensible qui doit rester imputable — cf. incidents SA 11/2026).
    await log_action(
        db=db, user_id=user_id,
        action="sa_secret_regenerated",
        target=sa.name, service_account_id=sa.id,
        details=details,
    )
    await db.commit()
    
    return new_secret


@router.post("/{service_account_id}/regenerate-secret", response_model=ServiceAccountCreated)
async def regenerate_client_secret(
    service_account_id: int,
    db: AsyncSession = Depends(get_db),
    admin = Depends(get_current_admin)
):
    """
    Régénère le client_secret d'un service account (admin uniquement).
    
    ⚠️ L'ancien secret sera immédiatement invalidé !
    ⚠️ Le nouveau secret est retourné UNE SEULE FOIS.
    ⚠️ Le fichier sa_*.env est automatiquement mis à jour.
    """
    result = await db.execute(
        select(ServiceAccount)
        .options(selectinload(ServiceAccount.applications))
        .where(ServiceAccount.id == service_account_id)
    )
    sa = result.scalar_one_or_none()
    
    if not sa:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Service account non trouvé"
        )
    
    new_secret = await rotate_sa_secret(
        db, sa,
        details="Rotation du client_secret M2M (ancien secret invalidé)",
        user_id=admin.id,
    )
    
    return ServiceAccountCreated(
        id=sa.id,
        name=sa.name,
        description=sa.description,
        client_id=sa.client_id,
        client_secret=new_secret,  # ⚠️ Affiché une seule fois!
        secrets_file=sa._secrets_file,  # 📁 Fichier mis à jour
        is_active=sa.is_active,
        can_admin_read=sa.can_admin_read,
        created_at=sa.created_at,
        last_used_at=sa.last_used_at,
        applications=[
            {"id": app.id, "name": app.name, "slug": app.slug, "icon": app.icon, "color": app.color}
            for app in sa.applications
        ]
    )


@router.put("/{service_account_id}/apps")
async def update_service_account_apps(
    service_account_id: int,
    app_ids: List[int],
    db: AsyncSession = Depends(get_db),
    _admin = Depends(get_current_admin)
):
    """Met à jour les applications autorisées pour un service account (admin uniquement)"""
    result = await db.execute(
        select(ServiceAccount)
        .options(selectinload(ServiceAccount.applications))
        .where(ServiceAccount.id == service_account_id)
    )
    sa = result.scalar_one_or_none()
    
    if not sa:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Service account non trouvé"
        )
    
    # Récupérer les applications
    result = await db.execute(
        select(Application).where(Application.id.in_(app_ids))
    )
    apps = result.scalars().all()
    
    sa.applications = list(apps)
    await db.commit()
    
    return {
        "message": "Applications mises à jour",
        "apps": [{"id": app.id, "name": app.name, "slug": app.slug} for app in sa.applications]
    }
