"""Security hardening tests for SePay webhook secret enforcement and simulator removal."""

from __future__ import annotations

import uuid
import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError

from app.core.config import Settings
from app.core.database import AsyncSessionLocal
from app.core.security import create_access_token, get_password_hash
from app.main import app
from app.modules.identity.models import User


def test_settings_fail_fast_when_sepay_webhook_secret_missing(monkeypatch):
    """Application settings must reject startup when SEPAY_WEBHOOK_SECRET is missing or blank."""
    monkeypatch.delenv("SEPAY_WEBHOOK_SECRET", raising=False)
    monkeypatch.setenv("SECRET_KEY", "test-only-jwt-secret")

    with pytest.raises(ValidationError):
        Settings(_env_file=None)

    monkeypatch.setenv("SEPAY_WEBHOOK_SECRET", "   ")
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_settings_fail_fast_when_secret_key_missing(monkeypatch):
    """Application settings must reject startup when SECRET_KEY is missing or blank."""
    monkeypatch.delenv("SECRET_KEY", raising=False)
    monkeypatch.setenv("SEPAY_WEBHOOK_SECRET", "test-only-sepay-secret")

    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_settings_default_disables_sandbox_simulate(monkeypatch):
    """SEPAY_ALLOW_SANDBOX_SIMULATE must default to False."""
    monkeypatch.delenv("SEPAY_ALLOW_SANDBOX_SIMULATE", raising=False)
    monkeypatch.setenv("SECRET_KEY", "test-only-jwt-secret")
    monkeypatch.setenv("SEPAY_WEBHOOK_SECRET", "test-only-sepay-secret")

    cfg = Settings(_env_file=None)
    assert cfg.SEPAY_ALLOW_SANDBOX_SIMULATE is False
    assert cfg.SEPAY_SANDBOX_API_KEY == ""
    assert cfg.AGORA_APP_CERTIFICATE == ""


@pytest.mark.asyncio
async def test_public_sepay_simulate_endpoint_is_removed():
    """Authenticated users must not be able to call /api/v1/billing/sepay-simulate (404)."""
    suffix = uuid.uuid4().hex[:8]
    user = User(
        username=f"sec_user_{suffix}",
        email=f"sec_user_{suffix}@vnu.edu.vn",
        password_hash=get_password_hash("StrongPass123!"),
        display_name="Regular User",
        is_active=True,
        is_email_verified=True,
    )
    async with AsyncSessionLocal() as db:
        db.add(user)
        await db.commit()
        await db.refresh(user)

    token = create_access_token({"sub": str(user.id), "username": user.username})
    headers = {"Authorization": f"Bearer {token}"}

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        res = await client.post(
            "/api/v1/billing/sepay-simulate",
            headers=headers,
            json={"order_code": "DH12345678", "transfer_amount": 50000},
        )
        assert res.status_code == 404
