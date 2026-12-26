"""共享 fixtures。"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from kapi import paths as _paths


@pytest.fixture
def fake_repo(tmp_path: Path) -> Path:
    """创建一个临时 git 仓库。"""
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@local"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    (repo / "README.md").write_text("# fake\n")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)
    return repo


@pytest.fixture
def fake_home(tmp_path: Path) -> Path:
    """提供独立的 fake HOME 目录，避免污染真实 ~/task_log。"""
    home = tmp_path / "home"
    home.mkdir()
    return home


@pytest.fixture
def computed_paths(fake_repo: Path, fake_home: Path) -> _paths.Paths:
    """基于 fake_repo + fake_home 计算的 Paths（固定 run_ts 便于断言）。"""
    p = _paths.compute_paths(fake_repo, run_ts="2026-05-22-1545", home=fake_home)
    _paths.ensure_dirs(p)
    return p


@pytest.fixture
def env_setup(computed_paths: _paths.Paths, monkeypatch) -> _paths.Paths:
    """把 KAPI_* 环境变量注入，模拟 init --shell-exports 后的状态。

    Also patches ``paths.read_active`` to return ``None`` so that
    ``load_paths()`` skips cwd-based active.json discovery (step 3) and falls
    through to the KAPI_* env-var fallback (step 4).  Without this patch, a
    real ``active.json`` in the worktree's task-log dir can cause ``load_paths``
    to resolve the production run instead of the test-local fake paths.
    """
    for k, v in computed_paths.to_env().items():
        monkeypatch.setenv(k, v)
    # session 字段默认空
    monkeypatch.setenv("KAPI_SESSION_ID", "")
    monkeypatch.setenv("KAPI_TRANSCRIPT_PATH", "")
    monkeypatch.setenv("KAPI_SESSION_SOURCE", "test")
    monkeypatch.setenv("KAPI_MODE", "interactive")
    monkeypatch.setenv("KAPI_FRESH", "false")
    # Block cwd-based run discovery so env-var fallback is used instead.
    monkeypatch.setattr(_paths, "read_active", lambda *_a, **_kw: None)
    return computed_paths


@pytest.fixture
def make_args():
    """工厂 fixture：构造 argparse.Namespace，便于直接调用 handler。"""
    import argparse

    def _factory(**kwargs):
        ns = argparse.Namespace(state_json=None, run_ts=None, task_log_dir=None)
        for k, v in kwargs.items():
            setattr(ns, k, v)
        return ns

    return _factory


@pytest.fixture(autouse=True)
def isolate_telemetry(tmp_path: Path, tmp_path_factory: pytest.TempPathFactory, monkeypatch) -> Path:
    """Isolate HOME, XDG dirs, OPENSPEC_TELEMETRY, and KAPI_TELEMETRY_ROOT per test.

    Uses a sibling temp dir (never inside the test's own ``tmp_path``) so tests
    that assert ``tmp_path`` stays empty remain unaffected, and unsets ``KAPI_HOME``
    so tests overriding ``HOME`` via monkeypatch work seamlessly while real
    ``~/.kapi`` and ``~/task_log`` are never touched.
    """
    isolated_home = tmp_path_factory.mktemp("kapi_isolated_home")
    pt_target = isolated_home / ".local" / "bin" / "portable-timeout"
    pt_src = Path(__file__).resolve().parents[1] / "src" / "kapi" / "v3" / "static" / "portable-timeout.sh"
    if pt_src.is_file():
        pt_target.parent.mkdir(parents=True, exist_ok=True)
        pt_target.write_bytes(pt_src.read_bytes())
        pt_target.chmod(0o755)
    tel_root = tmp_path / "_telemetry"
    monkeypatch.setenv("HOME", str(isolated_home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(isolated_home / ".config"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(isolated_home / ".cache"))
    monkeypatch.setenv("XDG_DATA_HOME", str(isolated_home / ".local" / "share"))
    monkeypatch.setenv("OPENSPEC_TELEMETRY", "0")
    monkeypatch.setenv("KAPI_TELEMETRY_ROOT", str(tel_root))
    for inherited in ("KAPI_HOME", "KAPI_DB_PATH", "KAPI_WORKSPACE_DB_PATH", "KAPI_HUB_REGISTRY"):
        monkeypatch.delenv(inherited, raising=False)
    return tel_root
