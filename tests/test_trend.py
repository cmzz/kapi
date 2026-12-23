"""trend 模块测试。"""

from __future__ import annotations

import json

import pytest

from kapi import state as _state, trend as _trend


def _bootstrap(env_setup, capsys, make_args, *changes):
    _state.init_run(make_args(plan_order=json.dumps(list(changes))))
    capsys.readouterr()
    for i, cid in enumerate(changes, start=1):
        _state.add_change(make_args(seq=i, change_id=cid, base=None))
        capsys.readouterr()


def _update_with(seq, blocking, categories, make_args):
    metrics = {"blocking": blocking, "categories": categories}
    _trend.update_trend(make_args(seq=seq, metrics=json.dumps(metrics)))


def test_first_round_baseline(env_setup, capsys, make_args):
    _bootstrap(env_setup, capsys, make_args, "add-foo")
    _update_with(1, 5, ["validation"], make_args)
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert payload["blocking_trend"] == [5]
    assert payload["rounds_since_strict_decrease"] == 0
    assert payload["categories_seen"] == ["validation"]


def test_strict_decrease_resets_counter(env_setup, capsys, make_args):
    _bootstrap(env_setup, capsys, make_args, "add-foo")
    _update_with(1, 5, ["validation"], make_args)
    capsys.readouterr()
    _update_with(1, 3, ["concurrency"], make_args)  # 严格下降
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert payload["blocking_trend"] == [5, 3]
    assert payload["rounds_since_strict_decrease"] == 0
    assert payload["categories_seen"] == ["validation", "concurrency"]


def test_stalemate_increments_counter(env_setup, capsys, make_args):
    _bootstrap(env_setup, capsys, make_args, "add-foo")
    _update_with(1, 5, [], make_args)
    capsys.readouterr()
    _update_with(1, 5, [], make_args)
    capsys.readouterr()
    _update_with(1, 5, [], make_args)
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert payload["blocking_trend"] == [5, 5, 5]
    assert payload["rounds_since_strict_decrease"] == 2


def test_increase_increments_counter(env_setup, capsys, make_args):
    _bootstrap(env_setup, capsys, make_args, "add-foo")
    _update_with(1, 4, [], make_args)
    capsys.readouterr()
    _update_with(1, 5, [], make_args)
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert payload["rounds_since_strict_decrease"] == 1


def test_categories_dedup_preserve_order(env_setup, capsys, make_args):
    _bootstrap(env_setup, capsys, make_args, "add-foo")
    _update_with(1, 5, ["validation", "concurrency"], make_args)
    capsys.readouterr()
    _update_with(1, 4, ["concurrency", "transaction"], make_args)
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert payload["categories_seen"] == ["validation", "concurrency", "transaction"]


def test_check_stale_false_below_threshold(env_setup, capsys, make_args):
    _bootstrap(env_setup, capsys, make_args, "add-foo")
    _update_with(1, 5, [], make_args)
    capsys.readouterr()
    _update_with(1, 5, [], make_args)
    capsys.readouterr()
    _trend.check_stale(make_args(seq=1))
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert payload["stale"] is False
    assert payload["rounds_since_strict_decrease"] == 1


def test_check_stale_true_at_threshold(env_setup, capsys, make_args):
    _bootstrap(env_setup, capsys, make_args, "add-foo")
    _update_with(1, 5, [], make_args)
    capsys.readouterr()
    _update_with(1, 5, [], make_args)
    capsys.readouterr()
    _update_with(1, 5, [], make_args)
    capsys.readouterr()
    _update_with(1, 5, [], make_args)  # rsd=3
    capsys.readouterr()
    _trend.check_stale(make_args(seq=1))
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert payload["stale"] is True
    assert payload["rounds_since_strict_decrease"] == 3
    assert payload["blocking_trend"] == [5, 5, 5, 5]


def test_update_trend_invalid_metrics(env_setup, capsys, make_args):
    _bootstrap(env_setup, capsys, make_args, "add-foo")
    with pytest.raises(SystemExit):
        _trend.update_trend(make_args(seq=1, metrics='{"blocking":"not-int"}'))
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert payload["error"] == "invalid_metrics"


# ============================================================
# change fix-prompt-exhaustive-sweep：连续计数 + 复现判定纯函数
# ============================================================


def _review(cats):
    return {"categories": list(cats)}


def _fix(scanned):
    return {"categories_scanned": scanned}


def test_category_streaks_empty_when_no_reviews():
    assert _trend.category_streaks({}) == {}
    assert _trend.category_streaks({"fix-r1": _fix("validation")}) == {}


