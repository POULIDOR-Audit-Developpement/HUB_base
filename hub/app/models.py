# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

from sqlalchemy import Column, Integer, BigInteger, String, Boolean, DateTime, ForeignKey, Text, Table, Enum as SQLEnum, JSON, UniqueConstraint, Index, func, select
from sqlalchemy.orm import relationship
from sqlalchemy.ext.asyncio import AsyncSession
from datetime import datetime, timezone
from typing import Optional
import secrets
import enum
import uuid as _uuid
from app.database import Base


def utcnow() -> datetime:
    """Retourne l'heure UTC actuelle sans timezone (compatible DB et Python 3.12+).
    Remplace utcnow() qui est déprécié depuis Python 3.12.
    """
    return datetime.now(timezone.utc).replace(tzinfo=None)


class ApprovalStatus(enum.Enum):
    """Statut d'approbation des applications auto-enregistrées"""
    pending = "pending"      # En attente de validation admin
    approved = "approved"    # Approuvée par un admin
    rejected = "rejected"    # Rejetée par un admin


# Rôles par défaut disponibles
DEFAULT_ROLES = ["admin", "manager", "user", "viewer"]

# Hiérarchie des rôles (plus le nombre est élevé, plus le rôle est puissant)
ROLE_HIERARCHY = {"admin": 4, "manager": 3, "user": 2, "viewer": 1}


def highest_role(roles: list) -> str:
    """Retourne le rôle le plus élevé parmi une liste de rôles.
    Hiérarchie : admin > manager > user > viewer
    """
    if not roles:
        return "viewer"
    return max(roles, key=lambda r: ROLE_HIERARCHY.get(r, 0))


# Table d'association ServiceAccount <-> Application (simple)
service_account_app_access = Table(
    'service_account_app_access',
    Base.metadata,
    Column('service_account_id', Integer, ForeignKey('service_accounts.id', ondelete='CASCADE')),
    Column('app_id', Integer, ForeignKey('applications.id', ondelete='CASCADE')),
    # Index requête la plus coûteuse du Hub (pg_stat_statements 18/11/2026 :
    # jointure par IN-list de service_account_id, Seq Scan 1985 lignes × 86 appels/h).
    Index('ix_service_account_app_access_service_account_id', 'service_account_id'),
    Index('ix_service_account_app_access_app_id', 'app_id'),
)

# Table d'association User <-> Profile (multi-profils)
user_profiles = Table(
    'user_profiles',
    Base.metadata,
    Column('id', Integer, primary_key=True),
    Column('user_id', Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=False),
    Column('profile_id', Integer, ForeignKey('profiles.id', ondelete='CASCADE'), nullable=False),
    Column('assigned_at', DateTime, default=utcnow),
    Column('assigned_by', Integer, ForeignKey('users.id', ondelete='SET NULL'), nullable=True),
    UniqueConstraint('user_id', 'profile_id', name='uq_user_profiles_user_profile'),
)

class ProfileAppRole(Base):
    """Apps + rôles inclus dans un profil"""
    __tablename__ = "profile_app_roles"
    
    id = Column(Integer, primary_key=True, index=True)
    profile_id = Column(Integer, ForeignKey('profiles.id', ondelete='CASCADE'), nullable=False)
    app_id = Column(Integer, ForeignKey('applications.id', ondelete='CASCADE'), nullable=False)
    role = Column(String(50), default="user", nullable=False)
    
    # Relations
    profile = relationship("Profile", back_populates="app_roles")
    application = relationship("Application", lazy="raise")
    
    def __repr__(self):
        return f"<ProfileAppRole profile={self.profile_id} app={self.app_id} role={self.role}>"


class Profile(Base):
    """Profil-type (template de rôles) assignable aux utilisateurs"""
    __tablename__ = "profiles"
    
    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(100), unique=True, nullable=False)
    description = Column(Text)
    color = Column(String(7), default="#6c757d")
    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)
    
    # Relations
    app_roles = relationship("ProfileAppRole", back_populates="profile", cascade="all, delete-orphan", lazy="raise")
    users = relationship("User", secondary=user_profiles, back_populates="profiles", lazy="raise",
                          primaryjoin="Profile.id == user_profiles.c.profile_id",
                          secondaryjoin="User.id == user_profiles.c.user_id")
    
    def __repr__(self):
        return f"<Profile {self.name}>"


class TagCategory(Base):
    __tablename__ = "tag_categories"

    id = Column(Integer, primary_key=True, index=True)
    slug = Column(String(80), unique=True, nullable=False)
    label = Column(String(150), nullable=False)
    is_multiple = Column(Boolean, default=False, nullable=False)
    source = Column(String(20), nullable=False)  # "csv" ou "m2m"
    source_app_id = Column(Integer, ForeignKey('applications.id', ondelete='SET NULL'), nullable=True)
    m2m_endpoint = Column(String(255), default='/api/tags/export')  # chemin endpoint M2M
    values = Column(JSON, nullable=False, default=list)
    is_active = Column(Boolean, default=True, nullable=False)
    # Refonte préférences (068) : autorise le choix d'un secteur principal
    primary_enabled = Column(Boolean, nullable=False, default=False)
    # Spec 2026-11-29 : ne déclenche pas la popup d'onboarding
    onboarding_optional = Column(Boolean, nullable=False, default=False)
    # Groupes & droits (071) : "user" (préférence libre) | "admin" (droit métier)
    assignment = Column(String(20), nullable=False, default="user", server_default="user")
    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)

    source_app = relationship("Application", lazy="raise")
    user_tags = relationship("UserTag", back_populates="category", cascade="all, delete-orphan", lazy="raise")
    # « Applications concernées » d'un droit (renseignement, pas un filtre du jeton)
    category_apps = relationship("Application", secondary="tag_category_apps", lazy="raise",
                                 order_by="Application.name")
    group_rights = relationship("UserGroupRight", cascade="all, delete-orphan", lazy="raise")


class UserTag(Base):
    __tablename__ = "user_tags"
    __table_args__ = (
        UniqueConstraint('user_id', 'category_id', 'value', name='uq_user_tags_user_category_value'),
    )

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    category_id = Column(Integer, ForeignKey('tag_categories.id', ondelete='CASCADE'), nullable=False)
    value = Column(String(255), nullable=False)
    created_at = Column(DateTime, default=utcnow)
    # Refonte préférences (068) : secteur principal — index partiel unique
    # uq_user_tags_primary garantit une seule primaire par (user, catégorie).
    is_primary = Column(Boolean, nullable=False, default=False)

    user = relationship("User", back_populates="tags", lazy="raise")
    category = relationship("TagCategory", back_populates="user_tags", lazy="raise")


class UserTagSeen(Base):
    """Catégories de tags déjà présentées (popup ack) à un utilisateur."""
    __tablename__ = "user_tag_seen"
    __table_args__ = (
        UniqueConstraint('user_id', 'category_id', name='uq_user_tag_seen_user_category'),
    )

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    category_id = Column(Integer, ForeignKey('tag_categories.id', ondelete='CASCADE'), nullable=False)
    seen_at = Column(DateTime, default=utcnow)

    user = relationship("User", back_populates="seen_tag_categories", lazy="raise")
    category = relationship("TagCategory", lazy="raise")


class TagCategoryApp(Base):
    """Table d'association TagCategory <-> Application (« applications concernées » d'un droit)."""
    __tablename__ = "tag_category_apps"
    __table_args__ = (
        Index("ix_tag_category_apps_app_id", "app_id"),
    )

    category_id = Column(Integer, ForeignKey('tag_categories.id', ondelete='CASCADE'), primary_key=True)
    app_id = Column(Integer, ForeignKey('applications.id', ondelete='CASCADE'), primary_key=True)


