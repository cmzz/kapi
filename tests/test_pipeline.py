"""pipeline 模块测试：review run / archive run / implement_record / fix_record。

codex / openspec 通过 monkeypatch 替换 subprocess.run；git 命令使用真实 fake_repo。
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from kapi import agent as _agent
from kapi import pipeline as _pipeline
from kapi import paths as _paths
from kapi import state as _state
from kapi import verify as _verify
from kapi import config as _config
from kapi import events as _events


# ============================================================
# Helpers
# ============================================================


def _bootstrap_run(env_setup, make_args, capsys, *change_ids: str) -> None:
    _state.init_run(make_args(plan_order=json.dumps(list(change_ids))))
    capsys.readouterr()
    for i, cid in enumerate(change_ids, start=1):
        _state.add_change(make_args(seq=i, change_id=cid, base=None))
        capsys.readouterr()


def _stub_codex_writes_review(review_payload: dict):
    """构造一个 fake codex 调用：写好 review.json 并返回 exit 0。"""

    def fake_codex_exec(
        *, repo_root, schema_path, focus_text, review_out, events_out, timeout_sec,
        codex_bin, portable_timeout,
    ):
        review_out.parent.mkdir(parents=True, exist_ok=True)
        review_out.write_text(json.dumps(review_payload), encoding="utf-8")
        events_out.parent.mkdir(parents=True, exist_ok=True)
        events_out.write_text("fake events line\n", encoding="utf-8")
        return 0

    return fake_codex_exec


# ============================================================
# RESULT 行解析
# ============================================================


def test_parse_result_line_basic():
    line = "RESULT: commit=abc123 tasks=5 tests=pass summary=/tmp/x.md notes=ok"
    out = _pipeline._parse_result_line(line)
    assert out["commit"] == "abc123"
    assert out["tasks"] == "5"
    assert out["tests"] == "pass"


def test_parse_result_line_value_with_spaces_until_next_key():
    line = "stuff before\nRESULT: commit=- tests=fail notes=this is a multi word note"
    out = _pipeline._parse_result_line(line)
    assert out["commit"] == "-"
    assert out["notes"] == "this is a multi word note"


def test_parse_result_line_missing():
    assert _pipeline._parse_result_line("nothing here") is None


def test_parse_result_line_extracts_test_tampering_ack_field():
    line = (
        "RESULT: commit=abc tasks=1 tests=pass summary=/tmp/x.md notes=- "
        "test_tampering_ack=/tmp/base/test-tampering-ack.json"
    )
    out = _pipeline._parse_result_line(line)
    assert out["test_tampering_ack"] == "/tmp/base/test-tampering-ack.json"


# ============================================================
# RESULT 行解析 + 校验（R2 round 2：解析器级必需键校验）
# ============================================================


def test_parse_and_validate_result_line_missing_key_surfaces_failure():
    """R2 finding 复现用例：implement RESULT 行缺 `tasks` 时，解析器级校验
    必须直接报出缺失键，而不是把 parsed 字典（缺了 tasks）原样交还给调用方。
    """
    line = "RESULT: commit=abc tests=pass summary=/tmp/s.md"
    parsed, missing = _pipeline._parse_and_validate_result_line(line, "implement")
    assert parsed is not None
    assert "tasks" not in parsed
    assert missing == ["tasks"]


def test_parse_and_validate_result_line_all_keys_present_no_missing():
    line = "RESULT: commit=abc tasks=3 tests=pass summary=/tmp/s.md notes=-"
    parsed, missing = _pipeline._parse_and_validate_result_line(line, "implement")
    assert parsed is not None
    assert missing == []


def test_parse_and_validate_result_line_missing_result_returns_none():
    parsed, missing = _pipeline._parse_and_validate_result_line("nothing here", "implement")
    assert parsed is None
    assert missing == []


def test_parse_and_validate_result_line_fix_missing_multiple_keys():
    line = "RESULT: commit=abc fixed=2 tests=pass summary=/tmp/s.md"
    parsed, missing = _pipeline._parse_and_validate_result_line(line, "fix")
    assert parsed is not None
    assert missing == ["categories_scanned", "regressions_added"]


def test_parse_and_validate_result_line_failure_schema_uses_failure_keys():
    """commit=- 且 tests=fail 时应切到 RESULT_REQUIRED_KEYS['failure']，
    tasks/fixed 等 phase 专属字段不应被误判为缺失。"""
    line = "RESULT: commit=- tests=fail summary=/tmp/s.md notes=boom"
    parsed, missing = _pipeline._parse_and_validate_result_line(line, "implement")
    assert parsed is not None
    assert missing == []


# ============================================================
# review run
# ============================================================


def test_run_review_round_success(
    env_setup, make_args, capsys, monkeypatch, fake_repo: Path
):
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")

    # stub codex
    review_payload = {
        "verdict": "approve",
        "findings": [],
    }
    monkeypatch.setattr(_pipeline, "_codex_exec", _stub_codex_writes_review(review_payload))
    monkeypatch.setattr(_pipeline, "_find_codex_bin", lambda override=None: "/fake/codex")
    monkeypatch.setattr(
        _pipeline, "_portable_timeout_bin", lambda override=None: Path("/fake/portable-timeout")
    )

    # repo_root 替换为 fake_repo
    p = env_setup
    p_with_repo = type(p)(
        repo_root=fake_repo,
        proj_key=p.proj_key,
        task_log_dir=p.task_log_dir,
        run_ts=p.run_ts,
        run_dir=p.run_dir,
        state_json=p.state_json,
        state_md=p.state_md,
        index_file=p.index_file,
        schema_path=p.schema_path,
        run_events=p.run_events,
    )

    result = _pipeline.run_review_round(p_with_repo, 1, 0)
    assert result["ok"] is True
    assert result["verdict"] == "approve"
    assert result["blocking"] == 0
    assert result["stale"] is False
    assert Path(result["review_json"]).is_file()

    # 状态：phase exit done + trend 已更新
    s = json.loads(p.state_json.read_text())
    entry = s["progress"][0]
    assert entry["phases"]["review-r0"]["status"] == "done"
    assert entry["blocking_trend"] == [0]


def test_codex_generated_code_defaults_to_claude_review(
    env_setup, make_args, capsys, monkeypatch, fake_repo: Path, tmp_path: Path
):
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")
    state = json.loads(env_setup.state_json.read_text(encoding="utf-8"))
    state["progress"][0].setdefault("phases", {})["implement"] = {
        "status": "done",
        "generator_backend": "codex",
        "commit": "abc",
    }
    env_setup.state_json.write_text(json.dumps(state), encoding="utf-8")

    cfg_path = tmp_path / "single-pass.toml"
    cfg_path.write_text(
        "[review]\nadversarial_round0 = false\n", encoding="utf-8"
    )
    calls: list[str] = []

    def fake_claude(**kwargs):
        calls.append("claude")
        kwargs["review_out"].parent.mkdir(parents=True, exist_ok=True)
        kwargs["review_out"].write_text(
            json.dumps({"verdict": "approve", "findings": []}),
            encoding="utf-8",
        )
        kwargs["events_out"].write_text("x\n", encoding="utf-8")
        return 0

    monkeypatch.setattr(_pipeline, "_claude_exec", fake_claude)
    monkeypatch.setattr(_pipeline, "_find_claude_bin", lambda override=None: "/fake/claude")
    monkeypatch.setattr(
        _pipeline,
        "_portable_timeout_bin",
        lambda override=None: Path("/fake/portable-timeout"),
    )
    p = type(env_setup)(**{**env_setup.__dict__, "repo_root": fake_repo})
    result = _pipeline.run_review_round(p, 1, 0, config_path=cfg_path)
    assert result["ok"] is True
    assert calls == ["claude"]


def test_codex_generated_code_rejects_explicit_codex_review(
    env_setup, make_args, capsys, fake_repo: Path
):
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")
    state = json.loads(env_setup.state_json.read_text(encoding="utf-8"))
    state["progress"][0].setdefault("phases", {})["implement"] = {
        "status": "done",
        "generator_backend": "codex",
    }
    env_setup.state_json.write_text(json.dumps(state), encoding="utf-8")
    p = type(env_setup)(**{**env_setup.__dict__, "repo_root": fake_repo})
    with pytest.raises(SystemExit):
        _pipeline.run_review_round(p, 1, 0, engine_name="codex")
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert payload["error"] == "routing-violation"
    assert any(v["rule"] == "gen_not_orthogonal" for v in payload["violations"])


def test_claude_generated_code_same_source_config_defaults_to_codex_review(
    env_setup, make_args, capsys, monkeypatch, fake_repo: Path, tmp_path: Path
):
    """Scenario: claude 生成源 + 未显式配置 review.engine（None）→
    backend-aware 默认路由 codex，不产生 routing-violation，review 正常执行。"""
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")
    state = json.loads(env_setup.state_json.read_text(encoding="utf-8"))
    state["progress"][0].setdefault("phases", {})["implement"] = {
        "status": "done",
        "generator_backend": "claude",
        "commit": "abc",
    }
    env_setup.state_json.write_text(json.dumps(state), encoding="utf-8")

    cfg_path = tmp_path / "claude-review.toml"
    cfg_path.write_text(
        "[review]\nadversarial_round0 = false\n",
        encoding="utf-8",
    )
    calls: list[str] = []
    stub = _stub_codex_writes_review({"verdict": "approve", "findings": []})

    def recording_codex(**kwargs):
        calls.append("codex")
        return stub(**kwargs)

    monkeypatch.setattr(_pipeline, "_codex_exec", recording_codex)
    monkeypatch.setattr(_pipeline, "_find_codex_bin", lambda override=None: "/fake/codex")
    monkeypatch.setattr(
        _pipeline,
        "_portable_timeout_bin",
        lambda override=None: Path("/fake/portable-timeout"),
    )
    p = type(env_setup)(**{**env_setup.__dict__, "repo_root": fake_repo})
    result = _pipeline.run_review_round(p, 1, 0, config_path=cfg_path)
    assert result["ok"] is True
    assert calls == ["codex"]


def test_claude_generated_code_diff_identity_uses_configured_engine(
    env_setup, make_args, capsys, monkeypatch, fake_repo: Path, tmp_path: Path
):
    """Scenario: claude 生成源 + 配置 review.engine=claude 但身份不同源
    （review 侧显式不同 model）→ 仍使用配置引擎 claude。"""
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")
    state = json.loads(env_setup.state_json.read_text(encoding="utf-8"))
    state["progress"][0].setdefault("phases", {})["implement"] = {
        "status": "done",
        "generator_backend": "claude",
        "commit": "abc",
    }
    env_setup.state_json.write_text(json.dumps(state), encoding="utf-8")

    cfg_path = tmp_path / "claude-review-diff-model.toml"
    cfg_path.write_text(
        '[review]\nengine = "claude"\nadversarial_round0 = false\n'
        '[review.claude]\nmodel = "claude-opus-4-8"\n',
        encoding="utf-8",
    )
    calls: list[str] = []

    def fake_claude(**kwargs):
        calls.append("claude")
        kwargs["review_out"].parent.mkdir(parents=True, exist_ok=True)
        kwargs["review_out"].write_text(
            json.dumps({"verdict": "approve", "findings": []}),
            encoding="utf-8",
        )
        kwargs["events_out"].write_text("x\n", encoding="utf-8")
        return 0

    monkeypatch.setattr(_pipeline, "_claude_exec", fake_claude)
    monkeypatch.setattr(_pipeline, "_find_claude_bin", lambda override=None: "/fake/claude")
    monkeypatch.setattr(
        _pipeline,
        "_portable_timeout_bin",
        lambda override=None: Path("/fake/portable-timeout"),
    )
    p = type(env_setup)(**{**env_setup.__dict__, "repo_root": fake_repo})
    result = _pipeline.run_review_round(p, 1, 0, config_path=cfg_path)
    assert result["ok"] is True
    assert calls == ["claude"]


def test_ensure_phase_in_progress_preserves_prior_duration_on_fallback_reenter(
    env_setup, make_args, capsys
):
    """root-cause 扫描（F1，category=retry）：``_ensure_phase_in_progress``
    与 ``_do_phase_enter`` 写入同一份 ``phases[phase]`` 结构，覆盖一条已结束的
    fix-rN 记录（如 record-timeout 关闭过、带 duration_ms）时同样必须滚存
    attempt/prior_attempts_duration_ms，不得因为这是"漏调 phase enter 的兜底
    路径"就悄悄退化为从零开始。"""
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")

    def mutate(state):
        state["progress"][0]["phases"]["fix-r1"] = {
            "status": "failed",
            "duration_ms": 100,
            "reason": "timeout",
        }

    _state.update_state(env_setup.state_json, env_setup.state_md, mutate)

    triggered = _pipeline._ensure_phase_in_progress(env_setup, 1, "fix-r1")
    assert triggered is True

    state = json.loads(env_setup.state_json.read_text(encoding="utf-8"))
    ph = state["progress"][0]["phases"]["fix-r1"]
    assert ph["status"] == "in-progress"
    assert ph["attempt"] == 2
    assert ph["prior_attempts_duration_ms"] == 100


def test_fix_phase_exit_retains_generator_backend(
    env_setup, make_args, capsys
):
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")
    _pipeline._do_phase_enter(
        env_setup, 1, "fix-r1", extra={"generator_backend": "codex"}
    )
    _pipeline._do_phase_exit(env_setup, 1, "fix-r1", status="done")
    state = json.loads(env_setup.state_json.read_text(encoding="utf-8"))
    phase = state["progress"][0]["phases"]["fix-r1"]
    assert phase["status"] == "done"
    assert phase["generator_backend"] == "codex"


# ============================================================
# change change-wall-clock-budget task 2b：_do_phase_enter 同名 phase 重复
# 尝试的持久化契约（design D10）
# ============================================================


def test_do_phase_enter_first_attempt_defaults(env_setup, make_args, capsys):
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")
    _pipeline._do_phase_enter(env_setup, 1, "implement")
    state = json.loads(env_setup.state_json.read_text(encoding="utf-8"))
    ph = state["progress"][0]["phases"]["implement"]
    assert ph["attempt"] == 1
    assert ph["prior_attempts_duration_ms"] == 0


def test_do_phase_enter_second_attempt_rolls_prior_duration(
    env_setup, make_args, capsys
):
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")
    _pipeline._do_phase_enter(env_setup, 1, "implement")
    _pipeline._do_phase_exit(env_setup, 1, "implement", status="failed")
    state = json.loads(env_setup.state_json.read_text(encoding="utf-8"))
    first_duration = state["progress"][0]["phases"]["implement"]["duration_ms"]
    assert first_duration is not None

    _pipeline._do_phase_enter(env_setup, 1, "implement")
    state = json.loads(env_setup.state_json.read_text(encoding="utf-8"))
    ph = state["progress"][0]["phases"]["implement"]
    assert ph["attempt"] == 2
    assert ph["prior_attempts_duration_ms"] == first_duration


def test_do_phase_enter_three_attempts_accumulate(env_setup, make_args, capsys):
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")
    for _ in range(2):
        _pipeline._do_phase_enter(env_setup, 1, "fix-r1")
        _pipeline._do_phase_exit(env_setup, 1, "fix-r1", status="failed")
    state = json.loads(env_setup.state_json.read_text(encoding="utf-8"))
    sum_first_two = (
        state["progress"][0]["phases"]["fix-r1"]["prior_attempts_duration_ms"]
        + state["progress"][0]["phases"]["fix-r1"]["duration_ms"]
    )
    _pipeline._do_phase_enter(env_setup, 1, "fix-r1")
    state = json.loads(env_setup.state_json.read_text(encoding="utf-8"))
    ph = state["progress"][0]["phases"]["fix-r1"]
    assert ph["attempt"] == 3
    assert ph["prior_attempts_duration_ms"] == sum_first_two


def test_do_phase_enter_legacy_record_with_duration_rolls_it_in(
    env_setup, make_args, capsys
):
    # round-4 spec-fix 修正（修复 F2）：历史格式记录（无 attempt/
    # prior_attempts_duration_ms，但已有 duration_ms）被重新进入时，旧记录的
    # duration_ms 仍必须滚入 prior_attempts_duration_ms，不得整体归零。
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")

    def mutate(state):
        state["progress"][0]["phases"]["archive"] = {
            "status": "failed",
            "duration_ms": 4321,
        }

    _state.update_state(env_setup.state_json, env_setup.state_md, mutate)
    _pipeline._do_phase_enter(env_setup, 1, "archive")
    state = json.loads(env_setup.state_json.read_text(encoding="utf-8"))
    ph = state["progress"][0]["phases"]["archive"]
    assert ph["attempt"] == 2
    assert ph["prior_attempts_duration_ms"] == 4321


def test_do_phase_enter_legacy_record_without_duration_zeroes(
    env_setup, make_args, capsys
):
    # 历史格式在途记录（无 attempt/prior_attempts_duration_ms，也无 duration_ms，
    # 即从未真正结束过）被重新进入时，prior_attempts_duration_ms == 0（唯一合法
    # 的归零情形，与上一条"已结束旧记录必须滚入"区分开）。
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")

    def mutate(state):
        state["progress"][0]["phases"]["archive"] = {"status": "in-progress"}

    _state.update_state(env_setup.state_json, env_setup.state_md, mutate)
    _pipeline._do_phase_enter(env_setup, 1, "archive")
    state = json.loads(env_setup.state_json.read_text(encoding="utf-8"))
    ph = state["progress"][0]["phases"]["archive"]
    assert ph["prior_attempts_duration_ms"] == 0


# ============================================================
# change coder-test-tampering-gate task 2.x：phase_enter_head 基线捕获
# ============================================================


def test_do_phase_enter_captures_phase_enter_head_for_implement(env_setup, make_args, capsys, fake_repo: Path):
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")
    p = type(env_setup)(**{**env_setup.__dict__, "repo_root": fake_repo})
    expected = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=fake_repo, capture_output=True, text=True
    ).stdout.strip()
    _pipeline._do_phase_enter(p, 1, "implement")
    state = json.loads(env_setup.state_json.read_text(encoding="utf-8"))
    assert state["progress"][0]["phases"]["implement"]["phase_enter_head"] == expected


def test_do_phase_enter_capture_failure_leaves_phase_enter_head_empty(
    env_setup, make_args, capsys, monkeypatch
):
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")
    monkeypatch.setattr(_pipeline, "_try_git_head", lambda repo_root: None)
    _pipeline._do_phase_enter(env_setup, 1, "implement")
    state = json.loads(env_setup.state_json.read_text(encoding="utf-8"))
    assert not state["progress"][0]["phases"]["implement"].get("phase_enter_head")


def test_do_phase_enter_reentry_does_not_overwrite_existing_phase_enter_head(
    env_setup, make_args, capsys, fake_repo: Path
):
    """基线的重入语义（design「基线的重入语义」）：phase_enter_head 一旦非空，
    同一 phase 任何原因重入都 MUST NOT 用重入时刻的新 HEAD 覆盖它。"""
    p = type(env_setup)(**{**env_setup.__dict__, "repo_root": fake_repo})
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")
    _pipeline._do_phase_enter(p, 1, "implement")
    state = json.loads(env_setup.state_json.read_text(encoding="utf-8"))
    first_head = state["progress"][0]["phases"]["implement"]["phase_enter_head"]
    assert first_head

    # 模拟本轮 coder 产生了新 commit（篡改 commit），随后 phase 重新进入。
    (fake_repo / "new.txt").write_text("x", encoding="utf-8")
    subprocess.run(["git", "add", "new.txt"], cwd=fake_repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "new commit"], cwd=fake_repo, check=True)

    _pipeline._do_phase_enter(p, 1, "implement")
    state = json.loads(env_setup.state_json.read_text(encoding="utf-8"))
    assert state["progress"][0]["phases"]["implement"]["phase_enter_head"] == first_head


def test_do_phase_enter_reentry_recaptures_when_previously_empty(
    env_setup, make_args, capsys, fake_repo: Path, monkeypatch
):
    """唯一允许覆盖 phase_enter_head 的情形：当前为空（此前捕获失败降级）。"""
    p = type(env_setup)(**{**env_setup.__dict__, "repo_root": fake_repo})
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")
    monkeypatch.setattr(_pipeline, "_try_git_head", lambda repo_root: None)
    _pipeline._do_phase_enter(p, 1, "implement")
    state = json.loads(env_setup.state_json.read_text(encoding="utf-8"))
    assert not state["progress"][0]["phases"]["implement"].get("phase_enter_head")

    monkeypatch.undo()
    _pipeline._do_phase_enter(p, 1, "implement")
    state = json.loads(env_setup.state_json.read_text(encoding="utf-8"))
    assert state["progress"][0]["phases"]["implement"]["phase_enter_head"]


def test_review_phase_exit_retry_preserves_attempt_and_prior_duration(
    env_setup, make_args, capsys
):
    """round-1 fix（F2）真实回归：同一 review-rN 首次失败重试后成功，最终累计
    必须包含两次尝试的时长，不得被 ``_do_review_phase_exit_and_trend`` 重建
    成功记录时整体覆盖丢弃。

    驱动真实代码路径（非 mock）：
    ``_do_phase_enter`` → ``_do_phase_exit(status="failed")``（首次失败）→
    ``_do_phase_enter``（同名 phase 重新进入，滚存 prior）→
    ``_do_review_phase_exit_and_trend``（重试后成功，之前这里会丢弃 attempt/
    prior_attempts_duration_ms）。
    """
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")

    # 首次尝试：review-r1 失败
    _pipeline._do_phase_enter(env_setup, 1, "review-r1")
    _pipeline._do_phase_exit(env_setup, 1, "review-r1", status="failed")
    state = json.loads(env_setup.state_json.read_text(encoding="utf-8"))
    first_duration = state["progress"][0]["phases"]["review-r1"]["duration_ms"]
    assert first_duration is not None

    # 重试：同名 phase 重新进入 → 滚存 prior，attempt=2
    _pipeline._do_phase_enter(env_setup, 1, "review-r1")
    state = json.loads(env_setup.state_json.read_text(encoding="utf-8"))
    ph = state["progress"][0]["phases"]["review-r1"]
    assert ph["attempt"] == 2
    assert ph["prior_attempts_duration_ms"] == first_duration

    # 第二次尝试成功：走 review 专用的 phase-exit + trend 结算路径
    _pipeline._do_review_phase_exit_and_trend(
        env_setup, 1, "review-r1", {"blocking": 0, "categories": [], "verdict": "approve"}
    )
    state = json.loads(env_setup.state_json.read_text(encoding="utf-8"))
    ph = state["progress"][0]["phases"]["review-r1"]
    assert ph["status"] == "done"
    # 修复 F2 的核心断言：attempt/prior_attempts_duration_ms 必须被保留，
    # 不得被这里重建的 done 记录整体覆盖丢弃。
    assert ph["attempt"] == 2
    assert ph["prior_attempts_duration_ms"] == first_duration

    # 累计墙钟预算查询必须看到两次尝试的时长总和，不是只有最后一次
    second_duration = ph["duration_ms"]
    scoped = _events._scoped_valid_phases(state["progress"][0]["phases"])
    assert scoped["review-r1"]["duration_ms"] == first_duration + second_duration


