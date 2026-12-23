"""events 模块测试。"""

from __future__ import annotations

import json

import pytest

from kapi import events as _events, state as _state


def _bootstrap(env_setup, capsys, make_args, *change_ids: str) -> None:
    _state.init_run(make_args(plan_order=json.dumps(list(change_ids))))
    capsys.readouterr()
    for i, cid in enumerate(change_ids, start=1):
        _state.add_change(make_args(seq=i, change_id=cid, base=None))
        capsys.readouterr()


def test_phase_enter_writes_state_and_event(env_setup, capsys, make_args):
    _bootstrap(env_setup, capsys, make_args, "add-foo")
    _events.phase_enter(make_args(seq=1, phase="implement"))
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert payload["ok"] is True
    assert payload["phase"] == "implement"

    s = json.loads(env_setup.state_json.read_text())
    ph = s["progress"][0]["phases"]["implement"]
    assert ph["status"] == "in-progress"
    assert "started_at" in ph
    assert "started_ms" in ph

    # 双流事件
    per_change = env_setup.run_dir / "001-add-foo" / "events.jsonl"
    assert per_change.exists()
    lines = per_change.read_text().splitlines()
    assert len(lines) == 1
    ev = json.loads(lines[0])
    assert ev["event"] == "phase.start"
    assert ev["phase"] == "implement"
    assert ev["change_seq"] == 1

    run_lines = env_setup.run_events.read_text().splitlines()
    assert len(run_lines) == 1
    assert json.loads(run_lines[0])["change_id"] == "add-foo"


def test_phase_exit_computes_duration(env_setup, capsys, monkeypatch, make_args):
    _bootstrap(env_setup, capsys, make_args, "add-foo")

    # 注入可控时间
    from kapi import _io

    times = iter([1000, 5500, 5500])  # enter_ms, exit_ms (state), exit_ms (event)
    monkeypatch.setattr(_io, "now_ms", lambda: next(times))

    _events.phase_enter(make_args(seq=1, phase="implement"))
    capsys.readouterr()
    _events.phase_exit(
        make_args(seq=1, phase="implement", status="done", extra='{"commit":"abc123","tasks":3}')
    )
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert payload["duration_ms"] == 4500

    s = json.loads(env_setup.state_json.read_text())
    ph = s["progress"][0]["phases"]["implement"]
    assert ph["status"] == "done"
    assert ph["duration_ms"] == 4500
    assert ph["commit"] == "abc123"
    assert ph["tasks"] == 3
    assert "started_ms" not in ph  # 清理掉

    # 事件流：phase.start + implement.done
    per_change = env_setup.run_dir / "001-add-foo" / "events.jsonl"
    lines = per_change.read_text().splitlines()
    assert len(lines) == 2
    done_ev = json.loads(lines[1])
    assert done_ev["event"] == "implement.done"
    assert done_ev["duration_ms"] == 4500
    assert done_ev["commit"] == "abc123"


def test_event_name_per_phase(env_setup, capsys, make_args):
    _bootstrap(env_setup, capsys, make_args, "add-foo")
    cases = [
        ("review-r0", "review.done"),
        ("fix-r3", "fix.done"),
        ("archive", "archive.done"),
    ]
    for phase, expected_event in cases:
        _events.phase_enter(make_args(seq=1, phase=phase))
        capsys.readouterr()
        _events.phase_exit(make_args(seq=1, phase=phase, status="done", extra="{}"))
        capsys.readouterr()
    lines = (env_setup.run_dir / "001-add-foo" / "events.jsonl").read_text().splitlines()
    # 每个 phase 2 行（start + done）
    done_events = [json.loads(l) for l in lines if ".done" in json.loads(l)["event"]]
    assert {ev["event"] for ev in done_events} == {
        "review.done",
        "fix.done",
        "archive.done",
    }


def test_failed_phase_emits_failed_event(env_setup, capsys, make_args):
    _bootstrap(env_setup, capsys, make_args, "add-foo")
    _events.phase_enter(make_args(seq=1, phase="implement"))
    capsys.readouterr()
    _events.phase_exit(
        make_args(seq=1, phase="implement", status="failed", extra='{"reason":"impl-crash"}')
    )
    capsys.readouterr()
    lines = (env_setup.run_dir / "001-add-foo" / "events.jsonl").read_text().splitlines()
    fail_ev = json.loads(lines[-1])
    assert fail_ev["event"] == "implement.failed"
    assert fail_ev["reason"] == "impl-crash"


def test_invalid_phase_rejected(env_setup, capsys, make_args):
    _bootstrap(env_setup, capsys, make_args, "add-foo")
    with pytest.raises(SystemExit):
        _events.phase_enter(make_args(seq=1, phase="bogus"))
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert payload["error"] == "invalid_phase"