class UserGroup(Base):
    """Groupe d'utilisateurs : un tag (slug) et un panier de droits métiers."""
    __tablename__ = "user_groups"

    id = Column(Integer, primary_key=True, index=True)
    slug = Column(String(80), unique=True, nullable=False)
    name = Column(String(100), unique=True, nullable=False)
    description = Column(Text)
    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)

    # Relations (le calcul des droits hérités se fait par requêtes explicites,
    # pas par une relation User.groups — lazy="raise" sur toutes les relations User)
    members = relationship("UserGroupMember", back_populates="group",
                           cascade="all, delete-orphan", lazy="raise")
    rights = relationship("UserGroupRight", back_populates="group",
                          cascade="all, delete-orphan", lazy="raise")

    def __repr__(self):
        return f"<UserGroup {self.slug}>"


class UserGroupMember(Base):
    """Table d'association UserGroup <-> User (appartenance)."""
    __tablename__ = "user_group_members"
    __table_args__ = (
        Index("ix_user_group_members_group_id", "group_id"),
        Index("ix_user_group_members_user_id", "user_id"),
    )

    group_id = Column(Integer, ForeignKey('user_groups.id', ondelete='CASCADE'), primary_key=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), primary_key=True)
    created_at = Column(DateTime, default=utcnow)

    group = relationship("UserGroup", back_populates="members", lazy="raise")


class UserGroupRight(Base):
    """Droit accordé par un groupe : une valeur d'une catégorie assignment='admin'."""
    __tablename__ = "user_group_rights"
    __table_args__ = (
        Index("ix_user_group_rights_group_id", "group_id"),
        Index("ix_user_group_rights_category_id", "category_id"),
        Index("uq_user_group_rights_group_category_value", "group_id", "category_id", "value", unique=True),
    )

    id = Column(Integer, primary_key=True, index=True)
    group_id = Column(Integer, ForeignKey('user_groups.id', ondelete='CASCADE'), nullable=False)
    category_id = Column(Integer, ForeignKey('tag_categories.id', ondelete='CASCADE'), nullable=False)
    value = Column(String(255), nullable=False)
    created_at = Column(DateTime, default=utcnow)

    group = relationship("UserGroup", back_populates="rights", lazy="raise")


class UserAppRole(Base):
    """Table d'association User <-> Application avec rôle"""
    __tablename__ = "user_app_roles"
    __table_args__ = (
        UniqueConstraint("user_id", "app_id", name="uq_user_app_roles_user_app"),
    )
    
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    app_id = Column(Integer, ForeignKey('applications.id', ondelete='CASCADE'), nullable=False)
    role = Column(String(50), default="user", nullable=False)  # admin, manager, user, viewer, etc.
    source = Column(String(50), default="manual", nullable=False)  # "manual", "profile:<id>" ou "override:<id>"
    created_at = Column(DateTime, default=utcnow)
    
    # Relations
    user = relationship("User", back_populates="app_roles")
    application = relationship("Application", back_populates="user_roles")
    
    def __repr__(self):
        return f"<UserAppRole user={self.user_id} app={self.app_id} role={self.role} source={self.source}>"


class AppRole(Base):
    """Rôles disponibles pour une application"""
    __tablename__ = "app_roles"
    
    id = Column(Integer, primary_key=True, index=True)
    app_id = Column(Integer, ForeignKey('applications.id', ondelete='CASCADE'), nullable=False)
    name = Column(String(50), nullable=False)  # Nom du rôle
    description = Column(String(255))
    
    # Relation
    application = relationship("Application", back_populates="available_roles")
    
    def __repr__(self):
        return f"<AppRole {self.name} for app={self.app_id}>"


class User(Base):
    __tablename__ = "users"
    
    id = Column(Integer, primary_key=True, index=True)
    username = Column(String(50), unique=True, index=True, nullable=False)
    uuid = Column(String(36), unique=True, index=True, nullable=True,
                  default=lambda: str(_uuid.uuid4()))  # Identifiant stable immuable
    oidc_sub = Column(String(50), unique=True, index=True, nullable=True,
                      comment="Identifiant OIDC immuable (sub émis aux clients) — jamais renommé")
    prenom = Column(String(100), nullable=True)  # Prénom état civil (éditable par admin)
    nom = Column(String(100), nullable=True)  # Nom état civil (éditable par admin)
    email = Column(String(100), unique=True, index=True)
    hashed_password = Column(String(255), nullable=False)
    is_active = Column(Boolean, default=True)
    is_admin = Column(Boolean, default=False)  # Admin du Hub (pas des apps)
    must_change_password = Column(Boolean, default=False)  # Forcer le changement de mdp à la prochaine connexion
    can_change_password = Column(Boolean, default=True)  # Autoriser l'utilisateur à changer son mdp (False pour comptes partagés)
    totp_secret = Column(String(255), nullable=True)  # Secret TOTP chiffré Fernet (préfixe ENC:)
    totp_enabled = Column(Boolean, default=False)  # Authentificateur activé (après confirmation)
    totp_confirmed_at = Column(DateTime, nullable=True)  # Date d'activation du TOTP
    totp_last_counter = Column(BigInteger, nullable=True)  # Dernier pas de temps accepté (anti-rejeu)
    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)
    
    # Relations (lazy='raise' pour forcer selectinload explicite en async)
    app_roles = relationship("UserAppRole", back_populates="user", cascade="all, delete-orphan", lazy="raise")
    profiles = relationship("Profile", secondary=user_profiles, back_populates="users", lazy="raise",
                             primaryjoin="User.id == user_profiles.c.user_id",
                             secondaryjoin="Profile.id == user_profiles.c.profile_id",
                             order_by="Profile.name")
    favorites = relationship("UserFavorite", back_populates="user", cascade="all, delete-orphan", lazy="raise")
    refresh_tokens = relationship("RefreshToken", back_populates="user", cascade="all, delete-orphan")
    sessions = relationship("UserSession", back_populates="user", cascade="all, delete-orphan")
    tags = relationship("UserTag", back_populates="user", cascade="all, delete-orphan", lazy="raise")
    seen_tag_categories = relationship(
        "UserTagSeen", back_populates="user", cascade="all, delete-orphan", lazy="raise"
    )
    workshop_access_links = relationship(
        "UserWorkshopAccess", back_populates="user", cascade="all, delete-orphan"
    )
    
    @property
    def applications(self):
        """Retourne les applications de l'utilisateur (compatibilité)"""
        return [ar.application for ar in self.app_roles]
    
    def get_role_for_app(self, app_slug: str) -> Optional[str]:
        """Retourne le rôle de l'utilisateur pour une application"""
        for ar in self.app_roles:
            if ar.application.slug == app_slug:
                return ar.role
        return None
    
    def get_apps_with_roles(self) -> dict:
        """Retourne un dict {app_slug: role}"""
        return {ar.application.slug: ar.role for ar in self.app_roles}

    def get_tags(self) -> dict[str, list[str]]:
        """Retourne les tags de l'utilisateur sous forme {category_slug: [values]}"""
        result: dict[str, list[str]] = {}
        for ut in self.tags:
            if ut.category.is_active:
                result.setdefault(ut.category.slug, []).append(ut.value)
        return result

    def get_tags_primary(self) -> dict[str, str]:
        """Retourne le secteur principal {category_slug: value}.

        Catégories actives + primary_enabled uniquement (même convention de
        filtrage que get_tags) ; claim JWT tags_primary.
        """
        result: dict[str, str] = {}
        for ut in self.tags:
            if ut.is_primary and ut.category.is_active and ut.category.primary_enabled:
                result[ut.category.slug] = ut.value
        return result

    def __repr__(self):
        return f"<User {self.username}>"


async def workshop_role_for_app(db: AsyncSession, user_id: int,
                                app_slug: str) -> Optional[str]:
    """Rôle de l'utilisateur sur l'atelier app_slug via user_workshop_access.

    Hérite du rôle explicite sur l'app de base (spec 2026-11-06) ; défaut
    'user' si l'utilisateur a une activation sur l'app de base ET que
    l'atelier existe (is_workshop=True, is_active=True) ; sinon None.
    """
    if not app_slug.endswith("-ws"):
        return None
    link = await db.execute(
        select(Application.id)
        .join(UserWorkshopAccess, UserWorkshopAccess.app_id == Application.id)
        .where(
            UserWorkshopAccess.user_id == user_id,
            Application.slug == app_slug[:-3],
        )
    )
    if link.scalar_one_or_none() is None:
        return None
    ws = await db.execute(
        select(Application.id).where(
            Application.slug == app_slug,
            Application.is_workshop.is_(True),
            Application.is_active.is_(True),
        )
    )
    if ws.scalar_one_or_none() is None:
        return None
    base_role = await db.execute(
        select(UserAppRole.role)
        .join(Application, UserAppRole.app_id == Application.id)
        .where(
            UserAppRole.user_id == user_id,
            Application.slug == app_slug[:-3],
        )
    )
    return base_role.scalar_one_or_none() or "user"


