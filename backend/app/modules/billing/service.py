"""Billing Service handling DB retrieval, validation, and ACID transaction orchestration.

All pure domain calculations, SePay HMAC-SHA256 verification, VietQR URL generation,
and 3-Way Matching evaluation are delegated to `app.modules.billing.reconciliation`.
"""

from __future__ import annotations

import secrets
import uuid
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.modules.billing.models import FandomBankAccount, PaymentOrder, PaymentTransaction
from app.modules.billing.sepay_connector import get_sepay_account_connector
from app.modules.billing.reconciliation import (
    MAX_MEMBERSHIP_TIERS_PER_FANDOM,
    build_fandom_leaderboard_response,
    build_fandom_ledger_response,
    build_sepay_qr_url,
    build_simulated_sepay_payload,
    build_transaction_entity,
    calculate_membership_expiry,
    calculate_membership_streak,
    compute_sepay_hmac_signature,
    compute_tier_permissions_bitmask,
    evaluate_3way_reconciliation,
    extract_sepay_order_code,
    serialize_order_out,
    serialize_tier_out,
    serialize_transaction_out,
    verify_sepay_webhook_signature,
)
from app.modules.billing.schemas import (
    DonationHonorOut,
    DonationOrderCreate,
    FandomBankAccountOut,
    FandomBankAccountUpsert,
    FandomLeaderboardOut,
    FandomLedgerResponse,
    FandomMembershipsListOut,
    ManualTransactionResolveRequest,
    MembershipTierCreate,
    MembershipTierOut,
    MembershipTierUpdate,
    PaymentOrderCreate,
    PaymentOrderOut,
    PaymentTransactionOut,
    SepaySimulateRequest,
    SepayWebhookPayload,
    SepayWebhookResponse,
)
from app.modules.fandom.models import Fandom, FandomMember
from app.modules.fandom.service import FandomService
from app.modules.identity.models import User
from app.modules.rbac.models import MemberRole, PermissionBit, Role

settings = get_settings()


async def _emit_billing_event(**payload: object) -> None:
    """Broadcasts real-time role/payment updates scoped to the target fandom Socket.IO room."""
    fandom_id = payload.get("fandom_id")
    if not fandom_id:
        return
    try:
        from app.main import sio

        await sio.emit("fandom_roles_updated", payload, room=f"fandom:{fandom_id}")
    except Exception:
        pass


