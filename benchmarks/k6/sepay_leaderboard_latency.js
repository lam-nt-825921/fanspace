import http from "k6/http";
import crypto from "k6/crypto";
import { check, fail } from "k6";
import { Trend } from "k6/metrics";

/**
 * K6 Load Test - Tiêu chí 1.5 (4):
 * 1) Tải đọc bảng xếp hạng vinh danh 200 RPS (GET /leaderboard, p(95) < 500ms).
 * 2) Bắn song song SePay Webhook ký HMAC-SHA256 từ biến môi trường SEPAY_WEBHOOK_SECRET
 *    để kích hoạt đối soát 3 bên, làm mới Redis ZSET và phát sự kiện Socket.IO.
 *    (Độ trễ đầu-cuối Webhook -> Socket.IO client được đo kèm bằng `benchmarks/measure_e2e_socket_latency.py`.)
 *
 * Chạy (không hardcode khóa bí mật, đọc từ `.benchmark.env` / `.env`):
 *   set -a && source .benchmark.env && set +a
 *   k6 run benchmarks/k6/sepay_leaderboard_latency.js
 */
const sepayWebhookMs = new Trend("sepay_webhook_processing_ms", true);

const BASE_URL = __ENV.BASE_URL || "http://localhost:8000";
const FANDOM_ID = __ENV.FANDOM_ID || "";
const SEPAY_WEBHOOK_SECRET = __ENV.SEPAY_WEBHOOK_SECRET || "";
const ORDER_CODES = (__ENV.ORDER_CODES || "")
  .split(",")
  .map((s) => s.trim())
  .filter((s) => s.length > 0);

export const options = {
  scenarios: {
    leaderboard_read_200rps: {
      executor: "constant-arrival-rate",
      exec: "readLeaderboard",
      rate: 200,
      timeUnit: "1s",
      duration: "45s",
      preAllocatedVUs: 100,
      maxVUs: 400,
    },
    sepay_webhook_reconciliation: {
      executor: "constant-arrival-rate",
      exec: "sendSignedSepayWebhook",
      rate: 1,
      timeUnit: "1s",
      duration: "45s",
      preAllocatedVUs: 2,
      maxVUs: 5,
    },
  },
  thresholds: {
    http_req_failed: ["rate<0.01"],
    "http_req_duration{scenario:leaderboard_read_200rps}": ["p(95)<500"],
    sepay_webhook_processing_ms: ["p(95)<500"],
  },
};

export function setup() {
  if (!FANDOM_ID || !SEPAY_WEBHOOK_SECRET || ORDER_CODES.length === 0) {
    fail(
      "Thiếu biến môi trường bắt buộc (FANDOM_ID, SEPAY_WEBHOOK_SECRET, ORDER_CODES). Hãy chạy benchmarks/seed_benchmark_fixture.py và nạp .benchmark.env."
    );
  }
}

export function readLeaderboard() {
  const res = http.get(
    `${BASE_URL}/api/v1/fandoms/${FANDOM_ID}/leaderboard?limit=50`
  );
  check(res, {
    "leaderboard status is 200": (r) => r.status === 200,
    "leaderboard read latency < 500ms": (r) => r.timings.duration < 500,
  });
}

export function sendSignedSepayWebhook() {
  const orderCode = ORDER_CODES[__ITER % ORDER_CODES.length];
  const sepayTxId = 900000000 + __VU * 100000 + __ITER;
  const payloadObj = {
    id: sepayTxId,
    gateway: "MBBank",
    transactionDate: "2026-12-04 20:00:00",
    accountNumber: "0999888777",
    content: `Ung ho ${orderCode}`,
    code: orderCode,
    transferType: "in",
    transferAmount: 10000,
    referenceCode: `FT${sepayTxId}`,
  };
  const rawBody = JSON.stringify(payloadObj);
  const signature = crypto.hmac(
    "sha256",
    SEPAY_WEBHOOK_SECRET,
    rawBody,
    "hex"
  );

  const res = http.post(`${BASE_URL}/api/v1/billing/sepay-webhook`, rawBody, {
    headers: {
      "Content-Type": "application/json",
      "X-SePay-Signature": `sha256=${signature}`,
    },
  });
  sepayWebhookMs.add(res.timings.duration);
  check(res, {
    "sepay webhook status is 200": (r) => r.status === 200,
    "sepay webhook processing < 500ms": (r) => r.timings.duration < 500,
  });
}
