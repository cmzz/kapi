from copy import deepcopy

import pytest

from kapi.v3.contracts import digest
from kapi.v3.evolution_metrics import ARMS, compare


@pytest.fixture
def matrix():
    suite = dict(config="frozen", max_micros=10, timeout_ms=40,
                 artifacts={a: "fixture-" + a for a in ARMS},
                 cases={"ok": False, "missing": True, "twice": True})
    rows = [dict(arm=a, case=c, config=suite["config"], artifact=suite["artifacts"][a],
                 request=f"{a}-{c}", answer=v, cost_micros=3, errors=0, ms=10)
            for a in ARMS for c, v in suite["cases"].items()]
    return suite, digest(suite), rows


def test_paired_errors_cost_and_timeout_cannot_disappear(matrix):
    suite, pin, rows = matrix
    rows[0]["answer"] = True
    rows[1]["answer"] = False
    rows[-1].update(answer=None, cost_micros=8, errors=1)
    rows[-2]["ms"] = 41
    original = deepcopy(rows)
    report = compare(*matrix)
    assert report == compare(suite, pin, rows[::-1])
    assert rows == original
    assert set(report) == {"mode", "suite_digest", "arms"}
    assert report["mode"] == "diagnostic"
    assert "twice" not in str(report)
    arms = report["arms"]
    assert arms["none"]["fp"] == arms["none"]["fn"] == 1
    assert arms["previous"]["correct"] == 3
    assert arms["skill_tool"] == dict(
        tp=0, tn=1, fp=0, fn=0, timeouts=2, errors=1, cost_micros=14, ms=61,
        correct=1, cases=3, regressions=2, over_budget=True,
    )


@pytest.mark.parametrize("bad", [
    dict(request="none-ok"), dict(case="missing"), dict(config="other"),
    dict(artifact="fixture-skill"), dict(cost_micros=None), dict(cost_micros=-1),
    dict(ms=1.5), dict(errors=True), dict(answer=1), dict(passed=True),
])
def test_invalid_arms_or_evidence_are_rejected(matrix, bad):
    matrix[2][-1].update(bad)
    with pytest.raises(ValueError):
        compare(*matrix)


def test_pinned_truth_and_complete_matrix(matrix):
    suite, pin, rows = matrix
    with pytest.raises(ValueError, match="incomplete_matrix"):
        compare(suite, pin, rows[:-1])
    suite["cases"]["ok"] = True
    with pytest.raises(ValueError, match="suite_drift"):
        compare(*matrix)
    with pytest.raises(ValueError, match="invalid_suite"):
        compare(suite, digest(suite), rows)
