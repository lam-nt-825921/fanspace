"""Provisions deterministic benchmark fixtures and writes local `.benchmark.env` (gitignored).

Reads secrets (`SECRET_KEY`, `SEPAY_WEBHOOK_SECRET`, `DATABASE_URL`) strictly from
`backend/.env` / environment variables via `app.core.config.get_settings()`.
Never hardcodes or logs secret values.

Usage:
    PYTHONPATH=backend backend/.venv/bin/python benchmarks/seed_benchmark_fixture.py
"""

from __future__ import annotations

import asyncio
import os
import pathlib
import sys
import uuid
from datetime import datetime, timedelta, timezone

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
BACKEND_DIR = REPO_ROOT / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

# Load backend/.env if invoked from repository root
os.chdir(BACKEND_DIR)

from sqlalchemy import select  # noqa: E402

from app.core.config import get_settings  # noqa: E402
from app.core.database import AsyncSessionLocal, engine, init_db  # noqa: E402
from app.core.permissions import invalidate_fandom_permissions  # noqa: E402
from app.core.redis import reset_redis_client  # noqa: E402
from app.core.security import create_access_token, create_refresh_token, get_password_hash, hash_token  # noqa: E402
from app.modules.billing.models import FandomBankAccount, PaymentOrder  # noqa: E402
from app.modules.chat.models import Channel  # noqa: E402
from app.modules.fandom.models import Fandom, FandomMember  # noqa: E402
from app.modules.identity.models import SystemRole, User, UserSession  # noqa: E402
from app.modules.rbac.models import MemberRole, PermissionBit, Role  # noqa: E402


async def _get_or_create_user_with_token(
    db,
    *,
    email: str,
    username: str,
    display_name: str,
) -> tuple[User, str]:
    res = await db.execute(select(User).where(User.email == email))
    user = res.scalar_one_or_none()
    if user is None:
        user = User(
            email=email,
            username=username,
            password_hash=get_password_hash(uuid.uuid4().hex + "Aa1!"),
            display_name=display_name,
            is_email_verified=True,
            system_role=SystemRole.USER.value,
            is_active=True,
        )
        db.add(user)
        await db.flush()

    session_id = uuid.uuid4()
    refresh_tok = create_refresh_token({"sub": str(user.id), "session_id": str(session_id)})
    session = UserSession(
        id=session_id,
        user_id=user.id,
        platform="DESKTOP",
        device_id=f"bench-{username}",
        device_name="Benchmark Runner",
        ip_address="127.0.0.1",
        user_agent="fanspace-benchmark/1.0",
        refresh_token_hash=hash_token(refresh_tok),
        is_active=True,
        expires_at=datetime.now(timezone.utc) + timedelta(days=7),
    )
    db.add(session)
    access_tok = create_access_token(
        {
            "sub": str(user.id),
            "username": user.username,
            "session_id": str(session_id),
            "system_role": user.system_role,
        }
    )
    return user, access_tok


