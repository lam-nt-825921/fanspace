"""Security and E2E contract tests for `benchmarks/` scripts."""

from __future__ import annotations

import pathlib
import sys

from app.core.config import get_settings
from app.modules.billing.reconciliation import verify_sepay_webhook_signature

REPO_ROOT = pathlib.Path(__file__).resolve().parents[4]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from benchmarks.measure_e2e_socket_latency import build_sepay_hmac, compute_percentile  # noqa: E402


def test_benchmark_files_never_hardcode_real_secrets_or_accept_401():
    """Ensures no tracked benchmark script embeds `.env` secrets or accepts HTTP 401 as success."""
    settings = get_settings()
    bench_dir = REPO_ROOT / "benchmarks"
    files = [p for p in bench_dir.rglob("*") if p.is_file() and "__pycache__" not in p.parts]
    assert len(files) >= 5

    sensitive_values = [
        v
        for v in (
            settings.SECRET_KEY,
            settings.SEPAY_WEBHOOK_SECRET,
            settings.SEPAY_SANDBOX_API_KEY,
            settings.CLOUDINARY_API_SECRET,
            settings.AGORA_APP_CERTIFICATE,
        )
        if v and len(v) >= 8
    ]

    for fpath in files:
        content = fpath.read_text(encoding="utf-8")
        for secret_val in sensitive_values:
            assert secret_val not in content, f"Leaked secret in {fpath.name}"

    rbac_script = (bench_dir / "k6" / "rbac_1000vu.js").read_text(encoding="utf-8")
    assert "401" not in rbac_script
    assert "rbac_propagation_ms" in rbac_script

    chat_yml = (bench_dir / "artillery" / "chat_socket_200rps.yml").read_text(encoding="utf-8")
    assert "/api/v1/channels/" in chat_yml
    assert "/messages" in chat_yml


def test_benchmark_hmac_signature_matches_backend_verifier():
    """Confirms benchmark HMAC helper generates signatures accepted by `verify_sepay_webhook_signature`."""
    raw = b'{"id":999,"transferType":"in","transferAmount":10000,"code":"DH12345678"}'
    test_secret = "unit-test-ephemeral-webhook-secret"
    sig_header = build_sepay_hmac(test_secret, raw)
    verify_sepay_webhook_signature(
        raw_body=raw,
        headers={"X-SePay-Signature": sig_header},
        secret=test_secret,
    )
    assert compute_percentile([10.0, 20.0, 30.0, 40.0, 100.0], 95) == 100.0
