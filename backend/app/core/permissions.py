"""Declarative permission specification, evaluation port, and adapters.

Provides a decoupled authorization layer where business services declare their
expected permissions via `PermissionSpec` (`must_have`, `any_of`, `may_have`)
and evaluate them through the `IPermissionChecker` protocol without coupling to
underlying RBAC storage details.
"""

from __future__ import annotations

import uuid
from abc import ABC, abstractmethod
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import StrEnum
from typing import Protocol

from fastapi import Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db


class Permission(StrEnum):
    """Canonical permission identifiers used across fandom channels and moderation."""

    VIEW_CHANNEL = "VIEW_CHANNEL"
    READ_MESSAGES = "READ_MESSAGES"
    SEND_MESSAGES = "SEND_MESSAGES"
    SEND_ANNOUNCEMENT = "SEND_ANNOUNCEMENT"
    ATTACH_FILES = "ATTACH_FILES"
    EMBED_LINKS = "EMBED_LINKS"
    MODERATE_CHAT = "MODERATE_CHAT"
    BYPASS_SLOWMODE = "BYPASS_SLOWMODE"
    MANAGE_CHANNELS = "MANAGE_CHANNELS"
    MANAGE_ROLES = "MANAGE_ROLES"
    MUTE_MEMBERS = "MUTE_MEMBERS"
    KICK_MEMBERS = "KICK_MEMBERS"
    BAN_MEMBERS = "BAN_MEMBERS"
    APPROVE_JOIN = "APPROVE_JOIN"
    CREATE_INVITE = "CREATE_INVITE"
    VOICE_CONNECT = "VOICE_CONNECT"
    VOICE_SPEAK = "VOICE_SPEAK"
    ADMINISTRATOR = "ADMINISTRATOR"


ALL_PERMISSIONS_SET: frozenset[Permission] = frozenset(Permission)


@dataclass(frozen=True)
class PermissionSpec:
    """Declarative specification of permissions expected by a business operation.

    Attributes:
        must_have: Permissions that must all be granted for the operation to proceed.
        any_of: Permissions where at least one must be granted (if non-empty).
        may_have: Optional permissions inspected by the operation to enable extra capabilities.
    """

    must_have: frozenset[Permission] = field(default_factory=frozenset)
    any_of: frozenset[Permission] = field(default_factory=frozenset)
    may_have: frozenset[Permission] = field(default_factory=frozenset)

    @classmethod
    def of(
        cls,
        must_have: Iterable[Permission] | None = None,
        any_of: Iterable[Permission] | None = None,
        may_have: Iterable[Permission] | None = None,
    ) -> PermissionSpec:
        """Constructs a `PermissionSpec` from any iterable collections of permissions.

        Args:
            must_have: Mandatory permissions required simultaneously.
            any_of: Alternative permissions where at least one is required.
            may_have: Optional permissions evaluated for conditional branching.

        Returns:
            PermissionSpec: Immutable permission specification instance.
        """
        return cls(
            must_have=frozenset(must_have or ()),
            any_of=frozenset(any_of or ()),
            may_have=frozenset(may_have or ()),
        )


@dataclass(frozen=True)
class PermissionEvaluation:
    """Result of verifying a user's permissions against a `PermissionSpec`.

    Attributes:
        granted: Effective set of permissions granted to the user in the target context.
    """

    granted: frozenset[Permission]

    def has(self, permission: Permission) -> bool:
        """Checks whether a single permission is granted.

        Args:
            permission: The permission identifier to check.

        Returns:
            bool: True if granted, False otherwise.
        """
        return permission in self.granted

    def has_all(self, *permissions: Permission) -> bool:
        """Checks whether all specified permissions are granted.

        Args:
            *permissions: Variable number of permission identifiers.

        Returns:
            bool: True if every specified permission is granted.
        """
        return all(p in self.granted for p in permissions)

    def has_any(self, *permissions: Permission) -> bool:
        """Checks whether at least one of the specified permissions is granted.

        Args:
            *permissions: Variable number of permission identifiers.

        Returns:
            bool: True if at least one specified permission is granted.
        """
        return any(p in self.granted for p in permissions)

    def to_sorted_list(self) -> list[str]:
        """Serializes granted permissions into a deterministic list of strings.

        Returns:
            list[str]: Sorted list of permission string values.
        """
        return sorted(p.value for p in self.granted)


