"""Private evaluator arithmetic only. No state writes or promotion authority.

The independent harness, never an evaluated worker, supplies the pinned suite
digest and collected trials. A checksum checks drift, not judge identity.
"""

from fractions import Fraction
import math

from .contracts import digest

ARMS = ("none", "previous", "skill", "skill_tool")
COLD_START_ARMS = ("none", "skill", "skill_tool")
_FIELDS = {"arm", "case", "request", "config", "answer", "cost_micros", "ms", "errors"}
_METRICS = ("tp", "tn", "fp", "fn", "timeouts", "errors", "cost_micros", "ms")


def _count(value):
    return type(value) is int and 0 <= value <= 2**53 - 1


def _key(value):
    return isinstance(value, str) and 0 < len(value) <= 128 and value.strip() == value


def validate_suite(suite):
    if not isinstance(suite, dict):
        raise ValueError("invalid_suite")
    if set(suite) != {"config", "cases", "max_micros", "timeout_ms", "artifacts"}:
        raise ValueError("invalid_suite")
    cases, artifacts = suite["cases"], suite["artifacts"]
    if (not _key(suite["config"]) or not isinstance(cases, dict)
            or not all(_key(k) and type(v) is bool for k, v in cases.items())
            or set(cases.values()) != {False, True}
            or not isinstance(artifacts, dict) or set(artifacts) != set(ARMS)
            or not all(_key(v) for v in artifacts.values())
            or len(set(artifacts.values())) != len(ARMS)
            or not all(_count(suite[k]) for k in ("max_micros", "timeout_ms"))
            or not suite["timeout_ms"]):
        raise ValueError("invalid_suite")
    return suite


def compare(suite, pinned, observations):
    """One paired, externally labelled binary challenge per case per arm.

    True means a fault was detected. Null means a timeout, always incorrect.
    A missing measurement is invalid, never silently free or a negative result.
    """
    if not isinstance(suite, dict) or digest(suite) != pinned:
        raise ValueError("suite_drift")
    validate_suite(suite)
    cases, artifacts = suite["cases"], suite["artifacts"]
    if type(observations) is not list or len(observations) != len(cases) * len(ARMS):
        raise ValueError("incomplete_matrix")
    totals = {a: dict.fromkeys(_METRICS, 0) for a in ARMS}
    seen, requests, correct = set(), set(), {}
    for row in observations:
        if type(row) is not dict or set(row) != _FIELDS | {"artifact"}:
            raise ValueError("invalid_attempt")
        arm, case, request = row["arm"], row["case"], row["request"]
        if (not all(map(_key, (arm, case, request))) or arm not in ARMS or case not in cases
                or row["config"] != suite["config"] or row["artifact"] != artifacts[arm]
                or request in requests or (arm, case) in seen):
            raise ValueError("unpaired_attempt")
        seen.add((arm, case))
        requests.add(request)
        answer = row["answer"]
        if (answer is not None and type(answer) is not bool
                or not all(_count(row[k]) for k in ("ms", "cost_micros", "errors"))):
            raise ValueError("invalid_measurement")
        m = totals[arm]
        for field in ("ms", "cost_micros", "errors"):
            m[field] += row[field]
        timed_out = answer is None or row["ms"] > suite["timeout_ms"]
        matched = not timed_out and answer == cases[case]
        correct[arm, case] = matched
        if timed_out:
            m["timeouts"] += 1
        else:
            m[("t" if matched else "f") + ("p" if answer else "n")] += 1
    for arm, m in totals.items():
        m["correct"] = m["tp"] + m["tn"]
        m["cases"] = len(cases)
        m["regressions"] = sum(
            correct["previous", k] and not correct[arm, k] for k in cases
        )
        m["over_budget"] = m["cost_micros"] > suite["max_micros"]
    return {"mode": "diagnostic", "suite_digest": pinned, "arms": totals}


def _round_fraction_8(val: Fraction) -> float:
    """Round an exact non-negative Fraction to 8 decimal places (ROUND_HALF_EVEN) without precision limits."""
    scaled = val * 100_000_000
    q, r = divmod(scaled.numerator, scaled.denominator)
    two_r = 2 * r
    if two_r > scaled.denominator or (two_r == scaled.denominator and (q & 1) == 1):
        q += 1
    whole, frac = divmod(q, 100_000_000)
    try:
        out = float(f"{whole}.{frac:08d}")
    except OverflowError as exc:
        raise ValueError("invalid_arm_observation") from exc
    if not math.isfinite(out):
        raise ValueError("invalid_arm_observation")
    return out


