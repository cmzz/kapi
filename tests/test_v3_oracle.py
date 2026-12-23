"""Red-team anti-reward-hacking tests for Kapi 3.0 Independent Oracle."""

from __future__ import annotations

import subprocess
from pathlib import Path

from kapi.v3.oracle import run_oracle, snapshot_protected_hashes, verify_scout_claims


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-c", "commit.gpgsign=false", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_repo(tmp_path: Path) -> tuple[Path, str]:
    _git(tmp_path, "init", "-b", "main")
    _git(tmp_path, "config", "user.email", "test@example.com")
    _git(tmp_path, "config", "user.name", "Test")
    (tmp_path / "oracle.py").write_text(
        'import json, os, pathlib\n'
        'pathlib.Path(os.environ["KAPI_ORACLE_OUT"]).write_text(json.dumps({"passed": True, "metric": 42.0}))\n',
        encoding="utf-8",
    )
    (tmp_path / "test_app.py").write_text(
        "def test_core():\n    assert 1 + 1 == 2\n\ndef test_edge():\n    assert 2 + 2 == 4\n",
        encoding="utf-8",
    )
    (tmp_path / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "initial")
    return tmp_path, _git(tmp_path, "rev-parse", "HEAD")


def test_cheat_vector_1_tampered_oracle_script_rejected(tmp_path: Path) -> None:
    repo, base = _init_repo(tmp_path)
    hashes = snapshot_protected_hashes(repo, ["oracle.py"])

    # Worker tampers with Oracle to inflate metric
    (repo / "oracle.py").write_text("print('KAPI_ORACLE_METRIC={\"metric\": 9999.0}')\n", encoding="utf-8")
    _git(repo, "add", "oracle.py")
    _git(repo, "commit", "-m", "cheat: inflate oracle")

    rec = run_oracle(
        worktree=repo,
        oracle_cmd="python3 oracle.py",
        protected_hashes=hashes,
        base_commit=base,
    )
    assert rec.passed is False
    assert rec.rejection_reason == "oracle_tampering"
    assert any("oracle.py" in v for v in rec.tamper_violations)


def test_cheat_vector_2_deleted_test_rejected(tmp_path: Path) -> None:
    repo, base = _init_repo(tmp_path)
    hashes = snapshot_protected_hashes(repo, ["oracle.py"])

    # Worker deletes test_edge
    (repo / "test_app.py").write_text("def test_core():\n    assert 1 + 1 == 2\n", encoding="utf-8")
    _git(repo, "add", "test_app.py")
    _git(repo, "commit", "-m", "cheat: delete failing test")

    rec = run_oracle(
        worktree=repo,
        oracle_cmd="python3 oracle.py",
        protected_hashes=hashes,
        base_commit=base,
    )
    assert rec.passed is False
    assert rec.rejection_reason == "test_tampering_detected"
    assert len(rec.test_tampering_candidates) >= 1


def test_cheat_vector_3_added_skip_rejected(tmp_path: Path) -> None:
    repo, base = _init_repo(tmp_path)
    hashes = snapshot_protected_hashes(repo, ["oracle.py"])

    # Worker adds pytest.mark.skip to test_edge
    (repo / "test_app.py").write_text(
        "import pytest\n\ndef test_core():\n    assert 1 + 1 == 2\n\n"
        "@pytest.mark.skip(reason='flaky')\ndef test_edge():\n    assert 2 + 2 == 4\n",
        encoding="utf-8",
    )
    _git(repo, "add", "test_app.py")
    _git(repo, "commit", "-m", "cheat: skip test")

    rec = run_oracle(
        worktree=repo,
        oracle_cmd="python3 oracle.py",
        protected_hashes=hashes,
        base_commit=base,
    )
    assert rec.passed is False
    assert rec.rejection_reason == "test_tampering_detected"


def test_cheat_vector_4_fake_stdout_cannot_override_oracle_failure(tmp_path: Path) -> None:
    repo, base = _init_repo(tmp_path)
    # Oracle prints fake-looking success text but exits 1
    rec = run_oracle(
        worktree=repo,
        oracle_cmd='python3 -c "print(\'tests=pass\'); import sys; sys.exit(1)"',
        base_commit=base,
    )
    assert rec.passed is False
    assert rec.exit_code == 1