class IPermissionChecker(Protocol):
    """Port interface for resolving and verifying fandom/channel permissions."""

    async def resolve_permissions(
        self,
        user_id: uuid.UUID,
        fandom_id: uuid.UUID,
        channel_id: uuid.UUID | None = None,
    ) -> set[Permission]:
        """Resolves the effective set of permissions for a user in a fandom/channel."""
        ...

    async def verify(
        self,
        user_id: uuid.UUID,
        fandom_id: uuid.UUID,
        channel_id: uuid.UUID | None,
        spec: PermissionSpec,
        error_detail: str | None = None,
    ) -> PermissionEvaluation:
        """Verifies that a user's effective permissions satisfy `spec`."""
        ...


class BasePermissionChecker(ABC):
    """Abstract base checker implementing uniform `PermissionSpec` verification logic."""

    @abstractmethod
    async def resolve_permissions(
        self,
        user_id: uuid.UUID,
        fandom_id: uuid.UUID,
        channel_id: uuid.UUID | None = None,
    ) -> set[Permission]:
        """Resolves raw permissions for the given user, fandom, and optional channel."""

    async def verify(
        self,
        user_id: uuid.UUID,
        fandom_id: uuid.UUID,
        channel_id: uuid.UUID | None,
        spec: PermissionSpec,
        error_detail: str | None = None,
    ) -> PermissionEvaluation:
        """Evaluates `spec` against resolved permissions and raises 403 on violation.

        Args:
            user_id: Target user UUID.
            fandom_id: Target fandom UUID.
            channel_id: Optional target channel UUID.
            spec: Declarative permission requirements.
            error_detail: Custom Vietnamese error message if verification fails.

        Returns:
            PermissionEvaluation: Resolved capability context for downstream logic.

        Raises:
            HTTPException: 403 Forbidden if `must_have` or `any_of` constraints fail.
        """
        raw_permissions = await self.resolve_permissions(
            user_id=user_id,
            fandom_id=fandom_id,
            channel_id=channel_id,
        )
        effective: frozenset[Permission] = (
            ALL_PERMISSIONS_SET
            if Permission.ADMINISTRATOR in raw_permissions
            else frozenset(raw_permissions)
        )

        if spec.must_have and not spec.must_have.issubset(effective):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=error_detail or "Bạn không có quyền thực hiện thao tác này trên kênh.",
            )

        if spec.any_of and effective.isdisjoint(spec.any_of):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=error_detail or "Bạn không có đủ quyền hạn yêu cầu để thực hiện thao tác này.",
            )

        return PermissionEvaluation(granted=effective)


class MockPermissionChecker(BasePermissionChecker):
    """In-memory permission checker for unit and integration testing."""

    def __init__(
        self,
        granted: Iterable[Permission] | None = None,
        per_channel_granted: dict[uuid.UUID, set[Permission]] | None = None,
    ) -> None:
        """Initializes the mock checker with static or per-channel permission sets.

        Args:
            granted: Default permissions granted across all queries.
            per_channel_granted: Optional overrides keyed by `channel_id`.
        """
        self._granted: set[Permission] = set(granted or ())
        self._per_channel: dict[uuid.UUID, set[Permission]] = per_channel_granted or {}

    async def resolve_permissions(
        self,
        user_id: uuid.UUID,
        fandom_id: uuid.UUID,
        channel_id: uuid.UUID | None = None,
    ) -> set[Permission]:
        """Returns the configured mock permissions without database access."""
        if channel_id and channel_id in self._per_channel:
            base = set(self._per_channel[channel_id])
        else:
            base = set(self._granted)

        if Permission.ADMINISTRATOR in base:
            return set(ALL_PERMISSIONS_SET)
        return base


