"""config.py 测试：候选路径优先级、TOML 解析、错误处理。"""

from __future__ import annotations

from pathlib import Path

import pytest

from kapi import config as _config


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_load_config_defaults_when_no_file(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    cfg = _config.load_config(repo, home=home)
    # None = 未显式配置（实效引擎由 resolve_review_engine 按生成身份解析）
    assert cfg.review.engine is None
    # effective_engine：显式值优先；None 时 codex 生成→claude，其它→codex
    assert cfg.review.effective_engine("codex") == "claude"
    assert cfg.review.effective_engine("claude") == "codex"
    assert cfg.review.effective_engine("kimi") == "codex"
    assert cfg.spec_review.effective_engine("codex") == "claude"
    assert cfg.spec_review.effective_engine("kimi") == "codex"
    assert _config.ReviewEngineConfig(engine="claude").effective_engine("kimi") == "claude"
    assert cfg.review.codex_bin is None
    assert cfg.review.claude_bin is None
    assert cfg.review.claude_model is None
    assert cfg.review.claude_extra_args == ()
    assert cfg.source == "<default>"


def test_load_config_project_local_wins(tmp_path: Path):
    repo = tmp_path / "repo"
    home = tmp_path / "home"
    repo.mkdir()
    home.mkdir()
    _write(
        repo / ".kapi" / "config.toml",
        '[review]\nengine = "claude"\n[review.claude]\nbin = "/proj/claude"\n',
    )
    _write(
        home / ".config" / "kapi" / "config.toml",
        '[review]\nengine = "codex"\n',
    )
    cfg = _config.load_config(repo, home=home)
    assert cfg.review.engine == "claude"
    assert cfg.review.claude_bin == "/proj/claude"
    assert cfg.source.endswith("repo/.kapi/config.toml")


def test_load_config_user_global_fallback(tmp_path: Path):
    repo = tmp_path / "repo"
    home = tmp_path / "home"
    repo.mkdir()
    home.mkdir()
    _write(
        home / ".config" / "kapi" / "config.toml",
        '[review]\nengine = "claude"\n[review.claude]\nmodel = "claude-opus-4-7"\n'
        'extra_args = ["--permission-mode", "default"]\n',
    )
    cfg = _config.load_config(repo, home=home)
    assert cfg.review.engine == "claude"
    assert cfg.review.claude_model == "claude-opus-4-7"
    assert cfg.review.claude_extra_args == ("--permission-mode", "default")


def test_load_config_task_log_fallback(tmp_path: Path):
    repo = tmp_path / "repo"
    home = tmp_path / "home"
    repo.mkdir()
    home.mkdir()
    _write(
        home / "task_log" / "config.toml",
        '[review]\nengine = "codex"\n[review.codex]\nbin = "/opt/codex"\n',
    )
    cfg = _config.load_config(repo, home=home)
    assert cfg.review.codex_bin == "/opt/codex"


def test_load_config_override_path(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    explicit = tmp_path / "other.toml"
    _write(explicit, '[review]\nengine = "claude"\n')
    cfg = _config.load_config(repo, override_path=explicit)
    assert cfg.review.engine == "claude"
    assert cfg.source == str(explicit)


def test_load_config_override_missing_raises(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    with pytest.raises(_config.ConfigError, match="不存在"):
        _config.load_config(repo, override_path=tmp_path / "nope.toml")


def test_load_config_invalid_engine_rejected(tmp_path: Path):
    repo = tmp_path / "repo"
    home = tmp_path / "home"
    repo.mkdir()
    home.mkdir()
    _write(repo / ".kapi" / "config.toml", '[review]\nengine = "gemini"\n')
    with pytest.raises(_config.ConfigError, match="未知 review engine"):
        _config.load_config(repo, home=home)


def test_load_config_invalid_extra_args_type(tmp_path: Path):
    repo = tmp_path / "repo"
    home = tmp_path / "home"
    repo.mkdir()
    home.mkdir()
    _write(
        repo / ".kapi" / "config.toml",
        '[review.claude]\nextra_args = [1, 2]\n',
    )
    with pytest.raises(_config.ConfigError, match="extra_args"):
        _config.load_config(repo, home=home)


def test_load_config_invalid_toml_syntax(tmp_path: Path):
    repo = tmp_path / "repo"
    home = tmp_path / "home"
    repo.mkdir()
    home.mkdir()
    _write(repo / ".kapi" / "config.toml", "[review\nengine = ?\n")
    with pytest.raises(_config.ConfigError, match="TOML 解析失败"):
        _config.load_config(repo, home=home)


# ============================================================
# [coder] backend + per-phase 路由（MiMo 默认关，按需开）
# ============================================================


def _write_cfg(tmp_path, body: str):
    import pathlib
    d = pathlib.Path(tmp_path) / ".kapi"
    d.mkdir(parents=True, exist_ok=True)
    (d / "config.toml").write_text(body, encoding="utf-8")
    return pathlib.Path(tmp_path)


def test_coder_backend_default_none(tmp_path):
    from kapi.config import load_config
    cfg = load_config(tmp_path)  # 无配置文件
    assert cfg.coder.backend is None
    assert cfg.coder.effective_backend == "claude"
    assert cfg.coder.phase_backends == ()


def test_coder_phase_backends_parsed(tmp_path):
    from kapi.config import load_config
    repo = _write_cfg(tmp_path, '[coder]\nbackend="claude"\n[coder.phase]\nfix="mimo"\n')
    cfg = load_config(repo)
    assert cfg.coder.backend == "claude"
    assert cfg.coder.backend_for_phase("fix") == "mimo"
    assert cfg.coder.backend_for_phase("implement") == "claude"


def test_coder_phase_unknown_backend_rejected(tmp_path):
    from kapi.config import load_config, ConfigError
    repo = _write_cfg(tmp_path, '[coder.phase]\nfix="gpt5"\n')
    with pytest.raises(ConfigError):
        load_config(repo)


def test_coder_unknown_backend_rejected(tmp_path):
    from kapi.config import load_config, ConfigError
    repo = _write_cfg(tmp_path, '[coder]\nbackend="gpt5"\n')
    with pytest.raises(ConfigError):
        load_config(repo)


def test_supported_coder_backends_includes_kimi():
    assert "kimi" in _config.SUPPORTED_CODER_BACKENDS
    assert _config.DISPATCH_DEFAULTS["kimi"] == "headless"


def test_coder_kimi_backend_parsed(tmp_path):
    from kapi.config import load_config
    repo = _write_cfg(tmp_path, '[coder]\nbackend="kimi"\n')
    cfg = load_config(repo)
    assert cfg.coder.backend == "kimi"
    assert cfg.coder.effective_backend == "kimi"


# ============================================================
# [coder].category_streak_threshold（change fix-prompt-exhaustive-sweep task 1）
# ============================================================


def test_category_streak_threshold_default_two(tmp_path):
    from kapi.config import load_config
    cfg = load_config(tmp_path)  # 无配置文件
    assert cfg.coder.category_streak_threshold == 2


def test_category_streak_threshold_explicit_parsed(tmp_path):
    from kapi.config import load_config
    repo = _write_cfg(tmp_path, "[coder]\ncategory_streak_threshold = 3\n")
    cfg = load_config(repo)
    assert cfg.coder.category_streak_threshold == 3


def test_category_streak_threshold_non_int_rejected(tmp_path):
    from kapi.config import load_config, ConfigError
    repo = _write_cfg(tmp_path, '[coder]\ncategory_streak_threshold = "two"\n')
    with pytest.raises(ConfigError, match="category_streak_threshold"):
        load_config(repo)


def test_category_streak_threshold_below_one_rejected(tmp_path):
    from kapi.config import load_config, ConfigError
    repo = _write_cfg(tmp_path, "[coder]\ncategory_streak_threshold = 0\n")
    with pytest.raises(ConfigError, match="category_streak_threshold"):
        load_config(repo)


def test_category_streak_threshold_bool_rejected(tmp_path):
    # bool 是 int 子类，必须显式拒绝（true 会被误当 1）
    from kapi.config import load_config, ConfigError
    repo = _write_cfg(tmp_path, "[coder]\ncategory_streak_threshold = true\n")
    with pytest.raises(ConfigError, match="category_streak_threshold"):
        load_config(repo)


# ============================================================
# [coder].wall_clock_budget_hours（change change-wall-clock-budget task 1）
# ============================================================


def test_wall_clock_budget_hours_default_eight(tmp_path):
    from kapi.config import load_config
    cfg = load_config(tmp_path)  # 无配置文件
    assert cfg.coder.wall_clock_budget_hours == 8.0


def test_wall_clock_budget_hours_explicit_int_parsed(tmp_path):
    from kapi.config import load_config
    repo = _write_cfg(tmp_path, "[coder]\nwall_clock_budget_hours = 4\n")
    cfg = load_config(repo)
    assert cfg.coder.wall_clock_budget_hours == 4


def test_wall_clock_budget_hours_zero_rejected(tmp_path):
    from kapi.config import load_config, ConfigError
    repo = _write_cfg(tmp_path, "[coder]\nwall_clock_budget_hours = 0\n")
    with pytest.raises(ConfigError, match="wall_clock_budget_hours"):
        load_config(repo)


def test_wall_clock_budget_hours_negative_rejected(tmp_path):
    from kapi.config import load_config, ConfigError
    repo = _write_cfg(tmp_path, "[coder]\nwall_clock_budget_hours = -1\n")
    with pytest.raises(ConfigError, match="wall_clock_budget_hours"):
        load_config(repo)


def test_wall_clock_budget_hours_string_rejected(tmp_path):
    from kapi.config import load_config, ConfigError
    repo = _write_cfg(tmp_path, '[coder]\nwall_clock_budget_hours = "eight"\n')
    with pytest.raises(ConfigError, match="wall_clock_budget_hours"):
        load_config(repo)


def test_wall_clock_budget_hours_bool_rejected(tmp_path):
    # bool 是 int 子类，必须显式拒绝（true 会被误当 1）
    from kapi.config import load_config, ConfigError
    repo = _write_cfg(tmp_path, "[coder]\nwall_clock_budget_hours = true\n")
    with pytest.raises(ConfigError, match="wall_clock_budget_hours"):
        load_config(repo)


# ------------------------------------------------------------
# round-1 fix（F11）：NaN/Infinity 与换算后 <1ms 的极小正数
# ------------------------------------------------------------


def test_wall_clock_budget_hours_nan_rejected(tmp_path):
    # 原有"正数"校验（`<= 0`）不能拒绝 NaN（`nan <= 0` 恒为 False），TOML 浮点
    # 可直接表达 nan 字面量；必须显式 math.isfinite 校验。
    from kapi.config import load_config, ConfigError
    repo = _write_cfg(tmp_path, "[coder]\nwall_clock_budget_hours = nan\n")
    with pytest.raises(ConfigError, match="wall_clock_budget_hours"):
        load_config(repo)


def test_wall_clock_budget_hours_infinity_rejected(tmp_path):
    from kapi.config import load_config, ConfigError
    repo = _write_cfg(tmp_path, "[coder]\nwall_clock_budget_hours = inf\n")
    with pytest.raises(ConfigError, match="wall_clock_budget_hours"):
        load_config(repo)


def test_wall_clock_budget_hours_negative_infinity_rejected(tmp_path):
    from kapi.config import load_config, ConfigError
    repo = _write_cfg(tmp_path, "[coder]\nwall_clock_budget_hours = -inf\n")
    with pytest.raises(ConfigError, match="wall_clock_budget_hours"):
        load_config(repo)


def test_wall_clock_budget_hours_sub_millisecond_rejected(tmp_path):
    # 换算为毫秒后 <1ms 的极小正预算：events.py::budget_check 的
    # `int(hours * 3600 * 1000)` 会把它截断为 0——此后任何累计值（哪怕 0）都
    # 立即判定超限，门禁在首个 phase 尚未产生任何时长前就恒定拒绝。必须在
    # 配置加载阶段快速失败，而非放任下游截断。
    from kapi.config import load_config, ConfigError
    repo = _write_cfg(tmp_path, "[coder]\nwall_clock_budget_hours = 0.0000001\n")
    with pytest.raises(ConfigError, match="wall_clock_budget_hours"):
        load_config(repo)


def test_wall_clock_budget_hours_exactly_one_millisecond_accepted(tmp_path):
    # 换算恰为 1ms（下限边界）：MUST 被接受，不得误伤合法的最小配置值。
    from kapi.config import load_config
    repo = _write_cfg(tmp_path, "[coder]\nwall_clock_budget_hours = 0.0000002777777778\n")
    cfg = load_config(repo)
    assert cfg.coder.wall_clock_budget_hours > 0


# ============================================================
# [verify].rerun_tests 配置项（wire-verify-tests task 1.2）
# ============================================================


def test_verify_rerun_tests_default_none(tmp_path):
    """缺省时 rerun_tests=None（由调用方按运行模式决定）。"""
    from kapi.config import load_config
    cfg = load_config(tmp_path)
    assert cfg.verify.rerun_tests is None


def test_verify_rerun_tests_true_parsed(tmp_path):
    """[verify].rerun_tests = true → True。"""
    from kapi.config import load_config
    repo = _write_cfg(tmp_path, '[verify]\nrerun_tests = true\n')
    cfg = load_config(repo)
    assert cfg.verify.rerun_tests is True


def test_verify_rerun_tests_false_parsed(tmp_path):
    """[verify].rerun_tests = false → False。"""
    from kapi.config import load_config
    repo = _write_cfg(tmp_path, '[verify]\nrerun_tests = false\n')
    cfg = load_config(repo)
    assert cfg.verify.rerun_tests is False


def test_verify_rerun_tests_non_bool_rejected(tmp_path):
    """[verify].rerun_tests 必须是 bool，否则 ConfigError。"""
    from kapi.config import load_config, ConfigError
    repo = _write_cfg(tmp_path, '[verify]\nrerun_tests = "yes"\n')
    with pytest.raises(ConfigError, match="bool"):
        load_config(repo)


# ============================================================
# [review].adversarial_round0（change review-r0-adversarial-pass task 1.2）
# ============================================================


def test_adversarial_round0_default_true(tmp_path):
    """缺省默认 True（开启新行为）。"""
    from kapi.config import load_config
    cfg = load_config(tmp_path)
    assert cfg.review.adversarial_round0 is True


def test_adversarial_round0_false_parsed(tmp_path):
    """[review].adversarial_round0 = false → False。"""
    from kapi.config import load_config
    repo = _write_cfg(tmp_path, '[review]\nadversarial_round0 = false\n')
    cfg = load_config(repo)
    assert cfg.review.adversarial_round0 is False


def test_adversarial_round0_non_bool_rejected(tmp_path):
    """非法类型（非 bool）→ ConfigError。"""
    from kapi.config import load_config, ConfigError
    repo = _write_cfg(tmp_path, '[review]\nadversarial_round0 = "yes"\n')
    with pytest.raises(ConfigError, match="adversarial_round0"):
        load_config(repo)


def test_worktree_provision_cmd_default_empty(tmp_path):
    """缺省 [worktree].provision_cmd 为空字符串。"""
    from kapi.config import load_config
    cfg = load_config(tmp_path)
    assert cfg.worktree.provision_cmd == ""


def test_worktree_provision_cmd_parsed(tmp_path):
    """[worktree].provision_cmd 字符串正常解析。"""
    from kapi.config import load_config
    repo = _write_cfg(tmp_path, '[worktree]\nprovision_cmd = "pnpm install --frozen-lockfile"\n')
    cfg = load_config(repo)
    assert cfg.worktree.provision_cmd == "pnpm install --frozen-lockfile"


def test_worktree_provision_cmd_non_str_rejected(tmp_path):
    """非法类型（非字符串）→ ConfigError。"""
    from kapi.config import load_config, ConfigError
    repo = _write_cfg(tmp_path, '[worktree]\nprovision_cmd = 3\n')
    with pytest.raises(ConfigError, match="provision_cmd"):
        load_config(repo)
