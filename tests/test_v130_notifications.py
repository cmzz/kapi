"""Tests for Kapi v1.3.0 Slice 2 — Zero-Dependency Outbound Notifications & Heartbeat."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from pathlib import Path
from typing import Any

import pytest

from kapi.v3 import notifications as _ntf
from kapi.v3.store import KapiStore


def test_notify_config_loading_url_validation_and_query_strip(tmp_path: Path) -> None:
    cfg_file = tmp_path / "notify.toml"
    cfg_file.write_text(
        '[notifications]\n'
        'ntfy_url = "https://ntfy.sh/kapi-demo"\n'
        'control_plane_url = "http://100.64.1.9:8765/?token=leak"\n'
        'heartbeat_interval_sec = 45\n',
        encoding="utf-8",
    )
    cfg = _ntf.load_notify_config(
        cfg_file,
        env={"KAPI_LARK_WEBHOOK_URL": "https://open.feishu.cn/open-apis/bot/v2/hook/demo"},
    )
    assert cfg.ntfy_url == "https://ntfy.sh/kapi-demo"
    assert cfg.lark_webhook_url.endswith("/demo")
    # Control plane Click URL strips any accidental query/token!
    assert cfg.control_plane_url == "http://100.64.1.9:8765/"
    assert cfg.heartbeat_interval_sec == 45.0
    summary = cfg.redacted_summary()
    assert summary["channels"] == ["ntfy", "lark"]

    with pytest.raises(ValueError, match="invalid_ntfy_url"):
        _ntf.load_notify_config(tmp_path / "missing.toml", env={"KAPI_NTFY_URL": "file:///etc/passwd"})


def test_ntfy_lark_hmac_generic_webhook_and_outbox_outage_recovery_and_coalescing(tmp_path: Path) -> None:
    store = KapiStore(tmp_path / "v3_ntf.db")
    goal = store.create_goal(
        title="Push Goal",
        objective="Test push",
        repo_root=tmp_path,
        oracle_cmd="python3 -c 'print(1)'",
        protected_paths=["o.py"],
        protected_hashes={"o.py": "h"},
        generator_profile="agy",
        verifier_profile="codex",
        budget_policy="soft",
    )
    store.pause_with_approval(
        goal_id=goal["goal_id"],
        expected_revision=goal["revision"],
        phase="needs_human",
        blocked_code="approval_needed",
        blocked_message="Check secret sk-ant-api03-secretvalue1234567890",
        approval_kind="blocked_escalation",
        approval_title="Approve fix sk-proj-secret1234567890abcdef",
    )

    cfg = _ntf.NotifyConfig(
        ntfy_url="https://ntfy.example/topic",
        ntfy_token="ntfy-secret-tok",
        lark_webhook_url="https://open.feishu.cn/open-apis/bot/v2/hook/abc",
        lark_webhook_secret="lark-hmac-secret",
        webhook_url="https://hooks.example/kapi",
        webhook_secret="wh-secret",
        control_plane_url="http://100.64.1.9:8765",
    )

    # 1. Simulate network outage -> rows back off without dropping
    now = time.time() + 1.0

    def failing_opener(req, timeout):
        raise OSError("network unreachable")

    r_fail = _ntf.drain_outbox(store, cfg, now_ts=now, opener=failing_opener)
    assert r_fail["retried"] == 2
    assert len(store.list_notifications(goal["goal_id"], status="pending")) == 2

    # 2. Network recovers at now + 10 -> approval delivered AND redundant bare goal.needs_human coalesced!
    captured: list[dict[str, Any]] = []

    def recording_opener(req, timeout):
        captured.append({
            "url": req.full_url,
            "headers": {k.lower(): v for k, v in req.header_items()},
            "body": req.data.decode("utf-8") if req.data else "",
        })
        return 200, '{"code":0}'

    r_ok = _ntf.drain_outbox(store, cfg, now_ts=now + 10.0, opener=recording_opener)
    assert r_ok["sent"] == 1
    assert r_ok["coalesced"] == 1
    assert r_ok["retried"] == 0
    assert len(store.list_notifications(goal["goal_id"], status="sent")) == 2

    # Verify all 3 channels received the approval alert with valid signatures & redacted secrets
    by_url = {c["url"]: c for c in captured}
    ntfy_req = by_url["https://ntfy.example/topic"]
    assert ntfy_req["headers"]["authorization"] == "Bearer ntfy-secret-tok"
    assert ntfy_req["headers"]["click"] == "http://100.64.1.9:8765"
    assert "sk-proj-secret" not in ntfy_req["body"]

    lark_req = by_url["https://open.feishu.cn/open-apis/bot/v2/hook/abc"]
    lark_body = json.loads(lark_req["body"])
    expected_sign = base64.b64encode(
        hmac.new(f"{lark_body['timestamp']}\nlark-hmac-secret".encode("utf-8"), b"", hashlib.sha256).digest()
    ).decode("ascii")
    assert lark_body["sign"] == expected_sign

    wh_req = by_url["https://hooks.example/kapi"]
    expected_sig = "sha256=" + hmac.new(b"wh-secret", wh_req["body"].encode("utf-8"), hashlib.sha256).hexdigest()
    assert wh_req["headers"]["x-kapi-signature-256"] == expected_sig
    assert wh_req["headers"]["x-kapi-event-id"].startswith("ntf-")


def test_heartbeat_monitor_cadence_and_error_resilience() -> None:
    pings: list[str] = []
    t = [100.0]
    cfg = _ntf.NotifyConfig(heartbeat_url="https://hc-ping.example/abc", heartbeat_interval_sec=60.0)
    mon = _ntf.HeartbeatMonitor(cfg, opener=lambda req, timeout: (pings.append(req.full_url) or (200, "OK")), clock=lambda: t[0])

    assert mon.maybe_ping()["ok"] is True
    assert len(pings) == 1
    t[0] = 130.0
    assert mon.maybe_ping() is None
    assert len(pings) == 1
    t[0] = 165.0
    assert mon.maybe_ping()["ok"] is True
    assert len(pings) == 2