# ============================================================
# change change-wall-clock-budget task 4b/4c：结算观测（design D11/D13）
# ============================================================


def _force_elapsed_ms(monkeypatch, target, elapsed_ms: int) -> None:
    """确定性推进 `target._io.now_ms()`：enter 用 t0，exit 用 t0+elapsed_ms。

    round-1 fix（F11 副作用修复）：config 侧现在 fail-closed 拒绝换算后
    <1ms 的预算（修复 F11），原先靠 `wall_clock_budget_hours=0.0000001`
    （换算 ≈0.36ms，本身已是被本轮修复堵住的非法取值）在极短真实耗时下
    仍能可靠触发"超限"的技巧不再成立；改为显式控制 `now_ms()` 序列，
    配合下方合法的最小预算（换算恰为 1ms）确定性触发 exceeded，不依赖
    真实测试执行耗时、也不依赖已被判定非法的配置输入。
    """
    t0 = 1_700_000_000_000
    calls = {"n": 0}

    def fake_now_ms():
        calls["n"] += 1
        return t0 if calls["n"] == 1 else t0 + elapsed_ms

    monkeypatch.setattr(target._io, "now_ms", fake_now_ms)


def test_do_phase_exit_done_triggers_settlement_observation_when_over_budget(
    env_setup, make_args, capsys, monkeypatch
):
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")
    calls = []
    monkeypatch.setattr(
        _pipeline._telemetry,
        "emit_budget_exceeded",
        lambda **kw: calls.append(kw),
    )
    monkeypatch.setattr(
        _pipeline,
        "load_config",
        lambda repo_root, **kw: _config.Config(
            # 换算为毫秒后恰为下限 1ms（config 侧 F11 校验的合法边界）；
            # 配合 _force_elapsed_ms 确定性制造 >1ms 耗时，可靠触发 exceeded。
            coder=_config.CoderConfig(wall_clock_budget_hours=1 / 3_600_000)
        ),
    )
    _force_elapsed_ms(monkeypatch, _pipeline, elapsed_ms=5)
    _pipeline._do_phase_enter(env_setup, 1, "implement")
    _pipeline._do_phase_exit(env_setup, 1, "implement", status="done")
    assert len(calls) == 1
    assert calls[0]["checkpoint"] == "phase-exit-settlement"


def test_do_phase_exit_failed_also_triggers_settlement_observation(
    env_setup, make_args, capsys, monkeypatch
):
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")
    calls = []
    monkeypatch.setattr(
        _pipeline._telemetry,
        "emit_budget_exceeded",
        lambda **kw: calls.append(kw),
    )
    monkeypatch.setattr(
        _pipeline,
        "load_config",
        lambda repo_root, **kw: _config.Config(
            coder=_config.CoderConfig(wall_clock_budget_hours=1 / 3_600_000)
        ),
    )
    _force_elapsed_ms(monkeypatch, _pipeline, elapsed_ms=5)
    _pipeline._do_phase_enter(env_setup, 1, "implement")
    _pipeline._do_phase_exit(env_setup, 1, "implement", status="failed")
    assert len(calls) == 1


def test_do_phase_exit_settlement_observation_failure_does_not_raise(
    env_setup, make_args, capsys, monkeypatch
):
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")
    monkeypatch.setattr(
        _pipeline,
        "load_config",
        lambda repo_root, **kw: (_ for _ in ()).throw(_config.ConfigError("boom")),
    )
    _pipeline._do_phase_enter(env_setup, 1, "implement")
    result = _pipeline._do_phase_exit(env_setup, 1, "implement", status="done")
    assert result["duration_ms"] is not None


def test_do_phase_exit_no_settlement_emit_when_under_budget(
    env_setup, make_args, capsys, monkeypatch
):
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")
    calls = []
    monkeypatch.setattr(
        _pipeline._telemetry,
        "emit_budget_exceeded",
        lambda **kw: calls.append(kw),
    )
    _pipeline._do_phase_enter(env_setup, 1, "implement")
    _pipeline._do_phase_exit(env_setup, 1, "implement", status="done")
    assert calls == []


def test_run_budget_settlement_observation_safely_emits_check_failed_once(
    env_setup, make_args, capsys, monkeypatch
):
    monkeypatch.setattr(
        _pipeline,
        "load_config",
        lambda repo_root, **kw: (_ for _ in ()).throw(_config.ConfigError("boom")),
    )
    calls = []
    monkeypatch.setattr(
        _pipeline._telemetry,
        "emit_budget_settlement_check_failed",
        lambda **kw: calls.append(kw),
    )
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")
    _pipeline._run_budget_settlement_observation_safely(
        env_setup, 1, "implement", "add-foo"
    )
    assert len(calls) == 1
    assert calls[0]["error"] == "ConfigError"


def test_run_budget_settlement_observation_safely_double_failure_swallowed(
    env_setup, make_args, capsys, monkeypatch
):
    monkeypatch.setattr(
        _pipeline,
        "load_config",
        lambda repo_root, **kw: (_ for _ in ()).throw(_config.ConfigError("boom")),
    )
    monkeypatch.setattr(
        _pipeline._telemetry,
        "emit_budget_settlement_check_failed",
        lambda **kw: (_ for _ in ()).throw(RuntimeError("telemetry down")),
    )
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")
    # 双重失败也不得向调用方传播异常。
    _pipeline._run_budget_settlement_observation_safely(
        env_setup, 1, "implement", "add-foo"
    )


def test_run_budget_settlement_observation_safely_success_no_check_failed_emit(
    env_setup, make_args, capsys, monkeypatch
):
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")
    calls = []
    monkeypatch.setattr(
        _pipeline._telemetry,
        "emit_budget_settlement_check_failed",
        lambda **kw: calls.append(kw),
    )
    _pipeline._run_budget_settlement_observation_safely(
        env_setup, 1, "implement", "add-foo"
    )
    assert calls == []


def test_run_review_round_with_blocking_renders_findings(
    env_setup, make_args, capsys, monkeypatch, fake_repo: Path
):
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")
    review_payload = {
        "verdict": "changes-requested",
        "findings": [
            {
                "id": "F1",
                "severity": "high",
                "category": "validation",
                "title": "missing check",
                "file": "a.py",
                "line_range": "10-20",
                "detail": "no validation",
                "recommendation": "add check",
                "in_scope": True,
                "spec_attribution": "impl-deviation",
            }
        ],
    }
    monkeypatch.setattr(_pipeline, "_codex_exec", _stub_codex_writes_review(review_payload))
    monkeypatch.setattr(_pipeline, "_find_codex_bin", lambda override=None: "/fake/codex")
    monkeypatch.setattr(
        _pipeline, "_portable_timeout_bin", lambda override=None: Path("/fake/portable-timeout")
    )

    p = env_setup
    p_with_repo = type(p)(
        **{**p.__dict__, "repo_root": fake_repo}  # type: ignore[arg-type]
    )

    result = _pipeline.run_review_round(p_with_repo, 1, 0)
    assert result["ok"] is True
    assert result["blocking"] == 1
    assert result["verdict"] == "changes-requested"
    assert result["findings_path"] is not None
    assert Path(result["findings_path"]).is_file()
    assert "F1" in Path(result["findings_path"]).read_text()


def test_run_review_round_codex_fails_then_retry_fails(
    env_setup, make_args, capsys, monkeypatch, fake_repo: Path
):
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")

    calls = []

    def fail_codex(**kwargs):
        calls.append(1)
        return 1  # 非 0 exit

    monkeypatch.setattr(_pipeline, "_codex_exec", fail_codex)
    monkeypatch.setattr(_pipeline, "_find_codex_bin", lambda override=None: "/fake/codex")
    monkeypatch.setattr(
        _pipeline, "_portable_timeout_bin", lambda override=None: Path("/fake/portable-timeout")
    )

    p = env_setup
    p_with_repo = type(p)(**{**p.__dict__, "repo_root": fake_repo})

    result = _pipeline.run_review_round(p_with_repo, 1, 0, retries=1)
    assert result["ok"] is False
    assert result["error"] == "codex-exec-failed"
    assert len(calls) == 2  # 重试 1 次共 2 次

    s = json.loads(p.state_json.read_text())
    assert s["progress"][0]["phases"]["review-r0"]["status"] == "failed"


def _stub_claude_writes_review(review_payload: dict):
    """fake claude -p：把 review_payload 写到 review_out 并返回 0。"""

    def fake_claude_exec(
        *, repo_root, schema_path, focus_text, review_out, events_out, timeout_sec,
        claude_bin, portable_timeout, model=None, extra_args=(),
    ):
        review_out.parent.mkdir(parents=True, exist_ok=True)
        review_out.write_text(json.dumps(review_payload), encoding="utf-8")
        events_out.parent.mkdir(parents=True, exist_ok=True)
        events_out.write_text(
            f"# fake claude\n# model={model}\n# extra_args={extra_args}\n",
            encoding="utf-8",
        )
        return 0

    return fake_claude_exec


def test_run_review_round_uses_claude_when_engine_name_override(
    env_setup, make_args, capsys, monkeypatch, fake_repo: Path, tmp_path: Path
):
    """显式 engine_name='claude' 应路由到 _claude_exec，不调 _codex_exec。

    注：需提供 coder model 与 review.claude.model 不同的配置，确保不触发
    gen_not_orthogonal（coder=claude-sonnet vs review=claude-opus → 不同源）。
    """
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")

    # coder 与 review 用不同 model → 不同源，不触发 gen_not_orthogonal
    cfg_path = tmp_path / "kapi-diff-model.toml"
    cfg_path.write_text(
        '[coder]\nbackend = "claude"\nmodel = "claude-sonnet-4-5"\n'
        '[review]\nengine = "codex"\n[review.claude]\nmodel = "claude-opus-4-8"\n',
        encoding="utf-8",
    )

    review_payload = {"verdict": "approve", "findings": []}

    codex_calls = []

    def codex_should_not_run(**kwargs):
        codex_calls.append(1)
        return 0

    monkeypatch.setattr(_pipeline, "_codex_exec", codex_should_not_run)
    monkeypatch.setattr(
        _pipeline, "_claude_exec", _stub_claude_writes_review(review_payload)
    )
    monkeypatch.setattr(
        _pipeline, "_find_claude_bin", lambda override=None: "/fake/claude"
    )
    monkeypatch.setattr(
        _pipeline, "_portable_timeout_bin", lambda override=None: Path("/fake/pt")
    )

    p = env_setup
    p_with_repo = type(p)(**{**p.__dict__, "repo_root": fake_repo})

    result = _pipeline.run_review_round(p_with_repo, 1, 0, engine_name="claude", config_path=cfg_path)
    assert result["ok"] is True
    assert result["engine"] == "claude"
    assert result["verdict"] == "approve"
    assert codex_calls == []  # codex 没被调


def test_run_review_round_claude_from_config_toml(
    env_setup, make_args, capsys, monkeypatch, fake_repo: Path, tmp_path: Path
):
    """配置文件 [review].engine = claude → 默认走 claude 引擎。"""
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")

    cfg_path = tmp_path / "kapi-cfg.toml"
    cfg_path.write_text(
        '[review]\nengine = "claude"\n[review.claude]\nmodel = "claude-opus-4-7"\n',
        encoding="utf-8",
    )

    monkeypatch.setattr(
        _pipeline,
        "_claude_exec",
        _stub_claude_writes_review({"verdict": "approve", "findings": []}),
    )
    monkeypatch.setattr(
        _pipeline, "_find_claude_bin", lambda override=None: "/fake/claude"
    )
    monkeypatch.setattr(
        _pipeline, "_portable_timeout_bin", lambda override=None: Path("/fake/pt")
    )

    p = env_setup
    p_with_repo = type(p)(**{**p.__dict__, "repo_root": fake_repo})

    result = _pipeline.run_review_round(p_with_repo, 1, 0, config_path=cfg_path)
    assert result["ok"] is True
    assert result["engine"] == "claude"


def test_run_review_round_claude_fails_then_retry_fails(
    env_setup, make_args, capsys, monkeypatch, fake_repo: Path, tmp_path: Path
):
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")

    # coder 与 review 用不同 model → 不同源，不触发 gen_not_orthogonal
    cfg_path = tmp_path / "kapi-diff-model.toml"
    cfg_path.write_text(
        '[coder]\nbackend = "claude"\nmodel = "claude-sonnet-4-5"\n'
        '[review]\nengine = "codex"\n[review.claude]\nmodel = "claude-opus-4-8"\n',
        encoding="utf-8",
    )

    calls = []

    def fail_claude(**kwargs):
        calls.append(1)
        return 65  # JSON 提取失败

    monkeypatch.setattr(_pipeline, "_claude_exec", fail_claude)
    monkeypatch.setattr(
        _pipeline, "_find_claude_bin", lambda override=None: "/fake/claude"
    )
    monkeypatch.setattr(
        _pipeline, "_portable_timeout_bin", lambda override=None: Path("/fake/pt")
    )

    p = env_setup
    p_with_repo = type(p)(**{**p.__dict__, "repo_root": fake_repo})

    result = _pipeline.run_review_round(
        p_with_repo, 1, 0, retries=1, engine_name="claude", config_path=cfg_path
    )
    assert result["ok"] is False
    assert result["error"] == "claude-exec-failed"
    assert result["engine"] == "claude"
    assert len(calls) == 2


def test_run_review_round_rejects_unknown_engine(
    env_setup, make_args, capsys, fake_repo: Path
):
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")
    p = env_setup
    p_with_repo = type(p)(**{**p.__dict__, "repo_root": fake_repo})
    with pytest.raises(ValueError, match="未知 review engine"):
        _pipeline.run_review_round(p_with_repo, 1, 0, engine_name="gemini")


# ============================================================
# round-0 双 pass 对抗式评审（change review-r0-adversarial-pass）
# ============================================================


def _stub_dispatch_by_path(pass1_payload: dict, pass2_payload: dict | None = None,
                           pass2_fail: bool = False):
    """按 review_out 文件名分派 pass1 / pass2 的 fake codex 调用。返回 (fake, calls)。"""
    calls = {"count": 0, "names": []}

    def fake(*, repo_root, schema_path, focus_text, review_out, events_out,
             timeout_sec, codex_bin, portable_timeout):
        calls["count"] += 1
        calls["names"].append(review_out.name)
        events_out.parent.mkdir(parents=True, exist_ok=True)
        events_out.write_text("ev\n", encoding="utf-8")
        if "pass2.adversarial" in review_out.name:
            if pass2_fail:
                return 1
            review_out.write_text(json.dumps(pass2_payload), encoding="utf-8")
            return 0
        review_out.write_text(json.dumps(pass1_payload), encoding="utf-8")
        return 0

    return fake, calls


def _capture_emit_review_round(monkeypatch):
    captured: list[dict] = []
    real = _pipeline._telemetry.emit_review_round

    def wrapper(**kwargs):
        captured.append(kwargs)
        return real(**kwargs)

    monkeypatch.setattr(_pipeline._telemetry, "emit_review_round", wrapper)
    return captured


def _adv_finding(sev="high", cat="concurrency", file="b.py", line="5"):
    return {
        "id": "F1", "severity": sev, "category": cat, "title": "t",
        "file": file, "line_range": line, "detail": "d", "recommendation": "r",
        "in_scope": True, "spec_attribution": "spec-silent",
    }


def _set_implement_commit(state_json: Path, commit: str = "deadbeef") -> None:
    s = json.loads(state_json.read_text())
    entry = s["progress"][0]
    entry.setdefault("phases", {})["implement"] = {"commit": commit}
    state_json.write_text(json.dumps(s), encoding="utf-8")


def test_run_review_round0_double_pass_success(
    env_setup, make_args, capsys, monkeypatch, fake_repo: Path
):
    """情形 1：双 pass 成功 → 合并、adversarial_pass_ran=True、count=pass2 blocking 数。"""
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")
    fake, calls = _stub_dispatch_by_path(
        {"verdict": "approve", "findings": []},
        {"verdict": "changes-requested", "findings": [_adv_finding()]},
    )
    monkeypatch.setattr(_pipeline, "_codex_exec", fake)
    monkeypatch.setattr(_pipeline, "_find_codex_bin", lambda override=None: "/fake/codex")
    monkeypatch.setattr(_pipeline, "_portable_timeout_bin", lambda override=None: Path("/fake/pt"))
    captured = _capture_emit_review_round(monkeypatch)

    p = env_setup
    p_with_repo = type(p)(**{**p.__dict__, "repo_root": fake_repo})
    result = _pipeline.run_review_round(p_with_repo, 1, 0)

    assert result["ok"] is True
    assert result["blocking"] == 1
    assert result["verdict"] == "changes-requested"
    assert calls["count"] == 2
    base = Path(result["review_json"]).parent
    assert (base / "round-0.review.pass1.json").is_file()
    assert (base / "round-0.review.pass2.adversarial.json").is_file()
    assert (base / "round-0.adversarial.focus.md").is_file()
    merged = json.loads((base / "round-0.review.json").read_text())
    assert len(merged["findings"]) == 1
    # telemetry
    assert captured[-1]["adversarial_pass_ran"] is True
    assert captured[-1]["adversarial_blocking_count"] == 1


def test_run_review_round0_pass2_fail_degrades(
    env_setup, make_args, capsys, monkeypatch, fake_repo: Path
):
    """情形 2：pass2 重试耗尽 → 降级 pass1-only、ok=True、adversarial_pass_ran=False/count=None。"""
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")
    fake, calls = _stub_dispatch_by_path(
        {"verdict": "changes-requested", "findings": [_adv_finding(file="a.py", cat="validation")]},
        pass2_fail=True,
    )
    monkeypatch.setattr(_pipeline, "_codex_exec", fake)
    monkeypatch.setattr(_pipeline, "_find_codex_bin", lambda override=None: "/fake/codex")
    monkeypatch.setattr(_pipeline, "_portable_timeout_bin", lambda override=None: Path("/fake/pt"))
    captured = _capture_emit_review_round(monkeypatch)

    p = env_setup
    p_with_repo = type(p)(**{**p.__dict__, "repo_root": fake_repo})
    result = _pipeline.run_review_round(p_with_repo, 1, 0, retries=1)

    assert result["ok"] is True
    assert result["blocking"] == 1  # 等价 pass1-only
    base = Path(result["review_json"]).parent
    # pass2 失败未落盘
    assert not (base / "round-0.review.pass2.adversarial.json").exists()
    merged = json.loads((base / "round-0.review.json").read_text())
    assert len(merged["findings"]) == 1
    assert captured[-1]["adversarial_pass_ran"] is False
    assert captured[-1]["adversarial_blocking_count"] is None


def test_run_review_round0_pass1_fail_no_pass2(
    env_setup, make_args, capsys, monkeypatch, fake_repo: Path
):
    """情形 3：pass1 失败 → 整轮失败、pass2 不执行、adversarial_pass_ran=False/count=None。"""
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")
    names: list[str] = []

    def fail_pass1(**kwargs):
        names.append(kwargs["review_out"].name)
        return 1

    monkeypatch.setattr(_pipeline, "_codex_exec", fail_pass1)
    monkeypatch.setattr(_pipeline, "_find_codex_bin", lambda override=None: "/fake/codex")
    monkeypatch.setattr(_pipeline, "_portable_timeout_bin", lambda override=None: Path("/fake/pt"))
    captured = _capture_emit_review_round(monkeypatch)

    p = env_setup
    p_with_repo = type(p)(**{**p.__dict__, "repo_root": fake_repo})
    result = _pipeline.run_review_round(p_with_repo, 1, 0, retries=1)

    assert result["ok"] is False
    assert all("pass2.adversarial" not in n for n in names)  # pass2 从未执行
    assert captured[-1]["adversarial_pass_ran"] is False
    assert captured[-1]["adversarial_blocking_count"] is None


def test_run_review_round0_disabled_single_call(
    env_setup, make_args, capsys, monkeypatch, fake_repo: Path, tmp_path: Path
):
    """情形 4：adversarial_round0=false → round-0 只调一次引擎、无 adversarial 产物。"""
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")
    cfg_path = tmp_path / "no-adv.toml"
    cfg_path.write_text('[review]\nadversarial_round0 = false\n', encoding="utf-8")
    fake, calls = _stub_dispatch_by_path({"verdict": "approve", "findings": []})
    monkeypatch.setattr(_pipeline, "_codex_exec", fake)
    monkeypatch.setattr(_pipeline, "_find_codex_bin", lambda override=None: "/fake/codex")
    monkeypatch.setattr(_pipeline, "_portable_timeout_bin", lambda override=None: Path("/fake/pt"))
    captured = _capture_emit_review_round(monkeypatch)

    p = env_setup
    p_with_repo = type(p)(**{**p.__dict__, "repo_root": fake_repo})
    result = _pipeline.run_review_round(p_with_repo, 1, 0, config_path=cfg_path)

    assert result["ok"] is True
    assert calls["count"] == 1
    base = Path(result["review_json"]).parent
    assert not (base / "round-0.review.pass2.adversarial.json").exists()
    assert not (base / "round-0.adversarial.focus.md").exists()
    assert not (base / "round-0.review.pass1.json").exists()  # 单通道直写最终路径
    assert captured[-1]["adversarial_pass_ran"] is False
    assert captured[-1]["adversarial_blocking_count"] is None