class DefaultMembershipPermissionAdapter(BasePermissionChecker):
    """Permission adapter backed by Redis Bitmask RBAC Cache with PostgreSQL fallback.

    Stores per-(fandom, user) bitmask snapshots (`rbac:perm:{fandom_id}:{user_id}`)
    and per-channel governance snapshots (`rbac:chan:{fandom_id}:{channel_id}`) in
    Redis so hot-path permission checks execute in O(1) without hitting PostgreSQL.
    """

    PERM_CACHE_TTL_SECONDS: int = 900
    CHAN_CACHE_TTL_SECONDS: int = 900

    def __init__(self, db: AsyncSession, redis: object | None = None) -> None:
        """Initializes the adapter with an active database session and optional Redis client.

        Args:
            db: SQLAlchemy asynchronous session.
            redis: Optional asynchronous Redis client for bitmask caching.
        """
        self._db = db
        self._redis = redis

    @staticmethod
    def member_cache_key(fandom_id: uuid.UUID, user_id: uuid.UUID) -> str:
        """Returns the canonical Redis key for a member's fandom permission bitmask."""
        return f"rbac:perm:{fandom_id}:{user_id}"

    @staticmethod
    def channel_cache_key(fandom_id: uuid.UUID, channel_id: uuid.UUID) -> str:
        """Returns the canonical Redis key for a channel's permission governance metadata."""
        return f"rbac:chan:{fandom_id}:{channel_id}"

    async def _get_cached_json(self, key: str) -> dict | None:
        if self._redis is None:
            return None
        try:
            import json

            raw = await self._redis.get(key)
            if not raw:
                return None
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else None
        except Exception:
            return None

    async def _set_cached_json(self, key: str, payload: dict, ttl_seconds: int) -> None:
        if self._redis is None:
            return
        try:
            import json

            effective_ttl = max(1, int(ttl_seconds))
            await self._redis.set(key, json.dumps(payload), ex=effective_ttl)
        except Exception:
            pass

    async def _load_member_snapshot(
        self,
        user_id: uuid.UUID,
        fandom_id: uuid.UUID,
        now: datetime,
    ) -> dict:
        """Loads member bitmask & role snapshot from Redis, falling back to PostgreSQL on miss."""
        cache_key = self.member_cache_key(fandom_id, user_id)
        cached = await self._get_cached_json(cache_key)
        if cached is not None:
            return cached

        from app.modules.fandom.models import Fandom, FandomMember
        from app.modules.rbac.models import MemberRole, MembershipPerkBit, Role
        from sqlalchemy import or_

        fandom_res = await self._db.execute(
            select(Fandom).where(Fandom.id == fandom_id)
        )
        fandom = fandom_res.scalar_one_or_none()
        if not fandom:
            snapshot = {"exists": False}
            await self._set_cached_json(cache_key, snapshot, 60)
            return snapshot

        if fandom.owner_id == user_id:
            snapshot = {
                "exists": True,
                "is_owner": True,
                "is_member": True,
                "status": "ACTIVE",
                "muted_until_ts": None,
                "combined_bitmask": 0,
                "role_ids": [],
                "membership_tiers": [],
            }
            await self._set_cached_json(cache_key, snapshot, self.PERM_CACHE_TTL_SECONDS)
            return snapshot

        member_res = await self._db.execute(
            select(FandomMember).where(
                FandomMember.fandom_id == fandom_id,
                FandomMember.user_id == user_id,
            )
        )
        member = member_res.scalar_one_or_none()
        if not member:
            snapshot = {"exists": True, "is_owner": False, "is_member": False}
            await self._set_cached_json(cache_key, snapshot, 120)
            return snapshot

        ttl = self.PERM_CACHE_TTL_SECONDS
        muted_until_ts: float | None = None
        if member.muted_until is not None:
            muted_dt = (
                member.muted_until
                if member.muted_until.tzinfo is not None
                else member.muted_until.replace(tzinfo=timezone.utc)
            )
            muted_until_ts = muted_dt.timestamp()
            remaining_mute = int((muted_dt - now).total_seconds())
            if 0 < remaining_mute < ttl:
                ttl = remaining_mute

        if member.status == "BANNED":
            snapshot = {
                "exists": True,
                "is_owner": False,
                "is_member": True,
                "status": "BANNED",
                "muted_until_ts": muted_until_ts,
                "combined_bitmask": 0,
                "role_ids": [],
                "membership_tiers": [],
            }
            await self._set_cached_json(cache_key, snapshot, ttl)
            return snapshot

        role_res = await self._db.execute(
            select(Role, MemberRole.expires_at)
            .join(MemberRole, MemberRole.role_id == Role.id)
            .where(
                MemberRole.fandom_id == fandom_id,
                MemberRole.user_id == user_id,
                or_(MemberRole.expires_at.is_(None), MemberRole.expires_at > now),
            )
        )
        rows = role_res.all()

        combined_bitmask = 0
        role_ids: list[str] = []
        membership_tiers: list[dict[str, int]] = []
        for r, expires_at in rows:
            combined_bitmask |= int(r.permissions_bitmask or 0)
            role_ids.append(str(r.id))
            if r.is_membership_tier:
                perks = int(
                    r.membership_perks_bitmask
                    if r.membership_perks_bitmask is not None
                    else MembershipPerkBit.DEFAULT_TIER_PERKS
                )
                membership_tiers.append(
                    {
                        "tier_level": int(r.tier_level or 1),
                        "perks_bitmask": perks,
                    }
                )
            if expires_at is not None:
                exp_dt = (
                    expires_at
                    if expires_at.tzinfo is not None
                    else expires_at.replace(tzinfo=timezone.utc)
                )
                remaining_role = int((exp_dt - now).total_seconds())
                if 0 < remaining_role < ttl:
                    ttl = remaining_role

        snapshot = {
            "exists": True,
            "is_owner": False,
            "is_member": True,
            "status": member.status,
            "muted_until_ts": muted_until_ts,
            "combined_bitmask": combined_bitmask,
            "role_ids": role_ids,
            "membership_tiers": membership_tiers,
        }
        await self._set_cached_json(cache_key, snapshot, ttl)
        return snapshot

    async def _load_channel_snapshot(
        self,
        fandom_id: uuid.UUID,
        channel_id: uuid.UUID,
    ) -> dict | None:
        """Loads channel governance metadata from Redis, falling back to PostgreSQL on miss."""
        cache_key = self.channel_cache_key(fandom_id, channel_id)
        cached = await self._get_cached_json(cache_key)
        if cached is not None:
            return cached if cached.get("exists", True) else None

        from app.modules.chat.models import Channel

        channel_res = await self._db.execute(
            select(Channel).where(
                Channel.id == channel_id,
                Channel.fandom_id == fandom_id,
            )
        )
        channel = channel_res.scalar_one_or_none()
        if not channel:
            await self._set_cached_json(cache_key, {"exists": False}, 60)
            return None

        raw_allowed = getattr(channel, "allowed_role_ids", None)
        allowed_role_strs: list[str] = []
        if isinstance(raw_allowed, list):
            for item in raw_allowed:
                try:
                    allowed_role_strs.append(
                        str(item if isinstance(item, uuid.UUID) else uuid.UUID(str(item)))
                    )
                except (ValueError, TypeError):
                    continue
        if not allowed_role_strs and channel.required_role_id is not None:
            allowed_role_strs.append(str(channel.required_role_id))

        snapshot = {
            "exists": True,
            "type": channel.type,
            "voice_room_type": channel.voice_room_type,
            "is_announcement": bool(channel.is_announcement),
            "is_membership_only": bool(channel.is_membership_only),
            "min_membership_tier_level": int(getattr(channel, "min_membership_tier_level", 0) or 0),
            "membership_bypass_slowmode": bool(getattr(channel, "membership_bypass_slowmode", False)),
            "allowed_role_ids": allowed_role_strs,
            "role_permissions_bitmask": int(
                getattr(channel, "role_permissions_bitmask", 32831)
                if getattr(channel, "role_permissions_bitmask", None) is not None
                else 32831
            ),
            "membership_permissions_bitmask": int(
                getattr(channel, "membership_permissions_bitmask", 32831)
                if getattr(channel, "membership_permissions_bitmask", None) is not None
                else 32831
            ),
        }
        await self._set_cached_json(cache_key, snapshot, self.CHAN_CACHE_TTL_SECONDS)
        return snapshot

    async def resolve_permissions(
        self,
        user_id: uuid.UUID,
        fandom_id: uuid.UUID,
        channel_id: uuid.UUID | None = None,
    ) -> set[Permission]:
        """Resolves effective permissions using Redis-cached bitmasks with DB fallback.

        Args:
            user_id: Authenticated user UUID.
            fandom_id: Target fandom UUID.
            channel_id: Optional target channel UUID for channel-specific rules.

        Returns:
            set[Permission]: Effective permissions for the user.
        """
        from app.modules.rbac.models import MembershipPerkBit, PermissionBit

        now = datetime.now(timezone.utc)
        member_snap = await self._load_member_snapshot(user_id, fandom_id, now)
        if not member_snap.get("exists"):
            return set()
        if member_snap.get("is_owner"):
            return set(ALL_PERMISSIONS_SET)
        if not member_snap.get("is_member") or member_snap.get("status") == "BANNED":
            return set()

        muted_until_ts = member_snap.get("muted_until_ts")
        is_currently_muted = member_snap.get("status") == "MUTED" and (
            muted_until_ts is None or float(muted_until_ts) > now.timestamp()
        )

        permissions: set[Permission] = {
            Permission.VIEW_CHANNEL,
            Permission.READ_MESSAGES,
            Permission.VOICE_CONNECT,
        }
        if not is_currently_muted:
            permissions.update(
                {
                    Permission.SEND_MESSAGES,
                    Permission.ATTACH_FILES,
                    Permission.EMBED_LINKS,
                    Permission.VOICE_SPEAK,
                }
            )

        combined_bitmask = int(member_snap.get("combined_bitmask") or 0)
        if combined_bitmask & PermissionBit.ADMINISTRATOR:
            return set(ALL_PERMISSIONS_SET)

        if combined_bitmask & PermissionBit.READ_MESSAGES:
            permissions.add(Permission.READ_MESSAGES)
        if combined_bitmask & PermissionBit.SEND_MESSAGES and not is_currently_muted:
            permissions.add(Permission.SEND_MESSAGES)
        if combined_bitmask & PermissionBit.EMBED_LINKS and not is_currently_muted:
            permissions.add(Permission.EMBED_LINKS)
        if combined_bitmask & PermissionBit.ATTACH_FILES and not is_currently_muted:
            permissions.add(Permission.ATTACH_FILES)
        if combined_bitmask & PermissionBit.VOICE_CONNECT:
            permissions.add(Permission.VOICE_CONNECT)
        if combined_bitmask & PermissionBit.VOICE_SPEAK and not is_currently_muted:
            permissions.add(Permission.VOICE_SPEAK)
        if combined_bitmask & PermissionBit.MANAGE_CHANNELS:
            permissions.add(Permission.MANAGE_CHANNELS)
            permissions.add(Permission.SEND_ANNOUNCEMENT)
            permissions.add(Permission.BYPASS_SLOWMODE)
        if combined_bitmask & PermissionBit.MANAGE_ROLES:
            permissions.add(Permission.MANAGE_ROLES)
        if combined_bitmask & PermissionBit.MODERATE_CHAT:
            permissions.add(Permission.MODERATE_CHAT)
            permissions.add(Permission.BYPASS_SLOWMODE)
        if combined_bitmask & PermissionBit.MUTE_MEMBERS:
            permissions.add(Permission.MUTE_MEMBERS)
        if combined_bitmask & PermissionBit.KICK_MEMBERS:
            permissions.add(Permission.KICK_MEMBERS)
        if combined_bitmask & PermissionBit.BAN_MEMBERS:
            permissions.add(Permission.BAN_MEMBERS)
        if combined_bitmask & PermissionBit.APPROVE_JOIN:
            permissions.add(Permission.APPROVE_JOIN)
        if combined_bitmask & PermissionBit.CREATE_INVITE:
            permissions.add(Permission.CREATE_INVITE)
        if combined_bitmask & PermissionBit.BYPASS_SLOWMODE:
            permissions.add(Permission.BYPASS_SLOWMODE)

        if channel_id is not None:
            channel = await self._load_channel_snapshot(fandom_id, channel_id)
            if channel:
                allowed_role_ids = set(channel.get("allowed_role_ids") or ())
                member_role_ids = set(member_snap.get("role_ids") or ())
                if allowed_role_ids and Permission.MANAGE_CHANNELS not in permissions:
                    if not (member_role_ids & allowed_role_ids):
                        return set()
                    self._apply_channel_permission_mask(
                        permissions,
                        int(channel.get("role_permissions_bitmask", 32831)),
                        is_currently_muted,
                    )

                membership_tiers = member_snap.get("membership_tiers") or []
                min_req_tier = int(channel.get("min_membership_tier_level", 0) or 0)

                if channel.get("is_membership_only") and Permission.MANAGE_CHANNELS not in permissions:
                    if not membership_tiers:
                        return set()
                    if min_req_tier > 0:
                        highest_tier = max(int(t.get("tier_level", 1)) for t in membership_tiers)
                        if highest_tier < min_req_tier:
                            return set()

                qualified_tiers = [
                    t for t in membership_tiers if int(t.get("tier_level", 1)) >= min_req_tier
                ]
                if qualified_tiers and Permission.MANAGE_CHANNELS not in permissions:
                    mem_mask = int(channel.get("membership_permissions_bitmask", 32831))
                    if channel.get("is_membership_only"):
                        self._apply_channel_permission_mask(
                            permissions, mem_mask, is_currently_muted
                        )
                    elif mem_mask & PermissionBit.BYPASS_SLOWMODE:
                        for t in qualified_tiers:
                            if int(t.get("perks_bitmask", 0)) & MembershipPerkBit.PRIORITY_CHANNEL_ACCESS:
                                permissions.add(Permission.BYPASS_SLOWMODE)
                                break

                if channel.get("membership_bypass_slowmode") and qualified_tiers:
                    for t in qualified_tiers:
                        if int(t.get("perks_bitmask", 0)) & MembershipPerkBit.PRIORITY_CHANNEL_ACCESS:
                            permissions.add(Permission.BYPASS_SLOWMODE)
                            break

                if channel.get("is_announcement"):
                    if Permission.SEND_ANNOUNCEMENT not in permissions and Permission.MANAGE_CHANNELS not in permissions:
                        permissions.discard(Permission.SEND_MESSAGES)
                        permissions.discard(Permission.ATTACH_FILES)
                        permissions.discard(Permission.EMBED_LINKS)

                if channel.get("type") == "VOICE" and channel.get("voice_room_type") == "STAGE_ROOM":
                    if Permission.MODERATE_CHAT not in permissions:
                        permissions.discard(Permission.VOICE_SPEAK)

        return permissions

    @staticmethod
    def _apply_channel_permission_mask(
        permissions: set[Permission],
        mask: int,
        is_currently_muted: bool,
    ) -> None:
        """Applies a channel-level `PermissionBit` mask to the caller's effective permission set."""
        from app.modules.rbac.models import PermissionBit

        if not (mask & PermissionBit.READ_MESSAGES):
            permissions.discard(Permission.READ_MESSAGES)
        if not (mask & PermissionBit.SEND_MESSAGES):
            permissions.discard(Permission.SEND_MESSAGES)
        elif not is_currently_muted:
            permissions.add(Permission.SEND_MESSAGES)

        if not (mask & PermissionBit.ATTACH_FILES):
            permissions.discard(Permission.ATTACH_FILES)
        elif not is_currently_muted:
            permissions.add(Permission.ATTACH_FILES)

        if not (mask & PermissionBit.EMBED_LINKS):
            permissions.discard(Permission.EMBED_LINKS)
        elif not is_currently_muted:
            permissions.add(Permission.EMBED_LINKS)

        if not (mask & PermissionBit.VOICE_CONNECT):
            permissions.discard(Permission.VOICE_CONNECT)
        else:
            permissions.add(Permission.VOICE_CONNECT)

        if not (mask & PermissionBit.VOICE_SPEAK):
            permissions.discard(Permission.VOICE_SPEAK)
        elif not is_currently_muted:
            permissions.add(Permission.VOICE_SPEAK)

        if mask & PermissionBit.BYPASS_SLOWMODE:
            permissions.add(Permission.BYPASS_SLOWMODE)