async def get_apps_with_roles_and_workshops(user: "User",
                                            db: AsyncSession) -> dict:
    """Map {app_slug: rôle} de l'utilisateur + ses ateliers autorisés.

    Règles (spec 2026-11-06) :
    1. Rôle explicite (user_app_roles) — toujours gagnant (setdefault).
    2. Admin Hub sans rôle explicite : 'viewer' sur toute app non-système
       (plus d'absence de rôle ni de rôle 'admin' implicite) ; l'atelier
       {X}-ws hérite du rôle résolu de sa base X (viewer au minimum), sans
       barrière d'accès atelier.
    3. Non-admin : atelier {X}-ws autorisé uniquement avec l'activation
       user_workshop_access sur X — hérite du rôle explicite de X, défaut
       'user' s'il n'a aucun rôle sur la base.

    Autonome : requêtes directes (pas de prérequis selectinload — les
    relations User sont lazy='raise').
    """
    roles_result = await db.execute(
        select(Application.slug, UserAppRole.role)
        .join(UserAppRole, UserAppRole.app_id == Application.id)
        .where(UserAppRole.user_id == user.id)
    )
    apps = {slug: role for slug, role in roles_result.all()}

    if user.is_admin:
        # Règle 2a : apps non-atelier -> viewer par défaut.
        all_apps = await db.execute(
            select(Application.slug).where(
                Application.is_system_app == False,  # noqa: E712
                Application.is_workshop == False,    # noqa: E712
            )
        )
        for (slug,) in all_apps.all():
            apps.setdefault(slug, "viewer")
        # Règle 2b : ateliers -> héritent du rôle résolu de leur base
        # (explicite ou viewer), sinon viewer pour un atelier orphelin.
        ws_apps = await db.execute(
            select(Application).where(Application.is_workshop == True)  # noqa: E712
        )
        for ws_app in ws_apps.scalars().all():
            apps.setdefault(ws_app.slug, apps.get(ws_app.slug[:-3], "viewer"))
        return apps

    # Règle 3 : héritage atelier via user_workshop_access sur la base.
    links = await db.execute(
        select(Application.slug)
        .join(UserWorkshopAccess, UserWorkshopAccess.app_id == Application.id)
        .where(UserWorkshopAccess.user_id == user.id)
    )
    base_slugs = [row[0] for row in links.all()]
    if base_slugs:
        ws_apps = await db.execute(
            select(Application).where(
                Application.slug.in_([s + "-ws" for s in base_slugs]),
                Application.is_workshop.is_(True),
                Application.is_active.is_(True),
            )
        )
        for ws_app in ws_apps.scalars().all():
            apps.setdefault(ws_app.slug, apps.get(ws_app.slug[:-3], "user"))
    return apps


class VpnPeer(Base):
    """Peer VPN WireGuard — un device d'un utilisateur HUB."""
    __tablename__ = "vpn_peers"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    name = Column(String(100), nullable=False)
    public_key = Column(String(44), unique=True, nullable=False)
    private_key = Column(String(64), nullable=False)
    vpn_ip = Column(String(18), unique=True, nullable=False)
    enabled = Column(Boolean, default=True, nullable=False)
    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)

    user = relationship("User", lazy="selectin")


class Application(Base):
    __tablename__ = "applications"
    
    id = Column(Integer, primary_key=True)
    name = Column(String(100), nullable=False)
    slug = Column(String(50), unique=True, index=True, nullable=False)
    version = Column(String(50), nullable=True)  # Version de l'app, capturée à l'enregistrement
    description = Column(Text)
    icon = Column(String(50), default="bi-app")  # Bootstrap Icons
    color = Column(String(7), default="#0d6efd")  # Couleur hex
    category = Column(String(100), nullable=True)  # Catégorie (RH, SI, Communication, etc.)
    group_id = Column(Integer, ForeignKey('app_groups.id', ondelete='SET NULL'), nullable=True)  # Groupe visuel (dashboard)
    api_url = Column(String(255), nullable=False)  # URL de l'API backend
    git_repo_url = Column(String(512), nullable=True)  # URL du dépôt Git (GitHub) pour update-check et changelog
    frontend_url = Column(String(255))  # URL du frontend
    callback_url = Column(String(255))  # URL de callback pour le token
    dns_name = Column(String(63), nullable=True, index=True,
                      comment="Chantier B : nom de routage dans la zone du hub "
                              "(<dns_name>.<hub_dns_zone>) — défaut: slug (backfill)")
    frontend_https_port = Column(Integer, nullable=True)  # Port HTTPS du frontend (si HTTPS activé)
    is_active = Column(Boolean, default=True)
    requires_auth = Column(Boolean, default=True)
    m2m_enforcement_mode = Column(String(16), default='compat', server_default='compat', nullable=False)  # 'compat' ou 'enforced'
    is_shared_service = Column(Boolean, default=False)  # Si True, accessible par tous les service accounts
    is_system_app = Column(Boolean, default=False, nullable=False)  # Application interne du Hub
    is_workshop = Column(Boolean, default=False, nullable=False,
                         comment="True si l'app est un atelier (slug -ws, projet compose X-ws)")
    is_unmanaged = Column(Boolean, default=False, nullable=False,
                          comment="True si app non gérée (launcher-only) : présente/lancable mais exclue du health-check, backup et sync Docker")
    
    # Informations sur l'hébergement de l'application
    is_remote = Column(Boolean, default=False)  # True si hébergée sur un serveur distant (pas le même que le HUB)
    registered_from_ip = Column(String(45), nullable=True)  # IP source lors de l'auto-enregistrement

    # Identité de l'app sur l'hôte (système de mise à jour, spec 2026-12-06 § 16).
    # Résolue par le Hub (update_identity.resolve_app_identity) et enregistrée
    # sur la fiche à la soumission d'un job ou au scan d'adoption — jamais
    # devinée par le moteur. NULL tant que l'identité n'a pas été résolue.
    # Nullable sans défaut : l'INSERT de la migration 026 (app système) ne les porte pas.
    host_path = Column(String(512), nullable=True)  # dossier réel de l'app sur l'hôte (APPS/<dossier>, dossier != slug possible)
    compose_project = Column(String(100), nullable=True)  # projet Docker Compose réel (label com.docker.compose.project)
    remote_scheme = Column(String(16), nullable=True)  # schéma de l'origine git : https | ssh | none (sans dépôt)
    
    # Système d'approbation pour l'auto-enregistrement
    approval_status = Column(SQLEnum(ApprovalStatus), default=ApprovalStatus.approved)  # pending pour les auto-register
    approved_by_id = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'), nullable=True)
    approved_at = Column(DateTime, nullable=True)
    rejection_reason = Column(String(500), nullable=True)  # Raison du rejet si applicable
    
    # Configuration des sauvegardes
    backup_mode = Column(String(20), default="manual")  # disabled, manual, scheduled
    backup_cron = Column(String(100), nullable=True)  # Expression cron (ex: "0 2 * * *")
    backup_retention = Column(Integer, default=5)  # Nombre de backups à conserver (0 = illimité)
    backup_quiesce = Column(Boolean, default=False, nullable=False)  # Stop/start auto du conteneur Vaultwarden pendant snapshot
    last_backup_at = Column(DateTime, nullable=True)  # Dernier backup réussi
    last_backup_id = Column(String(36), nullable=True)  # UUID du dernier backup
    next_backup_at = Column(DateTime, nullable=True)  # Prochain backup planifié
    last_backup_status = Column(String(20), nullable=True)  # success, failed, running
    
    # Spécification OpenAPI poussée par l'application (pour Discovery Explorer)
    api_endpoints = Column(JSON, nullable=True)  # Spec OpenAPI complète ou filtrée
    api_endpoints_updated_at = Column(DateTime, nullable=True)  # Date de dernière mise à jour de la spec
    
    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)
    
    # Relations (lazy='raise' pour forcer selectinload explicite en async)
    user_roles = relationship("UserAppRole", back_populates="application", cascade="all, delete-orphan", lazy="raise")
    workshop_access = relationship(
        "UserWorkshopAccess", back_populates="application",
        cascade="all, delete-orphan", lazy="raise",
    )
    approved_by = relationship("User", foreign_keys=[approved_by_id], lazy="raise")
    available_roles = relationship("AppRole", back_populates="application", cascade="all, delete-orphan", lazy="raise")
    service_accounts = relationship("ServiceAccount", secondary=service_account_app_access, back_populates="applications", lazy="raise")
    # Note: pas de cascade delete-orphan pour conserver les backups même si l'app est supprimée
    backups = relationship("AppBackup", back_populates="application", lazy="raise")
    
    @property
    def users(self):
        """Retourne les utilisateurs ayant accès (compatibilité)"""
        return [ur.user for ur in self.user_roles]
    
    def __repr__(self):
        return f"<Application {self.name}>"