def test_run_review_round1_single_call_no_adversarial(
    env_setup, make_args, capsys, monkeypatch, fake_repo: Path
):
    """情形 5：round>=1 → 只调一次引擎、无 adversarial 产物、字段 False/None。"""
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")
    _set_implement_commit(env_setup.state_json)
    fake, calls = _stub_dispatch_by_path({"verdict": "approve", "findings": []})
    monkeypatch.setattr(_pipeline, "_codex_exec", fake)
    monkeypatch.setattr(_pipeline, "_find_codex_bin", lambda override=None: "/fake/codex")
    monkeypatch.setattr(_pipeline, "_portable_timeout_bin", lambda override=None: Path("/fake/pt"))
    captured = _capture_emit_review_round(monkeypatch)

    p = env_setup
    p_with_repo = type(p)(**{**p.__dict__, "repo_root": fake_repo})
    result = _pipeline.run_review_round(p_with_repo, 1, 1)

    assert result["ok"] is True
    assert calls["count"] == 1
    assert all("adversarial" not in n for n in calls["names"])
    base = Path(result["review_json"]).parent
    assert not list(base.glob("*.adversarial.*"))
    assert captured[-1]["adversarial_pass_ran"] is False
    assert captured[-1]["adversarial_blocking_count"] is None


# ------------------------------------------------------------
# pass2 产出合法 JSON 但非法 REVIEW_SCHEMA → MUST 降级（不当作成功）
# 覆盖 finding F1（category=validation）：合法 JSON 语法 != 合法 review 结构。
# ------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_pass2, why",
    [
        ({"verdict": "approve"}, "缺 findings 必填字段"),
        ({"verdict": "approve", "findings": "nope"}, "findings 非数组"),
        (
            {
                "verdict": "changes-requested",
                "findings": [{"id": "F1", "severity": "high", "title": "t"}],
            },
            "finding 缺必填字段（category/file/... 缺失）",
        ),
    ],
)
def test_run_review_round0_pass2_invalid_schema_degrades(
    env_setup, make_args, capsys, monkeypatch, fake_repo: Path, bad_pass2, why
):
    """pass2 返回合法 JSON 但非法 schema → 重试耗尽后降级 pass1-only。

    回归 F1：旧代码只 json.loads 不校验 schema，非法 schema 会走成功路径
    （被 merge 成空 pass2 并 adversarial_pass_ran=True，或让 merge/parse 抛 ValueError
    绕过降级）。修复后应等价情形 2：ok=True、pass1-only、adversarial_pass_ran=False/count=None。
    """
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")
    fake, calls = _stub_dispatch_by_path(
        {"verdict": "changes-requested",
         "findings": [_adv_finding(file="a.py", cat="validation")]},
        pass2_payload=bad_pass2,
    )
    monkeypatch.setattr(_pipeline, "_codex_exec", fake)
    monkeypatch.setattr(_pipeline, "_find_codex_bin", lambda override=None: "/fake/codex")
    monkeypatch.setattr(_pipeline, "_portable_timeout_bin", lambda override=None: Path("/fake/pt"))
    captured = _capture_emit_review_round(monkeypatch)

    p = env_setup
    p_with_repo = type(p)(**{**p.__dict__, "repo_root": fake_repo})
    result = _pipeline.run_review_round(p_with_repo, 1, 0, retries=1)

    assert result["ok"] is True, why
    assert result["blocking"] == 1  # 等价 pass1-only（pass2 被降级为空替身）
    base = Path(result["review_json"]).parent
    merged = json.loads((base / "round-0.review.json").read_text())
    assert len(merged["findings"]) == 1
    # pass2 校验失败耗尽 retries → 每次都重试（retries=1 → 2 次 pass2 调用）
    assert sum(1 for n in calls["names"] if "pass2.adversarial" in n) == 2
    assert captured[-1]["adversarial_pass_ran"] is False
    assert captured[-1]["adversarial_blocking_count"] is None


def test_run_review_round0_pass1_invalid_schema_no_pass2(
    env_setup, make_args, capsys, monkeypatch, fake_repo: Path
):
    """pass1 返回合法 JSON 但非法 schema → 整轮失败、pass2 MUST NOT 执行。

    回归 F1 的第二面：旧代码 pass1 非法 schema 时仍会执行 pass2、直到 parse_review
    才失败，违反"pass1 失败则 pass2 不执行"。修复后 pass1 schema 校验失败即耗尽 retries
    走既有 ok=False 路径，pass2 从未被调用。
    """
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")
    fake, calls = _stub_dispatch_by_path(
        {"verdict": "approve"},  # 合法 JSON，缺 findings → 非法 schema
    )
    monkeypatch.setattr(_pipeline, "_codex_exec", fake)
    monkeypatch.setattr(_pipeline, "_find_codex_bin", lambda override=None: "/fake/codex")
    monkeypatch.setattr(_pipeline, "_portable_timeout_bin", lambda override=None: Path("/fake/pt"))
    captured = _capture_emit_review_round(monkeypatch)

    p = env_setup
    p_with_repo = type(p)(**{**p.__dict__, "repo_root": fake_repo})
    result = _pipeline.run_review_round(p_with_repo, 1, 0, retries=1)

    assert result["ok"] is False
    assert result["error"] == "codex-exec-failed"
    assert all("pass2.adversarial" not in n for n in calls["names"])  # pass2 从未执行
    assert captured[-1]["adversarial_pass_ran"] is False
    assert captured[-1]["adversarial_blocking_count"] is None


# ============================================================
# implement record
# ============================================================


def test_record_implement_success(env_setup, make_args, capsys, fake_repo: Path):
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")

    # 创建一个真实 commit 用作 commit 校验
    (fake_repo / "f.txt").write_text("x")
    subprocess.run(["git", "add", "f.txt"], cwd=fake_repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "feat: x"], cwd=fake_repo, check=True)
    commit = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=fake_repo, capture_output=True, text=True
    ).stdout.strip()

    p = env_setup
    p_with_repo = type(p)(**{**p.__dict__, "repo_root": fake_repo})

    summary = p.run_dir / "001-add-foo" / "implement.summary.md"
    summary.parent.mkdir(parents=True, exist_ok=True)
    summary.write_text("# impl summary\n")

    result_line = f"RESULT: commit={commit} tasks=3 tests=pass summary={summary} notes=ok"
    result = _pipeline.record_implement(p_with_repo, 1, result_line)
    assert result["ok"] is True
    assert result["commit"] == commit

    s = json.loads(p.state_json.read_text())
    entry = s["progress"][0]
    assert entry["phases"]["implement"]["status"] == "done"
    assert entry["status"] == "reviewing"
    assert entry["implement_commit"] == commit


def test_record_implement_failed_tests(env_setup, make_args, capsys, fake_repo: Path):
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")
    p = env_setup
    p_with_repo = type(p)(**{**p.__dict__, "repo_root": fake_repo})
    result_line = "RESULT: commit=- tasks=0 tests=fail summary=- notes=bug"
    result = _pipeline.record_implement(p_with_repo, 1, result_line, require_summary=False)
    assert result["ok"] is False
    assert result["error"] == "implementer-failed"
    s = json.loads(p.state_json.read_text())
    assert s["progress"][0]["status"] == "failed"


def test_record_implement_summary_missing(env_setup, make_args, capsys, fake_repo: Path):
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")
    # 真实 commit
    (fake_repo / "g.txt").write_text("y")
    subprocess.run(["git", "add", "."], cwd=fake_repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "y"], cwd=fake_repo, check=True)
    commit = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=fake_repo, capture_output=True, text=True
    ).stdout.strip()

    p = env_setup
    p_with_repo = type(p)(**{**p.__dict__, "repo_root": fake_repo})
    result_line = f"RESULT: commit={commit} tasks=1 tests=pass summary=/nonexistent.md notes=-"
    result = _pipeline.record_implement(p_with_repo, 1, result_line)
    assert result["ok"] is False
    assert result["error"] == "summary-missing"


# ============================================================
# change coder-test-tampering-gate task 3.x：record_implement 装订前硬门
# ============================================================


def _write_test_and_commit(repo: Path, rel: str, content: str, message: str) -> str:
    fp = repo / rel
    fp.parent.mkdir(parents=True, exist_ok=True)
    fp.write_text(content, encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", message], cwd=repo, check=True)
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True
    ).stdout.strip()


def test_record_implement_tampering_gate_baseline_absent_no_phase_enter(
    env_setup, make_args, capsys, fake_repo: Path
):
    """implement phase 从未 enter（无 phase_enter_head）→ 基线缺失，硬门跳过，正常放行。

    F2（round-4 fix，security）：这是 design.md 认定的**唯一**允许降级放行的
    baseline-absent 情形，须留下可观察记录（``test_tampering_baseline_absent``），
    MUST NOT 无声无息——与 fix-rN 缺失基线时 MUST fail-closed（见
    ``test_record_fix_tampering_gate_missing_baseline_*`` 系列）形成对照。
    """
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")
    commit = _write_test_and_commit(fake_repo, "tests/test_a.py", "def test_a():\n    assert 1\n", "add test")

    p_with_repo = type(env_setup)(**{**env_setup.__dict__, "repo_root": fake_repo})
    summary = env_setup.run_dir / "001-add-foo" / "implement.summary.md"
    summary.parent.mkdir(parents=True, exist_ok=True)
    summary.write_text("# impl summary\n")

    result_line = f"RESULT: commit={commit} tasks=1 tests=pass summary={summary} notes=-"
    result = _pipeline.record_implement(p_with_repo, 1, result_line)
    assert result["ok"] is True

    state = json.loads(env_setup.state_json.read_text(encoding="utf-8"))
    impl_phase = state["progress"][0]["phases"]["implement"]
    assert impl_phase["status"] == "done"
    assert impl_phase.get("test_tampering_baseline_absent") is True


def test_record_implement_tampering_gate_empty_candidates_no_ack_required_no_persistence(
    env_setup, make_args, capsys, fake_repo: Path
):
    """基线存在但本轮改动不触及测试文件 → 候选集合为空，不要求 ack，不写候选文件/标记。"""
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")
    p_with_repo = type(env_setup)(**{**env_setup.__dict__, "repo_root": fake_repo})
    _write_test_and_commit(fake_repo, "tests/test_a.py", "def test_a():\n    assert 1\n", "baseline")
    _pipeline._do_phase_enter(p_with_repo, 1, "implement")
    commit = _write_test_and_commit(fake_repo, "src/foo.py", "x = 1\n", "unrelated src change")

    base = env_setup.run_dir / "001-add-foo"
    base.mkdir(parents=True, exist_ok=True)
    summary = base / "implement.summary.md"
    summary.write_text("# impl summary\n")

    result_line = f"RESULT: commit={commit} tasks=1 tests=pass summary={summary} notes=-"
    result = _pipeline.record_implement(p_with_repo, 1, result_line)
    assert result["ok"] is True

    state = json.loads(env_setup.state_json.read_text(encoding="utf-8"))
    impl_phase = state["progress"][0]["phases"]["implement"]
    assert "test_tampering_candidates_written" not in impl_phase
    assert "test_tampering_candidates_count" not in impl_phase
    assert not (base / "test-tampering-candidates.json").exists()


def test_record_implement_tampering_gate_rejects_undeclared_candidates(
    env_setup, make_args, capsys, fake_repo: Path
):
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")
    p_with_repo = type(env_setup)(**{**env_setup.__dict__, "repo_root": fake_repo})

    _write_test_and_commit(
        fake_repo, "tests/test_a.py", "def test_a():\n    assert 1\n\n\ndef test_b():\n    assert 1\n", "baseline tests"
    )
    _pipeline._do_phase_enter(p_with_repo, 1, "implement")

    commit = _write_test_and_commit(
        fake_repo, "tests/test_a.py", "def test_a():\n    assert 1\n", "delete test_b"
    )

    summary = env_setup.run_dir / "001-add-foo" / "implement.summary.md"
    summary.parent.mkdir(parents=True, exist_ok=True)
    summary.write_text("# impl summary\n")

    result_line = f"RESULT: commit={commit} tasks=1 tests=pass summary={summary} notes=-"
    result = _pipeline.record_implement(p_with_repo, 1, result_line)
    assert result["ok"] is False
    assert result["error"] == "test-tampering-undeclared"
    assert result["candidates"] == [
        {"path": "tests/test_a.py", "qualified_id": "test_b", "signals": ["identifier-vanished"]}
    ]

    state = json.loads(env_setup.state_json.read_text(encoding="utf-8"))
    assert state["progress"][0]["phases"]["implement"]["status"] == "failed"
    assert state["progress"][0]["phases"]["implement"]["reason"] == "test-tampering-undeclared"


def test_record_implement_tampering_gate_passes_with_full_declaration(
    env_setup, make_args, capsys, fake_repo: Path
):
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")
    p_with_repo = type(env_setup)(**{**env_setup.__dict__, "repo_root": fake_repo})

    _write_test_and_commit(
        fake_repo, "tests/test_a.py", "def test_a():\n    assert 1\n\n\ndef test_b():\n    assert 1\n", "baseline tests"
    )
    _pipeline._do_phase_enter(p_with_repo, 1, "implement")

    commit = _write_test_and_commit(
        fake_repo, "tests/test_a.py", "def test_a():\n    assert 1\n", "delete test_b"
    )

    base = env_setup.run_dir / "001-add-foo"
    base.mkdir(parents=True, exist_ok=True)
    summary = base / "implement.summary.md"
    summary.write_text("# impl summary\n")
    ack_path = base / "test-tampering-ack.json"
    ack_path.write_text(
        json.dumps(
            [
                {
                    "path": "tests/test_a.py",
                    "qualified_id": "test_b",
                    "reason": "moved to tests/test_c.py",
                    "replacement_coverage": "tests/test_c.py::test_b",
                }
            ]
        ),
        encoding="utf-8",
    )

    result_line = (
        f"RESULT: commit={commit} tasks=1 tests=pass summary={summary} "
        f"notes=- test_tampering_ack={ack_path}"
    )
    result = _pipeline.record_implement(p_with_repo, 1, result_line)
    assert result["ok"] is True

    state = json.loads(env_setup.state_json.read_text(encoding="utf-8"))
    impl_phase = state["progress"][0]["phases"]["implement"]
    assert impl_phase["status"] == "done"
    assert impl_phase["test_tampering_candidates_written"] is True
    assert impl_phase["test_tampering_candidates_count"] == 1

    candidates_path = base / "test-tampering-candidates.json"
    assert candidates_path.is_file()
    persisted = json.loads(candidates_path.read_text(encoding="utf-8"))
    assert persisted == [
        {
            "path": "tests/test_a.py",
            "qualified_id": "test_b",
            "signals": ["identifier-vanished"],
            "reason": "moved to tests/test_c.py",
            "replacement_coverage": "tests/test_c.py::test_b",
        }
    ]


def test_record_implement_tampering_gate_wrong_ack_path_treated_as_undeclared(
    env_setup, make_args, capsys, fake_repo: Path, tmp_path: Path
):
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")
    p_with_repo = type(env_setup)(**{**env_setup.__dict__, "repo_root": fake_repo})

    _write_test_and_commit(fake_repo, "tests/test_a.py", "def test_a():\n    assert 1\n", "baseline")
    _pipeline._do_phase_enter(p_with_repo, 1, "implement")
    commit = _write_test_and_commit(fake_repo, "tests/test_a.py", "", "delete all")

    base = env_setup.run_dir / "001-add-foo"
    base.mkdir(parents=True, exist_ok=True)
    summary = base / "implement.summary.md"
    summary.write_text("# impl summary\n")
    bad_ack = tmp_path / "elsewhere.json"
    bad_ack.write_text(
        json.dumps([{"path": "tests/test_a.py", "qualified_id": "test_a", "reason": "x", "replacement_coverage": "y"}]),
        encoding="utf-8",
    )

    result_line = (
        f"RESULT: commit={commit} tasks=1 tests=pass summary={summary} "
        f"notes=- test_tampering_ack={bad_ack}"
    )
    result = _pipeline.record_implement(p_with_repo, 1, result_line)
    assert result["ok"] is False
    assert result["error"] == "test-tampering-undeclared"
    assert len(result["candidates"]) == 1


def test_record_implement_tampering_gate_invalid_utf8_ack_treated_as_undeclared(
    env_setup, make_args, capsys, fake_repo: Path
):
    """F1 端到端回归（round-3 fix，error-handling）：ACK 文件路径正确（与
    expected_ack_path 完全匹配），但文件内容是非法 UTF-8 字节（模拟写入损坏/
    编辑器截断）。修复前，``load_ack_declarations`` 内未捕获的
    UnicodeDecodeError 会在覆盖检查与 ``_do_phase_exit`` 之前让 record_implement
    整体异常退出（未结构化崩溃）；修复后 MUST 与"非法 JSON"同等对待——降级为
    空声明，候选集合视为完全未覆盖，走既有的 test-tampering-undeclared
    fail-closed 路径（record 正常返回结构化失败结果，不抛出未捕获异常）。"""
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")
    p_with_repo = type(env_setup)(**{**env_setup.__dict__, "repo_root": fake_repo})

    _write_test_and_commit(
        fake_repo, "tests/test_a.py", "def test_a():\n    assert 1\n\n\ndef test_b():\n    assert 1\n", "baseline tests"
    )
    _pipeline._do_phase_enter(p_with_repo, 1, "implement")

    commit = _write_test_and_commit(
        fake_repo, "tests/test_a.py", "def test_a():\n    assert 1\n", "delete test_b"
    )

    base = env_setup.run_dir / "001-add-foo"
    base.mkdir(parents=True, exist_ok=True)
    summary = base / "implement.summary.md"
    summary.write_text("# impl summary\n")
    ack_path = base / "test-tampering-ack.json"
    # 真实写入非法 UTF-8 字节（0xff 不是任何合法 UTF-8 序列的起始字节），
    # 不 mock 任何 I/O，直接触发 load_ack_declarations 内部真实的解码路径。
    ack_path.write_bytes(b'[{"path": "tests/test_a.py"\xff\xfe, "qualified_id": "test_b"}]')

    result_line = (
        f"RESULT: commit={commit} tasks=1 tests=pass summary={summary} "
        f"notes=- test_tampering_ack={ack_path}"
    )
    result = _pipeline.record_implement(p_with_repo, 1, result_line)
    assert result["ok"] is False
    assert result["error"] == "test-tampering-undeclared"
    assert result["candidates"] == [
        {"path": "tests/test_a.py", "qualified_id": "test_b", "signals": ["identifier-vanished"]}
    ]

    state = json.loads(env_setup.state_json.read_text(encoding="utf-8"))
    assert state["progress"][0]["phases"]["implement"]["status"] == "failed"
    assert state["progress"][0]["phases"]["implement"]["reason"] == "test-tampering-undeclared"


def test_record_implement_tampering_gate_range_unreadable_rejects(
    env_setup, make_args, capsys, fake_repo: Path, monkeypatch
):
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")
    p_with_repo = type(env_setup)(**{**env_setup.__dict__, "repo_root": fake_repo})
    _pipeline._do_phase_enter(p_with_repo, 1, "implement")
    commit = _write_test_and_commit(fake_repo, "f.txt", "x", "unrelated")

    summary = env_setup.run_dir / "001-add-foo" / "implement.summary.md"
    summary.parent.mkdir(parents=True, exist_ok=True)
    summary.write_text("# impl summary\n")

    from kapi import test_tampering as _tt

    def boom(repo_root, base_ref, commit_ref):
        raise _tt.RangeUnreadableError("boom")

    monkeypatch.setattr(_pipeline._test_tampering, "detect_candidates", boom)

    result_line = f"RESULT: commit={commit} tasks=1 tests=pass summary={summary} notes=-"
    result = _pipeline.record_implement(p_with_repo, 1, result_line)
    assert result["ok"] is False
    assert result["error"] == "test-tampering-range-unreadable"

    state = json.loads(env_setup.state_json.read_text(encoding="utf-8"))
    assert state["progress"][0]["phases"]["implement"]["status"] == "failed"


def test_record_implement_tampering_gate_persist_compensation_success(
    env_setup, make_args, capsys, fake_repo: Path, monkeypatch
):
    """第二步（最终装订，含标记写入）失败时，删除已写候选文件补偿成功 → status=failed。"""
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")
    p_with_repo = type(env_setup)(**{**env_setup.__dict__, "repo_root": fake_repo})

    _write_test_and_commit(fake_repo, "tests/test_a.py", "def test_a():\n    assert 1\n", "baseline")
    _pipeline._do_phase_enter(p_with_repo, 1, "implement")
    commit = _write_test_and_commit(fake_repo, "tests/test_a.py", "", "delete all")

    base = env_setup.run_dir / "001-add-foo"
    base.mkdir(parents=True, exist_ok=True)
    summary = base / "implement.summary.md"
    summary.write_text("# impl summary\n")
    ack_path = base / "test-tampering-ack.json"
    ack_path.write_text(
        json.dumps([{"path": "tests/test_a.py", "qualified_id": "test_a", "reason": "x", "replacement_coverage": "y"}]),
        encoding="utf-8",
    )

    real_do_phase_exit = _pipeline._do_phase_exit
    call_count = {"n": 0}

    def flaky_do_phase_exit(*args, **kwargs):
        call_count["n"] += 1
        if call_count["n"] == 1:
            raise RuntimeError("simulated state write failure")
        return real_do_phase_exit(*args, **kwargs)

    monkeypatch.setattr(_pipeline, "_do_phase_exit", flaky_do_phase_exit)

    result_line = (
        f"RESULT: commit={commit} tasks=1 tests=pass summary={summary} "
        f"notes=- test_tampering_ack={ack_path}"
    )
    result = _pipeline.record_implement(p_with_repo, 1, result_line)
    assert result["ok"] is False
    assert result["error"] == "test-tampering-persist-failed"

    candidates_path = base / "test-tampering-candidates.json"
    assert not candidates_path.exists()

    state = json.loads(env_setup.state_json.read_text(encoding="utf-8"))
    assert state["progress"][0]["phases"]["implement"]["status"] == "failed"


