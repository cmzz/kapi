"""Tests for Kapi v1.3.0 Slice 1 — SQLite Transactional Outbox & Revision-Fenced Approvals."""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from kapi.v3.store import ConflictError, KapiStore


def _make_goal(store: KapiStore, tmp_path: Path) -> dict:
    return store.create_goal(
        title="Outbox Goal",
        objective="Verify transactional outbox and approval fencing",
        repo_root=tmp_path,
        oracle_cmd="python3 -c 'print(1)'",
        protected_paths=["oracle.py"],
        protected_hashes={"oracle.py": "abc"},
        total_budget_usd=50.0,
        daily_budget_usd=20.0,
        generator_profile="agy",
        verifier_profile="codex",
        budget_policy="soft",
    )


def test_transactional_outbox_triggers_on_approval_and_phase_and_lease_fencing(tmp_path: Path) -> None:
    store = KapiStore(tmp_path / "v3.db")
    goal = _make_goal(store, tmp_path)
    gid = goal["goal_id"]

    # Pausing with approval atomically inserts BOTH approval.pending AND goal.needs_human outbox rows
    g2, apr = store.pause_with_approval(
        goal_id=gid,
        expected_revision=goal["revision"],
        phase="needs_human",
        blocked_code="worker_auth_required",
        blocked_message="OAuth expired",
        approval_kind="switch_worker",
        approval_title="Switch worker from claude",
        details={"provider": "claude"},
    )
    assert g2["phase"] == "needs_human"
    rows = store.list_notifications(gid)
    kinds = {r["event_kind"] for r in rows}
    assert "approval.pending" in kinds
    assert "goal.needs_human" in kinds

    # Claim due notifications with lease_token
    now = time.time() + 1.0
    claimed = store.claim_due_notifications(limit=10, lease_sec=30.0, now_ts=now)
    assert len(claimed) == 2
    first = claimed[0]
    assert first["status"] == "sending"
    assert first["attempts"] == 1

    # Stale lease token cannot mark sent or retry
    assert store.mark_notification_sent(first["outbox_id"], lease_token="wrong-lease") is False
    assert store.mark_notification_retry(first["outbox_id"], lease_token="wrong-lease", error="err") is False

    # Valid lease marks first sent
    assert store.mark_notification_sent(first["outbox_id"], lease_token=first["lease_token"], now_ts=now) is True

    # Retry with backoff -> pending, then after max_attempts -> dead
    second = claimed[1]
    assert store.mark_notification_retry(
        second["outbox_id"],
        lease_token=second["lease_token"],
        error="net_down",
        retry_delay_sec=10.0,
        max_attempts=2,
        now_ts=now,
    ) is True
    # Not due yet at now + 5
    assert store.claim_due_notifications(limit=10, now_ts=now + 5.0) == []
    # Due at now + 11 -> attempt 2 -> dead on retry
    reclaimed = store.claim_due_notifications(limit=10, now_ts=now + 11.0)
    assert len(reclaimed) == 1 and reclaimed[0]["attempts"] == 2
    assert store.mark_notification_retry(
        reclaimed[0]["outbox_id"],
        lease_token=reclaimed[0]["lease_token"],
        error="still_down",
        retry_delay_sec=10.0,
        max_attempts=2,
        now_ts=now + 11.0,
    ) is True
    dead_rows = store.list_notifications(gid, status="dead")
    assert len(dead_rows) == 1 and dead_rows[0]["outbox_id"] == second["outbox_id"]


def test_decide_approval_expected_revision_and_idempotent_replay_no_double_budget(tmp_path: Path) -> None:
    store = KapiStore(tmp_path / "v3_apr.db")
    goal = _make_goal(store, tmp_path)
    gid = goal["goal_id"]
    g2, apr = store.pause_with_approval(
        goal_id=gid,
        expected_revision=goal["revision"],
        phase="paused_budget",
        blocked_code="budget_cap_exceeded",
        blocked_message="Need more budget",
        approval_kind="budget_increase",
        approval_title="Add $25 total budget",
    )
    aid = apr["approval_id"]
    rev = g2["revision"]

    # Stale expected_revision MUST raise ConflictError
    with pytest.raises(ConflictError, match="stale approval revision"):
        store.decide_approval(
            aid,
            decision="approved",
            expected_revision=rev - 1,
            add_total_budget_usd=25.0,
            idempotency_key="tap-1",
        )

    # Valid approval applies +$25 exactly once
    dec1 = store.decide_approval(
        aid,
        decision="approved",
        note="mobile ok",
        resume_goal=True,
        add_total_budget_usd=25.0,
        expected_revision=rev,
        idempotency_key="tap-1",
    )
    assert dec1["status"] == "approved"
    assert store.get_goal(gid)["total_budget_usd"] == 75.0
    assert store.get_goal(gid)["phase"] == "active"

    # Idempotent replay with SAME idempotency_key + SAME decision returns cleanly WITHOUT double-adding $25!
    dec2 = store.decide_approval(
        aid,
        decision="approved",
        note="mobile ok",
        resume_goal=True,
        add_total_budget_usd=25.0,
        expected_revision=rev,
        idempotency_key="tap-1",
    )
    assert dec2["status"] == "approved"
    assert dec2.get("idempotent_replay") is True
    assert store.get_goal(gid)["total_budget_usd"] == 75.0

    # Different idempotency_key or mismatched decision MUST raise ConflictError
    with pytest.raises(ConflictError, match="already decided"):
        store.decide_approval(aid, decision="approved", idempotency_key="tap-2")
    with pytest.raises(ConflictError, match="already decided"):
        store.decide_approval(aid, decision="rejected", idempotency_key="tap-1")