class BillingService:
    """Orchestrates data access, validation, and ACID transactions for Fandom Billing."""

    compute_sepay_hmac_signature = staticmethod(compute_sepay_hmac_signature)
    verify_sepay_webhook_signature = staticmethod(verify_sepay_webhook_signature)

    @staticmethod
    async def _require_active_member(
        db: AsyncSession, fandom: Fandom, user_id: uuid.UUID
    ) -> FandomMember | None:
        """Verifies that `user_id` is not BANNED from `fandom`."""
        res = await db.execute(
            select(FandomMember).where(
                FandomMember.fandom_id == fandom.id,
                FandomMember.user_id == user_id,
            )
        )
        member = res.scalar_one_or_none()
        if member is not None and member.status == "BANNED":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Bạn đã bị cấm khỏi Fandom này và không thể mua gói Hội viên.",
            )
        return member

    @staticmethod
    async def _require_fandom_owner_or_admin(
        db: AsyncSession, fandom: Fandom, user: User
    ) -> None:
        """Verifies that `user` is the Fandom Owner or holds ADMINISTRATOR permission."""
        if fandom.owner_id == user.id:
            return
        _, bitmask, is_owner = await FandomService._get_member_priority_and_permissions(
            db, fandom.id, user.id
        )
        if not is_owner and not (bitmask & PermissionBit.ADMINISTRATOR):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Chỉ Chủ sở hữu (Owner) hoặc Quản trị viên Fandom mới có quyền thực hiện thao tác này.",
            )

    @staticmethod
    async def _generate_unique_order_code(db: AsyncSession) -> str:
        """Generates a unique default SePay payment code (`DH` + 8 digits)."""
        prefix = settings.SEPAY_PAYMENT_CODE_PREFIX.upper()
        for _ in range(10):
            code = f"{prefix}{secrets.randbelow(90_000_000) + 10_000_000}"
            exists = await db.execute(
                select(PaymentOrder.id).where(PaymentOrder.order_code == code)
            )
            if exists.scalar_one_or_none() is None:
                return code
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Không thể sinh mã đơn hàng SePay duy nhất.",
        )

    @staticmethod
    async def _provision_membership_role_atomic(
        db: AsyncSession,
        fandom_id: uuid.UUID,
        user_id: uuid.UUID,
        role_id: uuid.UUID,
        duration_days: int,
        now: datetime,
    ) -> datetime:
        """Atomically grants or extends a user's `MemberRole.expires_at` and renewal streak inside the caller's transaction."""
        mem_res = await db.execute(
            select(FandomMember)
            .where(FandomMember.fandom_id == fandom_id, FandomMember.user_id == user_id)
            .with_for_update()
        )
        member = mem_res.scalar_one_or_none()
        if member is None:
            db.add(FandomMember(user_id=user_id, fandom_id=fandom_id, status="ACTIVE"))
            await db.flush()
        elif member.status == "LEFT":
            member.status = "ACTIVE"

        mr_res = await db.execute(
            select(MemberRole)
            .where(
                MemberRole.fandom_id == fandom_id,
                MemberRole.user_id == user_id,
                MemberRole.role_id == role_id,
            )
            .with_for_update()
        )
        member_role = mr_res.scalar_one_or_none()
        streak_update = calculate_membership_streak(
            current_expires_at=member_role.expires_at if member_role else None,
            current_streak_count=member_role.streak_count if member_role else 0,
            current_streak_days=member_role.streak_days if member_role else 0,
            current_streak_started_at=(
                member_role.streak_started_at if member_role else None
            ),
            duration_days=duration_days,
            now=now,
        )
        if member_role is None:
            db.add(
                MemberRole(
                    fandom_id=fandom_id,
                    user_id=user_id,
                    role_id=role_id,
                    expires_at=streak_update.new_expires_at,
                    streak_count=streak_update.streak_count,
                    streak_days=streak_update.streak_days,
                    streak_started_at=streak_update.streak_started_at,
                )
            )
        else:
            member_role.expires_at = streak_update.new_expires_at
            member_role.streak_count = streak_update.streak_count
            member_role.streak_days = streak_update.streak_days
            member_role.streak_started_at = streak_update.streak_started_at
        return streak_update.new_expires_at

    # ------------------------------------------------------------------
    # 1. Fandom Bank Account Configuration
    # ------------------------------------------------------------------

    @staticmethod
    async def get_bank_account(
        db: AsyncSession, identifier: str
    ) -> FandomBankAccountOut | None:
        """Retrieves the configured bank account for a Fandom, or None."""
        fandom = await FandomService._resolve_fandom(db, identifier)
        res = await db.execute(
            select(FandomBankAccount).where(FandomBankAccount.fandom_id == fandom.id)
        )
        acc = res.scalar_one_or_none()
        return FandomBankAccountOut.model_validate(acc) if acc else None

    @staticmethod
    async def upsert_bank_account(
        db: AsyncSession,
        identifier: str,
        current_user: User,
        data: FandomBankAccountUpsert,
    ) -> FandomBankAccountOut:
        """Creates or updates the Fandom's receiving bank account (Owner only)."""
        fandom = await FandomService._resolve_fandom(db, identifier)
        await BillingService._require_fandom_owner_or_admin(db, fandom, current_user)

        res = await db.execute(
            select(FandomBankAccount).where(FandomBankAccount.fandom_id == fandom.id)
        )
        acc = res.scalar_one_or_none()
        if acc is None:
            acc = FandomBankAccount(
                fandom_id=fandom.id,
                bank_code=data.bank_code.strip(),
                account_number=data.account_number.strip(),
                account_name=data.account_name.strip().upper(),
                is_active=data.is_active,
            )
            db.add(acc)
        else:
            acc.bank_code = data.bank_code.strip()
            acc.account_number = data.account_number.strip()
            acc.account_name = data.account_name.strip().upper()
            acc.is_active = data.is_active

        # Isolated third-party account activation hook (Adapter Pattern)
        # Allows replacing Sandbox token verification with OAuth2 without altering billing logic
        connector = get_sepay_account_connector()
        activation = await connector.activate_bank_account(
            bank_code=acc.bank_code,
            account_number=acc.account_number,
            account_name=acc.account_name,
            fandom_id=fandom.id,
        )

        acc.sepay_account_id = activation.sepay_account_id
        acc.activation_mode = activation.activation_mode
        acc.is_verified = activation.is_verified
        acc.verified_at = datetime.now(timezone.utc) if activation.is_verified else None
        acc.activation_note = activation.activation_note

        await db.commit()
        await db.refresh(acc)
        return FandomBankAccountOut.model_validate(acc)

    # ------------------------------------------------------------------
    # 2. Product Management: Membership Tiers (Paid Roles, Max 4)
    # ------------------------------------------------------------------

    @staticmethod
    async def list_membership_tiers(
        db: AsyncSession, identifier: str, current_user: User | None = None
    ) -> FandomMembershipsListOut:
        """Lists all paid Membership Tier Roles (`is_membership_tier = True`) for a Fandom."""
        fandom = await FandomService._resolve_fandom(db, identifier)
        bank_res = await db.execute(
            select(FandomBankAccount).where(FandomBankAccount.fandom_id == fandom.id)
        )
        bank_acc = bank_res.scalar_one_or_none()

        tiers_res = await db.execute(
            select(Role)
            .where(Role.fandom_id == fandom.id, Role.is_membership_tier.is_(True))
            .order_by(
                Role.tier_level.asc().nulls_last(),
                Role.price_fiat_vnd.asc().nulls_last(),
            )
        )
        tiers = list(tiers_res.scalars().all())

        owned_expiry: dict[uuid.UUID, datetime | None] = {}
        owned_ids: set[uuid.UUID] = set()
        now = datetime.now(timezone.utc)

        if current_user is not None and tiers:
            mr_res = await db.execute(
                select(MemberRole).where(
                    MemberRole.fandom_id == fandom.id,
                    MemberRole.user_id == current_user.id,
                    MemberRole.role_id.in_([t.id for t in tiers]),
                )
            )
            for mr in mr_res.scalars().all():
                if mr.expires_at is None or mr.expires_at > now:
                    owned_ids.add(mr.role_id)
                    owned_expiry[mr.role_id] = mr.expires_at

        return FandomMembershipsListOut(
            fandom_id=fandom.id,
            bank_configured=bool(bank_acc and bank_acc.is_active),
            bank_account=(
                FandomBankAccountOut.model_validate(bank_acc) if bank_acc else None
            ),
            tiers=[
                serialize_tier_out(t, t.id in owned_ids, owned_expiry.get(t.id))
                for t in tiers
            ],
        )

    @staticmethod
    async def create_membership_tier(
        db: AsyncSession,
        identifier: str,
        current_user: User,
        data: MembershipTierCreate,
    ) -> MembershipTierOut:
        """Creates a new paid Membership Tier Role (`is_membership_tier = True`, max 4 per Fandom)."""
        fandom = await FandomService._resolve_fandom(db, identifier)
        await BillingService._require_fandom_owner_or_admin(db, fandom, current_user)

        count_res = await db.execute(
            select(func.count(Role.id)).where(
                Role.fandom_id == fandom.id, Role.is_membership_tier.is_(True)
            )
        )
        current_count = int(count_res.scalar() or 0)
        if current_count >= MAX_MEMBERSHIP_TIERS_PER_FANDOM:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Mỗi Fandom chỉ được phép tạo tối đa {MAX_MEMBERSHIP_TIERS_PER_FANDOM} gói Hội viên trả phí.",
            )

        dup_res = await db.execute(
            select(Role.id).where(
                Role.fandom_id == fandom.id,
                func.lower(Role.name) == data.name.strip().lower(),
            )
        )
        if dup_res.scalar_one_or_none() is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Tên gói/vai trò '{data.name.strip()}' đã tồn tại trong Fandom.",
            )

        tier_role = Role(
            fandom_id=fandom.id,
            name=data.name.strip(),
            color_hex=data.color_hex,
            icon_url=data.icon_url,
            priority=data.priority,
            permissions_bitmask=compute_tier_permissions_bitmask(
                data.permissions_bitmask
            ),
            membership_perks_bitmask=int(data.membership_perks_bitmask),
            is_preset_mod=False,
            is_membership_tier=True,
            tier_level=data.tier_level or (current_count + 1),
            price_fiat_vnd=data.price_fiat_vnd,
            duration_days=data.duration_days,
        )
        db.add(tier_role)
        await db.commit()
        await db.refresh(tier_role)
        await _emit_billing_event(fandom_id=str(fandom.id), action="tier_created")
        return serialize_tier_out(tier_role)

    @staticmethod
    async def update_membership_tier(
        db: AsyncSession,
        identifier: str,
        role_id: uuid.UUID,
        current_user: User,
        data: MembershipTierUpdate,
    ) -> MembershipTierOut:
        """Updates an existing paid Membership Tier Role."""
        fandom = await FandomService._resolve_fandom(db, identifier)
        await BillingService._require_fandom_owner_or_admin(db, fandom, current_user)

        res = await db.execute(
            select(Role).where(
                Role.id == role_id,
                Role.fandom_id == fandom.id,
                Role.is_membership_tier.is_(True),
            )
        )
        tier_role = res.scalar_one_or_none()
        if tier_role is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Không tìm thấy gói Hội viên trong Fandom này.",
            )

        for field, value in data.model_dump(exclude_unset=True).items():
            if value is not None:
                setattr(
                    tier_role,
                    field,
                    value.strip() if isinstance(value, str) and field == "name" else value,
                )

        await db.commit()
        await db.refresh(tier_role)
        from app.core.permissions import invalidate_fandom_permissions

        await invalidate_fandom_permissions(fandom.id)
        await _emit_billing_event(fandom_id=str(fandom.id), action="tier_updated")
        return serialize_tier_out(tier_role)

    @staticmethod
    async def delete_membership_tier(
        db: AsyncSession,
        identifier: str,
        role_id: uuid.UUID,
        current_user: User,
    ) -> dict[str, str]:
        """Deletes a paid Membership Tier Role."""
        fandom = await FandomService._resolve_fandom(db, identifier)
        await BillingService._require_fandom_owner_or_admin(db, fandom, current_user)

        res = await db.execute(
            select(Role).where(
                Role.id == role_id,
                Role.fandom_id == fandom.id,
                Role.is_membership_tier.is_(True),
            )
        )
        tier_role = res.scalar_one_or_none()
        if tier_role is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Không tìm thấy gói Hội viên để xóa.",
            )

        await db.delete(tier_role)
        await db.commit()
        from app.core.permissions import invalidate_fandom_permissions

        await invalidate_fandom_permissions(fandom.id)
        await _emit_billing_event(fandom_id=str(fandom.id), action="tier_deleted")
        return {"message": f"Đã xóa gói Hội viên '{tier_role.name}' thành công."}

    # ------------------------------------------------------------------
    # 3. Order Creation & Lifecycle
    # ------------------------------------------------------------------

    @staticmethod
    async def create_order(
        db: AsyncSession,
        identifier: str,
        current_user: User,
        data: PaymentOrderCreate,
    ) -> PaymentOrderOut:
        """Creates a new `PaymentOrder` with frozen product pricing and a SePay VietQR URL."""
        fandom = await FandomService._resolve_fandom(db, identifier)
        await BillingService._require_active_member(db, fandom, current_user.id)

        role_res = await db.execute(
            select(Role).where(
                Role.id == data.role_id,
                Role.fandom_id == fandom.id,
                Role.is_membership_tier.is_(True),
            )
        )
        tier_role = role_res.scalar_one_or_none()
        if tier_role is None or not tier_role.price_fiat_vnd:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Gói Hội viên không tồn tại hoặc chưa thiết lập giá bán.",
            )

        bank_res = await db.execute(
            select(FandomBankAccount).where(
                FandomBankAccount.fandom_id == fandom.id,
                FandomBankAccount.is_active.is_(True),
            )
        )
        bank_acc = bank_res.scalar_one_or_none()
        if bank_acc is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Chủ Fandom chưa thiết lập tài khoản ngân hàng nhận thanh toán SePay.",
            )

        order_code = await BillingService._generate_unique_order_code(db)
        now = datetime.now(timezone.utc)
        amount_vnd = int(tier_role.price_fiat_vnd)

        order = PaymentOrder(
            order_code=order_code,
            user_id=current_user.id,
            fandom_id=fandom.id,
            role_id=tier_role.id,
            role_name_snapshot=tier_role.name,
            amount_vnd=amount_vnd,
            paid_amount_vnd=0,
            duration_days=int(tier_role.duration_days or 30),
            bank_code=bank_acc.bank_code,
            account_number=bank_acc.account_number,
            account_name=bank_acc.account_name,
            qr_url=build_sepay_qr_url(
                bank_acc.bank_code, bank_acc.account_number, amount_vnd, order_code
            ),
            status="PENDING",
            expires_at=now + timedelta(minutes=settings.SEPAY_ORDER_TTL_MINUTES),
        )
        db.add(order)
        await db.commit()
        await db.refresh(order)
        return serialize_order_out(order, transactions=[])

    @staticmethod
    async def create_donation_order(
        db: AsyncSession,
        identifier: str,
        current_user: User,
        data: DonationOrderCreate,
    ) -> PaymentOrderOut:
        """Creates a direct donation `PaymentOrder` with SePay VietQR checkout."""
        fandom = await FandomService._resolve_fandom(db, identifier)
        await BillingService._require_active_member(db, fandom, current_user.id)

        bank_res = await db.execute(
            select(FandomBankAccount).where(FandomBankAccount.fandom_id == fandom.id)
        )
        bank_acc = bank_res.scalar_one_or_none()
        if bank_acc is None or not bank_acc.is_active:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Fandom chưa liên kết hoặc đã tắt tài khoản ngân hàng nhận ủng hộ.",
            )

        target_channel_id = data.target_channel_id
        if target_channel_id is not None:
            from app.modules.chat.models import Channel

            ch_res = await db.execute(
                select(Channel.id).where(
                    Channel.id == target_channel_id,
                    Channel.fandom_id == fandom.id,
                )
            )
            if ch_res.scalar_one_or_none() is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Không tìm thấy kênh giao lưu mục tiêu trong Fandom này.",
                )

        order_code = await BillingService._generate_unique_order_code(db)
        now = datetime.now(timezone.utc)
        amount_vnd = int(data.amount_vnd)
        clean_message = data.donation_message.strip() if data.donation_message else None

        order = PaymentOrder(
            order_code=order_code,
            order_type="DONATION",
            user_id=current_user.id,
            fandom_id=fandom.id,
            role_id=None,
            role_name_snapshot="Ủng hộ trực tiếp Creator",
            donation_message=clean_message,
            target_channel_id=target_channel_id,
            amount_vnd=amount_vnd,
            paid_amount_vnd=0,
            duration_days=0,
            bank_code=bank_acc.bank_code,
            account_number=bank_acc.account_number,
            account_name=bank_acc.account_name,
            qr_url=build_sepay_qr_url(
                bank_acc.bank_code, bank_acc.account_number, amount_vnd, order_code
            ),
            status="PENDING",
            expires_at=now + timedelta(minutes=settings.SEPAY_ORDER_TTL_MINUTES),
        )
        db.add(order)
        await db.commit()
        await db.refresh(order)
        return serialize_order_out(order, transactions=[])

    @staticmethod
    async def list_recent_donations(
        db: AsyncSession,
        identifier: str,
        limit: int = 20,
    ) -> list[DonationHonorOut]:
        """Returns recent paid direct donations for displaying real-time honor alerts."""
        fandom = await FandomService._resolve_fandom(db, identifier)
        res = await db.execute(
            select(PaymentOrder, User)
            .join(User, User.id == PaymentOrder.user_id)
            .where(
                PaymentOrder.fandom_id == fandom.id,
                PaymentOrder.order_type == "DONATION",
                PaymentOrder.status.in_(("PAID", "OVERPAID")),
            )
            .order_by(PaymentOrder.paid_at.desc(), PaymentOrder.created_at.desc())
            .limit(max(1, min(limit, 100)))
        )
        items: list[DonationHonorOut] = []
        for order, user in res.all():
            items.append(
                DonationHonorOut(
                    order_code=order.order_code,
                    fandom_id=order.fandom_id,
                    user_id=user.id,
                    username=user.username,
                    display_name=user.display_name,
                    avatar_url=user.avatar_url,
                    amount_vnd=int(order.paid_amount_vnd or order.amount_vnd),
                    donation_message=order.donation_message,
                    target_channel_id=order.target_channel_id,
                    paid_at=order.paid_at or order.created_at,
                )
            )
        return items

    @staticmethod
    async def _honor_direct_donation_realtime(
        db: AsyncSession,
        order: PaymentOrder,
        webhook_received_at_ms: int,
    ) -> None:
        """Persists a highlight message in chat and emits `donation_honored` over Socket.IO."""
        try:
            from app.main import sio
            from app.modules.chat.models import Channel, Message

            donor_res = await db.execute(select(User).where(User.id == order.user_id))
            donor = donor_res.scalar_one_or_none()
            donor_name = donor.display_name if donor else "Thành viên"
            donor_username = donor.username if donor else "member"
            donor_avatar = donor.avatar_url if donor else None
            amount_vnd = int(order.paid_amount_vnd or order.amount_vnd)
            formatted_amount = f"{amount_vnd:,}".replace(",", ".")
            msg_suffix = f" — \"{order.donation_message}\"" if order.donation_message else ""
            honor_text = (
                f"🎉 [Vinh danh ủng hộ] {donor_name} vừa ủng hộ trực tiếp "
                f"{formatted_amount}đ cho Creator!{msg_suffix}"
            )

            # Resolve target text channel for persisting the honor message
            chat_channel_id: uuid.UUID | None = None
            if order.target_channel_id is not None:
                ch_res = await db.execute(
                    select(Channel).where(
                        Channel.id == order.target_channel_id,
                        Channel.fandom_id == order.fandom_id,
                    )
                )
                ch = ch_res.scalar_one_or_none()
                if ch is not None and ch.type == "TEXT":
                    chat_channel_id = ch.id

            if chat_channel_id is None:
                fallback_res = await db.execute(
                    select(Channel)
                    .where(
                        Channel.fandom_id == order.fandom_id,
                        Channel.type == "TEXT",
                        Channel.is_announcement.is_(False),
                    )
                    .order_by(Channel.position.asc(), Channel.created_at.asc())
                    .limit(1)
                )
                fallback_ch = fallback_res.scalar_one_or_none()
                if fallback_ch is not None:
                    chat_channel_id = fallback_ch.id

            if chat_channel_id is not None:
                honor_msg = Message(
                    channel_id=chat_channel_id,
                    sender_id=order.user_id,
                    content=honor_text,
                    attachments=[],
                    reactions={},
                )
                db.add(honor_msg)
                await db.commit()
                await db.refresh(honor_msg)
                await sio.emit(
                    "new_message",
                    {
                        "id": str(honor_msg.id),
                        "channel_id": str(chat_channel_id),
                        "sender_id": str(order.user_id),
                        "sender_username": donor_username,
                        "sender_display_name": donor_name,
                        "sender_avatar_url": donor_avatar,
                        "content": honor_text,
                        "created_at": honor_msg.created_at.isoformat(),
                        "is_donation_honor": True,
                    },
                    room=f"channel:{chat_channel_id}",
                )

            emitted_at_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
            honor_payload = {
                "order_code": order.order_code,
                "fandom_id": str(order.fandom_id),
                "user_id": str(order.user_id),
                "username": donor_username,
                "display_name": donor_name,
                "avatar_url": donor_avatar,
                "amount_vnd": amount_vnd,
                "donation_message": order.donation_message,
                "target_channel_id": str(order.target_channel_id) if order.target_channel_id else None,
                "chat_channel_id": str(chat_channel_id) if chat_channel_id else None,
                "paid_at": (order.paid_at or datetime.now(timezone.utc)).isoformat(),
                "webhook_received_at_ms": webhook_received_at_ms,
                "emitted_at_ms": emitted_at_ms,
            }
            await sio.emit("donation_honored", honor_payload, room=f"fandom:{order.fandom_id}")
            if order.target_channel_id is not None:
                await sio.emit(
                    "donation_honored",
                    honor_payload,
                    room=f"channel:{order.target_channel_id}",
                )
        except Exception:
            pass

    @staticmethod
    async def get_order(
        db: AsyncSession, order_code: str, current_user: User
    ) -> PaymentOrderOut:
        """Retrieves an order by `order_code`, lazily marking expired PENDING orders."""
        res = await db.execute(
            select(PaymentOrder).where(
                PaymentOrder.order_code == order_code.strip().upper()
            )
        )
        order = res.scalar_one_or_none()
        if order is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Không tìm thấy đơn hàng.",
            )

        fandom = await FandomService._resolve_fandom(db, str(order.fandom_id))
        if order.user_id != current_user.id:
            await BillingService._require_fandom_owner_or_admin(
                db, fandom, current_user
            )

        if order.status == "PENDING" and datetime.now(timezone.utc) > order.expires_at:
            order.status = "EXPIRED"
            await db.commit()
            await db.refresh(order)

        tx_res = await db.execute(
            select(PaymentTransaction)
            .where(PaymentTransaction.order_id == order.id)
            .order_by(PaymentTransaction.created_at.asc())
        )
        txs = list(tx_res.scalars().all())

        member_role_expires_at: datetime | None = None
        if order.role_id is not None and order.status in ("PAID", "OVERPAID"):
            mr_res = await db.execute(
                select(MemberRole.expires_at).where(
                    MemberRole.fandom_id == order.fandom_id,
                    MemberRole.user_id == order.user_id,
                    MemberRole.role_id == order.role_id,
                )
            )
            member_role_expires_at = mr_res.scalar_one_or_none()

        return serialize_order_out(order, txs, member_role_expires_at)

    @staticmethod
    async def cancel_order(
        db: AsyncSession, order_code: str, current_user: User
    ) -> PaymentOrderOut:
        """Cancels a PENDING order belonging to `current_user`."""
        res = await db.execute(
            select(PaymentOrder).where(
                PaymentOrder.order_code == order_code.strip().upper()
            )
        )
        order = res.scalar_one_or_none()
        if order is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Không tìm thấy đơn hàng.",
            )
        if order.user_id != current_user.id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Bạn không có quyền hủy đơn hàng của người khác.",
            )
        if order.status != "PENDING":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Không thể hủy đơn hàng đang ở trạng thái {order.status}.",
            )

        order.status = "CANCELLED"
        await db.commit()
        await db.refresh(order)
        return serialize_order_out(order, transactions=[])

    # ------------------------------------------------------------------
    # 4. SePay Webhook ACID Orchestration & 3-Way Matching
    # ------------------------------------------------------------------

    @staticmethod
    async def _recover_idempotent_replay(
        db: AsyncSession, sepay_tx_id: int
    ) -> SepayWebhookResponse | None:
        """Rolls back a failed duplicate insert and returns an idempotent 200 OK response."""
        await db.rollback()
        existing_res = await db.execute(
            select(PaymentTransaction).where(
                PaymentTransaction.sepay_transaction_id == sepay_tx_id
            )
        )
        existing_tx = existing_res.scalar_one_or_none()
        if existing_tx is None:
            return None
        return SepayWebhookResponse(
            success=True,
            idempotent_replay=True,
            reconciliation_status=existing_tx.reconciliation_status,
            order_code=existing_tx.code,
            order_status=None,
            message=f"Giao dịch SePay #{sepay_tx_id} đã được xử lý trước đó (Idempotency Replay).",
        )

    @staticmethod
    async def process_sepay_webhook(
        db: AsyncSession, payload: SepayWebhookPayload
    ) -> SepayWebhookResponse:
        """Processes an incoming SePay webhook inside an atomic PostgreSQL ACID transaction."""
        from sqlalchemy.exc import IntegrityError

        existing_res = await db.execute(
            select(PaymentTransaction).where(
                PaymentTransaction.sepay_transaction_id == payload.id
            )
        )
        existing_tx = existing_res.scalar_one_or_none()
        if existing_tx is not None:
            return SepayWebhookResponse(
                success=True,
                idempotent_replay=True,
                reconciliation_status=existing_tx.reconciliation_status,
                order_code=existing_tx.code,
                order_status=None,
                message=f"Giao dịch SePay #{payload.id} đã được xử lý trước đó (Idempotency Replay).",
            )

        extracted_code = extract_sepay_order_code(payload)
        now = datetime.now(timezone.utc)

        if (payload.transferType or "").lower() != "in":
            tx = build_transaction_entity(
                payload=payload,
                reconciliation_status="IGNORED_OUTGOING",
                audit_note="Giao dịch tiền ra (transferType=out), chỉ lưu vết kiểm toán.",
                code=extracted_code,
            )
            db.add(tx)
            try:
                await db.commit()
                await db.refresh(tx)
            except IntegrityError:
                recovered = await BillingService._recover_idempotent_replay(db, payload.id)
                if recovered is not None:
                    return recovered
                raise
            return SepayWebhookResponse(
                success=True,
                idempotent_replay=False,
                reconciliation_status=tx.reconciliation_status,
                order_code=extracted_code,
                order_status=None,
                message=tx.audit_note or "",
            )

        order: PaymentOrder | None = None
        if extracted_code:
            order_res = await db.execute(
                select(PaymentOrder)
                .where(PaymentOrder.order_code == extracted_code)
                .with_for_update()
            )
            order = order_res.scalar_one_or_none()

        # Re-check idempotency after acquiring row lock on order
        post_lock_res = await db.execute(
            select(PaymentTransaction).where(
                PaymentTransaction.sepay_transaction_id == payload.id
            )
        )
        post_lock_tx = post_lock_res.scalar_one_or_none()
        if post_lock_tx is not None:
            rec_status = post_lock_tx.reconciliation_status
            rec_code = post_lock_tx.code
            await db.rollback()
            return SepayWebhookResponse(
                success=True,
                idempotent_replay=True,
                reconciliation_status=rec_status,
                order_code=rec_code,
                order_status=None,
                message=f"Giao dịch SePay #{payload.id} đã được xử lý trước đó (Idempotency Replay).",
            )

        if order is None:
            orphan_fandom_id: uuid.UUID | None = None
            if payload.accountNumber:
                acc_res = await db.execute(
                    select(FandomBankAccount.fandom_id).where(
                        FandomBankAccount.account_number == payload.accountNumber.strip()
                    )
                )
                orphan_fandom_id = acc_res.scalar_one_or_none()

            tx = build_transaction_entity(
                payload=payload,
                reconciliation_status="UNMATCHED_ORDER",
                audit_note=(
                    f"Không tìm thấy đơn hàng khớp mã '{extracted_code or 'TRỐNG'}'. "
                    "Đã lưu vết giao dịch mồ côi chờ Chủ Fandom đối soát thủ công."
                ),
                code=extracted_code,
                fandom_id=orphan_fandom_id,
            )
            db.add(tx)
            try:
                await db.commit()
                await db.refresh(tx)
            except IntegrityError:
                recovered = await BillingService._recover_idempotent_replay(db, payload.id)
                if recovered is not None:
                    return recovered
                raise
            return SepayWebhookResponse(
                success=True,
                idempotent_replay=False,
                reconciliation_status=tx.reconciliation_status,
                order_code=extracted_code,
                order_status=None,
                message=tx.audit_note or "",
            )

        decision = evaluate_3way_reconciliation(order, payload.transferAmount, now)
        order.status = decision.new_order_status
        order.paid_amount_vnd = decision.new_paid_amount_vnd
        if decision.mark_paid_timestamp:
            order.paid_at = now

        provisioned_until: datetime | None = None
        if decision.should_provision_role and order.role_id is not None:
            provisioned_until = await BillingService._provision_membership_role_atomic(
                db, order.fandom_id, order.user_id, order.role_id, order.duration_days, now
            )

        audit_note = decision.audit_note
        if provisioned_until is not None:
            audit_note = f"{audit_note} Hạn hội viên đến {provisioned_until.strftime('%d/%m/%Y %H:%M UTC')}."

        tx = build_transaction_entity(
            payload=payload,
            reconciliation_status=decision.reconciliation_status,
            audit_note=audit_note,
            code=order.order_code,
            order_id=order.id,
            user_id=order.user_id,
            fandom_id=order.fandom_id,
        )
        db.add(tx)
        try:
            await db.commit()
            await db.refresh(tx)
        except IntegrityError:
            recovered = await BillingService._recover_idempotent_replay(db, payload.id)
            if recovered is not None:
                return recovered
            raise

        if decision.should_provision_role:
            from app.core.permissions import invalidate_member_permissions

            await invalidate_member_permissions(order.fandom_id, order.user_id)
            webhook_ts_ms = int(now.timestamp() * 1000)
            is_donation = getattr(order, "order_type", "MEMBERSHIP") == "DONATION"
            if is_donation:
                await BillingService._honor_direct_donation_realtime(
                    db=db,
                    order=order,
                    webhook_received_at_ms=webhook_ts_ms,
                )
            await BillingService._refresh_leaderboard_cache_and_emit(
                db=db,
                fandom_id=order.fandom_id,
                webhook_received_at_ms=webhook_ts_ms,
                order_code=order.order_code,
            )
            await _emit_billing_event(
                fandom_id=str(order.fandom_id),
                action="donation_honored" if is_donation else "membership_activated",
                target_user_id=str(order.user_id),
                order_code=order.order_code,
                order_status=order.status,
                reconciliation_status=decision.reconciliation_status,
                webhook_received_at_ms=webhook_ts_ms,
            )

        return SepayWebhookResponse(
            success=True,
            idempotent_replay=False,
            reconciliation_status=tx.reconciliation_status,
            order_code=order.order_code,
            order_status=order.status,
            message=audit_note,
        )

    @staticmethod
    async def simulate_sepay_webhook(
        db: AsyncSession, data: SepaySimulateRequest
    ) -> SepayWebhookResponse:
        """Simulates a signed SePay webhook notification for local testing and sandbox demos."""
        res = await db.execute(
            select(PaymentOrder).where(
                PaymentOrder.order_code == data.order_code.strip().upper()
            )
        )
        order = res.scalar_one_or_none()
        payload = build_simulated_sepay_payload(data, order)
        return await BillingService.process_sepay_webhook(db=db, payload=payload)

    # ------------------------------------------------------------------
    # 5. Audit Trail Ledger & Manual Reconciliation
    # ------------------------------------------------------------------

    @staticmethod
    async def get_fandom_ledger(
        db: AsyncSession,
        identifier: str,
        current_user: User,
        status_filter: str | None = None,
    ) -> FandomLedgerResponse:
        """Returns the financial Audit Trail (Transactions + Orders) for the Fandom Owner."""
        fandom = await FandomService._resolve_fandom(db, identifier)
        await BillingService._require_fandom_owner_or_admin(db, fandom, current_user)

        tx_stmt = (
            select(PaymentTransaction)
            .where(PaymentTransaction.fandom_id == fandom.id)
            .order_by(PaymentTransaction.created_at.desc())
        )
        if status_filter and status_filter.upper() != "ALL":
            tx_stmt = tx_stmt.where(
                PaymentTransaction.reconciliation_status == status_filter.upper()
            )
        tx_res = await db.execute(tx_stmt.limit(100))
        transactions = list(tx_res.scalars().all())

        orders_res = await db.execute(
            select(PaymentOrder)
            .where(PaymentOrder.fandom_id == fandom.id)
            .order_by(PaymentOrder.created_at.desc())
            .limit(100)
        )
        orders = list(orders_res.scalars().all())

        rev_res = await db.execute(
            select(func.coalesce(func.sum(PaymentTransaction.transfer_amount), 0)).where(
                PaymentTransaction.fandom_id == fandom.id,
                PaymentTransaction.transfer_type == "in",
                PaymentTransaction.reconciliation_status.in_(
                    ("MATCHED", "OVERPAID", "MANUAL_MATCHED")
                ),
            )
        )
        total_revenue_vnd = int(rev_res.scalar() or 0)

        return build_fandom_ledger_response(
            fandom.id, total_revenue_vnd, orders, transactions
        )

    @staticmethod
    async def resolve_transaction_manually(
        db: AsyncSession,
        identifier: str,
        transaction_id: uuid.UUID,
        current_user: User,
        data: ManualTransactionResolveRequest,
    ) -> PaymentTransactionOut:
        """Allows the Fandom Owner to manually link & approve a discrepant transaction."""
        fandom = await FandomService._resolve_fandom(db, identifier)
        await BillingService._require_fandom_owner_or_admin(db, fandom, current_user)

        tx_res = await db.execute(
            select(PaymentTransaction)
            .where(PaymentTransaction.id == transaction_id)
            .with_for_update()
        )
        tx = tx_res.scalar_one_or_none()
        if tx is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Không tìm thấy vết giao dịch cần đối soát.",
            )

        target_code = data.order_code.strip().upper()
        order_res = await db.execute(
            select(PaymentOrder)
            .where(
                PaymentOrder.order_code == target_code,
                PaymentOrder.fandom_id == fandom.id,
            )
            .with_for_update()
        )
        order = order_res.scalar_one_or_none()
        if order is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Không tìm thấy đơn hàng '{target_code}' thuộc Fandom này.",
            )

        now = datetime.now(timezone.utc)
        order.paid_amount_vnd = (order.paid_amount_vnd or 0) + int(tx.transfer_amount)
        order.status = "PAID"
        order.paid_at = now

        tx.order_id = order.id
        tx.user_id = order.user_id
        tx.fandom_id = fandom.id
        tx.reconciliation_status = "MANUAL_MATCHED"

        provisioned_until: datetime | None = None
        if order.role_id is not None:
            provisioned_until = await BillingService._provision_membership_role_atomic(
                db, order.fandom_id, order.user_id, order.role_id, order.duration_days, now
            )

        note_suffix = f" ({data.note})" if data.note else ""
        exp_text = (
            f" Hạn hội viên đến {provisioned_until.strftime('%d/%m/%Y %H:%M UTC')}."
            if provisioned_until
            else ""
        )
        tx.audit_note = f"Đã được Chủ Fandom đối soát thủ công vào đơn {order.order_code}{note_suffix}.{exp_text}"

        await db.commit()
        await db.refresh(tx)

        from app.core.permissions import invalidate_member_permissions

        await invalidate_member_permissions(order.fandom_id, order.user_id)
        webhook_ts_ms = int(now.timestamp() * 1000)
        is_donation = getattr(order, "order_type", "MEMBERSHIP") == "DONATION"
        if is_donation:
            await BillingService._honor_direct_donation_realtime(
                db=db,
                order=order,
                webhook_received_at_ms=webhook_ts_ms,
            )
        await BillingService._refresh_leaderboard_cache_and_emit(
            db=db,
            fandom_id=order.fandom_id,
            webhook_received_at_ms=webhook_ts_ms,
            order_code=order.order_code,
        )

        await _emit_billing_event(
            fandom_id=str(order.fandom_id),
            action="donation_honored" if is_donation else "membership_activated",
            target_user_id=str(order.user_id),
            order_code=order.order_code,
            order_status=order.status,
            reconciliation_status="MANUAL_MATCHED",
            webhook_received_at_ms=webhook_ts_ms,
        )

        return serialize_transaction_out(tx, order.order_code)

    # ------------------------------------------------------------------
    # 6. Dual-Tab Membership Leaderboard (Spending & Streak) + Redis Cache
    # ------------------------------------------------------------------

    LEADERBOARD_CACHE_TTL_SECONDS: int = 300

    @staticmethod
    def _leaderboard_snapshot_key(fandom_id: uuid.UUID) -> str:
        return f"leaderboard:snapshot:{fandom_id}"

    @staticmethod
    def _leaderboard_spending_zset_key(fandom_id: uuid.UUID) -> str:
        return f"leaderboard:spending:{fandom_id}"

    @staticmethod
    def _leaderboard_streak_zset_key(fandom_id: uuid.UUID) -> str:
        return f"leaderboard:streak:{fandom_id}"

    @staticmethod
    async def _compute_raw_leaderboard_from_db(
        db: AsyncSession,
        fandom_id: uuid.UUID,
    ) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
        """Computes raw spending and streak leaderboard rows directly from PostgreSQL."""
        now = datetime.now(timezone.utc)

        roles_res = await db.execute(
            select(Role).where(
                Role.fandom_id == fandom_id,
                Role.is_membership_tier.is_(True),
            )
        )
        tier_roles_by_id: dict[uuid.UUID, Role] = {
            r.id: r for r in roles_res.scalars().all()
        }

        orders_res = await db.execute(
            select(PaymentOrder, User)
            .join(User, User.id == PaymentOrder.user_id)
            .where(
                PaymentOrder.fandom_id == fandom_id,
                PaymentOrder.status.in_(("PAID", "OVERPAID")),
            )
        )
        spending_by_user: dict[uuid.UUID, dict[str, object]] = {}
        for order, user in orders_res.all():
            effective_paid = int(order.paid_amount_vnd or order.amount_vnd or 0)
            role_obj = tier_roles_by_id.get(order.role_id) if order.role_id else None
            tier_level = int(role_obj.tier_level or 1) if role_obj else 0
            tier_name = role_obj.name if role_obj else order.role_name_snapshot
            tier_color = (role_obj.color_hex if role_obj else None) or "#7C4DFF"

            existing = spending_by_user.get(user.id)
            if existing is None:
                spending_by_user[user.id] = {
                    "user_id": user.id,
                    "username": user.username,
                    "display_name": user.display_name,
                    "avatar_url": user.avatar_url,
                    "total_spent_vnd": effective_paid,
                    "paid_orders_count": 1,
                    "highest_tier_name": tier_name,
                    "highest_tier_level": tier_level,
                    "highest_tier_color_hex": tier_color,
                }
            else:
                existing["total_spent_vnd"] = (
                    int(existing["total_spent_vnd"]) + effective_paid
                )
                existing["paid_orders_count"] = int(existing["paid_orders_count"]) + 1
                if tier_level >= int(existing.get("highest_tier_level") or 0):
                    existing["highest_tier_name"] = tier_name
                    existing["highest_tier_level"] = tier_level
                    existing["highest_tier_color_hex"] = tier_color

        mr_res = await db.execute(
            select(MemberRole, Role, User)
            .join(Role, Role.id == MemberRole.role_id)
            .join(User, User.id == MemberRole.user_id)
            .where(
                MemberRole.fandom_id == fandom_id,
                Role.is_membership_tier.is_(True),
            )
        )
        streak_by_user: dict[uuid.UUID, dict[str, object]] = {}
        for mr, role, user in mr_res.all():
            is_active = mr.expires_at is None or mr.expires_at > now
            candidate = {
                "user_id": user.id,
                "username": user.username,
                "display_name": user.display_name,
                "avatar_url": user.avatar_url,
                "streak_count": int(mr.streak_count or 1),
                "streak_days": int(mr.streak_days or role.duration_days or 30),
                "tier_name": role.name,
                "tier_level": int(role.tier_level or 1),
                "tier_color_hex": role.color_hex or "#7C4DFF",
                "streak_started_at": mr.streak_started_at or mr.assigned_at,
                "expires_at": mr.expires_at,
                "is_active": is_active,
            }
            existing_streak = streak_by_user.get(user.id)
            if existing_streak is None or (
                candidate["streak_count"],
                candidate["streak_days"],
                candidate["tier_level"],
            ) > (
                existing_streak["streak_count"],
                existing_streak["streak_days"],
                existing_streak["tier_level"],
            ):
                streak_by_user[user.id] = candidate

        return list(spending_by_user.values()), list(streak_by_user.values())

    @staticmethod
    async def _write_leaderboard_to_redis(
        fandom_id: uuid.UUID,
        leaderboard: FandomLeaderboardOut,
        redis: object | None = None,
    ) -> None:
        """Persists full leaderboard snapshot and ZSET rankings to Redis."""
        try:
            if redis is None:
                from app.core.redis import redis_client

                redis = redis_client

            ttl = BillingService.LEADERBOARD_CACHE_TTL_SECONDS
            snap_key = BillingService._leaderboard_snapshot_key(fandom_id)
            await redis.set(snap_key, leaderboard.model_dump_json(), ex=ttl)

            spending_key = BillingService._leaderboard_spending_zset_key(fandom_id)
            streak_key = BillingService._leaderboard_streak_zset_key(fandom_id)
            await redis.delete(spending_key, streak_key)

            if leaderboard.spending_leaderboard:
                await redis.zadd(
                    spending_key,
                    {
                        str(item.user_id): float(item.total_spent_vnd)
                        for item in leaderboard.spending_leaderboard
                    },
                )
                await redis.expire(spending_key, ttl)

            if leaderboard.streak_leaderboard:
                await redis.zadd(
                    streak_key,
                    {
                        str(item.user_id): float(
                            item.streak_count * 1_000_000
                            + item.streak_days * 10
                            + item.tier_level
                        )
                        for item in leaderboard.streak_leaderboard
                    },
                )
                await redis.expire(streak_key, ttl)
        except Exception:
            pass

    @staticmethod
    async def _refresh_leaderboard_cache_and_emit(
        db: AsyncSession,
        fandom_id: uuid.UUID,
        webhook_received_at_ms: int | None = None,
        order_code: str | None = None,
        redis: object | None = None,
    ) -> FandomLeaderboardOut | None:
        """Rebuilds Redis leaderboard cache after a successful payment and emits Socket.IO update."""
        try:
            raw_spending, raw_streaks = await BillingService._compute_raw_leaderboard_from_db(
                db, fandom_id
            )
            full_lb = build_fandom_leaderboard_response(
                fandom_id=fandom_id,
                raw_spending=raw_spending,
                raw_streaks=raw_streaks,
                current_user_id=None,
                limit=500,
            )
            await BillingService._write_leaderboard_to_redis(fandom_id, full_lb, redis=redis)

            from app.main import sio

            emitted_at_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
            top_50 = full_lb.model_copy(
                update={
                    "spending_leaderboard": full_lb.spending_leaderboard[:50],
                    "streak_leaderboard": full_lb.streak_leaderboard[:50],
                }
            )
            event_payload = {
                "fandom_id": str(fandom_id),
                "order_code": order_code,
                "webhook_received_at_ms": webhook_received_at_ms or emitted_at_ms,
                "emitted_at_ms": emitted_at_ms,
                "leaderboard": top_50.model_dump(mode="json"),
            }
            await sio.emit(
                "fandom_leaderboard_updated",
                event_payload,
                room=f"fandom:{fandom_id}",
            )
            return full_lb
        except Exception:
            return None

    @staticmethod
    async def get_fandom_leaderboard(
        db: AsyncSession,
        identifier: str,
        current_user: User | None = None,
        limit: int = 50,
        redis: object | None = None,
    ) -> FandomLeaderboardOut:
        """Returns the dual-tab Fandom Leaderboard, reading from Redis cache when available."""
        fandom = await FandomService._resolve_fandom(db, identifier)

        cached_full: FandomLeaderboardOut | None = None
        try:
            active_redis = redis
            if active_redis is None:
                from app.core.redis import redis_client

                active_redis = redis_client
            raw_json = await active_redis.get(
                BillingService._leaderboard_snapshot_key(fandom.id)
            )
            if raw_json:
                cached_full = FandomLeaderboardOut.model_validate_json(raw_json)
        except Exception:
            cached_full = None

        if cached_full is None:
            raw_spending, raw_streaks = await BillingService._compute_raw_leaderboard_from_db(
                db, fandom.id
            )
            cached_full = build_fandom_leaderboard_response(
                fandom_id=fandom.id,
                raw_spending=raw_spending,
                raw_streaks=raw_streaks,
                current_user_id=None,
                limit=500,
            )
            await BillingService._write_leaderboard_to_redis(
                fandom.id, cached_full, redis=redis
            )

        my_spending_entry = None
        my_streak_entry = None
        if current_user is not None:
            for entry in cached_full.spending_leaderboard:
                if entry.user_id == current_user.id:
                    my_spending_entry = entry
                    break
            for entry in cached_full.streak_leaderboard:
                if entry.user_id == current_user.id:
                    my_streak_entry = entry
                    break

        return FandomLeaderboardOut(
            fandom_id=fandom.id,
            spending_leaderboard=cached_full.spending_leaderboard[:limit],
            streak_leaderboard=cached_full.streak_leaderboard[:limit],
            my_spending_entry=my_spending_entry,
            my_streak_entry=my_streak_entry,
        )

