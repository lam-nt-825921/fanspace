"""Database Engine, Session Factory, and Schema Initializer.

This module initializes the SQLAlchemy asynchronous engine with asyncpg, configures
the scoped session maker, and provides automatic idempotent schema migrations
for development and production environments.
"""

from collections.abc import AsyncGenerator
from sqlalchemy import text
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase

from app.core.config import get_settings

settings = get_settings()

engine = create_async_engine(
    settings.DATABASE_URL,
    echo=settings.DEBUG,
    pool_size=settings.DATABASE_POOL_SIZE,
    max_overflow=settings.DATABASE_MAX_OVERFLOW,
    pool_pre_ping=True,
)

AsyncSessionLocal = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autocommit=False,
    autoflush=False,
)


class Base(DeclarativeBase):
    """Declarative Base class for all SQLAlchemy ORM models."""
    pass


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """Dependency providing an asynchronous database session.

    Yields:
        AsyncSession: Scoped database session that automatically closes upon exit.
    """
    async with AsyncSessionLocal() as session:
        try:
            yield session
        finally:
            await session.close()


async def init_db() -> None:
    """Initializes tables, PostgreSQL extensions, and idempotent schema/index migrations.

    Configures `unaccent` and `pg_trgm` extensions, defines the immutable `f_unaccent`
    normalization function (handling Vietnamese 'đ/Đ'), and creates composite B-Tree
    and GIN trigram indexes for high-concurrency fandom discovery.
    """
    import app.models  # noqa: F401
    async with engine.begin() as conn:
        # Acquire transaction-scoped advisory lock so multiple workers never run DDL concurrently
        await conn.execute(text("SELECT pg_advisory_xact_lock(738291045);"))
        await conn.execute(text("CREATE EXTENSION IF NOT EXISTS unaccent;"))
        await conn.execute(text("CREATE EXTENSION IF NOT EXISTS pg_trgm;"))
        await conn.execute(
            text(
                """
                DO $$
                BEGIN
                    IF NOT EXISTS (
                        SELECT 1 FROM pg_proc WHERE proname = 'f_unaccent'
                    ) THEN
                        CREATE FUNCTION f_unaccent(text)
                        RETURNS text AS $func$
                            SELECT translate(public.unaccent('public.unaccent', coalesce($1, '')), 'đĐ', 'dD');
                        $func$ LANGUAGE sql IMMUTABLE PARALLEL SAFE STRICT;
                    END IF;
                END
                $$;
                """
            )
        )
        await conn.run_sync(Base.metadata.create_all)
        await conn.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS system_role VARCHAR(50) DEFAULT 'USER' NOT NULL;"))
        await conn.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS is_active BOOLEAN DEFAULT TRUE NOT NULL;"))
        await conn.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS deleted_at TIMESTAMP WITH TIME ZONE NULL;"))
        await conn.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS banner_url TEXT NULL;"))
        await conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS ix_users_google_id ON users (google_id);"))

        # Fandom public discovery columns and high-concurrency indexes (FR-02: 10,000 CCU)
        await conn.execute(text("ALTER TABLE fandoms ADD COLUMN IF NOT EXISTS is_public BOOLEAN DEFAULT TRUE NOT NULL;"))
        await conn.execute(text("CREATE INDEX IF NOT EXISTS ix_fandoms_owner_id ON fandoms (owner_id);"))
        await conn.execute(
            text("CREATE INDEX IF NOT EXISTS ix_fandoms_public_popular ON fandoms (is_public, member_count DESC, created_at DESC);")
        )
        await conn.execute(
            text("CREATE INDEX IF NOT EXISTS ix_fandoms_public_cat_popular ON fandoms (is_public, category, member_count DESC, created_at DESC);")
        )
        await conn.execute(
            text("CREATE INDEX IF NOT EXISTS ix_fandoms_public_newest ON fandoms (is_public, created_at DESC);")
        )
        await conn.execute(
            text("CREATE INDEX IF NOT EXISTS ix_fandoms_public_name_asc ON fandoms (is_public, name ASC);")
        )
        await conn.execute(
            text("CREATE INDEX IF NOT EXISTS ix_fandom_members_fandom_user_active ON fandom_members (fandom_id, user_id, status);")
        )

        # Membership and Join Requests Concurrency & Anti-Spam Constraints (FR-04)
        await conn.execute(
            text("CREATE UNIQUE INDEX IF NOT EXISTS uq_fandom_members_fandom_user ON fandom_members (fandom_id, user_id);")
        )
        await conn.execute(
            text("CREATE UNIQUE INDEX IF NOT EXISTS uq_fandom_join_requests_pending ON fandom_join_requests (fandom_id, user_id) WHERE status = 'PENDING';")
        )
        await conn.execute(
            text("CREATE INDEX IF NOT EXISTS ix_fandom_members_user_id ON fandom_members (user_id);")
        )
        await conn.execute(
            text("CREATE INDEX IF NOT EXISTS ix_fandom_join_requests_fandom_status ON fandom_join_requests (fandom_id, status);")
        )
        await conn.execute(
            text("CREATE INDEX IF NOT EXISTS ix_fandom_join_requests_user_status ON fandom_join_requests (user_id, status);")
        )

        # GIN Trigram indexes for accent-insensitive and case-insensitive search
        await conn.execute(
            text("CREATE INDEX IF NOT EXISTS ix_fandoms_name_trgm ON fandoms USING gin (f_unaccent(lower(name)) gin_trgm_ops);")
        )
        await conn.execute(
            text("CREATE INDEX IF NOT EXISTS ix_fandoms_slug_trgm ON fandoms USING gin (lower(slug) gin_trgm_ops);")
        )
        await conn.execute(
            text("CREATE INDEX IF NOT EXISTS ix_users_display_name_trgm ON users USING gin (f_unaccent(lower(display_name)) gin_trgm_ops);")
        )
        await conn.execute(
            text("CREATE INDEX IF NOT EXISTS ix_users_username_trgm ON users USING gin (lower(username) gin_trgm_ops);")
        )
        await conn.execute(
            text("CREATE INDEX IF NOT EXISTS ix_channels_fandom_position ON channels (fandom_id, position ASC, created_at ASC);")
        )
        await conn.execute(
            text("CREATE INDEX IF NOT EXISTS ix_messages_channel_cursor ON messages (channel_id, created_at DESC, id DESC);")
        )
        await conn.execute(
            text("ALTER TABLE member_roles ADD COLUMN IF NOT EXISTS streak_count INTEGER DEFAULT 1 NOT NULL;")
        )
        await conn.execute(
            text("ALTER TABLE member_roles ADD COLUMN IF NOT EXISTS streak_days INTEGER DEFAULT 0 NOT NULL;")
        )
        await conn.execute(
            text("ALTER TABLE member_roles ADD COLUMN IF NOT EXISTS streak_started_at TIMESTAMP WITH TIME ZONE NULL;")
        )
        await conn.execute(
            text("ALTER TABLE roles ADD COLUMN IF NOT EXISTS membership_perks_bitmask BIGINT DEFAULT 15 NOT NULL;")
        )
        await conn.execute(
            text("ALTER TABLE channels ADD COLUMN IF NOT EXISTS min_membership_tier_level INTEGER DEFAULT 0 NOT NULL;")
        )
        await conn.execute(
            text("ALTER TABLE channels ADD COLUMN IF NOT EXISTS membership_bypass_slowmode BOOLEAN DEFAULT FALSE NOT NULL;")
        )
        await conn.execute(
            text("ALTER TABLE channels ADD COLUMN IF NOT EXISTS allowed_role_ids JSONB NULL;")
        )
        await conn.execute(
            text("ALTER TABLE channels ADD COLUMN IF NOT EXISTS max_members INTEGER DEFAULT 0 NOT NULL;")
        )
        await conn.execute(
            text("ALTER TABLE channels ADD COLUMN IF NOT EXISTS role_permissions_bitmask INTEGER DEFAULT 32831 NOT NULL;")
        )
        await conn.execute(
            text("ALTER TABLE channels ADD COLUMN IF NOT EXISTS membership_permissions_bitmask INTEGER DEFAULT 32831 NOT NULL;")
        )
        await conn.execute(
            text("ALTER TABLE fandom_bank_accounts ADD COLUMN IF NOT EXISTS sepay_account_id VARCHAR(100) NULL;")
        )
        await conn.execute(
            text("ALTER TABLE fandom_bank_accounts ADD COLUMN IF NOT EXISTS activation_mode VARCHAR(50) DEFAULT 'sandbox_token' NOT NULL;")
        )
        await conn.execute(
            text("ALTER TABLE fandom_bank_accounts ADD COLUMN IF NOT EXISTS is_verified BOOLEAN DEFAULT FALSE NOT NULL;")
        )
        await conn.execute(
            text("ALTER TABLE fandom_bank_accounts ADD COLUMN IF NOT EXISTS verified_at TIMESTAMP WITH TIME ZONE NULL;")
        )
        await conn.execute(
            text("ALTER TABLE fandom_bank_accounts ADD COLUMN IF NOT EXISTS activation_note TEXT NULL;")
        )
        # Direct Donation columns on payment_orders
        await conn.execute(
            text("ALTER TABLE payment_orders ALTER COLUMN role_id DROP NOT NULL;")
        )
        await conn.execute(
            text("ALTER TABLE payment_orders ADD COLUMN IF NOT EXISTS order_type VARCHAR(20) DEFAULT 'MEMBERSHIP' NOT NULL;")
        )
        await conn.execute(
            text("ALTER TABLE payment_orders ADD COLUMN IF NOT EXISTS donation_message VARCHAR(250) NULL;")
        )
        await conn.execute(
            text("ALTER TABLE payment_orders ADD COLUMN IF NOT EXISTS target_channel_id UUID NULL;")
        )
        # Cleanup legacy internal-coin wallet artifacts (replaced by direct SePay VND payments)
        await conn.execute(text("DROP TABLE IF EXISTS wallets;"))
        await conn.execute(text("ALTER TABLE fandoms DROP COLUMN IF EXISTS allow_coins_payment;"))
        await conn.execute(text("ALTER TABLE roles DROP COLUMN IF EXISTS price_coins;"))