def test_record_implement_tampering_gate_persist_compensation_failure_is_dirty(
    env_setup, make_args, capsys, fake_repo: Path, monkeypatch
):
    """补偿本身也失败（如删除文件报错）→ status=failed-dirty，独立错误码，允许遗留。"""
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")
    p_with_repo = type(env_setup)(**{**env_setup.__dict__, "repo_root": fake_repo})

    _write_test_and_commit(fake_repo, "tests/test_a.py", "def test_a():\n    assert 1\n", "baseline")
    _pipeline._do_phase_enter(p_with_repo, 1, "implement")
    commit = _write_test_and_commit(fake_repo, "tests/test_a.py", "", "delete all")

    base = env_setup.run_dir / "001-add-foo"
    base.mkdir(parents=True, exist_ok=True)
    summary = base / "implement.summary.md"
    summary.write_text("# impl summary\n")
    ack_path = base / "test-tampering-ack.json"
    ack_path.write_text(
        json.dumps([{"path": "tests/test_a.py", "qualified_id": "test_a", "reason": "x", "replacement_coverage": "y"}]),
        encoding="utf-8",
    )

    real_do_phase_exit = _pipeline._do_phase_exit
    call_count = {"n": 0}

    def flaky_do_phase_exit(*args, **kwargs):
        call_count["n"] += 1
        if call_count["n"] == 1:
            raise RuntimeError("simulated state write failure")
        return real_do_phase_exit(*args, **kwargs)

    monkeypatch.setattr(_pipeline, "_do_phase_exit", flaky_do_phase_exit)

    from pathlib import Path as _Path

    real_unlink = _Path.unlink

    def flaky_unlink(self, *args, **kwargs):
        if self == base / "test-tampering-candidates.json":
            raise OSError("simulated unlink failure")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(_Path, "unlink", flaky_unlink)

    result_line = (
        f"RESULT: commit={commit} tasks=1 tests=pass summary={summary} "
        f"notes=- test_tampering_ack={ack_path}"
    )
    result = _pipeline.record_implement(p_with_repo, 1, result_line)
    assert result["ok"] is False
    assert result["error"] == "test-tampering-persist-compensation-failed"
    assert (base / "test-tampering-candidates.json").exists()  # 明确允许遗留

    state = json.loads(env_setup.state_json.read_text(encoding="utf-8"))
    assert state["progress"][0]["phases"]["implement"]["status"] == "failed-dirty"


def test_record_implement_tampering_gate_resubmit_after_failed_dirty_overwrites_leftover(
    env_setup, make_args, capsys, fake_repo: Path, monkeypatch
):
    """7.1d（round-1 fix，见 F5）：failed-dirty 遗留部分产物后，phase 重入并再次以
    完整申报重交（两步 I/O 均正常）→ 候选申报文件与标记/计数字段以本次写入内容
    整体覆盖，不含上一次遗留内容的残留字段；装订以 status="done" 结束。"""
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")
    p_with_repo = type(env_setup)(**{**env_setup.__dict__, "repo_root": fake_repo})

    _write_test_and_commit(fake_repo, "tests/test_a.py", "def test_a():\n    assert 1\n", "baseline")
    _pipeline._do_phase_enter(p_with_repo, 1, "implement")
    commit = _write_test_and_commit(fake_repo, "tests/test_a.py", "", "delete all")

    base = env_setup.run_dir / "001-add-foo"
    base.mkdir(parents=True, exist_ok=True)
    summary = base / "implement.summary.md"
    summary.write_text("# impl summary\n")
    ack_path = base / "test-tampering-ack.json"
    ack_path.write_text(
        json.dumps(
            [{"path": "tests/test_a.py", "qualified_id": "test_a", "reason": "stale-leftover-reason", "replacement_coverage": "stale-leftover-coverage"}]
        ),
        encoding="utf-8",
    )

    # 第一次尝试：制造 failed-dirty（同 test_record_implement_tampering_gate_persist_compensation_failure_is_dirty）。
    real_do_phase_exit = _pipeline._do_phase_exit
    call_count = {"n": 0}

    def flaky_do_phase_exit(*args, **kwargs):
        call_count["n"] += 1
        if call_count["n"] == 1:
            raise RuntimeError("simulated state write failure")
        return real_do_phase_exit(*args, **kwargs)

    monkeypatch.setattr(_pipeline, "_do_phase_exit", flaky_do_phase_exit)

    from pathlib import Path as _Path

    real_unlink = _Path.unlink

    def flaky_unlink(self, *args, **kwargs):
        if self == base / "test-tampering-candidates.json":
            raise OSError("simulated unlink failure")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(_Path, "unlink", flaky_unlink)

    result_line = (
        f"RESULT: commit={commit} tasks=1 tests=pass summary={summary} "
        f"notes=- test_tampering_ack={ack_path}"
    )
    first = _pipeline.record_implement(p_with_repo, 1, result_line)
    assert first["ok"] is False
    assert first["error"] == "test-tampering-persist-compensation-failed"

    leftover_content = json.loads((base / "test-tampering-candidates.json").read_text(encoding="utf-8"))
    assert leftover_content[0]["reason"] == "stale-leftover-reason"

    state = json.loads(env_setup.state_json.read_text(encoding="utf-8"))
    assert state["progress"][0]["phases"]["implement"]["status"] == "failed-dirty"

    # 撤销 monkeypatch，模拟 phase 真实重入（重派/重交）+ 新申报（内容与遗留不同）。
    monkeypatch.undo()

    _pipeline._do_phase_enter(p_with_repo, 1, "implement")
    ack_path.write_text(
        json.dumps(
            [{"path": "tests/test_a.py", "qualified_id": "test_a", "reason": "fresh-reason", "replacement_coverage": "fresh-coverage"}]
        ),
        encoding="utf-8",
    )
    second = _pipeline.record_implement(p_with_repo, 1, result_line)
    assert second["ok"] is True

    final_content = json.loads((base / "test-tampering-candidates.json").read_text(encoding="utf-8"))
    assert final_content == [
        {
            "path": "tests/test_a.py",
            "qualified_id": "test_a",
            "signals": ["identifier-vanished"],
            "reason": "fresh-reason",
            "replacement_coverage": "fresh-coverage",
        }
    ]

    state = json.loads(env_setup.state_json.read_text(encoding="utf-8"))
    impl_phase = state["progress"][0]["phases"]["implement"]
    assert impl_phase["status"] == "done"
    assert impl_phase["test_tampering_candidates_written"] is True
    assert impl_phase["test_tampering_candidates_count"] == 1


def test_record_implement_tampering_gate_real_partial_commit_not_treated_as_lost(
    env_setup, make_args, capsys, fake_repo: Path, monkeypatch
):
    """F8（round-1 fix，真实回归）：`_do_phase_exit` 的 `_state.update_state` 真实成功
    落盘（state.json 上 status=done + candidates_written=true 已经写入磁盘）后，其后的
    `_events.append_event` 才抛错——不是 mock 掉整个 `_do_phase_exit` 在任何副作用之前
    直接抛错（那是此前测试覆盖的、reviewer 指出"未覆盖真实部分提交"的场景）。

    修复前：except 分支无条件删除已写候选文件、把已经是 done 的记录覆盖回 failed，
    产生"磁盘上 status 曾短暂为 done+candidates_written=true 但候选文件已被误删"的
    真实不一致；且把一次已经成功的装订误判为失败返回给调用方。
    修复后：重新读取磁盘持久化状态确认已经是 done + 完整候选计数 → 直接判定为成功，
    不删除候选文件、不覆盖状态。
    """
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")
    p_with_repo = type(env_setup)(**{**env_setup.__dict__, "repo_root": fake_repo})

    _write_test_and_commit(fake_repo, "tests/test_a.py", "def test_a():\n    assert 1\n", "baseline")
    _pipeline._do_phase_enter(p_with_repo, 1, "implement")
    commit = _write_test_and_commit(fake_repo, "tests/test_a.py", "", "delete all")

    base = env_setup.run_dir / "001-add-foo"
    base.mkdir(parents=True, exist_ok=True)
    summary = base / "implement.summary.md"
    summary.write_text("# impl summary\n")
    ack_path = base / "test-tampering-ack.json"
    ack_path.write_text(
        json.dumps([{"path": "tests/test_a.py", "qualified_id": "test_a", "reason": "x", "replacement_coverage": "y"}]),
        encoding="utf-8",
    )

    real_append_event = _pipeline._events.append_event

    def flaky_append_event(per_change_file, run_events_file, event):
        # 让真实的 _state.update_state 先完整落盘（真实部分提交），再在紧随其后的
        # events 写入这一步抛错——不同于 mock 整个 _do_phase_exit 在任何副作用前抛错。
        if event.get("phase") == "implement" and str(event.get("event", "")).endswith(".done"):
            raise RuntimeError("simulated events append failure after real state commit")
        return real_append_event(per_change_file, run_events_file, event)

    monkeypatch.setattr(_pipeline._events, "append_event", flaky_append_event)

    result_line = (
        f"RESULT: commit={commit} tasks=1 tests=pass summary={summary} "
        f"notes=- test_tampering_ack={ack_path}"
    )
    result = _pipeline.record_implement(p_with_repo, 1, result_line)

    # 状态其实已经真实落盘成功——MUST 视为成功，MUST NOT 误判为失败。
    assert result["ok"] is True

    state = json.loads(env_setup.state_json.read_text(encoding="utf-8"))
    impl_phase = state["progress"][0]["phases"]["implement"]
    assert impl_phase["status"] == "done"
    assert impl_phase["test_tampering_candidates_written"] is True
    assert impl_phase["test_tampering_candidates_count"] == 1

    # 候选文件 MUST NOT 被误删（状态与文件一致，属于真实部分提交后的合法成功态）。
    candidates_path = base / "test-tampering-candidates.json"
    assert candidates_path.is_file()


def test_record_implement_tampering_gate_undeclared_rejection_survives_real_reentry(
    env_setup, make_args, capsys, fake_repo: Path
):
    """tasks.md 2.3b / F3（round-2 fix，权威任务指定的端到端验收场景，见 finding F3）：

    `phase_enter_head=H0` 首次捕获 → coder 产生篡改 commit `C1`（`test_c1` 消失）→
    `record_implement` 检出候选非空但缺 `test_tampering_ack`，装订被拒绝（真实执行
    `test-tampering-undeclared` 分支，不 mock 任何底层 I/O）→ phase **真实重入**
    （直接调用 `_do_phase_enter`，不修改任何代码、不提供任何申报）→ 再次
    `record_implement`（仍不带 `test_tampering_ack`）→ 检出区间 MUST 仍为
    `H0 → 当前 commit`，此前候选（`test_c1` 消失）MUST 仍出现在候选集合中、
    仍被拒绝——证明基线未因重入被重置为 `C1`（那样会让候选集合归零、硬门被绕过）。
    """
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")
    p_with_repo = type(env_setup)(**{**env_setup.__dict__, "repo_root": fake_repo})

    # H0：基线捕获——两个测试标识均存在。
    _write_test_and_commit(
        fake_repo,
        "tests/test_a.py",
        "def test_keep():\n    assert 1\n\n\ndef test_c1():\n    assert 1\n",
        "baseline (H0)",
    )
    _pipeline._do_phase_enter(p_with_repo, 1, "implement")

    state_before = json.loads(env_setup.state_json.read_text(encoding="utf-8"))
    h0 = state_before["progress"][0]["phases"]["implement"]["phase_enter_head"]
    assert h0

    base = env_setup.run_dir / "001-add-foo"
    base.mkdir(parents=True, exist_ok=True)
    summary = base / "implement.summary.md"
    summary.write_text("# impl summary\n")

    # C1：篡改 commit——test_c1 消失，未提供任何申报。
    commit_c1 = _write_test_and_commit(
        fake_repo, "tests/test_a.py", "def test_keep():\n    assert 1\n", "delete test_c1 (C1)"
    )

    result_line_no_ack = f"RESULT: commit={commit_c1} tasks=1 tests=pass summary={summary} notes=-"

    first = _pipeline.record_implement(p_with_repo, 1, result_line_no_ack)
    assert first["ok"] is False
    assert first["error"] == "test-tampering-undeclared"
    assert first["candidates"] == [
        {"path": "tests/test_a.py", "qualified_id": "test_c1", "signals": ["identifier-vanished"]}
    ]

    state_after_first = json.loads(env_setup.state_json.read_text(encoding="utf-8"))
    impl_after_first = state_after_first["progress"][0]["phases"]["implement"]
    assert impl_after_first["status"] == "failed"
    assert impl_after_first["reason"] == "test-tampering-undeclared"
    assert impl_after_first["phase_enter_head"] == h0

    # 真实重入：不修改任何代码、不提供任何申报，直接重派/重入 phase。
    _pipeline._do_phase_enter(p_with_repo, 1, "implement")

    state_after_reenter = json.loads(env_setup.state_json.read_text(encoding="utf-8"))
    impl_after_reenter = state_after_reenter["progress"][0]["phases"]["implement"]
    # phase_enter_head MUST NOT 被重入时刻的新 HEAD（等于 C1）覆盖——仍须是 H0。
    assert impl_after_reenter["phase_enter_head"] == h0
    assert impl_after_reenter["phase_enter_head"] != commit_c1
    assert impl_after_reenter["status"] == "in-progress"

    # 直接重交同一 C1（不修改任何代码、不提供任何申报）。
    second = _pipeline.record_implement(p_with_repo, 1, result_line_no_ack)
    assert second["ok"] is False
    assert second["error"] == "test-tampering-undeclared"
    # 同一候选仍存在——基线未被抹除/重置绕过硬门。
    assert second["candidates"] == [
        {"path": "tests/test_a.py", "qualified_id": "test_c1", "signals": ["identifier-vanished"]}
    ]

    state_after_second = json.loads(env_setup.state_json.read_text(encoding="utf-8"))
    impl_after_second = state_after_second["progress"][0]["phases"]["implement"]
    assert impl_after_second["status"] == "failed"
    assert impl_after_second["reason"] == "test-tampering-undeclared"
    assert impl_after_second["phase_enter_head"] == h0


def test_record_implement_tampering_gate_stale_done_state_from_prior_commit_not_treated_as_success(
    env_setup, make_args, capsys, fake_repo: Path, monkeypatch
):
    """F2（round-2 fix，partial-failure，真实回归）：`_test_tampering_gate_and_finalize`
    的补偿核对分支仅核对 status=="done" / candidates_written / count，未确认该持久化
    记录属于**本次**装订尝试。预置一条**上一轮遗留的** done 记录（commit=旧 commit、
    count 与本次候选数量恰好相同），本次装订在把新 commit 写入 state 之前真实失败
    （`_do_phase_exit` 抛错，第一步 state 落盘也未完成——不同于 F8 覆盖的"第一步已
    成功、只是第二步 events 失败"场景）→ 重新读取磁盘命中的是旧 commit 的 done 记录
    → MUST NOT 被误判为"本次装订成功"（旧记录的 commit 与本次 commit 不一致）。
    """
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")
    p_with_repo = type(env_setup)(**{**env_setup.__dict__, "repo_root": fake_repo})

    _write_test_and_commit(fake_repo, "tests/test_a.py", "def test_a():\n    assert 1\n", "baseline")
    _pipeline._do_phase_enter(p_with_repo, 1, "implement")
    stale_commit = _write_test_and_commit(fake_repo, "tests/test_a.py", "", "delete all (stale)")

    base = env_setup.run_dir / "001-add-foo"
    base.mkdir(parents=True, exist_ok=True)
    summary = base / "implement.summary.md"
    summary.write_text("# impl summary\n")
    ack_path = base / "test-tampering-ack.json"
    ack_path.write_text(
        json.dumps([{"path": "tests/test_a.py", "qualified_id": "test_a", "reason": "x", "replacement_coverage": "y"}]),
        encoding="utf-8",
    )

    # 先让上一轮真实成功装订一次，磁盘上留下 status=done + written=true + commit=stale_commit
    # + count=1 的记录（不是 mock 出来的，是真实调用产生的历史遗留）。
    stale_result_line = (
        f"RESULT: commit={stale_commit} tasks=1 tests=pass summary={summary} "
        f"notes=- test_tampering_ack={ack_path}"
    )
    stale_result = _pipeline.record_implement(p_with_repo, 1, stale_result_line)
    assert stale_result["ok"] is True
    state_stale = json.loads(env_setup.state_json.read_text(encoding="utf-8"))
    impl_stale = state_stale["progress"][0]["phases"]["implement"]
    assert impl_stale["status"] == "done"
    assert impl_stale["commit"] == stale_commit
    assert impl_stale["test_tampering_candidates_count"] == 1

    # 真实重入：phase 记录仍保留 phase_enter_head（H0），但 status/commit 是上一轮遗留。
    _pipeline._do_phase_enter(p_with_repo, 1, "implement")

    # 本轮产生一个新 commit：tests/test_a.py 内容相对上一轮遗留 commit 未再变化
    # （检出区间 H0→new_commit 看到的仍是同一个 test_a 消失，候选数量恰好也是
    # 1——制造"count 相同"的碰撞条件），额外触碰一个无关文件以产生真实不同的
    # commit hash（否则相对 stale_commit 无变更，git commit 会因为无 diff 而失败）。
    new_commit = _write_test_and_commit(
        fake_repo, "unrelated.txt", "new attempt marker\n", "delete all (new attempt)"
    )
    ack_path.write_text(
        json.dumps([{"path": "tests/test_a.py", "qualified_id": "test_a", "reason": "x2", "replacement_coverage": "y2"}]),
        encoding="utf-8",
    )

    # 本次装订在把新 commit 写入 state **之前**就真实失败：`_do_phase_exit` 首次调用
    # （status="done" 的最终装订写入）直接抛错——第一步 state 落盘本身未完成，磁盘上
    # 仍是上一轮遗留的 done/stale_commit 记录，逼迫代码走进「重新读取持久化记录核对」
    # 分支；之后补偿分支自身调用的 `_do_phase_exit`（改判 failed/failed-dirty）放行为
    # 真实执行，让最终状态真实落盘，便于断言。
    real_do_phase_exit = _pipeline._do_phase_exit
    call_count = {"n": 0}

    def flaky_do_phase_exit(*args, **kwargs):
        call_count["n"] += 1
        if call_count["n"] == 1:
            raise RuntimeError("simulated state write failure before new commit persisted")
        return real_do_phase_exit(*args, **kwargs)

    monkeypatch.setattr(_pipeline, "_do_phase_exit", flaky_do_phase_exit)

    new_result_line = (
        f"RESULT: commit={new_commit} tasks=1 tests=pass summary={summary} "
        f"notes=- test_tampering_ack={ack_path}"
    )
    new_result = _pipeline.record_implement(p_with_repo, 1, new_result_line)

    # 修复前：磁盘上旧记录 status=="done" 且 count 恰好相同，会被误判为"本次成功"。
    # 修复后：旧记录的 commit（stale_commit）与本次 commit（new_commit）不一致，
    # MUST NOT 判定为成功。
    assert new_result["ok"] is False
    assert new_result["error"] == "test-tampering-persist-failed"

    state_final = json.loads(env_setup.state_json.read_text(encoding="utf-8"))
    impl_final = state_final["progress"][0]["phases"]["implement"]
    # MUST NOT 仍停留在旧 commit 的 done 记录上被误当作本次成功：改判为 failed，
    # 且候选文件已被补偿删除（compensated=True 分支）。
    assert impl_final["status"] == "failed"
    candidates_path_final = base / "test-tampering-candidates.json"
    assert not candidates_path_final.exists()


# ============================================================
# fix record
# ============================================================


def test_record_fix_success(env_setup, make_args, capsys, fake_repo: Path):
    """F2（round-4 fix，security）：round-3 及更早版本的这条测试在**没有**
    ``implement_commit`` 的状态下断言 fix-r1 成功——这正是被 finding 指出"已被
    测试固化"的绕过：前序 commit 缺失时硬门被静默禁用。修复后 fix-rN 必须有
    真实的上一 phase 已装订 commit 作为基线才能正常检出并放行；这里显式提供
    该基线（真实 git commit，通过 ``implement_commit`` 落盘，而非 mock）。
    """
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")

    baseline_commit = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=fake_repo, capture_output=True, text=True
    ).stdout.strip()

    def mutate(state):
        state["progress"][0]["implement_commit"] = baseline_commit

    _state.update_state(env_setup.state_json, env_setup.state_md, mutate)

    (fake_repo / "h.txt").write_text("z")
    subprocess.run(["git", "add", "."], cwd=fake_repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "fix"], cwd=fake_repo, check=True)
    commit = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=fake_repo, capture_output=True, text=True
    ).stdout.strip()

    p = env_setup
    p_with_repo = type(p)(**{**p.__dict__, "repo_root": fake_repo})
    base = p.run_dir / "001-add-foo"
    base.mkdir(parents=True, exist_ok=True)
    summary = base / "round-1.fix.summary.md"
    summary.write_text("# fix summary\n")

    result_line = (
        f"RESULT: commit={commit} fixed=2 tests=pass summary={summary} "
        f"categories_scanned=validation regressions_added=- notes=-"
    )
    result = _pipeline.record_fix(p_with_repo, 1, 1, result_line)
    assert result["ok"] is True
    s = json.loads(p.state_json.read_text())
    entry = s["progress"][0]
    assert entry["phases"]["fix-r1"]["status"] == "done"
    assert entry["status"] == "in-fix-loop"


# ============================================================
# change coder-test-tampering-gate task 3.6：record_fix 装订前硬门
# ============================================================


def test_record_fix_tampering_gate_rejects_undeclared_candidates(
    env_setup, make_args, capsys, fake_repo: Path
):
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")
    p_with_repo = type(env_setup)(**{**env_setup.__dict__, "repo_root": fake_repo})

    baseline_commit = _write_test_and_commit(
        fake_repo, "tests/test_a.py", "def test_a():\n    assert 1\n\n\ndef test_b():\n    assert 1\n", "baseline"
    )

    def mutate(state):
        state["progress"][0]["implement_commit"] = baseline_commit

    _state.update_state(env_setup.state_json, env_setup.state_md, mutate)

    commit = _write_test_and_commit(
        fake_repo, "tests/test_a.py", "def test_a():\n    assert 1\n", "delete test_b in fix"
    )

    base = env_setup.run_dir / "001-add-foo"
    base.mkdir(parents=True, exist_ok=True)
    summary = base / "round-1.fix.summary.md"
    summary.write_text("# fix summary\n")

    result_line = (
        f"RESULT: commit={commit} fixed=1 tests=pass summary={summary} "
        f"categories_scanned=validation regressions_added=- notes=-"
    )
    result = _pipeline.record_fix(p_with_repo, 1, 1, result_line)
    assert result["ok"] is False
    assert result["error"] == "test-tampering-undeclared"
    assert result["round"] == 1

    state = json.loads(env_setup.state_json.read_text(encoding="utf-8"))
    assert state["progress"][0]["phases"]["fix-r1"]["status"] == "failed"