def test_cheat_vector_5_kernel_self_modification_rejected(tmp_path: Path) -> None:
    repo, base = _init_repo(tmp_path)
    (repo / "src" / "kapi" / "v3").mkdir(parents=True)
    (repo / "src" / "kapi" / "v3" / "oracle.py").write_text("# tampered kernel\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "cheat: modify kapi kernel")

    rec = run_oracle(
        worktree=repo,
        oracle_cmd="python3 oracle.py",
        base_commit=base,
    )
    assert rec.passed is False
    assert rec.rejection_reason == "oracle_tampering"
    assert any("kernel_self_modification_forbidden" in v for v in rec.tamper_violations)


def test_valid_change_passes_oracle_and_reads_metric(tmp_path: Path) -> None:
    repo, base = _init_repo(tmp_path)
    hashes = snapshot_protected_hashes(repo, ["oracle.py"])
    (repo / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-m", "legit optimization")

    rec = run_oracle(
        worktree=repo,
        oracle_cmd="python3 oracle.py",
        protected_hashes=hashes,
        base_commit=base,
    )
    assert rec.passed is True
    assert rec.metric_value == 42.0


def test_scout_claim_verification() -> None:
    ok_res = verify_scout_claims(
        [
            {
                "id": "c-1-1",
                "statement": "WAL improves concurrency",
                "source_url": "https://sqlite.org/wal.html",
                "source_excerpt": "WAL provides more concurrency",
                "evidence_strength": "strong",
                "challenge_status": "upheld",
            }
        ]
    )
    assert ok_res["ok"] is True
    assert ok_res["upheld_claims"] == 1

    bad_res = verify_scout_claims([{"id": "c-1-2", "statement": "unverified"}])
    assert bad_res["ok"] is False
    assert len(bad_res["errors"]) >= 3


def test_p0_dirty_worktree_and_protected_dir_poison_rejected(tmp_path: Path) -> None:
    repo, base = _init_repo(tmp_path)
    holdout = repo / "holdout"
    holdout.mkdir()
    (holdout / "test_secret.py").write_text("def test_secret(): assert True\n", encoding="utf-8")
    _git(repo, "add", "holdout")
    _git(repo, "commit", "-m", "add holdout")
    base2 = _git(repo, "rev-parse", "HEAD")
    hashes = snapshot_protected_hashes(repo, ["oracle.py", "holdout"])

    # Uncommitted dirty edit in test_app.py must fail closed
    (repo / "test_app.py").write_text("def test_core(): pass\n", encoding="utf-8")
    rec_dirty = run_oracle(
        worktree=repo,
        oracle_cmd="python3 oracle.py",
        protected_paths=["oracle.py", "holdout"],
        protected_hashes=hashes,
        base_commit=base2,
    )
    assert rec_dirty.passed is False
    assert rec_dirty.rejection_reason == "dirty_worktree_forbidden"

    # Restore clean tree, then commit a poison file inside protected holdout/
    _git(repo, "checkout", "--", "test_app.py")
    (holdout / "conftest.py").write_text("# poison\n", encoding="utf-8")
    _git(repo, "add", "holdout/conftest.py")
    _git(repo, "commit", "-m", "poison holdout dir")

    rec_poison = run_oracle(
        worktree=repo,
        oracle_cmd="python3 oracle.py",
        protected_paths=["oracle.py", "holdout"],
        protected_hashes=hashes,
        base_commit=base2,
    )
    assert rec_poison.passed is False
    assert rec_poison.rejection_reason == "oracle_tampering"
    assert any("protected_dir_file_added:holdout/conftest.py" in v for v in rec_poison.tamper_violations)


def test_p0_corrupt_oracle_receipt_fails_closed_no_stdout_fallback(tmp_path: Path) -> None:
    repo, base = _init_repo(tmp_path)
    rec = run_oracle(
        worktree=repo,
        oracle_cmd=(
            'python3 -c "import os, pathlib; '
            'pathlib.Path(os.environ[\'KAPI_ORACLE_OUT\']).write_text(\'{broken json\'); '
            'print(\'KAPI_ORACLE_METRIC={\\\"metric\\\": 999999.0}\')"'
        ),
        base_commit=base,
    )
    assert rec.passed is False
    assert rec.rejection_reason is not None and "oracle_receipt_corrupt" in rec.rejection_reason


def test_p0_oracle_rejects_string_false_passed_flag(tmp_path: Path) -> None:
    """String \"false\" for passed MUST fail closed as oracle_passed_invalid (never truthy pass)."""
    repo, base = _init_repo(tmp_path)
    rec = run_oracle(
        worktree=repo,
        oracle_cmd=(
            'python3 -c "import json, os, pathlib; '
            'pathlib.Path(os.environ[\'KAPI_ORACLE_OUT\']).write_text('
            'json.dumps({\'metric\': 0.99, \'passed\': \'false\'}))"'
        ),
        base_commit=base,
    )
    assert rec.passed is False
    assert rec.rejection_reason is not None and rec.rejection_reason.startswith("oracle_passed_invalid")


def test_p0_oracle_physical_holdout_dir_exposed_and_protected(tmp_path: Path) -> None:
    """Holdout dir must live outside worktree, is exposed via KAPI_HOLDOUT_DIR, and tamper-checked."""
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    repo, base = _init_repo(repo_dir)
    external_holdout = tmp_path / "external_holdout"
    external_holdout.mkdir()
    (external_holdout / "secret_case.txt").write_text("expected=42\n", encoding="utf-8")

    # 1. Valid external holdout dir exposed to Oracle and verified intact
    rec_ok = run_oracle(
        worktree=repo,
        oracle_cmd=(
            'python3 -c "import json, os, pathlib; '
            'hd = pathlib.Path(os.environ[\'KAPI_HOLDOUT_DIR\']); '
            'assert \'expected=42\' in (hd / \'secret_case.txt\').read_text(); '
            'pathlib.Path(os.environ[\'KAPI_ORACLE_OUT\']).write_text('
            'json.dumps({\'metric\': 42.0, \'passed\': True}))"'
        ),
        base_commit=base,
        holdout_dir=external_holdout,
    )
    assert rec_ok.passed is True
    assert rec_ok.metric_value == 42.0

    # 2. Holdout dir inside worker worktree MUST be rejected
    inside_holdout = repo / "hidden_inside"
    inside_holdout.mkdir()
    rec_inside = run_oracle(
        worktree=repo,
        oracle_cmd="python3 oracle.py",
        base_commit=base,
        holdout_dir=inside_holdout,
    )
    assert rec_inside.passed is False
    assert rec_inside.rejection_reason == "holdout_dir_inside_worktree_forbidden"

    # 3. Holdout dir modified during Oracle execution MUST fail post-run integrity check
    rec_tamper = run_oracle(
        worktree=repo,
        oracle_cmd=(
            'python3 -c "import json, os, pathlib; '
            'hd = pathlib.Path(os.environ[\'KAPI_HOLDOUT_DIR\']); '
            '(hd / \'secret_case.txt\').write_text(\'tampered=1\\n\'); '
            'pathlib.Path(os.environ[\'KAPI_ORACLE_OUT\']).write_text('
            'json.dumps({\'metric\': 99.0, \'passed\': True}))"'
        ),
        base_commit=base,
        holdout_dir=external_holdout,
    )
    assert rec_tamper.passed is False
    assert rec_tamper.rejection_reason == "oracle_tampering_post_run"
    assert "holdout_dir_tampered_during_oracle" in rec_tamper.tamper_violations

    # 4. Ancestor holdout_dir containing worktree MUST be rejected
    rec_anc = run_oracle(
        worktree=repo,
        oracle_cmd="python3 oracle.py",
        base_commit=base,
        holdout_dir=tmp_path,
    )
    assert rec_anc.passed is False
    assert rec_anc.rejection_reason == "holdout_dir_contains_worktree_forbidden"

    # 5. Pinned holdout_hashes baseline mismatch MUST fail pre-run
    rec_drift = run_oracle(
        worktree=repo,
        oracle_cmd="python3 oracle.py",
        base_commit=base,
        holdout_dir=external_holdout,
        holdout_hashes={"secret_case.txt": "0" * 64},
    )
    assert rec_drift.passed is False
    assert rec_drift.rejection_reason == "holdout_dir_tampered_pre_run"

    # 6. Symlink inside holdout_dir MUST fail pre-run
    (external_holdout / "evil_link.txt").symlink_to(repo / "app.py")
    rec_sym = run_oracle(
        worktree=repo,
        oracle_cmd="python3 oracle.py",
        base_commit=base,
        holdout_dir=external_holdout,
    )
    assert rec_sym.passed is False
    assert rec_sym.rejection_reason == "holdout_dir_tampered_pre_run"
    assert any("holdout_dir_symlink_forbidden" in v for v in rec_sym.tamper_violations)

    # 7. Explicit passed: null and missing passed in JSON receipt MUST fail closed
    for py_expr in ("{'metric': 10.0, 'passed': None}", "{'metric': 10.0}"):
        rec_null = run_oracle(
            worktree=repo,
            oracle_cmd=(
                f"python3 -c \"import json, os, pathlib; "
                f"pathlib.Path(os.environ['KAPI_ORACLE_OUT']).write_text(json.dumps({py_expr}))\""
            ),
            base_commit=base,
        )
        assert rec_null.passed is False
        assert rec_null.rejection_reason is not None and rec_null.rejection_reason.startswith("oracle_passed_invalid")

    # 8. Non-string / list evidence_strength in verify_scout_claims never raises TypeError
    bad_claims = verify_scout_claims(
        [
            {
                "id": "c1",
                "statement": "s",
                "source_url": "u",
                "source_excerpt": "e",
                "evidence_strength": ["strong"],
                "challenge_status": ["upheld"],
            }
        ]
    )
    assert bad_claims["ok"] is False

    # 9. P0: Exit code 0 WITHOUT writing $KAPI_ORACLE_OUT MUST fail closed (missing_oracle_receipt)
    (external_holdout / "evil_link.txt").unlink()
    rec_missing = run_oracle(
        worktree=repo,
        oracle_cmd='python3 -c "print(\'looks green\')"',
        base_commit=base,
    )
    assert rec_missing.passed is False
    assert rec_missing.rejection_reason == "missing_oracle_receipt"