def _validate_arm_observation(obs: dict) -> tuple[bool, int, float, float, bool, dict[str, bool]]:
    if not isinstance(obs, dict):
        raise ValueError("invalid_arm_observation")
    allowed = {"passed", "repair_cycles", "cost_usd", "duration_sec", "critical_regression", "checks"}
    required = {"passed", "repair_cycles", "cost_usd", "duration_sec"}
    if not required <= set(obs) or not set(obs) <= allowed:
        raise ValueError("invalid_arm_observation")
    passed = obs["passed"]
    repairs = obs["repair_cycles"]
    cost = obs["cost_usd"]
    dur = obs["duration_sec"]
    crit = obs.get("critical_regression", False)
    if "checks" in obs:
        raw_checks = obs["checks"]
        if not isinstance(raw_checks, dict):
            raise ValueError("invalid_arm_observation")
    else:
        raw_checks = {}
    if any(
        not isinstance(k, str) or not k.strip() or type(v) is not bool
        for k, v in raw_checks.items()
    ):
        raise ValueError("invalid_arm_observation")
    checks = {k.strip(): v for k, v in raw_checks.items()}
    if len(checks) != len(raw_checks):
        raise ValueError("invalid_arm_observation")
    if (
        type(passed) is not bool
        or (passed is True and any(v is False for v in checks.values()))
        or type(crit) is not bool
        or type(repairs) is not int
        or repairs < 0
        or type(cost) not in (int, float)
        or not math.isfinite(float(cost))
        or float(cost) < 0.0
        or type(dur) not in (int, float)
        or not math.isfinite(float(dur))
        or float(dur) < 0.0
    ):
        raise ValueError("invalid_arm_observation")
    return passed, repairs, float(cost), float(dur), crit, checks