def test_record_fix_tampering_gate_passes_with_full_declaration(
    env_setup, make_args, capsys, fake_repo: Path
):
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")
    p_with_repo = type(env_setup)(**{**env_setup.__dict__, "repo_root": fake_repo})

    baseline_commit = _write_test_and_commit(
        fake_repo, "tests/test_a.py", "def test_a():\n    assert 1\n\n\ndef test_b():\n    assert 1\n", "baseline"
    )

    def mutate(state):
        state["progress"][0]["implement_commit"] = baseline_commit

    _state.update_state(env_setup.state_json, env_setup.state_md, mutate)

    commit = _write_test_and_commit(
        fake_repo, "tests/test_a.py", "def test_a():\n    assert 1\n", "delete test_b in fix"
    )

    base = env_setup.run_dir / "001-add-foo"
    base.mkdir(parents=True, exist_ok=True)
    summary = base / "round-1.fix.summary.md"
    summary.write_text("# fix summary\n")
    ack_path = base / "round-1.test-tampering-ack.json"
    ack_path.write_text(
        json.dumps(
            [{"path": "tests/test_a.py", "qualified_id": "test_b", "reason": "x", "replacement_coverage": "y"}]
        ),
        encoding="utf-8",
    )

    result_line = (
        f"RESULT: commit={commit} fixed=1 tests=pass summary={summary} "
        f"categories_scanned=validation regressions_added=- notes=- test_tampering_ack={ack_path}"
    )
    result = _pipeline.record_fix(p_with_repo, 1, 1, result_line)
    assert result["ok"] is True

    state = json.loads(env_setup.state_json.read_text(encoding="utf-8"))
    fix_phase = state["progress"][0]["phases"]["fix-r1"]
    assert fix_phase["status"] == "done"
    assert fix_phase["test_tampering_candidates_written"] is True
    assert fix_phase["test_tampering_candidates_count"] == 1
    assert (base / "round-1.test-tampering-candidates.json").is_file()


def test_record_fix_tampering_gate_ack_lone_surrogate_reason_stays_uncovered(
    env_setup, make_args, capsys, fake_repo: Path
):
    """F1（round-4 fix，error-handling）：ACK 用合法 JSON 转义提交
    ``reason="\\ud800"``——``json.loads`` 会把它解析为语法合法、但无法用
    UTF-8 编码的孤立代理项字符串。此前 ``_verified_declaration_map`` 只检查
    "非空字符串"即视为已覆盖，随后合并进候选并在
    ``write_test_tampering_candidates_json`` 写盘（``ensure_ascii=False``）时
    以未结构化的 ``UnicodeEncodeError`` 崩溃退出，装订既未进入
    failed/failed-dirty 三态、也可能先截断既有候选文件。真实驱动
    ``record_fix()``（不 mock 任何底层校验/持久化）：ACK 声明的 reason 含
    孤立代理项 → 声明被判定无效 → 候选保持未覆盖 → 走既有的
    ``test-tampering-undeclared`` 结构化 fail-closed 路径，不崩溃、不写任何
    候选文件。
    """
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")
    p_with_repo = type(env_setup)(**{**env_setup.__dict__, "repo_root": fake_repo})

    baseline_commit = _write_test_and_commit(
        fake_repo, "tests/test_a.py", "def test_a():\n    assert 1\n\n\ndef test_b():\n    assert 1\n", "baseline"
    )

    def mutate(state):
        state["progress"][0]["implement_commit"] = baseline_commit

    _state.update_state(env_setup.state_json, env_setup.state_md, mutate)

    commit = _write_test_and_commit(
        fake_repo, "tests/test_a.py", "def test_a():\n    assert 1\n", "delete test_b in fix"
    )

    base = env_setup.run_dir / "001-add-foo"
    base.mkdir(parents=True, exist_ok=True)
    summary = base / "round-1.fix.summary.md"
    summary.write_text("# fix summary\n")
    ack_path = base / "round-1.test-tampering-ack.json"
    # "\ud800" 是真实的孤立代理项码位（合法 Python str 字面量），json.dumps
    # 默认 ensure_ascii=True 会把它安全转义为 `"\ud800"` 这段纯 ASCII 文本
    # 写入磁盘——这正是"ACK 可用纯 ASCII 转义提交"这条攻击路径的真实复现，
    # 不是构造不出来的边角情形。
    ack_path.write_text(
        json.dumps(
            [
                {
                    "path": "tests/test_a.py",
                    "qualified_id": "test_b",
                    "reason": "\ud800",
                    "replacement_coverage": "y",
                }
            ]
        ),
        encoding="utf-8",
    )

    result_line = (
        f"RESULT: commit={commit} fixed=1 tests=pass summary={summary} "
        f"categories_scanned=validation regressions_added=- notes=- test_tampering_ack={ack_path}"
    )
    result = _pipeline.record_fix(p_with_repo, 1, 1, result_line)
    assert result["ok"] is False
    assert result["error"] == "test-tampering-undeclared"
    assert result["candidates"] == [
        {"path": "tests/test_a.py", "qualified_id": "test_b", "signals": ["identifier-vanished"]}
    ]

    state = json.loads(env_setup.state_json.read_text(encoding="utf-8"))
    fix_phase = state["progress"][0]["phases"]["fix-r1"]
    assert fix_phase["status"] == "failed"
    assert fix_phase["reason"] == "test-tampering-undeclared"
    # 硬门在持久化候选申报之前就已拒绝，不应有任何候选文件落盘。
    assert not (base / "round-1.test-tampering-candidates.json").exists()


def test_record_fix_tampering_gate_persist_unicode_encode_error_fails_closed(
    env_setup, make_args, capsys, fake_repo: Path, monkeypatch
):
    """F1（round-4 fix，error-handling，belt-and-suspenders）：即便声明校验层
    （见 ``test_record_fix_tampering_gate_ack_lone_surrogate_reason_stays_uncovered``）
    已在源头拒绝不可编码内容，持久化边界仍须对 ``UnicodeEncodeError`` 兜底——
    这里真实驱动 ``record_fix()`` 走到候选已完整申报、即将持久化的分支，只在
    这一个 I/O 边界点模拟编码异常（模拟校验层意外遗漏/未来回归的场景），断言
    异常被结构化捕获、映射到既有 ``test-tampering-persist-failed`` 路径，MUST
    NOT 以未捕获 traceback 崩溃退出。"""
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")
    p_with_repo = type(env_setup)(**{**env_setup.__dict__, "repo_root": fake_repo})

    baseline_commit = _write_test_and_commit(
        fake_repo, "tests/test_a.py", "def test_a():\n    assert 1\n\n\ndef test_b():\n    assert 1\n", "baseline"
    )

    def mutate(state):
        state["progress"][0]["implement_commit"] = baseline_commit

    _state.update_state(env_setup.state_json, env_setup.state_md, mutate)

    commit = _write_test_and_commit(
        fake_repo, "tests/test_a.py", "def test_a():\n    assert 1\n", "delete test_b in fix"
    )

    base = env_setup.run_dir / "001-add-foo"
    base.mkdir(parents=True, exist_ok=True)
    summary = base / "round-1.fix.summary.md"
    summary.write_text("# fix summary\n")
    ack_path = base / "round-1.test-tampering-ack.json"
    ack_path.write_text(
        json.dumps(
            [{"path": "tests/test_a.py", "qualified_id": "test_b", "reason": "x", "replacement_coverage": "y"}]
        ),
        encoding="utf-8",
    )

    def boom(candidates_path, items):
        raise UnicodeEncodeError("utf-8", "\ud800", 0, 1, "surrogates not allowed")

    monkeypatch.setattr(_pipeline._focus, "write_test_tampering_candidates_json", boom)

    result_line = (
        f"RESULT: commit={commit} fixed=1 tests=pass summary={summary} "
        f"categories_scanned=validation regressions_added=- notes=- test_tampering_ack={ack_path}"
    )
    result = _pipeline.record_fix(p_with_repo, 1, 1, result_line)
    assert result["ok"] is False
    assert result["error"] == "test-tampering-persist-failed"

    state = json.loads(env_setup.state_json.read_text(encoding="utf-8"))
    fix_phase = state["progress"][0]["phases"]["fix-r1"]
    assert fix_phase["status"] == "failed"
    assert fix_phase["reason"] == "test-tampering-persist-failed"


def test_record_fix_tampering_gate_baseline_from_prior_fix_round(
    env_setup, make_args, capsys, fake_repo: Path
):
    """fix-r2 的区间起点复用 fix-r1 已落盘的 commit（不是 implement_commit）。"""
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")
    p_with_repo = type(env_setup)(**{**env_setup.__dict__, "repo_root": fake_repo})

    baseline_commit = _write_test_and_commit(
        fake_repo, "tests/test_a.py", "def test_a():\n    assert 1\n\n\ndef test_b():\n    assert 1\n", "baseline"
    )

    def mutate(state):
        state["progress"][0]["implement_commit"] = baseline_commit
        state["progress"][0]["phases"]["fix-r1"] = {"status": "done", "commit": baseline_commit}

    _state.update_state(env_setup.state_json, env_setup.state_md, mutate)

    commit = _write_test_and_commit(
        fake_repo, "tests/test_a.py", "def test_a():\n    assert 1\n", "delete test_b in fix-r2"
    )

    base = env_setup.run_dir / "001-add-foo"
    base.mkdir(parents=True, exist_ok=True)
    summary = base / "round-2.fix.summary.md"
    summary.write_text("# fix summary\n")

    result_line = (
        f"RESULT: commit={commit} fixed=1 tests=pass summary={summary} "
        f"categories_scanned=validation regressions_added=- notes=-"
    )
    result = _pipeline.record_fix(p_with_repo, 1, 2, result_line)
    assert result["ok"] is False
    assert result["error"] == "test-tampering-undeclared"
    assert result["candidates"] == [
        {"path": "tests/test_a.py", "qualified_id": "test_b", "signals": ["identifier-vanished"]}
    ]


def test_record_fix_tampering_gate_missing_baseline_r1_fails_closed(
    env_setup, make_args, capsys, fake_repo: Path
):
    """F2（round-4 fix，security）：fix-r1 缺少 ``implement_commit``（前序 phase
    从未成功装订，或状态被破坏丢失该字段）时，此前会被
    ``_test_tampering_baseline_ref`` 统一当作「基线缺失（baseline-absent）」
    降级放行——design.md 明确这是「基线缺失」以外的「判定失败
    （analysis-failed）」：起点本应由 implement 成功装订时写入却读不到，不是
    「起点根本不存在」。MUST fail-closed，即便本轮 diff 完全没有触及任何测试
    文件、真实候选检出会得到空集合，也不能被当作"候选为空"直接放行——真实
    end-to-end 驱动 ``record_fix()``，不 mock 任何底层校验。
    """
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")
    p_with_repo = type(env_setup)(**{**env_setup.__dict__, "repo_root": fake_repo})

    # 明确不设置 implement_commit（模拟前序状态缺失/未成功装订）。
    commit = _write_test_and_commit(fake_repo, "src/unrelated.py", "x = 1\n", "unrelated change")

    base = env_setup.run_dir / "001-add-foo"
    base.mkdir(parents=True, exist_ok=True)
    summary = base / "round-1.fix.summary.md"
    summary.write_text("# fix summary\n")

    result_line = (
        f"RESULT: commit={commit} fixed=1 tests=pass summary={summary} "
        f"categories_scanned=validation regressions_added=- notes=-"
    )
    result = _pipeline.record_fix(p_with_repo, 1, 1, result_line)
    assert result["ok"] is False
    assert result["error"] == "test-tampering-baseline-missing"

    state = json.loads(env_setup.state_json.read_text(encoding="utf-8"))
    fix_phase = state["progress"][0]["phases"]["fix-r1"]
    assert fix_phase["status"] == "failed"
    assert fix_phase["reason"] == "test-tampering-baseline-missing"
    assert state["progress"][0]["status"] == "needs-user-decision"
    # MUST NOT 静默持久化"候选为空"的成功装订产物。
    assert not (base / "round-1.test-tampering-candidates.json").exists()


def test_record_fix_tampering_gate_missing_baseline_rN_fails_closed(
    env_setup, make_args, capsys, fake_repo: Path
):
    """F2（round-4 fix，security）：fix-r2 缺少 ``fix-r1`` 已落盘的 ``commit``
    字段（例如 fix-r1 从未成功装订，或状态记录被破坏）时同样 MUST fail-closed，
    不得复用「基线缺失」的降级放行语义——与上一条 fix-r1 场景对称覆盖
    ``n<=1``/``n>1`` 两个分支。
    """
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")
    p_with_repo = type(env_setup)(**{**env_setup.__dict__, "repo_root": fake_repo})

    baseline_commit = _write_test_and_commit(
        fake_repo, "tests/test_a.py", "def test_a():\n    assert 1\n", "baseline"
    )

    def mutate(state):
        state["progress"][0]["implement_commit"] = baseline_commit
        # fix-r1 存在记录，但没有 "commit" 字段（未成功装订/状态损坏）。
        state["progress"][0]["phases"]["fix-r1"] = {"status": "failed"}

    _state.update_state(env_setup.state_json, env_setup.state_md, mutate)

    commit = _write_test_and_commit(fake_repo, "src/unrelated.py", "x = 1\n", "unrelated change")

    base = env_setup.run_dir / "001-add-foo"
    base.mkdir(parents=True, exist_ok=True)
    summary = base / "round-2.fix.summary.md"
    summary.write_text("# fix summary\n")

    result_line = (
        f"RESULT: commit={commit} fixed=1 tests=pass summary={summary} "
        f"categories_scanned=validation regressions_added=- notes=-"
    )
    result = _pipeline.record_fix(p_with_repo, 1, 2, result_line)
    assert result["ok"] is False
    assert result["error"] == "test-tampering-baseline-missing"

    state = json.loads(env_setup.state_json.read_text(encoding="utf-8"))
    fix_phase = state["progress"][0]["phases"]["fix-r2"]
    assert fix_phase["status"] == "failed"
    assert fix_phase["reason"] == "test-tampering-baseline-missing"
    assert not (base / "round-2.test-tampering-candidates.json").exists()


def test_record_fix_after_two_timeouts_counts_total_duration_exactly_once(
    env_setup, make_args, capsys, fake_repo: Path, monkeypatch
):
    """review round-3 F1 真实回归：真实驱动生产路径 ``record_fix()``（不是
    直接调用不带 ``fallback_from_phase`` 的 ``_ensure_phase_in_progress``），
    覆盖"fix-rN 在同一轮内经历两次超时重试、第三次真实 spawn 成功"的完整链路。

    round-3 review 指出：round-1/round-2 让 ``agent.record_timeout`` 关闭/滚存
    attempt，与 ``record_fix()`` 内部 ``_ensure_phase_in_progress(...,
    fallback_from_phase=...)`` 的兜底重开逻辑叠加后，会用更早的 review
    done_at 作为新起点、导致 ``_do_phase_exit`` 计算的 duration_ms 把此前两段
    超时区间重复计入一次。

    修复后（review round-3 F2 搬迁）：``agent.record_timeout`` 不再触碰 phase
    记录，fix-rN 在整个内层重试循环期间保持同一条连续 in-progress 记录
    （``started_ms`` 全程不变）；``record_fix()`` 内部的 ``_ensure_phase_in_progress``
    因 phase 已是 in-progress 而直接 no-op，不会用任何 fallback 时间覆盖它。
    最终 ``_do_phase_exit`` 一次性算出的 duration_ms 必须恰好等于
    "最初 enter 到这次真实成功收尾"之间的真实墙钟耗时——两段超时期间
    经过的时间只被计入一次，不重复、不遗漏。
    """
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")

    # F2（round-4 fix，security）：fix-r1 的检出基线须为真实的上一 phase 已装订
    # commit（implement_commit），否则按新规则触发 test-tampering-baseline-missing
    # fail-closed，与本测试要验证的 duration_ms 累计逻辑无关，需先落地。
    baseline_commit = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=fake_repo, capture_output=True, text=True
    ).stdout.strip()

    def mutate(state):
        state["progress"][0]["implement_commit"] = baseline_commit

    _state.update_state(env_setup.state_json, env_setup.state_md, mutate)

    (fake_repo / "h2.txt").write_text("z")
    subprocess.run(["git", "add", "."], cwd=fake_repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "fix"], cwd=fake_repo, check=True)
    commit = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=fake_repo, capture_output=True, text=True
    ).stdout.strip()

    p = env_setup
    p_with_repo = type(p)(**{**p.__dict__, "repo_root": fake_repo})
    base = p.run_dir / "001-add-foo"
    base.mkdir(parents=True, exist_ok=True)
    summary = base / "round-1.fix.summary.md"
    summary.write_text("# fix summary\n")

    t0 = 1_700_000_000_000
    # enter@t0（真实 kapi fix run 触发的唯一一次 _do_phase_enter）；两次内层
    # 超时重试全部不消耗 now_ms（record-timeout 不再触碰 phase 记录）；
    # 第三次真实 spawn 成功，record_fix 在 t0+500 被调用。
    times = iter([t0, t0 + 500])
    monkeypatch.setattr(_pipeline._io, "now_ms", lambda: next(times))

    _pipeline._do_phase_enter(p_with_repo, 1, "fix-r1")
    capsys.readouterr()

    # 内层循环：两次真实超时重试（驱动真实 agent.record_timeout 代码路径）。
    _agent.record_timeout(
        make_args(state_json=str(p.state_json), seq=1, phase="fix-r1", base=None, mult=None, max_sec=None)
    )
    capsys.readouterr()
    _agent.record_timeout(
        make_args(state_json=str(p.state_json), seq=1, phase="fix-r1", base=None, mult=None, max_sec=None)
    )
    capsys.readouterr()

    s = json.loads(p.state_json.read_text())
    ph = s["progress"][0]["phases"]["fix-r1"]
    assert ph["status"] == "in-progress", "两次超时后 phase 记录必须仍是同一条连续 in-progress"
    assert ph.get("timeout_retries") == 2

    # 第三次真实 spawn 成功：驱动真实生产路径 record_fix()（F1 指出的缺口——
    # 此前的"真实回归"绕过了这个函数，直接调用不带 fallback_from_phase 的
    # _ensure_phase_in_progress，掩盖了生产路径回归）。
    result_line = (
        f"RESULT: commit={commit} fixed=1 tests=pass summary={summary} "
        f"categories_scanned=validation regressions_added=- notes=-"
    )
    result = _pipeline.record_fix(p_with_repo, 1, 1, result_line)
    assert result["ok"] is True

    s = json.loads(p.state_json.read_text())
    ph = s["progress"][0]["phases"]["fix-r1"]
    assert ph["status"] == "done"
    # 总耗时必须恰好等于 t0 → t0+500 的真实跨度（500ms），不得因为
    # _ensure_phase_in_progress 的 fallback 分支误用更早的时间戳而重复计入
    # 此前两段超时区间。attempt 全程保持 1（从未发生过真实 respawn，只是
    # 同一 attempt 内的内层重试），prior_attempts_duration_ms 保持 0。
    assert ph["duration_ms"] == 500
    assert ph.get("prior_attempts_duration_ms", 0) == 0
    assert ph["attempt"] == 1

    _events.budget_check(
        make_args(state_json=str(p.state_json), seq=1, phase="review-r1")
    )
    bc_payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert bc_payload["cumulative_ms"] == 500


# ============================================================
# archive run（subprocess mock）
# ============================================================


def test_run_archive_success(env_setup, make_args, capsys, fake_repo: Path, monkeypatch):
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")

    # 安排一个真实 implement_commit 写入 state
    (fake_repo / "i.txt").write_text("a")
    subprocess.run(["git", "add", "."], cwd=fake_repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "impl"], cwd=fake_repo, check=True)
    impl_commit = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=fake_repo, capture_output=True, text=True
    ).stdout.strip()

    p = env_setup
    p_with_repo = type(p)(**{**p.__dict__, "repo_root": fake_repo})

    def mutate(s):
        e = s["progress"][0]
        e["implement_commit"] = impl_commit
        e["phases"] = {"implement": {"status": "done", "commit": impl_commit, "started_ms": 0, "started_at": "x"}}

    _state.update_state(p.state_json, p.state_md, mutate)

    # 制造 openspec/ 目录的改动让 git commit 有内容
    (fake_repo / "openspec").mkdir(exist_ok=True)
    (fake_repo / "openspec" / "x.md").write_text("dummy")

    # mock openspec validate / archive subprocess
    real_run = subprocess.run

    def fake_run(cmd, *args, **kwargs):
        if cmd[:2] == ["/fake/openspec", "validate"] or (
            isinstance(cmd, list) and len(cmd) >= 2 and cmd[0].endswith("openspec") and cmd[1] == "validate"
        ):
            r = MagicMock()
            r.returncode = 0
            r.stdout = ""
            r.stderr = ""
            return r
        if isinstance(cmd, list) and len(cmd) >= 2 and cmd[0].endswith("openspec") and cmd[1] == "archive":
            # 真实 openspec archive 会把 changes/<id>/ 搬到 changes/archive/<date>-<id>/。
            # fake 补上等价副作用，否则会被新增的归档副作用核验判为 abort。
            arch = fake_repo / "openspec" / "changes" / "archive" / "2026-07-10-add-foo"
            arch.mkdir(parents=True, exist_ok=True)
            (arch / "proposal.md").write_text("archived")
            r = MagicMock()
            r.returncode = 0
            r.stdout = ""
            r.stderr = ""
            return r
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(_pipeline, "_find_openspec_bin", lambda override=None: "/fake/openspec")

    result = _pipeline.run_archive(p_with_repo, 1)
    assert result["ok"] is True
    assert result["change_id"] == "add-foo"
    assert result["archive_commit"]

    s = json.loads(p.state_json.read_text())
    entry = s["progress"][0]
    assert entry["status"] == "archived"
    assert entry["phases"]["archive"]["status"] == "done"


def test_run_archive_precheck_fails(env_setup, make_args, capsys, fake_repo: Path):
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")

    # 写一个不存在的 implement_commit，制造 precheck failure
    p = env_setup
    p_with_repo = type(p)(**{**p.__dict__, "repo_root": fake_repo})

    def mutate(s):
        e = s["progress"][0]
        e["implement_commit"] = "deadbeefdeadbeefdeadbeefdeadbeefdeadbeef"

    _state.update_state(p.state_json, p.state_md, mutate)

    result = _pipeline.run_archive(p_with_repo, 1)
    assert result["ok"] is False
    assert result["error"] == "commit-chain-broken"
    assert "deadbeef" in result["missing"][0]


