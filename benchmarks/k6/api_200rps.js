import http from "k6/http";
import { check, sleep } from "k6";

/**
 * K6 Load Test - Tiêu chí 1.5 (1): Không gian cộng đồng 200 RPS, p(95) < 200ms.
 * Chạy:
 *   BASE_URL=http://localhost:8000 k6 run benchmarks/k6/api_200rps.js
 */
export const options = {
  scenarios: {
    community_api_200rps: {
      executor: "constant-arrival-rate",
      rate: 200,
      timeUnit: "1s",
      duration: "60s",
      preAllocatedVUs: 100,
      maxVUs: 400,
    },
  },
  thresholds: {
    http_req_failed: ["rate<0.01"],
    http_req_duration: ["p(95)<200"],
  },
};

const BASE_URL = __ENV.BASE_URL || "http://localhost:8000";

export default function () {
  const res = http.get(`${BASE_URL}/api/v1/fandoms/public?limit=20&offset=0`);
  check(res, {
    "status is 200": (r) => r.status === 200,
    "latency < 200ms": (r) => r.timings.duration < 200,
  });
  sleep(0.05);
}