class AppGroup(Base):
    """Groupe d'applications (regroupement purement visuel du dashboard)"""
    __tablename__ = "app_groups"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(100), nullable=False, unique=True)
    description = Column(String(500), nullable=True)
    icon = Column(String(50), default="bi-collection")  # Bootstrap Icons
    color = Column(String(7), default="#0d6efd")  # Couleur hex
    created_at = Column(DateTime, default=utcnow)

    def __repr__(self):
        return f"<AppGroup {self.name}>"


class UserFavorite(Base):
    """Applications favorites épinglées par chaque utilisateur"""
    __tablename__ = "user_favorites"
    
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    app_id = Column(Integer, ForeignKey('applications.id', ondelete='CASCADE'), nullable=False)
    created_at = Column(DateTime, default=utcnow)
    
    # Relations
    user = relationship("User", back_populates="favorites")
    application = relationship("Application", lazy="raise")
    
    def __repr__(self):
        return f"<UserFavorite user={self.user_id} app={self.app_id}>"


class AuditLog(Base):
    __tablename__ = "audit_logs"
    
    id = Column(Integer, primary_key=True, index=True)
    request_id = Column(String(36), index=True)  # UUID pour traçabilité cross-service
    user_id = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'), nullable=True)
    service_account_id = Column(Integer, ForeignKey('service_accounts.id', ondelete='SET NULL'), nullable=True)
    session_id = Column(Integer, ForeignKey('user_sessions.id', ondelete='SET NULL'), nullable=True)
    
    action = Column(String(50), nullable=False)  # login, logout, access_app, etc.
    target = Column(String(100))  # app_slug, user_id, etc.
    source_app_slug = Column(String(50), index=True, nullable=True)  # App source (X-Slug)
    
    request_method = Column(String(10))  # GET, POST, PUT, DELETE
    request_path = Column(String(255))   # /api/apps/xxx
    response_status = Column(Integer)     # 200, 403, 500, etc.
    duration_ms = Column(Integer)         # Temps de traitement en ms
    
    ip_address = Column(String(45))
    user_agent = Column(String(255))
    details = Column(Text)
    created_at = Column(DateTime, default=utcnow, index=True)
    
    # Relations
    service_account = relationship("ServiceAccount", backref="audit_logs")
    session = relationship("UserSession", backref="audit_logs")
    
    def __repr__(self):
        return f"<AuditLog {self.action} by user {self.user_id}>"


class ErrorLog(Base):
    """Logs des erreurs HTTP (4xx, 5xx) - Vue séparée pour monitoring"""
    __tablename__ = "error_logs"
    
    id = Column(Integer, primary_key=True, index=True)
    request_id = Column(String(36), index=True)  # Lien avec AuditLog si existe
    
    error_code = Column(Integer, nullable=False, index=True)  # 401, 403, 404, 500, etc.
    error_type = Column(String(50))  # authentication, authorization, not_found, internal
    error_message = Column(String(500))
    
    user_id = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'), nullable=True)
    service_account_id = Column(Integer, ForeignKey('service_accounts.id', ondelete='SET NULL'), nullable=True)
    source_app_slug = Column(String(50), index=True, nullable=True)
    # Identifiant public TENTÉ sur échec d'auth M2M (jamais le client_secret) :
    # permet d'identifier QUI martèle /api/auth/token alors que l'auth a échoué
    # (SA désactivé, client_id inconnu, rate limit) et que service_account_id reste NULL.
    attempted_client_id = Column(String(255), nullable=True)
    
    request_method = Column(String(10))
    request_path = Column(String(255), index=True)
    request_body = Column(Text)  # Corps de la requête (sanitisé)
    
    ip_address = Column(String(45))
    user_agent = Column(String(255))
    stack_trace = Column(Text)  # Traceback pour erreurs 5xx
    created_at = Column(DateTime, default=utcnow, index=True)
    
    def __repr__(self):
        return f"<ErrorLog {self.error_code} on {self.request_path}>"


class ServiceAccount(Base):
    """Compte de service pour l'authentification Machine-to-Machine (M2M)"""
    __tablename__ = "service_accounts"
    
    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(100), nullable=False)
    client_id = Column(String(64), unique=True, index=True, nullable=False)
    client_secret_hash = Column(String(255), nullable=False)
    description = Column(Text)
    is_active = Column(Boolean, default=True)
    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)
    last_used_at = Column(DateTime, nullable=True)
    can_admin_read = Column(Boolean, nullable=False, default=False, server_default="false")
    
    # Relations
    applications = relationship("Application", secondary=service_account_app_access, back_populates="service_accounts", lazy="raise")
    
    @staticmethod
    def generate_client_id() -> str:
        """Génère un client_id unique"""
        return f"sa_{secrets.token_hex(16)}"
    
    @staticmethod
    def generate_client_secret() -> str:
        """Génère un client_secret sécurisé"""
        return secrets.token_urlsafe(32)
    
    def __repr__(self):
        return f"<ServiceAccount {self.name}>"


class RefreshToken(Base):
    """Token de rafraîchissement pour les sessions longues"""
    __tablename__ = "refresh_tokens"
    
    id = Column(Integer, primary_key=True, index=True)
    token_hash = Column(String(255), unique=True, index=True, nullable=False)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=True, index=True)
    service_account_id = Column(Integer, ForeignKey('service_accounts.id', ondelete='CASCADE'), nullable=True)
    expires_at = Column(DateTime, nullable=False)
    created_at = Column(DateTime, default=utcnow)
    revoked_at = Column(DateTime, nullable=True)
    # Période de grâce : valeur du token remplaçant (re-délivrance si
    # re-présentation de l'ancien token < 60 s après rotation ; course
    # inter-onglets). Nullifié par cleanup_expired_tokens après la grâce.
    replaced_by_token = Column(String(255), nullable=True)
    ip_address = Column(String(45))
    user_agent = Column(String(255))
    
    # Relations
    user = relationship("User", back_populates="refresh_tokens")
    service_account = relationship("ServiceAccount", backref="refresh_tokens")
    
    @property
    def is_valid(self) -> bool:
        return self.revoked_at is None and self.expires_at > utcnow()
    
    def __repr__(self):
        return f"<RefreshToken for user_id={self.user_id}>"


class RevokedToken(Base):
    """Liste noire des tokens JWT révoqués (avant expiration naturelle)"""
    __tablename__ = "revoked_tokens"
    
    id = Column(Integer, primary_key=True, index=True)
    jti = Column(String(64), unique=True, index=True, nullable=False)  # JWT ID
    expires_at = Column(DateTime, nullable=False)  # Pour nettoyage automatique
    revoked_at = Column(DateTime, default=utcnow)
    reason = Column(String(100))  # logout, password_change, admin_revoke, etc.
    
    def __repr__(self):
        return f"<RevokedToken {self.jti}>"