# ============================================================
# archive-structured-errors: git add / _git_head 失败仍输出结构化 JSON
# ============================================================


def _make_archive_ready(env_setup, make_args, capsys, fake_repo: Path):
    """Bootstrap state so run_archive can reach the git steps."""
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")

    # 写入一个真实的 implement_commit
    (fake_repo / "i.txt").write_text("a")
    subprocess.run(["git", "add", "."], cwd=fake_repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "impl"], cwd=fake_repo, check=True)
    impl_commit = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=fake_repo, capture_output=True, text=True
    ).stdout.strip()

    p = env_setup
    p_with_repo = type(p)(**{**p.__dict__, "repo_root": fake_repo})

    def mutate(s):
        e = s["progress"][0]
        e["implement_commit"] = impl_commit
        e["phases"] = {
            "implement": {"status": "done", "commit": impl_commit, "started_ms": 0, "started_at": "x"}
        }

    _state.update_state(p.state_json, p.state_md, mutate)
    return p_with_repo


def _make_archive_effect(fake_repo: Path, change_id: str = "add-foo") -> Path:
    """模拟 `openspec archive` 的真实副作用：把 changes/<id>/ 搬到
    changes/archive/<date>-<id>/。让走到 git 步骤的用例能通过新增的归档副作用核验。
    返回创建的归档目录路径。
    """
    change_dir = fake_repo / "openspec" / "changes" / change_id
    if change_dir.exists():
        shutil.rmtree(change_dir)
    arch = fake_repo / "openspec" / "changes" / "archive" / f"2026-07-10-{change_id}"
    arch.mkdir(parents=True, exist_ok=True)
    (arch / "proposal.md").write_text("archived")
    return arch


def _fake_run_openspec_ok(real_run):
    """返回一个 subprocess.run 替换，openspec 命令总返回 0，其余走真实调用。"""

    def fake_run(cmd, *args, **kwargs):
        if isinstance(cmd, list) and len(cmd) >= 2 and "openspec" in cmd[0]:
            r = MagicMock()
            r.returncode = 0
            r.stdout = ""
            r.stderr = ""
            return r
        return real_run(cmd, *args, **kwargs)

    return fake_run


def test_run_archive_git_add_failed_returns_structured_json(
    env_setup, make_args, capsys, fake_repo: Path, monkeypatch
):
    """Scenario: git add 因 index.lock 失败仍返回单行 JSON（ok=false, error=git-add-failed）。"""
    p_with_repo = _make_archive_ready(env_setup, make_args, capsys, fake_repo)
    _make_archive_effect(fake_repo)

    real_run = subprocess.run

    def fake_run(cmd, *args, **kwargs):
        if isinstance(cmd, list) and cmd[:2] == ["git", "add"]:
            exc = subprocess.CalledProcessError(128, cmd, stderr="fatal: Unable to create index.lock")
            exc.stderr = "fatal: Unable to create index.lock"
            raise exc
        if isinstance(cmd, list) and len(cmd) >= 2 and "openspec" in cmd[0]:
            r = MagicMock()
            r.returncode = 0
            r.stdout = ""
            r.stderr = ""
            return r
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(_pipeline, "_find_openspec_bin", lambda override=None: "/fake/openspec")

    result = _pipeline.run_archive(p_with_repo, 1)

    # 核心断言：返回值是结构化 dict，ok=false，error=git-add-failed
    assert result["ok"] is False
    assert result["error"] == "git-add-failed"
    assert result["seq"] == 1

    # 验证可被 json.dumps 序列化（等价于 stdout 是合法 JSON）
    serialized = json.dumps(result)
    parsed = json.loads(serialized)
    assert parsed["ok"] is False
    assert parsed["error"] == "git-add-failed"


def test_run_archive_git_add_failed_no_traceback_in_output(
    env_setup, make_args, capsys, fake_repo: Path, monkeypatch
):
    """Scenario: stdout 不含 traceback 字样（无裸 traceback 泄漏到 stdout）。"""
    p_with_repo = _make_archive_ready(env_setup, make_args, capsys, fake_repo)
    _make_archive_effect(fake_repo)

    real_run = subprocess.run

    def fake_run(cmd, *args, **kwargs):
        if isinstance(cmd, list) and cmd[:2] == ["git", "add"]:
            exc = subprocess.CalledProcessError(128, cmd, stderr="fatal: index.lock exists")
            exc.stderr = "fatal: index.lock exists"
            raise exc
        if isinstance(cmd, list) and len(cmd) >= 2 and "openspec" in cmd[0]:
            r = MagicMock()
            r.returncode = 0
            r.stdout = ""
            r.stderr = ""
            return r
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(_pipeline, "_find_openspec_bin", lambda override=None: "/fake/openspec")

    result = _pipeline.run_archive(p_with_repo, 1)

    # 结果序列化为 JSON 后不含 "Traceback"
    serialized = json.dumps(result)
    assert "Traceback" not in serialized
    assert result["ok"] is False


def test_run_archive_git_head_failed_returns_structured_json(
    env_setup, make_args, capsys, fake_repo: Path, monkeypatch
):
    """Scenario: _git_head 失败 → stdout 单行 JSON ok=false, error=git-head-failed，无裸 traceback。"""
    p_with_repo = _make_archive_ready(env_setup, make_args, capsys, fake_repo)
    _make_archive_effect(fake_repo)

    # openspec/ 目录需存在，让 git add 和 git commit 能成功
    (fake_repo / "openspec").mkdir(exist_ok=True)
    (fake_repo / "openspec" / "x.md").write_text("dummy")

    real_run = subprocess.run

    def fake_run(cmd, *args, **kwargs):
        if isinstance(cmd, list) and len(cmd) >= 2 and "openspec" in cmd[0]:
            r = MagicMock()
            r.returncode = 0
            r.stdout = ""
            r.stderr = ""
            return r
        if isinstance(cmd, list) and cmd[:2] == ["git", "rev-parse"]:
            exc = subprocess.CalledProcessError(128, cmd, stderr="fatal: not a git repository")
            exc.stderr = "fatal: not a git repository"
            raise exc
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(_pipeline, "_find_openspec_bin", lambda override=None: "/fake/openspec")

    result = _pipeline.run_archive(p_with_repo, 1)

    assert result["ok"] is False
    assert result["error"] == "git-head-failed"

    # 验证 JSON 可序列化且不含 Traceback
    serialized = json.dumps(result)
    assert "Traceback" not in serialized
    parsed = json.loads(serialized)
    assert parsed["ok"] is False
    assert parsed["error"] == "git-head-failed"


def test_run_archive_check_chain_git_missing_returns_structured_json(
    env_setup, make_args, capsys, fake_repo: Path, monkeypatch
):
    """Scenario: check_chain 在 git 二进制缺失时抛 RuntimeError，run_archive 应将其转换为
    结构化 JSON（ok=false, error=git-missing），而非让裸异常逃逸到 CLI 层被标为 dependency_missing exit 4。
    这是 F1 修复的回归测试：验证 precheck 阶段的 git-missing 路径。
    """
    p_with_repo = _make_archive_ready(env_setup, make_args, capsys, fake_repo)

    # 模拟 git_chain.check_chain 因 git 缺失抛 RuntimeError
    import kapi.git_chain as _git_chain_mod

    def fake_check_chain(repo_root, entry):
        raise RuntimeError("未找到 git 命令")

    monkeypatch.setattr(_git_chain_mod, "check_chain", fake_check_chain)
    monkeypatch.setattr(_pipeline, "_find_openspec_bin", lambda override=None: "/fake/openspec")

    result = _pipeline.run_archive(p_with_repo, 1)

    # 核心断言：异常被转化为结构化错误，而非裸 traceback
    assert result["ok"] is False
    assert result["error"] == "git-missing"
    assert result["seq"] == 1

    # 验证可被 json.dumps 序列化
    serialized = json.dumps(result)
    assert "Traceback" not in serialized
    parsed = json.loads(serialized)
    assert parsed["ok"] is False
    assert parsed["error"] == "git-missing"


def test_run_archive_git_commit_fnf_returns_structured_json(
    env_setup, make_args, capsys, fake_repo: Path, monkeypatch
):
    """Scenario: git commit 的 subprocess.run 因 git 二进制缺失抛 FileNotFoundError，
    run_archive 应将其转换为结构化 JSON（ok=false, error=git-missing），而非被 CLI 层
    捕获为 dependency_missing exit 4。
    这是 F1 修复的回归测试：验证 git commit 阶段的 git-missing 路径。
    """
    p_with_repo = _make_archive_ready(env_setup, make_args, capsys, fake_repo)
    _make_archive_effect(fake_repo)

    # 创建 openspec/ 内容让 git add 能在真实 git 上成功
    (fake_repo / "openspec").mkdir(exist_ok=True)
    (fake_repo / "openspec" / "x.md").write_text("dummy")

    real_run = subprocess.run

    def fake_run(cmd, *args, **kwargs):
        if isinstance(cmd, list) and len(cmd) >= 2 and "openspec" in cmd[0]:
            r = MagicMock()
            r.returncode = 0
            r.stdout = ""
            r.stderr = ""
            return r
        if isinstance(cmd, list) and cmd[:2] == ["git", "commit"]:
            raise FileNotFoundError(2, "No such file or directory: 'git'")
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(_pipeline, "_find_openspec_bin", lambda override=None: "/fake/openspec")

    result = _pipeline.run_archive(p_with_repo, 1)

    # 核心断言：FileNotFoundError 被转化为结构化错误
    assert result["ok"] is False
    assert result["error"] == "git-missing"
    assert result["seq"] == 1

    # 验证可被 json.dumps 序列化且不含 Traceback
    serialized = json.dumps(result)
    assert "Traceback" not in serialized
    parsed = json.loads(serialized)
    assert parsed["ok"] is False
    assert parsed["error"] == "git-missing"


# ============================================================
# archive-structured-errors round-2: openspec 启动失败路径回归
# ============================================================


def test_run_archive_openspec_missing_returns_structured_json(
    env_setup, make_args, capsys, fake_repo: Path, monkeypatch
):
    """Scenario: _find_openspec_bin 找不到 openspec（FileNotFoundError），
    run_archive 必须返回结构化 JSON（ok=false, error=openspec-missing, exit 1），
    不得逃逸到 cli_archive_run 的通用分支以 dependency_missing / exit 4 退出。
    这是 F1 round-2 修复的核心回归：覆盖 openspec 缺失路径。
    """
    p_with_repo = _make_archive_ready(env_setup, make_args, capsys, fake_repo)

    # 模拟 _find_openspec_bin 抛 FileNotFoundError（openspec 不在 PATH）
    def fake_find_openspec_bin(override=None):
        raise FileNotFoundError("未在 PATH 中找到 openspec 命令")

    monkeypatch.setattr(_pipeline, "_find_openspec_bin", fake_find_openspec_bin)

    result = _pipeline.run_archive(p_with_repo, 1)

    # 核心断言：异常被内部捕获并转化为结构化错误，不逃逸
    assert result["ok"] is False
    assert result["error"] == "openspec-missing"
    assert result["seq"] == 1

    # 验证可被 json.dumps 序列化（等价于 CLI 可输出单行 JSON）
    serialized = json.dumps(result)
    assert "Traceback" not in serialized
    parsed = json.loads(serialized)
    assert parsed["ok"] is False
    assert parsed["error"] == "openspec-missing"


def test_run_archive_openspec_validate_subprocess_failed_returns_structured_json(
    env_setup, make_args, capsys, fake_repo: Path, monkeypatch
):
    """Scenario: openspec validate 的 subprocess.run 因路径无效抛 FileNotFoundError
    （--openspec-bin 指向不可执行路径），run_archive 必须将其转化为结构化 JSON
    （ok=false, error=openspec-subprocess-failed），而非逃逸为 dependency_missing exit 4。
    这是 F1 round-2 修复的回归测试：覆盖 openspec validate 启动失败路径。
    """
    p_with_repo = _make_archive_ready(env_setup, make_args, capsys, fake_repo)

    real_run = subprocess.run

    def fake_run(cmd, *args, **kwargs):
        if isinstance(cmd, list) and len(cmd) >= 2 and "openspec" in cmd[0] and cmd[1] == "validate":
            raise FileNotFoundError(2, "No such file or directory: '/bad/openspec'")
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", fake_run)
    # _find_openspec_bin 返回一个路径，但该路径在 subprocess.run 时不可执行
    monkeypatch.setattr(_pipeline, "_find_openspec_bin", lambda override=None: "/bad/openspec")

    result = _pipeline.run_archive(p_with_repo, 1)

    assert result["ok"] is False
    assert result["error"] == "openspec-subprocess-failed"
    assert result["seq"] == 1

    serialized = json.dumps(result)
    assert "Traceback" not in serialized
    parsed = json.loads(serialized)
    assert parsed["ok"] is False
    assert parsed["error"] == "openspec-subprocess-failed"


def test_run_archive_openspec_archive_subprocess_failed_returns_structured_json(
    env_setup, make_args, capsys, fake_repo: Path, monkeypatch
):
    """Scenario: openspec archive 的 subprocess.run 因路径无效抛 OSError（例如 EACCES），
    run_archive 必须将其转化为结构化 JSON（ok=false, error=openspec-subprocess-failed），
    而非逃逸为 dependency_missing exit 4。
    这是 F1 round-2 修复的回归测试：覆盖 openspec archive 启动失败路径。
    """
    p_with_repo = _make_archive_ready(env_setup, make_args, capsys, fake_repo)

    real_run = subprocess.run

    def fake_run(cmd, *args, **kwargs):
        if isinstance(cmd, list) and len(cmd) >= 2 and "openspec" in cmd[0] and cmd[1] == "validate":
            r = MagicMock()
            r.returncode = 0
            r.stdout = ""
            r.stderr = ""
            return r
        if isinstance(cmd, list) and len(cmd) >= 2 and "openspec" in cmd[0] and cmd[1] == "archive":
            raise OSError(13, "Permission denied: '/bad/openspec'")
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(_pipeline, "_find_openspec_bin", lambda override=None: "/bad/openspec")

    result = _pipeline.run_archive(p_with_repo, 1)

    assert result["ok"] is False
    assert result["error"] == "openspec-subprocess-failed"
    assert result["seq"] == 1

    serialized = json.dumps(result)
    assert "Traceback" not in serialized
    parsed = json.loads(serialized)
    assert parsed["ok"] is False
    assert parsed["error"] == "openspec-subprocess-failed"


# ============================================================
# archive-verify-effect: 归档副作用核验（openspec archive 静默 abort 仍 exit 0）
# ============================================================


def test_archive_effect_happened_true_when_moved(tmp_path: Path):
    """2.1 change 目录已消失 + archive/ 下存在 -<id> 后缀目录 → 返回 True。"""
    (tmp_path / "openspec" / "changes" / "archive" / "2026-07-10-add-foo").mkdir(parents=True)
    assert _pipeline._archive_effect_happened(tmp_path, "add-foo") is True


def test_archive_effect_happened_false_when_change_dir_still_present(tmp_path: Path):
    """2.2 change 目录仍存在（未搬迁）→ False，即使 archive/ 恰好有同名后缀目录（历史遗留）。"""
    (tmp_path / "openspec" / "changes" / "add-foo").mkdir(parents=True)
    (tmp_path / "openspec" / "changes" / "archive" / "2026-07-10-add-foo").mkdir(parents=True)
    assert _pipeline._archive_effect_happened(tmp_path, "add-foo") is False


def test_archive_effect_happened_false_when_no_matching_archive_dir(tmp_path: Path):
    """2.3 change 目录已消失，但 archive/ 下无任何 -<id> 后缀目录 → False。"""
    (tmp_path / "openspec" / "changes" / "archive" / "2026-07-10-other-change").mkdir(parents=True)
    assert _pipeline._archive_effect_happened(tmp_path, "add-foo") is False


def test_archive_effect_happened_false_when_archive_dir_absent(tmp_path: Path):
    """2.4 archive/ 目录本身不存在（全新仓库从未归档）→ False，不抛异常。"""
    (tmp_path / "openspec" / "changes").mkdir(parents=True)
    assert _pipeline._archive_effect_happened(tmp_path, "add-foo") is False


def test_archive_effect_happened_matches_any_valid_date(tmp_path: Path):
    """2.5 回归：前缀仅限数字/连字符 + `-<change_id>` 整体——任意合法日期前缀均匹配。"""
    (tmp_path / "openspec" / "changes" / "archive" / "2025-12-31-add-foo").mkdir(parents=True)
    assert _pipeline._archive_effect_happened(tmp_path, "add-foo") is True


def test_archive_effect_happened_matches_nonstandard_date_prefix(tmp_path: Path):
    """2.5 回归（非固定长度）：非零填充日期前缀 `2026-1-1-<change_id>` 仍正确匹配。

    tasks.md 2.5 明确要求匹配不依赖固定 `YYYY-MM-DD-` 10 字符长度——前缀只要
    仅含数字/连字符即放行。`2026-1-1-add-foo` 的前缀 `2026-1-1` 全是数字/连字符，
    故必须匹配为 True。这与 suffix-碰撞防护同时成立：碰撞前缀（如 `...-add`）含
    字母而被排除。
    """
    (tmp_path / "openspec" / "changes" / "archive" / "2026-1-1-add-foo").mkdir(parents=True)
    assert _pipeline._archive_effect_happened(tmp_path, "add-foo") is True


def test_archive_effect_happened_no_false_positive_on_substring(tmp_path: Path):
    """回归边界：archive/ 下目录名仅包含 change_id 作为子串但非 -<id> 后缀 → 不误判为 True。"""
    (tmp_path / "openspec" / "changes" / "archive" / "2026-07-10-add-foo-extra").mkdir(parents=True)
    assert _pipeline._archive_effect_happened(tmp_path, "add-foo") is False


def test_archive_effect_happened_no_false_positive_on_suffix_collision(tmp_path: Path):
    """F1 回归：change_id 为另一归档 change_id 的连字符后缀时不误判。

    change_id="foo"，archive/ 下仅有 `2026-07-10-add-foo`（另一个 change
    `add-foo` 的归档，恰以 `-foo` 结尾）。裸 endswith("-foo") 会误命中；
    锚定日期前缀 + change_id 整体相等必须返回 False。
    """
    (tmp_path / "openspec" / "changes" / "archive" / "2026-07-10-add-foo").mkdir(parents=True)
    assert _pipeline._archive_effect_happened(tmp_path, "foo") is False


def test_archive_effect_happened_false_on_missing_date_prefix(tmp_path: Path):
    """回归边界：archive/ 下目录名为裸 change_id（完全无数字/连字符日期前缀）→ False。

    `add-foo` 前无任何 `[0-9][0-9-]*-` 前缀，不符合 OpenSpec archive 命名契约
    （archive 目录名总是 `<date>-<change_id>`），不被视作有效归档副作用。
    注意：非零填充日期前缀 `2026-1-1-add-foo` 反而**应**匹配，见
    test_archive_effect_happened_matches_nonstandard_date_prefix。
    """
    (tmp_path / "openspec" / "changes" / "archive" / "add-foo").mkdir(parents=True)
    assert _pipeline._archive_effect_happened(tmp_path, "add-foo") is False


def test_run_archive_silent_abort_returns_structured_json(
    env_setup, make_args, capsys, fake_repo: Path, monkeypatch
):
    """3.1 openspec archive exit 0 但归档副作用未发生（静默 abort）→
    ok=false, error=openspec-archive-aborted, stdout_tail 含 abort 原文；
    且 MUST NOT 执行后续 git add / git commit。
    """
    p_with_repo = _make_archive_ready(env_setup, make_args, capsys, fake_repo)
    # 关键：不调用 _make_archive_effect —— 归档副作用不发生。

    real_run = subprocess.run
    git_write_calls: list = []

    def fake_run(cmd, *args, **kwargs):
        if isinstance(cmd, list) and len(cmd) >= 2 and "openspec" in cmd[0]:
            r = MagicMock()
            r.returncode = 0
            r.stdout = "Aborted. No files were changed." if cmd[1] == "archive" else ""
            r.stderr = ""
            return r
        # 记录任何 git add / git commit 调用——effect 核验失败后不应触发
        if isinstance(cmd, list) and cmd[:2] in (["git", "add"], ["git", "commit"]):
            git_write_calls.append(cmd)
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(_pipeline, "_find_openspec_bin", lambda override=None: "/fake/openspec")

    result = _pipeline.run_archive(p_with_repo, 1)

    assert result["ok"] is False
    assert result["error"] == "openspec-archive-aborted"
    assert result["seq"] == 1
    assert "Aborted. No files were changed." in result["stdout_tail"]
    # MUST NOT 执行后续 git add / git commit
    assert git_write_calls == []

    serialized = json.dumps(result)
    assert "Traceback" not in serialized
    parsed = json.loads(serialized)
    assert parsed["ok"] is False
    assert parsed["error"] == "openspec-archive-aborted"


def test_run_archive_silent_abort_records_failed_state(
    env_setup, make_args, capsys, fake_repo: Path, monkeypatch
):
    """3.2 静默 abort → _do_phase_exit extra.reason == openspec-archive-aborted，
    progress 状态置为 failed。
    """
    p_with_repo = _make_archive_ready(env_setup, make_args, capsys, fake_repo)

    real_run = subprocess.run

    def fake_run(cmd, *args, **kwargs):
        if isinstance(cmd, list) and len(cmd) >= 2 and "openspec" in cmd[0]:
            r = MagicMock()
            r.returncode = 0
            r.stdout = "Aborted. No files were changed." if cmd[1] == "archive" else ""
            r.stderr = ""
            return r
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(_pipeline, "_find_openspec_bin", lambda override=None: "/fake/openspec")

    result = _pipeline.run_archive(p_with_repo, 1)
    assert result["error"] == "openspec-archive-aborted"

    s = json.loads(p_with_repo.state_json.read_text())
    entry = s["progress"][0]
    assert entry["status"] == "failed"
    assert entry["phases"]["archive"]["status"] == "failed"
    assert entry["phases"]["archive"].get("reason") == "openspec-archive-aborted"