# ============================================================
# change change-wall-clock-budget：kapi phase budget-check
# ============================================================


def _set_phases(state_json, seq, phases: dict) -> None:
    """直接写 phases 到 state JSON（不经 render_state_md，避免其自身的
    ``total_duration_ms`` 求和在测试构造非法值场景时提前崩溃——那是
    render 路径的既有宽松行为，不是本次测试要验证的对象）。"""
    state = json.loads(state_json.read_text(encoding="utf-8"))
    state["progress"][seq - 1]["phases"] = phases
    state_json.write_text(json.dumps(state, indent=2), encoding="utf-8")


def test_budget_check_under_budget_not_exceeded(env_setup, capsys, make_args):
    _bootstrap(env_setup, capsys, make_args, "add-foo")
    _set_phases(env_setup.state_json, 1, {"implement": {"status": "done", "duration_ms": 1000}})
    _events.budget_check(make_args(seq=1, phase="review-r0"))
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert payload["ok"] is True
    assert payload["exceeded"] is False
    assert payload["cumulative_ms"] == 1000
    assert payload["budget_hours"] == 8.0


def test_budget_check_over_budget_exceeded_and_emits_telemetry(
    env_setup, capsys, make_args, monkeypatch
):
    _bootstrap(env_setup, capsys, make_args, "add-foo")
    over_budget_ms = int(8.0 * 3600 * 1000) + 1
    _set_phases(
        env_setup.state_json,
        1,
        {"implement": {"status": "done", "duration_ms": over_budget_ms}},
    )
    captured = {}

    def fake_emit(**kwargs):
        captured.update(kwargs)

    monkeypatch.setattr(_events._telemetry, "emit_budget_exceeded", fake_emit)
    _events.budget_check(make_args(seq=1, phase="fix-r1"))
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert payload["exceeded"] is True
    assert captured["checkpoint"] == "phase-start-gate"
    assert captured["phase"] == "fix-r1"


def test_budget_check_telemetry_failure_still_reports_exceeded_not_query_failed(
    env_setup, capsys, make_args, monkeypatch
):
    """round-7 review 修复 F3（design inversion）：pre-enter 门禁（``kapi phase
    budget-check`` 的生产实现 ``events.budget_check``）判定超限所需的一切
    （state 读取、``_scoped_valid_phases`` 校验、累计值/预算值换算）到写
    telemetry 之前均已完成。旧代码把 ``_telemetry.emit_budget_exceeded(...)``
    直接摆在覆盖 state 读取的 try/except 保护范围之外——写入失败会让整条 CLI
    调用未捕获地崩溃，kapi-run.md 六处 pre-enter 调用点（3a/3b 循环等）据此
    把"已查询成功且确实超限"误判为"查询失败"（``budget_check_failed``），把
    ``budget-exhausted`` 专属不进系统性阻塞检测的语义错误地丢掉。这里让
    ``emit_budget_exceeded`` 真实抛出异常，驱动真实的 ``budget_check`` CLI
    handler（不是 mock 掉判定逻辑本身），断言：
    (a) 不再未捕获地崩溃——`SystemExit` 不会被抛出，进程按 exit 0 正常返回；
    (b) 响应体仍是 ``{"ok": true, "exceeded": true, ...}``，携带正确的
        ``cumulative_ms``/``budget_ms``，而不是 ``{"error": "budget_check_failed"}``；
    (c) telemetry 仍 best-effort 尝试留一条可区分的 fallback 记录
        （``emit_budget_gate_telemetry_failed``），但该记录成败不影响 (a)(b)。
    """
    _bootstrap(env_setup, capsys, make_args, "add-foo")
    over_budget_ms = int(8.0 * 3600 * 1000) + 1
    _set_phases(
        env_setup.state_json,
        1,
        {"implement": {"status": "done", "duration_ms": over_budget_ms}},
    )

    def _boom(**kw):
        if kw.get("checkpoint") == "phase-start-gate":
            raise RuntimeError("telemetry backend unavailable")

    monkeypatch.setattr(_events._telemetry, "emit_budget_exceeded", _boom)

    fallback_calls = []
    monkeypatch.setattr(
        _events._telemetry,
        "emit_budget_gate_telemetry_failed",
        lambda **kw: fallback_calls.append(kw),
    )

    # (a) 不得未捕获地崩溃：budget_check 正常返回（不抛 SystemExit），与既有
    # 超限但 telemetry 正常时的行为完全一致。
    _events.budget_check(make_args(seq=1, phase="fix-r1"))

    # (b) 响应体仍是权威的 state 侧判定结果，不因 telemetry 失败被误报为
    # budget_check_failed。
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert payload.get("error") is None
    assert payload["ok"] is True
    assert payload["exceeded"] is True
    assert payload["cumulative_ms"] == over_budget_ms
    assert payload["budget_ms"] == int(8.0 * 3600 * 1000)

    # (c) best-effort fallback 记录仍应被尝试留痕。
    assert len(fallback_calls) == 1
    assert fallback_calls[0]["phase"] == "fix-r1"
    assert fallback_calls[0]["error"] == "RuntimeError"


