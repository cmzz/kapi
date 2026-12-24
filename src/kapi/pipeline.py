"""高层管线：review / archive / implement-fix 的整段流程下沉。

设计目标：让 LLM 不再做"数据搬运"——focus 渲染、codex/openspec 子进程、
metrics 解析、phase/state 装订、git commit 等全部下沉到 CLI；LLM 只读一行 JSON。

复用约束：
- 不动 events.phase_enter / phase_exit / state.set_progress 等既有 CLI handler；
  本模块直接复用其内部 helper（append_event / update_state / parse_review / focus 模板）。
- 一次 update_state 内尽量完成多项装订（phase exit + trend + set_progress），
  保证原子性，避免连发多条 kapi 命令导致的中间态。
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import math
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any, Callable

from datetime import datetime

import jsonschema

from . import (
    _io,
    events as _events,
    fixer as _fixer,
    focus as _focus,
    paths as _paths,
    review as _review,
    schema as _schema,
    state as _state,
    telemetry as _telemetry,
    check_tampering as _check_tampering,
    test_tampering as _test_tampering,
    trend as _trend,
    verify as _verify,
)
from .config import Config, ConfigError, SUPPORTED_CODER_BACKENDS, load_config
from .engines import (
    ClaudeEngine,
    CodexEngine,
    EngineError,
    ReviewRunInputs,
    get_engine,
)
from .trend import STALE_THRESHOLD


def _should_rerun_tests(cfg: Config, p: _paths.Paths | None = None) -> bool:
    """判断 record 阶段是否应对 coder 自报 tests=pass 做真实复跑。

    优先级：
    1. ``cfg.verify.rerun_tests`` 显式配置 → 直接用。
    2. ``KAPI_MODE`` 环境变量 → 兼容 --shell-exports 旧路径。
    3. ``p.mode``（从 run.json 持久化读取）→ kapi init --auto 的默认编排路径，
       不经 --shell-exports 导出环境变量，通过 run.json 传递 mode。
    4. 三者均缺省 → False（interactive 默认不复跑）。
    """
    explicit = cfg.verify.rerun_tests
    if explicit is not None:
        return explicit
    env_mode = os.environ.get("KAPI_MODE")
    if env_mode is not None:
        return env_mode == "auto"
    if p is not None:
        return p.mode == "auto"
    return False


def _iso_to_ms(iso_str: str | None) -> int | None:
    """ISO 8601 → 毫秒时间戳。失败返回 None。"""
    if not iso_str:
        return None
    try:
        return int(datetime.fromisoformat(iso_str).timestamp() * 1000)
    except (ValueError, TypeError):
        return None


def _resolve_started_ms(cur: dict) -> int | None:
    """从 phase 记录取 started 基准（毫秒）。

    优先 ``started_ms``；缺失时回退解析 ``started_at``（ISO）。两者皆缺才 None。
    这让 phase 二次 exit（started_ms 已被首次 exit 抹掉，但 started_at 保留）
    以及只有 started_at 的路径仍能算出正确 duration。
    """
    started_ms = cur.get("started_ms")
    if started_ms is not None:
        return int(started_ms)
    return _iso_to_ms(cur.get("started_at"))


def _ensure_phase_in_progress(
    p: _paths.Paths,
    seq: int,
    phase: str,
    *,
    fallback_from_phase: str | None = None,
) -> bool:
    """兜底：若 phase 不在 in-progress 状态，自动补一次 enter。

    started_at 优先级：fallback_from_phase 的 done_at → 当前时间。
    这条逻辑用于修复主 session 漏调 ``kapi phase enter`` 导致的 started_at=null
    漂移（v1.0 实测：seq=3 add-checkpoint-store 的 fix-r2/r3/r4 全部丢 started_at）。

    返回 True 表示触发了补 enter；False 表示 phase 已经 in-progress 不动。
    """
    state = _state.read_state(p.state_json)
    entry = _get_entry(state, seq)
    cur = (entry.get("phases") or {}).get(phase) or {}
    if cur.get("status") == "in-progress":
        return False

    fallback_iso: str | None = None
    fallback_ms: int | None = None
    if fallback_from_phase:
        prev = (entry.get("phases") or {}).get(fallback_from_phase) or {}
        cand_iso = prev.get("done_at")
        cand_ms = _iso_to_ms(cand_iso)
        if cand_iso and cand_ms is not None:
            fallback_iso, fallback_ms = cand_iso, cand_ms
    if fallback_iso is None:
        fallback_iso = _io.now_iso()
        fallback_ms = _io.now_ms()

    def mutate(state: dict) -> None:
        entry = _get_entry(state, seq)
        phases = entry.setdefault("phases", {})
        existing = phases.get(phase)
        # 修复 F1 root-cause 扫描：这条兜底路径与 _do_phase_enter 写入同一份
        # phases[phase] 结构，覆盖同名 phase 的既有已结束记录（如 fixer 真实
        # 失败后被 _do_phase_exit 正常关闭、带 duration_ms 的记录）时同样必须
        # 滚存 attempt/prior_attempts_duration_ms（design D10），否则会被这里的
        # 兜底 enter 静默清零——与 F1 是同一类丢失，只是触发路径不同（主 session
        # 漏调显式 phase enter 时才会命中）。round-3 review 修复 F2 后，本函数
        # 的顶层守卫（`cur.status == "in-progress"` 时直接 return False）已排除
        # "同名 phase 仍是僵尸 in-progress"这一支——那一支的结清职责属于
        # `_do_phase_enter`（真实 respawn 的唯一落点，见其 docstring），不属于
        # 本函数。
        prior_ms = 0
        attempt_n = 1
        if existing:
            prior_ms = int(existing.get("prior_attempts_duration_ms") or 0)
            if existing.get("duration_ms") is not None:
                prior_ms += int(existing["duration_ms"])
            attempt_n = int(existing.get("attempt") or 1) + 1
        new_phase = {
            "status": "in-progress",
            "started_at": fallback_iso,
            "started_ms": fallback_ms,
            "attempt": attempt_n,
            "prior_attempts_duration_ms": prior_ms,
        }
        # round-2 fix F1：搬运 timeout_retries/timeout_last_ts，见 _carry_timeout_retry_metadata。
        _carry_timeout_retry_metadata(existing, new_phase)
        # F1（round-1 fix，coder-test-tampering-gate，同一 root-cause 的第二落点）：
        # 本函数与 _do_phase_exit 一样会整体重建 phases[phase]，implement phase 的
        # phase_enter_head 基线同样必须被搬运，否则主 session 漏调显式 phase enter
        # 触发本兜底路径时会静默丢失基线，重入后硬门可被绕过。
        if phase == "implement" and existing and existing.get("phase_enter_head"):
            new_phase["phase_enter_head"] = existing["phase_enter_head"]
        phases[phase] = new_phase

    _state.update_state(p.state_json, p.state_md, mutate)
    base = Path(entry.get("base") or _paths.base_for(p, seq, entry["change_id"]))
    _events.append_event(
        base / "events.jsonl",
        p.run_events,
        {
            "event": "phase.start",
            "ts": fallback_iso,
            "change_seq": seq,
            "change_id": entry["change_id"],
            "phase": phase,
            "auto_enter": True,
        },
    )
    return True


# ============================================================
# 外部依赖发现
# ============================================================


def _find_codex_bin(override: str | None = None) -> str:
    if override:
        return override
    p = shutil.which("codex")
    if not p:
        raise FileNotFoundError("未在 PATH 中找到 codex 命令；请先安装")
    return p


def _find_claude_bin(override: str | None = None) -> str:
    if override:
        return override
    p = shutil.which("claude")
    if not p:
        raise FileNotFoundError(
            "未在 PATH 中找到 claude 命令；请安装 Claude Code CLI 或在 [review.claude] bin 指定"
        )
    return p


def _find_openspec_bin(override: str | None = None) -> str:
    if override:
        return override
    p = shutil.which("openspec")
    if not p:
        raise FileNotFoundError("未在 PATH 中找到 openspec 命令")
    return p


def _portable_timeout_bin(override: Path | None = None) -> Path:
    if override:
        return override
    p = Path.home() / ".local" / "bin" / "portable-timeout"
    if not p.is_file():
        raise FileNotFoundError(f"portable-timeout 未安装：{p}（请先运行 kapi init）")
    return p


# ============================================================
# 状态装订原语（直接 mutate；不经 CLI 子进程）
# ============================================================


def _get_entry(state: dict, seq: int) -> dict:
    progress = state.get("progress") or []
    if not (1 <= seq <= len(progress)):
        raise ValueError(f"seq={seq} 超出 progress 数组长度（total={len(progress)}）")
    return progress[seq - 1]


def _carry_timeout_retry_metadata(existing: dict | None, new_phase: dict) -> None:
    """把上一条 phase 记录的 timeout_retries/timeout_last_ts 原样搬进新记录（原地修改 new_phase）。

    round-2 fix F1 root-cause：``agent.record_timeout`` 写入的重试计数与
    ``_do_phase_enter``/``_ensure_phase_in_progress`` 重建同名 phase 记录是两条
    独立写入路径——后者此前只滚存 duration/attempt，未搬运 timeout 元数据，导致
    "record-timeout → 回到 3a 重派（_do_phase_enter）→ 下一轮 timeout-budget"读到
    retries=0，5 次超时耗尽机制永远无法收敛。两个调用点必须共享同一份搬运逻辑，
    不得各自为政（否则未来新增第三个"重建 phase 记录"的调用点会重新引入同一缺陷）。
    """
    if not existing:
        return
    if "timeout_retries" in existing:
        new_phase["timeout_retries"] = existing["timeout_retries"]
    if "timeout_last_ts" in existing:
        new_phase["timeout_last_ts"] = existing["timeout_last_ts"]


def _do_phase_enter(
    p: _paths.Paths, seq: int, phase: str, *, extra: dict | None = None
) -> dict:
    """phase enter 的纯内部版本。

    change change-wall-clock-budget（design D10）：同名 phase 被重新进入时
    （implement 超时重派、fix-rN 同轮次失败重试、archive 失败后 force-archive
    二次尝试），把上一条已存在记录已经产生的贡献值（`duration_ms` +
    `prior_attempts_duration_ms`）滚存进新记录的 `prior_attempts_duration_ms`
    字段，不得丢弃——否则累计墙钟预算查询会永久漏算更早尝试的时长。

    round-3 review 修复 F1/F2（真实 respawn 是本函数的唯一职责边界，design D-2）：
    上一条记录也可能仍停留在 ``status=in-progress``、从未经历过任何正式
    ``_do_phase_exit``——典型场景是单次 agent 超时后编排层直接回到本函数重新
    发起 respawn（``kapi agent record-timeout`` 按 D-2 裁决只做重试计数、绝不
    触碰 phase 记录本身，见 agent.py）。这种"僵尸 in-progress"记录同样必须在
    真实 respawn 发生的这一刻被结清：用它自己的 ``started_ms`` 到"现在"（本次
    重新进入）之间的真实耗时滚存进新 attempt 的 `prior_attempts_duration_ms`，
    否则这段已耗用的墙钟时长会被永久遗漏——与是否由超时触发无关，任何未经
    正常 exit 的既有 attempt 都按同一规则兜底结清。
    """
    _events._validate_phase(phase)
    started_at = _io.now_iso()
    started_ms = _io.now_ms()
    captured: dict[str, Any] = {}
    extra = extra or {}

    def mutate(state: dict) -> None:
        entry = _get_entry(state, seq)
        if not entry.get("base"):
            base = _paths.base_for(p, seq, entry["change_id"])
            base.mkdir(parents=True, exist_ok=True)
            entry["base"] = str(base)
        phases = entry.setdefault("phases", {})
        existing = phases.get(phase)
        prior_ms = 0
        attempt_n = 1
        if existing:
            # 同名 phase 被重新进入：把上一条记录（无论 status=done 还是 failed）
            # 已产生的贡献值滚存，不丢弃（design D10，修复 F1）。
            prior_ms = int(existing.get("prior_attempts_duration_ms") or 0)
            if existing.get("duration_ms") is not None:
                prior_ms += int(existing["duration_ms"])
            elif existing.get("status") == "in-progress":
                # round-3 review 修复 F1/F2：上一条记录从未被正式 exit（僵尸
                # in-progress，典型为超时后真实 respawn），用它自身的
                # started_ms 到本次重新进入这一刻结清已耗用时长。
                stale_started_ms = _resolve_started_ms(existing)
                if stale_started_ms is not None:
                    prior_ms += max(0, started_ms - int(stale_started_ms))
            attempt_n = int(existing.get("attempt") or 1) + 1
        new_phase = {
            "status": "in-progress",
            "started_at": started_at,
            "started_ms": started_ms,
            "attempt": attempt_n,
            "prior_attempts_duration_ms": prior_ms,
        }
        if phase == "implement":
            # change coder-test-tampering-gate（检出基线）：phase_enter_head MUST 只在
            # 首次进入时捕获一次；同一 phase 任何原因重入（超时重派、或本硬门拒绝装订
            # 后的重交）MUST NOT 用重入时刻的新 HEAD 覆盖已存在的非空值——否则已产生的
            # 篡改 commit 会被"洗出"检出区间，硬门被绕过（design「基线的重入语义」）。
            # 唯一允许覆盖的情形是该字段当前为空（此前捕获失败降级为不可验证）。
            prior_phase_enter_head = (existing or {}).get("phase_enter_head")
            new_phase["phase_enter_head"] = prior_phase_enter_head or _try_git_head(p.repo_root)
        # round-2 fix F1：搬运 timeout_retries/timeout_last_ts（见 _carry_timeout_retry_metadata）。
        # 必须在 **extra 之前完成，让显式传入的 extra（若真的携带同名字段）仍可覆盖。
        _carry_timeout_retry_metadata(existing, new_phase)
        new_phase.update(extra)
        phases[phase] = new_phase
        captured["change_id"] = entry["change_id"]
        captured["base"] = entry["base"]

    _state.update_state(p.state_json, p.state_md, mutate)
    base = Path(captured["base"])
    _events.append_event(
        base / "events.jsonl",
        p.run_events,
        {
            "event": "phase.start",
            "ts": started_at,
            "change_seq": seq,
            "change_id": captured["change_id"],
            "phase": phase,
        },
    )
    return {"base": captured["base"], "change_id": captured["change_id"], "started_at": started_at}


# ============================================================
# _do_phase_exit 调用点 handoff 契约（结构不变量 R1，第二层）
# ============================================================
#
# 背景缺陷（已复发多次）：record_implement / record_fix 把 tests_verified 等已算出的字段
# 写进 `extra={...}` 传给 _do_phase_exit，但 _do_phase_exit 转发给 telemetry.emit_phase_exit
# 时曾经只透传 `engine`，导致这些字段在调用点被静默丢弃、telemetry 侧永远看不到。
#
# PHASE_EXIT_EXTRA_CONTRACT：声明每个 phase family 中，已算出并写入 `extra` 的字段
# MUST 被 _do_phase_exit 透传给 telemetry。
#
# PHASE_EXIT_EXTRA_LOCAL_ONLY：显式登记"已算出但故意只落 state phase record、不透传
# telemetry"的字段（如 commit/summary 路径——已有更合适的落点，透传只会重复 payload）。
#
# 每个出现在 record_implement / record_fix 的 `_do_phase_exit(..., extra={...})` 字面量里
# 的字段名，MUST 属于二者之一，否则 `tests/test_structural_invariants.py` 的 AST 扫描会 fail
# （防止新增已算出字段既不透传也不登记、悄悄被丢）。
PHASE_EXIT_EXTRA_CONTRACT: dict[str, frozenset[str]] = {
    "implement": frozenset({"tests_verified"}),
    "fix": frozenset({"tests_verified"}),
}

PHASE_EXIT_EXTRA_LOCAL_ONLY: dict[str, frozenset[str]] = {
    "implement": frozenset({
        "commit", "tasks", "tests", "summary", "reason", "notes",
        "rerun_tail", "missing_keys",
    }),
    "fix": frozenset({
        "commit", "fixed", "tests", "summary", "categories_scanned",
        "regressions_added", "reason", "notes", "rerun_tail", "missing_keys",
    }),
}


def _phase_family(phase: str) -> str:
    """把具体 phase（如 fix-r2）折叠为 handoff 契约的 family key（fix）。"""
    if phase == "implement":
        return "implement"
    if phase.startswith("fix-r"):
        return "fix"
    return phase


def _do_phase_exit(
    p: _paths.Paths,
    seq: int,
    phase: str,
    *,
    status: str,
    extra: dict | None = None,
    progress_updates: dict | None = None,
) -> dict:
    """phase exit + 可选的 progress 字段更新（一次 update_state 完成）。"""
    _events._validate_phase(phase)
    done_at = _io.now_iso()
    done_ms = _io.now_ms()
    extra = extra or {}
    progress_updates = progress_updates or {}
    captured: dict[str, Any] = {}

    def mutate(state: dict) -> None:
        entry = _get_entry(state, seq)
        phases = entry.setdefault("phases", {})
        cur = phases.get(phase) or {}
        started_ms = _resolve_started_ms(cur)
        started_at = cur.get("started_at")
        duration_ms = max(0, done_ms - started_ms) if started_ms is not None else None
        new_phase: dict[str, Any] = {
            "status": status,
            "done_at": done_at,
            "duration_ms": duration_ms,
        }
        if started_at:
            new_phase["started_at"] = started_at
        if started_ms is not None:
            new_phase["started_ms"] = started_ms
        if cur.get("generator_backend"):
            new_phase["generator_backend"] = cur["generator_backend"]
        # 保留本次尝试的 attempt/prior_attempts_duration_ms（design D10）：这两个
        # 字段由 _do_phase_enter 写入 in-progress 记录，exit 时必须原样保留，
        # 否则 budget-check 读取侧无法看到"此前已结束尝试的滚存时长"。
        if "attempt" in cur:
            new_phase["attempt"] = cur["attempt"]
        if "prior_attempts_duration_ms" in cur:
            new_phase["prior_attempts_duration_ms"] = cur["prior_attempts_duration_ms"]
        # F1（round-1 fix，coder-test-tampering-gate）：phase_enter_head 是测试篡改
        # 硬门的检出基线（design「基线的重入语义」），只在 _do_phase_enter 首次捕获，
        # 此后任何原因的 phase exit（含硬门拒绝装订产生的 status="failed"）都 MUST
        # 原样保留非空值，否则下一次 _do_phase_enter 读到的 `existing` 里该字段已
        # 丢失，会误判"从未捕获"而用重入时刻的新 HEAD 重新捕获，导致此前已产生的
        # 候选 commit 被排除出下一次检出区间，硬门被绕过。
        if cur.get("phase_enter_head"):
            new_phase["phase_enter_head"] = cur["phase_enter_head"]
        # round-2 fix F1（三处重建 phases[phase] 的调用点必须共享同一份搬运契约，
        # 见 _carry_timeout_retry_metadata）：即便本次是最终成功收尾，也不清空
        # 已发生过的 timeout 元数据——保留可观测性，且避免未来若该 phase 记录
        # 被再次重入（如 archive force-archive 二次尝试）时静默丢失。
        _carry_timeout_retry_metadata(cur, new_phase)
        new_phase.update(extra)
        phases[phase] = new_phase
        # progress 字段批量更新
        for k, v in progress_updates.items():
            entry[k] = v
        if progress_updates.get("status") and not entry.get("started_at"):
            entry["started_at"] = _io.now_iso()
        captured["change_id"] = entry["change_id"]
        captured["base"] = entry.get("base") or str(
            _paths.base_for(p, seq, entry["change_id"])
        )
        captured["duration_ms"] = duration_ms

    _state.update_state(p.state_json, p.state_md, mutate)
    base = Path(captured["base"])
    event_name = _events._phase_base_event_name(phase) + (
        "." + ("done" if status == "done" else "failed")
    )
    _events.append_event(
        base / "events.jsonl",
        p.run_events,
        {
            "event": event_name,
            "ts": done_at,
            "change_seq": seq,
            "change_id": captured["change_id"],
            "phase": phase,
            "duration_ms": captured["duration_ms"],
            **extra,
        },
    )
    # telemetry：高层 review-rN / archive-done 走专用 emit；其余统一走 phase.exit
    if not (phase.startswith("review-r") or (phase == "archive" and status == "done")):
        # handoff 透传：PHASE_EXIT_EXTRA_CONTRACT 声明的、本次 extra 中已算出的字段
        # 必须一并透给 telemetry（不能像历史缺陷那样只透 engine，把 tests_verified 等丢在调用点）。
        telemetry_extra: dict[str, Any] = {}
        if isinstance(extra, dict):
            if extra.get("engine"):
                telemetry_extra["engine"] = extra["engine"]
            handoff_fields = PHASE_EXIT_EXTRA_CONTRACT.get(_phase_family(phase), frozenset())
            for field in handoff_fields:
                if field in extra:
                    telemetry_extra[field] = extra[field]
        _telemetry.emit_phase_exit(
            proj_key=p.proj_key,
            canonical_proj_key=p.canonical_proj_key,
            run_ts=p.run_ts,
            change_seq=seq,
            change_id=captured["change_id"],
            phase=phase,
            status=status,
            duration_ms=captured["duration_ms"],
            base=base,
            state_json=p.state_json,
            run_events=p.run_events,
            outcome_reason=extra.get("reason") if isinstance(extra, dict) else None,
            extra=telemetry_extra or None,
        )
    # 结算观测（change change-wall-clock-budget，design D11/D13）：纯观测，不得影响
    # 本次 phase-exit 的既有返回值/副作用（不向上传播异常、不改变返回体）。不调用
    # auto-decide、不改 progress.status；结算检查自身失败 MUST NOT 完全静默，见 D13。
    _run_budget_settlement_observation_safely(p, seq, phase, captured["change_id"])
    return {
        "change_id": captured["change_id"],
        "base": captured["base"],
        "duration_ms": captured["duration_ms"],
    }


# ============================================================
# 累计墙钟预算结算观测（change change-wall-clock-budget，design D11/D13）
# ============================================================


def _emit_budget_settlement_observation(
    p: _paths.Paths, seq: int, phase: str, change_id: str
) -> None:
    """纯观测：读一次累计墙钟、比对预算，超限则 emit 一条可区分的结算记录。

    与 events.py::budget_check（门禁路径）复用同一份范围过滤 + 合法性校验逻辑
    （`_events._scoped_valid_phases`），但 MUST NOT 写任何 state（不调用
    `_state.update_state`/`state.set_progress`）——超限与否均不改变
    `progress[seq-1]` 的任何字段（design D11 「state 侧边界」）。任何异常均向上
    传播，由调用方 `_run_budget_settlement_observation_safely` 负责兜底。
    """
    state = _state.read_state(p.state_json)
    entry = _get_entry(state, seq)
    # 修复 F7 root-cause 扫描：与 events.py::budget_check 共用同一份顶层 phases
    # 字典校验，避免此处独立一份 `entry.get("phases") or {}` 把损坏值伪装成
    # 合法初始态（该 helper 抛出的 BudgetCheckDataError 由调用方兜底捕获）。
    phases = _events._require_phases_dict(entry)
    scoped = _events._scoped_valid_phases(phases)
    cumulative_ms = _state.total_duration_ms(scoped) or 0
    cfg = load_config(p.repo_root)
    budget_ms = int(cfg.coder.wall_clock_budget_hours * 3600 * 1000)
    if cumulative_ms >= budget_ms:
        _telemetry.emit_budget_exceeded(
            proj_key=p.proj_key,
            canonical_proj_key=p.canonical_proj_key,
            run_ts=p.run_ts,
            change_seq=seq,
            change_id=change_id,
            phase=phase,
            cumulative_ms=cumulative_ms,
            budget_ms=budget_ms,
            budget_hours=cfg.coder.wall_clock_budget_hours,
            checkpoint="phase-exit-settlement",
        )


def _run_budget_settlement_observation_safely(
    p: _paths.Paths, seq: int, phase: str, change_id: str
) -> None:
    """结算观测的唯一调用入口（design D13）。纯观测边界：MUST NOT 阻断已完成的
    phase-exit、MUST NOT 触发 auto-decide/收敛、MUST NOT 向调用方传播任何异常。
    检测本身失败时 MUST best-effort 留一条可查的失败记录，不得完全静默——该记录
    的写入失败同样 MUST NOT 传播（双层保护）。
    """
    try:
        _emit_budget_settlement_observation(p, seq, phase, change_id)
    except Exception as exc:
        try:
            _telemetry.emit_budget_settlement_check_failed(
                proj_key=p.proj_key,
                canonical_proj_key=p.canonical_proj_key,
                run_ts=p.run_ts,
                change_seq=seq,
                change_id=change_id,
                phase=phase,
                error=type(exc).__name__,
            )
        except Exception:
            pass  # 留痕本身失败：吞掉，不得让这一层失败反过来影响 phase-exit


# ============================================================
# spawn/渲染前的最终墙钟预算门禁（change change-wall-clock-budget，round-4 review 修复 F1）
# ============================================================


def _reconcile_and_check_budget_gate(p: _paths.Paths, seq: int, phase: str) -> dict | None:
    """`_do_phase_enter` 之后、任何 spawn/渲染动作之前的最终墙钟预算门禁。

    根因（round-4 review F1）：超时重派路径上，编排层回到 3a/3b 起手先调
    `kapi phase budget-check`——此时上一次超时留下的僵尸 in-progress attempt 尚未
    结清，对累计口径贡献恰好是 0（`_scoped_valid_phases` 只计已终结 phase）。只有
    随后 `kapi implement/fix run` 内部的 `_do_phase_enter` 才把这段僵尸 in-progress
    已耗用的时长滚存进新 attempt 的 `prior_attempts_duration_ms`（design D10）。若
    这次滚存把累计推过预算线，此前那次门禁读数已经过期——旧代码在此处不再复查，
    直接继续 spawn/渲染新的 attempt，允许已经跨线的 change 无限重派下去。

    调用方 MUST 紧跟在 `_do_phase_enter` 之后、任何 spawn/渲染动作之前调用本函数：
    - 未超限 → 返回 ``None``，调用方按原计划继续 spawn/渲染。
    - 超限（或门禁查询自身失败——fail-closed，查询失败不得被当作"未超限"放行，
      与 ``events.budget_check`` 的既有原则一致）→ 立即用通用 `_do_phase_exit` 把
      刚被 `_do_phase_enter` 打开的这条 in-progress 记录结清为 failed（不留悬挂
      phase，一并触发既有结算观测），返回标准 ``{"ok": False, ...}`` 错误 dict，
      调用方必须原样返回给上游、不得继续 spawn/渲染。``error`` 字段二取一：
      ``budget_check_failed``（state 读取/校验本身失败——不可读、字段缺失、类型
      非法、非有限值）/ ``budget_exceeded``（state 读取成功且累计确实超限）。

      round-7 review 修复 F1/F2/F3（design inversion）：门禁的正确性只依据 state
      判定，MUST NOT 依赖任何 telemetry 写入的成败——上述二分类均完全由 state
      侧决定。真超限时仍会尝试写一条 ``checkpoint="phase-start-gate"`` 的
      ``phase.budget_exceeded`` telemetry（best-effort，见
      ``_telemetry.emit_budget_exceeded_safely``），但这条记录纯属事后留痕：
      写入成功或失败（含双重失败）都不改变已经返回的 ``error`` 字段——不再有
      round-6 引入的第三种 ``budget_exceeded_telemetry_failed``（该值从未被
      kapi-run.md 的分发契约识别，一旦产出就会误落入 implementer-failed/
      fixer-failed 通用重试分支，等于门禁被绕过，见 round-7 F2 finding）。

    口径细节（区别于 `events.budget_check`）：`_scoped_valid_phases` 只累计
    ``status ∈ {done, failed}`` 的已终结 phase——本函数调用时刚被 `_do_phase_enter`
    打开的 ``phase`` 本身恒是 ``in-progress``，天然被 `_scoped_valid_phases` 排除在
    外，即便它的 `prior_attempts_duration_ms` 字段已经装着上一条僵尸 in-progress
    attempt 刚结清滚存的真实时长（design D10）——这正是 F1 复现的关键：若只是
    照搬 `events.budget_check` 的口径，这段刚滚存的时长会因为"载体本身仍在途"
    而被隐形地排除在这次门禁判定之外，永远读不到。因此本函数额外把 `phase` 自身
    的 `prior_attempts_duration_ms` 显式加回累计（其余 phase 仍走 `_scoped_valid_phases`
    的既有终结态口径），才能让"刚被滚存但载体尚未终结"的时长在这唯一的补充门禁点
    上真正生效。
    """
    query_failed = False
    cumulative_ms: int | None = None
    budget_ms: int | None = None
    try:
        state = _state.read_state(p.state_json)
        entry = _get_entry(state, seq)
        phases = _events._require_phases_dict(entry)
        scoped = _events._scoped_valid_phases(phases)
        cfg = load_config(p.repo_root)
        budget_ms = int(cfg.coder.wall_clock_budget_hours * 3600 * 1000)
        cumulative_ms = _state.total_duration_ms(scoped) or 0

        cur = phases.get(phase)
        if isinstance(cur, dict):
            prior_ms = cur.get("prior_attempts_duration_ms")
            if prior_ms is not None:
                if (
                    isinstance(prior_ms, bool)
                    or not isinstance(prior_ms, (int, float))
                    or not math.isfinite(prior_ms)
                    or prior_ms < 0
                ):
                    raise _events.BudgetCheckDataError(
                        f"phase {phase!r} 的 prior_attempts_duration_ms 非法：{prior_ms!r}"
                    )
                cumulative_ms += int(prior_ms)

        exceeded = cumulative_ms >= budget_ms
    except Exception:  # noqa: BLE001 - fail-closed，同 events.budget_check 既有原则
        query_failed = True
        exceeded = True

    if not exceeded:
        return None

    # 无论超限还是查询本身失败，都不得让 _do_phase_enter 刚打开的 in-progress
    # attempt 悬挂——统一走 _do_phase_exit 收尾。change_id 用一次尽力而为的独立
    # 读取，读取失败也不得阻止 phase 被关闭（结清动作优先于 change_id 是否可读）。
    try:
        change_id = _get_entry(_state.read_state(p.state_json), seq).get("change_id")
    except Exception:
        change_id = None

    reason = (
        "budget-check-query-failed-post-enter" if query_failed else "budget-exceeded-post-enter"
    )

    # round-5 review 修复 F2：真正超限（非查询自身失败）时，MUST 额外记一条
    # checkpoint="phase-start-gate" 的门禁拦截 telemetry ——与 events.py::budget_check
    # 的既有 pre-enter 门禁使用同一 checkpoint 语义，和下方 `_do_phase_exit` 内置的
    # phase-exit-settlement 结算观测（design D11/D13，任意 phase 正常收尾时"顺带"
    # 观测一次，不代表真的拦下过 spawn）明确区分。若省略这一条，这次真实拦截会
    # 只留下一条与其他普通结算观测无法区分的记录，reviewer 已指出这会让"实际
    # 阻止 spawn 的门禁"在可观测性上被错误归类为纯观测（同 F2 finding 的核心不变量：
    # 真实拦截 MUST 可被单独识别）。query_failed 分支不产出该事件——与
    # events.py::budget_check 对查询失败同样不 emit phase.budget_exceeded 的既有
    # 先例保持一致（查询失败的可观测性走后续 `kapi auto-decide --trigger
    # budget-check-failed` 产生的 auto_decide.decision 事件，不重复建模）。
    #
    # round-7 review 修复 F1/F2（design inversion）：门禁判定到此已经完全由 state
    # 独立做出（`query_failed`/`exceeded` 只依赖上面已校验过的累计值/预算值），
    # 下面的 telemetry 留痕 MUST 是纯粹的事后动作，不得反过来影响已经做出的判定。
    # 真正超限（非查询自身失败）时仍尝试记一条 checkpoint="phase-start-gate" 的
    # 门禁拦截 telemetry——与 events.py::budget_check 的既有 pre-enter 门禁使用同一
    # checkpoint 语义，和下方 `_do_phase_exit` 内置的 phase-exit-settlement 结算
    # 观测（design D11/D13，任意 phase 正常收尾时"顺带"观测一次，不代表真的拦下过
    # spawn）明确区分。query_failed 分支不产出该事件——与 events.py::budget_check
    # 对查询失败同样不 emit phase.budget_exceeded 的既有先例保持一致（查询失败的
    # 可观测性走后续 `kapi auto-decide --trigger budget-check-failed` 产生的
    # auto_decide.decision 事件，不重复建模）。
    #
    # 写入用 `emit_budget_exceeded_safely`（best-effort，内部双层保护：主记录失败
    # 时尝试一条可区分的 fallback 留痕，fallback 自身失败同样被吞掉），写入成功
    # 或失败（含双重失败）均 MUST NOT 改变下方返回的 `error` 字段——round-6 曾在
    # 这里引入第三种 `budget_exceeded_telemetry_failed`，但该值从未被 kapi-run.md
    # 的分发契约识别，一旦真的产出就会落入下游 implementer-failed/fixer-failed
    # 通用重试分支，等于门禁被绕过（round-7 review F2 finding 的核心问题）。不启动
    # spawn（下方 `_do_phase_exit` 原子结清 in-progress attempt）始终是本函数最核心
    # 的不变量，与 telemetry 是否可用完全解耦。
    if not query_failed:
        _telemetry.emit_budget_exceeded_safely(
            proj_key=p.proj_key,
            canonical_proj_key=p.canonical_proj_key,
            run_ts=p.run_ts,
            change_seq=seq,
            change_id=change_id,
            phase=phase,
            cumulative_ms=cumulative_ms if cumulative_ms is not None else 0,
            budget_ms=budget_ms if budget_ms is not None else 0,
            budget_hours=cfg.coder.wall_clock_budget_hours,
            checkpoint="phase-start-gate",
        )

    _do_phase_exit(
        p,
        seq,
        phase,
        status="failed",
        extra={"reason": reason},
        progress_updates={"status": "needs-user-decision", "reason": reason},
    )
    error = "budget_check_failed" if query_failed else "budget_exceeded"
    return {
        "ok": False,
        "seq": seq,
        "change_id": change_id,
        "phase": phase,
        "error": error,
        "reason": reason,
        "cumulative_ms": cumulative_ms,
        "budget_ms": budget_ms,
    }


def _do_review_phase_exit_and_trend(
    p: _paths.Paths, seq: int, phase: str, metrics: dict
) -> dict:
    """review-rN done：phase exit + update_trend + capture stale。一次 IO 完成。"""
    blocking = int(metrics.get("blocking", 0))
    new_categories = metrics.get("categories") or []
    done_at = _io.now_iso()
    done_ms = _io.now_ms()
    captured: dict[str, Any] = {}

    def mutate(state: dict) -> None:
        entry = _get_entry(state, seq)
        phases = entry.setdefault("phases", {})
        cur = phases.get(phase) or {}
        started_ms = _resolve_started_ms(cur)
        started_at = cur.get("started_at")
        duration_ms = max(0, done_ms - started_ms) if started_ms is not None else None
        new_phase: dict[str, Any] = {
            "status": "done",
            "done_at": done_at,
            "duration_ms": duration_ms,
            "verdict": metrics.get("verdict"),
            "blocking": blocking,
            "advisory": metrics.get("advisory"),
            "categories": metrics.get("categories"),
        }
        if started_at:
            new_phase["started_at"] = started_at
        if started_ms is not None:
            new_phase["started_ms"] = started_ms
        # 保留本次尝试的 attempt/prior_attempts_duration_ms（design D10，修复 F2）：
        # 与 _do_phase_exit 同一套契约——同名 review-rN 首次失败重试后成功时，
        # 若不保留这两个字段，_do_phase_enter 已滚存的此前失败尝试时长会在这里
        # 被整体覆盖丢弃，累计墙钟预算只能看到最后一次尝试的时长。
        if "attempt" in cur:
            new_phase["attempt"] = cur["attempt"]
        if "prior_attempts_duration_ms" in cur:
            new_phase["prior_attempts_duration_ms"] = cur["prior_attempts_duration_ms"]

        phases[phase] = new_phase

        trend = list(entry.get("blocking_trend") or [])
        if not trend:
            new_rsd = 0
        else:
            prev = trend[-1]
            prev_rsd = int(entry.get("rounds_since_strict_decrease") or 0)
            new_rsd = 0 if blocking < prev else prev_rsd + 1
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

        captured["change_id"] = entry["change_id"]
        captured["base"] = entry.get("base")
        captured["duration_ms"] = duration_ms
        captured["blocking_trend"] = trend
        captured["rounds_since_strict_decrease"] = new_rsd

    _state.update_state(p.state_json, p.state_md, mutate)
    base = Path(captured["base"])
    event_name = _events._phase_base_event_name(phase) + ".done"
    _events.append_event(
        base / "events.jsonl",
        p.run_events,
        {
            "event": event_name,
            "ts": done_at,
            "change_seq": seq,
            "change_id": captured["change_id"],
            "phase": phase,
            "duration_ms": captured["duration_ms"],
            "verdict": metrics.get("verdict"),
            "blocking": blocking,
            "advisory": metrics.get("advisory"),
            "categories": metrics.get("categories"),
        },
    )
    # 结算观测（change change-wall-clock-budget，design D11/D13）：纯观测，不得影响
    # 本次 review phase-exit 的既有返回值/副作用。review-rN 不经 _do_phase_exit
    # （有自己的一次性 mutate 装订，见本函数），因此在此单独调用一次，确保结算观测
    # 覆盖全部四类 in-scope phase 的 exit 点，不遗漏 review-rN。
    _run_budget_settlement_observation_safely(p, seq, phase, captured["change_id"])
    return {
        "stale": captured["rounds_since_strict_decrease"] >= STALE_THRESHOLD,
        "rounds_since_strict_decrease": captured["rounds_since_strict_decrease"],
        "blocking_trend": captured["blocking_trend"],
    }


# ============================================================
# Codex 子进程
# ============================================================


def _codex_exec(
    *,
    repo_root: Path,
    schema_path: Path,
    focus_text: str,
    review_out: Path,
    events_out: Path,
    timeout_sec: int,
    codex_bin: str,
    portable_timeout: Path,
) -> int:
    """单次 codex exec 子进程。返回 exit code（124=timeout，127=not found）。

    本函数对外签名保留作为 test seam（``test_pipeline.py`` 通过 monkeypatch 替换它）。
    实际逻辑下沉到 :class:`engines.CodexEngine`。
    """
    return CodexEngine(codex_bin).run(
        ReviewRunInputs(
            repo_root=repo_root,
            schema_path=schema_path,
            focus_text=focus_text,
            review_out=review_out,
            events_out=events_out,
            timeout_sec=timeout_sec,
            portable_timeout=portable_timeout,
        )
    )


def _claude_exec(
    *,
    repo_root: Path,
    schema_path: Path,
    focus_text: str,
    review_out: Path,
    events_out: Path,
    timeout_sec: int,
    claude_bin: str,
    portable_timeout: Path,
    model: str | None = None,
    extra_args: tuple[str, ...] = (),
) -> int:
    """单次 ``claude -p`` 子进程；同样以函数形式暴露便于测试 monkeypatch。"""
    return ClaudeEngine(claude_bin, model=model, extra_args=extra_args).run(
        ReviewRunInputs(
            repo_root=repo_root,
            schema_path=schema_path,
            focus_text=focus_text,
            review_out=review_out,
            events_out=events_out,
            timeout_sec=timeout_sec,
            portable_timeout=portable_timeout,
        )
    )


# ============================================================
# review run（高层入口）
# ============================================================


def _classify_bad_review_output(raw: str, err: json.JSONDecodeError) -> str:
    """引擎退出 0 但输出文件不是合法 review JSON 时，给出可诊断的失败原因。

    最常见形态：codex ``-o``（``--output-last-message``）写入的是 agent 最后一条消息。
    若 turn 在产出 schema JSON 之前结束（exec 轮次耗尽 / 模型提前收尾），落盘的就是一段
    散文，此时报成笼统的 JSON 语法错误会误导排查方向，应明确指出"未产出终判"。
    """
    stripped = raw.strip()
    if not stripped:
        return "empty_output:引擎退出 0 但输出文件为空（未产出终判 JSON）"
    if not stripped.startswith("{"):
        snippet = " ".join(stripped[:200].split())
        return (
            "non_json_output:引擎未产出终判 JSON——输出文件首字符不是 '{'。"
            "codex -o 写的是 agent 最后一条消息，很可能 turn 在产出 schema 前结束"
            f"（轮次耗尽 / 提前收尾）；实际内容片段：{snippet!r}"
        )
    return f"invalid_json:{err}"


def _classify_bad_review_schema(err: jsonschema.ValidationError) -> str:
    """引擎产出合法 JSON 但不符合 ``REVIEW_SCHEMA`` 时的可诊断失败原因。

    与 ``_classify_bad_review_output`` 同级：合法 JSON 语法不代表合法 review 结构
    （缺 ``verdict``/``findings`` 必填字段、``findings`` 非数组、finding 缺必填字段、
    枚举越界等）。这类输出 MUST NOT 被当作成功——否则 pass2 会以空替身静默"成功"、
    pass1 会在执行 pass2 后才在 ``parse_review`` 处炸掉，绕过降级与 telemetry 语义。
    """
    loc = "/".join(str(p) for p in err.absolute_path) or "(root)"
    return f"invalid_review_schema:{loc}:{err.message}"


def _render_focus(
    p: _paths.Paths,
    change_id: str,
    round_n: int,
    implement_commit: str | None,
    base: Path | None = None,
    project_context_override: Path | None = None,
    entry: dict | None = None,
) -> tuple[str, str, int]:
    """渲染 focus 文本；返回 (text, project_context_source, fixed_history_count)。

    Raises:
        focus.TestTamperingHistoryError: 某 phase 标记 test_tampering_candidates_written=true
            但对应候选申报文件缺失/损坏/不满足 schema——fail-closed，调用方 MUST NOT
            继续渲染出一份看似完整的 focus 文本（见 spec.md「通过硬门的候选与申报
            内容 MUST 进入 review 输入供其审查」）。
    """
    ctx, src = _focus.load_project_context(p.repo_root, project_context_override)
    fixed_count = 0
    tampering_md = ""
    if entry is not None and base is not None:
        phase_flags = _focus._test_tampering_phase_flags(entry, round_n)
        items = _focus.extract_test_tampering_declarations(base, round_n, phase_flags)
        if items:
            tampering_md = _focus.render_test_tampering_section(items)
    if round_n == 0:
        text = _focus._round_0_template(change_id, ctx, test_tampering_md=tampering_md)
    else:
        if not implement_commit:
            raise ValueError("round>=1 时必须提供 implement_commit")
        history_md = ""
        if base is not None:
            items = _focus.extract_fixed_history(base, round_n)
            fixed_count = len(items)
            if items:
                history_md = _focus.render_fixed_history_section(items)
                _focus.write_fixed_history_json(base, items)
        text = _focus._round_n_template(
            change_id, round_n, implement_commit, ctx,
            fixed_history_md=history_md, test_tampering_md=tampering_md,
        )
    return text, src, fixed_count


def _execute_review_pass(
    *,
    selected_engine: str,
    review_cfg,
    repo_root: Path,
    schema_path: Path,
    focus_text: str,
    review_out: Path,
    events_out: Path,
    timeout_sec: int,
    engine_bin: str,
    pt: Path,
    attempts: int,
) -> tuple[dict | None, str | None]:
    """执行单个 review pass 的引擎调用（含重试）。返回 ``(review_data, last_error)``。

    ``review_data is None`` 表示重试预算耗尽仍未产出合法 JSON。纯粹的执行 + 解析，
    不做 phase/telemetry 副作用——供 pass1 与 round-0 对抗式 pass2 共用（见 change
    review-r0-adversarial-pass D7 顺序执行）。
    """
    review_data: dict | None = None
    last_error: str | None = None
    for _attempt in range(attempts):
        if review_out.exists():
            review_out.unlink()
        if events_out.exists():
            events_out.unlink()
        if selected_engine == "codex":
            rc = _codex_exec(
                repo_root=repo_root,
                schema_path=schema_path,
                focus_text=focus_text,
                review_out=review_out,
                events_out=events_out,
                timeout_sec=timeout_sec,
                codex_bin=engine_bin,
                portable_timeout=pt,
            )
        else:
            rc = _claude_exec(
                repo_root=repo_root,
                schema_path=schema_path,
                focus_text=focus_text,
                review_out=review_out,
                events_out=events_out,
                timeout_sec=timeout_sec,
                claude_bin=engine_bin,
                portable_timeout=pt,
                model=review_cfg.claude_model,
                extra_args=review_cfg.claude_extra_args,
            )
        if rc == 0 and review_out.is_file():
            raw = review_out.read_text(encoding="utf-8")
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError as e:
                last_error = _classify_bad_review_output(raw, e)
                review_data = None
                continue
            # 合法 JSON 语法不等于合法 review 结构：MUST 按 REVIEW_SCHEMA 校验完整
            # 结构，否则非法 schema（缺 verdict/findings、findings 非数组、finding 字段
            # 缺失等）会被当作成功，绕过 pass2 降级与 telemetry 语义（见 change
            # review-r0-adversarial-pass D6：pass2 只有产出合法 REVIEW_SCHEMA JSON 才算成功）。
            try:
                jsonschema.validate(parsed, _schema.REVIEW_SCHEMA)
            except jsonschema.ValidationError as e:
                last_error = _classify_bad_review_schema(e)
                review_data = None
                continue
            review_data = parsed
            break
        else:
            last_error = (
                f"exit_code={rc}"
                if rc != 0
                else "review_json_missing_after_engine_exit_0"
            )
    return review_data, last_error


def run_review_round(
    p: _paths.Paths,
    seq: int,
    round_n: int,
    *,
    retries: int = 1,
    timeout_sec: int = 900,
    codex_bin: str | None = None,
    portable_timeout: Path | None = None,
    engine_name: str | None = None,
    config_path: Path | None = None,
) -> dict:
    """跑完整一轮 review。失败时返回 {ok:false,...}；调用方判断 exit code。

    engine 选择优先级（单一确定性 resolver，见
    :func:`kapi.verify.resolve_review_engine`）：显式 ``engine_name`` override >
    配置文件 ``[review].engine``（显式配置无条件生效）> 生成源 backend-aware
    默认（codex 生成→claude；其它生成→codex）。
    ``config_path`` 显式指定 TOML 配置；省略走 :func:`config.load_config` 的标准查找链。
    """
    try:
        cfg = load_config(p.repo_root, override_path=config_path)
    except ConfigError as e:
        raise ValueError(str(e)) from e
    review_cfg = cfg.review
    if engine_name and engine_name not in ("codex", "claude"):
        raise ValueError(
            f"未知 review engine：{engine_name!r}（仅支持 codex / claude）"
        )

    state = _state.read_state(p.state_json)
    entry = _get_entry(state, seq)
    phase_name = "implement" if round_n == 0 else f"fix-r{round_n}"
    phase_record = (entry.get("phases") or {}).get(phase_name) or {}
    generator_backend = phase_record.get("generator_backend")
    if generator_backend not in SUPPORTED_CODER_BACKENDS:
        config_phase = "implement" if round_n == 0 else "fix"
        generator_backend = (
            cfg.coder.backend_for_phase(config_phase) or p.runtime_host
        )

    # 单一确定性 resolver（verify.resolve_review_engine）：显式 override >
    # 显式配置 > 生成源 backend-aware 默认。显式值不在 resolver 内校验，
    # 而是交给下方同源守卫拒绝，确保路由错误可观察、绝不静默重路由。
    selected_engine = _verify.resolve_review_engine(
        generator_backend,
        review_cfg.engine,
        engine_override=engine_name,
    ).lower()

    # 不变量 1/4 强制：review 执行前校验路由；violations 非空立即拒绝。
    # 若 CLI 传入 engine_name 覆盖了配置中的 review.engine，需用覆盖后的值做校验，
    # 否则会出现"按旧 engine 通过校验、按新 engine 实际执行"的漏洞。
    # engine=None（未显式配置）时也统一物化为解析后的具体引擎。
    if review_cfg.engine is None or selected_engine != review_cfg.engine.lower():
        effective_review_cfg = dataclasses.replace(review_cfg, engine=selected_engine)
        effective_cfg = dataclasses.replace(cfg, review=effective_review_cfg)
    else:
        effective_cfg = cfg
    violations = _verify.check_routing(
        effective_cfg, coder_backend_override=generator_backend
    )
    if violations:
        _io.emit({"ok": False, "error": "routing-violation", "violations": violations})
        raise SystemExit(1)

    change_id = entry["change_id"]
    base = Path(entry.get("base") or _paths.base_for(p, seq, change_id))
    base.mkdir(parents=True, exist_ok=True)

    impl_phase = (entry.get("phases") or {}).get("implement") or {}
    implement_commit = impl_phase.get("commit")

    # 1. focus（round>=1 时自动注入 Already-Fixed History；候选申报读取失败 fail-closed）
    try:
        focus_text, ctx_src, fixed_history_count = _render_focus(
            p, change_id, round_n, implement_commit, base=base, entry=entry
        )
    except _focus.TestTamperingHistoryError as e:
        _io.emit(
            {
                "ok": False,
                "seq": seq,
                "round": round_n,
                "error": "test-tampering-history-missing",
                "detail": str(e),
            }
        )
        raise SystemExit(1) from e
    (base / f"round-{round_n}.focus.md").write_text(focus_text, encoding="utf-8")

    # 2. phase enter
    phase = f"review-r{round_n}"
    _do_phase_enter(p, seq, phase)

    # 3. engine exec（含重试）
    pt = _portable_timeout_bin(portable_timeout)
    if selected_engine == "codex":
        engine_bin = _find_codex_bin(codex_bin or review_cfg.codex_bin)
    else:
        engine_bin = _find_claude_bin(review_cfg.claude_bin)
    # 最终归一化产物路径恒为 round-{n}.review.json（下游硬编码，见 D3）。
    review_path = base / f"round-{round_n}.review.json"
    events_path = base / f"round-{round_n}.events.jsonl"

    # round-0 双通道判定：round_n==0 且配置开启时，pass1 原始产物落 pass1.json，
    # 合并结果写 round-0.review.json；否则 pass1 直接写最终路径（单通道，行为不变）。
    is_adversarial_round0 = round_n == 0 and review_cfg.adversarial_round0 is True
    pass1_review_path = (
        base / "round-0.review.pass1.json" if is_adversarial_round0 else review_path
    )

    attempts = retries + 1
    # telemetry 对抗字段：默认 False/None（覆盖情形 2/3/4/5，见 D6）。
    adversarial_pass_ran = False
    adversarial_blocking_count: int | None = None

    review_data, last_error = _execute_review_pass(
        selected_engine=selected_engine,
        review_cfg=review_cfg,
        repo_root=p.repo_root,
        schema_path=p.schema_path,
        focus_text=focus_text,
        review_out=pass1_review_path,
        events_out=events_path,
        timeout_sec=timeout_sec,
        engine_bin=engine_bin,
        pt=pt,
        attempts=attempts,
    )

    if review_data is None:
        error_code = f"{selected_engine}-exec-failed"
        exit_info = _do_phase_exit(
            p,
            seq,
            phase,
            status="failed",
            extra={"reason": error_code, "error": last_error, "engine": selected_engine},
        )
        _telemetry.emit_review_round(
            proj_key=p.proj_key,
            canonical_proj_key=p.canonical_proj_key,
            run_ts=p.run_ts,
            change_seq=seq,
            change_id=change_id,
            round_n=round_n,
            base=base,
            ok=False,
            engine=selected_engine,
            verdict=None,
            blocking_count=None,
            blocking_categories=None,
            spec_attribution_counts=None,
            duration_ms=exit_info.get("duration_ms"),
            retry_count=max(0, attempts - 1),
            outcome_reason=error_code,
            state_json=p.state_json,
            run_events=p.run_events,
            adversarial_pass_ran=False,
            adversarial_blocking_count=None,
        )
        return {
            "ok": False,
            "seq": seq,
            "round": round_n,
            "error": error_code,
            "engine": selected_engine,
            "detail": last_error,
            "attempts": attempts,
            "events_path": str(events_path),
        }

    # 3b. round-0 对抗式 pass2（仅在 pass1 成功后顺序执行；见 D6/D7）
    if is_adversarial_round0:
        adv_focus_text = _focus._adversarial_round_0_template(change_id)
        (base / "round-0.adversarial.focus.md").write_text(
            adv_focus_text, encoding="utf-8"
        )
        adv_review_path = base / "round-0.review.pass2.adversarial.json"
        adv_events_path = base / "round-0.adversarial.events.jsonl"
        pass2_data, _pass2_err = _execute_review_pass(
            selected_engine=selected_engine,
            review_cfg=review_cfg,
            repo_root=p.repo_root,
            schema_path=p.schema_path,
            focus_text=adv_focus_text,
            review_out=adv_review_path,
            events_out=adv_events_path,
            timeout_sec=timeout_sec,
            engine_bin=engine_bin,
            pt=pt,
            attempts=attempts,
        )
        if pass2_data is not None:
            # 情形 1：双 pass 成功 → 合并，adversarial_pass_ran=True，count 取 side-channel
            merged, stats = _review.merge_review_passes(review_data, pass2_data)
            adversarial_pass_ran = True
            adversarial_blocking_count = stats["adversarial_blocking_count"]
        else:
            # 情形 2：pass2 失败降级 → 以空 findings 替身参与合并，等价 pass1-only；
            # adversarial_pass_ran 保持 False、count 保持 None（D6）
            merged, _stats = _review.merge_review_passes(review_data, {"findings": []})
        review_path.write_text(
            json.dumps(merged, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        review_data = merged

    # 4. parse
    try:
        metrics = _review.parse_review(review_data)
    except ValueError as e:
        exit_info = _do_phase_exit(
            p,
            seq,
            phase,
            status="failed",
            extra={"reason": "invalid_review_schema", "error": str(e)},
        )
        _telemetry.emit_review_round(
            proj_key=p.proj_key,
            canonical_proj_key=p.canonical_proj_key,
            run_ts=p.run_ts,
            change_seq=seq,
            change_id=change_id,
            round_n=round_n,
            base=base,
            ok=False,
            engine=selected_engine,
            verdict=None,
            blocking_count=None,
            blocking_categories=None,
            spec_attribution_counts=None,
            duration_ms=exit_info.get("duration_ms"),
            retry_count=max(0, attempts - 1),
            outcome_reason="invalid_review_schema",
            state_json=p.state_json,
            run_events=p.run_events,
            adversarial_pass_ran=adversarial_pass_ran,
            adversarial_blocking_count=adversarial_blocking_count,
        )
        return {
            "ok": False,
            "seq": seq,
            "round": round_n,
            "error": "invalid_review_schema",
            "detail": str(e),
        }

    # 5. phase exit + trend（原子）
    stale = _do_review_phase_exit_and_trend(p, seq, phase, metrics)
    # 计算 review-rN 的 duration_ms（从 state 重新读最简单）
    _review_round_duration_ms = (
        _state.read_state(p.state_json).get("progress", [{}])[seq - 1]
        .get("phases", {})
        .get(phase, {})
        .get("duration_ms")
    )
    _telemetry.emit_review_round(
        proj_key=p.proj_key,
        canonical_proj_key=p.canonical_proj_key,
        run_ts=p.run_ts,
        change_seq=seq,
        change_id=change_id,
        round_n=round_n,
        base=base,
        ok=True,
        engine=selected_engine,
        verdict=metrics.get("verdict"),
        blocking_count=metrics.get("blocking"),
        blocking_categories=metrics.get("categories"),
        spec_attribution_counts=metrics.get("spec_attribution_counts"),
        duration_ms=_review_round_duration_ms,
        retry_count=max(0, attempts - 1),
        outcome_reason=None,
        state_json=p.state_json,
        run_events=p.run_events,
        adversarial_pass_ran=adversarial_pass_ran,
        adversarial_blocking_count=adversarial_blocking_count,
    )

    # 6. fixer findings 自动渲染（下一轮 fix 用），仅在 blocking>0 时
    findings_path: str | None = None
    if metrics["blocking"] > 0:
        out = base / f"round-{round_n + 1}.fix.findings.md"
        out.write_text(_fixer.render_findings(metrics["blocking_findings"]), encoding="utf-8")
        findings_path = str(out)

    return {
        "ok": True,
        "seq": seq,
        "round": round_n,
        "change_id": change_id,
        "engine": selected_engine,
        "verdict": metrics["verdict"],
        "blocking": metrics["blocking"],
        "advisory": metrics["advisory"],
        "categories": metrics["categories"],
        "stale": stale["stale"],
        "rounds_since_strict_decrease": stale["rounds_since_strict_decrease"],
        "blocking_trend": stale["blocking_trend"],
        "review_json": str(review_path),
        "events_path": str(events_path),
        "focus_path": str(base / f"round-{round_n}.focus.md"),
        "findings_path": findings_path,
        "project_context_source": ctx_src,
        "fixed_history_items": fixed_history_count,
    }


# ============================================================
# archive run（高层入口）
# ============================================================


class _GitHeadError(Exception):
    """git rev-parse HEAD 失败时抛出，携带 stderr 摘要。"""

    def __init__(self, stderr_summary: str) -> None:
        self.stderr_summary = stderr_summary
        super().__init__(stderr_summary)


def _git_head(repo_root: Path) -> str:
    try:
        out = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=repo_root,
            check=True,
            capture_output=True,
            text=True,
        )
    except (subprocess.CalledProcessError, FileNotFoundError) as exc:
        stderr = getattr(exc, "stderr", "") or ""
        raise _GitHeadError(stderr.strip()[:500]) from exc
    return out.stdout.strip()


def _try_git_head(repo_root: Path) -> str | None:
    """``git rev-parse HEAD``，失败（非 git 环境等）返回 None 而不抛异常。

    供 change coder-test-tampering-gate 的 ``phase_enter_head`` 基线捕获使用：
    捕获失败即「基线缺失（baseline-absent）」，检出侧降级为不可验证、正常放行，
    不得阻断 phase enter 本身。
    """
    try:
        return _git_head(repo_root)
    except _GitHeadError:
        return None


def _archive_effect_happened(repo_root: Path, change_id: str) -> bool:
    r"""独立核验 `openspec archive` 是否真的产生了归档副作用。

    不采信子进程 returncode，转而核对文件系统真实状态（对齐
    `git_chain.check_chain` 确立的"不信子进程返回码"先例）。判定口径为双重
    确定性检查，两条同时满足才算归档已发生：

    (a) `openspec/changes/<change_id>/` 目录已不再存在（change 被移出原位）；
    (b) `openspec/changes/archive/` 下存在一个命名为
        `<date-prefix>-<change_id>` 的目录，其中 `<date-prefix>` **仅由数字与
        连字符构成**（OpenSpec archive 契约：日期前缀 + `-` + change_id 整体）。

    匹配规则用正则 `[0-9][0-9-]*-<re.escape(change_id)>` 做 `fullmatch`，即
    「前缀仅限数字/连字符 + 边界连字符 + change_id 整体」。这一规则同时满足两个
    约束，二者曾在早期评审里被认为冲突，实则可兼得：

    - **容忍非标准日期前缀**（tasks.md 2.5 要求）：不假设固定 `YYYY-MM-DD-` 10
      字符长度，`2026-1-1-<change_id>`（非零填充）这类只含数字/连字符的前缀仍
      正确匹配。
    - **消除 suffix 碰撞**（round-0 F1 推翻裸 `endswith`）：裸
      `endswith(f"-{change_id}")` 对连字符 change_id 不是身份安全的——
      `change_id="foo"` 会被历史归档 `2026-07-10-add-foo` 误命中（它以 `-foo`
      结尾）。而本规则要求 change_id 之前的前缀**只含数字和连字符**，
      `2026-07-10-add-foo` 的前缀 `2026-07-10-add` 含字母 `add`，fullmatch 失败，
      故 `change_id="foo"` 不会被误命中。

    关键洞察：**碰撞的假前缀必含字母，而日期前缀（标准或非标准）只含数字和连字符**，
    因此「前缀仅限数字/连字符」这一条同时排除了字母碰撞、又放行了任意合法日期。
    历史决定（design.md D2 / tasks.md 2.5 曾写 `endswith`）已因 round-0 F1 的
    suffix 碰撞被推翻，改用本等价规则。`archive/` 目录本身不存在（全新仓库从未
    归档过）时返回 False，不抛异常。
    """
    change_dir = repo_root / "openspec" / "changes" / change_id
    if change_dir.exists():
        return False
    archive_dir = repo_root / "openspec" / "changes" / "archive"
    if not archive_dir.is_dir():
        return False
    pattern = re.compile(r"[0-9][0-9-]*-" + re.escape(change_id))
    for child in archive_dir.iterdir():
        if not child.is_dir():
            continue
        if pattern.fullmatch(child.name):
            return True
    return False


def run_archive(
    p: _paths.Paths,
    seq: int,
    *,
    openspec_bin: str | None = None,
) -> dict:
    """archive 一站式：precheck → openspec validate --strict → openspec archive --yes → git commit → 状态装订。"""
    from . import git_chain as _git_chain

    state = _state.read_state(p.state_json)
    entry = _get_entry(state, seq)
    change_id = entry["change_id"]
    base = Path(entry.get("base") or _paths.base_for(p, seq, change_id))

    # 0. phase enter
    _do_phase_enter(p, seq, "archive")

    # 1. precheck（commit chain）
    try:
        chain = _git_chain.check_chain(p.repo_root, entry)
    except RuntimeError as exc:
        # git 二进制缺失时 check_chain 内部抛 RuntimeError("未找到 git 命令")
        _do_phase_exit(
            p,
            seq,
            "archive",
            status="failed",
            extra={"reason": "git-missing", "detail": str(exc)},
            progress_updates={"status": "failed", "reason": "git-missing"},
        )
        return {
            "ok": False,
            "seq": seq,
            "change_id": change_id,
            "error": "git-missing",
            "detail": str(exc),
        }
    if not chain.get("ok"):
        _do_phase_exit(
            p,
            seq,
            "archive",
            status="failed",
            extra={"reason": "commit-chain-broken", "missing": chain.get("missing", [])},
            progress_updates={"status": "failed", "reason": "commit-chain-broken"},
        )
        return {
            "ok": False,
            "seq": seq,
            "change_id": change_id,
            "error": "commit-chain-broken",
            "missing": chain.get("missing", []),
        }

    try:
        osp = _find_openspec_bin(openspec_bin)
    except FileNotFoundError as exc:
        _do_phase_exit(
            p,
            seq,
            "archive",
            status="failed",
            extra={"reason": "openspec-missing", "detail": str(exc)},
            progress_updates={"status": "failed", "reason": "openspec-missing"},
        )
        return {
            "ok": False,
            "seq": seq,
            "change_id": change_id,
            "error": "openspec-missing",
            "detail": str(exc),
        }

    # 2. openspec validate --strict
    try:
        val = subprocess.run(
            [osp, "validate", change_id, "--strict"],
            cwd=p.repo_root,
            capture_output=True,
            text=True,
        )
    except (FileNotFoundError, OSError) as exc:
        _do_phase_exit(
            p,
            seq,
            "archive",
            status="failed",
            extra={"reason": "openspec-subprocess-failed", "detail": str(exc)},
            progress_updates={"status": "failed", "reason": "openspec-subprocess-failed"},
        )
        return {
            "ok": False,
            "seq": seq,
            "change_id": change_id,
            "error": "openspec-subprocess-failed",
            "detail": str(exc),
        }
    if val.returncode != 0:
        _do_phase_exit(
            p,
            seq,
            "archive",
            status="failed",
            extra={"reason": "openspec-validate-failed", "stderr": val.stderr.strip()[:2000]},
            progress_updates={"status": "failed", "reason": "openspec-validate"},
        )
        return {
            "ok": False,
            "seq": seq,
            "change_id": change_id,
            "error": "openspec-validate-failed",
            "stderr_tail": val.stderr.strip()[-1000:],
        }

    # 3. openspec archive --yes
    try:
        arc = subprocess.run(
            [osp, "archive", change_id, "--yes"],
            cwd=p.repo_root,
            capture_output=True,
            text=True,
        )
    except (FileNotFoundError, OSError) as exc:
        _do_phase_exit(
            p,
            seq,
            "archive",
            status="failed",
            extra={"reason": "openspec-subprocess-failed", "detail": str(exc)},
            progress_updates={"status": "failed", "reason": "openspec-subprocess-failed"},
        )
        return {
            "ok": False,
            "seq": seq,
            "change_id": change_id,
            "error": "openspec-subprocess-failed",
            "detail": str(exc),
        }
    if arc.returncode != 0:
        _do_phase_exit(
            p,
            seq,
            "archive",
            status="failed",
            extra={"reason": "openspec-archive-failed", "stderr": arc.stderr.strip()[:2000]},
            progress_updates={"status": "failed", "reason": "openspec-archive"},
        )
        return {
            "ok": False,
            "seq": seq,
            "change_id": change_id,
            "error": "openspec-archive-failed",
            "stderr_tail": arc.stderr.strip()[-1000:],
        }

    # 3b. 核验归档副作用（仅 returncode == 0 时触发；与上面的
    # openspec-archive-failed 分支短路互斥）。`openspec archive` 可能在 abort
    # 场景下把 "Aborted. No files were changed." 打到 stdout 却仍 exit 0——
    # 若归档目录实际未搬迁，视为静默 abort，短路返回，不继续 git 操作。
    if not _archive_effect_happened(p.repo_root, change_id):
        _do_phase_exit(
            p,
            seq,
            "archive",
            status="failed",
            extra={"reason": "openspec-archive-aborted", "stdout": arc.stdout.strip()[:2000]},
            progress_updates={"status": "failed", "reason": "openspec-archive-aborted"},
        )
        return {
            "ok": False,
            "seq": seq,
            "change_id": change_id,
            "error": "openspec-archive-aborted",
            "stdout_tail": arc.stdout.strip()[-1000:],
        }

    # 4. git add + commit
    try:
        subprocess.run(
            ["git", "add", "openspec/"],
            cwd=p.repo_root,
            check=True,
            capture_output=True,
            text=True,
        )
    except (subprocess.CalledProcessError, FileNotFoundError) as exc:
        stderr = getattr(exc, "stderr", "") or ""
        _do_phase_exit(
            p,
            seq,
            "archive",
            status="failed",
            extra={"reason": "git-add-failed", "stderr": stderr.strip()[:2000]},
            progress_updates={"status": "failed", "reason": "git-add-failed"},
        )
        return {
            "ok": False,
            "seq": seq,
            "change_id": change_id,
            "error": "git-add-failed",
            "stderr_tail": stderr.strip()[-1000:],
        }
    try:
        commit = subprocess.run(
            ["git", "commit", "-m", f"chore: archive {change_id}"],
            cwd=p.repo_root,
            capture_output=True,
            text=True,
        )
    except FileNotFoundError as exc:
        # git 二进制完全缺失时 subprocess.run 自身抛 FileNotFoundError
        _do_phase_exit(
            p,
            seq,
            "archive",
            status="failed",
            extra={"reason": "git-missing", "detail": str(exc)},
            progress_updates={"status": "failed", "reason": "git-missing"},
        )
        return {
            "ok": False,
            "seq": seq,
            "change_id": change_id,
            "error": "git-missing",
            "detail": str(exc),
        }
    if commit.returncode != 0:
        _do_phase_exit(
            p,
            seq,
            "archive",
            status="failed",
            extra={"reason": "git-commit-failed", "stderr": commit.stderr.strip()[:2000]},
            progress_updates={"status": "failed", "reason": "git-commit"},
        )
        return {
            "ok": False,
            "seq": seq,
            "change_id": change_id,
            "error": "git-commit-failed",
            "stderr_tail": commit.stderr.strip()[-1000:],
        }
    try:
        archive_commit = _git_head(p.repo_root)
    except _GitHeadError as exc:
        _do_phase_exit(
            p,
            seq,
            "archive",
            status="failed",
            extra={"reason": "git-head-failed", "stderr": exc.stderr_summary},
            progress_updates={"status": "failed", "reason": "git-head-failed"},
        )
        return {
            "ok": False,
            "seq": seq,
            "change_id": change_id,
            "error": "git-head-failed",
            "stderr_tail": exc.stderr_summary,
        }

    # 5. 计算 total_rounds = 最大 review-rN 索引
    phases = entry.get("phases") or {}
    import re
    total_rounds = max(
        (int(m.group(1)) for k in phases.keys() if (m := re.match(r"^review-r(\d+)$", k))),
        default=0,
    )

    exit_info = _do_phase_exit(
        p,
        seq,
        "archive",
        status="done",
        extra={
            "archive_commit": archive_commit,
            "final_status": f"passed (round {total_rounds})",
        },
        progress_updates={
            "status": "archived",
            "archive_commit": archive_commit,
            "total_rounds": total_rounds,
        },
    )

    _telemetry.emit_archive_done(
        proj_key=p.proj_key,
        canonical_proj_key=p.canonical_proj_key,
        run_ts=p.run_ts,
        change_seq=seq,
        change_id=change_id,
        archive_commit=archive_commit,
        total_rounds=total_rounds,
        duration_ms=exit_info.get("duration_ms"),
        state_json=p.state_json,
        run_events=p.run_events,
        base=base,
    )

    return {
        "ok": True,
        "seq": seq,
        "change_id": change_id,
        "archive_commit": archive_commit,
        "total_rounds": total_rounds,
        "final_status": f"passed (round {total_rounds})",
    }


# ============================================================
# implement / fix record（高层入口）
# ============================================================


# RESULT 行必需键 —— 单一事实源（结构不变量 R2）。
#
# 背景缺陷（R2 round 1）：历史上 `_parse_result_line(text, keys)` 接收 `keys`
# 参数却从不校验，直接把解析出的字典原样返回；缺键的 RESULT 行会被静默当作
# 合法输入处理（往往在下游 `.get(key, 默认值)` 处产生误导性默认值，而不是快速
# 失败并指明缺了什么）。
#
# 背景缺陷（R2 round 2 复查）：round 1 修复只在 `record_implement` /
# `record_fix` 里加了调用点层面的 `_missing_required_keys()` 检查，但
# `_parse_result_line` 本身仍然接收（且忽略）一个 `keys` 参数——参数名具有
# 误导性，且解析器层面并未真正强制这条不变量，只是恰好两个调用方都记得手动
# 校验。现改为：`_parse_result_line` 不再接收/暗示做校验的 `keys` 参数，改由
# `_parse_and_validate_result_line(text, phase)` 统一做「解析 + 校验」，
# `record_implement` / `record_fix` 必须调用这一个函数，不得绕开。
#
# "failure" 条目：commit=- 且 tests=fail 时的失败态 schema（implement / fix 共用，
# 详见 plugins/kapi/hooks/verify-subagent-result.sh 的 SCHEMA_VARIANT=failure
# 分支）。只登记 implement 失败与 fix 失败两种失败态 RESULT 行共同必需的字段
# （commit/tests/summary/notes）；tasks/fixed 等 phase 专属字段不强制，因为失败态下
# coder 未必已算出该值。`_parse_and_validate_result_line` 在检测到 commit=-/tests=fail
# 时自动切到本条目校验，而非继续套用各自 phase 的成功态必需键集合。
RESULT_REQUIRED_KEYS: dict[str, frozenset[str]] = {
    "implement": frozenset({"commit", "tasks", "tests", "summary"}),
    "fix": frozenset({
        "commit", "fixed", "tests", "summary",
        "categories_scanned", "regressions_added",
    }),
    "failure": frozenset({"commit", "tests", "summary", "notes"}),
    # spec writer 的产物是 openspec/changes/<id>/ 下的 artifact 文件，不是代码
    # commit（沿用 implement 的 commit/tests 键会逼它做无意义的动作，见 change
    # kapi-spec-writer design.md D5）。spec_write/spec_fix 的 RESULT 不含
    # commit/tests，故不会被 `_is_failure_schema` 误判为失败态覆盖。
    "spec_write": frozenset({"change", "artifacts", "validate", "summary"}),
    "spec_fix": frozenset({"change", "fixed", "validate", "summary"}),
    # spec_interrogate 的产物是 pattern-interrogation.md（模式盘问），不是 openspec
    # validate 认识的 artifact 类型，故 RESULT 不含 validate 键（见 change
    # spec-writer-pattern-interrogation proposal「新增 phase spec_interrogate 的
    # RESULT 必需键集合」）。
    "spec_interrogate": frozenset({"change", "artifacts", "summary"}),
}


def _is_failure_schema(parsed: dict) -> bool:
    """判断一条已解析的 RESULT 行是否走失败态 schema（commit=- 且 tests=fail）。"""
    return parsed.get("commit") == "-" and parsed.get("tests") == "fail"


def _missing_required_keys(parsed: dict, phase: str) -> list[str]:
    """返回 parsed 中缺失的 RESULT_REQUIRED_KEYS[phase] 键（升序，输出确定性）。"""
    required = RESULT_REQUIRED_KEYS.get(phase, frozenset())
    return sorted(k for k in required if k not in parsed)


def _parse_result_line(text: str) -> dict | None:
    """从 sub-agent message 末尾抽 RESULT 行，纯 tokenize，不做 key 校验。

    格式：``RESULT: key1=value1 key2=value2 ...``。

    本函数只负责把 RESULT 行切成 dict；required-key 校验由
    `_parse_and_validate_result_line()` 统一完成（R2 结构不变量：解析器
    不得对缺键静默放行，见 RESULT_REQUIRED_KEYS 注释）。
    """
    if "RESULT:" not in text:
        return None
    # 从末尾倒推找 RESULT 行
    for line in reversed(text.splitlines()):
        line = line.strip()
        if not line.startswith("RESULT:"):
            continue
        rest = line[len("RESULT:") :].strip()
        # 切 token：key=value，value 可能含空格直到下一个 key=
        out: dict[str, str] = {}
        # 简化解析：按 key= 切分
        import re
        tokens = re.split(r"\s+(?=[a-zA-Z_]+=)", rest)
        for tok in tokens:
            if "=" not in tok:
                continue
            k, _, v = tok.partition("=")
            out[k.strip()] = v.strip()
        return out
    return None


def _parse_and_validate_result_line(
    text: str, phase: str
) -> tuple[dict | None, list[str]]:
    """解析 RESULT 行并按 `RESULT_REQUIRED_KEYS` 强制校验必需键。

    这是 R2 结构不变量的**解析器级**落点：`_parse_result_line` 本身只做
    tokenize，绝不允许调用方绕过 required-key 校验直接拿到"看似合法但缺键"
    的 dict —— 所有调用方（`record_implement` / `record_fix`）必须走本函数。

    Returns:
        (parsed, missing_keys)
        - parsed is None：整行 RESULT 缺失（连 tokenize 都没匹配到）。
        - parsed is not None 且 missing_keys 非空：已解析但缺
          RESULT_REQUIRED_KEYS[phase]（或失败态覆盖为 RESULT_REQUIRED_KEYS["failure"]）
          中的键，调用方 MUST 视为解析失败，不得使用 parsed 中的字段兜底。
        - parsed is not None 且 missing_keys 为空：合法，可安全使用。
    """
    parsed = _parse_result_line(text)
    if parsed is None:
        return None, []
    check_phase = "failure" if _is_failure_schema(parsed) else phase
    missing = _missing_required_keys(parsed, check_phase)
    return parsed, missing


# ============================================================
# 测试篡改确定性检出硬门（change coder-test-tampering-gate）
# ============================================================

_FIX_PHASE_RE = re.compile(r"^fix-r(\d+)$")


def _test_tampering_baseline_ref(entry: dict, phase: str) -> tuple[str | None, bool]:
    """本轮 phase 区间起点：``implement`` 用 ``phase_enter_head``；``fix-rN`` 用上一
    phase 已落盘的 commit（``implement_commit`` 或 ``fix-r(N-1)`` 的 ``commit``）。

    返回 ``(baseline_ref, baseline_absent_degrade_allowed)``（F2，round-4 fix，
    security）：

    - ``baseline_ref`` 非空：区间起点存在，正常检出。
    - ``baseline_ref`` 为 ``None`` 且 ``baseline_absent_degrade_allowed=True``：
      design.md「commit 区间不可读取时的门禁行为」一节明确的**唯一**允许降级放行
      的「基线缺失（baseline-absent）」情形——``implement`` phase 的
      ``phase_enter_head`` 因捕获失败（如非 git 环境）而为空。此时压根没有区间
      起点，判定无从谈起，调用方 MUST 直接放行，不得调用
      :func:`test_tampering.detect_candidates`。
    - ``baseline_ref`` 为 ``None`` 且 ``baseline_absent_degrade_allowed=False``：
      ``fix-rN`` 缺少上一 phase 已成功装订的 commit（``implement_commit`` 或
      ``fix-r(N-1).commit``）——这不是"起点根本不存在"，而是"起点本应由上一
      phase 成功装订时写入却读不到"（该字段只在对应轮次 ``status="done"`` 时
      才写入，正常流程下 fix-rN 能被进入必然意味着上一 phase 已成功装订）。
      design.md 明确"这是本 change 唯一允许降级后放行的失败路径"，特指
      ``implement`` 一侧；此情形因此归类为「判定失败（analysis-failed）」，
      调用方 MUST fail-closed 拒绝装订，MUST NOT 当作候选为空处理——否则
      前序状态缺失或不完整时，fix 中的删测无需扫描或 ACK 即可装订，硬门被
      静默绕过。
    """
    if phase == "implement":
        ref = ((entry.get("phases") or {}).get("implement") or {}).get("phase_enter_head")
        return ref, True
    m = _FIX_PHASE_RE.match(phase)
    if not m:
        return None, False
    n = int(m.group(1))
    if n <= 1:
        return entry.get("implement_commit"), False
    prev = (entry.get("phases") or {}).get(f"fix-r{n - 1}") or {}
    return prev.get("commit"), False


def _test_tampering_ack_path(base: Path, phase: str) -> Path:
    if phase == "implement":
        return base / "test-tampering-ack.json"
    m = _FIX_PHASE_RE.match(phase)
    return base / f"round-{m.group(1)}.test-tampering-ack.json"


def _test_tampering_candidates_path(base: Path, phase: str) -> Path:
    if phase == "implement":
        return base / "test-tampering-candidates.json"
    m = _FIX_PHASE_RE.match(phase)
    return base / f"round-{m.group(1)}.test-tampering-candidates.json"


def _test_tampering_gate_and_finalize(
    p: _paths.Paths,
    seq: int,
    phase: str,
    base: Path,
    baseline_ref: str | None,
    commit: str,
    parsed: dict,
    *,
    baseline_absent_degrade_allowed: bool = False,
    done_extra: dict,
    done_progress_updates: dict,
    failure_progress_updates: dict,
    success_result: dict,
    extra_error_fields: dict | None = None,
) -> dict:
    """测试篡改硬门的唯一收尾点：检出 → 申报核验 →（通过则）候选持久化 + 最终装订。

    调用方（``record_implement``/``record_fix``）在完成 commit 存在性/祖先链/
    复跑校验之后，MUST 改由本函数完成最终 ``_do_phase_exit``，MUST NOT 自行
    再调用一次（本函数内部按候选是否存在，唯一决定最终 ``status`` 落在
    ``done``/``failed``/``failed-dirty`` 三者之一，见 spec.md「候选集合非空但未
    完整申报时拒绝装订」与「通过硬门的候选与申报内容 MUST 进入 review 输入供其
    审查」两条 Requirement）。

    Args:
        baseline_ref: 区间起点；``None``/空字符串 且 ``baseline_absent_degrade_allowed``
            为真时 = 基线缺失（baseline-absent），检出整体降级为不可验证，按候选
            为空处理，正常放行（并在装订记录里留下可观察痕迹，见下）。
        baseline_absent_degrade_allowed（F2，round-4 fix，security）：仅当调用方
            （``_test_tampering_baseline_ref``）判定本次 ``baseline_ref`` 为空
            属于 design.md 认定的**唯一**允许降级放行情形（``implement`` phase
            的 ``phase_enter_head`` 捕获失败）时才为真。为假时若 ``baseline_ref``
            仍为空——即 ``fix-rN`` 缺少上一 phase 已成功装订的 commit——属于
            「判定失败（analysis-failed）」，MUST fail-closed 拒绝装订，MUST NOT
            当作候选为空处理（否则前序状态缺失或不完整时，fix 中的删测无需扫描
            或 ACK 即可装订，硬门被静默绕过）。
        parsed: 已解析的 RESULT 行 dict（读取 ``test_tampering_ack`` 字段）。
        done_extra / done_progress_updates: 候选为空或候选被完整申报覆盖时，
            最终 ``status="done"`` 装订所用的 extra/progress_updates（与调用方
            此前直接调用 ``_do_phase_exit(status="done", ...)`` 时完全相同）。
        failure_progress_updates: 本硬门任何拒绝分支所用的 progress_updates
            （implement 用 ``{"status": "failed", ...}``；fix 用
            ``{"status": "needs-user-decision", ...}``，与调用方既有失败路径一致）。
        success_result: 候选为空或完整覆盖时应返回给最终调用方的成功 dict
            （即调用方此前 ``return {"ok": True, ...}`` 的那个 dict，原样透传）。
    """
    extras = extra_error_fields or {}
    baseline_absent = False
    if baseline_ref:
        try:
            candidates = _test_tampering.detect_candidates(p.repo_root, baseline_ref, commit)
        except _test_tampering.RangeUnreadableError as exc:
            _do_phase_exit(
                p, seq, phase,
                status="failed",
                extra={"reason": "test-tampering-range-unreadable", "detail": str(exc)},
                progress_updates=failure_progress_updates,
            )
            return {
                "ok": False,
                "seq": seq,
                "error": "test-tampering-range-unreadable",
                "detail": str(exc),
                **extras,
            }
        try:
            check_weakening = _check_tampering.detect_weakening(p.repo_root, baseline_ref, commit)
        except _check_tampering.CheckTamperingError as exc:
            _do_phase_exit(
                p, seq, phase,
                status="failed",
                extra={"reason": "check-tampering-range-unreadable", "detail": str(exc)},
                progress_updates=failure_progress_updates,
            )
            return {
                "ok": False,
                "seq": seq,
                "error": "check-tampering-range-unreadable",
                "detail": str(exc),
                **extras,
            }
        if check_weakening:
            retire_ack_val = parsed.get("check_retire_ack")
            retire_acks: list[dict] = []
            if isinstance(retire_ack_val, str) and retire_ack_val.strip():
                try:
                    retire_acks = _check_tampering.load_retire_ack(Path(retire_ack_val))
                except (_check_tampering.CheckTamperingError, OSError, json.JSONDecodeError):
                    retire_acks = []
            uncovered_checks = _check_tampering.uncovered_weakening(check_weakening, retire_acks)
            if uncovered_checks:
                _do_phase_exit(
                    p, seq, phase,
                    status="failed",
                    extra={"reason": "check-tampering-detected", "findings": uncovered_checks},
                    progress_updates=failure_progress_updates,
                )
                return {
                    "ok": False,
                    "seq": seq,
                    "error": "check-tampering-detected",
                    "findings": uncovered_checks,
                    **extras,
                }
    elif baseline_absent_degrade_allowed:
        # 基线缺失（baseline-absent）：design.md 认定的唯一允许降级放行情形
        # （implement phase_enter_head 捕获失败）。留下可观察记录
        # （test_tampering_baseline_absent=True），MUST NOT 无声无息——与既有
        # `_diff_touches_tests`/`unverifiable` 降级放行先例一致，降级不等于
        # 静默。
        candidates = []
        baseline_absent = True
    else:
        # 判定失败（analysis-failed）：fix-rN 缺少上一 phase 已成功装订的 commit
        # ——起点本应存在却读不到，不是「起点根本不存在」。MUST fail-closed，
        # MUST NOT 当作候选为空处理。
        _do_phase_exit(
            p, seq, phase,
            status="failed",
            extra={"reason": "test-tampering-baseline-missing"},
            progress_updates=failure_progress_updates,
        )
        return {
            "ok": False,
            "seq": seq,
            "error": "test-tampering-baseline-missing",
            **extras,
        }

    if not candidates:
        exit_extra = dict(done_extra)
        if baseline_absent:
            exit_extra["test_tampering_baseline_absent"] = True
        _do_phase_exit(
            p, seq, phase, status="done", extra=exit_extra, progress_updates=done_progress_updates,
        )
        return success_result

    ack_value = parsed.get("test_tampering_ack")
    expected_ack_path = _test_tampering_ack_path(base, phase)
    declarations = None
    if ack_value == str(expected_ack_path):
        declarations = _test_tampering.load_ack_declarations(expected_ack_path)

    uncovered = _test_tampering.uncovered_candidates(candidates, declarations)
    if uncovered:
        _do_phase_exit(
            p, seq, phase,
            status="failed",
            extra={"reason": "test-tampering-undeclared", "candidates": uncovered},
            progress_updates=failure_progress_updates,
        )
        return {
            "ok": False,
            "seq": seq,
            "error": "test-tampering-undeclared",
            "candidates": uncovered,
            **extras,
        }

    # 全部覆盖：持久化候选申报（两次独立 I/O：文件写入 → 最终装订状态写入），
    # 第二步失败尝试补偿（删除已写文件）；补偿也失败则判定 failed-dirty，
    # 明确允许遗留部分持久化产物（design「候选申报接入 review 输入」）。
    merged = _test_tampering.merge_candidates_and_declarations(candidates, declarations)
    candidates_path = _test_tampering_candidates_path(base, phase)
    try:
        _focus.write_test_tampering_candidates_json(candidates_path, merged)
    except (OSError, UnicodeEncodeError) as exc:
        # F1（round-4 fix，error-handling，belt-and-suspenders）：不可编码内容
        # （如孤立代理项码位）理论上已在声明校验阶段
        # （test_tampering.py::_verified_declaration_map）被拒绝、且
        # write_test_tampering_candidates_json 本身已改用 ensure_ascii=True
        # 使写盘对任意字符串恒定可编码；这里仍显式捕获 UnicodeEncodeError 作为
        # 最后一道防线，映射到既有的 test-tampering-persist-failed 结构化失败
        # 路径，MUST NOT 让编码异常以未捕获 traceback 逃逸。
        _do_phase_exit(
            p, seq, phase,
            status="failed",
            extra={"reason": "test-tampering-persist-failed", "detail": str(exc)},
            progress_updates=failure_progress_updates,
        )
        return {
            "ok": False,
            "seq": seq,
            "error": "test-tampering-persist-failed",
            "detail": str(exc),
            **extras,
        }

    full_extra = dict(done_extra)
    full_extra["test_tampering_candidates_written"] = True
    full_extra["test_tampering_candidates_count"] = len(merged)
    try:
        _do_phase_exit(
            p, seq, phase, status="done", extra=full_extra, progress_updates=done_progress_updates,
        )
    except Exception as exc:  # noqa: BLE001 - 第二步（状态标记写入）失败，尝试补偿第一步
        # F8（round-1 fix，partial-failure）：`_do_phase_exit` 内部先 `_state.update_state`
        # 落盘、再 append events / telemetry emit；后两步任一失败都会让本 except 命中，
        # 但这时状态其实**已经**成功持久化为 status="done" + candidates_written=true。
        # 此前实现无条件把这种情况当作"状态完全未写入"处理，盲目删除已提交状态所依赖
        # 的候选文件、并把已经是 done 的 phase 记录覆盖回 failed——这会在磁盘上产生
        # `test_tampering_candidates_written=true` 却无对应文件的不一致。修复：先重新
        # 读取持久化状态核对，仅当确认**未**成功持久化时才执行补偿删除+改判失败。
        persisted = _read_persisted_test_tampering_phase(p, seq, phase)
        # F2（round-2 fix，partial-failure）：仅核对 status/written/count 不足以确认
        # 这条持久化记录属于**本次**装订尝试——record_implement/record_fix 可能在旧
        # attempt 已 done 的情况下被重复调用（如主 session 误重放/重试）；若新一轮
        # 候选文件先被覆盖写入（第一步 I/O 成功），而本次 `_do_phase_exit` 在把新
        # commit 写入 state 之前就抛出异常，此处重新读取会命中的其实是磁盘上**旧**
        # commit 遗留的 done/count 记录——旧 count 恰好与本次 merged 长度相同时就会
        # 被误判为"本次已成功"，而磁盘 phase.commit 实际仍指向旧 commit，向调用方
        # 谎报新 commit 装订成功，污染后续 fix 基线。修复：额外核对持久化记录的
        # ``commit`` 字段等于本次装订的 ``commit`` 变量——done_extra 在两处调用点
        # 均显式写入 "commit": commit，只有这个字段匹配，才能确认磁盘记录确实来自
        # 本次尝试而非上一轮遗留。
        if (
            persisted.get("status") == "done"
            and persisted.get("test_tampering_candidates_written") is True
            and persisted.get("test_tampering_candidates_count") == len(merged)
            and persisted.get("commit") == commit
        ):
            # 第一步（state.json 落盘）其实已经成功；异常来自其后的 events/telemetry
            # 副作用。候选文件与状态已经一致，MUST NOT 删除文件或改判失败——否则会把
            # 一次真正成功的装订误判为失败，并留下"状态说 done、文件却被误删"的新不一致。
            return success_result
        try:
            candidates_path.unlink()
            compensated = True
        except OSError:
            compensated = False
        if compensated:
            _do_phase_exit(
                p, seq, phase,
                status="failed",
                extra={"reason": "test-tampering-persist-failed", "detail": str(exc)},
                progress_updates=failure_progress_updates,
            )
            return {
                "ok": False,
                "seq": seq,
                "error": "test-tampering-persist-failed",
                "detail": str(exc),
                **extras,
            }
        _do_phase_exit(
            p, seq, phase,
            status="failed-dirty",
            extra={
                "reason": "test-tampering-persist-compensation-failed",
                "detail": str(exc),
                "leftover_candidates_path": str(candidates_path),
            },
            progress_updates=failure_progress_updates,
        )
        return {
            "ok": False,
            "seq": seq,
            "error": "test-tampering-persist-compensation-failed",
            "leftover_candidates_path": str(candidates_path),
            **extras,
        }
    return success_result


def _read_persisted_test_tampering_phase(p: _paths.Paths, seq: int, phase: str) -> dict:
    """重新读取磁盘上已持久化的 phase 记录（F8 补偿前核对用）。

    读取本身失败（state.json 损坏/不可读）时保守返回空 dict——调用方据此走"未确认
    已持久化"分支，与此前 fail-closed 的补偿路径一致，不会因为核对步骤本身出错而
    放大误判为"已成功"。
    """
    try:
        state = _state.read_state(p.state_json)
        entry = _get_entry(state, seq)
        return dict((entry.get("phases") or {}).get(phase) or {})
    except Exception:  # noqa: BLE001 - 核对失败保守降级，不掩盖原始异常路径
        return {}


def record_implement(
    p: _paths.Paths,
    seq: int,
    result_line: str,
    *,
    require_summary: bool = True,
) -> dict:
    """喂入 sub-agent 的 RESULT 行，完成 phase exit + state set-progress。

    成功格式：``RESULT: commit=<hash> tasks=<n> tests=<pass|fail> summary=<path> notes=<...>``
    失败格式：``RESULT: commit=- ... tests=fail ...``
    """
    state = _state.read_state(p.state_json)
    entry = _get_entry(state, seq)
    change_id = entry["change_id"]
    base = Path(entry.get("base") or _paths.base_for(p, seq, change_id))

    parsed, missing_keys = _parse_and_validate_result_line(result_line, "implement")
    if parsed is None:
        _do_phase_exit(
            p, seq, "implement",
            status="failed",
            extra={"reason": "result-line-missing"},
            progress_updates={"status": "failed", "reason": "implementer"},
        )
        return {"ok": False, "seq": seq, "error": "result-line-missing"}

    if missing_keys:
        _do_phase_exit(
            p, seq, "implement",
            status="failed",
            extra={"reason": "result-missing-keys", "missing_keys": missing_keys},
            progress_updates={"status": "failed", "reason": "implementer"},
        )
        return {
            "ok": False,
            "seq": seq,
            "error": "result-missing-keys",
            "missing_keys": missing_keys,
        }

    commit = parsed.get("commit", "-")
    tests = parsed.get("tests", "fail")
    summary_path = parsed.get("summary", "-")
    tasks_str = parsed.get("tasks", "0")
    try:
        tasks = int(tasks_str)
    except ValueError:
        tasks = 0

    # 失败信号：commit=- 或 tests=fail
    if commit == "-" or tests != "pass":
        _do_phase_exit(
            p, seq, "implement",
            status="failed",
            extra={
                "reason": "implementer",
                "tests": tests,
                "notes": parsed.get("notes", ""),
            },
            progress_updates={"status": "failed", "reason": "implementer"},
        )
        return {
            "ok": False,
            "seq": seq,
            "error": "implementer-failed",
            "tests": tests,
            "notes": parsed.get("notes", ""),
        }

    # summary 文件校验
    if require_summary:
        sp = Path(summary_path)
        if not sp.is_file():
            _do_phase_exit(
                p, seq, "implement",
                status="failed",
                extra={"reason": "summary-missing", "summary": summary_path},
                progress_updates={"status": "failed", "reason": "summary-missing"},
            )
            return {"ok": False, "seq": seq, "error": "summary-missing", "summary": summary_path}

    # commit 存在性校验
    head_check = subprocess.run(
        ["git", "cat-file", "-e", commit],
        cwd=p.repo_root,
        capture_output=True,
    )
    if head_check.returncode != 0:
        _do_phase_exit(
            p, seq, "implement",
            status="failed",
            extra={"reason": "commit-not-found", "commit": commit},
            progress_updates={"status": "failed", "reason": "commit-not-found"},
        )
        return {"ok": False, "seq": seq, "error": "commit-not-found", "commit": commit}

    # commit 必须在本 run 工作树的 HEAD 祖先链上——linked worktree 与主 checkout
    # 共享对象库，落在其他分支/checkout 的 commit 用 cat-file 探测不出来
    # （coder cwd 漂移到主 checkout 提交时的实证穿透路径）。
    ancestor_check = subprocess.run(
        ["git", "merge-base", "--is-ancestor", commit, "HEAD"],
        cwd=p.repo_root,
        capture_output=True,
    )
    if ancestor_check.returncode != 0:
        _do_phase_exit(
            p, seq, "implement",
            status="failed",
            extra={"reason": "commit-not-on-run-branch", "commit": commit},
            progress_updates={"status": "failed", "reason": "commit-not-on-run-branch"},
        )
        return {
            "ok": False,
            "seq": seq,
            "error": "commit-not-on-run-branch",
            "commit": commit,
            "hint": "commit 在共享对象库可见但不在本 run 工作树分支上——coder 可能在其他 checkout（如主仓库）执行了实现（cwd 漂移）",
        }

    # 真实复跑验证（tests=pass 自报硬轨）
    tests_verified: bool | None = None
    rerun_tail: str | None = None
    try:
        cfg = load_config(p.repo_root)
    except ConfigError:
        cfg = Config()
    if _should_rerun_tests(cfg, p):
        rerun = _verify.run_tests_result(p.repo_root, cfg)
        if rerun.get("no_command"):
            tests_verified = None  # 探测不到命令：降级，不阻塞
        elif rerun["passed"]:
            tests_verified = True
        else:
            tests_verified = False
            rerun_tail = rerun.get("tail", "")
            _do_phase_exit(
                p, seq, "implement",
                status="failed",
                extra={
                    "reason": "rerun-tests-failed",
                    "tests": "fail",
                    "tests_verified": False,
                    "rerun_tail": rerun_tail,
                },
                progress_updates={"status": "failed", "reason": "rerun-tests-failed"},
            )
            return {
                "ok": False,
                "seq": seq,
                "error": "rerun-tests-failed",
                "tests": "fail",
                "tests_verified": False,
                "rerun_tail": rerun_tail,
            }

    # 测试篡改确定性检出硬门（change coder-test-tampering-gate）：装订前对本轮
    # phase 区间做检出 + 申报核验，通过后由本函数完成最终装订（唯一收尾点）。
    baseline_ref, baseline_absent_degrade_allowed = _test_tampering_baseline_ref(entry, "implement")
    return _test_tampering_gate_and_finalize(
        p, seq, "implement", base, baseline_ref, commit, parsed,
        baseline_absent_degrade_allowed=baseline_absent_degrade_allowed,
        done_extra={
            "commit": commit,
            "tasks": tasks,
            "tests": tests,
            "summary": summary_path,
            "tests_verified": tests_verified,
        },
        done_progress_updates={"status": "reviewing", "implement_commit": commit},
        failure_progress_updates={"status": "failed", "reason": "test-tampering-undeclared"},
        success_result={
            "ok": True,
            "seq": seq,
            "change_id": change_id,
            "commit": commit,
            "tasks": tasks,
            "tests": tests,
            "summary": summary_path,
            "tests_verified": tests_verified,
        },
    )


def record_fix(
    p: _paths.Paths,
    seq: int,
    round_n: int,
    result_line: str,
    *,
    require_summary: bool = True,
) -> dict:
    """fix-rN 的 RESULT 行喂入。

    格式：``RESULT: commit=<hash> fixed=<n> tests=<pass|fail> summary=<path> categories_scanned=<csv> regressions_added=<csv|-> notes=<...>``
    """
    phase = f"fix-r{round_n}"
    # 兜底：主 session 若漏调 phase enter（v1.0 实测回归），用 review-r(N-1).done_at 派生 started_at
    prev_phase = f"review-r{round_n - 1}" if round_n > 0 else "implement"
    _ensure_phase_in_progress(p, seq, phase, fallback_from_phase=prev_phase)

    state = _state.read_state(p.state_json)
    entry = _get_entry(state, seq)
    change_id = entry["change_id"]
    base = Path(entry.get("base") or _paths.base_for(p, seq, change_id))

    parsed, missing_keys = _parse_and_validate_result_line(result_line, "fix")
    if parsed is None:
        _do_phase_exit(
            p, seq, phase,
            status="failed",
            extra={"reason": "result-line-missing"},
            progress_updates={"status": "needs-user-decision", "reason": f"fixer-failed-r{round_n}"},
        )
        return {"ok": False, "seq": seq, "round": round_n, "error": "result-line-missing"}

    if missing_keys:
        _do_phase_exit(
            p, seq, phase,
            status="failed",
            extra={"reason": "result-missing-keys", "missing_keys": missing_keys},
            progress_updates={"status": "needs-user-decision", "reason": f"fixer-failed-r{round_n}"},
        )
        return {
            "ok": False,
            "seq": seq,
            "round": round_n,
            "error": "result-missing-keys",
            "missing_keys": missing_keys,
        }

    commit = parsed.get("commit", "-")
    tests = parsed.get("tests", "fail")
    summary_path = parsed.get("summary", "-")
    fixed_str = parsed.get("fixed", "0")
    try:
        fixed = int(fixed_str)
    except ValueError:
        fixed = 0

    if commit == "-" or tests != "pass":
        _do_phase_exit(
            p, seq, phase,
            status="failed",
            extra={"reason": "fixer", "tests": tests, "notes": parsed.get("notes", "")},
            progress_updates={"status": "needs-user-decision", "reason": f"fixer-failed-r{round_n}"},
        )
        return {
            "ok": False,
            "seq": seq,
            "round": round_n,
            "error": "fixer-failed",
            "tests": tests,
        }

    if require_summary:
        sp = Path(summary_path)
        if not sp.is_file():
            _do_phase_exit(
                p, seq, phase,
                status="failed",
                extra={"reason": "summary-missing", "summary": summary_path},
                progress_updates={"status": "needs-user-decision", "reason": "summary-missing"},
            )
            return {
                "ok": False,
                "seq": seq,
                "round": round_n,
                "error": "summary-missing",
                "summary": summary_path,
            }

    head_check = subprocess.run(
        ["git", "cat-file", "-e", commit],
        cwd=p.repo_root,
        capture_output=True,
    )
    if head_check.returncode != 0:
        _do_phase_exit(
            p, seq, phase,
            status="failed",
            extra={"reason": "commit-not-found", "commit": commit},
            progress_updates={"status": "needs-user-decision", "reason": "commit-not-found"},
        )
        return {"ok": False, "seq": seq, "round": round_n, "error": "commit-not-found"}

    # 同 implement record：commit 必须在本 run 工作树 HEAD 祖先链上（cwd 漂移防御）
    ancestor_check = subprocess.run(
        ["git", "merge-base", "--is-ancestor", commit, "HEAD"],
        cwd=p.repo_root,
        capture_output=True,
    )
    if ancestor_check.returncode != 0:
        _do_phase_exit(
            p, seq, phase,
            status="failed",
            extra={"reason": "commit-not-on-run-branch", "commit": commit},
            progress_updates={"status": "needs-user-decision", "reason": "commit-not-on-run-branch"},
        )
        return {
            "ok": False,
            "seq": seq,
            "round": round_n,
            "error": "commit-not-on-run-branch",
            "commit": commit,
            "hint": "commit 在共享对象库可见但不在本 run 工作树分支上——coder 可能在其他 checkout（如主仓库）执行了修复（cwd 漂移）",
        }

    # 真实复跑验证（tests=pass 自报硬轨）
    tests_verified: bool | None = None
    rerun_tail: str | None = None
    try:
        cfg = load_config(p.repo_root)
    except ConfigError:
        cfg = Config()
    if _should_rerun_tests(cfg, p):
        rerun = _verify.run_tests_result(p.repo_root, cfg)
        if rerun.get("no_command"):
            tests_verified = None  # 探测不到命令：降级，不阻塞
        elif rerun["passed"]:
            tests_verified = True
        else:
            tests_verified = False
            rerun_tail = rerun.get("tail", "")
            _do_phase_exit(
                p, seq, phase,
                status="failed",
                extra={
                    "reason": "rerun-tests-failed",
                    "tests": "fail",
                    "tests_verified": False,
                    "rerun_tail": rerun_tail,
                },
                progress_updates={"status": "needs-user-decision", "reason": f"rerun-tests-failed-r{round_n}"},
            )
            return {
                "ok": False,
                "seq": seq,
                "round": round_n,
                "error": "rerun-tests-failed",
                "tests": "fail",
                "tests_verified": False,
                "rerun_tail": rerun_tail,
            }

    # 测试篡改确定性检出硬门（change coder-test-tampering-gate）：区间起点复用
    # 上一 phase 已落盘的 commit（implement_commit 或前一轮 fix-r(N-1) 的 commit）。
    baseline_ref, baseline_absent_degrade_allowed = _test_tampering_baseline_ref(entry, phase)
    return _test_tampering_gate_and_finalize(
        p, seq, phase, base, baseline_ref, commit, parsed,
        baseline_absent_degrade_allowed=baseline_absent_degrade_allowed,
        done_extra={
            "commit": commit,
            "fixed": fixed,
            "tests": tests,
            "summary": summary_path,
            "categories_scanned": parsed.get("categories_scanned", ""),
            "regressions_added": parsed.get("regressions_added", ""),
            "notes": parsed.get("notes", ""),
            "tests_verified": tests_verified,
        },
        done_progress_updates={"status": "in-fix-loop"},
        failure_progress_updates={
            "status": "needs-user-decision",
            "reason": f"test-tampering-undeclared-r{round_n}",
        },
        success_result={
            "ok": True,
            "seq": seq,
            "round": round_n,
            "change_id": change_id,
            "commit": commit,
            "fixed": fixed,
            "tests": tests,
            "summary": summary_path,
            "tests_verified": tests_verified,
        },
        extra_error_fields={"round": round_n},
    )


# ============================================================
# CLI handler 入口
# ============================================================


def _emit_and_exit(result: dict) -> None:
    _io.emit(result)
    if not result.get("ok", False):
        import sys

        sys.exit(1)


def cli_review_run(args: argparse.Namespace) -> None:
    try:
        p = _paths.load_paths(args)
    except _paths.PathsError as e:
        _io.emit_error("env_missing", str(e), exit_code=3)
        return
    try:
        result = run_review_round(
            p,
            args.seq,
            args.round_n,
            retries=args.retries,
            timeout_sec=args.timeout,
            codex_bin=args.codex_bin,
            portable_timeout=Path(args.portable_timeout) if args.portable_timeout else None,
            engine_name=getattr(args, "engine", None),
            config_path=Path(args.config) if getattr(args, "config", None) else None,
        )
    except FileNotFoundError as e:
        _io.emit_error("dependency_missing", str(e), exit_code=4)
        return
    except EngineError as e:
        _io.emit_error("dependency_missing", str(e), exit_code=4)
        return
    except ValueError as e:
        _io.emit_error("invalid_args", str(e), exit_code=2)
        return
    _emit_and_exit(result)


def cli_archive_run(args: argparse.Namespace) -> None:
    try:
        p = _paths.load_paths(args)
    except _paths.PathsError as e:
        _io.emit_error("env_missing", str(e), exit_code=3)
        return
    try:
        result = run_archive(p, args.seq, openspec_bin=args.openspec_bin)
    except FileNotFoundError as e:
        # run_archive 内部已处理 openspec-missing 路径；此处捕获其他意外缺失依赖。
        # 按 archive-error-contract：任何失败均以 exit 1 退出。
        _io.emit_error("openspec-missing", str(e), exit_code=1)
        return
    except subprocess.CalledProcessError as e:
        stderr = (e.stderr or "").strip()[:500]
        _io.emit_error("git-subprocess-failed", f"cmd={e.cmd} stderr={stderr}", exit_code=1)
        return
    except ValueError as e:
        _io.emit_error("invalid_args", str(e), exit_code=2)
        return
    _emit_and_exit(result)


def cli_implement_record(args: argparse.Namespace) -> None:
    try:
        p = _paths.load_paths(args)
    except _paths.PathsError as e:
        _io.emit_error("env_missing", str(e), exit_code=3)
        return
    result_line = args.result
    if not result_line and args.result_file:
        result_line = Path(args.result_file).read_text(encoding="utf-8")
    if not result_line:
        _io.emit_error("invalid_args", "必须提供 --result 或 --result-file", exit_code=2)
        return
    try:
        result = record_implement(p, args.seq, result_line, require_summary=not args.no_summary_check)
    except ValueError as e:
        _io.emit_error("invalid_args", str(e), exit_code=2)
        return
    _emit_and_exit(result)


def cli_fix_record(args: argparse.Namespace) -> None:
    try:
        p = _paths.load_paths(args)
    except _paths.PathsError as e:
        _io.emit_error("env_missing", str(e), exit_code=3)
        return
    result_line = args.result
    if not result_line and args.result_file:
        result_line = Path(args.result_file).read_text(encoding="utf-8")
    if not result_line:
        _io.emit_error("invalid_args", "必须提供 --result 或 --result-file", exit_code=2)
        return
    try:
        result = record_fix(
            p, args.seq, args.round_n, result_line, require_summary=not args.no_summary_check
        )
    except ValueError as e:
        _io.emit_error("invalid_args", str(e), exit_code=2)
        return
    _emit_and_exit(result)
