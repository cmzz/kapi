"""Offline smoke checks for the reproducible 3.2 study entry points."""

import json
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]


def run_study(tmp_path, name, *args):
    result = tmp_path / "observations.json"
    subprocess.run([sys.executable, str(ROOT / f"scripts/replay_v32_{name}.py"), *args, "--output", result],
                   cwd=tmp_path, check=True, timeout=180)
    return json.loads(result.read_text())


def test_history_rejects_the_original_then_passes_the_frozen_patch(tmp_path):
    for ref in ("ada37ab", "ada37ab^"):
        if subprocess.run(["git", "-C", ROOT, "cat-file", "-e", ref], capture_output=True).returncode:
            pytest.skip("full historical Git objects required for replay")
    study = run_study(tmp_path, "history", "--calibrate", "--case", "implement-phase-duration")
    case, = study["cases"]
    assert case["negative"] == "assertion_or_missing_api"
    assert list(case["arms"]) == ["direct"]
    assert case["arms"]["direct"]["tree_matches"]
    assert case["arms"]["direct"]["passed"] == 1
    assert study["model_calls"] == 0


def test_clock_crosses_three_midnights_without_duplicate_work(tmp_path):
    study = run_study(tmp_path, "clock")
    assert study["simulated_hours"] == 72 and study["recovery_cycles"] in (1, 2)
    assert study["model_calls"] == 0 and study["primary_branch_unchanged"]
    assert study["slow"]["expired_results_rejected"] == 2
    first, *middle, last = study["ticks"]
    assert first["wait"] == "daily"
    assert any(t["phase"] == "paused" for t in middle)
    assert last["phase"] == "verified"
    assert last["calls"] == ["baseline", "writer", "stage", "review", "review", "final", "review"]
