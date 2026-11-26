"""Unit tests for Redis Bitmask RBAC Cache (0 DB queries on cache hit & <1s invalidation)."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.core.permissions import (
    ALL_PERMISSIONS_SET,
    DefaultMembershipPermissionAdapter,
    Permission,
    invalidate_channel_permissions,
    invalidate_fandom_permissions,
    invalidate_member_permissions,
)
from app.modules.rbac.models import MembershipPerkBit, PermissionBit


class FakeAsyncRedis:
    """Minimal async Redis double supporting get/set/delete/scan_iter."""

    def __init__(self) -> None:
        self.store: dict[str, str] = {}
        self.ttls: dict[str, int | None] = {}

    async def get(self, key: str) -> str | None:
        return self.store.get(key)

    async def set(self, key: str, value: str, ex: int | None = None) -> bool:
        self.store[key] = value
        self.ttls[key] = ex
        return True

    async def delete(self, *keys: str) -> int:
        deleted = 0
        for k in keys:
            if k in self.store:
                del self.store[k]
                deleted += 1
        return deleted

    async def scan_iter(self, match: str = "*", count: int = 100):
        prefix = match.rstrip("*")
        for k in list(self.store.keys()):
            if k.startswith(prefix):
                yield k


class _FakeResult:
    def __init__(self, scalar=None, rows=None):
        self._scalar = scalar
        self._rows = rows if rows is not None else []

    def scalar_one_or_none(self):
        return self._scalar

    def all(self):
        return self._rows


@pytest.mark.asyncio
async def test_rbac_cache_hit_performs_zero_db_queries():
    """First resolution populates Redis; subsequent checks read from Redis with 0 DB queries."""
    fandom_id = uuid.uuid4()
    owner_id = uuid.uuid4()
    member_id = uuid.uuid4()
    channel_id = uuid.uuid4()
    role_id = uuid.uuid4()

    fandom = SimpleNamespace(id=fandom_id, owner_id=owner_id)
    member = SimpleNamespace(
        fandom_id=fandom_id, user_id=member_id, status="ACTIVE", muted_until=None
    )
    vip_role = SimpleNamespace(
        id=role_id,
        permissions_bitmask=int(PermissionBit.SEND_MESSAGES | PermissionBit.MODERATE_CHAT),
        is_membership_tier=True,
        tier_level=2,
        membership_perks_bitmask=int(MembershipPerkBit.DEFAULT_TIER_PERKS),
    )
    channel = SimpleNamespace(
        id=channel_id,
        fandom_id=fandom_id,
        type="TEXT",
        voice_room_type="OPEN_MIC",
        is_announcement=False,
        is_membership_only=True,
        min_membership_tier_level=2,
        membership_bypass_slowmode=True,
        allowed_role_ids=[],
        required_role_id=None,
        role_permissions_bitmask=32831,
        membership_permissions_bitmask=32831,
    )

    db = AsyncMock()
    db.execute.side_effect = [
        _FakeResult(scalar=fandom),
        _FakeResult(scalar=member),
        _FakeResult(rows=[(vip_role, datetime.now(timezone.utc) + timedelta(days=30))]),
        _FakeResult(scalar=channel),
    ]

    redis = FakeAsyncRedis()
    adapter = DefaultMembershipPermissionAdapter(db=db, redis=redis)

    # 1st call: cache miss -> populates Redis
    perms_first = await adapter.resolve_permissions(member_id, fandom_id, channel_id)
    assert Permission.SEND_MESSAGES in perms_first
    assert Permission.MODERATE_CHAT in perms_first
    assert Permission.BYPASS_SLOWMODE in perms_first
    assert db.execute.await_count == 4
    assert DefaultMembershipPermissionAdapter.member_cache_key(fandom_id, member_id) in redis.store
    assert DefaultMembershipPermissionAdapter.channel_cache_key(fandom_id, channel_id) in redis.store

    # 2nd call: cache hit -> ZERO DB queries
    db.execute.reset_mock()
    perms_second = await adapter.resolve_permissions(member_id, fandom_id, channel_id)
    assert perms_second == perms_first
    assert db.execute.await_count == 0


@pytest.mark.asyncio
async def test_rbac_cache_invalidation_forces_fresh_db_read():
    """Invalidating member, fandom, or channel cache clears keys immediately."""
    fandom_id = uuid.uuid4()
    owner_id = uuid.uuid4()
    member_id = uuid.uuid4()
    channel_id = uuid.uuid4()

    fandom = SimpleNamespace(id=fandom_id, owner_id=owner_id)
    member_active = SimpleNamespace(
        fandom_id=fandom_id, user_id=member_id, status="ACTIVE", muted_until=None
    )
    member_muted = SimpleNamespace(
        fandom_id=fandom_id,
        user_id=member_id,
        status="MUTED",
        muted_until=datetime.now(timezone.utc) + timedelta(hours=2),
    )

    db = AsyncMock()
    db.execute.side_effect = [
        _FakeResult(scalar=fandom),
        _FakeResult(scalar=member_active),
        _FakeResult(rows=[]),
        # After invalidation, member is now MUTED
        _FakeResult(scalar=fandom),
        _FakeResult(scalar=member_muted),
        _FakeResult(rows=[]),
    ]

    redis = FakeAsyncRedis()
    adapter = DefaultMembershipPermissionAdapter(db=db, redis=redis)

    perms_before = await adapter.resolve_permissions(member_id, fandom_id)
    assert Permission.SEND_MESSAGES in perms_before

    # Mute happens -> invalidate immediately
    await invalidate_member_permissions(fandom_id, member_id, redis=redis)
    assert DefaultMembershipPermissionAdapter.member_cache_key(fandom_id, member_id) not in redis.store

    perms_after = await adapter.resolve_permissions(member_id, fandom_id)
    assert Permission.SEND_MESSAGES not in perms_after
    assert Permission.READ_MESSAGES in perms_after

    # Also test fandom-wide and channel invalidation
    await redis.set(DefaultMembershipPermissionAdapter.channel_cache_key(fandom_id, channel_id), "{}")
    await invalidate_channel_permissions(fandom_id, channel_id, redis=redis)
    assert DefaultMembershipPermissionAdapter.channel_cache_key(fandom_id, channel_id) not in redis.store

    await invalidate_fandom_permissions(fandom_id, redis=redis)
    assert DefaultMembershipPermissionAdapter.member_cache_key(fandom_id, member_id) not in redis.store


@pytest.mark.asyncio
async def test_rbac_cache_owner_gets_all_permissions_with_zero_queries_on_hit():
    """Owner permission snapshot caches ALL_PERMISSIONS_SET cleanly."""
    fandom_id = uuid.uuid4()
    owner_id = uuid.uuid4()
    fandom = SimpleNamespace(id=fandom_id, owner_id=owner_id)

    db = AsyncMock()
    db.execute.side_effect = [_FakeResult(scalar=fandom)]
    redis = FakeAsyncRedis()
    adapter = DefaultMembershipPermissionAdapter(db=db, redis=redis)

    first = await adapter.resolve_permissions(owner_id, fandom_id)
    assert first == set(ALL_PERMISSIONS_SET)
    assert db.execute.await_count == 1

    db.execute.reset_mock()
    second = await adapter.resolve_permissions(owner_id, fandom_id)
    assert second == set(ALL_PERMISSIONS_SET)
    assert db.execute.await_count == 0
