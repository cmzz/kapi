"""``kapi auto-decide``：把 ``--auto`` 模式下的主 session 决策点统一封装。

v3 设计目标是 fire-and-forget：主 session 不再向用户问"continue/skip/abort"，
所有原本 ``needs-user-decision`` 的触发点改成调用 ``kapi auto-decide``，由 kapi
基于 progress 数据给出 action：``continue-retry`` / ``skip`` / ``force-archive`` /
``abort``。主 session 只负责执行 action。

设计原则：
- **action 推荐是确定性的**：同一 state + 同一 trigger 应当总返回同一个 action
- **可选 ``--apply`` 直接 mutate state**：把 status / reason / auto_retry_<trigger>
  字段直接写回，避免主 session 多发一条 ``state set-progress`` 的浪费
- **不读 git / 不调 sub-agent**：纯 state 决策；副作用只限于 state.json
"""

from __future__ import annotations

import argparse

from . import _io, events as _events, paths as _paths, pipeline as _pipeline, state as _state, telemetry as _telemetry


VALID_TRIGGERS = {
    "stale",
    "max-rounds",
    "agent-timeout-exhausted",
    "codex-failed",
    "implementer-failed",
    "fixer-failed",
    "summary-missing",
    "commit-not-found",
    "archive-failed",
    "merge-evicted",
    "budget-exhausted",
    "budget-check-failed",
}

# 软阈值；与 skill --auto 默认参数同步。可改但不接 CLI 覆盖（避免主 session 误调）
B_THRESHOLD_ARCHIVE = 2  # blocking 末值 ≤ 该值且 trend 长度 ≥ 3 → force-archive
B_THRESHOLD_OVERSIZED = 3  # blocking 末值 ≥ 该值 → 视为 oversized
NC_THRESHOLD_OVERSIZED = 6  # categories_seen 数量 ≥ 该值 → 视为 oversized
RETRY_TRIGGERS = {  # 仅这几类 trigger 走 "continue-retry → 再失败就 skip"
    "implementer-failed",
    "fixer-failed",
    "summary-missing",
    "commit-not-found",
    "archive-failed",
}

# 系统性阻塞止损阈值（不接 CLI 覆盖）
SYSTEMIC_TRIGGER_CONSECUTIVE = 3   # 同一 trigger 连续出现 ≥ 该值 → abort
SYSTEMIC_SKIP_RATIO = 0.5          # skipped-auto 占比 ≥ 该值 → abort（须同时满足最小数量）
SYSTEMIC_SKIP_MIN = 3              # 触发比例判断的最小 skipped-auto 数量


def _is_systemic_block(progress: list[dict], trigger: str) -> bool:
    """检测跨 change 维度的系统性阻塞。

    两条规则（任一成立即返回 True）：
    1. 同一 trigger 在 progress 中**连续**最后 N 项（已完成决策的）≥ SYSTEMIC_TRIGGER_CONSECUTIVE。
    2. skipped-auto 状态的 change 占总进度 ≥ SYSTEMIC_SKIP_RATIO 且绝对数量 ≥ SYSTEMIC_SKIP_MIN。

    progress 中状态为 pending / implementing / reviewing 的 entry 不计入连续计数，
    因为它们尚未触发 auto-decide，不代表已确认的阻塞事件。
    """
    if not progress:
        return False

    # 规则 1：同一 trigger 连续出现
    # 取已触发过 auto-decide 的 entry（有 last_trigger 字段），从末尾往前数。
    # 当前这次 trigger 本身计为第 1 次，加上之前已记录的连续数。
    decided = [e for e in progress if e.get("last_trigger")]
    consecutive = 1  # 当前决策点本身计入
    for e in reversed(decided):
        entry_trigger = e.get("last_trigger") or ""
        if entry_trigger == trigger:
            consecutive += 1
        else:
            break
    if consecutive >= SYSTEMIC_TRIGGER_CONSECUTIVE:
        return True

    # 规则 2：skipped-auto 占比——排除因预算耗尽被跳过的 change（change
    # change-wall-clock-budget，design D12，修复 F3）。budget-exhausted 是设计内
    # 软阈值命中，MUST NOT 参与系统性阻塞判定的任何检测维度（不只是规则 1），
    # 分子分母均排除，等价于"只针对非预算跳过 change 子集重新计算一次判定"。
    # budget-check-failed（基础设施异常）不享受此排除，正常计入（与 D9 既有区分一致）。
    def _is_budget_exempt(e: dict) -> bool:
        return e.get("status") == "skipped-auto" and e.get("skipped_reason") == "budget-exhausted"

    skipped = sum(
        1 for e in progress
        if e.get("status") == "skipped-auto" and not _is_budget_exempt(e)
    )
    total = sum(1 for e in progress if not _is_budget_exempt(e))
    if total and skipped >= SYSTEMIC_SKIP_MIN and skipped / total >= SYSTEMIC_SKIP_RATIO:
        return True

    return False


