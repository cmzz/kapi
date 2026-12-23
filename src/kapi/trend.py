"""Blocking trend 与 stale 检测。

update_trend：每轮 review 后追加 blocking 计数，维护 rounds_since_strict_decrease
            与 categories_seen
check_stale：判定 rounds_since_strict_decrease >= 3
"""

from __future__ import annotations

import argparse
import json
import re

from . import _io, paths as _paths, state as _state


STALE_THRESHOLD = 3

_REVIEW_PHASE_RE = re.compile(r"^review-r(\d+)$")


# ============================================================
# 连续同 category 计数（change fix-prompt-exhaustive-sweep）
#
# 只读 ``entry["phases"]``（review-rN 的 blocking ``categories``），MUST NOT 打开
# 任何 round-*.review.json，MUST NOT 落盘任何新 state 字段。
#
# 注：本节此前还包含"自报扫描声明的确定性复现检测"（``recurred_categories``/
# ``recurred_category_names``/``_fix_scanned_ordered``/``_parse_scanned_csv``），
# 已随 change change-wall-clock-budget 拆除（该检测近 14 天触发 856 次，复发率
# 过高证明"自报已扫完"信号本身不可信，见 proposal.md 动机数据 / coder-category-
# streak-sweep spec.md REMOVED Requirements）。``category_streaks`` 与
# ``categories_scanned`` 字段本身不受影响，继续保留。
# ============================================================


def _review_rounds_ordered(phases: dict) -> list[tuple[int, set[str]]]:
    """按轮次升序返回每个 review-rN 的 blocking category 集合。"""
    out: list[tuple[int, set[str]]] = []
    for k, v in (phases or {}).items():
        m = _REVIEW_PHASE_RE.match(k)
        if not m:
            continue
        cats = (v or {}).get("categories") or []
        out.append((int(m.group(1)), {c for c in cats if c}))
    out.sort(key=lambda t: t[0])
    return out


def category_streaks(phases: dict) -> dict[str, int]:
    """对每个在最近一轮 review 中被判 blocking 的 category，从最新轮向前逐轮追溯
    连续出现轮数（逐轮不中断，缺席即停止并清零；OQ2）。

    只读 ``entry["phases"]`` 中已落盘的逐轮 review ``categories``，MUST NOT 打开任何
    round-*.review.json。无 review 轮次时返回空 dict。
    """
    rounds = _review_rounds_ordered(phases)
    if not rounds:
        return {}
    latest_cats = rounds[-1][1]
    result: dict[str, int] = {}
    for c in latest_cats:
        streak = 0
        for _n, cats in reversed(rounds):
            if c in cats:
                streak += 1
            else:
                break
        result[c] = streak
    return result


def _next_rounds_since_decrease(trend: list[int], new_value: int) -> int:
    """根据新值更新 rounds_since_strict_decrease 计数。

    - 首轮（trend 为空）→ 0
    - 严格下降 → 0
    - 持平或上升 → prev_count + 1
    """
    if not trend:
        return 0
    prev = trend[-1]
    if new_value < prev:
        return 0
    return 0  # 这里在 caller 处与旧值合并；保留接口形态


def update_trend(args: argparse.Namespace) -> None:
    """review update-trend <seq> --metrics <json>。"""
    try:
        p = _paths.load_paths(args)
    except _paths.PathsError as e:
        _io.emit_error("env_missing", str(e), exit_code=3)
        return

    try:
        metrics = json.loads(args.metrics)
        if not isinstance(metrics, dict):
            raise ValueError("metrics 必须是 JSON 对象")
    except (json.JSONDecodeError, ValueError) as e:
        _io.emit_error("invalid_metrics", f"--metrics 解析失败：{e}", exit_code=2)
        return

    blocking = metrics.get("blocking")
    if not isinstance(blocking, int):
        _io.emit_error("invalid_metrics", "metrics.blocking 必须是整数", exit_code=2)
        return
    new_categories = metrics.get("categories") or []
    if not isinstance(new_categories, list):
        _io.emit_error("invalid_metrics", "metrics.categories 必须是数组", exit_code=2)
        return

    captured: dict = {}

    def mutate(state: dict) -> None:
        progress = state.get("progress") or []
        if not (1 <= args.seq <= len(progress)):
            raise ValueError(f"seq={args.seq} 超出 progress 长度（total={len(progress)}）")
        entry = progress[args.seq - 1]
        trend = list(entry.get("blocking_trend") or [])

        if not trend:
            new_rsd = 0
        else:
            prev = trend[-1]
            prev_rsd = int(entry.get("rounds_since_strict_decrease") or 0)
            if blocking < prev:
                new_rsd = 0
            else:
                new_rsd = prev_rsd + 1

        trend.append(blocking)

        seen = list(entry.get("categories_seen") or [])
        seen_set = set(seen)
        for c in new_categories:
            if c and c not in seen_set:
                seen_set.add(c)
                seen.append(c)

        entry["blocking_trend"] = trend
        entry["rounds_since_strict_decrease"] = new_rsd
        entry["categories_seen"] = seen

        captured["blocking_trend"] = trend
        captured["rounds_since_strict_decrease"] = new_rsd
        captured["categories_seen"] = seen

    try:
        _state.update_state(p.state_json, p.state_md, mutate)
    except ValueError as e:
        _io.emit_error("seq_out_of_range", str(e), exit_code=1)
        return
    except FileNotFoundError:
        _io.emit_error("state_not_found", f"STATE_JSON 不存在：{p.state_json}", exit_code=3)
        return

    _io.emit({"ok": True, **captured})


def check_stale(args: argparse.Namespace) -> None:
    """review check-stale <seq>。"""
    try:
        p = _paths.load_paths(args)
        state = _state.read_state(p.state_json)
    except (_paths.PathsError, FileNotFoundError) as e:
        _io.emit_error("env_missing", str(e), exit_code=3)
        return

    progress = state.get("progress") or []
    if not (1 <= args.seq <= len(progress)):
        _io.emit_error(
            "seq_out_of_range",
            f"seq={args.seq} 超出 progress 长度（total={len(progress)}）",
            exit_code=1,
        )
        return

    entry = progress[args.seq - 1]
    rsd = int(entry.get("rounds_since_strict_decrease") or 0)
    trend = entry.get("blocking_trend") or []
    stale = rsd >= STALE_THRESHOLD

    _io.emit(
        {
            "stale": stale,
            "rounds_since_strict_decrease": rsd,
            "blocking_trend": trend,
            "threshold": STALE_THRESHOLD,
        }
    )