async def seed_fixture(order_pool_size: int = 60) -> pathlib.Path:
    settings = get_settings()
    await init_db()

    async with AsyncSessionLocal() as db:
        owner, owner_token = await _get_or_create_user_with_token(
            db,
            email="bench_owner@fanspace.local",
            username="bench_owner",
            display_name="Benchmark Creator",
        )
        member, member_token = await _get_or_create_user_with_token(
            db,
            email="bench_member@fanspace.local",
            username="bench_member",
            display_name="Benchmark Fan",
        )

        res = await db.execute(select(Fandom).where(Fandom.slug == "fanspace-benchmark"))
        fandom = res.scalar_one_or_none()
        if fandom is None:
            fandom = Fandom(
                name="FanSpace Benchmark Club",
                slug="fanspace-benchmark",
                description="Không gian kiểm thử hiệu năng tự động",
                category="Công nghệ",
                owner_id=owner.id,
                is_public=True,
                admission_mode="OPEN",
                member_count=2,
            )
            db.add(fandom)
            await db.flush()
        else:
            fandom.owner_id = owner.id

        for uid in (owner.id, member.id):
            m_res = await db.execute(
                select(FandomMember).where(
                    FandomMember.fandom_id == fandom.id,
                    FandomMember.user_id == uid,
                )
            )
            fm = m_res.scalar_one_or_none()
            if fm is None:
                db.add(FandomMember(fandom_id=fandom.id, user_id=uid, status="ACTIVE"))
            else:
                fm.status = "ACTIVE"
                fm.muted_until = None

        r_res = await db.execute(
            select(Role).where(Role.fandom_id == fandom.id, Role.name == "Benchmark Member Role")
        )
        bench_role = r_res.scalar_one_or_none()
        base_bits = int(PermissionBit.READ_MESSAGES | PermissionBit.SEND_MESSAGES)
        if bench_role is None:
            bench_role = Role(
                fandom_id=fandom.id,
                name="Benchmark Member Role",
                color_hex="#2196F3",
                priority=20,
                permissions_bitmask=base_bits,
            )
            db.add(bench_role)
            await db.flush()
        else:
            bench_role.permissions_bitmask = base_bits

        mr_res = await db.execute(
            select(MemberRole).where(
                MemberRole.fandom_id == fandom.id,
                MemberRole.user_id == member.id,
                MemberRole.role_id == bench_role.id,
            )
        )
        if mr_res.scalar_one_or_none() is None:
            db.add(
                MemberRole(
                    fandom_id=fandom.id,
                    user_id=member.id,
                    role_id=bench_role.id,
                    assigned_by=owner.id,
                )
            )

        c_res = await db.execute(
            select(Channel).where(Channel.fandom_id == fandom.id, Channel.name == "bench-chat")
        )
        channel = c_res.scalar_one_or_none()
        if channel is None:
            channel = Channel(
                fandom_id=fandom.id,
                name="bench-chat",
                type="TEXT",
                topic="Kênh đo hiệu năng không bật slow-mode",
                position=0,
                is_announcement=False,
                is_membership_only=False,
                slow_mode_seconds=0,
                max_members=0,
            )
            db.add(channel)
            await db.flush()
        else:
            channel.slow_mode_seconds = 0
            channel.max_members = 0

        b_res = await db.execute(
            select(FandomBankAccount).where(FandomBankAccount.fandom_id == fandom.id)
        )
        bank = b_res.scalar_one_or_none()
        if bank is None:
            bank = FandomBankAccount(
                fandom_id=fandom.id,
                bank_code="MBBank",
                account_number="0999888777",
                account_name="BENCHMARK CREATOR",
                is_active=True,
                is_verified=True,
            )
            db.add(bank)

        now = datetime.now(timezone.utc)
        order_codes: list[str] = []
        for idx in range(order_pool_size):
            suffix = f"{(uuid.uuid4().int % 90_000_000) + 10_000_000}"
            code = f"{settings.SEPAY_PAYMENT_CODE_PREFIX}{suffix}"
            order_codes.append(code)
            db.add(
                PaymentOrder(
                    order_code=code,
                    order_type="DONATION",
                    user_id=member.id,
                    fandom_id=fandom.id,
                    role_id=None,
                    donation_message=f"Benchmark donation #{idx + 1}",
                    target_channel_id=channel.id,
                    role_name_snapshot="Ủng hộ trực tiếp",
                    amount_vnd=10_000,
                    paid_amount_vnd=0,
                    duration_days=0,
                    bank_code="MBBank",
                    account_number="0999888777",
                    account_name="BENCHMARK CREATOR",
                    qr_url="https://qr.sepay.vn/img?acc=0999888777&bank=MBBank&amount=10000",
                    status="PENDING",
                    expires_at=now + timedelta(minutes=15),
                )
            )

        await db.commit()
        await invalidate_fandom_permissions(fandom.id)

    await engine.dispose()
    await reset_redis_client()

    out_path = REPO_ROOT / ".benchmark.env"
    base_url = os.environ.get("BASE_URL", f"http://localhost:{settings.PORT}")
    env_lines = [
        "# Auto-generated local benchmark variables (gitignored - DO NOT COMMIT)",
        f"BASE_URL={base_url}",
        f"FANDOM_ID={fandom.id}",
        f"FANDOM_SLUG={fandom.slug}",
        f"CHANNEL_ID={channel.id}",
        f"ROLE_ID={bench_role.id}",
        f"OWNER_TOKEN={owner_token}",
        f"MEMBER_TOKEN={member_token}",
        f"SEPAY_WEBHOOK_SECRET={settings.SEPAY_WEBHOOK_SECRET}",
        f"ORDER_CODES={','.join(order_codes)}",
    ]
    out_path.write_text("\n".join(env_lines) + "\n", encoding="utf-8")
    print(f"[OK] Wrote benchmark runtime config to {out_path} (gitignored).")
    print(f"     FANDOM_ID={fandom.id} | CHANNEL_ID={channel.id} | ROLE_ID={bench_role.id} | ORDERS={len(order_codes)}")
    return out_path


if __name__ == "__main__":
    asyncio.run(seed_fixture())