def test_budget_check_telemetry_double_failure_still_reports_exceeded(
    env_setup, capsys, make_args, monkeypatch
):
    """round-7 review 修复 F3 验收项：telemetry 完全不可用（主记录 + fallback
    记录都抛错）时，pre-enter 门禁仍必须正确报出 ``exceeded=True``，不得崩溃、
    不得误报为查询失败。"""
    _bootstrap(env_setup, capsys, make_args, "add-foo")
    over_budget_ms = int(8.0 * 3600 * 1000) + 1
    _set_phases(
        env_setup.state_json,
        1,
        {"implement": {"status": "done", "duration_ms": over_budget_ms}},
    )

    def _boom(**kw):
        if kw.get("checkpoint") == "phase-start-gate":
            raise RuntimeError("telemetry backend unavailable")

    monkeypatch.setattr(_events._telemetry, "emit_budget_exceeded", _boom)
    monkeypatch.setattr(
        _events._telemetry,
        "emit_budget_gate_telemetry_failed",
        lambda **kw: (_ for _ in ()).throw(RuntimeError("even the fallback record fails")),
    )

    _events.budget_check(make_args(seq=1, phase="fix-r1"))
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert payload.get("error") is None
    assert payload["ok"] is True
    assert payload["exceeded"] is True
    assert payload["cumulative_ms"] == over_budget_ms


def test_budget_check_data_corruption_still_converges_to_budget_check_failed_with_telemetry_intact(
    env_setup, capsys, make_args
):
    """round-7 review 验收项对称面：state 侧数据本身校验失败（此处复用既有
    ``duration_ms`` 缺失场景，同 ``test_budget_check_done_phase_missing_duration_ms_fails_closed``）
    与 telemetry 完全无关，仍必须 fail-closed 收敛为 ``budget_check_failed``——
    确认门禁的两类错误严格分别只来自 state 侧（不可读/字段非法 →
    ``budget_check_failed``；可读且超限 → ``exceeded=True``），不会被 telemetry
    侧的任何行为影响到这条边界（此处 telemetry 未被 monkeypatch，走真实
    emit 实现，进一步确认该路径根本不会碰到 telemetry 层——超限判定尚未算出
    就已经 fail-closed 短路）。"""
    _bootstrap(env_setup, capsys, make_args, "add-foo")
    _set_phases(env_setup.state_json, 1, {"implement": {"status": "done"}})
    with pytest.raises(SystemExit):
        _events.budget_check(make_args(seq=1, phase="fix-r1"))
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert payload["error"] == "budget_check_failed"
    assert payload["ok"] is False


def test_budget_check_invalid_phase_rejected(env_setup, capsys, make_args):
    _bootstrap(env_setup, capsys, make_args, "add-foo")
    with pytest.raises(SystemExit):
        _events.budget_check(make_args(seq=1, phase="spec_review-r0"))
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert payload["error"] == "invalid_phase"


def test_budget_check_seq_out_of_range(env_setup, capsys, make_args):
    _bootstrap(env_setup, capsys, make_args, "add-foo")
    with pytest.raises(SystemExit):
        _events.budget_check(make_args(seq=99, phase="implement"))
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert payload["error"] == "seq_out_of_range"


def test_budget_check_state_not_found(env_setup, capsys, make_args, tmp_path):
    _bootstrap(env_setup, capsys, make_args, "add-foo")
    env_setup.state_json.unlink()
    with pytest.raises(SystemExit):
        _events.budget_check(make_args(seq=1, phase="implement"))
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert payload["error"] == "state_not_found"


def test_budget_check_phase_param_does_not_affect_cumulative(env_setup, capsys, make_args):
    _bootstrap(env_setup, capsys, make_args, "add-foo")
    _set_phases(
        env_setup.state_json,
        1,
        {
            "implement": {"status": "done", "duration_ms": 500},
            "review-r0": {"status": "done", "duration_ms": 300},
        },
    )
    _events.budget_check(make_args(seq=1, phase="fix-r1"))
    p1 = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    _events.budget_check(make_args(seq=1, phase="archive"))
    p2 = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert p1["cumulative_ms"] == p2["cumulative_ms"] == 800
    assert p1["exceeded"] == p2["exceeded"] is False


