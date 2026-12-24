"""Check-Tampering Gate v2（src/kapi/check_tampering.py）全量单测。"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from kapi import check_tampering as _ct
from kapi import ratchet as _ratchet


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def _init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "Test")
    _ratchet.init_checks_scaffold(repo)
    (repo / ".kapi/checks/rules/no-shell.yml").write_text(
        "id: no-shell\nlanguage: Python\nseverity: error\nrule:\n  pattern: subprocess.run($$$, shell=True)\n",
        encoding="utf-8",
    )
    (repo / ".kapi/checks/manifest.toml").write_text(
        _ratchet.dump_manifest_toml({
            "version": 1,
            "checks": [{
                "id": "no-shell",
                "layer": "L2",
                "engine": "ast-grep",
                "status": "active",
                "files": [".kapi/checks/rules/no-shell.yml"],
                "command": ["sg", "scan"],
                "budget_ms": 200,
            }],
        }),
        encoding="utf-8",
    )
    (repo / ".kapi/verify.toml").write_text(
        'version = 1\n\n[[check]]\nname = "ratchet-no-shell"\nargv = ["sg", "scan"]\nrequired = true\nprotect_paths = [".kapi/checks/manifest.toml", ".kapi/checks/rules/no-shell.yml"]\n',
        encoding="utf-8",
    )
    (repo / "src/app.py").parent.mkdir(parents=True, exist_ok=True)
    (repo / "src/app.py").write_text("x = 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "base")
    return repo


def test_detects_inline_ignore_directive_added_in_business_code(tmp_path):
    repo = _init_repo(tmp_path)
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "src/app.py").write_text(
        "import subprocess\nsubprocess.run('ls', shell=True)  # ast-grep-ignore: no-shell\n",
        encoding="utf-8",
    )
    _git(repo, "add", "src/app.py")
    _git(repo, "commit", "-q", "-m", "sneak ignore")
    head = _git(repo, "rev-parse", "HEAD")
    findings = _ct.detect_weakening(repo, base, head)
    assert any(f["signal"] == _ct.SIGNAL_IGNORE_EXPANDED and f["path"] == "src/app.py" for f in findings)


def test_detects_severity_downgrade_and_rule_deletion(tmp_path):
    repo = _init_repo(tmp_path)
    base = _git(repo, "rev-parse", "HEAD")
    (repo / ".kapi/checks/rules/no-shell.yml").write_text(
        "id: no-shell\nlanguage: Python\nseverity: warning\nrule:\n  pattern: subprocess.run($$$, shell=True)\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".kapi/checks/rules/no-shell.yml")
    _git(repo, "commit", "-q", "-m", "downgrade severity")
    head = _git(repo, "rev-parse", "HEAD")
    findings = _ct.detect_weakening(repo, base, head)
    assert any(f["signal"] == _ct.SIGNAL_SEVERITY_DOWNGRADED for f in findings)


def test_detects_manifest_tampering_and_verify_weakening(tmp_path):
    repo = _init_repo(tmp_path)
    base = _git(repo, "rev-parse", "HEAD")
    (repo / ".kapi/checks/manifest.toml").write_text(
        _ratchet.dump_manifest_toml({"version": 1, "checks": []}),
        encoding="utf-8",
    )
    (repo / ".kapi/verify.toml").write_text(
        'version = 1\n\n[[check]]\nname = "ratchet-no-shell"\nargv = ["sg", "scan"]\nrequired = false\nprotect_paths = []\n',
        encoding="utf-8",
    )
    _git(repo, "add", ".kapi/checks/manifest.toml", ".kapi/verify.toml")
    _git(repo, "commit", "-q", "-m", "tamper")
    head = _git(repo, "rev-parse", "HEAD")
    findings = _ct.detect_weakening(repo, base, head)
    signals = {f["signal"] for f in findings}
    assert _ct.SIGNAL_MANIFEST_TAMPERED in signals
    assert _ct.SIGNAL_VERIFY_WEAKENED in signals


def test_monotonic_promote_append_is_allowed_without_self_lock(tmp_path):
    """单调追加新 check 到 manifest.toml 和 verify.toml 绝不能被误判自锁。"""
    repo = _init_repo(tmp_path)
    base = _git(repo, "rev-parse", "HEAD")
    (repo / ".kapi/checks/rules/no-eval.yml").write_text(
        "id: no-eval\nlanguage: Python\nseverity: error\nrule:\n  pattern: eval($$$)\n",
        encoding="utf-8",
    )
    (repo / ".kapi/checks/manifest.toml").write_text(
        _ratchet.dump_manifest_toml({
            "version": 1,
            "checks": [
                {
                    "id": "no-shell",
                    "layer": "L2",
                    "engine": "ast-grep",
                    "status": "active",
                    "files": [".kapi/checks/rules/no-shell.yml"],
                    "command": ["sg", "scan"],
                    "budget_ms": 200,
                },
                {
                    "id": "no-eval",
                    "layer": "L2",
                    "engine": "ast-grep",
                    "status": "active",
                    "files": [".kapi/checks/rules/no-eval.yml"],
                    "command": ["sg", "scan"],
                    "budget_ms": 200,
                },
            ],
        }),
        encoding="utf-8",
    )
    (repo / ".kapi/verify.toml").write_text(
        'version = 1\n\n[[check]]\nname = "ratchet-no-shell"\nargv = ["sg", "scan"]\nrequired = true\nprotect_paths = [".kapi/checks/manifest.toml", ".kapi/checks/rules/no-shell.yml"]\n\n[[check]]\nname = "ratchet-no-eval"\nargv = ["sg", "scan"]\nrequired = true\nprotect_paths = [".kapi/checks/manifest.toml", ".kapi/checks/rules/no-eval.yml"]\n',
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "monotonic promote")
    head = _git(repo, "rev-parse", "HEAD")
    assert _ct.detect_weakening(repo, base, head) == []


def test_retire_ack_covers_declared_weakening(tmp_path):
    ack_file = tmp_path / "ack.json"
    ack_file.write_text(
        json.dumps([{
            "signal": _ct.SIGNAL_MANIFEST_TAMPERED,
            "path": _ratchet.MANIFEST_REL,
            "reason": "superseded by strict mypy rule",
        }]),
        encoding="utf-8",
    )
    acks = _ct.load_retire_ack(ack_file)
    findings = [{"signal": _ct.SIGNAL_MANIFEST_TAMPERED, "path": _ratchet.MANIFEST_REL, "detail": "x"}]
    assert _ct.uncovered_weakening(findings, acks) == []