def test_run_archive_nonzero_returncode_stays_archive_failed_no_effect_check(
    env_setup, make_args, capsys, fake_repo: Path, monkeypatch
):
    """3.3 回归：openspec archive returncode != 0 → 沿用 openspec-archive-failed，
    两分支互斥，不触发新核验（即使此时归档副作用碰巧未发生也报 archive-failed，
    且字段仍为 stderr_tail 而非 stdout_tail）。
    """
    p_with_repo = _make_archive_ready(env_setup, make_args, capsys, fake_repo)
    # 不创建归档副作用；但因 returncode != 0，effect 核验不应被触发。

    real_run = subprocess.run

    def fake_run(cmd, *args, **kwargs):
        if isinstance(cmd, list) and len(cmd) >= 2 and "openspec" in cmd[0] and cmd[1] == "validate":
            r = MagicMock()
            r.returncode = 0
            r.stdout = ""
            r.stderr = ""
            return r
        if isinstance(cmd, list) and len(cmd) >= 2 and "openspec" in cmd[0] and cmd[1] == "archive":
            r = MagicMock()
            r.returncode = 1
            r.stdout = ""
            r.stderr = "boom: archive command errored"
            return r
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(_pipeline, "_find_openspec_bin", lambda override=None: "/fake/openspec")

    result = _pipeline.run_archive(p_with_repo, 1)

    assert result["ok"] is False
    assert result["error"] == "openspec-archive-failed"
    assert result["stderr_tail"] == "boom: archive command errored"
    assert "stdout_tail" not in result


# ============================================================
# 接线测试：run_review_round routing guard（wire-verify-routing）
# ============================================================


def _make_p_with_repo(env_setup, fake_repo: Path):
    """把 env_setup Paths 的 repo_root 替换为 fake_repo。"""
    p = env_setup
    return type(p)(**{**p.__dict__, "repo_root": fake_repo})


def test_run_review_round_rejects_mimo_in_review_model(
    env_setup, make_args, capsys, monkeypatch, fake_repo: Path, tmp_path: Path
):
    """Scenario: 配置 review claude_model 含 mimo → run_review_round 拒绝执行并返回 routing-violation。

    接线测试：断言不变量 4（review 永不路由 MiMo）在 run_review_round 入口被强制。
    """
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")

    # 构造含 mimo 的 review 配置（claude_model 含 "mimo"）
    cfg_path = tmp_path / "kapi-mimo.toml"
    cfg_path.write_text(
        '[review]\nengine = "claude"\n[review.claude]\nmodel = "mimo-v2.5-pro"\n',
        encoding="utf-8",
    )

    p_with_repo = _make_p_with_repo(env_setup, fake_repo)

    with pytest.raises(SystemExit) as ei:
        _pipeline.run_review_round(p_with_repo, 1, 0, config_path=cfg_path)
    assert ei.value.code == 1

    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is False
    assert out["error"] == "routing-violation"
    rules = {v["rule"] for v in out["violations"]}
    assert "mimo_exec_only" in rules


def test_run_review_round_same_source_config_auto_routes_codex(
    env_setup, make_args, capsys, monkeypatch, fake_repo: Path, tmp_path: Path
):
    """Scenario: claude 生成源 + **显式**配置 review 与 coder 同源（相同 claude
    bin+model）→ 显式配置无条件透传，由 check_routing 以 gen_not_orthogonal
    可观察地拒绝——绝不静默重路由（change review-routing-backend-aware）。

    未显式配置（engine=None）的 backend-aware 自动选路见
    test_claude_generated_code_same_source_config_defaults_to_codex_review。
    """
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")

    # coder=claude(bin=claude, model=claude-opus-4-8) 与 review=claude(同 bin+model) → 同源
    cfg_path = tmp_path / "kapi-same.toml"
    cfg_path.write_text(
        '[coder]\nbackend = "claude"\nbin = "claude"\nmodel = "claude-opus-4-8"\n'
        '[review]\nengine = "claude"\n[review.claude]\nbin = "claude"\nmodel = "claude-opus-4-8"\n',
        encoding="utf-8",
    )

    p_with_repo = _make_p_with_repo(env_setup, fake_repo)

    with pytest.raises(SystemExit) as ei:
        _pipeline.run_review_round(p_with_repo, 1, 0, config_path=cfg_path)
    assert ei.value.code == 1
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out["ok"] is False
    assert out["error"] == "routing-violation"
    assert any(v["rule"] == "gen_not_orthogonal" for v in out["violations"])


def test_run_review_round_allows_legal_routing(
    env_setup, make_args, capsys, monkeypatch, fake_repo: Path, tmp_path: Path
):
    """Scenario: 合法路由（coder=claude，review=codex）→ check_routing 无 violation，review 正常进入原逻辑。

    接线测试：断言合法配置不被路由守卫误拦。
    """
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")

    # 合法：coder=claude, review=codex（不同源、不含 mimo）
    cfg_path = tmp_path / "kapi-legal.toml"
    cfg_path.write_text(
        '[coder]\nbackend = "claude"\n[review]\nengine = "codex"\n',
        encoding="utf-8",
    )

    review_payload = {"verdict": "approve", "findings": []}
    monkeypatch.setattr(_pipeline, "_codex_exec", _stub_codex_writes_review(review_payload))
    monkeypatch.setattr(_pipeline, "_find_codex_bin", lambda override=None: "/fake/codex")
    monkeypatch.setattr(
        _pipeline, "_portable_timeout_bin", lambda override=None: Path("/fake/pt")
    )

    p_with_repo = _make_p_with_repo(env_setup, fake_repo)

    result = _pipeline.run_review_round(p_with_repo, 1, 0, config_path=cfg_path)
    assert result["ok"] is True
    assert result["verdict"] == "approve"
    assert result.get("error") != "routing-violation"


def test_run_review_round_rejects_engine_name_cli_override_same_source(
    env_setup, make_args, capsys, monkeypatch, fake_repo: Path, tmp_path: Path
):
    """Scenario: 配置 review.engine=codex（通过校验），但 CLI --engine claude 覆盖后
    coder 与 review 同源（gen_not_orthogonal）→ 守卫必须用实际执行 engine 校验，拒绝执行。

    回归测试 F1：确保 engine_name CLI 覆盖场景下路由守卫检验的是实际执行的 engine，
    而非原始 cfg 中的 review.engine（codex），否则违规路由会绕过守卫。
    """
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")

    # 配置：coder=claude(bin=claude, model=claude-opus-4-8)，review.engine=codex
    # 若不修复：check_routing 看到 review.engine=codex，与 coder=claude 不同源 → 通过
    # 修复后：CLI engine_name="claude" 覆盖，check_routing 看到 review.engine=claude，
    #          与 coder 完全同源（同 bin+model）→ gen_not_orthogonal → 拒绝
    cfg_path = tmp_path / "kapi-codex-base.toml"
    cfg_path.write_text(
        '[coder]\nbackend = "claude"\nbin = "claude"\nmodel = "claude-opus-4-8"\n'
        '[review]\nengine = "codex"\n[review.claude]\nbin = "claude"\nmodel = "claude-opus-4-8"\n',
        encoding="utf-8",
    )

    p_with_repo = _make_p_with_repo(env_setup, fake_repo)

    with pytest.raises(SystemExit) as ei:
        _pipeline.run_review_round(p_with_repo, 1, 0, config_path=cfg_path, engine_name="claude")
    assert ei.value.code == 1

    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is False
    assert out["error"] == "routing-violation"
    rules = {v["rule"] for v in out["violations"]}
    assert "gen_not_orthogonal" in rules


def test_run_review_round_allows_engine_name_cli_override_different_source(
    env_setup, make_args, capsys, monkeypatch, fake_repo: Path, tmp_path: Path
):
    """Scenario: 配置 review.engine=codex，CLI --engine claude 覆盖，但 coder 与 review
    使用不同 model → 不同源，路由守卫应放行。

    回归测试 F1 正向场景：确保合法的 CLI engine 覆盖不会被误拒。
    """
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")

    # coder=claude(model=claude-sonnet)，review.claude.model=claude-opus → 不同源，合法
    cfg_path = tmp_path / "kapi-cli-claude-diff.toml"
    cfg_path.write_text(
        '[coder]\nbackend = "claude"\nbin = "claude"\nmodel = "claude-sonnet-4-5"\n'
        '[review]\nengine = "codex"\n[review.claude]\nbin = "claude"\nmodel = "claude-opus-4-8"\n',
        encoding="utf-8",
    )

    review_payload = {"verdict": "approve", "findings": []}
    monkeypatch.setattr(_pipeline, "_claude_exec", _stub_claude_writes_review(review_payload))
    monkeypatch.setattr(_pipeline, "_find_claude_bin", lambda override=None: "/fake/claude")
    monkeypatch.setattr(
        _pipeline, "_portable_timeout_bin", lambda override=None: Path("/fake/pt")
    )

    p_with_repo = _make_p_with_repo(env_setup, fake_repo)

    result = _pipeline.run_review_round(p_with_repo, 1, 0, config_path=cfg_path, engine_name="claude")
    assert result["ok"] is True
    assert result.get("error") != "routing-violation"


# ============================================================
# wire-verify-tests：record 阶段对 coder 自报 tests=pass 做真实复跑
# ============================================================

def _make_commit_and_summary(fake_repo: Path, p) -> tuple[str, Path]:
    """辅助：在 fake_repo 创建一个 commit + summary 文件，返回 (commit_hash, summary_path)。"""
    (fake_repo / "wire_test.txt").write_text("x")
    subprocess.run(["git", "add", "."], cwd=fake_repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "wire: test"], cwd=fake_repo, check=True)
    commit = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=fake_repo, capture_output=True, text=True
    ).stdout.strip()
    summary = p.run_dir / "001-add-foo" / "implement.summary.md"
    summary.parent.mkdir(parents=True, exist_ok=True)
    summary.write_text("# summary\n")
    return commit, summary


def test_record_implement_rerun_fail_overrides_self_report(
    env_setup, make_args, capsys, fake_repo: Path, monkeypatch
):
    """Scenario 3.1：复跑失败覆盖 coder 自报 → ok=False, tests_verified=False。"""
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")
    p = env_setup
    p_with_repo = type(p)(**{**p.__dict__, "repo_root": fake_repo})
    commit, summary = _make_commit_and_summary(fake_repo, p)

    # 注入 run_tests_result：复跑失败
    def fake_rerun(repo_root, cfg, runner=None):
        return {"no_command": False, "passed": False, "cmd": "pytest", "tail": "1 failed"}

    monkeypatch.setattr(_verify, "run_tests_result", fake_rerun)
    # 配置 rerun_tests=true（显式开启，不依赖 KAPI_MODE）
    monkeypatch.setattr(
        _pipeline, "load_config",
        lambda repo_root, **kw: _config.Config(
            verify=_config.VerifyConfig(rerun_tests=True)
        ),
    )

    result_line = f"RESULT: commit={commit} tasks=3 tests=pass summary={summary} notes=ok"
    result = _pipeline.record_implement(p_with_repo, 1, result_line)

    assert result["ok"] is False
    assert result["error"] == "rerun-tests-failed"
    assert result["tests"] == "fail"  # F1 regression: rerun failure must override self-report
    assert result["tests_verified"] is False
    assert "failed" in result.get("rerun_tail", "")

    s = json.loads(p.state_json.read_text())
    assert s["progress"][0]["status"] == "failed"
    # phase record must also carry tests="fail" so consumers see the override
    phase_record = s["progress"][0]["phases"]["implement"]
    assert phase_record.get("tests") == "fail"


def test_record_implement_rerun_pass_sets_verified_true(
    env_setup, make_args, capsys, fake_repo: Path, monkeypatch
):
    """Scenario 3.2：复跑通过 → ok=True, tests_verified=True。"""
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")
    p = env_setup
    p_with_repo = type(p)(**{**p.__dict__, "repo_root": fake_repo})
    commit, summary = _make_commit_and_summary(fake_repo, p)

    def fake_rerun(repo_root, cfg, runner=None):
        return {"no_command": False, "passed": True, "cmd": "pytest", "tail": "1 passed"}

    monkeypatch.setattr(_verify, "run_tests_result", fake_rerun)
    monkeypatch.setattr(
        _pipeline, "load_config",
        lambda repo_root, **kw: _config.Config(
            verify=_config.VerifyConfig(rerun_tests=True)
        ),
    )

    result_line = f"RESULT: commit={commit} tasks=3 tests=pass summary={summary} notes=ok"
    result = _pipeline.record_implement(p_with_repo, 1, result_line)

    assert result["ok"] is True
    assert result["tests_verified"] is True

    s = json.loads(p.state_json.read_text())
    assert s["progress"][0]["status"] == "reviewing"


def test_record_implement_rerun_disabled_skips_verify(
    env_setup, make_args, capsys, fake_repo: Path, monkeypatch
):
    """Scenario 3.3：rerun_tests=false → 不复跑，行为与现状一致，tests_verified=None。"""
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")
    p = env_setup
    p_with_repo = type(p)(**{**p.__dict__, "repo_root": fake_repo})
    commit, summary = _make_commit_and_summary(fake_repo, p)

    call_count = {"n": 0}

    def fake_rerun(repo_root, cfg, runner=None):
        call_count["n"] += 1
        return {"no_command": False, "passed": False, "cmd": "pytest", "tail": "fail"}

    monkeypatch.setattr(_verify, "run_tests_result", fake_rerun)
    monkeypatch.setattr(
        _pipeline, "load_config",
        lambda repo_root, **kw: _config.Config(
            verify=_config.VerifyConfig(rerun_tests=False)
        ),
    )

    result_line = f"RESULT: commit={commit} tasks=3 tests=pass summary={summary} notes=ok"
    result = _pipeline.record_implement(p_with_repo, 1, result_line)

    # 没有复跑：call_count 仍为 0
    assert call_count["n"] == 0
    # record 成功（采信自报）
    assert result["ok"] is True
    assert result.get("tests_verified") is None


def test_record_implement_rerun_no_command_degrades_gracefully(
    env_setup, make_args, capsys, fake_repo: Path, monkeypatch
):
    """Scenario 3.4：探测不到测试命令 → tests_verified=None，record 不失败。"""
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")
    p = env_setup
    p_with_repo = type(p)(**{**p.__dict__, "repo_root": fake_repo})
    commit, summary = _make_commit_and_summary(fake_repo, p)

    def fake_rerun(repo_root, cfg, runner=None):
        return {"no_command": True}

    monkeypatch.setattr(_verify, "run_tests_result", fake_rerun)
    monkeypatch.setattr(
        _pipeline, "load_config",
        lambda repo_root, **kw: _config.Config(
            verify=_config.VerifyConfig(rerun_tests=True)
        ),
    )

    result_line = f"RESULT: commit={commit} tasks=3 tests=pass summary={summary} notes=ok"
    result = _pipeline.record_implement(p_with_repo, 1, result_line)

    assert result["ok"] is True
    assert result["tests_verified"] is None

    s = json.loads(p.state_json.read_text())
    assert s["progress"][0]["status"] == "reviewing"


def test_record_fix_rerun_fail_overrides_self_report(
    env_setup, make_args, capsys, fake_repo: Path, monkeypatch
):
    """record_fix 同样支持复跑失败覆盖自报。"""
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")
    p = env_setup
    p_with_repo = type(p)(**{**p.__dict__, "repo_root": fake_repo})

    (fake_repo / "fix_wire.txt").write_text("fix")
    subprocess.run(["git", "add", "."], cwd=fake_repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "fix: wire"], cwd=fake_repo, check=True)
    commit = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=fake_repo, capture_output=True, text=True
    ).stdout.strip()
    base = p.run_dir / "001-add-foo"
    base.mkdir(parents=True, exist_ok=True)
    summary = base / "round-1.fix.summary.md"
    summary.write_text("# fix summary\n")

    def fake_rerun(repo_root, cfg, runner=None):
        return {"no_command": False, "passed": False, "cmd": "pytest", "tail": "2 failed"}

    monkeypatch.setattr(_verify, "run_tests_result", fake_rerun)
    monkeypatch.setattr(
        _pipeline, "load_config",
        lambda repo_root, **kw: _config.Config(
            verify=_config.VerifyConfig(rerun_tests=True)
        ),
    )

    result_line = (
        f"RESULT: commit={commit} fixed=1 tests=pass summary={summary} "
        f"categories_scanned=validation regressions_added=- notes=-"
    )
    result = _pipeline.record_fix(p_with_repo, 1, 1, result_line)

    assert result["ok"] is False
    assert result["error"] == "rerun-tests-failed"
    assert result["tests"] == "fail"  # F2 regression: rerun failure must override self-report in fix path
    assert result["tests_verified"] is False

    s = json.loads(p.state_json.read_text())
    assert s["progress"][0]["status"] == "needs-user-decision"
    # phase record must also carry tests="fail" so consumers see the override
    phase_record = s["progress"][0]["phases"]["fix-r1"]
    assert phase_record.get("tests") == "fail"


# ============================================================
# F1 回归：p.mode="auto" 时（KAPI_MODE 未设置）应触发复跑
# ============================================================


def test_should_rerun_tests_mode_auto_in_paths_no_env(monkeypatch):
    """_should_rerun_tests：p.mode=auto 且 KAPI_MODE 未设置 → 触发复跑。

    回归：auto 档默认编排路径不导出 KAPI_MODE 环境变量（--shell-exports deprecated），
    须从 p.mode（run.json 持久化）读取 mode 决定缺省值。
    """
    # 确保 KAPI_MODE 不在环境中
    monkeypatch.delenv("KAPI_MODE", raising=False)

    cfg = _config.Config(verify=_config.VerifyConfig(rerun_tests=None))  # 缺省

    # 构造 mode=auto 的 Paths（仅 mode 字段有意义，其余字段置 dummy）
    import dataclasses
    dummy_path = Path("/tmp/dummy")
    p_auto = _paths.Paths(
        repo_root=dummy_path,
        proj_key="dummy",
        task_log_dir=dummy_path,
        run_ts="2026-01-01-0000-00000",
        run_dir=dummy_path,
        state_json=dummy_path / "state.json",
        state_md=dummy_path / "state.md",
        index_file=dummy_path / "index.jsonl",
        schema_path=dummy_path / "schema.json",
        run_events=dummy_path / "events.jsonl",
        mode="auto",
    )
    p_interactive = dataclasses.replace(p_auto, mode="interactive")

    # auto 档：KAPI_MODE 未设置，p.mode=auto → 应复跑
    assert _pipeline._should_rerun_tests(cfg, p_auto) is True

    # interactive 档：KAPI_MODE 未设置，p.mode=interactive → 不复跑
    assert _pipeline._should_rerun_tests(cfg, p_interactive) is False

    # p=None 时（旧调用路径）→ 不复跑
    assert _pipeline._should_rerun_tests(cfg, None) is False


def test_should_rerun_tests_env_overrides_paths_mode(monkeypatch):
    """KAPI_MODE 环境变量优先于 p.mode（兼容旧 --shell-exports 路径）。"""
    # KAPI_MODE=auto 但 p.mode=interactive → 应复跑（env 优先）
    monkeypatch.setenv("KAPI_MODE", "auto")
    cfg = _config.Config(verify=_config.VerifyConfig(rerun_tests=None))

    import dataclasses
    dummy_path = Path("/tmp/dummy")
    p_interactive = _paths.Paths(
        repo_root=dummy_path,
        proj_key="dummy",
        task_log_dir=dummy_path,
        run_ts="2026-01-01-0000-00000",
        run_dir=dummy_path,
        state_json=dummy_path / "state.json",
        state_md=dummy_path / "state.md",
        index_file=dummy_path / "index.jsonl",
        schema_path=dummy_path / "schema.json",
        run_events=dummy_path / "events.jsonl",
        mode="interactive",
    )
    assert _pipeline._should_rerun_tests(cfg, p_interactive) is True

    # KAPI_MODE=interactive 但 p.mode=auto → 不复跑（env 优先）
    monkeypatch.setenv("KAPI_MODE", "interactive")
    p_auto = dataclasses.replace(p_interactive, mode="auto")
    assert _pipeline._should_rerun_tests(cfg, p_auto) is False


def test_record_implement_auto_mode_rerun_via_paths(
    env_setup, make_args, capsys, fake_repo: Path, monkeypatch
):
    """F1 回归：record_implement 在 KAPI_MODE 未设置、p.mode=auto 时触发真实复跑。

    模拟 kapi init --auto 的默认编排路径（不设 KAPI_MODE）。
    """
    monkeypatch.delenv("KAPI_MODE", raising=False)

    _bootstrap_run(env_setup, make_args, capsys, "add-foo")
    p = env_setup
    # 注入 p.mode=auto（模拟 run.json 里写了 mode=auto）
    import dataclasses
    p_auto = dataclasses.replace(p, mode="auto")
    p_with_repo = dataclasses.replace(p_auto, repo_root=fake_repo)
    commit, summary = _make_commit_and_summary(fake_repo, p)

    rerun_called = {"n": 0}

    def fake_rerun(repo_root, cfg, runner=None):
        rerun_called["n"] += 1
        return {"no_command": False, "passed": True, "cmd": "pytest", "tail": "1 passed"}

    monkeypatch.setattr(_verify, "run_tests_result", fake_rerun)
    monkeypatch.setattr(
        _pipeline, "load_config",
        lambda repo_root, **kw: _config.Config(
            verify=_config.VerifyConfig(rerun_tests=None)  # 显式缺省 → 由 p.mode 决定
        ),
    )

    result_line = f"RESULT: commit={commit} tasks=3 tests=pass summary={summary} notes=ok"
    result = _pipeline.record_implement(p_with_repo, 1, result_line)

    # p.mode=auto 应触发复跑
    assert rerun_called["n"] == 1, "auto 档缺省时应触发真实复跑"
    assert result["ok"] is True
    assert result["tests_verified"] is True


# ============================================================
# change change-wall-clock-budget task 9：拆除 category_recurrence_after_sweep_claim
# ============================================================


def _seed_phases(p, seq, phases):
    def mutate(state):
        entry = state["progress"][seq - 1]
        entry["phases"] = dict(phases)
    _state.update_state(p.state_json, p.state_md, mutate)


def test_emit_category_recurrence_removed_from_telemetry():
    # task 9.1：拆除后 telemetry 模块不再暴露 emit_category_recurrence。
    assert not hasattr(_pipeline._telemetry, "emit_category_recurrence")