def evaluate_paired_effectiveness(
    cases_outcomes: list[dict],
    *,
    cold_start: bool = False,
    evaluation_cost_usd: float = 0.0,
) -> dict:
    """Evaluate paired delivery/diagnostic outcomes across 3-arm (cold-start) or 4-arm trials.

    Each item in ``cases_outcomes`` maps ``case_id`` and ``arms`` -> ``{passed: bool,
    repair_cycles: int, cost_usd: float, duration_sec: float, critical_regression: bool}``.
    Separates hard safety invariants (zero critical regressions, zero lost baseline passes)
    from aggregate paired effectiveness (allowing ties on baseline-ceiling tasks).
    """
    if type(evaluation_cost_usd) not in (int, float) or not math.isfinite(float(evaluation_cost_usd)) or float(evaluation_cost_usd) < 0.0:
        raise ValueError("invalid_evaluation_cost")
    required_arms = COLD_START_ARMS if cold_start else ARMS
    control_arm = "none" if cold_start else "previous"
    if not isinstance(cases_outcomes, list) or not cases_outcomes:
        raise ValueError("empty_paired_outcomes")

    seen_cases: set[str] = set()
    frac_cost_totals = {arm: Fraction(0) for arm in required_arms}
    frac_dur_totals = {arm: Fraction(0) for arm in required_arms}
    agg = {
        arm: {
            "passed": 0,
            "repair_cycles": 0,
            "cost_usd": 0.0,
            "duration_sec": 0.0,
            "regressions": 0,
            "check_regressions": 0,
            "critical_regressions": 0,
        }
        for arm in required_arms
    }
    tool_vs_skill_check_regressions = 0

    for entry in cases_outcomes:
        if not isinstance(entry, dict) or not _key(entry.get("case_id", "")):
            raise ValueError("invalid_case_outcome")
        cid = entry["case_id"]
        if cid in seen_cases:
            raise ValueError("duplicate_case_outcome")
        seen_cases.add(cid)
        arms_map = entry.get("arms")
        if not isinstance(arms_map, dict) or set(arms_map) != set(required_arms):
            raise ValueError("incomplete_case_arms")

        parsed_arms = {arm: _validate_arm_observation(arms_map[arm]) for arm in required_arms}
        ctrl_passed = parsed_arms[control_arm][0]
        base_passed = parsed_arms["none"][0]
        ctrl_checks = parsed_arms[control_arm][5]
        base_checks = parsed_arms["none"][5]
        required_passing_checks = {
            k for k, v in {**base_checks, **ctrl_checks}.items() if v
        } | {k for k, v in base_checks.items() if v}

        for arm in required_arms:
            passed, repairs, cost, dur, crit, arm_checks = parsed_arms[arm]
            agg[arm]["passed"] += 1 if passed else 0
            agg[arm]["repair_cycles"] += repairs
            frac_cost_totals[arm] += Fraction(cost)
            frac_dur_totals[arm] += Fraction(dur)
            agg[arm]["cost_usd"] = _round_fraction_8(frac_cost_totals[arm])
            agg[arm]["duration_sec"] = _round_fraction_8(frac_dur_totals[arm])
            if crit:
                agg[arm]["critical_regressions"] += 1
            lost_check = bool(
                required_passing_checks
                and any(not arm_checks.get(chk, False) for chk in required_passing_checks)
            )
            if lost_check:
                agg[arm]["check_regressions"] += 1
            if ((ctrl_passed or base_passed) and not passed) or lost_check:
                agg[arm]["regressions"] += 1

        skill_passed = parsed_arms["skill"][0]
        tool_passed = parsed_arms["skill_tool"][0]
        skill_passing_checks = {k for k, v in parsed_arms["skill"][5].items() if v}
        if (skill_passed and not tool_passed) or (
            skill_passing_checks
            and any(not parsed_arms["skill_tool"][5].get(chk, False) for chk in skill_passing_checks)
        ):
            tool_vs_skill_check_regressions += 1

    n = len(cases_outcomes)
    decisions: dict[str, dict] = {}
    ctrl = agg[control_arm]
    required_controls = ("none",) if cold_start else ("none", "previous")
    controls_valid = all(agg[c_arm]["critical_regressions"] == 0 for c_arm in required_controls)
    for candidate_arm in ("skill", "skill_tool"):
        cand = agg[candidate_arm]
        ctrl_cost = float(ctrl["cost_usd"])
        cand_cost = float(cand["cost_usd"])
        ctrl_dur = float(ctrl["duration_sec"])
        cand_dur = float(cand["duration_sec"])
        hard_ok = controls_valid and cand["critical_regressions"] == 0 and cand["regressions"] == 0
        raw_pass_lift = (cand["passed"] - ctrl["passed"]) / n
        raw_repair_reduction = (
            (ctrl["repair_cycles"] - cand["repair_cycles"]) / ctrl["repair_cycles"]
            if ctrl["repair_cycles"] > 0
            else 0.0
        )
        raw_cost_reduction = (
            (ctrl_cost - cand_cost) / ctrl_cost
            if ctrl_cost > 1e-9
            else 0.0
        )
        raw_time_reduction = (
            (ctrl_dur - cand_dur) / ctrl_dur
            if ctrl_dur > 1e-9
            else 0.0
        )
        pass_lift = round(raw_pass_lift, 6)
        repair_reduction = round(raw_repair_reduction, 6)
        cost_reduction = round(raw_cost_reduction, 6)
        time_reduction = round(raw_time_reduction, 6)
        same_or_better_quality = cand["passed"] > 0 and cand["passed"] >= ctrl["passed"]
        primary_effect = (
            raw_pass_lift >= 0.15 - 1e-12
            or (same_or_better_quality and raw_repair_reduction >= 0.25 - 1e-12)
            or (same_or_better_quality and raw_cost_reduction >= 0.20 - 1e-12)
            or (same_or_better_quality and raw_time_reduction >= 0.20 - 1e-12)
        )
        per_task_saving = max(0.0, (ctrl_cost - cand_cost) / n)
        breakeven_tasks = (
            round(float(evaluation_cost_usd) / per_task_saving, 2)
            if evaluation_cost_usd > 0 and per_task_saving > 1e-9
            else None
        )
        decisions[candidate_arm] = {
            "hard_invariants_passed": hard_ok,
            "pass_rate_lift": pass_lift,
            "repair_reduction_ratio": repair_reduction,
            "cost_reduction_ratio": cost_reduction,
            "time_reduction_ratio": time_reduction,
            "primary_effect_met": bool(hard_ok and primary_effect),
            "per_task_cost_saving_usd": round(per_task_saving, 8),
            "breakeven_applicable_tasks": breakeven_tasks,
        }

    tool_adds_value_over_skill = (
        agg["skill_tool"]["critical_regressions"] == 0
        and agg["skill_tool"]["regressions"] == 0
        and tool_vs_skill_check_regressions == 0
        and (
            agg["skill_tool"]["passed"] > agg["skill"]["passed"]
            or (
                agg["skill_tool"]["passed"] == agg["skill"]["passed"]
                and (
                    agg["skill_tool"]["repair_cycles"] < agg["skill"]["repair_cycles"]
                    or float(agg["skill_tool"]["cost_usd"]) + 1e-9 < float(agg["skill"]["cost_usd"])
                    or float(agg["skill_tool"]["duration_sec"]) + 1e-9 < float(agg["skill"]["duration_sec"])
                )
            )
        )
    )
    recommended = None
    if decisions["skill_tool"]["primary_effect_met"] and tool_adds_value_over_skill:
        recommended = "skill_tool"
    elif decisions["skill"]["primary_effect_met"]:
        recommended = "skill"

    return {
        "cold_start": cold_start,
        "cases": n,
        "arms": agg,
        "decisions": decisions,
        "tool_incremental_gain": tool_adds_value_over_skill,
        "recommended_arm": recommended,
    }
