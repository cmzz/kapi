"""回归测试：change change-wall-clock-budget（tasks.md 5/5b/5c）。

覆盖：
- ``budget-exhausted`` trigger：恒 skip，不参与系统性阻塞检测，不消费 retry 计数
- ``budget-check-failed`` trigger：恒 skip（无 continue-retry 语义），正常参与系统性
  阻塞检测（与 budget-exhausted 刻意不同）
- ``_is_systemic_block`` 规则 2 占比排除 budget-exhausted 跳过的 change（design D12）
"""

from __future__ import annotations

from kapi import auto_decide as _ad


def _entry(
    *,
    status: str = "needs-user-decision",
    last_trigger: str | None = None,
    skipped_reason: str | None = None,
    blocking_trend: list | None = None,
) -> dict:
    e: dict = {"status": status}
    if last_trigger is not None:
        e["last_trigger"] = last_trigger
    if skipped_reason is not None:
        e["skipped_reason"] = skipped_reason
    if blocking_trend is not None:
        e["blocking_trend"] = blocking_trend
    return e


# ============================================================
# task 5：budget-exhausted
# ============================================================


def test_budget_exhausted_always_skip_even_with_heavy_progress_history():
    entry = _entry()
    heavy = [_entry(status="skipped-auto", last_trigger="budget-exhausted") for _ in range(5)]
    result = _ad._decide(entry, "budget-exhausted", heavy)
    assert result["action"] == "skip"
    assert result["set_status"] == "skipped-auto"
    assert result["skipped_reason"] == "budget-exhausted"


def test_budget_exhausted_does_not_consume_retry_counter():
    entry = _entry()
    result = _ad._decide(entry, "budget-exhausted", [])
    assert "increment_retry_key" not in result


def test_budget_exhausted_in_valid_triggers():
    assert "budget-exhausted" in _ad.VALID_TRIGGERS
    assert "budget-exhausted" not in _ad.RETRY_TRIGGERS


# ============================================================
# task 5b：budget-check-failed
# ============================================================


def test_budget_check_failed_returns_skip_with_distinct_reason():
    entry = _entry()
    result = _ad._decide(entry, "budget-check-failed", [])
    assert result["action"] == "skip"
    assert result["set_status"] == "skipped-auto"
    assert result["skipped_reason"] == "budget-check-failed"
    assert result["reason"] == "budget-check-query-failed"


def test_budget_check_failed_not_in_retry_triggers_no_counter():
    entry = _entry()
    result = _ad._decide(entry, "budget-check-failed", [])
    assert "increment_retry_key" not in result
    assert "budget-check-failed" not in _ad.RETRY_TRIGGERS


def test_budget_check_failed_participates_in_systemic_block():
    # 与 budget-exhausted 刻意不同：连续 3 次 budget-check-failed 命中系统性阻塞
    # 判定时 MUST abort（design D9）。
    entry = _entry()
    heavy = [
        _entry(last_trigger="budget-check-failed"),
        _entry(last_trigger="budget-check-failed"),
    ]
    result = _ad._decide(entry, "budget-check-failed", heavy)
    assert result["action"] == "abort"


def test_budget_check_failed_in_valid_triggers():
    assert "budget-check-failed" in _ad.VALID_TRIGGERS


# ============================================================
# task 5c：_is_systemic_block 规则 2 排除 budget-exhausted（design D12）
# ============================================================


def test_systemic_block_excludes_all_budget_exhausted_skips():
    progress = [
        _entry(status="skipped-auto", skipped_reason="budget-exhausted"),
        _entry(status="skipped-auto", skipped_reason="budget-exhausted"),
        _entry(status="skipped-auto", skipped_reason="budget-exhausted"),
    ]
    assert not _ad._is_systemic_block(progress, "implementer-failed")


def test_systemic_block_mixed_budget_and_one_unrelated_skip_not_triggered():
    progress = [
        _entry(status="skipped-auto", skipped_reason="budget-exhausted"),
        _entry(status="skipped-auto", skipped_reason="budget-exhausted"),
        _entry(status="skipped-auto", skipped_reason="budget-exhausted"),
        _entry(status="skipped-auto", skipped_reason="implementer-failed"),
    ]
    assert not _ad._is_systemic_block(progress, "implementer-failed")


def test_systemic_block_real_unrelated_skips_still_trigger():
    progress = [
        _entry(status="skipped-auto", skipped_reason="implementer-failed"),
        _entry(status="skipped-auto", skipped_reason="implementer-failed"),
        _entry(status="skipped-auto", skipped_reason="implementer-failed"),
    ]
    assert _ad._is_systemic_block(progress, "implementer-failed")


def test_systemic_block_budget_check_failed_not_exempted():
    progress = [
        _entry(status="skipped-auto", skipped_reason="budget-check-failed"),
        _entry(status="skipped-auto", skipped_reason="budget-check-failed"),
        _entry(status="skipped-auto", skipped_reason="budget-check-failed"),
    ]
    assert _ad._is_systemic_block(progress, "implementer-failed")