def _decide(entry: dict, trigger: str, progress: list[dict] | None = None) -> dict:
    """纯函数：基于 entry 与 trigger 计算 action 与 mutation 指令。

    progress 为全量 progress 列表（可选），用于跨 change 系统性阻塞检测。
    传入时会在系统性阻塞检测步骤判断是否 abort，但 merge-evicted 与 archive-failed
    有专属契约，排除在系统性 abort 之外。
    """
    blocking_trend = entry.get("blocking_trend") or []
    categories_seen = entry.get("categories_seen") or []
    b_last = int(blocking_trend[-1]) if blocking_trend else 0
    nc = len(categories_seen)

    out: dict = {"trigger": trigger}

    # ── 前置：merge-evicted 专门契约 ─────────────────────────────────────────
    # merge-evicted 驱逐超限必须始终返回 skip，不参与系统性 abort 检测；
    # 原因：驱逐是局部 merge 冲突/测试失败事件，不代表全局阻塞，
    # 强制 abort 会违反 layer-barrier 不阻塞语义。
    if trigger == "merge-evicted":
        out.update(
            {
                "action": "skip",
                "reason": "merge-evicted-limit-exceeded",
                "set_status": "skipped-auto",
                "skipped_reason": "merge-evicted",
            }
        )
        return out

    # ── 前置：budget-exhausted 专门契约（design D5，同 merge-evicted 形态） ──
    # 预算耗尽是设计内软阈值命中，MUST 排除在系统性阻塞检测之外（D-4），不给
    # continue-retry 机会（累计预算不会因重试而下降，只会继续增长）。
    if trigger == "budget-exhausted":
        out.update(
            {
                "action": "skip",
                "reason": "wall-clock-budget-exhausted",
                "set_status": "skipped-auto",
                "skipped_reason": "budget-exhausted",
            }
        )
        return out

    # ── 前置：跨 change 系统性阻塞检测 ──────────────────────────────────────
    # archive-failed 与 merge-evicted 不参与系统性检测（见各自专门契约分支）；
    # 其余 trigger 均检测。budget-check-failed 是基础设施性异常，MUST 正常参与
    # （design D9，与 budget-exhausted 的排除刻意不同）。
    if trigger != "archive-failed" and _is_systemic_block(progress or [], trigger):
        out.update(
            {
                "action": "abort",
                "reason": "systemic-failure",
                "set_status": "skipped-auto",
                "set_aborted": True,
            }
        )
        return out

    # ── budget-check-failed：无 continue-retry 语义（design D9） ────────────
    # 门禁查询本身失败没有"同一 phase 内重试"语义——下次运行到同一插入点会重新
    # 查询，天然等价于重试，不需要额外计数字段。不比照 budget-exhausted 排除
    # 系统性检测（上方已正常经过），这里只负责非系统性场景下的确定性收敛。
    if trigger == "budget-check-failed":
        out.update(
            {
                "action": "skip",
                "reason": "budget-check-query-failed",
                "set_status": "skipped-auto",
                "skipped_reason": "budget-check-failed",
            }
        )
        return out

    if trigger in ("stale", "max-rounds"):
        if b_last <= B_THRESHOLD_ARCHIVE and len(blocking_trend) >= 3:
            out.update(
                {
                    "action": "force-archive",
                    "reason": f"{trigger}-acceptable-blocking-{b_last}",
                    "set_status": None,
                }
            )
        elif b_last >= B_THRESHOLD_OVERSIZED or nc >= NC_THRESHOLD_OVERSIZED:
            out.update(
                {
                    "action": "skip",
                    "reason": "oversized-change",
                    "set_status": "skipped-auto",
                }
            )
        else:
            out.update(
                {
                    "action": "skip",
                    "reason": f"{trigger}-cannot-converge",
                    "set_status": "skipped-auto",
                }
            )
        return out

    if trigger == "agent-timeout-exhausted":
        out.update(
            {
                "action": "skip",
                "reason": "agent-timeout-exhausted-oversized",
                "set_status": "skipped-auto",
            }
        )
        return out

    if trigger == "codex-failed":
        # pipeline 已内部重试 1 次；走到 auto-decide 即视为永久失败
        out.update(
            {
                "action": "skip",
                "reason": "codex-failed-after-internal-retry",
                "set_status": "skipped-auto",
            }
        )
        return out

    # 软失败 trigger：第一次给一次 retry 机会
    # 特例：archive-failed 在 force-archive 兜底路径下（上一次 last_trigger 为
    # stale/max-rounds，说明已经 force-archive --apply 过）必须直接收敛为终态，
    # 不再给 retry 机会，防止 stale→force-archive→archive-failed→continue-retry 死循环。
    if trigger == "archive-failed" and entry.get("last_trigger") in ("stale", "max-rounds"):
        out.update(
            {
                "action": "skip",
                "reason": "archive-failed-after-force-archive",
                "set_status": "skipped-auto",
            }
        )
        return out

    retry_key = f"auto_retry_{trigger}"
    retries = int(entry.get(retry_key) or 0)
    if retries < 1:
        out.update(
            {
                "action": "continue-retry",
                "reason": f"first-auto-retry-of-{trigger}",
                "set_status": None,
                "increment_retry_key": retry_key,
            }
        )
    else:
        out.update(
            {
                "action": "skip",
                "reason": f"{trigger}-after-auto-retry",
                "set_status": "skipped-auto",
            }
        )
    return out


