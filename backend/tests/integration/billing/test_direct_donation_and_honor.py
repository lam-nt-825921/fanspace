"""Integration tests for Direct Donation via SePay Sandbox and real-time room honor."""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.database import AsyncSessionLocal
from app.core.security import create_access_token, get_password_hash
from app.main import app
from app.modules.identity.models import User


@pytest.fixture
async def async_client():
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        yield client


async def _register_and_login(
    client: AsyncClient, prefix: str
) -> tuple[dict[str, str], dict]:
    suffix = uuid.uuid4().hex[:8]
    user = User(
        username=f"{prefix}_{suffix}",
        email=f"{prefix}_{suffix}@vnu.edu.vn",
        password_hash=get_password_hash("StrongPassword123!"),
        display_name=f"User {prefix}",
        is_active=True,
        is_email_verified=True,
    )
    async with AsyncSessionLocal() as db:
        db.add(user)
        await db.commit()
        await db.refresh(user)
    token = create_access_token({"sub": str(user.id), "username": user.username})
    return (
        {"Authorization": f"Bearer {token}"},
        {"id": str(user.id), "username": user.username, "display_name": user.display_name},
    )


@pytest.mark.asyncio
async def test_direct_donation_sepay_flow_honors_in_room_and_updates_leaderboard(
    async_client: AsyncClient,
):
    """End-to-end direct donation: order -> SePay webhook -> honor message + socket + leaderboard."""
    owner_headers, _ = await _register_and_login(async_client, "don_owner")
    fan_headers, fan_user = await _register_and_login(async_client, "don_fan")

    # 1. Owner creates fandom and links SePay bank account
    slug = f"donate-fandom-{uuid.uuid4().hex[:6]}"
    r_fandom = await async_client.post(
        "/api/v1/fandoms",
        headers=owner_headers,
        json={"name": "Donate Test Fandom", "slug": slug, "category": "Gaming"},
    )
    assert r_fandom.status_code == 201, r_fandom.text
    fandom_payload = r_fandom.json()
    fandom_id = fandom_payload.get("fandom_id") or fandom_payload["id"]

    r_bank = await async_client.put(
        f"/api/v1/fandoms/{fandom_id}/bank-account",
        headers=owner_headers,
        json={
            "bank_code": "MBBank",
            "account_number": "0987654321",
            "account_name": "CREATOR DEMO",
            "is_active": True,
        },
    )
    assert r_bank.status_code == 200, r_bank.text

    # 2. Fan joins fandom and fetches default text channel
    r_join = await async_client.post(
        f"/api/v1/fandoms/{fandom_id}/join", headers=fan_headers
    )
    assert r_join.status_code in (200, 201)

    r_chans = await async_client.get(
        f"/api/v1/fandoms/{fandom_id}/channels", headers=fan_headers
    )
    assert r_chans.status_code == 200
    chans_body = r_chans.json()
    chans = chans_body if isinstance(chans_body, list) else (chans_body.get("channels") or chans_body.get("items") or [])
    text_channels = [
        c for c in chans if c["type"] == "TEXT" and not c["is_announcement"]
    ]
    assert len(text_channels) >= 1
    target_channel_id = text_channels[0]["id"]

    # 3. Fan creates Direct Donation order (50,000 VND + message)
    r_order = await async_client.post(
        f"/api/v1/fandoms/{fandom_id}/donations/orders",
        headers=fan_headers,
        json={
            "amount_vnd": 50000,
            "donation_message": "Chúc Creator buổi giao lưu thật vui!",
            "target_channel_id": target_channel_id,
        },
    )
    assert r_order.status_code == 201, r_order.text
    order = r_order.json()
    assert order["order_type"] == "DONATION"
    assert order["role_id"] is None
    assert order["amount_vnd"] == 50000
    assert order["order_code"].startswith("DH")
    assert "qr.sepay.vn/img" in order["qr_url"]

    # 4. Simulate SePay webhook and verify real-time Socket.IO emit + honor message
    emitted_events: list[tuple[str, dict]] = []

    async def fake_emit(event: str, data: dict, **kwargs):
        emitted_events.append((event, data))

    from app.modules.billing.schemas import SepaySimulateRequest
    from app.modules.billing.service import BillingService

    with patch("app.main.sio.emit", new=AsyncMock(side_effect=fake_emit)):
        async with AsyncSessionLocal() as db:
            r_sim = await BillingService.simulate_sepay_webhook(
                db=db,
                data=SepaySimulateRequest(
                    order_code=order["order_code"], transfer_amount=50000
                ),
            )
        assert r_sim.reconciliation_status == "MATCHED"
        assert r_sim.order_status == "PAID"

    # Verify Socket.IO emitted donation_honored and fandom_leaderboard_updated
    event_names = [e[0] for e in emitted_events]
    assert "donation_honored" in event_names
    assert "fandom_leaderboard_updated" in event_names

    # Verify honor message persisted in the target chat channel
    r_msgs = await async_client.get(
        f"/api/v1/channels/{target_channel_id}/messages", headers=fan_headers
    )
    assert r_msgs.status_code == 200
    msgs_body = r_msgs.json()
    msgs_list = msgs_body if isinstance(msgs_body, list) else (msgs_body.get("messages") or msgs_body.get("items") or [])
    msg_contents = [m["content"] for m in msgs_list]
    assert any(
        "[Vinh danh ủng hộ]" in c
        and "50.000đ" in c
        and "Chúc Creator buổi giao lưu thật vui!" in c
        for c in msg_contents
    )

    # Verify recent donations API returns the honored donation
    r_recent = await async_client.get(
        f"/api/v1/fandoms/{fandom_id}/donations/recent"
    )
    assert r_recent.status_code == 200
    recent = r_recent.json()
    assert len(recent) >= 1
    assert recent[0]["order_code"] == order["order_code"]
    assert recent[0]["amount_vnd"] == 50000

    # Verify spending leaderboard reflects the 50,000 VND donation
    r_lb = await async_client.get(
        f"/api/v1/fandoms/{fandom_id}/leaderboard", headers=fan_headers
    )
    assert r_lb.status_code == 200
    lb = r_lb.json()
    assert any(
        entry["user_id"] == fan_user["id"] and entry["total_spent_vnd"] == 50000
        for entry in lb["spending_leaderboard"]
    )
