"""Slice 1 tests for Kapi v1.1: deterministic Anchor+Noise filtering and
multi-repo read-only `--extra-repo` spec cross-review with immutability guards.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from kapi import engines as _engines
from kapi import paths as _paths
from kapi import spec_pipeline as _sp


def _git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


def _init_repo(root: Path, files: dict[str, str]) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-b", "main")
    _git(root, "config", "user.name", "Test")
    _git(root, "config", "user.email", "test@local")
    for rel, content in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-m", "init")
    return root


def _make_change(repo: Path, change_id: str) -> Path:
    cdir = repo / "openspec" / "changes" / change_id
    (cdir / "specs" / "api").mkdir(parents=True, exist_ok=True)
    (cdir / "proposal.md").write_text("## Why\n\nx\n\n## What Changes\n\n- y\n\n## Non-Goals\n\n- z\n", encoding="utf-8")
    (cdir / "tasks.md").write_text("## 1. Core\n\n- [ ] 1.1 implement\n", encoding="utf-8")
    (cdir / "specs" / "api" / "spec.md").write_text(
        "## ADDED Requirements\n\n### Requirement: Summary\nThe system MUST keep fields intact.\n\n"
        "#### Scenario: OK\n- **WHEN** called\n- **THEN** ok\n",
        encoding="utf-8",
    )
    return cdir


def test_parse_spec_review_filters_unanchored_and_style_noise_but_preserves_unanchored_critical(tmp_path: Path):
    repo = _init_repo(tmp_path / "backend", {"handler.go": "package main\n"})
    cdir = _make_change(repo, "perm-v1")

    review = {
        "verdict": "changes-requested",
        "findings": [
            # 1. Unanchored high -> noise
            {
                "id": "F1", "severity": "high", "category": "ambiguity",
                "title": "vague wording", "file": "-", "line_range": "-",
                "detail": "could be clearer overall", "recommendation": "reword",
            },
            # 2. Hallucinated non-existent file high -> noise
            {
                "id": "F2", "severity": "high", "category": "untestable",
                "title": "nonexistent file", "file": "does/not/exist.go", "line_range": "10",
                "detail": "hallucinated anchor", "recommendation": "fix",
            },
            # 3. Explicitly style-noise even with valid file -> noise
            {
                "id": "F3", "severity": "high", "category": "ambiguity",
                "defect_type": "style-noise",
                "title": "prefer active voice", "file": "specs/api/spec.md", "line_range": "3",
                "detail": "minor phrasing preference", "recommendation": "rephrase",
            },
            # 4. Duplicate of F1 -> deduplicated
            {
                "id": "F4", "severity": "high", "category": "ambiguity",
                "title": "vague wording", "file": "-", "line_range": "-",
                "detail": "duplicate", "recommendation": "reword",
            },
        ],
    }
    m = _sp.parse_spec_review(review, repo_root=repo, change_dir=cdir, filter_noise=True)
    assert m["blocking"] == 0
    assert m["filtered_noise_count"] == 3
    assert m["verdict"] == "passed-with-advisory"
    assert m["escalation_findings"] == []

    # Now include an unanchored CRITICAL -> MUST NOT be silently discarded!
    review_crit = {
        "verdict": "changes-requested",
        "findings": [
            {
                "id": "C1", "severity": "critical", "category": "contradiction",
                "title": "potential auth bypass", "file": "-", "line_range": "-",
                "detail": "unanchored critical concern", "recommendation": "verify auth path",
            },
            {
                "id": "H1", "severity": "high", "category": "ambiguity",
                "title": "anchored real bug", "file": "specs/api/spec.md", "line_range": "3",
                "detail": "real issue at spec.md", "recommendation": "fix",
            },
        ],
    }
    m2 = _sp.parse_spec_review(review_crit, repo_root=repo, change_dir=cdir, filter_noise=True)
    assert m2["blocking"] == 2
    assert len(m2["escalation_findings"]) == 1
    assert m2["escalation_findings"][0]["id"] == "C1"
    assert m2["escalation_findings"][0]["_needs_anchor_clarification"] is True


def test_spec_review_extra_repo_cross_contract_and_immutability_guard(env_setup, tmp_path: Path, monkeypatch):
    from dataclasses import replace

    ws = tmp_path / "Referral"
    backend = _init_repo(ws / "promoting_cost_admin", {"summary.go": "package api\n"})
    frontend = _init_repo(ws / "pikpak_referral", {"src/useShowDataByRate.ts": "export const x = 1;\n"})
    _make_change(backend, "agent-perm")

    # Configure workspace.toml in non-Git parent directory for auto-discovery
    (ws / ".kapi").mkdir(parents=True)
    (ws / ".kapi" / "workspace.toml").write_text(
        '[repos.backend]\npath = "promoting_cost_admin"\n[repos.frontend]\npath = "pikpak_referral"\n',
        encoding="utf-8",
    )

    p = replace(env_setup, repo_root=backend, runtime_host="claude")
    (backend / ".kapi").mkdir(exist_ok=True)
    (backend / ".kapi" / "config.toml").write_text("[spec_review]\nengine = \"codex\"\n", encoding="utf-8")

    monkeypatch.setattr(_sp, "_find_openspec_bin", lambda override=None: "openspec")
    monkeypatch.setattr(_sp, "_portable_timeout_bin", lambda override=None: Path("/usr/bin/env"))
    monkeypatch.setattr(_sp, "_find_codex_bin", lambda override=None: "codex")

    seen_extra_dirs: list[tuple[Path, ...]] = []

    def fake_exec(**kwargs):
        seen_extra_dirs.append(kwargs.get("extra_dirs", ()))
        kwargs["review_out"].write_text(
            json.dumps({
                "verdict": "changes-requested",
                "findings": [
                    {
                        "id": "F1",
                        "severity": "high",
                        "category": "cross-repo-contract",
                        "title": "zeroing summary breaks frontend rate hook",
                        "file": "pikpak_referral/src/useShowDataByRate.ts",
                        "line_range": "1",
                        "detail": "backend zeroes 6 summary fields consumed by frontend",
                        "recommendation": "preserve fields",
                    },
                    {
                        "id": "F2",
                        "severity": "high",
                        "category": "ambiguity",
                        "title": "vague nit",
                        "file": "-",
                        "line_range": "-",
                        "detail": "general nitpick",
                        "recommendation": "polish",
                    },
                ],
            }),
            encoding="utf-8",
        )
        return 0

    monkeypatch.setattr(_sp, "_spec_engine_exec", fake_exec)
    ok_val = lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    res = _sp.spec_review_run(p, "agent-perm", 0, validate_runner=ok_val)
    assert res["ok"] is True
    assert res["blocking"] == 1
    assert res["filtered_noise_count"] == 1
    assert res["blocking_categories"] == ["cross-repo-contract"]
    assert seen_extra_dirs == [(frontend.resolve(),)]

    # If a misbehaving reviewer mutates the read-only extra_repo -> MUST fail closed!
    def mutating_exec(**kwargs):
        (frontend / "ILLEGAL_WRITE.txt").write_text("tampered\n", encoding="utf-8")
        kwargs["review_out"].write_text(json.dumps({"verdict": "approve", "findings": []}), encoding="utf-8")
        return 0

    monkeypatch.setattr(_sp, "_spec_engine_exec", mutating_exec)
    res_mut = _sp.spec_review_run(p, "agent-perm", 1, validate_runner=ok_val)
    assert res_mut["ok"] is False
    assert res_mut["error"] == "extra_repo_mutated"
    (frontend / "ILLEGAL_WRITE.txt").unlink()

    # Clean pass emits ready-to-run next_command!
    def clean_exec(**kwargs):
        kwargs["review_out"].write_text(json.dumps({"verdict": "approve", "findings": []}), encoding="utf-8")
        return 0

    monkeypatch.setattr(_sp, "_spec_engine_exec", clean_exec)
    res_clean = _sp.spec_review_run(p, "agent-perm", 2, validate_runner=ok_val)
    assert res_clean["ok"] is True and res_clean["blocking"] == 0
    assert "kapi workspace --dir" in res_clean["next_command"]
    assert "goal --change agent-perm --yes" in res_clean["next_command"]


def test_codex_engine_passes_add_dir_for_extra_dirs(tmp_path: Path, monkeypatch):
    recorded: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        recorded.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(_engines.subprocess, "run", fake_run)
    eng = _engines.CodexEngine("codex")
    extra = (tmp_path / "peer_a", tmp_path / "peer_b")
    rc = eng.run(
        _engines.ReviewRunInputs(
            repo_root=tmp_path / "main",
            schema_path=tmp_path / "schema.json",
            focus_text="check",
            review_out=tmp_path / "out.json",
            events_out=tmp_path / "ev.jsonl",
            timeout_sec=60,
            portable_timeout=Path("/usr/bin/env"),
            extra_dirs=extra,
        )
    )
    assert rc == 0
    cmd = recorded[0]
    assert "--sandbox" in cmd and "read-only" in cmd
    assert cmd.count("--add-dir") == 2
    assert str(extra[0]) in cmd and str(extra[1]) in cmd


def test_critical_style_noise_escalates_and_workspace_toml_interop(tmp_path: Path):
    """Critical labeled style-noise must escalate; [[repo]] workspace.toml and Codex strict schema work."""
    from kapi import schema as kapi_schema
    from kapi.v3 import workspace

    review = {
        "verdict": "changes-requested",
        "findings": [
            {
                "id": "F1",
                "severity": "critical",
                "category": "contradiction",
                "defect_type": "style-noise",
                "title": "Auth bypass under race condition",
                "file": "-",
                "line_range": "-",
                "detail": "Token check skipped on retry",
                "recommendation": "Verify auth on every path",
            }
        ],
    }
    parsed = _sp.parse_spec_review(review, repo_root=tmp_path, filter_noise=True)
    assert parsed["blocking"] == 1
    assert len(parsed["escalation_findings"]) == 1
    assert parsed["filtered_noise_count"] == 0

    strict = kapi_schema.to_codex_strict_schema(kapi_schema.SPEC_REVIEW_SCHEMA)
    item = strict["properties"]["findings"]["items"]
    assert set(item["required"]) == set(item["properties"].keys())

    ws = tmp_path / "ws"
    ws.mkdir()
    for name in ("backend", "frontend"):
        r = ws / name
        r.mkdir()
        subprocess.run(["git", "-C", str(r), "init", "-b", "main"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(r), "config", "user.email", "t@e.com"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(r), "config", "user.name", "T"], check=True, capture_output=True)
        (r / "f.txt").write_text("hi\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(r), "add", "-A"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(r), "commit", "-m", "init"], check=True, capture_output=True)
    workspace.init_workspace(ws, name="demo")
    peers = _sp._discover_workspace_extra_repos(ws / "backend")
    assert peers == [(ws / "frontend").resolve()]