class PasswordResetCode(Base):
    """Code de réinitialisation généré par un admin (chantier D — reset self-service).

    Un seul code actif par utilisateur : toute génération consomme les actifs
    précédents. Le code n'est jamais stocké en clair (hash bcrypt), il est
    consommé dès la vérification réussie (fail-safe).
    """
    __tablename__ = "password_reset_codes"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), index=True, nullable=False)
    code_hash = Column(String(255), nullable=False)  # bcrypt — jamais le code en clair
    expires_at = Column(DateTime, nullable=False)
    consumed_at = Column(DateTime, nullable=True)
    created_by_user_id = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'), nullable=True)
    created_at = Column(DateTime, default=utcnow)

    def __repr__(self):
        return f"<PasswordResetCode user={self.user_id} consumed={self.consumed_at is not None}>"


class UserSession(Base):
    """
    Suivi des sessions utilisateurs (connexions/déconnexions).
    Ne stocke que les changements d'état = très léger en données.
    ~100 bytes par événement → 100 users × 2 events/jour = ~7 KB/jour
    """
    __tablename__ = "user_sessions"
    
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=False, index=True)
    login_at = Column(DateTime, nullable=False, default=utcnow)
    logout_at = Column(DateTime, nullable=True)  # NULL = session active
    logout_reason = Column(String(50))  # explicit, timeout, token_revoked, browser_closed, sse_disconnect
    ip_address = Column(String(45))
    user_agent = Column(String(255))
    
    # Tracking de l'activité en temps réel
    last_activity_at = Column(DateTime, nullable=False, default=utcnow)  # Dernière activité (SSE ping, refresh, accès app)
    current_app_slug = Column(String(50), nullable=True)  # Application actuellement active (dernière accédée)
    
    # Relations
    user = relationship("User", back_populates="sessions")
    
    @property
    def duration_seconds(self) -> Optional[int]:
        """Durée de la session en secondes"""
        if self.logout_at:
            return int((self.logout_at - self.login_at).total_seconds())
        return None
    
    @property
    def is_active(self) -> bool:
        """Session considérée active si pas de logout"""
        return self.logout_at is None
    
    @property
    def idle_seconds(self) -> int:
        """Temps d'inactivité en secondes depuis la dernière activité"""
        return int((utcnow() - self.last_activity_at).total_seconds())
    
    def __repr__(self):
        status = "active" if self.is_active else f"closed ({self.duration_seconds}s)"
        return f"<UserSession user={self.user_id} {status}>"


class AppUsageSegment(Base):
    """
    Segment d'usage d'une application au sein d'une session utilisateur.
    Ouvert à chaque accès app (usage parallèle multi-onglets : N segments
    ouverts simultanément, un par app), clôt à la déconnexion SSE de sa
    propre connexion (disconnect), au logout, au timeout ou à la révocation
    forced. "switch" est une valeur legacy (ancienne bascule d'app).
    NULL sur ended_at = segment en cours.
    """
    __tablename__ = "app_usage_segments"

    id = Column(Integer, primary_key=True, index=True)
    session_id = Column(Integer, ForeignKey('user_sessions.id', ondelete='CASCADE'), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=False, index=True)
    app_slug = Column(String(50), nullable=False, index=True)
    started_at = Column(DateTime, nullable=False, default=utcnow)
    ended_at = Column(DateTime, nullable=True)   # NULL = segment en cours
    end_reason = Column(String(20))              # disconnect, logout, timeout, forced (switch = legacy)

    __table_args__ = (
        Index('ix_app_usage_user_started', 'user_id', 'started_at'),
        Index('ix_app_usage_app_started', 'app_slug', 'started_at'),
    )

    def __repr__(self):
        return f"<AppUsageSegment user={self.user_id} app={self.app_slug}>"


class BackupMode(enum.Enum):
    """Mode de sauvegarde pour les applications"""
    disabled = "disabled"    # Sauvegarde désactivée
    manual = "manual"        # Sauvegarde manuelle uniquement
    scheduled = "scheduled"  # Sauvegarde automatique planifiée


class BackupStatus(enum.Enum):
    """Statut du dernier backup"""
    success = "success"
    failed = "failed"
    running = "running"


class AppBackup(Base):
    """
    Sauvegardes centralisées des applications.
    Stocke les métadonnées et références vers les fichiers ZIP.
    
    IMPORTANT: Les sauvegardes sont liées au app_slug (identifiant unique de l'application)
    et non à l'app_id. Cela permet de conserver les sauvegardes même si l'application
    est supprimée puis recréée (changement de serveur, réinstallation, etc.).
    """
    __tablename__ = "app_backups"
    
    id = Column(Integer, primary_key=True, index=True)
    backup_id = Column(String(36), unique=True, index=True, nullable=False)  # UUID
    
    # Référence à l'application - SET NULL pour conserver les backups si l'app est supprimée
    app_id = Column(Integer, ForeignKey('applications.id', ondelete='SET NULL'), nullable=True)
    app_slug = Column(String(50), index=True, nullable=False)  # Clé de rattachement principale
    app_version = Column(String(50))  # Version de l'app au moment du backup
    
    # Métadonnées du backup
    total_items = Column(Integer, default=0)
    total_preferences = Column(Integer, default=0)
    total_files = Column(Integer, default=0)
    total_size_bytes = Column(BigInteger, default=0)
    checksum = Column(String(64))  # SHA-256 du fichier ZIP original
    format_version = Column(String(20))
    total_tables = Column(Integer, default=0)
    total_rows = Column(Integer, default=0)
    includes_vaultwarden_snapshot = Column(Boolean, default=False)
    includes_secret_bundle = Column(Boolean, default=False)
    restore_requires_offline = Column(Boolean, default=False)
    
    # Stockage
    # Nullable: la ligne est créée AVANT le téléchargement (status=pending),
    # le storage_path est rempli une fois le ZIP écrit sur disque.
    storage_path = Column(String(500), nullable=True)
    encrypted_path = Column(String(500))  # Chemin du fichier chiffré (si exporté)
    is_encrypted = Column(Boolean, default=False)

    # Cycle de vie / progression (migration 024)
    status = Column(String(20), nullable=False, default="success")
    # Valeurs: pending|running|success|failed|timeout
    started_at = Column(DateTime, nullable=True)
    completed_at = Column(DateTime, nullable=True)
    duration_seconds = Column(Integer, nullable=True)
    progress_step = Column(String(40), default="done")
    # Valeurs: queued|create|downloading|storing|done
    progress_percent = Column(Integer, default=100)
    error_message = Column(Text, nullable=True)

    # Traçabilité
    created_by = Column(String(100))  # Username ou service_account
    created_by_type = Column(String(20), default="app")  # 'app', 'user', 'scheduler'
    created_at = Column(DateTime, default=utcnow, index=True)
    description = Column(Text)
    
    # Relation
    application = relationship("Application", back_populates="backups")
    
    def __repr__(self):
        return f"<AppBackup {self.backup_id} for {self.app_slug}>"


class HubSnapshot(Base):
    """Snapshot complet du Hub (PostgreSQL + fichiers + backups apps + config Docker)"""
    __tablename__ = "hub_snapshots"

    id = Column(Integer, primary_key=True, index=True)
    snapshot_id = Column(String(36), unique=True, index=True, nullable=False)
    status = Column(String(20), nullable=False, default="pending")
    progress_percent = Column(Integer, default=0)
    progress_step = Column(String(40), default="queued")
    s3_bucket = Column(String(255))
    s3_key = Column(String(500))
    local_path = Column(String(1000))
    total_size_bytes = Column(BigInteger, default=0)
    checksum_sha256 = Column(String(64))
    manifest = Column(JSON, default={})
    include_pg_dump = Column(Boolean, default=True)
    include_files = Column(Boolean, default=True)
    include_app_backups = Column(Boolean, default=True)
    include_docker_config = Column(Boolean, default=True)
    include_apps_code = Column(Boolean, default=True)
    pg_dump_size_bytes = Column(BigInteger, default=0)
    apps_count = Column(Integer, default=0)
    apps_succeeded = Column(Integer, default=0)
    apps_failed = Column(Integer, default=0)
    error_message = Column(Text)
    retention_policy = Column(JSON, default={})
    created_by = Column(String(100))
    created_at = Column(DateTime, default=utcnow, index=True)
    completed_at = Column(DateTime)
    expires_at = Column(DateTime)

    def __repr__(self):
        return f"<HubSnapshot {self.snapshot_id}>"