def _find_all_active_in_progress_phases(entry: dict) -> list[str]:
    """扫描 ``entry["phases"]``，返回所有 ``status == "in-progress"`` 的 phase 名
    （按 dict 迭代顺序）。

    round-6 review 修复 F1：之前只返回"第一个"活跃 phase（``_find_active_in_progress_phase``），
    在 state 中同时存在多条 in-progress 记录（本不应发生，但 fail-closed 原则下
    MUST 显式检测而非默默只看第一条）时会把其余活跃记录悄悄漏掉。这里改为返回
    **全部**活跃 phase 名的列表，供调用方判断"唯一匹配 / 缺失 / 歧义（多条）"
    三态，不再只回答"有没有"。
    """
    phases = entry.get("phases")
    if not isinstance(phases, dict):
        return []
    return [
        name
        for name, cur in phases.items()
        if isinstance(cur, dict) and cur.get("status") == "in-progress"
    ]


def _close_exhausted_active_attempt(p: _paths.Paths, seq: int, phase: str) -> None:
    """``agent-timeout-exhausted`` 决策落地（``--apply``）前，把仍是 in-progress 的
    活跃 attempt 通过通用 phase-exit 生命周期原子关闭（round-4 review 修复 F2）。

    背景（design D-2 边界内）：终末超时——预算耗尽、不再重派——之后不会再有下一次
    ``_do_phase_enter``。``agent.record_timeout`` 按 D-2 裁决只做单次 agent 调用级别的
    重试计数，MUST NOT 关闭 phase 记录本身；于是这个已经真实结束（无论是刚被
    ``_do_phase_enter`` 打开还未及 spawn，还是已 spawn 并真实消耗过墙钟时间）的
    attempt 会永久停留 in-progress——既漏算它的 ``duration_ms``，也绕过
    ``_do_phase_exit`` 内置的结算观测（design D11/D13）。

    这里不新增任何 timeout 专属分支、不触碰 ``agent.py``：只在 exhausted 决策真正
    落地的这一刻，调用与 timeout 机制无关的通用 ``_do_phase_exit``（编排/pipeline
    层既有的唯一终末关闭入口），原子结清该 attempt 并让它照常经过既有的结算观测
    路径。若该 phase 当前并非 in-progress（例如 auto-decide 被重复调用、或调用方
    未传 ``--phase``），本函数是 no-op——不重建、不覆盖任何已终结记录。
    """
    if not phase:
        return
    try:
        _events._validate_phase(phase)
    except ValueError:
        return
    try:
        state = _state.read_state(p.state_json)
    except FileNotFoundError:
        return
    progress = state.get("progress") or []
    if not (1 <= seq <= len(progress)):
        return
    entry = progress[seq - 1]
    phases = entry.get("phases")
    if not isinstance(phases, dict):
        return
    cur = phases.get(phase)
    if not isinstance(cur, dict) or cur.get("status") != "in-progress":
        return  # 无活跃 attempt 需要关闭：要么从未开始，要么已被其他调用点正式关闭
    _pipeline._do_phase_exit(
        p,
        seq,
        phase,
        status="failed",
        extra={"reason": "timeout-exhausted"},
    )