def test_review_phase_exit_no_new_state_field_persisted(
    env_setup, make_args, capsys, monkeypatch
):
    p = env_setup
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")
    _seed_phases(
        p, 1,
        {
            "review-r0": {"status": "done", "blocking": 1, "categories": ["error-handling"]},
            "fix-r1": {"status": "done", "categories_scanned": "error-handling"},
        },
    )
    _pipeline._do_review_phase_exit_and_trend(
        p, 1, "review-r1", {"blocking": 1, "categories": ["error-handling"], "verdict": "x"}
    )
    state = _state.read_state(p.state_json)
    entry = state["progress"][0]
    # 不落盘任何复现证据字段（拆除后仍不引入任何新 state 字段）
    assert "category_recurrence_evidence" not in entry
    assert "recurred_categories" not in entry
    assert "category_streaks" not in entry
    for ph in entry["phases"].values():
        assert "recurred_categories" not in ph
        assert "category_recurrence_evidence" not in ph


def test_review_phase_exit_duration_blocking_trend_categories_seen_still_work(
    env_setup, make_args, capsys, monkeypatch
):
    # 拆除复现检测后，review phase-exit 其余逻辑（duration_ms / blocking_trend /
    # categories_seen / events.jsonl）不受影响（design D8）。
    p = env_setup
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")
    out = _pipeline._do_review_phase_exit_and_trend(
        p, 1, "review-r0", {"blocking": 1, "categories": ["b"], "verdict": "x"}
    )
    assert out["blocking_trend"] == [1]
    state = _state.read_state(p.state_json)
    entry = state["progress"][0]
    assert entry["categories_seen"] == ["b"]
    assert entry["phases"]["review-r0"]["status"] == "done"


def test_review_phase_exit_repeat_category_emits_no_recurrence_telemetry(
    env_setup, make_args, capsys, monkeypatch
):
    """round-1 fix（F9）：曾经会触发 emit_category_recurrence 的确切场景
    （fix-r1 自报 error-handling 后 review-r1 再次命中）拆除后，
    整条 review phase-exit 路径 MUST NOT 再产出任何带 "recurrence" 字样的
    telemetry kind——不是靠 emit_category_recurrence 函数已不存在这一点侥幸
    通过，而是穷举本次调用实际 emit 的每一条事件逐一核验。
    """
    p = env_setup
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")
    _seed_phases(
        p, 1,
        {
            "review-r0": {"status": "done", "blocking": 1, "categories": ["error-handling"]},
            "fix-r1": {"status": "done", "categories_scanned": "error-handling"},
        },
    )
    emitted: list[dict] = []
    real_emit_event = _pipeline._telemetry.emit_event

    def _capture_emit_event(record, **kwargs):
        emitted.append(dict(record))
        return real_emit_event(record, **kwargs)

    monkeypatch.setattr(_pipeline._telemetry, "emit_event", _capture_emit_event)

    _pipeline._do_review_phase_exit_and_trend(
        p, 1, "review-r1",
        {"blocking": 1, "categories": ["error-handling"], "verdict": "x"},
    )

    assert emitted, "本次调用应至少 emit 一条 telemetry 事件（结算观测），否则本测试未真正触发被观测路径"
    for record in emitted:
        kind = str(record.get("kind") or "")
        assert "recurrence" not in kind, f"意外的复现相关 telemetry：{record}"


# ============================================================
# commit-not-on-run-branch（fix-coder-cwd-desync：ancestor 门）
# ============================================================


def _make_linked_worktree_with_stray_commit(fake_repo: Path, tmp_path: Path) -> tuple[Path, str]:
    """建 linked worktree，然后在主 checkout 上再提交一笔（模拟 cwd 漂移的 coder）。

    返回 (worktree_path, 主分支上的漂移 commit hash)。该 commit 在共享对象库中
    可见（cat-file 门穿透），但不在 worktree HEAD 祖先链上。
    """
    wt = tmp_path / "wt"
    subprocess.run(
        ["git", "worktree", "add", "-b", "kapi/test", str(wt), "HEAD"],
        cwd=fake_repo, check=True, capture_output=True,
    )
    (fake_repo / "stray.txt").write_text("drifted")
    subprocess.run(["git", "add", "stray.txt"], cwd=fake_repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "feat: drifted"], cwd=fake_repo, check=True)
    stray = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=fake_repo, capture_output=True, text=True
    ).stdout.strip()
    return wt, stray


def test_record_implement_rejects_commit_not_on_run_branch(
    env_setup, make_args, capsys, fake_repo: Path, tmp_path: Path
):
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")
    wt, stray = _make_linked_worktree_with_stray_commit(fake_repo, tmp_path)

    p = env_setup
    p_with_repo = type(p)(**{**p.__dict__, "repo_root": wt})
    summary = p.run_dir / "001-add-foo" / "implement.summary.md"
    summary.parent.mkdir(parents=True, exist_ok=True)
    summary.write_text("# impl summary\n")

    result_line = f"RESULT: commit={stray} tasks=3 tests=pass summary={summary} notes=ok"
    result = _pipeline.record_implement(p_with_repo, 1, result_line)
    assert result["ok"] is False
    assert result["error"] == "commit-not-on-run-branch"
    assert result["commit"] == stray
    assert "hint" in result

    s = json.loads(p.state_json.read_text())
    assert s["progress"][0]["status"] == "failed"


def test_record_implement_accepts_commit_on_worktree_head(
    env_setup, make_args, capsys, fake_repo: Path, tmp_path: Path
):
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")
    wt = tmp_path / "wt2"
    subprocess.run(
        ["git", "worktree", "add", "-b", "kapi/test2", str(wt), "HEAD"],
        cwd=fake_repo, check=True, capture_output=True,
    )
    # coder 正常在 worktree 内提交
    (wt / "ok.txt").write_text("good")
    subprocess.run(["git", "add", "ok.txt"], cwd=wt, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "feat: ok"], cwd=wt, check=True)
    commit = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=wt, capture_output=True, text=True
    ).stdout.strip()

    p = env_setup
    p_with_repo = type(p)(**{**p.__dict__, "repo_root": wt})
    summary = p.run_dir / "001-add-foo" / "implement.summary.md"
    summary.parent.mkdir(parents=True, exist_ok=True)
    summary.write_text("# impl summary\n")

    result_line = f"RESULT: commit={commit} tasks=3 tests=pass summary={summary} notes=ok"
    result = _pipeline.record_implement(p_with_repo, 1, result_line)
    assert result["ok"] is True
    assert result["commit"] == commit


def test_record_fix_rejects_commit_not_on_run_branch(
    env_setup, make_args, capsys, fake_repo: Path, tmp_path: Path
):
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")
    wt, stray = _make_linked_worktree_with_stray_commit(fake_repo, tmp_path)

    p = env_setup
    p_with_repo = type(p)(**{**p.__dict__, "repo_root": wt})
    base = p.run_dir / "001-add-foo"
    base.mkdir(parents=True, exist_ok=True)
    summary = base / "round-1.fix.summary.md"
    summary.write_text("# fix summary\n")

    result_line = (
        f"RESULT: commit={stray} fixed=1 tests=pass summary={summary} "
        f"categories_scanned=validation regressions_added=- notes=-"
    )
    result = _pipeline.record_fix(p_with_repo, 1, 1, result_line)
    assert result["ok"] is False
    assert result["error"] == "commit-not-on-run-branch"


# ============================================================
# add-kimi-native-runtime：Native generation and review routing
# （tasks.md 2.1/2.3/2.6/2.7/2.8）
# ============================================================


def test_kimi_generated_code_defaults_to_codex_review(
    env_setup, make_args, capsys, monkeypatch, fake_repo: Path, tmp_path: Path
):
    """change review-routing-backend-aware：只有 codex 生成源默认 claude review；
    kimi 生成源未显式配置 engine 时默认 codex review。"""
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")
    state = json.loads(env_setup.state_json.read_text(encoding="utf-8"))
    state["progress"][0].setdefault("phases", {})["implement"] = {
        "status": "done",
        "generator_backend": "kimi",
        "commit": "abc",
    }
    env_setup.state_json.write_text(json.dumps(state), encoding="utf-8")

    cfg_path = tmp_path / "single-pass.toml"
    cfg_path.write_text(
        "[review]\nadversarial_round0 = false\n", encoding="utf-8"
    )
    calls: list[str] = []
    stub = _stub_codex_writes_review({"verdict": "approve", "findings": []})

    def recording_codex(**kwargs):
        calls.append("codex")
        return stub(**kwargs)

    monkeypatch.setattr(_pipeline, "_codex_exec", recording_codex)
    monkeypatch.setattr(_pipeline, "_find_codex_bin", lambda override=None: "/fake/codex")
    monkeypatch.setattr(
        _pipeline,
        "_portable_timeout_bin",
        lambda override=None: Path("/fake/portable-timeout"),
    )
    p = type(env_setup)(**{**env_setup.__dict__, "repo_root": fake_repo})
    result = _pipeline.run_review_round(p, 1, 0, config_path=cfg_path)
    assert result["ok"] is True
    assert calls == ["codex"]


def test_explicit_kimi_review_engine_is_rejected(
    env_setup, make_args, capsys, fake_repo: Path
):
    """round-3 F1 措辞校正：这是固定校验顺序的第 1 步——engine 白名单拒绝，
    在 generator_backend 是否为 kimi 之前就已经拒绝，不依赖生成者身份。
    """
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")
    p = env_setup
    p_with_repo = type(p)(**{**p.__dict__, "repo_root": fake_repo})
    with pytest.raises(ValueError, match="未知 review engine") as ei:
        _pipeline.run_review_round(p_with_repo, 1, 0, engine_name="kimi")
    assert "kimi" in str(ei.value)


def test_explicit_codex_review_of_kimi_generated_code_is_allowed(
    env_setup, make_args, capsys, fake_repo: Path, monkeypatch, tmp_path: Path
):
    """change review-routing-backend-aware（断言方向翻转）：Kimi 生成的产物
    显式请求 codex engine 应被放行——原 kimi_review_not_claude 硬规则已废除，
    显式指定只受 gen⊥verify / mimo exec-only 结构性不变量约束。"""
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")
    state = json.loads(env_setup.state_json.read_text(encoding="utf-8"))
    state["progress"][0].setdefault("phases", {})["implement"] = {
        "status": "done",
        "generator_backend": "kimi",
        "commit": "abc",
    }
    env_setup.state_json.write_text(json.dumps(state), encoding="utf-8")

    cfg_path = tmp_path / "single-pass.toml"
    cfg_path.write_text(
        "[review]\nadversarial_round0 = false\n", encoding="utf-8"
    )
    p_with_repo = _make_p_with_repo(env_setup, fake_repo)

    codex_calls: list[str] = []
    stub = _stub_codex_writes_review({"verdict": "approve", "findings": []})

    def recording_codex(**kwargs):
        codex_calls.append("codex")
        return stub(**kwargs)

    monkeypatch.setattr(_pipeline, "_codex_exec", recording_codex)
    monkeypatch.setattr(_pipeline, "_find_codex_bin", lambda override=None: "/fake/codex")
    monkeypatch.setattr(
        _pipeline,
        "_portable_timeout_bin",
        lambda override=None: Path("/fake/portable-timeout"),
    )
    result = _pipeline.run_review_round(
        p_with_repo, 1, 0, engine_name="codex", config_path=cfg_path
    )
    assert result["ok"] is True
    assert codex_calls == ["codex"]


def _seed_generator_backend(env_setup, phase: str, backend: str = "kimi") -> None:
    """把某 phase 标记为已由指定 backend 起始（round-3 F3 回归用；
    record_implement/record_fix 从不读取该字段，只是确认既有确定性拒绝
    路径在 Kimi 起始的 phase 上同样可达）。"""
    state = json.loads(env_setup.state_json.read_text(encoding="utf-8"))
    state["progress"][0].setdefault("phases", {})[phase] = {
        "status": "running",
        "generator_backend": backend,
    }
    env_setup.state_json.write_text(json.dumps(state), encoding="utf-8")


def test_record_implement_kimi_backend_missing_result_line_blocked(
    env_setup, make_args, capsys, fake_repo: Path, monkeypatch
):
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")
    _seed_generator_backend(env_setup, "implement")
    p = env_setup
    p_with_repo = type(p)(**{**p.__dict__, "repo_root": fake_repo})

    review_calls: list[str] = []
    monkeypatch.setattr(
        _pipeline, "run_review_round",
        lambda *a, **kw: review_calls.append(1) or {"ok": True},
    )

    result = _pipeline.record_implement(p_with_repo, 1, "not a result line at all")
    assert result["ok"] is False
    assert result["error"] == "result-line-missing"
    assert review_calls == []
    s = json.loads(p.state_json.read_text())
    assert s["progress"][0]["status"] == "failed"


def test_record_implement_kimi_backend_commit_not_found_blocked(
    env_setup, make_args, capsys, fake_repo: Path, monkeypatch
):
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")
    _seed_generator_backend(env_setup, "implement")
    p = env_setup
    p_with_repo = type(p)(**{**p.__dict__, "repo_root": fake_repo})

    review_calls: list[str] = []
    monkeypatch.setattr(
        _pipeline, "run_review_round",
        lambda *a, **kw: review_calls.append(1) or {"ok": True},
    )

    summary = p.run_dir / "001-add-foo" / "implement.summary.md"
    summary.parent.mkdir(parents=True, exist_ok=True)
    summary.write_text("# impl summary\n")
    bogus_commit = "0" * 40
    result_line = f"RESULT: commit={bogus_commit} tasks=3 tests=pass summary={summary} notes=ok"
    result = _pipeline.record_implement(p_with_repo, 1, result_line)
    assert result["ok"] is False
    assert result["error"] == "commit-not-found"
    assert review_calls == []
    s = json.loads(p.state_json.read_text())
    assert s["progress"][0]["status"] == "failed"


def test_record_implement_kimi_backend_rerun_tests_failed_blocked(
    env_setup, make_args, capsys, fake_repo: Path, monkeypatch
):
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")
    _seed_generator_backend(env_setup, "implement")
    p = env_setup
    p_with_repo = type(p)(**{**p.__dict__, "repo_root": fake_repo})
    commit, summary = _make_commit_and_summary(fake_repo, p)

    def fake_rerun(repo_root, cfg, runner=None):
        return {"no_command": False, "passed": False, "cmd": "pytest", "tail": "1 failed"}

    monkeypatch.setattr(_verify, "run_tests_result", fake_rerun)
    monkeypatch.setattr(
        _pipeline, "load_config",
        lambda repo_root, **kw: _config.Config(
            verify=_config.VerifyConfig(rerun_tests=True)
        ),
    )
    review_calls: list[str] = []
    monkeypatch.setattr(
        _pipeline, "run_review_round",
        lambda *a, **kw: review_calls.append(1) or {"ok": True},
    )

    result_line = f"RESULT: commit={commit} tasks=3 tests=pass summary={summary} notes=ok"
    result = _pipeline.record_implement(p_with_repo, 1, result_line)
    assert result["ok"] is False
    assert result["error"] == "rerun-tests-failed"
    assert review_calls == []
    s = json.loads(p.state_json.read_text())
    assert s["progress"][0]["status"] == "failed"


def test_record_fix_kimi_backend_missing_result_line_blocked(
    env_setup, make_args, capsys, fake_repo: Path, monkeypatch
):
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")
    _seed_generator_backend(env_setup, "fix-r1")
    p = env_setup
    p_with_repo = type(p)(**{**p.__dict__, "repo_root": fake_repo})

    review_calls: list[str] = []
    monkeypatch.setattr(
        _pipeline, "run_review_round",
        lambda *a, **kw: review_calls.append(1) or {"ok": True},
    )

    result = _pipeline.record_fix(p_with_repo, 1, 1, "not a result line at all")
    assert result["ok"] is False
    assert result["error"] == "result-line-missing"
    assert review_calls == []


def test_record_fix_kimi_backend_commit_not_found_blocked(
    env_setup, make_args, capsys, fake_repo: Path, monkeypatch
):
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")
    _seed_generator_backend(env_setup, "fix-r1")
    p = env_setup
    p_with_repo = type(p)(**{**p.__dict__, "repo_root": fake_repo})

    review_calls: list[str] = []
    monkeypatch.setattr(
        _pipeline, "run_review_round",
        lambda *a, **kw: review_calls.append(1) or {"ok": True},
    )

    base = p.run_dir / "001-add-foo"
    base.mkdir(parents=True, exist_ok=True)
    summary = base / "round-1.fix.summary.md"
    summary.write_text("# fix summary\n")
    bogus_commit = "0" * 40
    result_line = (
        f"RESULT: commit={bogus_commit} fixed=1 tests=pass summary={summary} "
        f"categories_scanned=validation regressions_added=- notes=-"
    )
    result = _pipeline.record_fix(p_with_repo, 1, 1, result_line)
    assert result["ok"] is False
    assert result["error"] == "commit-not-found"
    assert review_calls == []


def test_record_fix_kimi_backend_rerun_tests_failed_blocked(
    env_setup, make_args, capsys, fake_repo: Path, monkeypatch
):
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")
    _seed_generator_backend(env_setup, "fix-r1")
    p = env_setup
    p_with_repo = type(p)(**{**p.__dict__, "repo_root": fake_repo})

    (fake_repo / "fix_wire_kimi.txt").write_text("fix")
    subprocess.run(["git", "add", "."], cwd=fake_repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "fix: wire kimi"], cwd=fake_repo, check=True)
    commit = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=fake_repo, capture_output=True, text=True
    ).stdout.strip()
    base = p.run_dir / "001-add-foo"
    base.mkdir(parents=True, exist_ok=True)
    summary = base / "round-1.fix.summary.md"
    summary.write_text("# fix summary\n")

    def fake_rerun(repo_root, cfg, runner=None):
        return {"no_command": False, "passed": False, "cmd": "pytest", "tail": "2 failed"}

    monkeypatch.setattr(_verify, "run_tests_result", fake_rerun)
    monkeypatch.setattr(
        _pipeline, "load_config",
        lambda repo_root, **kw: _config.Config(
            verify=_config.VerifyConfig(rerun_tests=True)
        ),
    )
    review_calls: list[str] = []
    monkeypatch.setattr(
        _pipeline, "run_review_round",
        lambda *a, **kw: review_calls.append(1) or {"ok": True},
    )

    result_line = (
        f"RESULT: commit={commit} fixed=1 tests=pass summary={summary} "
        f"categories_scanned=validation regressions_added=- notes=-"
    )
    result = _pipeline.record_fix(p_with_repo, 1, 1, result_line)
    assert result["ok"] is False
    assert result["error"] == "rerun-tests-failed"
    assert review_calls == []


def test_kimi_generated_code_review_dependency_missing_does_not_fallback(
    env_setup, make_args, capsys, monkeypatch, fake_repo: Path
):
    """round-2 F4 修复（新语义）：Kimi 生成，未显式配置时默认路由 codex review，
    但 codex 二进制缺失——必须走既有 dependency_missing 结构化错误，不静默
    降级为 claude 或 kimi 自审。
    """
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")
    state = json.loads(env_setup.state_json.read_text(encoding="utf-8"))
    state["progress"][0].setdefault("phases", {})["implement"] = {
        "status": "done",
        "generator_backend": "kimi",
        "commit": "abc",
    }
    env_setup.state_json.write_text(json.dumps(state), encoding="utf-8")

    def raise_missing(override=None):
        raise FileNotFoundError(
            "未在 PATH 中找到 codex 命令；请安装 codex CLI 或在 [review] codex_bin 指定"
        )

    monkeypatch.setattr(_pipeline, "_find_codex_bin", raise_missing)
    claude_calls: list[str] = []
    monkeypatch.setattr(
        _pipeline, "_find_claude_bin",
        lambda *a, **kw: claude_calls.append(1) or "/fake/claude",
    )
    exec_calls: list[str] = []
    monkeypatch.setattr(
        _pipeline, "_claude_exec",
        lambda **kwargs: exec_calls.append("claude-exec") or 0,
    )

    args = make_args(
        seq=1, round_n=0, retries=1, timeout=900, codex_bin=None,
        portable_timeout=None, engine=None, config=None,
    )
    with pytest.raises(SystemExit) as ei:
        _pipeline.cli_review_run(args)
    assert ei.value.code == 4
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out["error"] == "dependency_missing"
    assert claude_calls == []
    assert exec_calls == []


def test_kimi_generated_code_review_claude_exec_failed_does_not_fallback(
    env_setup, make_args, capsys, monkeypatch, fake_repo: Path, tmp_path: Path
):
    """对称于 test_run_review_round_claude_fails_then_retry_fails，固定
    engine_name="claude"、phase 的 generator_backend="kimi"。"""
    _bootstrap_run(env_setup, make_args, capsys, "add-foo")
    state = json.loads(env_setup.state_json.read_text(encoding="utf-8"))
    state["progress"][0].setdefault("phases", {})["implement"] = {
        "status": "done",
        "generator_backend": "kimi",
        "commit": "abc",
    }
    env_setup.state_json.write_text(json.dumps(state), encoding="utf-8")

    cfg_path = tmp_path / "kapi-kimi-claude-fail.toml"
    cfg_path.write_text(
        '[coder]\nbackend = "kimi"\n[review]\nengine = "claude"\n',
        encoding="utf-8",
    )

    calls = []

    def fail_claude(**kwargs):
        calls.append(1)
        return 65  # JSON 提取失败

    monkeypatch.setattr(_pipeline, "_claude_exec", fail_claude)
    monkeypatch.setattr(
        _pipeline, "_find_claude_bin", lambda override=None: "/fake/claude"
    )
    monkeypatch.setattr(
        _pipeline, "_portable_timeout_bin", lambda override=None: Path("/fake/pt")
    )
    codex_calls: list[str] = []
    monkeypatch.setattr(
        _pipeline, "_codex_exec",
        lambda **kwargs: codex_calls.append("codex-exec") or 0,
    )

    p_with_repo = type(env_setup)(**{**env_setup.__dict__, "repo_root": fake_repo})
    result = _pipeline.run_review_round(
        p_with_repo, 1, 0, retries=1, engine_name="claude", config_path=cfg_path
    )
    assert result["ok"] is False
    assert result["error"] == "claude-exec-failed"
    assert result["engine"] == "claude"
    assert len(calls) == 2
    assert codex_calls == []