class UserMessage(Base):
    """
    Messages envoyés aux utilisateurs (par les admins, le système ou les apps via M2M).
    Supporte les messages ciblés (un ou plusieurs users) et les broadcasts (tous les users).
    """
    __tablename__ = "user_messages"
    
    id = Column(Integer, primary_key=True, index=True)
    
    # Expéditeur
    sender_type = Column(String(20), nullable=False)  # "admin", "system", "app"
    sender_id = Column(Integer, nullable=True)  # user_id admin OU service_account_id
    sender_app_slug = Column(String(50), index=True, nullable=True)  # Slug de l'app source (M2M)
    
    # Destinataire
    target_type = Column(String(20), nullable=False)  # "user", "broadcast"
    target_user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=True, index=True)
    target_username = Column(String(150), nullable=True, index=True)  # Username résolu (pour sync NotifCenter)
    
    # Contenu
    priority = Column(String(20), nullable=False, default="info", index=True)  # "info", "warning", "urgent"
    title = Column(String(200), nullable=False)
    body = Column(Text, nullable=True)
    action_url = Column(String(500), nullable=True)  # Lien cliquable (ex: ouvrir un ticket)
    action_label = Column(String(100), nullable=True)  # Texte du bouton d'action
    
    # Expiration
    expires_at = Column(DateTime, nullable=True)  # NULL = pas d'expiration
    
    # Envoi differe (NULL = envoi immediat)
    scheduled_at = Column(DateTime, nullable=True)
    
    # Horodatage
    created_at = Column(DateTime, default=utcnow, index=True)
    
    # Cycle de vie (soft-delete admin) — "expired" reste calculé via expires_at
    status = Column(String(20), nullable=False, default="active")  # "active" | "archived"
    archived_at = Column(DateTime, nullable=True)
    
    # Compteurs agrégés cachés (perf admin) — maintenus par le code applicatif
    delivered_count = Column(Integer, nullable=False, default=0)
    read_count = Column(Integer, nullable=False, default=0)
    click_count = Column(Integer, nullable=False, default=0)
    total_targets = Column(Integer, nullable=False, default=0)
    
    # Renvoi (resend)
    is_resend = Column(Boolean, default=False)
    original_message_id = Column(Integer, ForeignKey('user_messages.id', ondelete='SET NULL'), nullable=True)
    
    # Relations
    target_user = relationship("User", foreign_keys=[target_user_id], lazy="raise")
    read_receipts = relationship("MessageReadReceipt", back_populates="message", cascade="all, delete-orphan", lazy="raise")
    
    def __repr__(self):
        return f"<UserMessage {self.id} [{self.priority}] '{self.title[:30]}'>"


class MessageReadReceipt(Base):
    """Accusé de lecture d'un message par un utilisateur"""
    __tablename__ = "message_read_receipts"
    # Unicité (message_id, user_id) : un receipt par paire. Sans elle, des
    # courses (read + read-all concurrents) créaient des doublons → crash
    # scalar_one_or_none() sur /read (incident 09/11/2026). Index nommé unique
    # pour que la migration 064 (CREATE UNIQUE INDEX IF NOT EXISTS même nom)
    # soit un no-op sur les installs neuves et répare les installs existantes.
    __table_args__ = (
        Index('uq_message_read_receipts_message_user', 'message_id', 'user_id', unique=True),
    )
    
    id = Column(Integer, primary_key=True, index=True)
    message_id = Column(Integer, ForeignKey('user_messages.id', ondelete='CASCADE'), nullable=False)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    # read_at est nullable : un receipt peut exister pour tracker la livraison sans lecture
    read_at = Column(DateTime, nullable=True)
    delivered_at = Column(DateTime, nullable=True)  # Push SSE ou GET /me
    clicked_at = Column(DateTime, nullable=True)    # Clic sur action_url
    # Suppression côté destinataire (console notifications unifiée) :
    # masqué par l'utilisateur, reste visible pour l'admin
    hidden_at = Column(DateTime, nullable=True)

    # Relations
    message = relationship("UserMessage", back_populates="read_receipts")
    user = relationship("User", lazy="raise")
    
    def __repr__(self):
        return f"<MessageReadReceipt msg={self.message_id} user={self.user_id}>"


class MessageTemplate(Base):
    """Templates de messages reutilisables (geres par les admins)"""
    __tablename__ = "message_templates"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(255), nullable=False, unique=True)
    title_template = Column(String(500), nullable=True)
    body_template = Column(Text, nullable=True)
    default_priority = Column(String(20), nullable=False, default="info")
    default_target_type = Column(String(20), nullable=False, default="broadcast")
    default_expiry_hours = Column(Integer, nullable=True)
    default_action_url = Column(String(500), nullable=True)
    default_action_label = Column(String(100), nullable=True)
    created_by = Column(String(150), nullable=True)
    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)

    def __repr__(self):
        return f"<MessageTemplate {self.id} '{self.name}'>"


class AppSetting(Base):
    """Paramètre applicatif clé-valeur, modifiable à chaud par les admins"""
    __tablename__ = "app_settings"

    key = Column(String(100), primary_key=True)
    value = Column(Text, nullable=False)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)
    updated_by_id = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'), nullable=True)

    updated_by = relationship("User", foreign_keys=[updated_by_id], lazy="raise")

    def __repr__(self):
        return f"<AppSetting {self.key}={self.value}>"


class AccountRequest(Base):
    """Demande de création de compte par un utilisateur non inscrit"""
    __tablename__ = "account_requests"
    
    id = Column(Integer, primary_key=True, index=True)
    first_name = Column(String(100), nullable=False)
    last_name = Column(String(100), nullable=False)
    username = Column(String(50), nullable=False, index=True)
    email = Column(String(100), nullable=True)
    hashed_password = Column(String(255), nullable=False)
    status = Column(String(20), nullable=False, default="pending", index=True)  # pending, approved, rejected
    rejection_reason = Column(String(500), nullable=True)
    reviewed_by_id = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'), nullable=True)
    reviewed_at = Column(DateTime, nullable=True)
    polling_token = Column(String(64), nullable=False, index=True)
    auto_login_token = Column(String(64), nullable=True, index=True)
    created_at = Column(DateTime, default=utcnow)
    
    # Relations
    reviewed_by = relationship("User", foreign_keys=[reviewed_by_id], lazy="raise")
    
    def __repr__(self):
        return f"<AccountRequest {self.username} [{self.status}]>"


class PortAllocation(Base):
    """Allocation de ports attribuée par le Hub à une application (pré-vol).

    Clé d'idempotence : (app_slug, host). La détection de collision est scopée
    par host car deux apps sur des machines différentes peuvent réutiliser le
    même port.
    """
    __tablename__ = "port_allocations"
    __table_args__ = (
        UniqueConstraint('app_slug', 'host', name='uq_port_allocations_slug_host'),
    )

    id = Column(Integer, primary_key=True, index=True)
    app_slug = Column(String(50), index=True, nullable=False)
    host = Column(String(255), nullable=False, default="")
    api_port = Column(Integer, nullable=False)
    frontend_port = Column(Integer, nullable=False)
    frontend_https_port = Column(Integer, nullable=False)
    # Sous-réseau Docker de l'app (ex: 10.50.0.0/24). NULL pour les allocations
    # antérieures à l'introduction du pool — rempli paresseusement au prochain
    # appel d'allocation de l'app.
    subnet = Column(String(30), nullable=True)
    allocated_at = Column(DateTime, default=utcnow)


