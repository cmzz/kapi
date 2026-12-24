"""Tests for Kapi v1.3.0 Slice 3 — Authenticated Mobile Mission Control & Remote Approval API."""

from __future__ import annotations

import json
import os
import threading
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from kapi.v3 import control_plane as _cp
from kapi.v3.store import KapiStore


def _http(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: dict[str, Any] | None = None,
) -> tuple[int, dict[str, str], str]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        return exc.code, {k.lower(): v for k, v in exc.headers.items()}, exc.read().decode("utf-8")


def test_bind_host_validation_and_token_file_permissions(tmp_path: Path) -> None:
    strong = "a" * 32
    # Loopback & Tailscale CGNAT & RFC1918 allowed with strong token
    assert _cp.validate_bind_host("127.0.0.1", token=strong) == "127.0.0.1"
    assert _cp.validate_bind_host("100.90.209.98", token=strong) == "100.90.209.98"
    assert _cp.validate_bind_host("192.168.1.50", token=strong) == "192.168.1.50"

    # Weak token rejected even on loopback
    with pytest.raises(ValueError, match="weak_or_missing_control_plane_token"):
        _cp.validate_bind_host("127.0.0.1", token="short")

    # Wildcard 0.0.0.0 & public IP refused by default
    with pytest.raises(ValueError, match="refusing_public_or_wildcard_bind"):
        _cp.validate_bind_host("0.0.0.0", token=strong)
    with pytest.raises(ValueError, match="refusing_public_or_wildcard_bind"):
        _cp.validate_bind_host("8.8.8.8", token=strong)
    assert _cp.validate_bind_host("0.0.0.0", token=strong, allow_unsafe_bind=True) == "0.0.0.0"

    # Token creation enforces 0600 permissions
    tok_file = tmp_path / "cp.token"
    tok = _cp.load_or_create_token(tok_file, create=True, env={})
    assert len(tok) >= 32
    assert (tok_file.stat().st_mode & 0o777) == 0o600
    assert _cp.load_or_create_token(tok_file, create=False, env={}) == tok


