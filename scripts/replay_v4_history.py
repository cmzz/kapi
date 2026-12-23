"""Replay a historical OpenSpec amendment."""

from __future__ import annotations

import io
import json
import subprocess
import sys
import tarfile
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

from replay_v32_history import REPO, clean_env, git, require, rev

FIRST = "9dcaf4c4312e8e2ce9d27dea503a06194f61b758"
SECOND = "70932f6aa9b0db4c4cbb7e56f3ae19ddabd4fa4f"
BEFORE = "356a4b24269323f0321e6944c793e33380d84925"
AFTER = "4caad8a0a099a2fa1d686c45233b0242d4d5f872"
CHANGES = {
    FIRST: "analyze-untriggered-cages",
    SECOND: "change-wall-clock-budget",
    BEFORE: "cages-observation-surface-fix",
    AFTER: "cages-observation-surface-fix",
}
# One observed property per named scenario. A passing probe is not acceptance.
BUDGET_TEST = "test_emit_budget_exceeded_produces_all_contract_fields"
PROBES = {
    "test_cli_cages_no_data_not_in_untriggered": "缺数据不误判为可删",
    BUDGET_TEST: "超限产生可统计记录",
    "test_summary_missing_and_commit_not_found_counted_from_phase_exit": (
        "计数与 phase.exit 真实失败数精确相等（非近似）"
    ),
    "test_summary_missing_and_commit_not_found_ignore_old_auto_decide_events": (
        "旧观测面上的事件不再贡献计数"
    ),
    "test_b_class_cages_retained_excluded_from_deletion_candidates": (
        "观测面错配笼子归入 no_data 而非 untriggered"
    ),
    "test_b_class_cages_no_data_even_when_trigger_events_present": (
        "即使观测面上真实存在 trigger 事件，仍不得输出该已知低估计数"
    ),
}


def extract(folder: Path, commit: str, *paths: str) -> None:
    data = git(REPO, "archive", commit, "--", *paths)
    with tarfile.open(fileobj=io.BytesIO(data)) as archive:
        require(all(m.isdir() or m.isfile() for m in archive), "unexpected entry")
        archive.extractall(folder, filter="data")


def historical_specs(root: Path) -> dict:
    from kapi.v3.contracts import _read_spec

    revisions = {}
    for commit, change in CHANGES.items():
        folder = root / commit
        extract(folder, commit, f"openspec/changes/{change}", "openspec/specs")
        revisions[commit] = _read_spec(folder, change)[1]
    return revisions


def forecast(revisions: dict) -> dict:
    from kapi.v3.contracts import predict_impact

    # The amended delta supersedes its draft in this historical sample. All
    # three changes have disjoint capabilities. Never collapse overlapping IDs.
    common = revisions[FIRST] + revisions[SECOND]
    old = {s["id"]: s for s in common + revisions[BEFORE]}
    new = {s["id"]: s for s in common + revisions[AFTER]}
    for key, index in ((BEFORE, old), (AFTER, new)):
        require(len(index) == len(common) + len(revisions[key]), "duplicate ID")
    delta = [row for key, row in new.items() if row != old.get(key)]
    predictions = predict_impact(list(new.values()), delta)
    mapping = {}
    for test, name in PROBES.items():
        (mapping[test],) = [k for k, row in new.items() if row["scenario"] == name]
    return {
        "counts": {key: len(rows) for key, rows in revisions.items()},
        "before": len(old),
        "after": len(new),
        "added": sorted(new.keys() - old.keys()),
        "retired": sorted(old.keys() - new.keys()),
        "changed": sorted(k for k in old.keys() & new.keys() if old[k] != new[k]),
        "predicted": predictions,
        "probes": mapping,
        "unmapped_scenarios": len(new) - len(mapping),
    }


RUN_TESTS = """
import sys
from pathlib import Path
import kapi, pytest

if Path(kapi.__file__).resolve() != Path("src/kapi/__init__.py").resolve():
    raise RuntimeError("not using historical package")
sys.exit(pytest.main(sys.argv[1:]))
"""


def exercise(folder: Path, commit: str) -> dict:
    extract(folder, commit, "src/kapi")
    extract(
        folder,
        AFTER,
        "tests/conftest.py",
        "tests/test_telemetry_cages.py",
        "tests/test_telemetry.py",
    )
    env = clean_env(folder / "home")
    env["PYTHONPATH"] = str(folder / "src")
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            RUN_TESTS,
            "-p",
            "no:cacheprovider",
            "-q",
            "--junitxml=cases.xml",
            "tests/test_telemetry_cages.py",
            f"tests/test_telemetry.py::{BUDGET_TEST}",
        ],
        check=False,
        cwd=folder,
        env=env,
        capture_output=True,
        text=True,
        timeout=90,
    )
    require(result.returncode in (0, 1), result.stderr + result.stdout)
    cases = ET.parse(folder / "cases.xml").findall(".//testcase")
    names = {case.attrib["name"] for case in cases}
    require(len(names) == len(cases) == 28 and PROBES.keys() <= names, "test set drift")
    failed = []
    for case in cases:
        require(
            case.find("error") is None and case.find("skipped") is None,
            "incomplete test",
        )
        failure = case.find("failure")
        if failure is not None:
            require("assert " in failure.get("message", ""), result.stdout)
            failed.append(case.attrib["name"])
    require(bool(failed) == bool(result.returncode), "inconsistent test process")
    return {
        "commit": commit,
        "product_tree": rev(REPO, commit + ":src/kapi"),
        "tests": len(cases),
        "failed": sorted(failed),
        "unmapped_failures": sorted(set(failed) - PROBES.keys()),
    }


def main() -> None:
    sys.path.insert(0, str(REPO / "src"))
    with tempfile.TemporaryDirectory(prefix="kapi-v4-history-") as tmp:
        root = Path(tmp).resolve()
        plan = forecast(historical_specs(root))
        results = [exercise(root / commit, commit) for commit in (BEFORE, AFTER)]
        for result in results:
            observed = {
                plan["probes"][name] for name in result["failed"] if name in PROBES
            }
            result["missed_probe_ids"] = sorted(observed - plan["predicted"].keys())
    print(
        json.dumps(
            {
                "changes": CHANGES,
                "frozen_tests": AFTER,
                "forecast": plan,
                "observations": results,
                "model_calls": 0,
            },
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
