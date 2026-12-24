"""Project Check Ratchet（src/kapi/ratchet.py）全量单测。"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from kapi import ratchet as _ratchet


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def _init_git_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    return repo


def _commit_file(repo: Path, rel: str, content: str, msg: str) -> str:
    target = repo / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    _git(repo, "add", rel)
    _git(repo, "commit", "-q", "-m", msg)
    return _git(repo, "rev-parse", "HEAD")


def test_init_checks_scaffold_creates_files(tmp_path):
    repo = _init_git_repo(tmp_path)
    out = _ratchet.init_checks_scaffold(repo)
    assert out["ok"] is True
    assert (repo / _ratchet.MANIFEST_REL).is_file()
    assert (repo / _ratchet.SGCONFIG_REL).is_file()
    assert (repo / "tests" / "invariants").is_dir()


def test_prove_rejects_always_green_fake_check(tmp_path):
    repo = _init_git_repo(tmp_path)
    base = _commit_file(repo, "app.py", "def add(a, b):\n    return a - b\n", "buggy base")
    head = _commit_file(
        repo,
        "tests/test_fake.py",
        "def test_always_green():\n    assert True\n",
        "fake green check",
    )
    res = _ratchet.prove_check(
        repo,
        base_ref=base,
        head_ref=head,
        check_id="fake-green",
        check_files=["tests/test_fake.py"],
        command=[sys.executable, "-m", "pytest", "-q", "tests/test_fake.py"],
        engine="regression-test",
        layer="L4",
        repeat=2,
    )
    assert res["passed"] is False
    assert res["reason"] == "check-did-not-fail-on-base"


def test_prove_rejects_runtime_error_false_red(tmp_path):
    """P0 回归：pytest 退出码 1 但失败原因是 RuntimeError（非 AssertionError）必须拒绝。"""
    repo = _init_git_repo(tmp_path)
    base = _commit_file(repo, "app.py", "def ok():\n    return 1\n", "base")
    _commit_file(repo, "app.py", "def ok():\n    return 2\n", "fix")
    head = _commit_file(
        repo,
        "tests/test_runtime_err.py",
        "import app\ndef test_boom():\n    if app.ok() == 1:\n        raise RuntimeError('not an assertion')\n    assert app.ok() == 2\n",
        "bad check",
    )
    res = _ratchet.prove_check(
        repo,
        base_ref=base,
        head_ref=head,
        check_id="runtime-err-check",
        check_files=["tests/test_runtime_err.py"],
        command=[sys.executable, "-m", "pytest", "-q", "tests/test_runtime_err.py"],
        engine="regression-test",
        layer="L4",
        repeat=2,
    )
    assert res["passed"] is False
    assert res["reason"] == "red_invalid_non_assertion_error"


def test_prove_rejects_business_file_in_check_files(tmp_path):
    repo = _init_git_repo(tmp_path)
    base = _commit_file(repo, "app.py", "x = 1\n", "base")
    with pytest.raises(_ratchet.RatchetError, match="invalid_check_file_scope"):
        _ratchet.prove_check(
            repo,
            base_ref=base,
            head_ref=base,
            check_id="bad-scope",
            check_files=["app.py"],
            command=[sys.executable, "-m", "pytest", "-q"],
            engine="regression-test",
        )


def test_prove_promote_run_retire_full_lifecycle(tmp_path):
    repo = _init_git_repo(tmp_path)
    _ratchet.init_checks_scaffold(repo)
    base = _commit_file(repo, "app.py", "def add(a, b):\n    return a - b\n", "buggy base")
    _commit_file(repo, "app.py", "def add(a, b):\n    return a + b\n", "fix bug")
    head = _commit_file(
        repo,
        "tests/invariants/test_add_invariant.py",
        "import app\ndef test_add_positive():\n    assert app.add(2, 3) == 5\n",
        "add invariant",
    )
    receipt_path = tmp_path / "prove-receipt.json"
    prove = _ratchet.prove_check(
        repo,
        base_ref=base,
        head_ref=head,
        check_id="add-invariant",
        check_files=["tests/invariants/test_add_invariant.py"],
        command=[sys.executable, "-m", "pytest", "-q", "tests/invariants/test_add_invariant.py"],
        engine="invariant-test",
        layer="L3",
        repeat=3,
        budget_ms=10000,
        receipt_out=receipt_path,
    )
    assert prove["passed"] is True
    assert prove["red_verified"] is True
    assert prove["green_runs"] == 3
    assert receipt_path.is_file()

    # 异源 review approve
    review_path = tmp_path / "review.json"
    review_path.write_text(json.dumps({"verdict": "approve", "findings": []}), encoding="utf-8")

    promoted = _ratchet.promote_check(
        repo,
        receipt_path=receipt_path,
        review_path=review_path,
        origin_change="fix-add",
        origin_finding="F1",
    )
    assert promoted["promoted"] is True
    assert "tests/invariants/test_add_invariant.py" in promoted["protected_paths"]
    assert not (repo / _ratchet.JOURNAL_REL).exists()

    # 运行 0-token active checks
    run_out = _ratchet.run_checks(repo)
    assert run_out["passed"] is True
    assert run_out["total"] == 1

    # 篡改文件后重复 promote 应报 digest mismatch
    (repo / "tests/invariants/test_add_invariant.py").write_text("assert True\n", encoding="utf-8")
    with pytest.raises(_ratchet.RatchetError, match="prove_receipt_digest_mismatch"):
        _ratchet.promote_check(repo, receipt_path=receipt_path, review_path=review_path)

    # 显式退役保留历史
    retired = _ratchet.retire_check(repo, check_id="add-invariant", reason="superseded by type check")
    assert retired["status"] == "retired"
    audit = _ratchet.audit_checks(repo)
    assert audit["active_count"] == 0
    assert audit["retired_count"] == 1


def test_promote_wal_journal_recovers_after_crash(tmp_path):
    """P1 回归：模拟进程在双文件替换中途崩溃，残留 journal 必须自动回滚恢复。"""
    repo = _init_git_repo(tmp_path)
    _ratchet.init_checks_scaffold(repo)
    orig_manifest = (repo / _ratchet.MANIFEST_REL).read_text(encoding="utf-8")
    # 模拟半写损坏状态 + 残留 journal
    (repo / _ratchet.MANIFEST_REL).write_text("corrupted = [[[", encoding="utf-8")
    (repo / _ratchet.VERIFY_TOML_REL).write_text("broken", encoding="utf-8")
    (repo / _ratchet.JOURNAL_REL).write_text(
        json.dumps({
            "check_id": "crash-test",
            "manifest_prev": {"existed": True, "content": orig_manifest},
            "verify_prev": {"existed": False, "content": ""},
        }),
        encoding="utf-8",
    )
    audit = _ratchet.audit_checks(repo)
    assert audit["journal_recovered"] is True
    assert (repo / _ratchet.MANIFEST_REL).read_text(encoding="utf-8") == orig_manifest
    assert not (repo / _ratchet.VERIFY_TOML_REL).exists()
    assert not (repo / _ratchet.JOURNAL_REL).exists()


def test_prove_missing_binary_fails_closed(tmp_path):
    repo = _init_git_repo(tmp_path)
    base = _commit_file(repo, "a.py", "x = 1\n", "base")
    res = _ratchet.prove_check(
        repo,
        base_ref=base,
        head_ref=base,
        check_id="missing-sg",
        check_files=[".kapi/checks/rules/r.yml"],
        command=["nonexistent-sg-binary-xyz", "scan"],
        engine="ast-grep",
        layer="L2",
    )
    assert res["passed"] is False
    assert res["infra_blocked"] is True
