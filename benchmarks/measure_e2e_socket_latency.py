"""End-to-end Socket.IO delivery latency measurement for FanSpace (Criteria 1.5.4).

Connects directly over the Socket.IO v5 / Engine.IO v4 WebSocket protocol using
`websockets` + `httpx` (zero extra dependencies beyond `backend/requirements.txt`)
and measures true wall-clock push latency received by a subscribed client:
1) Chat E2E (`POST /api/v1/channels/{id}/messages` -> client receives `new_message`, target p95 < 150 ms).
2) SePay Webhook E2E (`POST /api/v1/billing/sepay-webhook` with HMAC-SHA256 -> client receives
   `fandom_leaderboard_updated`, target p95 < 500 ms).

All tokens and `SEPAY_WEBHOOK_SECRET` are loaded strictly from `.benchmark.env` / `backend/.env`
(never hardcoded in source code).

Usage:
    set -a && source .benchmark.env && set +a
    PYTHONPATH=backend backend/.venv/bin/python benchmarks/measure_e2e_socket_latency.py
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import math
import os
import secrets
import time
import uuid

import httpx
import websockets


def compute_percentile(samples: list[float], pct: float) -> float:
    """Computes nearest-rank percentile on sorted millisecond samples."""
    if not samples:
        return 0.0
    ordered = sorted(samples)
    idx = min(max(math.ceil((pct / 100.0) * len(ordered)) - 1, 0), len(ordered) - 1)
    return ordered[idx]


def build_sepay_hmac(secret: str, raw_body: bytes) -> str:
    digest = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def _to_socketio_ws_url(base_url: str) -> str:
    trimmed = base_url.rstrip("/")
    if trimmed.startswith("https://"):
        ws_base = "wss://" + trimmed[len("https://") :]
    elif trimmed.startswith("http://"):
        ws_base = "ws://" + trimmed[len("http://") :]
    else:
        ws_base = f"ws://{trimmed}"
    return f"{ws_base}/socket.io/?EIO=4&transport=websocket"


async def measure_e2e_latencies(
    *,
    base_url: str,
    fandom_id: str,
    channel_id: str,
    member_token: str,
    webhook_secret: str,
    order_codes: list[str],
    chat_samples: int = 30,
) -> dict[str, dict[str, float]]:
    if not all([base_url, fandom_id, channel_id, member_token, webhook_secret]):
        raise RuntimeError(
            "Thiếu biến môi trường bắt buộc (BASE_URL, FANDOM_ID, CHANNEL_ID, MEMBER_TOKEN, SEPAY_WEBHOOK_SECRET)."
        )

    chat_waiters: dict[str, tuple[float, asyncio.Future[float]]] = {}
    leaderboard_waiters: dict[str, tuple[float, asyncio.Future[tuple[float, float | None]]]] = {}
    ack_waiters: dict[int, asyncio.Future[object]] = {}
    ws_url = _to_socketio_ws_url(base_url)

    chat_latencies_ms: list[float] = []
    webhook_e2e_ms: list[float] = []
    server_push_ms: list[float] = []

    async with websockets.connect(ws_url) as ws:
        # 1. Engine.IO v4 open packet ("0{...}")
        open_pkt = str(await ws.recv())
        if not open_pkt.startswith("0"):
            raise RuntimeError(f"Unexpected Engine.IO handshake packet: {open_pkt}")

        # 2. Socket.IO v5 connect to default namespace "/" ("40{...}")
        await ws.send("40" + json.dumps({"token": member_token}))
        ns_pkt = str(await ws.recv())
        if not ns_pkt.startswith("40"):
            raise RuntimeError(f"Unexpected Socket.IO namespace packet: {ns_pkt}")

        async def _reader() -> None:
            try:
                async for raw_msg in ws:
                    msg = str(raw_msg)
                    if msg == "2":  # Engine.IO ping -> pong
                        await ws.send("3")
                        continue
                    if msg.startswith("43"):  # Socket.IO ACK ("43<id>[...]")
                        idx = 2
                        while idx < len(msg) and msg[idx].isdigit():
                            idx += 1
                        ack_id = int(msg[2:idx])
                        ack_fut = ack_waiters.get(ack_id)
                        if ack_fut and not ack_fut.done():
                            ack_fut.set_result(json.loads(msg[idx:]))
                        continue
                    if not msg.startswith("42"):
                        continue

                    arr = json.loads(msg[2:])
                    if not isinstance(arr, list) or len(arr) < 2:
                        continue
                    event_name = arr[0]
                    data = arr[1] if isinstance(arr[1], dict) else {}

                    if event_name == "new_message":
                        recv_ms = time.perf_counter() * 1000.0
                        content = str(data.get("content") or "")
                        for probe_id, (sent_ms, fut) in list(chat_waiters.items()):
                            if probe_id in content and not fut.done():
                                fut.set_result(recv_ms - sent_ms)
                    elif event_name == "fandom_leaderboard_updated":
                        recv_perf_ms = time.perf_counter() * 1000.0
                        recv_epoch_ms = time.time() * 1000.0
                        code = str(data.get("order_code") or "")
                        entry = leaderboard_waiters.get(code)
                        if entry and not entry[1].done():
                            sent_perf_ms, fut = entry
                            server_ts = data.get("webhook_received_at_ms")
                            srv_delta = (
                                max(recv_epoch_ms - float(server_ts), 0.0)
                                if isinstance(server_ts, (int, float))
                                else None
                            )
                            fut.set_result((recv_perf_ms - sent_perf_ms, srv_delta))
            except websockets.ConnectionClosed:
                return

        reader_task = asyncio.create_task(_reader())
        loop = asyncio.get_running_loop()

        async def _emit_with_ack(ack_id: int, event: str, payload: dict) -> None:
            fut = loop.create_future()
            ack_waiters[ack_id] = fut
            await ws.send(f"42{ack_id}" + json.dumps([event, payload]))
            await asyncio.wait_for(fut, timeout=5.0)
            ack_waiters.pop(ack_id, None)

        await _emit_with_ack(1, "join_fandom", {"fandom_id": fandom_id})
        await _emit_with_ack(2, "join_channel", {"channel_id": channel_id})

        async with httpx.AsyncClient(base_url=base_url, timeout=10.0) as client:
            # A. Chat REST -> Socket.IO `new_message` E2E latency
            for _ in range(chat_samples):
                probe = f"probe-{uuid.uuid4().hex[:12]}"
                fut: asyncio.Future[float] = loop.create_future()
                t0 = time.perf_counter() * 1000.0
                chat_waiters[probe] = (t0, fut)
                resp = await client.post(
                    f"/api/v1/channels/{channel_id}/messages",
                    headers={"Authorization": f"Bearer {member_token}"},
                    json={"content": f"Đo độ trễ Socket.IO [{probe}]"},
                )
                resp.raise_for_status()
                elapsed = await asyncio.wait_for(fut, timeout=5.0)
                chat_latencies_ms.append(elapsed)
                chat_waiters.pop(probe, None)

            # B. SePay Webhook -> Socket.IO `fandom_leaderboard_updated` E2E latency
            for code in order_codes[: min(len(order_codes), 20)]:
                sepay_tx_id = secrets.randbelow(800_000_000) + 100_000_000
                payload = {
                    "id": sepay_tx_id,
                    "gateway": "MBBank",
                    "transactionDate": "2026-12-04 20:10:00",
                    "accountNumber": "0999888777",
                    "content": f"Ung ho {code}",
                    "code": code,
                    "transferType": "in",
                    "transferAmount": 10_000,
                    "referenceCode": f"FT{sepay_tx_id}",
                }
                raw_bytes = json.dumps(payload).encode("utf-8")
                sig = build_sepay_hmac(webhook_secret, raw_bytes)

                lb_fut: asyncio.Future[tuple[float, float | None]] = loop.create_future()
                t0 = time.perf_counter() * 1000.0
                leaderboard_waiters[code] = (t0, lb_fut)

                w_res = await client.post(
                    "/api/v1/billing/sepay-webhook",
                    content=raw_bytes,
                    headers={
                        "Content-Type": "application/json",
                        "X-SePay-Signature": sig,
                    },
                )
                w_res.raise_for_status()
                total_ms, srv_ms = await asyncio.wait_for(lb_fut, timeout=5.0)
                webhook_e2e_ms.append(total_ms)
                if srv_ms is not None:
                    server_push_ms.append(srv_ms)
                leaderboard_waiters.pop(code, None)

        reader_task.cancel()

    summary = {
        "chat_e2e_ms": {
            "count": float(len(chat_latencies_ms)),
            "p50": round(compute_percentile(chat_latencies_ms, 50), 2),
            "p95": round(compute_percentile(chat_latencies_ms, 95), 2),
            "max": round(max(chat_latencies_ms) if chat_latencies_ms else 0.0, 2),
        },
        "sepay_webhook_to_socket_e2e_ms": {
            "count": float(len(webhook_e2e_ms)),
            "p50": round(compute_percentile(webhook_e2e_ms, 50), 2),
            "p95": round(compute_percentile(webhook_e2e_ms, 95), 2),
            "max": round(max(webhook_e2e_ms) if webhook_e2e_ms else 0.0, 2),
        },
    }
    if server_push_ms:
        summary["server_webhook_to_client_socket_ms"] = {
            "count": float(len(server_push_ms)),
            "p50": round(compute_percentile(server_push_ms, 50), 2),
            "p95": round(compute_percentile(server_push_ms, 95), 2),
            "max": round(max(server_push_ms), 2),
        }
    return summary


async def _main() -> None:
    orders = [
        c.strip()
        for c in os.environ.get("ORDER_CODES", "").split(",")
        if c.strip()
    ]
    report = await measure_e2e_latencies(
        base_url=os.environ.get("BASE_URL", "http://localhost:8000"),
        fandom_id=os.environ.get("FANDOM_ID", ""),
        channel_id=os.environ.get("CHANNEL_ID", ""),
        member_token=os.environ.get("MEMBER_TOKEN", ""),
        webhook_secret=os.environ.get("SEPAY_WEBHOOK_SECRET", ""),
        order_codes=orders,
    )
    print(json.dumps(report, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    asyncio.run(_main())