def test_category_streaks_consecutive_two_and_three():
    phases = {
        "review-r0": _review(["error-handling"]),
        "review-r1": _review(["error-handling"]),
    }
    assert _trend.category_streaks(phases) == {"error-handling": 2}

    phases["review-r2"] = _review(["error-handling"])
    assert _trend.category_streaks(phases) == {"error-handling": 3}


def test_category_streaks_interrupt_resets_to_one():
    # r0 出现、r1 未出现、r2 又出现 → streak=1（不是 3）
    phases = {
        "review-r0": _review(["error-handling"]),
        "review-r1": _review(["validation"]),
        "review-r2": _review(["error-handling"]),
    }
    assert _trend.category_streaks(phases)["error-handling"] == 1


def test_category_streaks_only_counts_latest_round_categories():
    # error-handling 只在 r0 出现、r1 缺席 → 不在最近一轮，不计入结果
    phases = {
        "review-r0": _review(["error-handling"]),
        "review-r1": _review(["validation"]),
    }
    out = _trend.category_streaks(phases)
    assert "error-handling" not in out
    assert out["validation"] == 1


def test_no_history_returns_empty_structures():
    assert _trend.category_streaks({}) == {}


def test_recurred_categories_functions_removed():
    # change change-wall-clock-budget task 7.1：自报扫描声明的确定性复现检测已拆除
    # （近 14 天触发 856 次，复发率过高证明该自报信号本身不可信）。
    assert not hasattr(_trend, "recurred_categories")
    assert not hasattr(_trend, "recurred_category_names")
    assert not hasattr(_trend, "_fix_scanned_ordered")
    assert not hasattr(_trend, "_parse_scanned_csv")


# ============================================================
# round-1 fix（F9）：category_recurrence_after_sweep_claim 拆除后的行为回归
#
# 下面三个测试复用此前被删除的 test_recurred_categories_* 用例中的 phases
# 输入形态（跨轮命中 / 中断重置 / 缺失自报），用「拆除后唯一存活的同源信号」
# category_streaks 做正向断言，证明：(a) 删除复现检测不是靠巧合躲过其它
# 逻辑分支——同一份 phases 输入下 streaks 计算结果仍确定、正确；(b) fix-rN
# 的 categories_scanned 自报字段（无论存在/缺失/为 "-"）不会渗入 streaks
# 计算——streaks 只读 review-rN.categories，与 recurred_categories 曾经耦合
# fix-rN 自报的行为彻底解耦。仅靠 hasattr 反断言无法覆盖这两点。
# ============================================================


def test_streaks_unaffected_by_fix_self_report_cross_round_shape():
    # 对应已删除的 test_recurred_categories_cross_round_hit：fix-r1 自报
    # error-handling 后 review-r1 再次命中——旧代码会判定为"复现"；新代码
    # 不再有复现概念，但 category_streaks 必须仍将其识别为连续 2 轮命中。
    phases = {
        "review-r0": _review(["error-handling"]),
        "fix-r1": _fix("error-handling"),
        "review-r1": _review(["error-handling"]),
    }
    assert _trend.category_streaks(phases) == {"error-handling": 2}


def test_streaks_unaffected_by_fix_self_report_missing_shape():
    # 对应已删除的 test_recurred_categories_missing_self_report_no_verdict：
    # fix-r1 的 categories_scanned 为 "-" 或整个键缺失，均不影响 streaks 只读
    # review-rN.categories 的既有行为。
    phases = {
        "review-r0": _review(["error-handling"]),
        "fix-r1": _fix("-"),
        "review-r1": _review(["error-handling"]),
    }
    assert _trend.category_streaks(phases) == {"error-handling": 2}

    phases["fix-r1"] = {}  # 完全无 categories_scanned key
    assert _trend.category_streaks(phases) == {"error-handling": 2}


def test_streaks_reset_on_interrupt_even_with_fix_self_report_between():
    # 对应已删除的 test_recurred_categories_trigger_round_not_evidence：
    # review-r0 命中、fix-r1 自报、review-r1 未命中（换成别的 category）——
    # streaks 必须按"最近一轮"重新计算，不残留 error-handling 的历史命中。
    phases = {
        "review-r0": _review(["error-handling"]),
        "fix-r1": _fix("error-handling"),
        "review-r1": _review(["validation"]),
    }
    streaks = _trend.category_streaks(phases)
    assert "error-handling" not in streaks
    assert streaks["validation"] == 1
