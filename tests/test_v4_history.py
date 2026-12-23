"""Replay real product trees against a single frozen historical test set."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def test_amendment_forecast_compared_to_frozen_tests(tmp_path):
    for revision in ("9dcaf4c", "70932f6", "356a4b2", "4caad8a"):
        if subprocess.run(
            ["git", "-C", ROOT, "cat-file", "-e", revision],
            check=False,
            capture_output=True,
        ).returncode:
            pytest.skip("historical replay requires all four Git objects")
    study = json.loads(
        subprocess.check_output(
            [sys.executable, "-B", ROOT / "scripts/replay_v4_history.py"],
            cwd=tmp_path,
            timeout=180,
        )
    )
    plan = study["forecast"]
    assert (plan["before"], plan["after"]) == (44, 46)
    assert [len(plan[k]) for k in ("added", "retired", "changed")] == [3, 1, 1]
    assert plan["retired"][0].split("/")[-1] in {
        k.split("/")[-1] for k in plan["added"]
    }
    assert len(plan["probes"]) == 6 and plan["unmapped_scenarios"] == 40
    predicted = plan["predicted"]
    assert len(predicted) == 9
    assert {k for k, reason in predicted.items() if reason == "direct"} == set(
        plan["added"] + plan["changed"]
    )
    assert len(set(plan["probes"].values()) & predicted.keys()) == 4
    old, new = study["observations"]
    assert new["commit"] == study["frozen_tests"]
    assert old["product_tree"] != new["product_tree"]
    assert old["tests"] == new["tests"] == 28
    assert old["failed"] == [
        "test_b_class_cages_no_data_even_when_trigger_events_present",
        "test_b_class_cages_retained_excluded_from_deletion_candidates",
    ]
    assert new["failed"] == []
    assert old["unmapped_failures"] == old["missed_probe_ids"] == []
    assert study["model_calls"] == 0
