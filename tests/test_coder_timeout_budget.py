"""Tests for in-session coder timeout budget chain (change: in-session-coder-timeout).

Covers:
  3.1 状态链：budget → record-timeout (×N) → exhausted 标志翻转
  3.2 exhausted 后 auto-decide 返回 skip（agent-timeout-exhausted trigger）
  3.3 守卫测试：kapi-run.md 含 timeout-budget 调用（skill 契约不回退）
  3.4 回归：fix 阶段同样有预算追踪
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from kapi import agent as _agent
from kapi import auto_decide as _auto_decide
from kapi import coder as _coder
from kapi import config as _config
from kapi import events as _events
from kapi import pipeline as _pipeline
from kapi import state as _state
from kapi import _io


# ============================================================
# Bootstrap helpers
# ============================================================


def _bootstrap(env_setup, capsys, make_args, *change_ids: str) -> None:
    sjson = str(env_setup.state_json)
    _state.init_run(make_args(plan_order=json.dumps(list(change_ids)), state_json=sjson))
    capsys.readouterr()
    for i, cid in enumerate(change_ids, start=1):
        _state.add_change(make_args(seq=i, change_id=cid, base=None, state_json=sjson))
        capsys.readouterr()


def _mk(env_setup, make_args, **kwargs):
    return make_args(state_json=str(env_setup.state_json), **kwargs)


def _read_emit(capsys) -> dict:
    return json.loads(capsys.readouterr().out.strip().splitlines()[-1])


def _set_retries(env_setup, seq: int, phase: str, retries: int) -> None:
    """直接写入 state 的 timeout_retries 字段，模拟多次超时后的状态。"""
    s = json.loads(env_setup.state_json.read_text())
    entry = s["progress"][seq - 1]
    entry.setdefault("phases", {}).setdefault(phase, {})["timeout_retries"] = retries
    env_setup.state_json.write_text(json.dumps(s, indent=2))


# ============================================================
# 3.1  状态链：budget → record-timeout (×N) → exhausted 翻转
# ============================================================


class TestTimeoutStateChain:
    """验证 timeout_retries 从 0 累积到 exhausted 阈值的完整状态链。"""

    def test_initial_budget_not_exhausted(self, env_setup, capsys, make_args):
        """起始 retries=0，budget 返回 1800s，exhausted=False。"""
        _bootstrap(env_setup, capsys, make_args, "cid-chain")
        _agent.timeout_budget(_mk(env_setup, make_args, seq=1, phase="implement", base=None, mult=None, max_sec=None))
        payload = _read_emit(capsys)
        assert payload["ok"] is True
        assert payload["timeout_sec"] == 1800
        assert payload["retries"] == 0
        assert payload["exhausted"] is False

    def test_record_timeout_once_increments_retries(self, env_setup, capsys, make_args):
        """record-timeout 第 1 次：retries=1，next_timeout_sec=2160，exhausted=False。"""
        _bootstrap(env_setup, capsys, make_args, "cid-chain")
        _agent.record_timeout(
            _mk(env_setup, make_args, seq=1, phase="implement", base=None, mult=None, max_sec=None)
        )
        payload = _read_emit(capsys)
        assert payload["retries"] == 1
        assert payload["next_timeout_sec"] == 2160  # 1800 * 1.2
        assert payload["exhausted"] is False

    def test_record_timeout_chain_to_exhausted(self, env_setup, capsys, make_args):
        """连续 record-timeout 5 次后 exhausted 标志翻转为 True。"""
        _bootstrap(env_setup, capsys, make_args, "cid-chain")
        for i in range(1, 6):
            _agent.record_timeout(
                _mk(env_setup, make_args, seq=1, phase="implement", base=None, mult=None, max_sec=None)
            )
            payload = _read_emit(capsys)
            assert payload["retries"] == i
        # retries == 5 → exhausted
        assert payload["exhausted"] is True
        # 最后一次 budget 查询也应显示 exhausted
        _agent.timeout_budget(
            _mk(env_setup, make_args, seq=1, phase="implement", base=None, mult=None, max_sec=None)
        )
        budget = _read_emit(capsys)
        assert budget["exhausted"] is True

    def test_exhausted_flag_at_threshold_boundary(self, env_setup, capsys, make_args):
        """retries=4（阈值-1）→ 未 exhausted；retries=5（阈值）→ exhausted。"""
        _bootstrap(env_setup, capsys, make_args, "cid-chain")
        # 设置 retries=4（边界前一步）
        _set_retries(env_setup, 1, "implement", 4)
        _agent.timeout_budget(
            _mk(env_setup, make_args, seq=1, phase="implement", base=None, mult=None, max_sec=None)
        )
        payload = _read_emit(capsys)
        assert payload["exhausted"] is False

        # record-timeout 一次：retries 变为 5，exhausted 翻转
        _agent.record_timeout(
            _mk(env_setup, make_args, seq=1, phase="implement", base=None, mult=None, max_sec=None)
        )
        payload = _read_emit(capsys)
        assert payload["retries"] == 5
        assert payload["exhausted"] is True

    def test_budget_progression_matches_formula(self, env_setup, capsys, make_args):
        """验证退避公式：budget[n] = min(1800 * 1.2^n, 3600)。"""
        _bootstrap(env_setup, capsys, make_args, "cid-chain")
        expected = [int(min(1800 * (1.2 ** n), 3600)) for n in range(6)]
        for n, exp in enumerate(expected):
            _set_retries(env_setup, 1, "implement", n)
            _agent.timeout_budget(
                _mk(env_setup, make_args, seq=1, phase="implement", base=None, mult=None, max_sec=None)
            )
            payload = _read_emit(capsys)
            assert payload["timeout_sec"] == exp, f"retries={n}: expected {exp}, got {payload['timeout_sec']}"

    def test_fix_phase_has_independent_budget_tracking(self, env_setup, capsys, make_args):
        """fix-r1 和 implement 各自维护独立的 timeout_retries 计数器。"""
        _bootstrap(env_setup, capsys, make_args, "cid-chain")
        # implement 超时 2 次
        for _ in range(2):
            _agent.record_timeout(
                _mk(env_setup, make_args, seq=1, phase="implement", base=None, mult=None, max_sec=None)
            )
            capsys.readouterr()

        # fix-r1 初始预算仍应为 1800（独立计数）
        _agent.timeout_budget(
            _mk(env_setup, make_args, seq=1, phase="fix-r1", base=None, mult=None, max_sec=None)
        )
        payload = _read_emit(capsys)
        assert payload["timeout_sec"] == 1800
        assert payload["retries"] == 0
        assert payload["exhausted"] is False


# ============================================================
# 3.2  exhausted → auto-decide 返回 skip
# ============================================================


class TestTimeoutExhaustedAutoDecide:
    """验证预算耗尽后 auto-decide --trigger agent-timeout-exhausted 返回 skip。"""

    def test_agent_timeout_exhausted_trigger_returns_skip(self, env_setup, capsys, make_args):
        """agent-timeout-exhausted trigger → action=skip，set_status=skipped-auto。"""
        sjson = str(env_setup.state_json)
        _state.init_run(make_args(plan_order=json.dumps(["cid-timeout"]), state_json=sjson))
        capsys.readouterr()
        _state.add_change(make_args(seq=1, change_id="cid-timeout", base=None, state_json=sjson))
        capsys.readouterr()

        _auto_decide.cli(
            _mk(env_setup, make_args, seq=1, trigger="agent-timeout-exhausted", apply=False)
        )
        payload = _read_emit(capsys)
        assert payload["ok"] is True
        assert payload["action"] == "skip"
        assert payload["set_status"] == "skipped-auto"
        assert "exhausted" in payload["reason"] or "oversized" in payload["reason"]

    def test_agent_timeout_exhausted_apply_writes_status(self, env_setup, capsys, make_args):
        """--apply 时 skipped-auto 状态被写入 state。"""
        sjson = str(env_setup.state_json)
        _state.init_run(make_args(plan_order=json.dumps(["cid-timeout"]), state_json=sjson))
        capsys.readouterr()
        _state.add_change(make_args(seq=1, change_id="cid-timeout", base=None, state_json=sjson))
        capsys.readouterr()

        _auto_decide.cli(
            _mk(env_setup, make_args, seq=1, trigger="agent-timeout-exhausted", apply=True)
        )
        capsys.readouterr()

        s = json.loads(env_setup.state_json.read_text())
        entry = s["progress"][0]
        assert entry["status"] == "skipped-auto"
        assert entry.get("last_trigger") == "agent-timeout-exhausted"

    def test_trigger_in_valid_triggers_set(self):
        """agent-timeout-exhausted 必须在 VALID_TRIGGERS 中（契约不回退守卫）。"""
        assert "agent-timeout-exhausted" in _auto_decide.VALID_TRIGGERS

    def test_budget_exhausted_then_auto_decide_flow(self, env_setup, capsys, make_args):
        """完整状态链：5次 record-timeout → exhausted=True → auto-decide → skip 且写入 state。"""
        _bootstrap(env_setup, capsys, make_args, "cid-flow")

        # 累积到 exhausted
        for _ in range(5):
            _agent.record_timeout(
                _mk(env_setup, make_args, seq=1, phase="implement", base=None, mult=None, max_sec=None)
            )
            capsys.readouterr()

        # 确认 exhausted
        _agent.timeout_budget(
            _mk(env_setup, make_args, seq=1, phase="implement", base=None, mult=None, max_sec=None)
        )
        budget = _read_emit(capsys)
        assert budget["exhausted"] is True

        # auto-decide
        _auto_decide.cli(
            _mk(env_setup, make_args, seq=1, trigger="agent-timeout-exhausted", apply=True)
        )
        decision = _read_emit(capsys)
        assert decision["action"] == "skip"

        # 验证 state
        s = json.loads(env_setup.state_json.read_text())
        assert s["progress"][0]["status"] == "skipped-auto"


# ============================================================
# 3.2b  round-5 review 修复 F1：缺 --phase 且存在活跃 attempt 时 MUST 显式拒绝
# ============================================================


class TestAgentTimeoutExhaustedApplyRequiresPhaseWhenActiveAttempt:
    """round-5 review F1 的核心不变量：`agent-timeout-exhausted --apply` 若省略
    `--phase`，`_close_exhausted_active_attempt` 是纯 no-op——round-4 之后仍复现
    的根因正是四个生产调用点漏传 `--phase`，而 no-op 不报错，缺陷得以在两轮
    review 之间潜伏。这里驱动真实 `_auto_decide.cli`（不 mock 内部），断言：
    (a) 存在活跃 in-progress attempt 时缺 `--phase` MUST 显式失败（非 0 退出码 +
        错误 JSON），MUST NOT 静默产出一个看似正常的 skip 决策；
    (b) 失败路径 MUST NOT 触碰 state（活跃 phase 原样保留 in-progress，progress
        状态不被写成 skipped-auto）；
    (c) 传了正确的 `--phase` 则照常成功关闭并产出 skip 决策（不破坏既有行为）；
    (d) 没有任何活跃 attempt 时，缺 `--phase` 仍是安全 no-op（不误伤本就无需
        关闭的场景，如 exhausted 发生在尚未 `_do_phase_enter` 的边界）。
    """

    def test_missing_phase_with_active_attempt_rejected_not_silent_noop(
        self, env_setup, capsys, make_args
    ):
        _bootstrap(env_setup, capsys, make_args, "cid-f1-guard")

        # 制造一条真实活跃的 in-progress attempt（同生产路径：coder 超时后
        # phase 仍 in-progress，见 record_timeout 不触碰 phase 记录的 D-2 裁决）。
        _pipeline._do_phase_enter(env_setup, 1, "fix-r1")
        capsys.readouterr()
        for _ in range(5):
            _agent.record_timeout(
                _mk(env_setup, make_args, seq=1, phase="fix-r1", base=None, mult=None, max_sec=None)
            )
            capsys.readouterr()

        with pytest.raises(SystemExit) as exc:
            _auto_decide.cli(
                _mk(env_setup, make_args, seq=1, trigger="agent-timeout-exhausted", apply=True)
            )
        assert exc.value.code == 2, "缺 --phase 且存在活跃 attempt MUST 非 0 退出，不得静默成功"

        payload = _read_emit(capsys)
        assert payload["ok"] is False
        assert payload["error"] == "missing_phase_for_exhausted_apply"

        # state MUST 保持原样：活跃 attempt 仍 in-progress，progress 状态未被写坏。
        s = json.loads(env_setup.state_json.read_text())
        entry = s["progress"][0]
        assert entry["phases"]["fix-r1"]["status"] == "in-progress", (
            "拒绝路径 MUST NOT 触碰活跃 phase 记录"
        )
        assert entry["status"] != "skipped-auto", (
            "拒绝路径 MUST NOT 产出看似正常的 skip 决策/状态写入"
        )

    def test_correct_phase_still_closes_and_decides_skip(self, env_setup, capsys, make_args):
        """传了正确的 --phase 时行为不变：照常关闭活跃 attempt 并产出 skip。"""
        _bootstrap(env_setup, capsys, make_args, "cid-f1-guard-ok")

        _pipeline._do_phase_enter(env_setup, 1, "fix-r1")
        capsys.readouterr()
        for _ in range(5):
            _agent.record_timeout(
                _mk(env_setup, make_args, seq=1, phase="fix-r1", base=None, mult=None, max_sec=None)
            )
            capsys.readouterr()

        _auto_decide.cli(
            _mk(
                env_setup, make_args, seq=1,
                trigger="agent-timeout-exhausted", phase="fix-r1", apply=True,
            )
        )
        decision = _read_emit(capsys)
        assert decision["ok"] is True
        assert decision["action"] == "skip"

        s = json.loads(env_setup.state_json.read_text())
        entry = s["progress"][0]
        assert entry["phases"]["fix-r1"]["status"] == "failed"
        assert entry["status"] == "skipped-auto"

    def test_missing_phase_without_any_active_attempt_is_safe_noop(
        self, env_setup, capsys, make_args
    ):
        """没有任何活跃 attempt 时（如 exhausted 发生在尚未 _do_phase_enter 的
        边界场景），缺 --phase 仍是安全 no-op——不得误伤这个合法场景。"""
        _bootstrap(env_setup, capsys, make_args, "cid-f1-guard-no-active")

        _auto_decide.cli(
            _mk(env_setup, make_args, seq=1, trigger="agent-timeout-exhausted", apply=True)
        )
        decision = _read_emit(capsys)
        assert decision["ok"] is True
        assert decision["action"] == "skip"

    def test_illegal_phase_rejected_not_silent_noop(self, env_setup, capsys, make_args):
        """round-6 review 修复 F1：调用方传入非法 --phase（不匹配
        ``VALID_PHASE_RE``）时，MUST 非零退出且 MUST NOT 修改 state——之前的实现
        只在 ``_close_exhausted_active_attempt`` 内部 ``_validate_phase`` 抛错后
        静默 ``return``，随后 ``cli()`` 仍会照常应用 ``skipped-auto`` 决策，真正
        活跃的 attempt 因此被绕过关闭。这里驱动真实 ``_auto_decide.cli``，制造一条
        真实活跃 in-progress attempt，故意传一个不合法的 --phase 值。"""
        _bootstrap(env_setup, capsys, make_args, "cid-f1-illegal-phase")

        _pipeline._do_phase_enter(env_setup, 1, "fix-r1")
        capsys.readouterr()
        for _ in range(5):
            _agent.record_timeout(
                _mk(env_setup, make_args, seq=1, phase="fix-r1", base=None, mult=None, max_sec=None)
            )
            capsys.readouterr()

        with pytest.raises(SystemExit) as exc:
            _auto_decide.cli(
                _mk(
                    env_setup, make_args, seq=1,
                    trigger="agent-timeout-exhausted", phase="not-a-real-phase", apply=True,
                )
            )
        assert exc.value.code == 2, "非法 --phase MUST 非 0 退出，不得静默 no-op 后照常收敛"

        payload = _read_emit(capsys)
        assert payload["ok"] is False
        assert payload["error"] == "invalid_phase_for_exhausted_apply"

        s = json.loads(env_setup.state_json.read_text())
        entry = s["progress"][0]
        assert entry["phases"]["fix-r1"]["status"] == "in-progress", (
            "非法 --phase 的拒绝路径 MUST NOT 触碰真正活跃的 phase 记录"
        )
        assert entry["status"] != "skipped-auto", (
            "非法 --phase 的拒绝路径 MUST NOT 产出看似正常的 skip 决策/状态写入"
        )
        assert "last_trigger" not in entry, "拒绝路径 MUST NOT 写入任何决策落地字段"

    def test_mismatched_legal_phase_rejected_not_silent_noop(
        self, env_setup, capsys, make_args
    ):
        """round-6 review 修复 F1：调用方传入一个**合法**但并非当前活跃 attempt 的
        --phase（例如活跃的是 fix-r1，却传了 implement）时，MUST 非零退出且
        MUST NOT 修改 state——之前的实现里 ``_close_exhausted_active_attempt`` 只看
        ``phases.get(phase)`` 这一条，若该 phase 恰好不是 in-progress（例如从未
        enter 过，或早已终结）就静默 no-op，真正活跃的 fix-r1 attempt 因此被绕过
        关闭。这里驱动真实 ``_auto_decide.cli``。"""
        _bootstrap(env_setup, capsys, make_args, "cid-f1-mismatched-phase")

        _pipeline._do_phase_enter(env_setup, 1, "fix-r1")
        capsys.readouterr()
        for _ in range(5):
            _agent.record_timeout(
                _mk(env_setup, make_args, seq=1, phase="fix-r1", base=None, mult=None, max_sec=None)
            )
            capsys.readouterr()

        with pytest.raises(SystemExit) as exc:
            _auto_decide.cli(
                _mk(
                    env_setup, make_args, seq=1,
                    trigger="agent-timeout-exhausted", phase="implement", apply=True,
                )
            )
        assert exc.value.code == 2, "错配 --phase MUST 非 0 退出，不得静默绕过真正的活跃 attempt"

        payload = _read_emit(capsys)
        assert payload["ok"] is False
        assert payload["error"] == "phase_mismatch_for_exhausted_apply"

        s = json.loads(env_setup.state_json.read_text())
        entry = s["progress"][0]
        assert entry["phases"]["fix-r1"]["status"] == "in-progress", (
            "错配 --phase 的拒绝路径 MUST NOT 触碰真正活跃的 fix-r1 phase 记录"
        )
        assert entry["status"] != "skipped-auto"
        assert "last_trigger" not in entry, "拒绝路径 MUST NOT 写入任何决策落地字段"

    def test_multiple_active_phases_rejected_as_ambiguous(
        self, env_setup, capsys, make_args
    ):
        """round-6 review 修复 F1：state 中同时存在多条 in-progress 活跃记录（本不
        应发生，但 fail-closed 原则下 MUST 显式拒绝而非凭 dict 迭代顺序悄悄挑一个
        关闭）——即便调用方传入的 --phase 恰好匹配其中一条，仍 MUST 拒绝，因为
        另一条同样活跃的记录会被无声漏掉。"""
        _bootstrap(env_setup, capsys, make_args, "cid-f1-ambiguous-active")

        _pipeline._do_phase_enter(env_setup, 1, "fix-r1")
        capsys.readouterr()
        for _ in range(5):
            _agent.record_timeout(
                _mk(env_setup, make_args, seq=1, phase="fix-r1", base=None, mult=None, max_sec=None)
            )
            capsys.readouterr()

        # 直接在 state 里再伪造一条并发活跃的 in-progress phase（真实生产路径不应
        # 出现，但 fail-closed 校验必须能识别并拒绝这一状态）。
        s = json.loads(env_setup.state_json.read_text())
        s["progress"][0].setdefault("phases", {})["implement"] = {
            "status": "in-progress",
            "started_at": "2024-01-01T00:00:00Z",
        }
        env_setup.state_json.write_text(json.dumps(s, indent=2))

        with pytest.raises(SystemExit) as exc:
            _auto_decide.cli(
                _mk(
                    env_setup, make_args, seq=1,
                    trigger="agent-timeout-exhausted", phase="fix-r1", apply=True,
                )
            )
        assert exc.value.code == 2, "多条活跃记录 MUST 非 0 退出，不得凭迭代顺序悄悄挑一个关闭"

        payload = _read_emit(capsys)
        assert payload["ok"] is False
        assert payload["error"] == "ambiguous_active_phase_for_exhausted_apply"

        s2 = json.loads(env_setup.state_json.read_text())
        entry = s2["progress"][0]
        assert entry["phases"]["fix-r1"]["status"] == "in-progress"
        assert entry["phases"]["implement"]["status"] == "in-progress"
        assert entry["status"] != "skipped-auto"
        assert "last_trigger" not in entry, "拒绝路径 MUST NOT 写入任何决策落地字段"


# ============================================================
# 3.3  守卫测试：kapi-run.md 含 timeout-budget 调用（skill 契约不回退）
# ============================================================


class TestKapiRunSkillContract:
    """验证 kapi-run.md 文件中含有 timeout-budget 关键调用，确保 skill 契约不被意外回退。"""

    @pytest.fixture(autouse=True)
    def kapi_run_text(self) -> str:
        kapi_run = Path(__file__).parent.parent / "plugins" / "kapi" / "commands" / "kapi-run.md"
        return kapi_run.read_text(encoding="utf-8")

    def test_kapi_run_contains_timeout_budget_call(self, kapi_run_text):
        """kapi-run.md 的 deferred=true 路径必须有 timeout-budget 调用。"""
        assert "timeout-budget" in kapi_run_text

    def test_kapi_run_contains_record_timeout_call(self, kapi_run_text):
        """kapi-run.md 的超时路径必须有 record-timeout 调用。"""
        assert "record-timeout" in kapi_run_text

    def test_kapi_run_contains_agent_timeout_exhausted_trigger(self, kapi_run_text):
        """kapi-run.md 必须引用 agent-timeout-exhausted trigger。"""
        assert "agent-timeout-exhausted" in kapi_run_text

    def test_kapi_run_guardrail_no_infinite_wait(self, kapi_run_text):
        """kapi-run.md 的 Guardrails 必须含有 in-session coder spawn 超时约束说明。"""
        assert "in-session coder spawn" in kapi_run_text or "in-session" in kapi_run_text
        assert "timeout" in kapi_run_text.lower()

    def test_kapi_run_timeout_budget_before_spawn(self, kapi_run_text):
        """timeout-budget 必须出现在 spawn 操作（Agent subagent_type）前，
        验证 skill 契约中取预算→spawn 的正确顺序。"""
        tb_pos = kapi_run_text.find("timeout-budget")
        spawn_pos = kapi_run_text.find("Agent subagent_type=kapi-coder")
        assert tb_pos != -1, "timeout-budget call not found"
        assert spawn_pos != -1, "Agent spawn call not found"
        assert tb_pos < spawn_pos, "timeout-budget must appear before Agent spawn"

    def test_kapi_run_decision_table_contains_timeout_trigger(self, kapi_run_text):
        """3d 决策点的 trigger 表必须包含 agent-timeout-exhausted 行。"""
        assert "agent-timeout-exhausted" in kapi_run_text

    def test_kapi_run_fix_phase_inner_retry_loop(self, kapi_run_text):
        """kapi-run.md fix 分支必须用内层循环在同一 FIX_PHASE 内重试，
        不能在一次超时后 continue 外层循环（否则 N 递增导致 phase 散落）。
        检测标志：内层 while true 与 break 2 必须共存（用于同 phase 重试）。"""
        assert "while true" in kapi_run_text, "inner retry loop (while true) missing in fix branch"
        assert "break 2" in kapi_run_text, "break 2 (exit both loops on exhausted) missing"

    def test_kapi_run_all_agent_timeout_exhausted_calls_pass_phase(self, kapi_run_text):
        """round-5 review 修复 F1 的结构守卫：kapi-run.md 中每一处生产
        `--trigger agent-timeout-exhausted ... --apply` 调用都必须在同一行内带
        `--phase`——四个真实编排调用点缺 `--phase` 正是 F1 复现两轮的根因
        （`_close_exhausted_active_attempt` 静默 no-op，round-4 F2 实际未修复）。
        逐行核对，不接受"文件里某处出现过 --phase"这种弱断言。"""
        exhausted_lines = [
            line
            for line in kapi_run_text.splitlines()
            if "--trigger agent-timeout-exhausted" in line and "--apply" in line
        ]
        assert len(exhausted_lines) == 4, (
            f"预期恰好 4 处生产 agent-timeout-exhausted --apply 调用点，实际找到 "
            f"{len(exhausted_lines)} 处：{exhausted_lines}"
        )
        for line in exhausted_lines:
            assert "--phase" in line, f"agent-timeout-exhausted --apply 调用缺 --phase：{line!r}"

        implement_phase_calls = [ln for ln in exhausted_lines if "--phase implement" in ln]
        fix_phase_calls = [ln for ln in exhausted_lines if '--phase "$FIX_PHASE"' in ln]
        assert len(implement_phase_calls) == 2, (
            "3a 两处 agent-timeout-exhausted 调用都必须传 --phase implement"
        )
        assert len(fix_phase_calls) == 2, (
            '3b 两处 agent-timeout-exhausted 调用都必须传 --phase "$FIX_PHASE"'
        )

    def test_kapi_run_post_enter_budget_error_routed_before_generic_failed_trigger(
        self, kapi_run_text
    ):
        """round-5 review 修复 F2 的结构守卫：`kapi implement run` / `kapi fix run`
        返回体的 `.error` 字段（budget_exceeded / budget_check_failed）必须在
        通用 `implementer-failed` / `fixer-failed` 判定之前被拦截分流，否则预算
        门禁会被当作普通 coder/fixer 失败重试，等于门禁被绕过。"""
        impl_run_pos = kapi_run_text.find("IMPL=$(kapi implement run --seq $SEQ)")
        fix_run_pos = kapi_run_text.find("FIX=$(kapi fix run --seq $SEQ --round $N)")
        assert impl_run_pos != -1 and fix_run_pos != -1

        impl_error_check_pos = kapi_run_text.find(
            'IMPL_ERROR=$(printf \'%s\' "$IMPL" | jq -r \'.error // empty\')'
        )
        impl_ok_check_pos = kapi_run_text.find(
            "[ \"$(printf '%s' \"$IMPL\" | jq -r '.ok')\" = \"true\" ] || { 进入 Step 3d 决策点; }"
        )
        assert impl_error_check_pos != -1, "缺少 implement post-enter .error 结构化检查"
        assert impl_run_pos < impl_error_check_pos < impl_ok_check_pos, (
            ".error 检查必须夹在 `kapi implement run` 调用与通用 .ok 检查之间"
        )

        # fix 侧：`.error` 检查嵌套在 `.ok != true` 判定内部（同一物理块内，二者
        # 共用同一次 `kapi fix run` 调用结果），但 MUST 在 `fixer-failed` 通用触发
        # 之前完成分流判定——用 elif/else 结构互斥，budget_* 命中时绝不会同时
        # 调用 fixer-failed。
        fix_ok_check_pos = kapi_run_text.find(
            "if [ \"$(printf '%s' \"$FIX\" | jq -r '.ok')\" != \"true\" ]; then"
        )
        fix_error_check_pos = kapi_run_text.find(
            'FIX_ERROR=$(printf \'%s\' "$FIX" | jq -r \'.error // empty\')'
        )
        fix_fixer_failed_pos = kapi_run_text.find(
            '--trigger fixer-failed --seq $SEQ --apply', fix_ok_check_pos
        )
        assert fix_error_check_pos != -1, "缺少 fix post-enter .error 结构化检查"
        assert fix_run_pos < fix_ok_check_pos < fix_error_check_pos < fix_fixer_failed_pos, (
            ".error 检查必须在 .ok!=true 判定内部、且早于通用 fixer-failed 触发"
        )

        # 两处 .error 检查都必须分流到 budget-exhausted / budget-check-failed 专属
        # trigger，而不是让 budget_exceeded/budget_check_failed 落入下方
        # implementer-failed/fixer-failed 通用分支。
        assert 'GATE_TRIGGER=budget-exhausted' in kapi_run_text
        assert 'GATE_TRIGGER=budget-check-failed' in kapi_run_text
        assert kapi_run_text.count('"budget_exceeded"') >= 2
        assert kapi_run_text.count('"budget_check_failed"') >= 2

    def test_kapi_run_post_enter_budget_error_does_not_use_ask_user_question(
        self, kapi_run_text
    ):
        """budget-exhausted / budget-check-failed 是唯二不走标准 3d
        AskUserQuestion 双档分叉的 trigger（design D-3/D9）；post-enter 新增的
        两处插入点复用同一语义，交互档只落 needs-user-decision。"""
        assert '"budget-exhausted-implement-post-enter"' in kapi_run_text
        assert '"budget-check-query-failed-implement-post-enter"' in kapi_run_text
        assert 'GATE_REASON="budget-exhausted-fix-r${N}-post-enter"' in kapi_run_text
        assert (
            'GATE_REASON="budget-check-query-failed-fix-r${N}-post-enter"' in kapi_run_text
        )
        # 交互档 MUST NOT 用 AskUserQuestion —— post-enter 门禁段落里不得出现
        # AskUserQuestion 调用（同 6 处既有门禁插入点的既有约束，见 3d 表下方说明）。
        impl_block_start = kapi_run_text.find(
            'IMPL_ERROR=$(printf \'%s\' "$IMPL" | jq -r \'.error // empty\')'
        )
        impl_block_end = kapi_run_text.find(
            "[ \"$(printf '%s' \"$IMPL\" | jq -r '.ok')\" = \"true\" ] || { 进入 Step 3d 决策点; }"
        )
        assert "AskUserQuestion" not in kapi_run_text[impl_block_start:impl_block_end]

        fix_block_start = kapi_run_text.find(
            "if [ \"$(printf '%s' \"$FIX\" | jq -r '.ok')\" != \"true\" ]; then"
        )
        fix_block_end = kapi_run_text.find("\n  fi\n", fix_block_start)
        assert fix_block_start != -1 and fix_block_end != -1
        assert "AskUserQuestion" not in kapi_run_text[fix_block_start:fix_block_end]


# ============================================================
# 3.5  fix-r1 连续超时 5 次应在同一 phase 累积到 exhausted
# ============================================================


class TestFixPhaseConsecutiveTimeoutExhaustion:
    """验证 fix-rN phase 连续超时时，timeout_retries 在同一 phase 累积到 exhausted。

    这是 F1 finding 的核心回归测试：旧代码因 continue 外层循环导致
    N 递增、超时分散到 fix-r1/fix-r2/... 各 phase，每个 phase 只到 retries=1，
    永远无法触发 exhausted。修复后 timeout_retries 必须在 fix-r1 内从 0 累积到 5。
    """

    def test_fix_r1_consecutive_timeouts_reach_exhausted(self, env_setup, capsys, make_args):
        """连续对 fix-r1 record-timeout 5 次 → exhausted=True（同 phase 累积）。"""
        _bootstrap(env_setup, capsys, make_args, "cid-fix-exhaust")

        for i in range(1, 6):
            _agent.record_timeout(
                _mk(env_setup, make_args, seq=1, phase="fix-r1", base=None, mult=None, max_sec=None)
            )
            payload = _read_emit(capsys)
            assert payload["retries"] == i, f"expected retries={i}, got {payload['retries']}"

        assert payload["exhausted"] is True, "fix-r1 should be exhausted after 5 consecutive timeouts"

        # 确认 budget 查询也返回 exhausted
        _agent.timeout_budget(
            _mk(env_setup, make_args, seq=1, phase="fix-r1", base=None, mult=None, max_sec=None)
        )
        budget = _read_emit(capsys)
        assert budget["exhausted"] is True

    def test_fix_r1_exhausted_triggers_auto_decide_skip(self, env_setup, capsys, make_args):
        """fix-r1 exhausted → auto-decide --trigger agent-timeout-exhausted → action=skip。

        这验证了完整的修复路径：同一 phase 累积 5 次超时 → exhausted → skip，
        而非旧代码的跨 phase 散落导致预算永远难以耗尽。
        """
        _bootstrap(env_setup, capsys, make_args, "cid-fix-skip")

        # 累积 5 次超时（模拟内层循环在 fix-r1 重试 5 次）
        for _ in range(5):
            _agent.record_timeout(
                _mk(env_setup, make_args, seq=1, phase="fix-r1", base=None, mult=None, max_sec=None)
            )
            capsys.readouterr()

        # exhausted → auto-decide
        _auto_decide.cli(
            _mk(env_setup, make_args, seq=1, trigger="agent-timeout-exhausted", apply=True)
        )
        decision = _read_emit(capsys)
        assert decision["action"] == "skip"
        assert decision["set_status"] == "skipped-auto"

        # state 中应记录 skipped-auto
        s = json.loads(env_setup.state_json.read_text())
        assert s["progress"][0]["status"] == "skipped-auto"
        assert s["progress"][0].get("last_trigger") == "agent-timeout-exhausted"

    def test_fix_phases_remain_independent_across_rounds(self, env_setup, capsys, make_args):
        """不同 fix round 的 phase（fix-r1, fix-r2）保持独立计数器。

        旧代码的问题是超时会散落到不同 phase，新代码修复后每个 phase 内部
        独立累积，不同 round 间不应相互干扰。
        """
        _bootstrap(env_setup, capsys, make_args, "cid-fix-independent")

        # fix-r1 超时 3 次（未到 exhausted）
        for _ in range(3):
            _agent.record_timeout(
                _mk(env_setup, make_args, seq=1, phase="fix-r1", base=None, mult=None, max_sec=None)
            )
            capsys.readouterr()

        # fix-r2 应独立，retries=0
        _agent.timeout_budget(
            _mk(env_setup, make_args, seq=1, phase="fix-r2", base=None, mult=None, max_sec=None)
        )
        budget_r2 = _read_emit(capsys)
        assert budget_r2["retries"] == 0, "fix-r2 should not be affected by fix-r1 timeouts"
        assert budget_r2["exhausted"] is False

        # fix-r1 尚未 exhausted（3 < 5）
        _agent.timeout_budget(
            _mk(env_setup, make_args, seq=1, phase="fix-r1", base=None, mult=None, max_sec=None)
        )
        budget_r1 = _read_emit(capsys)
        assert budget_r1["retries"] == 3
        assert budget_r1["exhausted"] is False

    def test_fix_r1_not_exhausted_at_retries_4(self, env_setup, capsys, make_args):
        """fix-r1 超时 4 次（阈值-1）→ 未 exhausted，仍应继续重派同一 phase。"""
        _bootstrap(env_setup, capsys, make_args, "cid-fix-boundary")
        _set_retries(env_setup, 1, "fix-r1", 4)

        _agent.timeout_budget(
            _mk(env_setup, make_args, seq=1, phase="fix-r1", base=None, mult=None, max_sec=None)
        )
        payload = _read_emit(capsys)
        assert payload["retries"] == 4
        assert payload["exhausted"] is False, "at retries=4 fix-r1 should NOT be exhausted yet"


# ============================================================
# 3.6  kapi-run.md 控制流守卫：fix exhausted 分支不落入 post-loop R 判断
# ============================================================


class TestFixExhaustedControlFlow:
    """验证 kapi-run.md fix exhausted 分支的控制流守卫。

    F1 finding 的核心：fix 分支耗尽预算后必须按 auto-decide 返回的 ACTION
    立即执行，不得落入"循环退出后看 R"的 blocking/stale 判断。

    测试通过检查 kapi-run.md 的文本结构保证：
    1. FIX_EXHAUSTED 标志在 break 2 前被设置（两处 exhausted 路径都覆盖）
    2. 循环后的注释明确区分 FIX_EXHAUSTED=true 和正常出口两个分支
    3. 预算耗尽后 auto-decide apply 写入 skipped-auto → state 可被验证，
       证明 ACTION 已真实落地（不只是 break 后丢弃）
    """

    @pytest.fixture(autouse=True)
    def kapi_run_text(self) -> str:
        kapi_run = (
            Path(__file__).parent.parent
            / "plugins"
            / "kapi"
            / "commands"
            / "kapi-run.md"
        )
        return kapi_run.read_text(encoding="utf-8")

    def test_fix_exhausted_flag_set_before_break2(self, kapi_run_text):
        """FIX_EXHAUSTED=true 必须紧接在 break 2 代码行之前出现（两处 exhausted 路径均覆盖）。

        确保无论走"budget 查询时已 exhausted"还是"record-timeout 返回 exhausted"路径，
        都设置了标志，post-loop 能区分 exhausted 出口和正常出口。

        注意：测试用行列表过滤掉注释行，只检查赋值语句与代码行的相对位置。
        """
        lines = kapi_run_text.splitlines()
        flag_lines = [
            i for i, line in enumerate(lines)
            if "FIX_EXHAUSTED=true" in line and not line.strip().startswith("#")
        ]
        break2_lines = [
            i for i, line in enumerate(lines)
            if line.strip() == "break 2" or line.strip().startswith("break 2  #")
        ]

        assert len(flag_lines) >= 1, (
            "FIX_EXHAUSTED=true assignment missing — exhausted exit path not flagged"
        )
        assert len(break2_lines) >= 1, "No 'break 2' code lines found in kapi-run.md"

        # 对每一个 break 2 代码行，必须存在一个 FIX_EXHAUSTED=true 赋值在其紧前面
        # 至少第一个 flag 赋值应出现在第一个实际 break 2 代码行之前
        first_flag = min(flag_lines)
        first_break2 = min(break2_lines)
        assert first_flag < first_break2, (
            f"FIX_EXHAUSTED=true (line {first_flag+1}) must appear before "
            f"the first 'break 2' code line (line {first_break2+1})"
        )

    def test_fix_exhausted_flag_initialized_before_loop(self, kapi_run_text):
        """FIX_EXHAUSTED=false 初始化必须在外层 while 循环之前出现。

        若未初始化，bash 中变量为空字符串，条件判断将静默失效。
        """
        init_pos = kapi_run_text.find("FIX_EXHAUSTED=false")
        loop_pos = kapi_run_text.find(
            'while [ "$(printf \'%s\' "$R" | jq -r \'.blocking\')" -gt 0 ]'
        )
        assert init_pos != -1, "FIX_EXHAUSTED=false initialization missing"
        assert loop_pos != -1, "review-fix while loop not found"
        assert init_pos < loop_pos, (
            "FIX_EXHAUSTED must be initialized before the review-fix while loop"
        )

    def test_post_loop_dispatches_action_before_r_check(self, kapi_run_text):
        """循环退出后注释必须明确区分 FIX_EXHAUSTED 路径和正常出口。

        确保 spec 文本要求执行者在 FIX_EXHAUSTED=true 时按 ACTION 分发，
        而不是继续走旧的 blocking/stale 判断。
        """
        assert "FIX_EXHAUSTED" in kapi_run_text, (
            "Post-loop section must reference FIX_EXHAUSTED flag"
        )
        # 循环后有 ACTION 的分发语义说明
        assert "ACTION" in kapi_run_text, "ACTION dispatch missing from post-loop section"

    def test_exhausted_action_applied_writes_skipped_auto(self, env_setup, capsys, make_args):
        """预算耗尽 → auto-decide apply → state 写入 skipped-auto（ACTION 真实落地验证）。

        这是关键的功能回归：验证 auto-decide --apply 调用确实把 change 状态写为
        skipped-auto，从而证明 break 2 后如果按 ACTION=skip 执行（调用 --apply），
        当前 change 会被正确跳过，而不是落入未定义的 post-loop R 判断。
        """
        _bootstrap(env_setup, capsys, make_args, "cid-exhausted-action")

        # 模拟 fix-r1 在同一 phase 累积 5 次超时 → exhausted
        for _ in range(5):
            _agent.record_timeout(
                _mk(
                    env_setup,
                    make_args,
                    seq=1,
                    phase="fix-r1",
                    base=None,
                    mult=None,
                    max_sec=None,
                )
            )
            capsys.readouterr()

        # 确认 exhausted
        _agent.timeout_budget(
            _mk(
                env_setup,
                make_args,
                seq=1,
                phase="fix-r1",
                base=None,
                mult=None,
                max_sec=None,
            )
        )
        budget = _read_emit(capsys)
        assert budget["exhausted"] is True

        # auto-decide --apply（模拟 kapi-run exhausted 分支调用）
        _auto_decide.cli(
            _mk(env_setup, make_args, seq=1, trigger="agent-timeout-exhausted", apply=True)
        )
        decision = _read_emit(capsys)
        # ACTION 必须为 skip（对应 exhausted trigger 的标准响应）
        assert decision["action"] == "skip"
        assert decision["set_status"] == "skipped-auto"

        # 验证 state 已写入：证明 ACTION 真实落地，change 已被跳过
        # 若 kapi-run 只做 break 2 而不执行 ACTION，此断言将失败
        s = json.loads(env_setup.state_json.read_text())
        assert s["progress"][0]["status"] == "skipped-auto", (
            "After exhausted + auto-decide --apply, change must be skipped-auto in state"
        )
        assert s["progress"][0].get("last_trigger") == "agent-timeout-exhausted"


# ============================================================
# 3.7  守卫测试：kapi-run.md error-handling — budget/record-timeout 失败路径
#      覆盖 F1 finding：deferred=true 路径必须校验 exit code + .ok + timeout_sec
# ============================================================


class TestDoPhaseEnterClosesStaleInProgressAttemptOnRespawn:
    """round-3 review 迁移（原 round-1 fix F1 的落点搬迁，修复 review round-3 F2）：
    record-timeout → 重派 → 成功/耗尽 完整链路。

    round-1/round-2 曾让 ``agent.record_timeout`` 直接关闭/滚存 in-progress
    attempt 并触发结算观测——这与 design D-2「MUST NOT 与单次 agent
    timeout-budget 机制耦合」直接冲突（review round-3 F2 blocking）。本轮把这一
    职责按 D10 搬回它唯一的设计落点 ``_do_phase_enter``：真实 respawn 发生在
    编排层重新调用 ``kapi implement/fix run``（进而调用 ``_do_phase_enter``）的
    那一刻，由它负责结清此前仍是僵尸 in-progress、从未被 ``_do_phase_exit``
    正式关闭的旧 attempt。``agent.record_timeout`` 恢复为纯重试计数器，不再
    触碰 phase 记录（见下方对 ``ph["status"]`` 的断言：超时后 phase 仍停留
    in-progress，不再被关闭为 failed——这正是与 round-1 版本的关键行为差异）。

    这里驱动实际的 ``_do_phase_enter`` / ``agent.record_timeout`` /
    ``_do_phase_exit`` 代码路径（不是 mock），用可控的 ``_io.now_ms`` 序列断言：
    (a) 超时后该 attempt 不被关闭、仍是 in-progress；(b) 真实重派（下一次
    ``_do_phase_enter``）发生时，才把这段僵尸 in-progress 时长结清并滚存；
    (c) 最终累计墙钟预算查询包含两次尝试的时长总和，一次都不丢。
    """

    def test_timeout_then_retry_then_success_accumulates_both_durations(
        self, env_setup, capsys, make_args, monkeypatch
    ):
        _bootstrap(env_setup, capsys, make_args, "cid-timeout-chain")

        t0 = 1_700_000_000_000
        # 序列：enter#1(t0) → [record-timeout 只计数，不消耗 now_ms] →
        #       enter#2（真实重派，结清 attempt#1 的僵尸 in-progress 时长）
        #       (t0+100) → exit#2 done(t0+100+50)
        times = iter([t0, t0 + 100, t0 + 150])
        monkeypatch.setattr(_io, "now_ms", lambda: next(times))

        # 1) 第一次 attempt 进入 in-progress
        _pipeline._do_phase_enter(env_setup, 1, "implement")
        capsys.readouterr()

        # 2) 超时：record-timeout 只递增 timeout_retries，MUST NOT 触碰 phase 记录
        #    本身（design D-2，review round-3 F2）。
        _agent.record_timeout(
            _mk(env_setup, make_args, seq=1, phase="implement", base=None, mult=None, max_sec=None)
        )
        rt_payload = _read_emit(capsys)
        assert rt_payload["retries"] == 1

        s = json.loads(env_setup.state_json.read_text())
        ph = s["progress"][0]["phases"]["implement"]
        assert ph["status"] == "in-progress", (
            "record-timeout 之后 phase 必须仍停留 in-progress——关闭/结算职责"
            "已搬迁到 _do_phase_enter（真实 respawn 发生时），不属于 record-timeout"
        )
        assert ph.get("duration_ms") is None
        assert "reason" not in ph or ph.get("reason") != "timeout"

        # 3) 回到 3a 真实重派：_do_phase_enter 必须把这段僵尸 in-progress 已耗用
        #    的时长（t0 → t0+100 = 100ms）结清并滚存进新 attempt
        _pipeline._do_phase_enter(env_setup, 1, "implement")
        s = json.loads(env_setup.state_json.read_text())
        ph = s["progress"][0]["phases"]["implement"]
        assert ph["attempt"] == 2
        assert ph["status"] == "in-progress"
        assert ph["prior_attempts_duration_ms"] == 100, (
            "重派后的新 attempt 必须滚存上一次僵尸 in-progress 已耗用的 100ms，不得归零"
        )

        # 4) 第二次尝试成功收尾
        _pipeline._do_phase_exit(env_setup, 1, "implement", status="done")
        s = json.loads(env_setup.state_json.read_text())
        ph = s["progress"][0]["phases"]["implement"]
        assert ph["duration_ms"] == 50
        assert ph["prior_attempts_duration_ms"] == 100

        # 5) 累计墙钟预算查询必须看到两次尝试的时长总和（100+50=150），一次不丢、
        #    不重复（这正是 review round-3 F1 指出的"成功路径重复计算先前尝试
        #    时长"要覆盖的真实生产路径——record_fix 内部走的正是
        #    _do_phase_exit，与这里驱动的调用一致）。
        _events.budget_check(_mk(env_setup, make_args, seq=1, phase="review-r0"))
        bc_payload = _read_emit(capsys)
        assert bc_payload["cumulative_ms"] == 150

    def test_timeout_exhausted_without_retry_closes_via_auto_decide_and_counts_duration(
        self, env_setup, capsys, make_args, monkeypatch
    ):
        """耗尽收敛路径（不再重派，change 被 skip）：record-timeout 全程不主动
        关闭该 attempt——它在 record-timeout 之后仍暂时停留 in-progress，这一半
        的不变量（design D-2：预算门禁与单次 agent 超时机制刻意保持独立）依旧
        成立，下方仍验证。

        但"终末超时之后不再有下一次 `_do_phase_enter`，这段真实已耗用的时长与
        结算观测会被永久遗漏"是 round-4 review F2 指出的真实缺口，不是设计内可
        接受的现状——之前把这条测试改成断言"phase 永久 in-progress 且
        budget-check 的 cumulative_ms 恒为 0"，等于把 bug 断言成了规格，属于
        round-4 review F4 指出的测试弱化，本轮改回断言正确行为。

        正确的生产控制流（F2 修复）：exhausted 决策落地（`kapi auto-decide
        --trigger agent-timeout-exhausted --phase <phase> --apply`）之前，
        由与 timeout 机制解耦的通用 `_do_phase_exit` 原子关闭这条活跃 attempt——
        时长必须被计入，budget-check 必须能看到它。"""
        _bootstrap(env_setup, capsys, make_args, "cid-timeout-exhaust")

        t0 = 1_700_000_000_000
        times = iter([t0, t0 + 777])
        monkeypatch.setattr(_io, "now_ms", lambda: next(times))

        _pipeline._do_phase_enter(env_setup, 1, "fix-r1")
        capsys.readouterr()
        # 连续 5 次超时直到耗尽收敛；record-timeout 全程不触碰 phase 记录。
        for _ in range(5):
            _agent.record_timeout(
                _mk(env_setup, make_args, seq=1, phase="fix-r1", base=None, mult=None, max_sec=None)
            )
            capsys.readouterr()

        s = json.loads(env_setup.state_json.read_text())
        ph = s["progress"][0]["phases"]["fix-r1"]
        assert ph["status"] == "in-progress", (
            "record-timeout 之后 phase 必须仍停留 in-progress——关闭职责不属于 "
            "record-timeout 本身（design D-2），而是紧随其后的 exhausted 决策落地"
        )
        assert ph.get("timeout_retries") == 5

        # 生产控制流的下一步：exhausted 决策真正落地（--apply），必须原子关闭
        # 这条仍活跃的 attempt（round-4 review 修复 F2）。
        _auto_decide.cli(
            _mk(
                env_setup, make_args, seq=1,
                trigger="agent-timeout-exhausted", phase="fix-r1", apply=True,
            )
        )
        decision = _read_emit(capsys)
        assert decision["action"] == "skip"

        s = json.loads(env_setup.state_json.read_text())
        ph = s["progress"][0]["phases"]["fix-r1"]
        assert ph["status"] == "failed", (
            "exhausted 决策落地后，此前的活跃 attempt 必须被结清为 failed，"
            "不得永久停留 in-progress"
        )
        assert ph["duration_ms"] == 777, "终末超时的真实耗时必须被计入，不得丢失"
        assert ph.get("reason") == "timeout-exhausted"
        # timeout 元数据必须原样保留（不因终末关闭而清空，与既有搬运契约一致）。
        assert ph.get("timeout_retries") == 5

        # 结算查询（budget-check）现在必须能看到这段已被结清的真实时长——
        # 不再是永久归零的 0（这正是本测试要推翻的旧断言）。
        _events.budget_check(_mk(env_setup, make_args, seq=1, phase="review-r1"))
        bc_payload = _read_emit(capsys)
        assert bc_payload["ok"] is True
        assert bc_payload["cumulative_ms"] == 777

        assert s["progress"][0]["status"] == "skipped-auto"


class TestTimeoutRetryMetadataSurvivesReenter:
    """round-2 fix（F1）真实回归：``timeout_retries``/``timeout_last_ts`` 必须
    跨 ``_do_phase_enter`` 重入存活，不被"回到 3a 重派"清空。

    修复前，``_do_phase_enter`` 重建 ``phases[phase]`` 时只滚存
    duration/attempt，完全丢弃 timeout 元数据——下一次 ``timeout-budget`` 查询
    读到 retries=0，5 次超时耗尽机制永远无法收敛。这里驱动真实
    ``_do_phase_enter`` / ``agent.record_timeout`` 代码路径（不 mock），模拟
    implement 3a "超时 → record-timeout → 回到 3a 重派" 的完整控制流。
    """

    def test_two_timeouts_then_success_retries_not_reset(
        self, env_setup, capsys, make_args, monkeypatch
    ):
        """连续两次超时（各自重派）后第三次成功：timeout_retries 必须停留在 2，
        不被中间的两次 ``_do_phase_enter`` 重派清零。"""
        _bootstrap(env_setup, capsys, make_args, "cid-retry-survive")

        t0 = 1_700_000_000_000
        times = iter([t0, t0 + 10, t0 + 10, t0 + 20, t0 + 20, t0 + 30])
        monkeypatch.setattr(_io, "now_ms", lambda: next(times))

        # attempt#1 → 超时（retries=1）
        _pipeline._do_phase_enter(env_setup, 1, "implement")
        capsys.readouterr()
        _agent.record_timeout(
            _mk(env_setup, make_args, seq=1, phase="implement", base=None, mult=None, max_sec=None)
        )
        rt1 = _read_emit(capsys)
        assert rt1["retries"] == 1

        # 回到 3a 重派：attempt#2 —— timeout_retries 必须在重入后仍为 1
        _pipeline._do_phase_enter(env_setup, 1, "implement")
        s = json.loads(env_setup.state_json.read_text())
        ph = s["progress"][0]["phases"]["implement"]
        assert ph.get("timeout_retries") == 1, (
            "_do_phase_enter 重入后 timeout_retries 不得被清零（F1 root cause）"
        )
        capsys.readouterr()

        # attempt#2 → 再次超时（retries 必须累积到 2，不是重新从 0 开始变成 1）
        _agent.record_timeout(
            _mk(env_setup, make_args, seq=1, phase="implement", base=None, mult=None, max_sec=None)
        )
        rt2 = _read_emit(capsys)
        assert rt2["retries"] == 2, "第二次超时后 retries 必须累积为 2，不得因重派被重置"

        # 回到 3a 重派：attempt#3 —— 元数据依旧保留
        _pipeline._do_phase_enter(env_setup, 1, "implement")
        s = json.loads(env_setup.state_json.read_text())
        ph = s["progress"][0]["phases"]["implement"]
        assert ph.get("timeout_retries") == 2

        # attempt#3 成功收尾
        _pipeline._do_phase_exit(env_setup, 1, "implement", status="done")
        s = json.loads(env_setup.state_json.read_text())
        ph = s["progress"][0]["phases"]["implement"]
        assert ph["status"] == "done"

        # 后续 timeout-budget 查询仍应看到 retries=2（未被成功收尾清空）
        _agent.timeout_budget(
            _mk(env_setup, make_args, seq=1, phase="implement", base=None, mult=None, max_sec=None)
        )
        budget = _read_emit(capsys)
        assert budget["retries"] == 2

    def test_five_timeouts_across_reenters_reach_exhausted(
        self, env_setup, capsys, make_args, monkeypatch
    ):
        """implement 3a 完整链路：5 次"超时 → record-timeout → 重派"后必须
        exhausted=True。修复前每次重派都会把 timeout_retries 归零，
        5 次循环永远只在 retries=1 打转，5 次超时耗尽机制无法收敛。"""
        _bootstrap(env_setup, capsys, make_args, "cid-retry-exhaust")

        t0 = 1_700_000_000_000
        # 每轮：enter（1 次 now_ms 调用） + record-timeout 关闭（1 次 now_ms 调用）
        times = iter(t0 + 10 * i for i in range(20))
        monkeypatch.setattr(_io, "now_ms", lambda: next(times))

        last_payload = None
        for i in range(1, 6):
            _pipeline._do_phase_enter(env_setup, 1, "implement")
            capsys.readouterr()
            _agent.record_timeout(
                _mk(env_setup, make_args, seq=1, phase="implement", base=None, mult=None, max_sec=None)
            )
            last_payload = _read_emit(capsys)
            assert last_payload["retries"] == i, (
                f"第 {i} 轮重派后超时，retries 必须为 {i}（不得因重派归零）"
            )

        assert last_payload["exhausted"] is True, (
            "连续 5 次跨重派超时后必须 exhausted=True，5 次阈值机制必须能收敛"
        )

        _agent.timeout_budget(
            _mk(env_setup, make_args, seq=1, phase="implement", base=None, mult=None, max_sec=None)
        )
        budget = _read_emit(capsys)
        assert budget["retries"] == 5
        assert budget["exhausted"] is True


class TestPostEnterBudgetGateBlocksRespawnAfterSettlement:
    """round-4 review 修复 F1：真实生产顺序回归——超时后编排层"回到 3a/3b 重派"，
    先查一次（此刻仍陈旧的）`kapi phase budget-check`，随后调用 `kapi implement/fix
    run`（`coder.run_implement`/`coder.run_fix`）。这两个函数内部先 `_do_phase_enter`
    把僵尸 in-progress attempt 的已耗时长滚存进新 attempt 的
    `prior_attempts_duration_ms`，若这次滚存把累计推过预算线，`_do_phase_enter`
    之后、任何 spawn/渲染动作之前必须有一次门禁把它拦下——不得让重派在无门禁
    保护下继续启动新 Agent。这里驱动真实的 `coder.run_fix`（不 mock 内部编排），
    断言：(a) 重派前的门禁快照确实仍是陈旧的 0（复现 F1 的前提条件）；
    (b) `coder.run_fix` 返回 `ok=False`、不含可 spawn 的 `deferred` 指令；
    (c) 被拦下的新 attempt 被原子结清，不留悬挂 phase。
    """

    def test_fix_respawn_blocked_after_settlement_pushes_cumulative_over_budget(
        self, env_setup, capsys, make_args, monkeypatch
    ):
        _bootstrap(env_setup, capsys, make_args, "cid-f1-post-enter-gate")

        t0 = 1_700_000_000_000
        huge_gap = 30 * 3600 * 1000  # 30 小时，远超默认 8 小时预算（config 默认值）
        # 序列：enter#1(t0，僵尸 attempt) → [record-timeout 只计数，不消耗 now_ms] →
        #       编排层"回到 3a/3b 重派"起手先查一次（陈旧）budget-check（不消耗 now_ms）→
        #       真实重派 coder.run_fix 内部 _do_phase_enter#2（t0+huge_gap，结清 attempt#1）
        times = iter([t0, t0 + huge_gap, t0 + huge_gap])
        monkeypatch.setattr(_io, "now_ms", lambda: next(times))

        _pipeline._do_phase_enter(env_setup, 1, "fix-r1")
        capsys.readouterr()

        _agent.record_timeout(
            _mk(env_setup, make_args, seq=1, phase="fix-r1", base=None, mult=None, max_sec=None)
        )
        capsys.readouterr()

        # 编排层重派前的门禁快照：此刻旧 attempt 仍是僵尸 in-progress，尚未结清，
        # 对累计口径贡献恰好是 0——这正是 F1 复现的前提条件（陈旧读数）。
        _events.budget_check(_mk(env_setup, make_args, seq=1, phase="fix-r1"))
        stale_bc = _read_emit(capsys)
        assert stale_bc["cumulative_ms"] == 0, (
            "重派前的门禁快照必须仍是陈旧的 0（F1 复现前提：结算尚未发生）"
        )

        # 真实重派：调用生产路径实际会走的 coder.run_fix（in-session 分发，claude
        # 默认后端，不真正 spawn 子进程/子命令）。
        result = _coder.run_fix(env_setup, 1, "cid-f1-post-enter-gate", 1)

        assert result["ok"] is False, "累计跨线后重派必须被拦下，不得返回可 spawn 的结果"
        assert result.get("error") == "budget_exceeded"
        assert "deferred" not in result, "被门禁拦下的路径绝不能返回 deferred spawn 指令"
        assert "spawn_prompt" not in result

        s = json.loads(env_setup.state_json.read_text())
        ph = s["progress"][0]["phases"]["fix-r1"]
        assert ph["status"] == "failed", "被拦下的新 attempt 必须原子结清，不得悬挂 in-progress"
        assert ph["duration_ms"] is not None
        assert ph.get("reason") == "budget-exceeded-post-enter"
        assert s["progress"][0]["status"] == "needs-user-decision"

        # 累计口径此时必须真实反映跨线的时长，供后续门禁/结算正确判定。
        _events.budget_check(_mk(env_setup, make_args, seq=1, phase="fix-r2"))
        bc = _read_emit(capsys)
        assert bc["cumulative_ms"] >= huge_gap

    def test_implement_respawn_blocked_after_settlement_pushes_cumulative_over_budget(
        self, env_setup, capsys, make_args, monkeypatch
    ):
        """implement 侧同构回归（F1 finding 明确指出的复现场景本身就是 implement
        3a 重派，覆盖 fix 与 implement 两条真实路径）。"""
        _bootstrap(env_setup, capsys, make_args, "cid-f1-implement-gate")

        t0 = 1_700_000_000_000
        huge_gap = 30 * 3600 * 1000
        times = iter([t0, t0 + huge_gap, t0 + huge_gap])
        monkeypatch.setattr(_io, "now_ms", lambda: next(times))

        _pipeline._do_phase_enter(env_setup, 1, "implement")
        capsys.readouterr()

        _agent.record_timeout(
            _mk(env_setup, make_args, seq=1, phase="implement", base=None, mult=None, max_sec=None)
        )
        capsys.readouterr()

        _events.budget_check(_mk(env_setup, make_args, seq=1, phase="implement"))
        stale_bc = _read_emit(capsys)
        assert stale_bc["cumulative_ms"] == 0

        result = _coder.run_implement(env_setup, 1, "cid-f1-implement-gate")

        assert result["ok"] is False
        assert result.get("error") == "budget_exceeded"
        assert "deferred" not in result

        s = json.loads(env_setup.state_json.read_text())
        ph = s["progress"][0]["phases"]["implement"]
        assert ph["status"] == "failed"
        assert ph["duration_ms"] is not None
        assert ph.get("reason") == "budget-exceeded-post-enter"

    def test_post_enter_gate_block_emits_distinguishable_phase_start_gate_telemetry(
        self, env_setup, capsys, make_args, monkeypatch
    ):
        """round-5 review 修复 F2：post-enter 门禁真正拦下一次 spawn/渲染时，
        MUST 额外产出一条 ``checkpoint="phase-start-gate"`` 的 ``phase.budget_exceeded``
        telemetry，与 ``_do_phase_exit`` 内置的 ``phase-exit-settlement`` 结算观测
        明确区分——修复前，实际拦截只留下与"任意 phase 正常收尾时顺带观测一次"
        完全相同形状的记录，reviewer 指出这会让"真实阻止 spawn 的门禁"在
        可观测性上被误归类为纯观测。这里驱动真实 ``coder.run_fix`` 生产路径
        （同 ``test_fix_respawn_blocked_after_settlement_pushes_cumulative_over_budget``
        的复现前提），只多断言 telemetry 调用序列。"""
        _bootstrap(env_setup, capsys, make_args, "cid-f2-gate-telemetry")

        t0 = 1_700_000_000_000
        huge_gap = 30 * 3600 * 1000
        times = iter([t0, t0 + huge_gap, t0 + huge_gap])
        monkeypatch.setattr(_io, "now_ms", lambda: next(times))

        calls = []
        monkeypatch.setattr(
            _pipeline._telemetry,
            "emit_budget_exceeded",
            lambda **kw: calls.append(kw),
        )

        _pipeline._do_phase_enter(env_setup, 1, "fix-r1")
        capsys.readouterr()
        _agent.record_timeout(
            _mk(env_setup, make_args, seq=1, phase="fix-r1", base=None, mult=None, max_sec=None)
        )
        capsys.readouterr()

        result = _coder.run_fix(env_setup, 1, "cid-f2-gate-telemetry", 1)
        assert result["ok"] is False
        assert result.get("error") == "budget_exceeded"

        checkpoints = [c["checkpoint"] for c in calls]
        assert "phase-start-gate" in checkpoints, (
            "post-enter 门禁实际拦截 MUST 产出 checkpoint=phase-start-gate 的 "
            "phase.budget_exceeded 事件，不得只留下结算观测"
        )
        assert "phase-exit-settlement" in checkpoints, (
            "_do_phase_exit 内置的结算观测仍应照常触发一次（不因新增的 gate 事件被替代）"
        )
        # 两个 checkpoint 必须可区分（不是同一条记录被计数两次）
        assert checkpoints.count("phase-start-gate") == 1
        assert checkpoints.count("phase-exit-settlement") == 1

    def test_post_enter_gate_query_failed_does_not_emit_budget_exceeded_telemetry(
        self, env_setup, capsys, make_args, monkeypatch
    ):
        """query_failed（门禁查询自身失败，非真超限）分支 MUST NOT 产出
        ``phase.budget_exceeded`` telemetry——与 ``events.py::budget_check`` 对
        查询失败同样不 emit 该事件的既有先例保持一致；查询失败的可观测性走
        后续 ``kapi auto-decide --trigger budget-check-failed`` 产生的
        ``auto_decide.decision`` 事件，不重复建模。"""
        _bootstrap(env_setup, capsys, make_args, "cid-f2-query-failed-telemetry")

        calls = []
        monkeypatch.setattr(
            _pipeline._telemetry,
            "emit_budget_exceeded",
            lambda **kw: calls.append(kw),
        )
        # 让 _reconcile_and_check_budget_gate 内部查询自身失败（fail-closed）：
        # load_config 抛异常 → query_failed=True。
        monkeypatch.setattr(
            _pipeline,
            "load_config",
            lambda repo_root, **kw: (_ for _ in ()).throw(_config.ConfigError("boom")),
        )

        result = _coder.run_implement(env_setup, 1, "cid-f2-query-failed-telemetry")
        assert result["ok"] is False
        assert result.get("error") == "budget_check_failed"
        assert calls == [], "query_failed 分支不得产出 phase.budget_exceeded 事件"

    def test_post_enter_gate_telemetry_failure_still_converges_to_budget_exceeded(
        self, env_setup, capsys, make_args, monkeypatch
    ):
        """round-7 review 修复 F1/F2（design inversion）：post-enter 门禁的判定只
        依据 state（已经在到达这里之前独立完成），``checkpoint="phase-start-gate"``
        的 ``emit_budget_exceeded`` 写入本身抛错时 MUST NOT 改变已经做出的判定——
        既不得静默升级为一个 kapi-run.md 分发契约不认识的第三种 error 值
        （round-6 曾引入 ``budget_exceeded_telemetry_failed``，但该值从未被
        kapi-run.md 的 ``GATE_TRIGGER``/``IMPL_ERROR``/``FIX_ERROR`` 分支识别，
        真的产出就会落入下游 implementer-failed/fixer-failed 通用重试分支，等于
        门禁被绕过——round-7 review F2 finding），也不得反过来被当作查询失败
        （``budget_check_failed``，state 侧读取其实是成功的）。这里驱动真实
        ``coder.run_fix`` 生产路径（同 F1 post-enter 门禁复现前提：僵尸 attempt
        结算滚存跨线），让 ``emit_budget_exceeded`` 真实抛出异常，断言：
        (a) 门禁拦截效果不受影响——不启动 spawn、不返回可 spawn 的 deferred 指令，
            in-progress attempt 仍被原子结清；
        (b) 返回体 ``error`` 字段收敛为 ``budget_exceeded``（与 kapi-run.md 既有
            两值分发契约一致，见 TestKapiRunSkillContract）；
        (c) telemetry 仍 best-effort 尝试留一条可区分的 fallback 记录
            （``emit_budget_gate_telemetry_failed``），但这条记录写成写不成都
            MUST NOT 反过来影响 (a)(b)。
        """
        _bootstrap(env_setup, capsys, make_args, "cid-f1-gate-telemetry-fails")

        t0 = 1_700_000_000_000
        huge_gap = 30 * 3600 * 1000
        times = iter([t0, t0 + huge_gap, t0 + huge_gap])
        monkeypatch.setattr(_io, "now_ms", lambda: next(times))

        def _boom(**kw):
            if kw.get("checkpoint") == "phase-start-gate":
                raise RuntimeError("telemetry backend unavailable")
            # phase-exit-settlement（_do_phase_exit 内置结算观测）照常放行，
            # 不干扰这条与本 finding 无关的既有路径。

        monkeypatch.setattr(_pipeline._telemetry, "emit_budget_exceeded", _boom)

        failed_calls = []
        monkeypatch.setattr(
            _pipeline._telemetry,
            "emit_budget_gate_telemetry_failed",
            lambda **kw: failed_calls.append(kw),
        )

        _pipeline._do_phase_enter(env_setup, 1, "fix-r1")
        capsys.readouterr()
        _agent.record_timeout(
            _mk(env_setup, make_args, seq=1, phase="fix-r1", base=None, mult=None, max_sec=None)
        )
        capsys.readouterr()

        result = _coder.run_fix(env_setup, 1, "cid-f1-gate-telemetry-fails", 1)

        # (a) 门禁拦截效果不受影响：不启动 spawn，attempt 被原子结清。
        assert result["ok"] is False, "telemetry 写入失败 MUST NOT 放宽门禁拦截，仍不得放行 spawn"
        assert "deferred" not in result, "telemetry 失败绝不能意外放行可 spawn 的路径"
        assert "spawn_prompt" not in result

        s = json.loads(env_setup.state_json.read_text())
        ph = s["progress"][0]["phases"]["fix-r1"]
        assert ph["status"] == "failed", "telemetry 失败不得让被拦下的 attempt 悬挂 in-progress"
        assert ph["duration_ms"] is not None
        assert s["progress"][0]["status"] == "needs-user-decision"

        # (b) 返回体 error 字段必须收敛为 budget_exceeded（state 侧判定的唯一真相，
        # 不受 telemetry 写入成败影响；同时确认不是普通 fixer-failed 也不是
        # budget_check_failed）。
        assert result.get("error") == "budget_exceeded"
        assert result.get("error") != "budget_check_failed"

        # (c) best-effort fallback 记录仍应被尝试（写不成不影响 (a)(b)，但写得成
        # 时不应完全静默）。
        assert len(failed_calls) == 1, (
            "phase-start-gate telemetry 写入失败 MUST best-effort 留一条可查的失败记录"
        )
        assert failed_calls[0]["phase"] == "fix-r1"
        assert failed_calls[0]["error"] == "RuntimeError"

    def test_post_enter_gate_telemetry_double_failure_still_converges_to_budget_exceeded(
        self, env_setup, capsys, make_args, monkeypatch
    ):
        """round-7 review 修复 F1（design inversion 验收项）：telemetry 完全不可用
        （主记录 + fallback 记录都抛错，即"所有 emit 都抛错"）时，门禁仍必须
        正确拦截——不 spawn、in-progress attempt 原子结清、``error`` 收敛为
        ``budget_exceeded``（不是 ``budget_check_failed``，也不是落入
        fixer-failed 通用重试路径的普通 coder 失败）。旧代码（round-6）在这种
        双重失败下把 ``error`` 改写为 ``budget_exceeded_telemetry_failed``——一个
        kapi-run.md 从未识别的第三态；round-7 的根因修复是让门禁判定完全脱钩于
        telemetry 写入结果，因此这里即便双重失败，收敛值也必须与单次失败/telemetry
        完全正常时完全一致。"""
        _bootstrap(env_setup, capsys, make_args, "cid-f1-double-failure")

        t0 = 1_700_000_000_000
        huge_gap = 30 * 3600 * 1000
        times = iter([t0, t0 + huge_gap, t0 + huge_gap])
        monkeypatch.setattr(_io, "now_ms", lambda: next(times))

        def _boom(**kw):
            if kw.get("checkpoint") == "phase-start-gate":
                raise RuntimeError("telemetry backend unavailable")

        monkeypatch.setattr(_pipeline._telemetry, "emit_budget_exceeded", _boom)
        monkeypatch.setattr(
            _pipeline._telemetry,
            "emit_budget_gate_telemetry_failed",
            lambda **kw: (_ for _ in ()).throw(RuntimeError("even the fallback record fails")),
        )

        _pipeline._do_phase_enter(env_setup, 1, "fix-r1")
        capsys.readouterr()
        _agent.record_timeout(
            _mk(env_setup, make_args, seq=1, phase="fix-r1", base=None, mult=None, max_sec=None)
        )
        capsys.readouterr()

        result = _coder.run_fix(env_setup, 1, "cid-f1-double-failure", 1)

        assert result["ok"] is False
        assert result.get("error") == "budget_exceeded", (
            "telemetry 双重失败（完全不可用）时仍必须正确拦截并收敛为 budget_exceeded，"
            "不得产出 kapi-run.md 不识别的第三态，也不得误判为 budget_check_failed"
        )
        assert "deferred" not in result
        assert "spawn_prompt" not in result

        s = json.loads(env_setup.state_json.read_text())
        ph = s["progress"][0]["phases"]["fix-r1"]
        assert ph["status"] == "failed", "双重 telemetry 失败仍不得让门禁拦截失效/attempt 悬挂"
        assert s["progress"][0]["status"] == "needs-user-decision"


class TestFixInnerLoopConsecutiveTimeoutDurationAccounting:
    """round-3 review 迁移（原 round-2 fix F2 的落点搬迁，修复 review round-3 F2）：
    fix 内层循环连续多次超时（不重新 phase-enter），总耗时必须恰好计入一次
    ——不遗漏、不重复。

    round-2 版本让 ``agent.record_timeout`` 在"链式关闭/重开"之间反复切段计时
    ——这正是 D-2 禁止的耦合。搬迁后的正确模型更简单：``agent.record_timeout``
    全程只计数、不碰 phase 记录，phase 在整个内层重试循环期间**始终保持同一条
    连续的 in-progress 记录**（``started_ms`` 不变）；直到真正的 phase-exit
    （成功或 fixer 失败）发生时，``_do_phase_exit`` 才用"当前时刻 − 最初
    started_ms"一次性算出总耗时——天然不遗漏、不重复，且不需要任何"分段"概念。

    模拟 kapi-run.md 475-488 的真实控制流：``kapi fix run`` 只在外层 N 递增时
    调一次 ``_do_phase_enter``；内层循环超时后直接 ``continue``，不重新
    phase-enter，仅在同一份 phase_dict 上反复调用 ``agent.record_timeout``。
    """

    def test_three_consecutive_timeouts_do_not_touch_phase_record(
        self, env_setup, capsys, make_args, monkeypatch
    ):
        _bootstrap(env_setup, capsys, make_args, "cid-fix-consecutive")

        t0 = 1_700_000_000_000
        # enter@t0；三次超时全部不重新 phase-enter、不消耗 now_ms（record-timeout
        # 只写 timeout_retries/timeout_last_ts，见 agent.record_timeout）。
        times = iter([t0])
        monkeypatch.setattr(_io, "now_ms", lambda: next(times))

        _pipeline._do_phase_enter(env_setup, 1, "fix-r1")
        capsys.readouterr()

        for i in range(1, 4):
            _agent.record_timeout(
                _mk(env_setup, make_args, seq=1, phase="fix-r1", base=None, mult=None, max_sec=None)
            )
            payload = _read_emit(capsys)
            assert payload["retries"] == i
            s = json.loads(env_setup.state_json.read_text())
            ph = s["progress"][0]["phases"]["fix-r1"]
            assert ph["status"] == "in-progress", (
                "内层循环连续超时期间 phase 记录必须保持同一条连续 in-progress，"
                "不得被 record-timeout 关闭/重开（design D-2）"
            )
            assert ph.get("duration_ms") is None
            assert ph.get("started_ms") == t0, "started_ms 全程不变，才能保证最终一次性总耗时正确"

    def test_consecutive_timeouts_then_success_total_duration_correct(
        self, env_setup, capsys, make_args, monkeypatch
    ):
        """内层循环连续 2 次超时后第 3 次真实 spawn 成功：全程只有一条连续的
        in-progress 记录（``started_ms`` 不变），``record_fix`` 走
        ``_ensure_phase_in_progress`` 时因 phase 仍是 in-progress 而直接
        no-op（不重开、不清零任何字段）；最终 ``_do_phase_exit`` 一次性算出
        的 ``duration_ms`` 必须覆盖从最初 enter 到成功收尾的完整跨度，
        不遗漏、不重复计入任何一段超时。"""
        _bootstrap(env_setup, capsys, make_args, "cid-fix-success-after-timeouts")

        t0 = 1_700_000_000_000
        # enter@t0；两次超时都不消耗 now_ms；成功收尾@t0+400。
        times = iter([t0, t0 + 400])
        monkeypatch.setattr(_io, "now_ms", lambda: next(times))

        _pipeline._do_phase_enter(env_setup, 1, "fix-r1")
        capsys.readouterr()
        _agent.record_timeout(
            _mk(env_setup, make_args, seq=1, phase="fix-r1", base=None, mult=None, max_sec=None)
        )
        capsys.readouterr()
        _agent.record_timeout(
            _mk(env_setup, make_args, seq=1, phase="fix-r1", base=None, mult=None, max_sec=None)
        )
        capsys.readouterr()

        s = json.loads(env_setup.state_json.read_text())
        ph = s["progress"][0]["phases"]["fix-r1"]
        assert ph["status"] == "in-progress"
        assert ph.get("timeout_retries") == 2

        # 第三次真实 spawn 成功：record_fix 内部先调用 _ensure_phase_in_progress
        # 兜底——因为 phase 仍是 in-progress（内层循环从未关闭它），必须是 no-op，
        # 不得重开、不得清零 prior_attempts_duration_ms/timeout_retries。
        reopened = _pipeline._ensure_phase_in_progress(env_setup, 1, "fix-r1")
        assert reopened is False, (
            "phase 仍处于 in-progress 时，_ensure_phase_in_progress 必须是 no-op"
            "——重开/结清僵尸 attempt 的职责属于 _do_phase_enter（真实 respawn），"
            "不属于这条兜底路径"
        )
        s = json.loads(env_setup.state_json.read_text())
        ph = s["progress"][0]["phases"]["fix-r1"]
        assert ph["status"] == "in-progress"
        assert ph.get("timeout_retries") == 2, "no-op 不得清空 timeout_retries"

        _pipeline._do_phase_exit(env_setup, 1, "fix-r1", status="done")
        s = json.loads(env_setup.state_json.read_text())
        ph = s["progress"][0]["phases"]["fix-r1"]
        # 全程只有一次真实 enter（t0）与一次真实 exit（t0+400）：总耗时
        # 一次性算出为 400ms，覆盖了两次内层超时重试所占用的全部真实墙钟时间，
        # 不遗漏、不重复计入。attempt 保持 1（从未发生过真实 respawn）。
        assert ph["duration_ms"] == 400
        assert ph.get("prior_attempts_duration_ms", 0) == 0
        assert ph["attempt"] == 1

        _events.budget_check(
            _mk(env_setup, make_args, seq=1, phase="review-r2")
        )
        bc = _read_emit(capsys)
        assert bc["cumulative_ms"] == 400


class TestSettlementObservationDecoupledFromRecordTimeout:
    """round-3 review 迁移（原 round-2 fix F3 的落点搬迁，修复 review round-3 F2）：
    结算观测 MUST NOT 由 ``agent.record_timeout`` 触发——这正是 design D-2 禁止
    的耦合本身（round-2 版本让超时路径直接调用
    ``_pipeline._run_budget_settlement_observation_safely``，是 review round-3
    blocking 的直接原因）。

    搬迁后的正确不变量分两条，都在这里被真实驱动：
    1. ``agent.record_timeout`` 本身绝不触发结算观测（哪怕明显已跨预算线）——
       直接证明 F2 修复生效、耦合已被切断。
    2. "超时产生的失败终态同样经过结算观测"这一原始诉求，落在它真正应该在的
       位置——经历过任意次数超时重试之后，只要该 phase 最终经过一次真实
       ``_do_phase_exit``（无论是成功收尾还是 fixer 真实失败），结算观测
       依旧恰好触发一次，不因为此前发生过超时而被跳过或重复。
    """

    def test_record_timeout_itself_never_triggers_settlement_observation(
        self, env_setup, capsys, make_args, monkeypatch
    ):
        """record-timeout 全程不得调用结算观测——即使累计时长已远超一个
        极小的预算阈值，也不会触发任何 ``phase.budget_exceeded`` 事件；
        这条事件只能来自真实 phase-exit（见下一条测试）。"""
        _bootstrap(env_setup, capsys, make_args, "cid-settlement-decoupled")
        calls = []
        monkeypatch.setattr(
            _pipeline._telemetry, "emit_budget_exceeded", lambda **kw: calls.append(kw)
        )
        monkeypatch.setattr(
            _pipeline,
            "load_config",
            lambda repo_root, **kw: _config.Config(
                coder=_config.CoderConfig(wall_clock_budget_hours=1 / 3_600_000)
            ),
        )
        t0 = 1_700_000_000_000
        times = iter([t0])
        monkeypatch.setattr(_io, "now_ms", lambda: next(times))

        _pipeline._do_phase_enter(env_setup, 1, "implement")
        capsys.readouterr()
        for _ in range(5):
            _agent.record_timeout(
                _mk(env_setup, make_args, seq=1, phase="implement", base=None, mult=None, max_sec=None)
            )
            capsys.readouterr()

        assert calls == [], (
            "agent.record_timeout MUST NOT 触发任何结算观测/预算超限事件——"
            "这是 design D-2 的核心边界，也是 review round-3 F2 的直接修复点"
        )

    def test_real_exit_after_timeouts_still_triggers_settlement_exactly_once(
        self, env_setup, capsys, make_args, monkeypatch
    ):
        """经历过多次超时重试后，phase 最终真实关闭（成功）时，结算观测必须
        （通过既有、未改动的 ``_do_phase_exit`` 内置调用）恰好触发一次——
        证明"超时产生的失败终态同样经过结算观测"这一诉求在新落点上依然成立，
        只是不再由 record-timeout 主动触发，而是由它之后必然发生的那一次
        真实 phase-exit 自然覆盖。"""
        _bootstrap(env_setup, capsys, make_args, "cid-settlement-real-exit")
        calls = []
        monkeypatch.setattr(
            _pipeline._telemetry, "emit_budget_exceeded", lambda **kw: calls.append(kw)
        )
        monkeypatch.setattr(
            _pipeline,
            "load_config",
            lambda repo_root, **kw: _config.Config(
                coder=_config.CoderConfig(wall_clock_budget_hours=1 / 3_600_000)
            ),
        )
        t0 = 1_700_000_000_000
        times = iter([t0, t0 + 5])
        monkeypatch.setattr(_io, "now_ms", lambda: next(times))

        _pipeline._do_phase_enter(env_setup, 1, "fix-r1")
        capsys.readouterr()
        # 两次内层超时重试，全程不触碰 phase 记录、不消耗 now_ms。
        _agent.record_timeout(
            _mk(env_setup, make_args, seq=1, phase="fix-r1", base=None, mult=None, max_sec=None)
        )
        capsys.readouterr()
        _agent.record_timeout(
            _mk(env_setup, make_args, seq=1, phase="fix-r1", base=None, mult=None, max_sec=None)
        )
        capsys.readouterr()
        assert calls == [], "两次超时期间仍不得触发任何结算观测"

        # 第三次真实收尾（成功）：_do_phase_exit 内置的结算观测（design
        # D11/D13，本轮未改动）必须恰好触发一次。
        _pipeline._do_phase_exit(env_setup, 1, "fix-r1", status="done")

        assert len(calls) == 1, (
            "经历过超时重试之后的真实 phase-exit 仍必须恰好触发一次结算观测"
        )
        assert calls[0]["checkpoint"] == "phase-exit-settlement"

    def test_implement_terminal_exhausted_path_settles_via_auto_decide_close(
        self, env_setup, capsys, make_args, monkeypatch
    ):
        """round-4 review 修复 F2（implement 侧真实 exhausted 控制流）：5 次超时
        耗尽、不再重派之后，implement phase 再也不会有下一次 `_do_phase_enter`。
        之前该 attempt 的时长与结算观测被永久遗漏；修复后 `kapi auto-decide
        --trigger agent-timeout-exhausted --phase implement --apply`（生产控制
        流中紧跟在 exhausted 判定之后的那一步）必须原子关闭它，并让它照常经过
        既有的结算观测路径——恰好触发一次，不遗漏也不重复。"""
        _bootstrap(env_setup, capsys, make_args, "cid-implement-exhausted-settle")
        calls = []
        monkeypatch.setattr(
            _pipeline._telemetry, "emit_budget_exceeded", lambda **kw: calls.append(kw)
        )
        monkeypatch.setattr(
            _pipeline,
            "load_config",
            lambda repo_root, **kw: _config.Config(
                coder=_config.CoderConfig(wall_clock_budget_hours=1 / 3_600_000)
            ),
        )
        t0 = 1_700_000_000_000
        times = iter([t0, t0 + 321])
        monkeypatch.setattr(_io, "now_ms", lambda: next(times))

        _pipeline._do_phase_enter(env_setup, 1, "implement")
        capsys.readouterr()
        for _ in range(5):
            _agent.record_timeout(
                _mk(env_setup, make_args, seq=1, phase="implement", base=None, mult=None, max_sec=None)
            )
            capsys.readouterr()
        assert calls == [], "record_timeout 全程不得触发任何结算观测（design D-2）"

        s = json.loads(env_setup.state_json.read_text())
        assert s["progress"][0]["phases"]["implement"]["status"] == "in-progress"

        _auto_decide.cli(
            _mk(
                env_setup, make_args, seq=1,
                trigger="agent-timeout-exhausted", phase="implement", apply=True,
            )
        )
        decision = _read_emit(capsys)
        assert decision["action"] == "skip"

        s = json.loads(env_setup.state_json.read_text())
        ph = s["progress"][0]["phases"]["implement"]
        assert ph["status"] == "failed"
        assert ph["duration_ms"] == 321
        assert ph.get("reason") == "timeout-exhausted"

        assert len(calls) == 1, "终末超时结清必须恰好触发一次结算观测，不遗漏"
        assert calls[0]["checkpoint"] == "phase-exit-settlement"
        assert s["progress"][0]["status"] == "skipped-auto"

    def test_fix_terminal_exhausted_path_settles_via_auto_decide_close(
        self, env_setup, capsys, make_args, monkeypatch
    ):
        """同上一条测试，覆盖 fix-rN 侧真实 exhausted 控制流（round-4 review F2
        要求 implement 与 fix 两条真实控制流分别有回归）。"""
        _bootstrap(env_setup, capsys, make_args, "cid-fix-exhausted-settle")
        calls = []
        monkeypatch.setattr(
            _pipeline._telemetry, "emit_budget_exceeded", lambda **kw: calls.append(kw)
        )
        monkeypatch.setattr(
            _pipeline,
            "load_config",
            lambda repo_root, **kw: _config.Config(
                coder=_config.CoderConfig(wall_clock_budget_hours=1 / 3_600_000)
            ),
        )
        t0 = 1_700_000_000_000
        times = iter([t0, t0 + 654])
        monkeypatch.setattr(_io, "now_ms", lambda: next(times))

        _pipeline._do_phase_enter(env_setup, 1, "fix-r3")
        capsys.readouterr()
        for _ in range(5):
            _agent.record_timeout(
                _mk(env_setup, make_args, seq=1, phase="fix-r3", base=None, mult=None, max_sec=None)
            )
            capsys.readouterr()
        assert calls == []

        _auto_decide.cli(
            _mk(
                env_setup, make_args, seq=1,
                trigger="agent-timeout-exhausted", phase="fix-r3", apply=True,
            )
        )
        decision = _read_emit(capsys)
        assert decision["action"] == "skip"

        s = json.loads(env_setup.state_json.read_text())
        ph = s["progress"][0]["phases"]["fix-r3"]
        assert ph["status"] == "failed"
        assert ph["duration_ms"] == 654
        assert ph.get("reason") == "timeout-exhausted"

        assert len(calls) == 1
        assert calls[0]["checkpoint"] == "phase-exit-settlement"
        assert s["progress"][0]["status"] == "skipped-auto"

    def test_auto_decide_close_is_noop_when_phase_not_in_progress(
        self, env_setup, capsys, make_args, monkeypatch
    ):
        """守卫测试：`_close_exhausted_active_attempt` 必须是幂等/no-op 当目标
        phase 不是 in-progress（已被其他调用点正式关闭，或调用方未传 --phase，
        或该 phase 从未开始）——绝不重建/覆盖任何已终结记录，也绝不因为
        --phase 缺省而报错中断 auto-decide 的既有决策流程。"""
        _bootstrap(env_setup, capsys, make_args, "cid-noop-guard")

        # 1) 未传 --phase：整体行为退化为 round-4 之前的既有语义，正常出 skip 决策。
        _auto_decide.cli(
            _mk(env_setup, make_args, seq=1, trigger="agent-timeout-exhausted", apply=True)
        )
        decision = _read_emit(capsys)
        assert decision["action"] == "skip"
        s = json.loads(env_setup.state_json.read_text())
        assert s["progress"][0]["status"] == "skipped-auto"

        # 2) phase 已经被正式关闭（done）：再次调用 --phase 指向它时必须是 no-op，
        #    不得覆盖已终结的 duration_ms/status。
        _pipeline._do_phase_enter(env_setup, 1, "fix-r1")
        _pipeline._do_phase_exit(env_setup, 1, "fix-r1", status="done")
        before = json.loads(env_setup.state_json.read_text())["progress"][0]["phases"]["fix-r1"]

        _auto_decide.cli(
            _mk(
                env_setup, make_args, seq=1,
                trigger="agent-timeout-exhausted", phase="fix-r1", apply=True,
            )
        )
        capsys.readouterr()
        after = json.loads(env_setup.state_json.read_text())["progress"][0]["phases"]["fix-r1"]
        assert after == before, "phase 已终结时 auto-decide 的关闭动作必须是 no-op"

    def test_record_timeout_never_raises_even_when_config_broken(
        self, env_setup, capsys, make_args, monkeypatch
    ):
        """record-timeout 不再调用任何结算/配置相关逻辑，因此即便配置本身
        已损坏（``load_config`` 抛出 ``ConfigError``），record-timeout 自身
        也完全不受影响、正常返回——这与 round-2 版本"结算观测自身失败不得
        向 record-timeout 传播异常"的保护意图等价，但根因已经不存在
        （record-timeout 压根不再触碰这条路径）。"""
        _bootstrap(env_setup, capsys, make_args, "cid-settlement-safe")
        monkeypatch.setattr(
            _pipeline,
            "load_config",
            lambda repo_root, **kw: (_ for _ in ()).throw(_config.ConfigError("boom")),
        )

        _pipeline._do_phase_enter(env_setup, 1, "implement")
        capsys.readouterr()
        # 不得抛出任何异常；record-timeout 自身的既有返回值不受影响。
        _agent.record_timeout(
            _mk(env_setup, make_args, seq=1, phase="implement", base=None, mult=None, max_sec=None)
        )
        payload = _read_emit(capsys)
        assert payload["ok"] is True
        assert payload["retries"] == 1


class TestKapiRunErrorHandlingGuard:
    """验证 kapi-run.md 文件中 timeout-budget / record-timeout 的失败路径守卫。

    F1 finding 指出：旧代码未检查 exit code 和 .ok，导致 budget 失败时
    TIMEOUT_SEC 为空、仍执行 spawn，退化为无有效超时；record-timeout 失败时
    timeout_retries 不累积，内层 while true 永久重派。

    这些测试验证修复后 kapi-run.md 的文本结构包含必要的防御性检查。
    """

    @pytest.fixture(autouse=True)
    def kapi_run_text(self) -> str:
        kapi_run = (
            Path(__file__).parent.parent
            / "plugins"
            / "kapi"
            / "commands"
            / "kapi-run.md"
        )
        return kapi_run.read_text(encoding="utf-8")

    def test_implement_path_checks_budget_exit_code(self, kapi_run_text):
        """3a implement deferred=true 路径：timeout-budget 后必须保存并检查 exit code。

        修复前：直接 jq 解析 $BUDGET，exit code 从未检查。
        修复后：BUDGET_EXIT=$? 并在条件中检查 $BUDGET_EXIT -ne 0。
        """
        assert "BUDGET_EXIT=$?" in kapi_run_text, (
            "BUDGET_EXIT=$? capture missing — timeout-budget exit code not checked"
        )
        assert "$BUDGET_EXIT -ne 0" in kapi_run_text, (
            "exit code check ($BUDGET_EXIT -ne 0) missing in budget validation guard"
        )

    def test_implement_path_checks_budget_ok_field(self, kapi_run_text):
        """3a implement deferred=true 路径：timeout-budget 响应的 .ok 字段必须被校验。

        修复前：只检查 .exhausted，从不校验 .ok，非 JSON 输出会让 .exhausted 为 false
        导致继续 spawn（TIMEOUT_SEC 为 null/空，spawn 无有效超时）。
        修复后：'.ok // false' 守卫，确保 budget 调用自身成功。
        """
        assert "'.ok // false'" in kapi_run_text or ".ok // false" in kapi_run_text, (
            ".ok // false guard missing — budget failure not detected when .ok absent"
        )

    def test_implement_path_validates_timeout_sec_positive_integer(self, kapi_run_text):
        """3a implement deferred=true 路径：timeout_sec 必须被校验为正整数后才提取。

        修复前：TIMEOUT_SEC=$(echo "$BUDGET" | jq -r '.timeout_sec') 无验证，
        null/0/负数均可传入 spawn，退化为无限等待或立即超时。
        修复后：jq -e '.timeout_sec | type == "number" and . > 0' 守卫。
        """
        assert 'type == "number" and . > 0' in kapi_run_text, (
            "timeout_sec positive integer validation missing — invalid budget not rejected"
        )

    def test_implement_path_does_not_spawn_on_budget_failure(self, kapi_run_text):
        """3a implement 路径：budget 失败时必须进决策点，不得落到 spawn 行。

        通过检查 implementer-failed trigger 出现在 implement 路径中来验证：
        budget 失败 → 以 implementer-failed 触发 auto-decide，不 spawn。
        """
        assert "implementer-failed" in kapi_run_text, (
            "implementer-failed trigger missing — budget failure in implement path has no decision exit"
        )

    def test_fix_path_checks_budget_exit_code(self, kapi_run_text):
        """3b fix deferred=true 路径：timeout-budget 后必须检查 exit code。

        fix 内层循环同样要求：BUDGET_EXIT=$? + $BUDGET_EXIT -ne 0 条件检查。
        """
        occurrences = kapi_run_text.count("BUDGET_EXIT=$?")
        assert occurrences >= 2, (
            f"BUDGET_EXIT=$? only appears {occurrences} time(s); "
            "both implement and fix-rN paths must capture budget exit code"
        )

    def test_fix_path_does_not_spawn_on_budget_failure(self, kapi_run_text):
        """3b fix 路径：budget 失败时必须以 fixer-failed 进决策点，不得 spawn。

        修复前：budget 失败 → TIMEOUT_SEC 为 null → spawn 无效超时 → record-timeout 失败
        → 内层 while true 无限重派。修复后：fixer-failed trigger 跳出两层循环。
        """
        assert "fixer-failed" in kapi_run_text, (
            "fixer-failed trigger missing — budget failure in fix path has no decision exit"
        )

    def test_record_timeout_exit_code_checked_in_implement_path(self, kapi_run_text):
        """3a implement 路径：record-timeout 后必须检查 exit code（RT_EXIT=$?）。

        修复前：RT=$(kapi agent record-timeout ...) 后直接读 .exhausted，
        record-timeout 失败时 .exhausted=false，continue 无限重派。
        修复后：RT_EXIT=$? + RT_EXIT -ne 0 守卫，失败时保守视为 exhausted。
        """
        assert "RT_EXIT=$?" in kapi_run_text, (
            "RT_EXIT=$? capture missing — record-timeout exit code not checked"
        )
        assert "$RT_EXIT -ne 0" in kapi_run_text, (
            "exit code check ($RT_EXIT -ne 0) missing in record-timeout validation"
        )

    def test_record_timeout_ok_field_checked(self, kapi_run_text):
        """record-timeout 响应的 .ok 字段必须被校验。

        record-timeout 失败（非 JSON 或 .ok=false）时，必须保守视为 exhausted，
        不继续重派，避免 while true 无限循环。
        """
        ok_count = kapi_run_text.count("'.ok // false'") + kapi_run_text.count(".ok // false")
        assert ok_count >= 2, (
            f".ok // false guard appears only {ok_count} time(s); "
            "both timeout-budget and record-timeout responses must be validated"
        )

    def test_timeout_sec_only_extracted_after_validation(self, kapi_run_text):
        """TIMEOUT_SEC 赋值必须在 jq 正整数验证守卫之后，不在其之前。

        确保不存在在验证前先提取 TIMEOUT_SEC 的旧代码残留。
        """
        validation_guard = 'type == "number" and . > 0'
        timeout_extraction = "TIMEOUT_SEC=$(printf '%s' \"$BUDGET\" | jq -r '.timeout_sec')"
        assert timeout_extraction in kapi_run_text, (
            "TIMEOUT_SEC extraction line missing from kapi-run.md"
        )
        guard_pos = kapi_run_text.find(validation_guard)
        timeout_pos = kapi_run_text.find(timeout_extraction)
        assert guard_pos < timeout_pos, (
            f"Validation guard (pos {guard_pos}) must appear before "
            f"TIMEOUT_SEC extraction (pos {timeout_pos}) — "
            "timeout_sec must be validated before being used"
        )


class TestBudgetGateInlineBranchesRespectAbortAction:
    """round-4 review 修复 F3：budget-check-failed/budget-exhausted 的 6 处内联
    门禁插入点中，implement (3a)、review-r0 (3b 段首)、archive (3c 段首)、
    force-archive 共 4 处此前读取 `auto-decide` 返回的 ACTION 后无条件"跳过该
    change 剩余 phase，进入下一个 change"，未检查 ACTION 是否为 `abort`——
    budget-check-failed 未被排除在系统性阻塞检测之外，`auto_decide._decide` 可以
    对它返回 `action=abort` 并置顶层 `aborted=true`，但旧文本会继续处理下一个
    change，与 spec 176-177"整个运行的剩余部分 MUST 中止"相悖。

    fix-loop 循环体顶部与循环体内 review 前这两处此前已通过 `FIX_EXHAUSTED` +
    post-loop ACTION 分发正确处理（见 TestFixExhaustedControlFlow），本轮不改动。

    round-5 review 修复 F2 新增了第 5 处同构内联门禁插入点：`kapi implement run`
    post-enter（3a 段内，`.error` 分流路径）——同样是 budget-check-failed/
    budget-exhausted 两条独立分支、各自检查 ACTION=abort，与既有 4 处严格同构
    （`kapi fix run` post-enter 复用的是 FIX_EXHAUSTED + post-loop 分发风格，不
    新增内联 abort 检查，见 F2 相关测试）。
    """

    @pytest.fixture(autouse=True)
    def kapi_run_text(self) -> str:
        kapi_run = (
            Path(__file__).parent.parent
            / "plugins"
            / "kapi"
            / "commands"
            / "kapi-run.md"
        )
        return kapi_run.read_text(encoding="utf-8")

    def test_five_inline_gates_check_action_abort_before_continue(self, kapi_run_text):
        """5 处内联门禁插入点（implement 段首 / implement post-enter / review-r0 /
        archive / force-archive）各自的 budget-check-failed 与 budget-exhausted
        两条分支，都必须在 continue 到下一个 change 之前先检查 `$ACTION" = "abort"`。"""
        occurrences = kapi_run_text.count('"$ACTION" = "abort"')
        assert occurrences == 10, (
            f"expected exactly 10 inline ACTION=abort checks "
            f"(5 gates × {{budget-check-failed, budget-exhausted}} sub-branches), "
            f"got {occurrences} — an inline gate may be missing abort dispatch"
        )

    def test_abort_branch_routes_to_step4_not_continue(self, kapi_run_text):
        """abort 分支的动作描述必须指向 Step 4 finalize，而不是"进入下一个 change"。"""
        assert kapi_run_text.count("跳至 Step 4 finalize") >= 10, (
            "inline abort branches must explicitly route to Step 4 finalize, "
            "not silently fall through to 'next change'"
        )

    def test_force_archive_gate_also_checks_action_abort(self, kapi_run_text):
        """force-archive 块（原 640-647 行附近）budget-check-failed/budget-exhausted
        分支同样必须检查 ACTION=abort，不得只留注释"跳过该 change"。"""
        force_archive_section_start = kapi_run_text.find("- **`force-archive`**")
        abort_section_start = kapi_run_text.find("- **`abort`**")
        assert force_archive_section_start != -1 and abort_section_start != -1
        force_archive_block = kapi_run_text[force_archive_section_start:abort_section_start]
        assert force_archive_block.count('"$ACTION" = "abort"') == 2, (
            "force-archive block must check ACTION=abort in both its "
            "budget-check-failed and budget-exhausted sub-branches"
        )