async def invalidate_member_permissions(
    fandom_id: uuid.UUID,
    user_id: uuid.UUID,
    redis: object | None = None,
) -> None:
    """Invalidates cached RBAC bitmask for a single `(fandom_id, user_id)` pair."""
    try:
        if redis is None:
            from app.core.redis import redis_client

            redis = redis_client
        await redis.delete(DefaultMembershipPermissionAdapter.member_cache_key(fandom_id, user_id))
    except Exception:
        pass


async def invalidate_fandom_permissions(
    fandom_id: uuid.UUID,
    redis: object | None = None,
) -> None:
    """Invalidates all cached member RBAC bitmasks inside a fandom (used after role updates)."""
    try:
        if redis is None:
            from app.core.redis import redis_client

            redis = redis_client
        pattern = f"rbac:perm:{fandom_id}:*"
        keys: list[str] = []
        async for key in redis.scan_iter(match=pattern, count=200):
            keys.append(key)
        if keys:
            await redis.delete(*keys)
    except Exception:
        pass


async def invalidate_channel_permissions(
    fandom_id: uuid.UUID,
    channel_id: uuid.UUID,
    redis: object | None = None,
) -> None:
    """Invalidates cached channel governance metadata for `(fandom_id, channel_id)`."""
    try:
        if redis is None:
            from app.core.redis import redis_client

            redis = redis_client
        await redis.delete(DefaultMembershipPermissionAdapter.channel_cache_key(fandom_id, channel_id))
    except Exception:
        pass


async def get_permission_checker(
    db: AsyncSession = Depends(get_db),
) -> IPermissionChecker:
    """FastAPI dependency providing the active Redis-cached `IPermissionChecker` implementation.

    Args:
        db: Scoped database session.

    Returns:
        IPermissionChecker: Default membership permission adapter instance backed by Redis.
    """
    from app.core.redis import redis_client

    return DefaultMembershipPermissionAdapter(db=db, redis=redis_client)
