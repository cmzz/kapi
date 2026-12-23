"""Offline, project-bound Skill and checker proposals. Never run generated code."""

from .. import _legacy
from . import contracts, learning

# A closed vocabulary: neither examples nor callers supply expressions.
_RULES = {
    "recovery": (("effect_count", "equals", 1), ("receipt_count", "equals", 1),
                 ("pending_count", "equals", 0)),
    "migration": (("lost_rows", "equals", 0), ("rollback_errors", "equals", 0),
                  ("second_start_errors", "equals", 0)),
    "regression": (("reproduced_before", "equals", 1), ("regressions", "equals", 0),
                   ("valid_controls", "at_least", 1)),
    "scoped-change": (("outside_scope", "equals", 0), ("uncovered_requirements", "equals", 0),
                      ("unaffected_checks", "at_least", 1)),
    "verified-change": (("revision_checked", "equals", 1),),
    "verified-repair": (("original_rejections_replayed", "at_least", 1),),
    "verified-comparison": (("matched_cases", "at_least", 1), ("worse_cases", "equals", 0)),
}


def _compile(candidate, runtime=_legacy.EVOLUTION_RUNTIME):
    method = candidate["method"]
    rules = [
        {"field": field, "op": op, "target": target}
        for move in [method, *candidate["actions"]]
        for field, op, target in _RULES[move]
    ]
    tool = {
        "name": f"check-{method}",
        "runtime": runtime,
        "permissions": [],
        "rules": rules,
    }
    skill = candidate["body"] + (
        f"\nUse {tool['name']} only on independent aggregate counts. "
        "Missing observations are inconclusive. This checker cannot approve deployment.\n"
    )
    plan = {
        "schema": 1,
        "mode": "preview",
        "candidate": candidate["id"],
        "evidence_digest": contracts.digest(sorted(candidate["evidence"])),
        "files": {"SKILL.md": skill, "tool.json": tool},
    }
    if method == "recovery":
        plan["recovery_input"] = "request-effect-ledger.v1"
    return {**plan, "digest": contracts.digest(plan)}


def _check(tool, facts):
    rules = tool["rules"]
    if type(facts) is not dict or set(facts) - {r["field"] for r in rules}:
        raise ValueError("invalid_observations")
    missing, failed = [], []
    for rule in rules:
        key = rule["field"]
        if key not in facts:
            missing.append(key)
            continue
        value = facts[key]
        if type(value) is not int or not 0 <= value <= 2**53 - 1:
            raise ValueError("invalid_observations")
        if rule["op"] == "equals":
            ok = value == rule["target"]
        elif rule["op"] == "at_least":
            ok = value >= rule["target"]
        else:
            raise ValueError("invalid_operation")
        if not ok:
            failed.append(key)
    verdict = "failed" if failed else "incomplete" if missing else "consistent"
    return {"result": verdict, "missing": missing, "failed": failed}


def _recovery(tool, ledger):
    """One logical request. Count durable effects, collapse only equivalent acknowledgments."""
    keys = {"expected_request", "effects", "receipts", "facts"}
    if (tool["name"] != "check-recovery" or type(ledger) is not dict
            or set(ledger) != keys or type(ledger["facts"]) is not dict
            or set(ledger["facts"]) & {"effect_count", "receipt_count"}):
        raise ValueError("invalid_recovery_ledger")

    def identifier(value):
        if not isinstance(value, str) or not value or len(value) > 128 or value.strip() != value:
            raise ValueError("invalid_recovery_identifier")
        return value

    def events(field):
        rows = ledger[field]
        if type(rows) is not list:
            raise ValueError("invalid_recovery_events")
        result = []
        for row in rows:
            if type(row) is not dict or set(row) != {"request", "effect"}:
                raise ValueError("invalid_recovery_event")
            result.append((identifier(row["request"]), identifier(row["effect"])))
        return result

    expected = identifier(ledger["expected_request"])
    effects = events("effects")
    receipts = set(events("receipts"))
    verdict = _check(tool, dict(ledger["facts"], effect_count=len(effects),
                                receipt_count=len(receipts)))
    # Equal counts cannot rule out an orphan acknowledgment or a wrong request.
    if any(req != expected for req, _ in effects) or receipts - set(effects):
        verdict["failed"].append("request_effect_binding")
        verdict["result"] = "failed"
    return verdict


def compose(store, repo, key, *, facts=None, expect_digest=None, recovery=None):
    """Recompile from current evidence even for replays. No activation or trial credit."""
    with store._ro() as conn:
        _, _, candidate, _ = learning._verified_candidate(conn, repo, key)
        package = _compile(candidate)
        if facts is None and expect_digest is None and recovery is None:
            return package
        if expect_digest and expect_digest != package["digest"]:
            # A digest previewed before 1.0.1 was computed with the legacy runtime id.
            legacy_package = _compile(candidate, runtime=_legacy.LEGACY_EVOLUTION_RUNTIME)
            if expect_digest == legacy_package["digest"]:
                package = legacy_package
        if not expect_digest or expect_digest != package["digest"]:
            raise ValueError("evolution_digest_mismatch")
        if facts is not None and recovery is not None:
            raise ValueError("ambiguous_observations")
        tool = package["files"]["tool.json"]
        return {
            "mode": "diagnostic",
            "digest": expect_digest,
            **(_recovery(tool, recovery) if recovery is not None else _check(tool, facts)),
        }
