import http from "k6/http";
import { check, fail, sleep } from "k6";
import { Trend } from "k6/metrics";

/**
 * K6 Load Test - Tiêu chí 1.5 (2):
 * 1) 1000 người dùng đồng thời kiểm tra phân quyền bitmask trên Redis (GET /channels, bắt buộc 200 OK).
 * 2) Luồng quản trị sửa vai trò song song (PUT /roles/{ROLE_ID}) và đo thời gian đồng bộ quyền hiệu lực (< 1000ms).
 *
 * Tất cả token lấy từ biến môi trường / `.benchmark.env` (không hardcode khóa bí mật):
 *   set -a && source .benchmark.env && set +a
 *   k6 run benchmarks/k6/rbac_1000vu.js
 */
const rbacPropagationMs = new Trend("rbac_propagation_ms", true);

const BASE_URL = __ENV.BASE_URL || "http://localhost:8000";
const FANDOM_ID = __ENV.FANDOM_ID || "";
const ROLE_ID = __ENV.ROLE_ID || "";
const MEMBER_TOKEN = __ENV.MEMBER_TOKEN || "";
const OWNER_TOKEN = __ENV.OWNER_TOKEN || "";

const BIT_BASE_CHAT = 1 | 2; // READ_MESSAGES | SEND_MESSAGES
const BIT_CREATE_INVITE = 1 << 13; // 8192

export const options = {
  scenarios: {
    rbac_read_1000vu: {
      executor: "ramping-vus",
      exec: "checkMemberPermissions",
      startVUs: 50,
      stages: [
        { duration: "15s", target: 500 },
        { duration: "30s", target: 1000 },
        { duration: "15s", target: 0 },
      ],
    },
    rbac_role_update_propagation: {
      executor: "constant-arrival-rate",
      exec: "mutateRoleAndMeasurePropagation",
      rate: 1,
      timeUnit: "3s",
      duration: "54s",
      preAllocatedVUs: 2,
      maxVUs: 4,
    },
  },
  thresholds: {
    http_req_failed: ["rate<0.01"],
    "http_req_duration{scenario:rbac_read_1000vu}": ["p(95)<200", "p(99)<1000"],
    rbac_propagation_ms: ["p(95)<1000"],
  },
};

export function setup() {
  if (!FANDOM_ID || !MEMBER_TOKEN || !ROLE_ID || !OWNER_TOKEN) {
    fail(
      "Thiếu biến môi trường bắt buộc (FANDOM_ID, ROLE_ID, MEMBER_TOKEN, OWNER_TOKEN). Hãy chạy benchmarks/seed_benchmark_fixture.py và nạp .benchmark.env."
    );
  }
}

export function checkMemberPermissions() {
  const res = http.get(`${BASE_URL}/api/v1/fandoms/${FANDOM_ID}/channels`, {
    headers: { Authorization: `Bearer ${MEMBER_TOKEN}` },
  });
  check(res, {
    "member rbac status is 200": (r) => r.status === 200,
    "rbac check latency < 200ms": (r) => r.timings.duration < 200,
  });
  sleep(0.5);
}

export function mutateRoleAndMeasurePropagation() {
  const enableInvite = __ITER % 2 === 0;
  const targetMask = enableInvite
    ? BIT_BASE_CHAT | BIT_CREATE_INVITE
    : BIT_BASE_CHAT;

  const startedAt = Date.now();
  const updateRes = http.put(
    `${BASE_URL}/api/v1/fandoms/${FANDOM_ID}/roles/${ROLE_ID}`,
    JSON.stringify({ permissions_bitmask: targetMask }),
    {
      headers: {
        "Content-Type": "application/json",
        Authorization: `Bearer ${OWNER_TOKEN}`,
      },
    }
  );

  const updatedOk = check(updateRes, {
    "role update status is 200": (r) => r.status === 200,
  });
  if (!updatedOk) {
    return;
  }

  let propagated = false;
  for (let attempt = 0; attempt < 20; attempt++) {
    const readRes = http.get(
      `${BASE_URL}/api/v1/fandoms/${FANDOM_ID}/channels`,
      {
        headers: { Authorization: `Bearer ${MEMBER_TOKEN}` },
      }
    );
    if (readRes.status === 200) {
      const body = readRes.json();
      const perms = (body && body.my_fandom_permissions) || [];
      const hasInvite = perms.indexOf("CREATE_INVITE") !== -1;
      if (hasInvite === enableInvite) {
        rbacPropagationMs.add(Date.now() - startedAt);
        propagated = true;
        break;
      }
    }
    sleep(0.05);
  }

  check(propagated, {
    "role permission propagated < 1s": (ok) => ok === true,
  });
}
