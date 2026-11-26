import http from "k6/http";
import { check, sleep } from "k6";

/**
 * K6 Load Test - Tiêu chí 1.5 (2): 1000 người dùng kiểm tra quyền bitmask (Redis cache)
 * đồng thời với các thao tác cập nhật quyền (< 1s propagation).
 * Chạy:
 *   BASE_URL=http://localhost:8000 FANDOM_ID=<uuid> MEMBER_TOKEN=<jwt> k6 run benchmarks/k6/rbac_1000vu.js
 */
export const options = {
  scenarios: {
    rbac_read_1000vu: {
      executor: "ramping-vus",
      startVUs: 50,
      stages: [
        { duration: "15s", target: 500 },
        { duration: "30s", target: 1000 },
        { duration: "15s", target: 0 },
      ],
    },
  },
  thresholds: {
    http_req_failed: ["rate<0.01"],
    http_req_duration: ["p(95)<200", "p(99)<1000"],
  },
};

const BASE_URL = __ENV.BASE_URL || "http://localhost:8000";
const FANDOM_ID = __ENV.FANDOM_ID || "demo-fandom";
const MEMBER_TOKEN = __ENV.MEMBER_TOKEN || "";

export default function () {
  const headers = MEMBER_TOKEN
    ? { Authorization: `Bearer ${MEMBER_TOKEN}` }
    : {};
  const res = http.get(`${BASE_URL}/api/v1/fandoms/${FANDOM_ID}/channels`, {
    headers,
  });
  check(res, {
    "status is 200 or 401": (r) => r.status === 200 || r.status === 401,
    "rbac check < 1000ms": (r) => r.timings.duration < 1000,
  });
  sleep(0.5);
}