def test_budget_check_out_of_scope_phase_key_ignored(env_setup, capsys, make_args):
    _bootstrap(env_setup, capsys, make_args, "add-foo")
    huge = int(100 * 3600 * 1000)
    _set_phases(
        env_setup.state_json,
        1,
        {
            "implement": {"status": "done", "duration_ms": 100},
            "spec_review-r0": {"status": "done", "duration_ms": huge},
        },
    )
    _events.budget_check(make_args(seq=1, phase="review-r0"))
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert payload["cumulative_ms"] == 100
    assert payload["exceeded"] is False


def test_budget_check_done_phase_missing_duration_ms_fails_closed(
    env_setup, capsys, make_args
):
    _bootstrap(env_setup, capsys, make_args, "add-foo")
    _set_phases(env_setup.state_json, 1, {"implement": {"status": "done"}})
    with pytest.raises(SystemExit):
        _events.budget_check(make_args(seq=1, phase="review-r0"))
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert payload["error"] == "budget_check_failed"


def test_budget_check_failed_phase_missing_duration_ms_fails_closed(
    env_setup, capsys, make_args
):
    _bootstrap(env_setup, capsys, make_args, "add-foo")
    _set_phases(env_setup.state_json, 1, {"implement": {"status": "failed"}})
    with pytest.raises(SystemExit):
        _events.budget_check(make_args(seq=1, phase="review-r0"))
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert payload["error"] == "budget_check_failed"


def test_budget_check_negative_duration_ms_fails_closed(env_setup, capsys, make_args):
    _bootstrap(env_setup, capsys, make_args, "add-foo")
    _set_phases(
        env_setup.state_json, 1, {"implement": {"status": "done", "duration_ms": -5}}
    )
    with pytest.raises(SystemExit):
        _events.budget_check(make_args(seq=1, phase="review-r0"))
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert payload["error"] == "budget_check_failed"


def test_budget_check_string_duration_ms_fails_closed(env_setup, capsys, make_args):
    _bootstrap(env_setup, capsys, make_args, "add-foo")
    _set_phases(
        env_setup.state_json, 1, {"implement": {"status": "done", "duration_ms": "oops"}}
    )
    with pytest.raises(SystemExit):
        _events.budget_check(make_args(seq=1, phase="review-r0"))
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert payload["error"] == "budget_check_failed"


def test_budget_check_in_progress_phase_missing_duration_ms_ok(env_setup, capsys, make_args):
    _bootstrap(env_setup, capsys, make_args, "add-foo")
    _set_phases(
        env_setup.state_json,
        1,
        {"implement": {"status": "in-progress"}},
    )
    _events.budget_check(make_args(seq=1, phase="review-r0"))
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert payload["ok"] is True
    assert payload["cumulative_ms"] == 0
    assert payload["exceeded"] is False


def test_budget_check_all_empty_zero_not_anomaly(env_setup, capsys, make_args):
    _bootstrap(env_setup, capsys, make_args, "add-foo")
    _events.budget_check(make_args(seq=1, phase="implement"))
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert payload["ok"] is True
    assert payload["cumulative_ms"] == 0
    assert payload["exceeded"] is False


def test_budget_check_config_error_fails_closed(env_setup, capsys, make_args, tmp_path):
    _bootstrap(env_setup, capsys, make_args, "add-foo")
    kapi_dir = env_setup.repo_root / ".kapi"
    kapi_dir.mkdir(parents=True, exist_ok=True)
    (kapi_dir / "config.toml").write_text(
        "[coder]\nwall_clock_budget_hours = -1\n", encoding="utf-8"
    )
    with pytest.raises(SystemExit):
        _events.budget_check(make_args(seq=1, phase="implement"))
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert payload["error"] == "budget_check_failed"
    assert payload["ok"] is False


# ============================================================
# round-1 fix（F5）：NaN/Infinity duration 必须 fail-closed，不得 fail-open
# ============================================================


def test_budget_check_nan_duration_ms_fails_closed(env_setup, capsys, make_args):
    """NaN duration_ms：`nan < 0` 恒为 False，若只靠大小比较会静默放行，
    随后 `NaN >= budget_ms` 也恒为 False，可能产出 exceeded=False 的损坏判定
    （fail-open）。修复后必须显式拒绝，走 budget_check_failed。"""
    _bootstrap(env_setup, capsys, make_args, "add-foo")
    _set_phases(
        env_setup.state_json, 1, {"implement": {"status": "done", "duration_ms": float("nan")}}
    )
    with pytest.raises(SystemExit):
        _events.budget_check(make_args(seq=1, phase="review-r0"))
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert payload["error"] == "budget_check_failed"
    assert payload["ok"] is False