def cli(args: argparse.Namespace) -> None:
    """``kapi auto-decide --seq N --trigger <kind> [--apply]``。"""
    try:
        p = _paths.load_paths(args)
    except _paths.PathsError as e:
        _io.emit_error("env_missing", str(e), exit_code=3)
        return

    trigger = args.trigger
    if trigger not in VALID_TRIGGERS:
        _io.emit_error(
            "invalid_trigger",
            f"--trigger={trigger} 不合法；合法集：{sorted(VALID_TRIGGERS)}",
            exit_code=2,
        )
        return

    try:
        state = _state.read_state(p.state_json)
    except FileNotFoundError as e:
        _io.emit_error("state_not_found", str(e), exit_code=3)
        return

    progress = state.get("progress") or []
    seq = args.seq
    if not (1 <= seq <= len(progress)):
        _io.emit_error(
            "seq_out_of_range",
            f"seq={seq} 超出 progress 数组长度（total={len(progress)}）",
            exit_code=1,
        )
        return
    entry = progress[seq - 1]
    decision = _decide(entry, trigger, progress)
    decision["seq"] = seq
    decision["change_id"] = entry.get("change_id")
    decision["blocking_trend"] = entry.get("blocking_trend") or []
    decision["categories_seen"] = entry.get("categories_seen") or []

    if args.apply:
        # 终末超时关闭（round-4 review 修复 F2）：agent-timeout-exhausted 决策落地
        # 之前，先把仍活跃的 in-progress attempt 经通用 phase-exit 生命周期关闭，
        # 让它的 duration_ms 与结算观测不再被永久遗漏（见 _close_exhausted_active_attempt）。
        if trigger == "agent-timeout-exhausted":
            phase_arg = getattr(args, "phase", None)
            active_phases = _find_all_active_in_progress_phases(entry)

            # round-6 review 修复 F1：state 中同时存在多条 in-progress 活跃记录本不
            # 应发生，但一旦发生，"哪个才是要关闭的那个"就是歧义的——无论调用方传没
            # 传 --phase，都 MUST fail-closed 拒绝，不得凭 dict 迭代顺序悄悄挑一个关闭。
            if len(active_phases) > 1:
                _io.emit_error(
                    "ambiguous_active_phase_for_exhausted_apply",
                    (
                        f"trigger=agent-timeout-exhausted --apply 时 seq={seq} 的 state 中"
                        f"同时存在 {len(active_phases)} 条 in-progress 活跃 phase"
                        f"（{sorted(active_phases)!r}）——无法确定应关闭哪一条，"
                        "拒绝落地并保持 state 不变（round-6 review 修复 F1）。"
                    ),
                    exit_code=2,
                )
                return

            # round-5 review 修复 F1：若调用方没传 --phase，_close_exhausted_active_attempt
            # 会静默 no-op——round-4 之后仍复现的根因正是四个生产调用点漏传 --phase，
            # 而 no-op 不会报错，缺陷得以在两轮 review 间潜伏。这里把"本该关闭却因缺
            # --phase 而被静默放过"的场景改为显式失败：仅当 state 中确实存在一个
            # in-progress 活跃 attempt（否则本就无需关闭，缺 --phase 不构成问题，
            # 例如 exhausted 发生在尚未 _do_phase_enter 的边界场景）时才拒绝。
            if not phase_arg:
                if active_phases:
                    active_phase = active_phases[0]
                    _io.emit_error(
                        "missing_phase_for_exhausted_apply",
                        (
                            f"trigger=agent-timeout-exhausted --apply 缺少 --phase，"
                            f"但 seq={seq} 存在活跃 in-progress phase={active_phase!r}；"
                            "缺失 --phase 会导致该 attempt 的 duration_ms 与结算观测被"
                            "静默遗漏（round-5 review 修复 F1）。调用方 MUST 传 "
                            f"--phase {active_phase!r}"
                        ),
                        exit_code=2,
                    )
                    return
            else:
                # round-6 review 修复 F1：调用方传了 --phase，必须严格校验——非法值
                # 或与当前唯一活跃 attempt 错配，都 MUST 非零退出且不得修改 state，
                # 不得静默绕过终末 attempt 关闭（上一轮只拒绝了"缺失"这一种情形）。
                try:
                    _events._validate_phase(phase_arg)
                except ValueError as e:
                    _io.emit_error(
                        "invalid_phase_for_exhausted_apply",
                        (
                            f"trigger=agent-timeout-exhausted --apply 传入的 --phase="
                            f"{phase_arg!r} 不合法：{e}；非法值不得被当作"
                            "no-op 静默放过（round-6 review 修复 F1）。"
                        ),
                        exit_code=2,
                    )
                    return
                if active_phases and active_phases[0] != phase_arg:
                    _io.emit_error(
                        "phase_mismatch_for_exhausted_apply",
                        (
                            f"trigger=agent-timeout-exhausted --apply 传入的 --phase="
                            f"{phase_arg!r} 与 seq={seq} 当前唯一活跃的 in-progress phase="
                            f"{active_phases[0]!r} 不一致——真正活跃的 attempt 不会被关闭，"
                            "拒绝落地并保持 state 不变（round-6 review 修复 F1）。调用方 "
                            f"MUST 传 --phase {active_phases[0]!r}"
                        ),
                        exit_code=2,
                    )
                    return
                # active_phases 为空但 phase_arg 合法：本就无需关闭（例如 exhausted
                # 发生在尚未 _do_phase_enter 的边界场景），继续沿用既有 no-op 语义。
            _close_exhausted_active_attempt(p, seq, phase_arg)

        set_status = decision.get("set_status")
        inc_key = decision.get("increment_retry_key")
        reason = decision.get("reason")
        set_aborted = decision.get("set_aborted", False)

        skipped_reason = decision.get("skipped_reason")

        def mutate(state: dict) -> None:
            prog = state.get("progress") or []
            e = prog[seq - 1]
            if inc_key:
                e[inc_key] = int(e.get(inc_key) or 0) + 1
            if set_status:
                e["status"] = set_status
            if reason:
                e["reason"] = reason
            # merge-evicted 专用：记录 skipped_reason
            if skipped_reason:
                e["skipped_reason"] = skipped_reason
            # 记录本次 trigger，供后续系统性检测连续计数使用
            e["last_trigger"] = trigger
            # abort 决策：置顶层 aborted 标记，供 finalize 判断语义
            if set_aborted:
                state["aborted"] = True

        _state.update_state(p.state_json, p.state_md, mutate)
        decision["applied"] = True
    else:
        decision["applied"] = False

    decision["ok"] = True

    # ── telemetry：best-effort，失败不影响主流程 ──────────────────────────
    try:
        _telemetry.emit_event(
            {
                "kind": "auto_decide.decision",
                "proj_key": p.proj_key,
                "canonical_proj_key": p.canonical_proj_key or p.proj_key,
                "run_ts": p.run_ts,
                "change_seq": seq,
                "change_id": decision.get("change_id"),
                "trigger": trigger,
                "action": decision.get("action"),
                "reason": decision.get("reason"),
                "seq": seq,
                "applied": decision.get("applied", False),
            }
        )
    except Exception:
        pass

    _io.emit(decision)