class WorkshopOperation(Base):
    """Opération atelier (create|update|ship|remove) pilotée depuis l'UI.

    Lien par app_slug (pas de FK, cohérent avec PortAllocation).
    Une opération à la fois globalement (lock asyncio dans workshop_service).
    """

    __tablename__ = "workshop_operations"

    id = Column(Integer, primary_key=True, index=True)
    app_slug = Column(String(50), index=True, nullable=False)
    operation = Column(String(16), nullable=False)  # create|update|ship|remove
    status = Column(String(16), default="pending", nullable=False)  # pending|running|success|failed
    current_step = Column(String(50), nullable=True)
    logs = Column(Text, default="")
    triggered_by = Column(String(100), nullable=True)
    started_at = Column(DateTime, default=utcnow)
    finished_at = Column(DateTime, nullable=True)


# Les 12 états qu'un job du moteur de mise à jour de l'hôte peut porter
# (hubctl_cli/engine_journal.py et engine_tx.py). Tout job est soit terminal
# (verdict rendu : la ligne du miroir ne bouge plus), soit non terminal (dans
# la file, en exécution ou en attente : approbation, étape hôte, reprise).
# Ces tuples vivent ici, à côté de la colonne `UpdateJob.state` qu'ils
# décrivent, pour n'avoir qu'un seul point d'import (`from app.models import
# UpdateJob, TERMINAL_STATES`) : models.py n'importe que database, donc aucun
# risque d'import circulaire.
# NB : ACTIVE_STATES désigne « non terminal » (même lecture que
# `GET /jobs?active=1` du démon), un sens PLUS LARGE que la constante homonyme
# du moteur (`preparing`, `running`, `rolling_back` : jobs en exécution, qui
# sert à la reprise après coupure).
TERMINAL_STATES = ("succeeded", "failed", "rolled_back", "rollback_failed", "cancelled")
ACTIVE_STATES = (
    "queued",
    "preparing",
    "awaiting_approval",
    "blocked_host_step",
    "running",
    "rolling_back",
    "interrupted",
)


class UpdateJob(Base):
    """Miroir d'un job du moteur de mise à jour de l'hôte (système de mise à
    jour, spec 2026-12-06 § 14).

    La source de vérité d'un job est le journal de l'hôte (`job.json`), jamais
    cette table : la tâche de fond `update_jobs_mirror` y recopie chaque vue du
    démon, l'UI ne lit que le Hub. Une ligne par job du moteur — l'identifiant
    est le sien (`AAAAMMJJ-HHMMSS-<kind>-<sujet>-<4 hex>`), pas une FK : le
    sujet est un slug d'app ou « hub ».
    `kind`, `subject`, `state` sont les seules colonnes obligatoires (toujours
    connues d'un job) ; les horodatages sont ceux du moteur, jamais l'horloge
    du Hub.
    """

    __tablename__ = "update_jobs"

    id = Column(String(80), primary_key=True)  # identifiant du moteur, 75 caractères au plus (22 + kind + slug de 50)
    kind = Column(String(10), nullable=False)  # app|hub
    subject = Column(String(100), index=True, nullable=False)  # slug de l'app, « hub » pour le Hub
    state = Column(String(24), index=True, nullable=False)  # cf. TERMINAL_STATES / ACTIVE_STATES
    step = Column(String(32), nullable=True)  # identity|prechecks|fetch|…|switch|rollback|install_finalize
    plan = Column(JSON, nullable=True)  # plan soumis à approbation (versions, .env, étapes hôte)
    verdict = Column(JSON, nullable=True)  # reason, remedy, warnings…
    versions = Column(JSON, nullable=True)  # {"from": …, "to": …}
    timings = Column(JSON, nullable=True)  # durées par étape
    mode = Column(String(16), nullable=True)  # request.mode : update|install
    origin = Column(String(16), nullable=True)  # ui|cli — qui a déclenché le job
    triggered_by = Column(String(100), nullable=True)  # username admin (origine ui)
    # Défaut posé côté serveur, donc identique que la table vienne de create_all
    # ou de la migration 074 : un INSERT SQL nu peut omettre la colonne.
    switch_started = Column(Boolean, nullable=False, default=False, server_default="false")
    created_at = Column(DateTime, nullable=True)
    updated_at = Column(DateTime, nullable=True)
    started_at = Column(DateTime, nullable=True)
    finished_at = Column(DateTime, nullable=True)
    # Livraison 4 (tâche 2) — posées en bout de modèle car ajoutées par ALTER
    # (migration 077) : SQLite n'insère une colonne qu'en bout de table, une
    # base migrée et une base neuve (`create_all`) doivent être ordonnées
    # pareil.
    # `notified` : verdict (ou entrée dans blocked_host_step) déjà notifié aux
    # admins — une seule notification par job, drapeau posé par le miroir à
    # la transition. Défaut côté serveur (même motif que switch_started) :
    # identique que la table vienne de create_all ou des migrations 074 + 077.
    notified = Column(Boolean, nullable=False, default=False, server_default="false")
    # Chemin du manifeste du point de restauration, tel que le moteur le
    # rend ; le retour manuel (tâche 3) le lit.
    restore_point = Column(Text, nullable=True)
    rollback_tags = Column(JSON, nullable=True)  # étiquettes des images conservées

    def __repr__(self):
        return f"<UpdateJob {self.id} state='{self.state}'>"


class M2MHealState(Base):
    """État persistant des impasses M2M (spec 2026-12-06, § 6.2) : une ligne par app.

    Alimenté par chaque refus « jeton absent » de la porte de ré-inscription
    (POST /api/apps/register), évalué par la tâche périodique d'auto-réparation
    des identifiants orphelins. La ligne est effacée dès qu'un jeton est émis
    pour le compte propriétaire postérieurement à `orphan_since` (résolution) :
    état reconstitué par les refus, jamais restauré — il n'entre pas dans les
    sauvegardes d'environnement.
    """

    __tablename__ = "m2m_heal_state"

    app_slug = Column(String(50), ForeignKey("applications.slug", ondelete="CASCADE"), primary_key=True)
    refusals = Column(Integer, nullable=False, default=0)
    orphan_since = Column(DateTime, nullable=True)  # premier refus non résolu
    last_refusal_at = Column(DateTime, nullable=True)
    last_refusal_ip = Column(String(45), nullable=True)
    last_heal_at = Column(DateTime, nullable=True)
    heal_times = Column(Text, nullable=False, default="[]")  # JSON : horodatages ISO des réparations sur 24 h glissantes
    gave_up_at = Column(DateTime, nullable=True)  # abandon après dépassement des garde-fous de fréquence
    last_error = Column(String(64), nullable=True)
    # Secret régénéré, sous forme chiffrée, en attente de poussée vers l'app
    pending_secret_enc = Column(Text, nullable=True)
    pending_since = Column(DateTime, nullable=True)

    def __repr__(self):
        return f"<M2MHealState {self.app_slug} refusals={self.refusals}>"


class AppDependency(Base):
    """Dépendance déclarée entre deux apps (M2M).

    Pilote : (1) les suggestions de groupe atelier côté hubctl (lecture disque
    du depends.yaml), (2) l'affichage dashboard avec last_sync_at.

    Clé d'idempotence : (source_slug, target_slug). Les slugs sont stockés
    en String (pas de FK vers applications.id) car l'app cible peut ne pas
    être encore enregistrée au moment du register().
    """
    __tablename__ = "app_dependencies"
    __table_args__ = (
        UniqueConstraint('source_slug', 'target_slug', name='uq_app_dep_pair'),
    )

    id = Column(Integer, primary_key=True, index=True)
    source_slug = Column(String(100), index=True, nullable=False)
    target_slug = Column(String(100), index=True, nullable=False)
    note = Column(Text, nullable=True)
    declared_at = Column(DateTime, default=utcnow)
    last_sync_at = Column(DateTime, nullable=True)