def test_control_plane_auth_csrf_revision_fencing_and_idempotent_mobile_approval(tmp_path: Path) -> None:
    store = KapiStore(tmp_path / "cp.db")
    goal = store.create_goal(
        title="Mobile Takeover Goal",
        objective="Test remote approval",
        repo_root=tmp_path,
        oracle_cmd="python3 -c 'print(1)'",
        protected_paths=["o.py"],
        protected_hashes={"o.py": "h"},
        total_budget_usd=50.0,
        daily_budget_usd=20.0,
        generator_profile="agy",
        verifier_profile="codex",
        budget_policy="soft",
    )
    gid = goal["goal_id"]
    g_paused, apr = store.pause_with_approval(
        goal_id=gid,
        expected_revision=goal["revision"],
        phase="paused_budget",
        blocked_code="budget_cap_exceeded",
        blocked_message="Paused for budget",
        approval_kind="budget_increase",
        approval_title="Approve +$30",
    )
    aid = apr["approval_id"]
    rev = g_paused["revision"]

    token = "kapi-mobile-test-token-0123456789abcdef"
    srv = _cp.make_control_plane_server(
        store, host="127.0.0.1", port=0, token=token, max_remote_budget_bump_usd=100.0
    )
    port = srv.server_address[1]
    base = f"http://127.0.0.1:{port}"
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        # 1. /health minimal without leaking private data
        code, hdrs, body = _http(f"{base}/health")
        assert code == 200
        assert json.loads(body)["ok"] is True
        assert hdrs["x-frame-options"] == "DENY"
        assert hdrs["x-content-type-options"] == "nosniff"
        assert "no-store" in hdrs["cache-control"]

        # 2. Mobile HTML UI renders zero-CDN page with Trusted/Untrusted markers
        code, _, html = _http(f"{base}/")
        assert code == 200
        assert "TRUSTED KAPI STATE" in html
        assert "UNTRUSTED CONTEXT" in html
        assert "sessionStorage" in html

        # 3. Unauthenticated & wrong-token API calls -> 401
        assert _http(f"{base}/api/goals")[0] == 401
        assert _http(f"{base}/api/goals", headers={"Authorization": "Bearer wrong"})[0] == 401

        auth_hdr = {"Authorization": f"Bearer {token}"}
        post_hdr = {**auth_hdr, "Content-Type": "application/json", "X-Kapi-Action": "1"}

        # 4. Authenticated GET /api/approvals lists our pending approval
        code, _, raw = _http(f"{base}/api/approvals", headers=auth_hdr)
        assert code == 200
        aprs = json.loads(raw)["approvals"]
        assert len(aprs) == 1 and aprs[0]["approval_id"] == aid and aprs[0]["goal_revision"] == rev

        # 5. Missing X-Kapi-Action -> 400; excessive budget bump -> 400; stale revision -> 409
        assert _http(
            f"{base}/api/approvals/{aid}/decide",
            method="POST",
            headers={**auth_hdr, "Content-Type": "application/json"},
            body={"decision": "approved", "expected_revision": rev},
        )[0] == 400
        assert _http(
            f"{base}/api/approvals/{aid}/decide",
            method="POST",
            headers=post_hdr,
            body={"decision": "approved", "expected_revision": rev, "add_total_budget_usd": 500.0},
        )[0] == 400
        assert _http(
            f"{base}/api/approvals/{aid}/decide",
            method="POST",
            headers=post_hdr,
            body={"decision": "approved", "expected_revision": rev - 1},
        )[0] == 409

        # 6. Valid mobile approval + idempotent double-tap (0 double budget bump!)
        payload = {
            "decision": "approved",
            "expected_revision": rev,
            "resume_goal": True,
            "add_total_budget_usd": 30.0,
            "idempotency_key": "mobile-tap-001",
            "note": "Approved from iPhone",
        }
        code1, _, raw1 = _http(f"{base}/api/approvals/{aid}/decide", method="POST", headers=post_hdr, body=payload)
        assert code1 == 200, raw1
        assert store.get_goal(gid)["total_budget_usd"] == 80.0
        assert store.get_goal(gid)["phase"] == "active"

        code2, _, raw2 = _http(f"{base}/api/approvals/{aid}/decide", method="POST", headers=post_hdr, body=payload)
        assert code2 == 200, raw2
        assert json.loads(raw2)["approval"].get("idempotent_replay") is True
        assert store.get_goal(gid)["total_budget_usd"] == 80.0

        # 7. Pause & Resume with revision fencing
        cur_rev = store.get_goal(gid)["revision"]
        assert _http(
            f"{base}/api/goals/{gid}/pause",
            method="POST",
            headers=post_hdr,
            body={"expected_revision": cur_rev - 1},
        )[0] == 409
        assert _http(
            f"{base}/api/goals/{gid}/pause",
            method="POST",
            headers=post_hdr,
            body={"expected_revision": cur_rev, "reason": "Dinner break"},
        )[0] == 200
        assert store.get_goal(gid)["phase"] == "paused"

        paused_rev = store.get_goal(gid)["revision"]
        assert _http(
            f"{base}/api/goals/{gid}/resume",
            method="POST",
            headers=post_hdr,
            body={"expected_revision": paused_rev},
        )[0] == 200
        assert store.get_goal(gid)["phase"] == "active"

        # 8. String "false" for boolean field rejected (400) & /api/outbox strips lease_token
        assert _http(
            f"{base}/api/goals/{gid}/resume",
            method="POST",
            headers=post_hdr,
            body={"expected_revision": store.get_goal(gid)["revision"], "retry_failed_tasks": "false"},
        )[0] == 400
        code_ob, _, raw_ob = _http(f"{base}/api/outbox", headers=auth_hdr)
        assert code_ob == 200
        for row in json.loads(raw_ob)["notifications"]:
            assert "lease_token" not in row
    finally:
        srv.shutdown()
        srv.server_close()

    # 9. IPv6 loopback binding works cleanly (AF_INET6)
    srv6 = _cp.make_control_plane_server(store, host="::1", port=0, token=token)
    try:
        assert srv6.server_address[0] == "::1"
    finally:
        srv6.server_close()
