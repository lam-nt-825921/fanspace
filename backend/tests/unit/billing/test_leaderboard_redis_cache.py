"""Unit tests for Redis-cached Fandom Leaderboard (snapshot + ZSET)."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.modules.billing.schemas import (
    FandomLeaderboardOut,
    LeaderboardSpendingEntryOut,
    LeaderboardStreakEntryOut,
)
from app.modules.billing.service import BillingService


class FakeLeaderboardRedis:
    """In-memory async Redis stub supporting get/set/delete/zadd/expire."""

    def __init__(self) -> None:
        self.kv: dict[str, str] = {}
        self.zsets: dict[str, dict[str, float]] = {}

    async def get(self, key: str) -> str | None:
        return self.kv.get(key)

    async def set(self, key: str, value: str, ex: int | None = None) -> bool:
        self.kv[key] = value
        return True

    async def delete(self, *keys: str) -> int:
        count = 0
        for k in keys:
            if k in self.kv:
                del self.kv[k]
                count += 1
            if k in self.zsets:
                del self.zsets[k]
                count += 1
        return count

    async def zadd(self, key: str, mapping: dict[str, float]) -> int:
        self.zsets.setdefault(key, {}).update(mapping)
        return len(mapping)

    async def expire(self, key: str, ttl: int) -> bool:
        return True


@pytest.mark.asyncio
async def test_leaderboard_writes_and_reads_from_redis_cache():
    """Writing leaderboard populates snapshot + ZSETs; reading hits Redis with 0 heavy DB queries."""
    fandom_id = uuid.uuid4()
    u1_id = uuid.uuid4()
    u2_id = uuid.uuid4()

    sample_lb = FandomLeaderboardOut(
        fandom_id=fandom_id,
        spending_leaderboard=[
            LeaderboardSpendingEntryOut(
                rank=1,
                user_id=u1_id,
                username="whale1",
                display_name="Fan VIP 1",
                total_spent_vnd=500_000,
                paid_orders_count=3,
                highest_tier_name="VIP Kim Cương",
                highest_tier_level=4,
            ),
            LeaderboardSpendingEntryOut(
                rank=2,
                user_id=u2_id,
                username="fan2",
                display_name="Fan 2",
                total_spent_vnd=100_000,
                paid_orders_count=1,
                highest_tier_name="VIP Đồng",
                highest_tier_level=1,
            ),
        ],
        streak_leaderboard=[
            LeaderboardStreakEntryOut(
                rank=1,
                user_id=u1_id,
                username="whale1",
                display_name="Fan VIP 1",
                streak_count=4,
                streak_days=120,
                tier_name="VIP Kim Cương",
                tier_level=4,
                tier_color_hex="#FFD700",
                is_active=True,
            )
        ],
    )

    redis = FakeLeaderboardRedis()
    await BillingService._write_leaderboard_to_redis(fandom_id, sample_lb, redis=redis)

    assert BillingService._leaderboard_snapshot_key(fandom_id) in redis.kv
    assert redis.zsets[BillingService._leaderboard_spending_zset_key(fandom_id)][str(u1_id)] == 500_000.0
    assert str(u1_id) in redis.zsets[BillingService._leaderboard_streak_zset_key(fandom_id)]

    fake_fandom = SimpleNamespace(id=fandom_id, slug="demo")
    caller = SimpleNamespace(id=u2_id)
    db = AsyncMock()

    with (
        patch(
            "app.modules.fandom.service.FandomService._resolve_fandom",
            new=AsyncMock(return_value=fake_fandom),
        ),
        patch.object(
            BillingService,
            "_compute_raw_leaderboard_from_db",
            new=AsyncMock(side_effect=AssertionError("DB fallback must not run on cache hit")),
        ),
    ):
        result = await BillingService.get_fandom_leaderboard(
            db=db,
            identifier="demo",
            current_user=caller,
            limit=10,
            redis=redis,
        )

    assert len(result.spending_leaderboard) == 2
    assert result.spending_leaderboard[0].user_id == u1_id
    assert result.my_spending_entry is not None
    assert result.my_spending_entry.user_id == u2_id
    assert result.my_spending_entry.rank == 2
    assert result.my_streak_entry is None