def test_budget_check_infinity_duration_ms_fails_closed(env_setup, capsys, make_args):
    _bootstrap(env_setup, capsys, make_args, "add-foo")
    _set_phases(
        env_setup.state_json,
        1,
        {"implement": {"status": "done", "duration_ms": float("inf")}},
    )
    with pytest.raises(SystemExit):
        _events.budget_check(make_args(seq=1, phase="review-r0"))
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert payload["error"] == "budget_check_failed"


def test_budget_check_nan_prior_attempts_duration_ms_fails_closed(env_setup, capsys, make_args):
    _bootstrap(env_setup, capsys, make_args, "add-foo")
    _set_phases(
        env_setup.state_json,
        1,
        {
            "implement": {
                "status": "done",
                "duration_ms": 100,
                "prior_attempts_duration_ms": float("nan"),
            }
        },
    )
    with pytest.raises(SystemExit):
        _events.budget_check(make_args(seq=1, phase="review-r0"))
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert payload["error"] == "budget_check_failed"


# ============================================================
# round-1 fix（F7）：falsy 非字典 phase 值 / 顶层 phases 必须 fail-closed
# ============================================================


def test_budget_check_falsy_phase_value_fails_closed(env_setup, capsys, make_args):
    """`{"implement": False}` 此前会被 `v or {}` 伪装成空字典 → 因缺少终态
    status 被当作正常在途记录跳过 → 贡献 0 且判定 exceeded=False（fail-open）。
    修复后必须 fail-closed，走 budget_check_failed。"""
    _bootstrap(env_setup, capsys, make_args, "add-foo")
    _set_phases(env_setup.state_json, 1, {"implement": False})
    with pytest.raises(SystemExit):
        _events.budget_check(make_args(seq=1, phase="review-r0"))
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert payload["error"] == "budget_check_failed"
    assert payload["ok"] is False


@pytest.mark.parametrize("bad_value", [0, ""])
def test_budget_check_falsy_phase_value_zero_and_empty_string_fail_closed(
    env_setup, capsys, make_args, bad_value
):
    _bootstrap(env_setup, capsys, make_args, "add-foo")
    _set_phases(env_setup.state_json, 1, {"implement": bad_value})
    with pytest.raises(SystemExit):
        _events.budget_check(make_args(seq=1, phase="review-r0"))
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert payload["error"] == "budget_check_failed"


def test_budget_check_top_level_phases_falsy_non_dict_fails_closed(
    env_setup, capsys, make_args
):
    """顶层 `progress[seq-1].phases` 本身是 `False`（不是某个 phase 键的值）
    时，`entry.get("phases") or {}` 同样会悄悄伪装成"尚无任何 phase"的
    合法初始态。修复后必须 fail-closed。"""
    _bootstrap(env_setup, capsys, make_args, "add-foo")
    state = json.loads(env_setup.state_json.read_text(encoding="utf-8"))
    state["progress"][0]["phases"] = False
    env_setup.state_json.write_text(json.dumps(state, indent=2), encoding="utf-8")
    with pytest.raises(SystemExit):
        _events.budget_check(make_args(seq=1, phase="review-r0"))
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert payload["error"] == "budget_check_failed"
    assert payload["ok"] is False


def test_budget_check_prior_attempts_coalesced(env_setup, capsys, make_args):
    # design D10：同名 phase 重复尝试各自计入累计。
    _bootstrap(env_setup, capsys, make_args, "add-foo")
    _set_phases(
        env_setup.state_json,
        1,
        {
            "implement": {
                "status": "done",
                "duration_ms": 300,
                "prior_attempts_duration_ms": 700,
                "attempt": 2,
            }
        },
    )
    _events.budget_check(make_args(seq=1, phase="review-r0"))
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert payload["cumulative_ms"] == 1000


def test_budget_check_negative_prior_attempts_fails_closed(env_setup, capsys, make_args):
    _bootstrap(env_setup, capsys, make_args, "add-foo")
    _set_phases(
        env_setup.state_json,
        1,
        {
            "implement": {
                "status": "done",
                "duration_ms": 300,
                "prior_attempts_duration_ms": -1,
            }
        },
    )
    with pytest.raises(SystemExit):
        _events.budget_check(make_args(seq=1, phase="review-r0"))
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert payload["error"] == "budget_check_failed"