class OutboxMessage(Base):
    """Message en attente de livraison différée (Transactional Outbox)."""
    __tablename__ = "outbox"

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    target_url = Column(Text, nullable=False)
    target_slug = Column(String(100), nullable=True)
    method = Column(String(10), nullable=False, default="POST")
    headers = Column(JSON, default={})
    payload = Column(JSON, nullable=True)
    auth_context = Column(JSON, nullable=True)
    status = Column(String(20), nullable=False, default="pending")
    created_at = Column(DateTime, default=utcnow)
    scheduled_at = Column(DateTime, default=utcnow)
    next_retry_at = Column(DateTime, nullable=True, default=utcnow)
    retry_count = Column(Integer, default=0)
    max_retries = Column(Integer, default=10)
    last_error = Column(Text, nullable=True)
    delivered_at = Column(DateTime, nullable=True)

    def __repr__(self):
        slug = self.target_slug or self.target_url
        return f"<OutboxMessage(id={self.id}, target='{slug}', status='{self.status}')>"


# ============================================================
# OIDC Provider - Bridge OIDC pour apps externes (Vikunja, etc.)
# ============================================================

class OAuthClient(Base):
    """Client OIDC : apps externe qui consomme le SSO HUB via OIDC (ex: Vikunja)."""
    __tablename__ = "oauth_clients"

    id = Column(Integer, primary_key=True, index=True)
    client_id = Column(String(100), unique=True, index=True, nullable=False)
    client_secret_hash = Column(String(255), nullable=False)
    name = Column(String(100), nullable=False)
    redirect_uris = Column(JSON, nullable=False, default=list)  # ["https://.../cb"]
    scopes = Column(JSON, nullable=False, default=lambda: ["openid", "profile", "email"])
    is_active = Column(Boolean, default=True)
    auto_approve = Column(Boolean, default=True)
    backchannel_logout_uri = Column(String(500), nullable=True)
    app_id = Column(Integer, ForeignKey('applications.id', ondelete='SET NULL'), nullable=True)
    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)

    # Relations (lazy='raise' pour async)
    application = relationship("Application", lazy="raise")

    # --- Methods required by OIDC flow ---
    def check_client_secret(self, plain_secret: str) -> bool:
        from app.auth import verify_password
        return verify_password(plain_secret, self.client_secret_hash)

    def check_redirect_uri(self, uri: str) -> bool:
        return uri in (self.redirect_uris or [])

    def get_allowed_scopes(self, requested: list) -> list:
        allowed = set(self.scopes or [])
        return [s for s in (requested or []) if s in allowed]

    @staticmethod
    def generate_client_id() -> str:
        return f"oc_{secrets.token_hex(16)}"

    @staticmethod
    def generate_client_secret() -> str:
        return secrets.token_urlsafe(32)

    def __repr__(self):
        return f"<OAuthClient {self.client_id}>"


class OAuthAuthorizationCode(Base):
    """Code OIDC one-shot émis par /oidc/launch, échangé à /oidc/token."""
    __tablename__ = "oauth_authorization_codes"

    id = Column(Integer, primary_key=True, index=True)
    code_hash = Column(String(100), unique=True, index=True, nullable=False)
    client_id = Column(String(100), ForeignKey('oauth_clients.client_id', ondelete='CASCADE'), nullable=False)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    redirect_uri = Column(String(500), nullable=False)
    scope = Column(String(200), nullable=False)
    code_challenge = Column(String(200), nullable=True)
    code_challenge_method = Column(String(10), nullable=True)
    nonce = Column(String(100), nullable=True)
    expires_at = Column(DateTime, nullable=False, index=True)  # purge périodique (mig 067)
    used_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=utcnow)

    client = relationship("OAuthClient", lazy="raise")
    user = relationship("User", lazy="raise")

    @property
    def is_expired(self) -> bool:
        return self.expires_at <= utcnow()

    @property
    def is_used(self) -> bool:
        return self.used_at is not None

    def __repr__(self):
        return f"<OAuthAuthorizationCode {self.client_id} user={self.user_id}>"


class OAuthRefreshToken(Base):
    """Refresh token OIDC persistant et révocable (mirroir apps hub)."""
    __tablename__ = "oauth_refresh_tokens"

    id = Column(Integer, primary_key=True, index=True)
    token_hash = Column(String(100), unique=True, index=True, nullable=False)
    client_id = Column(String(100), ForeignKey('oauth_clients.client_id', ondelete='CASCADE'), nullable=False)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    scope = Column(String(200), nullable=False)
    expires_at = Column(DateTime, nullable=True, index=True)  # NULL = pas d'expiration ; index purge (mig 067)
    revoked_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=utcnow)

    client = relationship("OAuthClient", lazy="raise")
    user = relationship("User", lazy="raise")

    @property
    def is_valid(self) -> bool:
        if self.revoked_at is not None:
            return False
        if self.expires_at is not None and self.expires_at <= utcnow():
            return False
        return True

    def __repr__(self):
        return f"<OAuthRefreshToken {self.client_id} user={self.user_id} valid={self.is_valid}>"


class GithubRepoCache(Base):
    """Cache persistant des repos GitHub accessibles au PAT configuré.

    Peuplé par POST /api/apps/github/repos/refresh (upsert par repo_id).
    Lu par GET /api/apps/github/repos (zéro appel GitHub).
    """

    __tablename__ = "github_repo_cache"

    id = Column(Integer, primary_key=True)
    repo_id = Column(BigInteger, unique=True, index=True, nullable=False)
    name = Column(String(255), nullable=False)
    full_name = Column(String(512), nullable=False, index=True)
    owner = Column(String(255), nullable=False, index=True)
    html_url = Column(String(1024), nullable=False)
    clone_url = Column(String(1024), nullable=False)
    description = Column(Text, nullable=True)
    default_branch = Column(String(255), nullable=True)
    fork = Column(Boolean, default=False, nullable=False)
    archived = Column(Boolean, default=False, nullable=False)
    private = Column(Boolean, default=False, nullable=False)
    updated_at_github = Column(DateTime, nullable=True)
    fetched_at = Column(DateTime, server_default=func.now(), nullable=False)

    # Certificat hub-app.yaml (spec 2026-11-16) : None = inconnu (jamais
    # vérifié ou GitHub raw injoignable) — inconnu ≠ non certifié.
    manifest_valid = Column(Boolean, nullable=True)
    manifest_checked_at = Column(DateTime, nullable=True)
    manifest_reason = Column(String(64), nullable=True)
    manifest_name = Column(String(255), nullable=True)
    manifest_slug = Column(String(255), nullable=True)


class UserWorkshopAccess(Base):
    """Accès atelier par utilisateur : (user, app de base) -> voit {slug}-ws.

    L'activation référence TOUJOURS l'app de base (jamais la -ws) : elle
    survit à la suppression/recréation de l'atelier. Évaluée à la lecture
    (get_apps_with_roles_and_workshops) — aucune matérialisation vers l'app -ws.
    """
    __tablename__ = "user_workshop_access"
    __table_args__ = (
        UniqueConstraint("user_id", "app_id", name="uq_user_workshop_access_user_app"),
    )

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    app_id = Column(Integer, ForeignKey('applications.id', ondelete='CASCADE'), nullable=False)
    created_at = Column(DateTime, default=utcnow)

    user = relationship("User", back_populates="workshop_access_links")
    application = relationship("Application", back_populates="workshop_access")

    def __repr__(self):
        return f"<UserWorkshopAccess user={self.user_id} app={self.app_id}>"


class RoutedService(Base):
    """Chantier B — service tiers (hors parc) routé par nom.

    dns_name est un FQDN libre : s'il termine par la zone DNS du hub
    (<hub_dns_zone>) il est aussi publié en enregistrement A (vers hub_host) ;
    sinon seul le vhost SNI est généré (nom déjà résoluble publiquement).
    Rend visible dans la vue admin « Accès & routage » les services tiers
    routés par nom ; remplace les vhosts nginx codés en dur historiques.
    """
    __tablename__ = "routed_service"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(100), nullable=False)
    dns_name = Column(String(255), unique=True, nullable=False)  # FQDN libre
    target_url = Column(String(512), nullable=False)
    is_enabled = Column(Boolean, default=True, nullable=False)
    created_at = Column(DateTime, default=utcnow)

    def __repr__(self):
        return f"<RoutedService {self.dns_name} -> {self.target_url}>"
