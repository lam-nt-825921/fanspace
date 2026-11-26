import http from "k6/http";
import { check } from "k6";

/**
 * K6 Load Test - Tiêu chí 1.5 (4): Độ trễ cập nhật & đọc bảng xếp hạng vinh danh
 * dưới tải 200 RPS, p(95) < 500ms.
 * Chạy:
 *   BASE_URL=http://localhost:8000 FANDOM_ID=<uuid> k6 run benchmarks/k6/sepay_leaderboard_latency.js
 */
export const options = {
  scenarios: {
    leaderboard_200rps: {
      executor: "constant-arrival-rate",
      rate: 200,
      timeUnit: "1s",
      duration: "45s",
      preAllocatedVUs: 100,
      maxVUs: 400,
    },
  },
  thresholds: {
    http_req_failed: ["rate<0.01"],
    http_req_duration: ["p(95)<500"],
  },
};

const BASE_URL = __ENV.BASE_URL || "http://localhost:8000";
const FANDOM_ID = __ENV.FANDOM_ID || "demo-fandom";

export default function () {
  const res = http.get(
    `${BASE_URL}/api/v1/fandoms/${FANDOM_ID}/leaderboard?limit=50`
  );
  check(res, {
    "status is 200": (r) => r.status === 200,
    "leaderboard latency < 500ms": (r) => r.timings.duration < 500,
  });
}
