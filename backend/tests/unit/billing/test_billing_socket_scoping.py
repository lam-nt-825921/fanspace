"""Unit tests verifying that billing Socket.IO events are scoped to fandom rooms."""

from unittest.mock import AsyncMock, patch

import pytest

from app.modules.billing.service import _emit_billing_event


@pytest.mark.asyncio
async def test_emit_billing_event_scopes_to_fandom_room():
    """`fandom_roles_updated` must target `room=f'fandom:{fandom_id}'`, never global broadcast."""
    mock_emit = AsyncMock()
    with patch("app.main.sio.emit", mock_emit):
        await _emit_billing_event(
            fandom_id="11111111-2222-3333-4444-555555555555",
            action="membership_activated",
            order_code="DH12345678",
        )

    mock_emit.assert_awaited_once_with(
        "fandom_roles_updated",
        {
            "fandom_id": "11111111-2222-3333-4444-555555555555",
            "action": "membership_activated",
            "order_code": "DH12345678",
        },
        room="fandom:11111111-2222-3333-4444-555555555555",
    )


@pytest.mark.asyncio
async def test_emit_billing_event_skips_when_fandom_id_missing():
    """Without `fandom_id`, `_emit_billing_event` must not broadcast globally."""
    mock_emit = AsyncMock()
    with patch("app.main.sio.emit", mock_emit):
        await _emit_billing_event(action="tier_updated")

    mock_emit.assert_not_called()
