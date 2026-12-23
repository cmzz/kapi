"""Comparable goal-level delivery outcomes and allocated learning overhead ledger.

Read-only projection over existing SQLite delivery, approval, challenge, and
learning tables inside a single consistent read snapshot. Opening or projecting
outcomes never creates tables or alters ``PRAGMA user_version``.
"""

from __future__ import annotations

from contextlib import nullcontext
from decimal import Decimal
from fractions import Fraction
import json
import math
import re
import sqlite3
import statistics
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from . import contracts, learning, oracle, policy, remember
from .store import KapiStore

EPS = 1e-9
_USD_UNIT_SCALE = 100_000_000
_CANONICAL_NONNEG_RATIONAL_RE = re.compile(r"\A[0-9]{1,64}(?:/[1-9][0-9]{0,63})?\Z")


def _decimal_num_to_fraction(val: int | float) -> Fraction:
    if type(val) is int:
        return Fraction(val)
    if type(val) is float:
        if not math.isfinite(val):
            raise ValueError("non_finite_float")
        return Fraction(Decimal(str(val)))
    raise TypeError("expected plain int or float")


def _require_nonneg_finite_number(
    val: Any,
    *,
    max_val: int | None,
    err_code: str,
) -> Fraction:
    if type(val) is int:
        if val < 0 or (max_val is not None and val > max_val):
            raise ValueError(err_code)
        return Fraction(val)
    if type(val) is float:
        if not math.isfinite(val) or val < 0.0:
            raise ValueError(err_code)
        frac = Fraction(Decimal(str(val)))
        if max_val is not None and frac > max_val:
            raise ValueError(err_code)
        return frac
    raise ValueError(err_code)


def _require_nonneg_plain_int(val: Any, *, err_code: str) -> int:
    if type(val) is not int or val < 0:
        raise ValueError(err_code)
    return val


def _validate_record_bool_fields(rec: dict[str, Any]) -> None:
    for b_key in (
        "accepted",
        "eligible_completed",
        "outcome_fields_complete",
        "first_pass_accepted",
        "reopened_or_revoked",
    ):
        if b_key in rec and type(rec[b_key]) is not bool:
            raise ValueError(f"invalid_{b_key}")


def _record_is_cost_complete(rec: dict[str, Any]) -> bool:
    if rec.get("cost_complete") is not True:
        return False
    for k_int in (
        "unknown_usage_attempts",
        "open_aux_reservations",
        "unknown_aux_settlements",
        "unmeasured_released_aux_reserves",
    ):
        if rec.get(k_int, 0) != 0:
            return False
    if "open_reserved_usd" in rec:
        open_res_frac = _require_nonneg_finite_number(
            rec["open_reserved_usd"], max_val=10**12, err_code="invalid_open_reserved_usd"
        )
        if open_res_frac > Fraction(1, 10**9):
            return False
    return True


def _extract_record_exact_fraction(
    rec: dict[str, Any],
    num_key: str,
    exact_key: str,
    *,
    max_val: int | None,
    err_code: str,
) -> Fraction:
    num_val = rec.get(num_key)
    base_frac = _require_nonneg_finite_number(num_val, max_val=max_val, err_code=err_code)
    if exact_key not in rec or rec[exact_key] is None:
        return base_frac
    raw_exact = rec[exact_key]
    if (
        type(raw_exact) is not str
        or _CANONICAL_NONNEG_RATIONAL_RE.fullmatch(raw_exact) is None
    ):
        raise ValueError(err_code)
    cand_frac = Fraction(raw_exact)
    if cand_frac < 0 or (max_val is not None and cand_frac > max_val):
        raise ValueError(err_code)
    if (cand_frac == 0) != (base_frac == 0):
        raise ValueError(err_code)
    try:
        cand_float = float(cand_frac)
    except OverflowError as exc:
        raise ValueError(err_code) from exc
    if not math.isfinite(cand_float) or cand_float != float(num_val):
        raise ValueError(err_code)
    return cand_frac


def _round_fraction_to_units(val: Fraction) -> int:
    scaled = val * _USD_UNIT_SCALE
    q, rem = divmod(scaled.numerator, scaled.denominator)
    twice_rem = rem * 2
    if twice_rem > scaled.denominator or (twice_rem == scaled.denominator and (q & 1) == 1):
        q += 1
    return q


def _units_to_usd(units: int) -> float:
    u = int(units)
    sign = "-" if u < 0 else ""
    whole, frac = divmod(abs(u), _USD_UNIT_SCALE)
    out = float(f"{sign}{whole}.{frac:08d}")
    if not math.isfinite(out):
        raise ValueError("invalid_usd_overflow")
    return out


def _round_fraction_8(val: Fraction) -> float:
    return _units_to_usd(_round_fraction_to_units(val))


def _round_fraction_6(val: Fraction) -> float:
    sign = -1 if val < 0 else 1
    scaled = abs(val) * 1_000_000
    q, rem = divmod(scaled.numerator, scaled.denominator)
    twice_rem = rem * 2
    if twice_rem > scaled.denominator or (twice_rem == scaled.denominator and (q & 1) == 1):
        q += 1
    whole, frac = divmod(q, 1_000_000)
    prefix = "-" if (sign < 0 and q > 0) else ""
    out = float(f"{prefix}{whole}.{frac:06d}")
    if not math.isfinite(out):
        raise ValueError("invalid_ratio_overflow")
    return out


def _usd_to_units(val: int | float) -> int:
    return _round_fraction_to_units(_decimal_num_to_fraction(val))


class _ReadSnapshot(KapiStore):
    """Bind all KapiStore read helpers to a single consistent SQLite connection."""

    def __init__(self, conn):
        self.conn = conn

    def _ro(self):
        return nullcontext(self.conn)


def _table_exists(conn, name: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
        ).fetchone()
        is not None
    )


def _goals_share_series(conn, gid_a: str, gid_b: str) -> bool:
    """Return True when two goal IDs belong to the same parent_goal lineage series."""
    if gid_a == gid_b:
        return True
    if not _table_exists(conn, "goals"):
        return False
    g_cols = {r["name"] for r in conn.execute("PRAGMA table_info(goals)")}
    if "parent_goal" not in g_cols:
        return False

    def _ancestors(start_gid: str) -> set[str]:
        seen: set[str] = set()
        cur: str | None = start_gid
        for _ in range(256):
            if not cur or cur in seen:
                break
            seen.add(cur)
            row = conn.execute(
                "SELECT parent_goal FROM goals WHERE goal_id=? LIMIT 1",
                (cur,),
            ).fetchone()
            cur = str(row["parent_goal"]) if (row is not None and row["parent_goal"]) else None
        return seen

    return bool(_ancestors(gid_a) & _ancestors(gid_b))


def classify_task_family(goal: dict[str, Any], tasks: list[dict[str, Any]]) -> dict[str, Any]:
    """Deterministically classify comparable task family and difficulty stratum."""
    code_tasks = [t for t in tasks if t.get("kind", "code") == "code" and t.get("status") != "obsolete"]
    hits: set[str] = set()
    scopes: set[str] = set()
    scenarios: set[str] = set()
    for t in code_tasks:
        text = f"{t.get('subject', '')} {t.get('description', '')}".casefold()
        for name, pattern in remember._METHODS.items():
            if re.search(pattern, text):
                hits.add(name)
        for s in t.get("write_scopes") or []:
            if isinstance(s, str) and s:
                scopes.add(s)
        for sc in t.get("scenario_ids") or []:
            if isinstance(sc, str) and sc:
                scenarios.add(sc)
    if not hits:
        goal_text = f"{goal.get('title', '')} {goal.get('objective', '')}".casefold()
        for name, pattern in remember._METHODS.items():
            if re.search(pattern, goal_text):
                hits.add(name)
    if len(hits) == 1:
        family = next(iter(hits))
    elif len(hits) > 1:
        family = "multi-concern:" + "+".join(sorted(hits))
    elif scopes and scenarios:
        family = "scoped-change"
    else:
        family = "general"

    stage_count = len(code_tasks)
    if stage_count <= 1 and len(scenarios) <= 2:
        difficulty = "single_stage"
    elif stage_count <= 3 and len(scenarios) <= 6:
        difficulty = "multi_stage"
    else:
        difficulty = "complex_series"
    return {
        "task_family": family,
        "matched_concerns": sorted(hits),
        "difficulty_stratum": difficulty,
        "code_task_count": stage_count,
        "scenario_count": len(scenarios),
        "write_scope_count": len(scopes),
    }


def _first_acceptance_timestamp(
    conn,
    gid: str,
    *,
    is_contract: bool,
    finals: dict[str, dict[str, Any]],
    attempts: list[dict[str, Any]],
    fallback_ts: float,
) -> float:
    """Resolve the historical FIRST independent acceptance timestamp (design.md:55)."""
    if _table_exists(conn, "events"):
        ev_cols_ts = {str(c[1]) for c in conn.execute("PRAGMA table_info(events)").fetchall()}
        p_col_ts = (
            "payload_json"
            if "payload_json" in ev_cols_ts
            else ("payload" if "payload" in ev_cols_ts else None)
        )
        ord_col_ts = "seq" if "seq" in ev_cols_ts else "rowid"
        if p_col_ts is not None and {"goal_id", "kind", "created_at"} <= ev_cols_ts:
            ev_row = conn.execute(
                f"""SELECT created_at FROM events
                   WHERE goal_id=?
                     AND (
                       (
                         kind IN ('checkpoint.promoted', 'checkpoint.verified')
                         AND json_extract({p_col_ts}, '$.goal_phase') = 'verified'
                       )
                       OR (
                         kind = 'goal.phase_changed'
                         AND COALESCE(
                           json_extract({p_col_ts}, '$.new_phase'),
                           json_extract({p_col_ts}, '$.to'),
                           json_extract({p_col_ts}, '$.phase')
                         ) = 'verified'
                       )
                     )
                   ORDER BY {ord_col_ts} ASC LIMIT 1""",
                (gid,),
            ).fetchone()
            if ev_row is not None and ev_row["created_at"] is not None:
                return float(ev_row["created_at"])

    if is_contract:
        hist_final_times = [
            float(att["updated_at"])
            for att in attempts
            if att["task_id"] in finals and att.get("status") == "verified" and att.get("updated_at") is not None
        ]
        if hist_final_times:
            return min(hist_final_times)
        return fallback_ts

    first_cp = (
        conn.execute(
            "SELECT created_at FROM checkpoints WHERE goal_id=? AND promoted=1 ORDER BY rowid ASC LIMIT 1",
            (gid,),
        ).fetchone()
        if _table_exists(conn, "checkpoints")
        else None
    )
    return float(first_cp["created_at"]) if first_cp is not None else fallback_ts


def _goal_is_accepted(conn, goal: dict[str, Any], tasks: list[dict[str, Any]], attempts: list[dict[str, Any]]) -> tuple[bool, float | None]:
    gid = goal["goal_id"]
    if goal["phase"] != "verified":
        return False, None
    pending_apr = (
        conn.execute(
            "SELECT 1 FROM human_approvals WHERE goal_id=? AND status='pending' LIMIT 1",
            (gid,),
        ).fetchone()
        if _table_exists(conn, "human_approvals")
        else None
    )
    if pending_apr is not None:
        return False, None

    if goal.get("contract"):
        current = policy.working_sha(conn, gid) or ""
        finals = {t["task_id"]: t for t in tasks if t.get("kind") == "final"}
        current_bound_at: float | None = None
        for att in reversed(attempts):
            ftask = finals.get(att["task_id"])
            if ftask and oracle.final_bound(goal, ftask, att, current):
                current_bound_at = float(att["updated_at"])
                break
        if current_bound_at is None:
            return False, None
        first_at = _first_acceptance_timestamp(
            conn,
            gid,
            is_contract=True,
            finals=finals,
            attempts=attempts,
            fallback_ts=current_bound_at,
        )
        return True, first_at

    cp = (
        conn.execute(
            "SELECT created_at FROM checkpoints WHERE goal_id=? AND promoted=1 ORDER BY rowid DESC LIMIT 1",
            (gid,),
        ).fetchone()
        if _table_exists(conn, "checkpoints")
        else None
    )
    fallback_at = float(cp["created_at"]) if cp is not None else float(goal["updated_at"])
    first_at = _first_acceptance_timestamp(
        conn,
        gid,
        is_contract=False,
        finals={},
        attempts=attempts,
        fallback_ts=fallback_at,
    )
    return True, first_at


def _project_learning_spend(conn, repo_root: str) -> dict[str, Any]:
    from . import learning

    settled_frac = Fraction(0)
    unsettled_count = 0
    if _table_exists(conn, "learn_trials"):
        for r in conn.execute(
            "SELECT status, reserved, actual, result FROM learn_trials WHERE project=?",
            (repo_root,),
        ):
            tb = learning.trial_billing_summary(r)
            eff_t = float(tb["effective_usd"])
            if math.isfinite(eff_t) and eff_t >= 0.0:
                settled_frac += _decimal_num_to_fraction(eff_t)
            else:
                unsettled_count += 1
            if not tb["cost_complete"]:
                unsettled_count += 1
    if _table_exists(conn, "learn_extractions"):
        for r in conn.execute(
            "SELECT * FROM learn_extractions WHERE project=?",
            (repo_root,),
        ):
            eb = learning.extraction_billing_summary(r)
            eff_e = float(eb["effective_usd"])
            if math.isfinite(eff_e) and eff_e >= 0.0:
                settled_frac += _decimal_num_to_fraction(eff_e)
            else:
                unsettled_count += 1
            if not eb["cost_complete"]:
                unsettled_count += 1
    return {
        "settled_learning_usd": float(settled_frac),
        "settled_learning_exact_frac": settled_frac,
        "unsettled_learning_records": unsettled_count,
        "learning_cost_complete": unsettled_count == 0,
    }


def _goal_learning_usage(conn, repo_root: str, goal_id: str) -> dict[str, Any]:
    selected: set[str] = set()
    loaded: set[str] = set()
    observably_used: set[str] = set()
    has_learn_uses = _table_exists(conn, "learn_uses")
    if _table_exists(conn, "learn_matches"):
        for r in conn.execute(
            "SELECT skill, role, task FROM learn_matches WHERE project=? AND goal=? AND skill IS NOT NULL",
            (repo_root, goal_id),
        ):
            sk = str(r["skill"] or "")
            if not sk:
                continue
            if r["role"] == "planner" and str(r["task"] or "") == "" and has_learn_uses:
                plan_rows = conn.execute(
                    "SELECT phase FROM learn_uses WHERE project=? AND goal=? AND skill=? AND role='planner'",
                    (repo_root, goal_id, sk),
                ).fetchall()
                if plan_rows and all(pr["phase"] == "not_sent" for pr in plan_rows):
                    continue
            selected.add(sk)
    if has_learn_uses:
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(learn_uses)")}
        has_obs = "observably_used" in cols
        query = (
            "SELECT skill, phase, outcome"
            + (", observably_used" if has_obs else "")
            + " FROM learn_uses WHERE project=? AND goal=?"
        )
        for r in conn.execute(query, (repo_root, goal_id)):
            sk = str(r["skill"])
            if r["phase"] in ("matched", "offered", "loaded", "uncertain"):
                selected.add(sk)
            if r["phase"] == "loaded":
                loaded.add(sk)
                if has_obs and int(r["observably_used"] or 0) > 0:
                    observably_used.add(sk)
    if _table_exists(conn, "learn_experience_uses"):
        for r in conn.execute(
            "SELECT experience_id, phase, observably_used FROM learn_experience_uses WHERE project=? AND goal_id=?",
            (repo_root, goal_id),
        ):
            eid = str(r["experience_id"])
            if r["phase"] in ("matched", "offered", "loaded", "uncertain"):
                selected.add(eid)
            if r["phase"] == "loaded":
                loaded.add(eid)
                if int(r["observably_used"] or 0) > 0:
                    observably_used.add(eid)
    return {
        "artifacts_selected": sorted(selected),
        "artifacts_loaded": sorted(loaded),
        "artifacts_observably_used": sorted(observably_used),
    }


def _goal_challenge_and_reopen(conn, repo_root: str, goal: dict[str, Any]) -> dict[str, Any]:
    """Attribute challenge regressions strictly by exact delivered commit SHAs across canonical events and Remember."""
    gid = goal["goal_id"]
    challenge_regressions = 0
    reopened_or_revoked = False
    delivered_shas: set[str] = set()
    if isinstance(goal.get("final"), dict):
        csha = (goal["final"].get("receipt") or {}).get("candidate_commit")
        if isinstance(csha, str) and csha:
            delivered_shas.add(csha)
    if not delivered_shas and goal.get("phase") == "verified" and _table_exists(conn, "checkpoints"):
        cp_row = conn.execute(
            "SELECT commit_sha FROM checkpoints WHERE goal_id=? AND promoted=1 ORDER BY rowid DESC LIMIT 1",
            (gid,),
        ).fetchone()
        if cp_row is not None and isinstance(cp_row["commit_sha"], str) and cp_row["commit_sha"]:
            delivered_shas.add(cp_row["commit_sha"])

    if str(goal.get("blocked_code") or "") == "series_ancestor_revoked":
        reopened_or_revoked = True
    if _table_exists(conn, "attempts"):
        att_cols = {str(c[1]) for c in conn.execute("PRAGMA table_info(attempts)").fetchall()}
        if "rejection_reason" in att_cols:
            rev_att = conn.execute(
                "SELECT 1 FROM attempts WHERE goal_id=? AND rejection_reason='ancestor_budget_invalidated' LIMIT 1",
                (gid,),
            ).fetchone()
            if rev_att is not None:
                reopened_or_revoked = True

    if _table_exists(conn, "events"):
        ev_cols_hist = {str(c[1]) for c in conn.execute("PRAGMA table_info(events)").fetchall()}
        p_col_hist = (
            "payload_json"
            if "payload_json" in ev_cols_hist
            else ("payload" if "payload" in ev_cols_hist else None)
        )
        if p_col_hist is not None and "goal_id" in ev_cols_hist:
            seen_canonical_verified = False
            for hrow in conn.execute(
                f"""SELECT kind, {p_col_hist} AS p
                    FROM events
                    WHERE goal_id = ?
                    ORDER BY rowid ASC""",
                (gid,),
            ):
                ekind = str(hrow["kind"] or "")
                try:
                    epay = json.loads(hrow["p"] or "{}")
                except (TypeError, ValueError):
                    epay = {}
                if not isinstance(epay, dict):
                    epay = {}
                if ekind == "series.revoked":
                    reopened_or_revoked = True
                elif ekind in ("checkpoint.promoted", "checkpoint.verified") and epay.get("goal_phase") == "verified":
                    seen_canonical_verified = True
                    ev_csha = epay.get("commit_sha")
                    if isinstance(ev_csha, str) and ev_csha:
                        delivered_shas.add(ev_csha)
                elif seen_canonical_verified:
                    if ekind == "goal.phase_changed" and str(epay.get("phase") or "") != "verified":
                        reopened_or_revoked = True
                    elif ekind in ("goal.replanned", "attempt.committed", "attempt.rejected"):
                        reopened_or_revoked = True
            if seen_canonical_verified and goal.get("phase") != "verified":
                reopened_or_revoked = True

    has_remember = _table_exists(conn, "remember_events")
    rem_cols = (
        {str(c[1]) for c in conn.execute("PRAGMA table_info(remember_events)").fetchall()}
        if has_remember
        else set()
    )
    if has_remember and {"repo", "goal_id", "kind", "status"} <= rem_cols:
        if "facts" in rem_cols:
            for r in conn.execute(
                """SELECT json_extract(facts, '$.candidate_sha') AS sha
                   FROM remember_events
                   WHERE repo=? AND goal_id=? AND kind='goal' AND status='verified' AND json_valid(facts)""",
                (repo_root, gid),
            ):
                if isinstance(r["sha"], str) and r["sha"]:
                    delivered_shas.add(r["sha"])

        for r in conn.execute(
            "SELECT status FROM remember_events WHERE repo=? AND goal_id=? AND kind='correction'",
            (repo_root, gid),
        ):
            if r["status"] in ("revoked", "vetoed"):
                reopened_or_revoked = True

        was_verified = conn.execute(
            "SELECT 1 FROM remember_events WHERE repo=? AND goal_id=? AND kind='goal' AND status='verified' LIMIT 1",
            (repo_root, gid),
        ).fetchone()
        if was_verified is not None and goal["phase"] != "verified":
            reopened_or_revoked = True

    seen_challenges: set[tuple[str, str, str]] = set()
    if delivered_shas and _table_exists(conn, "events"):
        ev_cols = {
            str(c[1]) for c in conn.execute("PRAGMA table_info(events)").fetchall()
        }
        payload_col = "payload_json" if "payload_json" in ev_cols else ("payload" if "payload" in ev_cols else None)
        if payload_col is not None:
            if "goal_id" in ev_cols and _table_exists(conn, "goals"):
                ev_iter = conn.execute(
                    f"""SELECT e.{payload_col} AS p
                        FROM events e
                        LEFT JOIN goals g ON g.goal_id = e.goal_id
                        WHERE e.kind = 'goal.challenged'
                          AND (g.repo_root = ? OR e.goal_id = ? OR g.goal_id IS NULL)""",
                    (repo_root, gid),
                )
            else:
                ev_iter = conn.execute(
                    f"SELECT {payload_col} AS p FROM events WHERE kind = 'goal.challenged'"
                )
            for erow in ev_iter:
                try:
                    obs = json.loads(erow["p"] or "{}")
                except (TypeError, ValueError):
                    continue
                if not isinstance(obs, dict):
                    continue
                raw_b_sha = (
                    (obs.get("base") or {}).get("sha")
                    if isinstance(obs.get("base"), dict)
                    else None
                )
                if not isinstance(raw_b_sha, str) or not raw_b_sha:
                    raw_b_sha = obs.get("base_sha") if isinstance(obs.get("base_sha"), str) else ""
                b_sha = raw_b_sha
                raw_c_sha = (
                    (obs.get("candidate") or {}).get("sha")
                    if isinstance(obs.get("candidate"), dict)
                    else None
                )
                if not isinstance(raw_c_sha, str) or not raw_c_sha:
                    raw_c_sha = obs.get("candidate_sha") if isinstance(obs.get("candidate_sha"), str) else ""
                c_sha = raw_c_sha
                raw_cdig = obs.get("digest") if isinstance(obs.get("digest"), str) and obs.get("digest") else obs.get("comparison_digest")
                comp_dig = raw_cdig if isinstance(raw_cdig, str) else ""
                is_reg = (
                    c_sha in delivered_shas and not obs.get("candidate_passed", True)
                ) or (
                    b_sha in delivered_shas and bool(obs.get("fixed") or obs.get("still_failing"))
                )
                if is_reg:
                    key = (comp_dig, b_sha, c_sha)
                    if key not in seen_challenges:
                        seen_challenges.add(key)
                        if comp_dig:
                            seen_challenges.add(("", b_sha, c_sha))
                        challenge_regressions += 1

    if delivered_shas and has_remember and {"repo", "kind", "status", "facts"} <= rem_cols:
        for r in conn.execute(
            "SELECT facts FROM remember_events WHERE repo=? AND kind='correction' AND status='challenged' AND json_valid(facts)",
            (repo_root,),
        ):
            try:
                facts = json.loads(r["facts"] or "{}")
            except (TypeError, ValueError):
                continue
            if not isinstance(facts, dict):
                continue
            b_sha = facts.get("base_sha") if isinstance(facts.get("base_sha"), str) else ""
            c_sha = facts.get("candidate_sha") if isinstance(facts.get("candidate_sha"), str) else ""
            raw_f_cdig = (
                facts.get("comparison_digest")
                if isinstance(facts.get("comparison_digest"), str) and facts.get("comparison_digest")
                else facts.get("digest")
            )
            comp_dig = raw_f_cdig if isinstance(raw_f_cdig, str) else ""
            is_reg = (
                c_sha in delivered_shas
                and not facts.get("candidate_passed", True)
            ) or (
                b_sha in delivered_shas
                and bool(facts.get("fixed") or facts.get("still_failing"))
            )
            if is_reg:
                if (comp_dig, b_sha, c_sha) in seen_challenges or (not comp_dig and ("", b_sha, c_sha) in seen_challenges):
                    continue
                seen_challenges.add((comp_dig, b_sha, c_sha))
                challenge_regressions += 1

    return {
        "challenge_regressions": challenge_regressions,
        "reopened_or_revoked": reopened_or_revoked,
    }


def _project_single_goal_in_snapshot(
    conn,
    snap_store: _ReadSnapshot,
    goal: dict[str, Any],
    tasks: list[dict[str, Any]],
    attempts: list[dict[str, Any]],
    *,
    accepted: bool,
    verified_at: float | None,
    allocated_learning_usd: float = 0.0,
    allocated_learning_exact_frac: Fraction | None = None,
    learning_cost_complete: bool = True,
) -> dict[str, Any]:
    gid = goal["goal_id"]
    repo_root = str(Path(goal["repo_root"]).resolve())
    classification = classify_task_family(goal, tasks)

    created_at_frac = _decimal_num_to_fraction(float(goal["created_at"]))
    if accepted and verified_at is not None:
        elapsed_frac: Fraction | None = max(
            Fraction(0),
            _decimal_num_to_fraction(float(verified_at)) - created_at_frac,
        )
        time_to_verified_sec: float | None = float(elapsed_frac)
        time_to_verified_exact: str | None = f"{elapsed_frac.numerator}/{elapsed_frac.denominator}"
    else:
        elapsed_frac = None
        time_to_verified_sec = None
        time_to_verified_exact = None

    has_attempts_tbl = _table_exists(conn, "attempts")
    att_cols = {r["name"] for r in conn.execute("PRAGMA table_info(attempts)")} if has_attempts_tbl else set()
    has_usage_source = "usage_source" in att_cols
    has_provider = "provider" in att_cols
    has_reserved_usd = "reserved_usd" in att_cols
    has_evidence_review = "evidence_review_json" in att_cols
    has_candidate_commit = "candidate_commit" in att_cols
    raw_attempts = (
        conn.execute(
            "SELECT attempt_id, status, actual_usd"
            + (", reserved_usd" if has_reserved_usd else "")
            + (", evidence_review_json" if has_evidence_review else "")
            + (", provider" if has_provider else "")
            + (", usage_source" if has_usage_source else "")
            + (", candidate_commit" if has_candidate_commit else "")
            + " FROM attempts WHERE goal_id=? ORDER BY rowid",
            (gid,),
        ).fetchall()
        if has_attempts_tbl
        else []
    )

    unknown_usage_attempts = 0
    repair_cycles = 0
    for r in raw_attempts:
        st = r["status"]
        if st in ("rejected", "failed", "timed_out"):
            repair_cycles += 1
        if st in ("reserved", "running") or r["actual_usd"] is None:
            unknown_usage_attempts += 1
        else:
            is_zero_oracle_verify = (
                has_provider
                and str(r["provider"] or "") == "oracle"
                and math.isfinite(float(r["actual_usd"]))
                and float(r["actual_usd"]) == 0.0
            )
            has_affirmative_source = (
                has_usage_source
                and learning.is_affirmative_measured_usage_source(r["usage_source"])
            )
            if not (is_zero_oracle_verify or has_affirmative_source):
                unknown_usage_attempts += 1

    human_interventions = (
        int(
            conn.execute(
                "SELECT COUNT(*) FROM human_approvals WHERE goal_id=? AND (status!='pending' OR decided_at IS NOT NULL)",
                (gid,),
            ).fetchone()[0]
        )
        if _table_exists(conn, "human_approvals")
        else 0
    )

    seen_attempt_ids = {
        str(r["attempt_id"]) for r in raw_attempts if r["attempt_id"] is not None
    }
    att_sha_by_aid: dict[str, str] = {}
    if has_candidate_commit:
        for r in raw_attempts:
            if r["attempt_id"] is not None and isinstance(r["candidate_commit"], str) and r["candidate_commit"].strip():
                att_sha_by_aid[str(r["attempt_id"])] = r["candidate_commit"].strip()
    orphaned_ref_attempt_ids: set[str] = set()
    orphaned_sha_by_aid: dict[str, str] = {}
    orphaned_event_spend_by_aid: dict[str, Fraction] = {}
    known_event_spend_by_aid: dict[str, Fraction] = {}
    anon_orphaned_event_count = 0
    anon_event_spend_by_sha: dict[str, Fraction] = {}
    max_unkeyed_anon_event_spend = Fraction(0)
    null_committed_event_attempts = 0
    invalid_event_spend_seen = False
    if isinstance(goal.get("final"), dict):
        fin_aid = goal["final"].get("attempt_id")
        if isinstance(fin_aid, str) and fin_aid and fin_aid not in seen_attempt_ids:
            orphaned_ref_attempt_ids.add(fin_aid)
            fin_rec = goal["final"].get("receipt")
            if isinstance(fin_rec, dict) and isinstance(fin_rec.get("candidate_commit"), str) and fin_rec["candidate_commit"].strip():
                orphaned_sha_by_aid[fin_aid] = fin_rec["candidate_commit"].strip()
    if _table_exists(conn, "checkpoints"):
        cp_cols = {r["name"] for r in conn.execute("PRAGMA table_info(checkpoints)")}
        if {"goal_id", "attempt_id"} <= cp_cols:
            has_cp_sha = "commit_sha" in cp_cols
            for cp_row in conn.execute(
                "SELECT attempt_id"
                + (", commit_sha" if has_cp_sha else "")
                + " FROM checkpoints WHERE goal_id=? AND attempt_id IS NOT NULL",
                (gid,),
            ).fetchall():
                cp_aid = str(cp_row["attempt_id"])
                if cp_aid and cp_aid not in seen_attempt_ids:
                    orphaned_ref_attempt_ids.add(cp_aid)
                    if has_cp_sha and isinstance(cp_row["commit_sha"], str) and cp_row["commit_sha"].strip():
                        orphaned_sha_by_aid.setdefault(cp_aid, cp_row["commit_sha"].strip())
    if _table_exists(conn, "events"):
        ev_cols_att = {str(c[1]) for c in conn.execute("PRAGMA table_info(events)").fetchall()}
        p_col_att = (
            "payload_json"
            if "payload_json" in ev_cols_att
            else ("payload" if "payload" in ev_cols_att else None)
        )
        if p_col_att is not None and {"goal_id", "kind"} <= ev_cols_att:
            for ev_arow in conn.execute(
                f"SELECT kind, {p_col_att} AS p FROM events WHERE goal_id=?",
                (gid,),
            ).fetchall():
                ek_s = str(ev_arow["kind"] or "")
                parsed_ok = True
                try:
                    ep_obj = json.loads(ev_arow["p"] or "{}")
                except (TypeError, ValueError):
                    ep_obj = None
                    parsed_ok = False
                is_att_kind = ek_s.startswith("attempt.")
                ev_aid_s = (
                    ep_obj.get("attempt_id").strip()
                    if (
                        isinstance(ep_obj, dict)
                        and isinstance(ep_obj.get("attempt_id"), str)
                        and ep_obj["attempt_id"].strip()
                    )
                    else ""
                )
                if not is_att_kind and (not ev_aid_s or ek_s == "human.approval_requested"):
                    continue
                if not parsed_ok or not isinstance(ep_obj, dict):
                    invalid_event_spend_seen = True
                    if ek_s == "attempt.committed":
                        null_committed_event_attempts += 1
                    if not ev_aid_s and is_att_kind:
                        anon_orphaned_event_count += 1
                    elif ev_aid_s and ev_aid_s not in seen_attempt_ids:
                        orphaned_ref_attempt_ids.add(ev_aid_s)
                    continue
                raw_ev_csha = ep_obj.get("candidate_commit")
                if not (isinstance(raw_ev_csha, str) and raw_ev_csha.strip()):
                    raw_ev_csha = ep_obj.get("commit_sha")
                ev_cand_sha = raw_ev_csha.strip() if isinstance(raw_ev_csha, str) and raw_ev_csha.strip() else ""
                ev_spend_frac = Fraction(0)
                if "actual_usd" in ep_obj:
                    raw_ev_act = ep_obj.get("actual_usd")
                    if raw_ev_act is None:
                        invalid_event_spend_seen = True
                        null_committed_event_attempts += 1
                    elif (
                        isinstance(raw_ev_act, bool)
                        or not isinstance(raw_ev_act, (int, float))
                        or not math.isfinite(float(raw_ev_act))
                        or float(raw_ev_act) < 0.0
                    ):
                        invalid_event_spend_seen = True
                        if ek_s == "attempt.committed":
                            null_committed_event_attempts += 1
                    elif float(raw_ev_act) > 0.0:
                        ev_spend_frac = _decimal_num_to_fraction(float(raw_ev_act))
                elif ek_s == "attempt.committed":
                    invalid_event_spend_seen = True
                    null_committed_event_attempts += 1
                if ev_aid_s:
                    if ev_aid_s not in seen_attempt_ids:
                        orphaned_ref_attempt_ids.add(ev_aid_s)
                        if ev_cand_sha:
                            orphaned_sha_by_aid.setdefault(ev_aid_s, ev_cand_sha)
                        if ev_spend_frac > orphaned_event_spend_by_aid.get(ev_aid_s, Fraction(0)):
                            orphaned_event_spend_by_aid[ev_aid_s] = ev_spend_frac
                    elif ev_spend_frac > known_event_spend_by_aid.get(ev_aid_s, Fraction(0)):
                        known_event_spend_by_aid[ev_aid_s] = ev_spend_frac
                elif is_att_kind:
                    anon_orphaned_event_count += 1
                    if ev_cand_sha:
                        if ev_spend_frac > anon_event_spend_by_sha.get(ev_cand_sha, Fraction(0)):
                            anon_event_spend_by_sha[ev_cand_sha] = ev_spend_frac
                    elif ev_spend_frac > max_unkeyed_anon_event_spend:
                        max_unkeyed_anon_event_spend = ev_spend_frac

    unknown_aux_settlements = 0
    unmeasured_released_aux_reserves = 0
    open_aux_reservations = 0
    settled_delivery_frac = Fraction(0)
    open_reserved_frac = Fraction(0)
    settled_delivery_usd = 0.0
    open_reserved_usd = 0.0
    goal_measured_aux_settle_count = 0
    event_spend_discrepancy_attempts = 0
    has_budget_ledger = _table_exists(conn, "budget_ledger")

    def _reconcile_anonymous_event_spend(
        surviving_exec_by_aid: dict[str, Fraction],
        orphaned_exec_by_aid: dict[str, Fraction],
    ) -> Fraction:
        if anon_orphaned_event_count == 0:
            return Fraction(0)
        known_sha_max_spend: dict[str, Fraction] = {}
        all_single_exec_spends: list[Fraction] = []
        for s_aid, s_sp in surviving_exec_by_aid.items():
            all_single_exec_spends.append(s_sp)
            s_sha = att_sha_by_aid.get(s_aid, "")
            if s_sha and s_sp > known_sha_max_spend.get(s_sha, Fraction(0)):
                known_sha_max_spend[s_sha] = s_sp
        unkeyed_orphan_spends: list[Fraction] = []
        for o_aid, o_sp in orphaned_exec_by_aid.items():
            all_single_exec_spends.append(o_sp)
            o_sha = orphaned_sha_by_aid.get(o_aid, "")
            if o_sha:
                if o_sp > known_sha_max_spend.get(o_sha, Fraction(0)):
                    known_sha_max_spend[o_sha] = o_sp
            else:
                unkeyed_orphan_spends.append(o_sp)
        unkeyed_orphan_spends.sort(reverse=True)
        extra_anon_frac = Fraction(0)
        for a_sha, a_sp in sorted(anon_event_spend_by_sha.items(), key=lambda kv: kv[1], reverse=True):
            if a_sha in known_sha_max_spend:
                prev_sp = known_sha_max_spend[a_sha]
                if a_sp > prev_sp:
                    extra_anon_frac += a_sp - prev_sp
                    all_single_exec_spends.append(a_sp)
            elif unkeyed_orphan_spends:
                matched_o_sp = unkeyed_orphan_spends.pop(0)
                if a_sp > matched_o_sp:
                    extra_anon_frac += a_sp - matched_o_sp
                    all_single_exec_spends.append(a_sp)
            else:
                extra_anon_frac += a_sp
                all_single_exec_spends.append(a_sp)
        if max_unkeyed_anon_event_spend > 0:
            max_single_exec = max(all_single_exec_spends, default=Fraction(0))
            if max_unkeyed_anon_event_spend > max_single_exec:
                extra_anon_frac += max_unkeyed_anon_event_spend - max_single_exec
        return extra_anon_frac
    ledger_reconstruction_complete = bool(
        has_attempts_tbl
        and not orphaned_ref_attempt_ids
        and anon_orphaned_event_count == 0
        and not invalid_event_spend_seen
    )
    if has_budget_ledger:
        # Compute strictly goal-local ledger totals in exact rational arithmetic without premature 8-decimal truncation!
        aux_positive_settle_frac = Fraction(0)
        for s_row in conn.execute(
            "SELECT attempt_id, entry_type, amount_usd FROM budget_ledger WHERE goal_id=? AND entry_type IN ('settle', 'adjust')",
            (gid,),
        ).fetchall():
            raw_s = s_row["amount_usd"]
            if (
                raw_s is None
                or isinstance(raw_s, bool)
                or not isinstance(raw_s, (int, float))
            ):
                ledger_reconstruction_complete = False
                continue
            s_val = float(raw_s)
            if not math.isfinite(s_val) or (s_row["entry_type"] == "settle" and s_val < 0.0):
                ledger_reconstruction_complete = False
                continue
            if s_row["entry_type"] == "adjust":
                # Manual/external `adjust` rows lack measured usage provenance and must never offset
                # verified attempt or auxiliary spend floors into synthetic cost savings!
                ledger_reconstruction_complete = False
                if s_val > 0.0:
                    settled_delivery_frac += _decimal_num_to_fraction(s_val)
                continue
            s_frac = _decimal_num_to_fraction(s_val)
            settled_delivery_frac += s_frac
            if s_row["attempt_id"] is None and s_frac > 0:
                aux_positive_settle_frac += s_frac
        if settled_delivery_frac < 0:
            ledger_reconstruction_complete = False
            settled_delivery_frac = Fraction(0)
        att_res_seen: set[str] = set()
        att_res_eids_by_aid: dict[str, set[str]] = {}
        att_res_sum_by_aid: dict[str, Fraction] = {}
        att_rel_sum_by_aid: dict[str, Fraction] = {}
        aux_res_amt_by_eid: dict[str, Fraction] = {}
        aux_res_note_by_eid: dict[str, str | None] = {}
        aux_rel_rows: list[tuple[str | None, Fraction]] = []
        for r_row in conn.execute(
            "SELECT entry_id, attempt_id, entry_type, amount_usd, note FROM budget_ledger WHERE goal_id=? AND entry_type IN ('reserve', 'release')",
            (gid,),
        ).fetchall():
            raw_r = r_row["amount_usd"]
            if (
                raw_r is None
                or isinstance(raw_r, bool)
                or not isinstance(raw_r, (int, float))
            ):
                ledger_reconstruction_complete = False
                continue
            r_val = float(raw_r)
            if (
                not math.isfinite(r_val)
                or (r_row["entry_type"] == "reserve" and r_val < 0.0)
                or (r_row["entry_type"] == "release" and r_val > 0.0)
            ):
                ledger_reconstruction_complete = False
                continue
            r_frac = _decimal_num_to_fraction(r_val)
            r_aid = r_row["attempt_id"]
            if r_aid is not None:
                aid_r_s = str(r_aid)
                if not aid_r_s:
                    ledger_reconstruction_complete = False
                    continue
                if r_row["entry_type"] == "reserve":
                    att_r_eid = r_row["entry_id"]
                    if not isinstance(att_r_eid, str) or not att_r_eid:
                        ledger_reconstruction_complete = False
                    else:
                        att_res_eids_by_aid.setdefault(aid_r_s, set()).add(att_r_eid)
                    att_res_seen.add(aid_r_s)
                    att_res_sum_by_aid[aid_r_s] = att_res_sum_by_aid.get(aid_r_s, Fraction(0)) + r_frac
                else:
                    att_rel_note = r_row["note"]
                    if isinstance(att_rel_note, str) and att_rel_note.startswith("release:"):
                        att_rel_target = att_rel_note[len("release:") :]
                        if not att_rel_target or att_rel_target not in att_res_eids_by_aid.get(aid_r_s, set()):
                            ledger_reconstruction_complete = False
                    att_rel_sum_by_aid[aid_r_s] = att_rel_sum_by_aid.get(aid_r_s, Fraction(0)) + r_frac
            else:
                if r_row["entry_type"] == "reserve":
                    r_eid = r_row["entry_id"]
                    if not isinstance(r_eid, str) or not r_eid or r_eid in aux_res_amt_by_eid:
                        ledger_reconstruction_complete = False
                        continue
                    aux_res_amt_by_eid[r_eid] = r_frac
                    aux_res_note_by_eid[r_eid] = r_row["note"] if isinstance(r_row["note"], str) else None
                else:
                    aux_rel_rows.append((r_row["note"] if isinstance(r_row["note"], str) else None, r_frac))

        for aid_r_s in att_res_seen | set(att_rel_sum_by_aid):
            if aid_r_s not in att_res_seen:
                ledger_reconstruction_complete = False
            net_att_r = att_res_sum_by_aid.get(aid_r_s, Fraction(0)) + att_rel_sum_by_aid.get(aid_r_s, Fraction(0))
            if net_att_r < -Fraction(1, 10**9):
                ledger_reconstruction_complete = False
            elif net_att_r > Fraction(1, 10**9):
                open_reserved_frac += net_att_r

        aux_rel_sum_by_eid: dict[str, Fraction] = {}
        aux_rel_cnt_by_eid: dict[str, int] = {}
        for rel_note, rel_frac in aux_rel_rows:
            if not isinstance(rel_note, str) or not rel_note.startswith("release:"):
                ledger_reconstruction_complete = False
                continue
            target_eid = rel_note[len("release:") :]
            if not target_eid or target_eid not in aux_res_amt_by_eid:
                ledger_reconstruction_complete = False
                continue
            aux_rel_sum_by_eid[target_eid] = aux_rel_sum_by_eid.get(target_eid, Fraction(0)) + rel_frac
            aux_rel_cnt_by_eid[target_eid] = aux_rel_cnt_by_eid.get(target_eid, 0) + 1

        for aux_eid, aux_res_frac in aux_res_amt_by_eid.items():
            rel_cnt_aux = aux_rel_cnt_by_eid.get(aux_eid, 0)
            net_aux_r = aux_res_frac + aux_rel_sum_by_eid.get(aux_eid, Fraction(0))
            if rel_cnt_aux == 0:
                open_aux_reservations += 1
                if net_aux_r > Fraction(1, 10**9):
                    open_reserved_frac += net_aux_r
            else:
                if net_aux_r < -Fraction(1, 10**9):
                    ledger_reconstruction_complete = False
                elif net_aux_r > Fraction(1, 10**9):
                    open_aux_reservations += 1
                    open_reserved_frac += net_aux_r
                    ledger_reconstruction_complete = False

        settled_delivery_usd = float(settled_delivery_frac)
        open_reserved_usd = float(open_reserved_frac)
        unknown_aux_settlements = int(
            conn.execute(
                "SELECT COUNT(*) FROM budget_ledger WHERE goal_id=? AND entry_type='adjust'",
                (gid,),
            ).fetchone()[0]
        )
        aux_settle_rows_all = conn.execute(
            "SELECT amount_usd, note FROM budget_ledger WHERE goal_id=? AND attempt_id IS NULL AND entry_type='settle'",
            (gid,),
        ).fetchall()
        aux_res_bind_total_by_rid: dict[str, int] = {}
        for as_all in aux_settle_rows_all:
            n_all = as_all["note"]
            if not isinstance(n_all, str):
                continue
            n_all_low = n_all.strip().lower()
            for sfx_low in (":measured", ":estimated"):
                if n_all_low.endswith(sfx_low):
                    b_low = n_all_low[: -len(sfx_low)]
                    if b_low.startswith("res="):
                        r_low = n_all.strip()[: -len(sfx_low)][len("res=") :]
                    elif ":res=" in b_low:
                        idx_r = b_low.rfind(":res=")
                        r_low = n_all.strip()[: -len(sfx_low)][idx_r + len(":res=") :]
                    else:
                        r_low = ""
                    if r_low and ":" not in r_low:
                        aux_res_bind_total_by_rid[r_low] = aux_res_bind_total_by_rid.get(r_low, 0) + 1
                    break

        measured_settle_prefix_by_rid: dict[str, str] = {}
        goal_measured_aux_settle_count = 0
        for aux_s_row in aux_settle_rows_all:
            s_note = aux_s_row["note"]
            raw_s_amt = aux_s_row["amount_usd"]
            s_amt_pos = (
                raw_s_amt is not None
                and not isinstance(raw_s_amt, bool)
                and isinstance(raw_s_amt, (int, float))
                and math.isfinite(float(raw_s_amt))
                and float(raw_s_amt) > 0.0
            )
            if not isinstance(s_note, str):
                unknown_aux_settlements += 1
                ledger_reconstruction_complete = False
                continue
            if s_note == "measured":
                if s_amt_pos:
                    goal_measured_aux_settle_count += 1
                continue
            if not s_note.endswith(":measured"):
                unknown_aux_settlements += 1
                ledger_reconstruction_complete = False
                continue
            body_no_meas = s_note[: -len(":measured")]
            body_low = body_no_meas.strip().lower()
            has_ci_res_marker = body_low.startswith("res=") or ":res=" in body_low
            has_res_marker = body_no_meas.startswith("res=") or ":res=" in body_no_meas

            def _has_suspect_aux_note_segment(txt_seg: str) -> bool:
                for raw_tok in txt_seg.split(":"):
                    tok_l = raw_tok.strip().lower()
                    if (
                        tok_l in ("estimated", "measured", "unknown", "unmeasured", "reserved")
                        or tok_l.startswith("reconcile_delta")
                        or tok_l.startswith("reclaimed")
                        or tok_l.startswith("reserved amount")
                        or "cost unknown" in tok_l
                    ):
                        return True
                return False

            if (
                not body_low
                or body_low.startswith("reconcile_delta:")
                or ":reconcile_delta:" in body_low
                or body_low.startswith("reclaimed:")
                or ":reclaimed:" in body_low
                or body_low == "estimated"
                or body_low.endswith(":estimated")
                or "cost unknown" in body_low
                or body_low.startswith("reserved amount")
                or _has_suspect_aux_note_segment(body_no_meas)
                or (has_ci_res_marker and not has_res_marker)
            ):
                unknown_aux_settlements += 1
                ledger_reconstruction_complete = False
                continue
            if has_res_marker:
                if body_no_meas.startswith("res="):
                    s_prefix = ""
                    bound_rid = body_no_meas[len("res=") :]
                else:
                    s_prefix, _, bound_rid = body_no_meas.rpartition(":res=")
                s_prefix_low = s_prefix.lower()
                if (
                    not bound_rid
                    or ":" in bound_rid
                    or s_prefix_low.startswith("res=")
                    or ":res=" in s_prefix_low
                    or (s_prefix and _has_suspect_aux_note_segment(s_prefix))
                    or bound_rid not in aux_res_amt_by_eid
                    or aux_rel_cnt_by_eid.get(bound_rid, 0) == 0
                    or abs(aux_res_amt_by_eid[bound_rid] + aux_rel_sum_by_eid.get(bound_rid, Fraction(0)))
                    > Fraction(1, 10**9)
                    or bound_rid in measured_settle_prefix_by_rid
                    or aux_res_bind_total_by_rid.get(bound_rid, 0) != 1
                ):
                    unknown_aux_settlements += 1
                    ledger_reconstruction_complete = False
                    continue
                measured_settle_prefix_by_rid[bound_rid] = s_prefix
            if s_amt_pos:
                goal_measured_aux_settle_count += 1

        unmeasured_released_aux_reserves = sum(
            1
            for aux_eid, aux_note_v in aux_res_note_by_eid.items()
            if not (isinstance(aux_note_v, str) and aux_note_v.endswith(":pre_dispatch"))
            and aux_rel_cnt_by_eid.get(aux_eid, 0) > 0
            and aux_eid not in measured_settle_prefix_by_rid
        )
        # Reconcile attempt/auxiliary evidence against budget_ledger coverage even when the table exists
        # (e.g. after KapiStore initialization auto-recreates a missing/dropped budget_ledger table).
        att_ledger_rows = conn.execute(
            """SELECT attempt_id, entry_type, amount_usd, note
               FROM budget_ledger
               WHERE goal_id=? AND attempt_id IS NOT NULL""",
            (gid,),
        ).fetchall()
        att_ledger_counts: dict[str, int] = {}
        att_ledger_settled_fracs: dict[str, Fraction] = {}
        for lr in att_ledger_rows:
            aid_s = str(lr["attempt_id"])
            att_ledger_counts[aid_s] = att_ledger_counts.get(aid_s, 0) + 1
            lr_note = lr["note"]
            if isinstance(lr_note, str):
                lr_n_s = lr_note.strip()
                lr_n_low = lr_n_s.lower()
                if (
                    lr_n_low.startswith("res=")
                    or ":res=" in lr_n_low
                    or lr_n_s == ":measured"
                    or (lr_n_low.endswith(":measured") and not lr_n_s.endswith(":measured"))
                    or lr_n_low == "estimated"
                    or lr_n_low.endswith(":estimated")
                    or "cost unknown" in lr_n_low
                    or lr_n_low.startswith("reserved amount")
                    or lr_n_low.startswith("reclaimed:")
                    or ":reclaimed:" in lr_n_low
                    or lr_n_low.startswith("reconcile_delta:")
                    or ":reconcile_delta:" in lr_n_low
                ):
                    ledger_reconstruction_complete = False
            raw_lamt = lr["amount_usd"]
            if (
                raw_lamt is None
                or isinstance(raw_lamt, bool)
                or not isinstance(raw_lamt, (int, float))
                or not math.isfinite(float(raw_lamt))
            ):
                ledger_reconstruction_complete = False
                continue
            if lr["entry_type"] == "adjust":
                ledger_reconstruction_complete = False
                lv_adj = float(raw_lamt)
                if lv_adj > 0.0:
                    att_ledger_settled_fracs[aid_s] = (
                        att_ledger_settled_fracs.get(aid_s, Fraction(0))
                        + _decimal_num_to_fraction(lv_adj)
                    )
                continue
            if lr["entry_type"] == "settle":
                lv = float(raw_lamt)
                if lv < 0.0:
                    ledger_reconstruction_complete = False
                    continue
                att_ledger_settled_fracs[aid_s] = (
                    att_ledger_settled_fracs.get(aid_s, Fraction(0))
                    + _decimal_num_to_fraction(lv)
                )
        for aid_s in att_ledger_counts:
            if aid_s not in seen_attempt_ids:
                orphaned_ref_attempt_ids.add(aid_s)
                ledger_reconstruction_complete = False
        aux_ledger_count = int(
            conn.execute(
                "SELECT COUNT(*) FROM budget_ledger WHERE goal_id=? AND attempt_id IS NULL",
                (gid,),
            ).fetchone()[0]
        )
        orphaned_effective_by_aid: dict[str, Fraction] = {
            o_aid: max(Fraction(0), att_ledger_settled_fracs.get(o_aid, Fraction(0)))
            for o_aid in orphaned_ref_attempt_ids
        }
        for o_aid, o_frac in orphaned_event_spend_by_aid.items():
            led_o_pos = max(Fraction(0), att_ledger_settled_fracs.get(o_aid, Fraction(0)))
            if o_frac > led_o_pos + Fraction(1, 10**9):
                settled_delivery_frac += o_frac - led_o_pos
                settled_delivery_usd = float(settled_delivery_frac)
                orphaned_effective_by_aid[o_aid] = o_frac
            else:
                orphaned_effective_by_aid[o_aid] = led_o_pos
        surviving_effective_by_aid: dict[str, Fraction] = {}
        for r in raw_attempts:
            aid_key = str(r["attempt_id"])
            led_count = att_ledger_counts.get(aid_key, 0)
            led_settled_frac = att_ledger_settled_fracs.get(aid_key, Fraction(0))
            if has_reserved_usd and r["reserved_usd"] is not None:
                res_val = float(r["reserved_usd"])
                if (
                    not math.isfinite(res_val)
                    or res_val < 0.0
                    or (
                        res_val > EPS
                        and (
                            led_count == 0
                            or aid_key not in att_res_seen
                            or att_res_sum_by_aid.get(aid_key, Fraction(0)) + Fraction(1, 10**6)
                            < _decimal_num_to_fraction(res_val)
                        )
                    )
                ):
                    ledger_reconstruction_complete = False
            if has_evidence_review and r["evidence_review_json"] is not None:
                er_tag = f"evidence_review:{r['attempt_id']}"
                has_er_triad = any(
                    (aux_note_v in (er_tag, f"{er_tag}:pre_dispatch"))
                    and aux_rel_cnt_by_eid.get(aux_eid, 0) > 0
                    and aux_eid in measured_settle_prefix_by_rid
                    and (
                        measured_settle_prefix_by_rid[aux_eid] == er_tag
                        or measured_settle_prefix_by_rid[aux_eid].endswith(f":{er_tag}")
                    )
                    for aux_eid, aux_note_v in aux_res_note_by_eid.items()
                )
                if not has_er_triad:
                    ledger_reconstruction_complete = False
            raw_act = r["actual_usd"]
            led_pos_frac = max(Fraction(0), led_settled_frac)
            recorded_att_frac = led_pos_frac
            if raw_act is not None:
                act_val = float(raw_act)
                if not math.isfinite(act_val) or act_val < 0.0:
                    ledger_reconstruction_complete = False
                else:
                    act_frac = _decimal_num_to_fraction(act_val)
                    if act_frac > led_pos_frac + Fraction(1, 10**9):
                        settled_delivery_frac += act_frac - led_pos_frac
                        settled_delivery_usd = float(settled_delivery_frac)
                        ledger_reconstruction_complete = False
                        recorded_att_frac = act_frac
                    elif led_pos_frac > act_frac + Fraction(1, 10**6):
                        ledger_reconstruction_complete = False
            ev_known_frac = known_event_spend_by_aid.get(aid_key, Fraction(0))
            if ev_known_frac > recorded_att_frac + Fraction(1, 10**9):
                settled_delivery_frac += ev_known_frac - recorded_att_frac
                settled_delivery_usd = float(settled_delivery_frac)
                ledger_reconstruction_complete = False
                event_spend_discrepancy_attempts += 1
                recorded_att_frac = ev_known_frac
            surviving_effective_by_aid[aid_key] = recorded_att_frac
        anon_extra_frac = Fraction(0)
        if anon_orphaned_event_count > 0:
            anon_extra_frac = _reconcile_anonymous_event_spend(
                surviving_effective_by_aid, orphaned_effective_by_aid
            )
            if anon_extra_frac > 0:
                settled_delivery_frac += anon_extra_frac
                settled_delivery_usd = float(settled_delivery_frac)
        min_certified_delivery_frac = (
            aux_positive_settle_frac
            + sum(surviving_effective_by_aid.values(), Fraction(0))
            + sum(orphaned_effective_by_aid.values(), Fraction(0))
            + anon_extra_frac
        )
        if settled_delivery_frac < min_certified_delivery_frac:
            settled_delivery_frac = min_certified_delivery_frac
            settled_delivery_usd = float(settled_delivery_frac)
        if _table_exists(conn, "events"):
            ev_cols_rep = {str(c[1]) for c in conn.execute("PRAGMA table_info(events)").fetchall()}
            p_col_rep = (
                "payload_json"
                if "payload_json" in ev_cols_rep
                else ("payload" if "payload" in ev_cols_rep else None)
            )
            ev_rep_rows = (
                conn.execute(
                    f"SELECT {p_col_rep} AS payload_json FROM events WHERE goal_id=? AND kind IN ('goal.replanned', 'goal.replan_reclaimed')",
                    (gid,),
                ).fetchall()
                if (p_col_rep is not None and {"goal_id", "kind"} <= ev_cols_rep)
                else []
            )
            for ev_row in ev_rep_rows:
                try:
                    ev_payload = json.loads(ev_row["payload_json"] or "{}")
                except ValueError:
                    ev_payload = {}
                rid = ev_payload.get("reservation_id") if isinstance(ev_payload, dict) else None
                if isinstance(rid, str) and rid:
                    has_rid = conn.execute(
                        "SELECT 1 FROM budget_ledger WHERE goal_id=? AND entry_id=? LIMIT 1",
                        (gid, rid),
                    ).fetchone()
                    if has_rid is None:
                        ledger_reconstruction_complete = False
                elif aux_ledger_count == 0:
                    ledger_reconstruction_complete = False
        if _table_exists(conn, "human_approvals"):
            ha_cols = {r["name"] for r in conn.execute("PRAGMA table_info(human_approvals)")}
            if "kind" in ha_cols and "details_json" in ha_cols:
                for ha_row in conn.execute(
                    "SELECT details_json FROM human_approvals WHERE goal_id=? AND kind='budget_increase'",
                    (gid,),
                ).fetchall():
                    try:
                        ha_details = json.loads(ha_row["details_json"] or "{}")
                    except ValueError:
                        ha_details = {}
                    if isinstance(ha_details, dict):
                        ha_rid = ha_details.get("reservation_id")
                        ha_aid = ha_details.get("attempt_id")
                        foreign_series_owner = False
                        if isinstance(ha_rid, str) and ha_rid:
                            res_owners = [
                                str(orow["goal_id"])
                                for orow in conn.execute(
                                    "SELECT DISTINCT goal_id FROM budget_ledger WHERE entry_id=?",
                                    (ha_rid,),
                                ).fetchall()
                                if orow["goal_id"]
                            ]
                            if gid not in res_owners:
                                if res_owners and all(_goals_share_series(conn, gid, og) for og in res_owners):
                                    foreign_series_owner = True
                                else:
                                    ledger_reconstruction_complete = False
                        elif isinstance(ha_aid, str) and ha_aid and _table_exists(conn, "attempts"):
                            att_orow = conn.execute(
                                "SELECT goal_id FROM attempts WHERE attempt_id=? LIMIT 1",
                                (ha_aid,),
                            ).fetchone()
                            if (
                                att_orow is not None
                                and att_orow["goal_id"]
                                and str(att_orow["goal_id"]) != gid
                                and _goals_share_series(conn, gid, str(att_orow["goal_id"]))
                            ):
                                foreign_series_owner = True
                        ha_settled = ha_details.get("settled_usd")
                        if (
                            not foreign_series_owner
                            and isinstance(ha_settled, (int, float))
                            and not isinstance(ha_settled, bool)
                            and math.isfinite(float(ha_settled))
                            and float(ha_settled) >= 0.0
                        ):
                            ha_frac = _decimal_num_to_fraction(float(ha_settled))
                            if ha_frac > settled_delivery_frac + Fraction(1, 10**9):
                                settled_delivery_frac = ha_frac
                                settled_delivery_usd = float(settled_delivery_frac)
                                ledger_reconstruction_complete = False
    else:
        fallback_attempt_frac = Fraction(0)
        surviving_no_ledger_by_aid: dict[str, Fraction] = {}
        has_paid_or_non_zero_activity = bool(
            goal["phase"] == "paused_budget" or human_interventions > 0
        )
        for r in raw_attempts:
            aid_key = str(r["attempt_id"])
            ev_k_frac = known_event_spend_by_aid.get(aid_key, Fraction(0))
            raw_act = r["actual_usd"]
            if raw_act is None:
                has_paid_or_non_zero_activity = True
                surviving_no_ledger_by_aid[aid_key] = ev_k_frac
                if ev_k_frac > 0:
                    fallback_attempt_frac += ev_k_frac
                continue
            val = float(raw_act)
            if not math.isfinite(val) or val < 0.0:
                has_paid_or_non_zero_activity = True
                surviving_no_ledger_by_aid[aid_key] = ev_k_frac
                if ev_k_frac > 0:
                    fallback_attempt_frac += ev_k_frac
                continue
            act_f = _decimal_num_to_fraction(val) if val > 0.0 else Fraction(0)
            if ev_k_frac > act_f + Fraction(1, 10**9):
                event_spend_discrepancy_attempts += 1
                act_f = ev_k_frac
            surviving_no_ledger_by_aid[aid_key] = act_f
            if act_f > 0:
                fallback_attempt_frac += act_f
                has_paid_or_non_zero_activity = True
        orphaned_no_ledger_by_aid: dict[str, Fraction] = {
            o_aid: orphaned_event_spend_by_aid.get(o_aid, Fraction(0))
            for o_aid in (orphaned_ref_attempt_ids | set(orphaned_event_spend_by_aid))
        }
        base_no_ledger_frac = max(
            Fraction(0),
            fallback_attempt_frac + sum(orphaned_no_ledger_by_aid.values(), Fraction(0)),
        )
        if anon_orphaned_event_count > 0:
            base_no_ledger_frac += _reconcile_anonymous_event_spend(
                surviving_no_ledger_by_aid, orphaned_no_ledger_by_aid
            )
            has_paid_or_non_zero_activity = True
        settled_delivery_frac = base_no_ledger_frac
        settled_delivery_usd = float(settled_delivery_frac)
        ledger_reconstruction_complete = bool(
            ledger_reconstruction_complete
            and has_attempts_tbl
            and not has_paid_or_non_zero_activity
        )

    if (
        orphaned_ref_attempt_ids
        or anon_orphaned_event_count > 0
        or event_spend_discrepancy_attempts > 0
        or null_committed_event_attempts > 0
        or invalid_event_spend_seen
    ):
        extra_ev_unknown = (
            len(orphaned_ref_attempt_ids)
            + anon_orphaned_event_count
            + event_spend_discrepancy_attempts
            + null_committed_event_attempts
        )
        unknown_usage_attempts += extra_ev_unknown if extra_ev_unknown > 0 else 1
        ledger_reconstruction_complete = False
    if not has_attempts_tbl:
        if unknown_usage_attempts == 0:
            unknown_usage_attempts += 1
        ledger_reconstruction_complete = False
    if (accepted or goal["phase"] == "verified") and len(raw_attempts) == 0 and goal_measured_aux_settle_count == 0:
        if unknown_usage_attempts == 0:
            unknown_usage_attempts += 1
        ledger_reconstruction_complete = False

    cost_complete = (
        ledger_reconstruction_complete
        and open_reserved_usd <= EPS
        and open_aux_reservations == 0
        and unknown_usage_attempts == 0
        and unknown_aux_settlements == 0
        and unmeasured_released_aux_reserves == 0
        and learning_cost_complete
        and math.isfinite(settled_delivery_usd)
        and settled_delivery_usd >= 0.0
    )

    alloc_exact_frac = (
        allocated_learning_exact_frac
        if allocated_learning_exact_frac is not None
        else _decimal_num_to_fraction(float(allocated_learning_usd))
    )
    alloc = float(alloc_exact_frac)
    effective_cost_usd = float(settled_delivery_frac + alloc_exact_frac) if cost_complete else None
    usage_meta = _goal_learning_usage(conn, repo_root, gid)
    stability_meta = _goal_challenge_and_reopen(conn, repo_root, goal)

    eligible_completed = goal["phase"] in ("verified", "aborted") or (
        goal["phase"] in ("needs_human", "paused_budget") and len(raw_attempts) > 0
    )
    required_complete = (
        bool(gid and repo_root)
        and (not accepted or time_to_verified_sec is not None)
        and math.isfinite(settled_delivery_usd)
    )

    return {
        "schema": 1,
        "goal_id": gid,
        "repo_root": repo_root,
        "phase": goal["phase"],
        "generator_profile": goal["generator_profile"],
        "verifier_profile": goal["verifier_profile"],
        "profile_hash": goal.get("profile_hash") or "",
        **classification,
        "accepted": accepted,
        "first_pass_accepted": bool(accepted and repair_cycles == 0 and human_interventions == 0),
        "time_to_verified_sec": time_to_verified_sec,
        "time_to_verified_exact": time_to_verified_exact,
        "attempt_count": len(raw_attempts),
        "repair_cycles": repair_cycles,
        "human_interventions": human_interventions,
        "settled_delivery_usd": settled_delivery_usd,
        "settled_delivery_exact": f"{settled_delivery_frac.numerator}/{settled_delivery_frac.denominator}",
        "open_reserved_usd": open_reserved_usd,
        "unknown_usage_attempts": unknown_usage_attempts,
        "allocated_learning_usd": alloc,
        "allocated_learning_exact": f"{alloc_exact_frac.numerator}/{alloc_exact_frac.denominator}",
        "cost_complete": cost_complete,
        "effective_cost_usd": effective_cost_usd,
        "savings_eligible": bool(accepted and cost_complete),
        **stability_meta,
        **usage_meta,
        "eligible_completed": eligible_completed,
        "outcome_fields_complete": required_complete,
    }


def _collect_repo_records_in_conn(conn, repo_root: str) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    snap_store = _ReadSnapshot(conn)
    learn_spend = _project_learning_spend(conn, repo_root)
    goal_ids = (
        [
            r["goal_id"]
            for r in conn.execute(
                "SELECT goal_id FROM goals WHERE repo_root=? ORDER BY created_at, goal_id",
                (repo_root,),
            ).fetchall()
        ]
        if _table_exists(conn, "goals")
        else []
    )
    loaded_bundles: list[tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]], bool, float | None]] = []
    accepted_count = 0
    has_tasks_tbl = _table_exists(conn, "tasks")
    has_attempts_tbl = _table_exists(conn, "attempts")
    for gid in goal_ids:
        g = snap_store.get_goal(gid)
        tasks = snap_store.list_tasks(gid) if has_tasks_tbl else []
        attempts = snap_store.list_attempts(gid) if has_attempts_tbl else []
        acc, v_at = _goal_is_accepted(conn, g, tasks, attempts)
        if acc:
            accepted_count += 1
        loaded_bundles.append((g, tasks, attempts, acc, v_at))

    exact_learn_total_frac = learn_spend.get(
        "settled_learning_exact_frac",
        _decimal_num_to_fraction(learn_spend["settled_learning_usd"]),
    )
    total_learning_units = int((exact_learn_total_frac * _USD_UNIT_SCALE) // 1)
    sub_unit_rem_frac = exact_learn_total_frac - Fraction(total_learning_units, _USD_UNIT_SCALE)
    base_units, rem_units = (
        divmod(total_learning_units, accepted_count) if accepted_count > 0 else (0, 0)
    )
    records: list[dict[str, Any]] = []
    acc_idx = 0
    for g, tasks, attempts, acc, v_at in loaded_bundles:
        if acc:
            goal_units = base_units + (1 if acc_idx < rem_units else 0)
            goal_alloc_frac = Fraction(goal_units, _USD_UNIT_SCALE) + (
                sub_unit_rem_frac if acc_idx == 0 else Fraction(0)
            )
            goal_alloc = float(goal_alloc_frac)
            acc_idx += 1
        else:
            goal_alloc_frac = Fraction(0)
            goal_alloc = 0.0
        records.append(
            _project_single_goal_in_snapshot(
                conn,
                snap_store,
                g,
                tasks,
                attempts,
                accepted=acc,
                verified_at=v_at,
                allocated_learning_usd=goal_alloc,
                allocated_learning_exact_frac=goal_alloc_frac,
                learning_cost_complete=learn_spend["learning_cost_complete"],
            )
        )
    return records, learn_spend


def project_goal_outcome(store: KapiStore, goal_id: str) -> dict[str, Any]:
    """Project one comparable outcome record inside a single read snapshot."""
    with store._ro() as conn:
        if not conn.in_transaction:
            conn.execute("BEGIN")
        snap_store = _ReadSnapshot(conn)
        target_goal = snap_store.get_goal(goal_id)
        repo_root = str(Path(target_goal["repo_root"]).resolve())
        records, _ = _collect_repo_records_in_conn(conn, repo_root)
    for rec in records:
        if rec["goal_id"] == goal_id:
            return rec
    raise LookupError(f"goal outcome not found: {goal_id}")


def _validate_and_collect_goal_identities(records: list[dict[str, Any]]) -> set[tuple[str, str]]:
    has_gid_count = 0
    has_repo_count = 0
    seen_pairs: set[tuple[str, str]] = set()
    seen_gids: set[str] = set()
    for r in records:
        if not isinstance(r, dict):
            raise ValueError("invalid_outcome_record")
        raw_gid = r.get("goal_id") if "goal_id" in r else None
        raw_repo = r.get("repo_root") if "repo_root" in r else None
        if "goal_id" in r and raw_gid is not None:
            if type(raw_gid) is not str or not raw_gid.strip():
                raise ValueError("invalid_goal_id")
        if "repo_root" in r and raw_repo is not None:
            if type(raw_repo) is not str or not raw_repo.strip():
                raise ValueError("invalid_repo_root")
        if raw_gid is not None:
            has_gid_count += 1
            gid_s = raw_gid.strip()
            if raw_repo is not None:
                has_repo_count += 1
                repo_s = str(Path(raw_repo.strip()).resolve())
            else:
                repo_s = ""
            pair = (repo_s, gid_s)
            if (
                pair in seen_pairs
                or (not repo_s and gid_s in seen_gids)
                or (repo_s and ("", gid_s) in seen_pairs)
            ):
                raise ValueError("duplicate_goal_record")
            seen_pairs.add(pair)
            seen_gids.add(gid_s)
        elif raw_repo is not None:
            raise ValueError("invalid_goal_id")
    if 0 < has_gid_count < len(records):
        raise ValueError("invalid_goal_id")
    if 0 < has_repo_count < has_gid_count:
        raise ValueError("invalid_repo_root")
    return seen_pairs


def _summarize_outcomes_with_exact(
    records: list[dict[str, Any]],
    *,
    total_learning_overhead_usd: float | None = None,
    _exact_learning_overhead_frac: Fraction | None = None,
    learning_cost_complete: bool = True,
    require_learning_allocation: bool = False,
) -> tuple[dict[str, Any], dict[str, Fraction | None]]:
    _validate_and_collect_goal_identities(records)
    for r in records:
        if not isinstance(r, dict):
            raise ValueError("invalid_outcome_record")
        _validate_record_bool_fields(r)
        if "repair_cycles" in r:
            _require_nonneg_plain_int(r["repair_cycles"], err_code="invalid_repair_cycles")
        if "human_interventions" in r:
            _require_nonneg_plain_int(r["human_interventions"], err_code="invalid_human_interventions")
        if "challenge_regressions" in r:
            _require_nonneg_plain_int(r["challenge_regressions"], err_code="invalid_challenge_regressions")
        for opt_int_key in (
            "unknown_usage_attempts",
            "open_aux_reservations",
            "unknown_aux_settlements",
            "unmeasured_released_aux_reserves",
        ):
            if opt_int_key in r:
                _require_nonneg_plain_int(r[opt_int_key], err_code=f"invalid_{opt_int_key}")
        if "open_reserved_usd" in r:
            _require_nonneg_finite_number(
                r["open_reserved_usd"], max_val=10**12, err_code="invalid_open_reserved_usd"
            )
        if r.get("accepted") is True and r.get("eligible_completed") is not True:
            raise ValueError("invalid_record_state: accepted_requires_eligible_completed")
        if r.get("first_pass_accepted") is True and (
            r.get("accepted") is not True
            or r.get("repair_cycles", 0) > 0
            or r.get("human_interventions", 0) > 0
        ):
            raise ValueError("invalid_record_state: contradictory_first_pass_accepted")
        if (
            r.get("first_pass_accepted") is False
            and r.get("accepted") is True
            and "repair_cycles" in r
            and "human_interventions" in r
            and r["repair_cycles"] == 0
            and r["human_interventions"] == 0
        ):
            raise ValueError("invalid_record_state: contradictory_first_pass_accepted")
        if r.get("time_to_verified_sec") is None:
            if r.get("time_to_verified_exact") is not None:
                raise ValueError("invalid_time_to_verified_sec")
            if r.get("accepted") is True and r.get("outcome_fields_complete") is True:
                raise ValueError("invalid_record_state: accepted_missing_time_cannot_be_complete")
        else:
            _extract_record_exact_fraction(
                r,
                "time_to_verified_sec",
                "time_to_verified_exact",
                max_val=None,
                err_code="invalid_time_to_verified_sec",
            )

    _GATE_EVIDENCE_KEYS = (
        "accepted",
        "eligible_completed",
        "first_pass_accepted",
        "repair_cycles",
        "human_interventions",
        "challenge_regressions",
        "reopened_or_revoked",
    )
    eligible = [r for r in records if r.get("eligible_completed") is True]
    complete_eligible = [
        r
        for r in eligible
        if r.get("outcome_fields_complete") is True and all(k in r for k in _GATE_EVIDENCE_KEYS)
    ]
    gate_evidence_complete = all(all(k in r for k in _GATE_EVIDENCE_KEYS) for r in records)
    completeness_frac = (
        Fraction(len(complete_eligible), len(eligible)) if eligible else Fraction(1)
    )

    accepted = [r for r in records if r.get("accepted") is True]
    accepted_time_complete = all(r.get("time_to_verified_sec") is not None for r in accepted)
    first_pass = [r for r in accepted if r.get("first_pass_accepted") is True]
    time_fracs: list[Fraction] = []
    for r in accepted:
        raw_t = r.get("time_to_verified_sec")
        if raw_t is None:
            continue
        time_fracs.append(
            _extract_record_exact_fraction(
                r,
                "time_to_verified_sec",
                "time_to_verified_exact",
                max_val=None,
                err_code="invalid_time_to_verified_sec",
            )
        )
    time_fracs.sort()
    if time_fracs:
        mid_t = len(time_fracs) // 2
        median_time_frac: Fraction | None = (
            time_fracs[mid_t]
            if (len(time_fracs) % 2 == 1)
            else (time_fracs[mid_t - 1] + time_fracs[mid_t]) / 2
        )
    else:
        median_time_frac = None

    delivery_frac = Fraction(0)
    for r in records:
        delivery_frac += _extract_record_exact_fraction(
            r,
            "settled_delivery_usd",
            "settled_delivery_exact",
            max_val=10**12,
            err_code="invalid_settled_delivery_usd",
        )
    total_delivery_usd = _round_fraction_8(delivery_frac)
    alloc_frac = Fraction(0)
    alloc_count = 0
    alloc_learning_complete = True
    for r in records:
        if "allocated_learning_usd" not in r:
            if r.get("allocated_learning_exact") is not None:
                raise ValueError("invalid_allocated_learning_usd")
            if require_learning_allocation and total_learning_overhead_usd is None:
                alloc_learning_complete = False
            continue
        raw_alloc = r["allocated_learning_usd"]
        if raw_alloc is None:
            if r.get("allocated_learning_exact") is not None:
                raise ValueError("invalid_allocated_learning_usd")
            alloc_learning_complete = False
            continue
        rec_alloc_frac = _extract_record_exact_fraction(
            r,
            "allocated_learning_usd",
            "allocated_learning_exact",
            max_val=10**12,
            err_code="invalid_allocated_learning_usd",
        )
        alloc_frac += rec_alloc_frac
        if rec_alloc_frac > 0:
            alloc_count += 1
    learning_override_below_allocated = False
    if total_learning_overhead_usd is not None:
        base_override_frac = _require_nonneg_finite_number(
            total_learning_overhead_usd,
            max_val=10**12,
            err_code="invalid_learning_overhead_usd",
        )
        if (
            _exact_learning_overhead_frac is not None
            and _exact_learning_overhead_frac >= 0
            and _exact_learning_overhead_frac <= 10**12
            and float(_exact_learning_overhead_frac) == float(total_learning_overhead_usd)
        ):
            exact_learning_frac = _exact_learning_overhead_frac
        else:
            exact_learning_frac = base_override_frac
        if exact_learning_frac < alloc_frac:
            learning_override_below_allocated = True
        effective_learning_frac = max(exact_learning_frac, alloc_frac)
        inferred_learning_usd = _round_fraction_8(effective_learning_frac)
    else:
        effective_learning_frac = alloc_frac
        inferred_learning_usd = _round_fraction_8(alloc_frac)
    all_costs_complete = (
        (learning_cost_complete is True)
        and alloc_learning_complete
        and not learning_override_below_allocated
        and all(_record_is_cost_complete(r) for r in records)
    )
    exact_pool_frac = delivery_frac + effective_learning_frac
    c_effective_frac = (
        exact_pool_frac / len(accepted)
        if accepted and all_costs_complete
        else None
    )
    c_effective = (
        _round_fraction_8(c_effective_frac)
        if c_effective_frac is not None
        else None
    )
    first_pass_rate_frac = (
        Fraction(len(first_pass), len(eligible)) if eligible else Fraction(0)
    )
    mean_repair_frac = (
        Fraction(
            sum(_require_nonneg_plain_int(r.get("repair_cycles", 0), err_code="invalid_repair_cycles") for r in eligible),
            len(eligible),
        )
        if eligible
        else Fraction(0)
    )
    human_interventions_frac = (
        Fraction(
            sum(
                _require_nonneg_plain_int(r.get("human_interventions", 0), err_code="invalid_human_interventions")
                for r in eligible
            ),
            len(accepted),
        )
        if accepted
        else None
    )
    all_records_completed = len(eligible) == len(records) and all(
        r.get("eligible_completed") is True
        and ("phase" not in r or r.get("phase") is None or r.get("phase") in ("verified", "aborted"))
        for r in records
    )
    summary = {
        "goal_count": len(records),
        "eligible_completed_count": len(eligible),
        "outcome_completeness_rate": _round_fraction_6(completeness_frac),
        "accepted_count": len(accepted),
        "first_pass_accepted_count": len(first_pass),
        "first_pass_rate": _round_fraction_6(first_pass_rate_frac),
        "median_time_to_verified_sec": (
            _round_fraction_6(median_time_frac) if median_time_frac is not None else None
        ),
        "mean_repair_cycles": _round_fraction_6(mean_repair_frac),
        "human_interventions_per_accepted": (
            _round_fraction_6(human_interventions_frac)
            if human_interventions_frac is not None
            else None
        ),
        "challenge_regressions": sum(
            _require_nonneg_plain_int(r.get("challenge_regressions", 0), err_code="invalid_challenge_regressions")
            for r in records
        ),
        "reopened_count": sum(1 for r in records if r.get("reopened_or_revoked") is True),
        "total_delivery_usd": total_delivery_usd,
        "total_learning_overhead_usd": inferred_learning_usd,
        "cost_complete": all_costs_complete,
        "effective_cost_per_accepted_usd": c_effective,
        "savings_claim_eligible": bool(accepted and all_costs_complete and all_records_completed),
    }
    exact = {
        "c_effective_frac": c_effective_frac,
        "median_time_frac": median_time_frac,
        "mean_repair_frac": mean_repair_frac,
        "human_interventions_frac": human_interventions_frac,
        "first_pass_rate_frac": first_pass_rate_frac,
        "completeness_frac": completeness_frac,
        "accepted_time_complete": accepted_time_complete,
        "gate_evidence_complete": gate_evidence_complete,
    }
    return summary, exact


def summarize_outcomes(
    records: list[dict[str, Any]],
    *,
    total_learning_overhead_usd: float | None = None,
    learning_cost_complete: bool = True,
    require_learning_allocation: bool = False,
) -> dict[str, Any]:
    """Aggregate goal outcome records into Day-1 / cohort summary metrics."""
    summary, _ = _summarize_outcomes_with_exact(
        records,
        total_learning_overhead_usd=total_learning_overhead_usd,
        learning_cost_complete=learning_cost_complete,
        require_learning_allocation=require_learning_allocation,
    )
    return summary


def project_repo_outcomes(store: KapiStore, repo: str | Path) -> dict[str, Any]:
    """Project deterministic goal outcomes and $C_effective$ summary inside one read snapshot."""
    repo_root = str(Path(repo).resolve())
    with store._ro() as conn:
        if not conn.in_transaction:
            conn.execute("BEGIN")
        records, learn_spend = _collect_repo_records_in_conn(conn, repo_root)
    summary, _ = _summarize_outcomes_with_exact(
        records,
        total_learning_overhead_usd=learn_spend["settled_learning_usd"],
        _exact_learning_overhead_frac=learn_spend.get("settled_learning_exact_frac"),
        learning_cost_complete=learn_spend["learning_cost_complete"],
    )
    payload = {
        "schema": 1,
        "repo_root": repo_root,
        "goals": records,
        "summary": summary,
    }
    return {**payload, "digest": contracts.digest(payload)}


def _empty_repo_outcomes_payload(repo_root: str) -> dict[str, Any]:
    summary = summarize_outcomes([], total_learning_overhead_usd=0.0, learning_cost_complete=True)
    payload = {
        "schema": 1,
        "repo_root": repo_root,
        "goals": [],
        "summary": summary,
    }
    return {**payload, "digest": contracts.digest(payload)}


def project_repo_outcomes_readonly(db_path: str | Path, repo: str | Path) -> dict[str, Any]:
    """Read-only outcomes projection directly over a SQLite path/URI without creating or migrating tables."""
    repo_root = str(Path(repo).resolve())
    db_str = str(db_path)
    if db_str == ":memory:":
        return _empty_repo_outcomes_payload(repo_root)
    if db_str.startswith("file:"):
        parsed = urllib.parse.urlsplit(db_str)
        qsl = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
        if parsed.path == ":memory:" or any(k == "mode" and v == "memory" for k, v in qsl):
            return _empty_repo_outcomes_payload(repo_root)
        if parsed.netloc in ("", "localhost") and parsed.path:
            local_p = Path(urllib.request.url2pathname(parsed.path))
            if not local_p.exists():
                return _empty_repo_outcomes_payload(repo_root)
        ro_qsl = [(k, v) for k, v in qsl if k != "mode"] + [("mode", "ro")]
        ro_uri = urllib.parse.urlunsplit(
            (parsed.scheme, parsed.netloc, parsed.path, urllib.parse.urlencode(ro_qsl), parsed.fragment)
        )
        try:
            conn = sqlite3.connect(ro_uri, uri=True, timeout=5.0)
        except sqlite3.OperationalError:
            if parsed.netloc in ("", "localhost") and parsed.path and not Path(urllib.request.url2pathname(parsed.path)).exists():
                return _empty_repo_outcomes_payload(repo_root)
            raise
    else:
        db_p = Path(db_str)
        if not db_p.exists():
            return _empty_repo_outcomes_payload(repo_root)
        uri = db_p.resolve().as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON")
        if not conn.in_transaction:
            conn.execute("BEGIN")
        records, learn_spend = _collect_repo_records_in_conn(conn, repo_root)
    finally:
        conn.close()
    summary, _ = _summarize_outcomes_with_exact(
        records,
        total_learning_overhead_usd=learn_spend["settled_learning_usd"],
        _exact_learning_overhead_frac=learn_spend.get("settled_learning_exact_frac"),
        learning_cost_complete=learn_spend["learning_cost_complete"],
    )
    payload = {
        "schema": 1,
        "repo_root": repo_root,
        "goals": records,
        "summary": summary,
    }
    return {**payload, "digest": contracts.digest(payload)}


def _cohort_comparability_mismatches(
    baseline_records: list[dict[str, Any]],
    treatment_records: list[dict[str, Any]],
) -> list[str]:
    """Check marginal and joint stratum/profile comparability across populated task-family, difficulty, and router-profile fields."""
    mismatches: list[str] = []
    if not baseline_records or not treatment_records:
        return mismatches
    populated_dims: list[str] = []
    for dim in (
        "task_family",
        "difficulty_stratum",
        "generator_profile",
        "verifier_profile",
        "profile_hash",
    ):
        b_vals = [str(r[dim]).strip() for r in baseline_records if r.get(dim) not in (None, "")]
        t_vals = [str(r[dim]).strip() for r in treatment_records if r.get(dim) not in (None, "")]
        if not b_vals and not t_vals:
            continue
        if len(b_vals) != len(baseline_records) or len(t_vals) != len(treatment_records):
            mismatches.append(dim)
            continue
        populated_dims.append(dim)
        all_keys = set(b_vals) | set(t_vals)
        b_n = len(b_vals)
        t_n = len(t_vals)
        if any(abs((b_vals.count(k) / b_n) - (t_vals.count(k) / t_n)) > 1e-6 for k in all_keys):
            mismatches.append(dim)
    if len(populated_dims) >= 2 and not mismatches:
        b_joint = [tuple(str(r[d]).strip() for d in populated_dims) for r in baseline_records]
        t_joint = [tuple(str(r[d]).strip() for d in populated_dims) for r in treatment_records]
        all_joint = set(b_joint) | set(t_joint)
        b_jn = len(b_joint)
        t_jn = len(t_joint)
        if any(abs((b_joint.count(jk) / b_jn) - (t_joint.count(jk) / t_jn)) > 1e-6 for jk in all_joint):
            mismatches.append("joint_strata")
    return mismatches


def compare_cohorts(
    baseline_records: list[dict[str, Any]],
    treatment_records: list[dict[str, Any]],
    *,
    baseline_learning_usd: float | None = None,
    treatment_learning_usd: float | None = None,
    baseline_learning_complete: bool = True,
    treatment_learning_complete: bool = True,
) -> dict[str, Any]:
    """Compare Day-1 baseline outcomes against learning-enabled treatment outcomes."""
    base_ids = _validate_and_collect_goal_identities(baseline_records)
    treat_ids = _validate_and_collect_goal_identities(treatment_records)
    if baseline_records and treatment_records and (bool(base_ids) != bool(treat_ids)):
        raise ValueError("invalid_goal_id")
    if base_ids and treat_ids:
        if base_ids & treat_ids or any(
            (not br or not tr) and bg == tg for (br, bg) in base_ids for (tr, tg) in treat_ids
        ):
            raise ValueError("duplicate_goal_record")
    base, base_exact = _summarize_outcomes_with_exact(
        baseline_records,
        total_learning_overhead_usd=baseline_learning_usd,
        learning_cost_complete=baseline_learning_complete,
    )
    treat, treat_exact = _summarize_outcomes_with_exact(
        treatment_records,
        total_learning_overhead_usd=treatment_learning_usd,
        learning_cost_complete=treatment_learning_complete,
        require_learning_allocation=(treatment_learning_usd is None),
    )
    comparability_mismatches = _cohort_comparability_mismatches(baseline_records, treatment_records)
    cohorts_comparable = len(comparability_mismatches) == 0
    base_c_frac = base_exact["c_effective_frac"]
    treat_c_frac = treat_exact["c_effective_frac"]
    savings_eligible = bool(
        cohorts_comparable
        and base["savings_claim_eligible"]
        and treat["savings_claim_eligible"]
        and base_c_frac is not None
        and base_c_frac > 0
        and base["effective_cost_per_accepted_usd"] is not None
        and base["effective_cost_per_accepted_usd"] > EPS
    )
    if savings_eligible and base_c_frac is not None and treat_c_frac is not None:
        exact_cost_red: Fraction | None = (base_c_frac - treat_c_frac) / base_c_frac
        cost_reduction_ratio: float | None = _round_fraction_6(exact_cost_red)
        cost_gate_ok = exact_cost_red >= Fraction(20, 100)
    else:
        exact_cost_red = None
        cost_reduction_ratio = None
        cost_gate_ok = False

    base_t_frac = base_exact["median_time_frac"]
    treat_t_frac = treat_exact["median_time_frac"]
    time_complete_both = bool(
        base_exact["accepted_time_complete"] and treat_exact["accepted_time_complete"]
    )
    if (
        time_complete_both
        and base_t_frac is not None
        and base_t_frac > 0
        and base["median_time_to_verified_sec"] is not None
        and base["median_time_to_verified_sec"] > EPS
        and treat_t_frac is not None
    ):
        exact_time_red: Fraction | None = (base_t_frac - treat_t_frac) / base_t_frac
        time_reduction_ratio: float | None = _round_fraction_6(exact_time_red)
        time_gate_ok = exact_time_red >= Fraction(25, 100)
    else:
        exact_time_red = None
        time_reduction_ratio = None
        time_gate_ok = False

    base_rep_frac = base_exact["mean_repair_frac"]
    treat_rep_frac = treat_exact["mean_repair_frac"]
    assert base_rep_frac is not None and treat_rep_frac is not None
    repair_reduction_ratio = (
        _round_fraction_6((base_rep_frac - treat_rep_frac) / base_rep_frac)
        if base_rep_frac > 0
        else (0.0 if treat_rep_frac == 0 else -1.0)
    )

    base_hi_frac = base_exact["human_interventions_frac"]
    treat_hi_frac = treat_exact["human_interventions_frac"]
    if base_hi_frac is not None and base_hi_frac > 0 and treat_hi_frac is not None:
        exact_hi_red = (base_hi_frac - treat_hi_frac) / base_hi_frac
        intervention_reduction_ratio: float | None = _round_fraction_6(exact_hi_red)
        interventions_gate_ok = (exact_hi_red >= Fraction(30, 100)) or (treat_hi_frac == 0)
    elif base_hi_frac is not None and base_hi_frac == 0 and treat_hi_frac is not None:
        intervention_reduction_ratio = 0.0 if treat_hi_frac == 0 else -1.0
        interventions_gate_ok = treat_hi_frac == 0
    else:
        intervention_reduction_ratio = None
        interventions_gate_ok = False

    base_fp_frac = base_exact["first_pass_rate_frac"]
    treat_fp_frac = treat_exact["first_pass_rate_frac"]
    assert base_fp_frac is not None and treat_fp_frac is not None
    exact_fp_lift = treat_fp_frac - base_fp_frac
    first_pass_lift = _round_fraction_6(exact_fp_lift)
    first_pass_gate_ok = (exact_fp_lift >= Fraction(10, 100)) or (
        treat_fp_frac >= Fraction(95, 100)
    )

    b_goals = int(base["goal_count"])
    t_goals = int(treat["goal_count"])
    b_elig = int(base["eligible_completed_count"])
    t_elig = int(treat["eligible_completed_count"])
    b_reop = int(base["reopened_count"])
    t_reop = int(treat["reopened_count"])
    if t_reop == 0:
        reopen_non_regression = True
    elif b_goals <= 0 or t_goals <= 0:
        reopen_non_regression = False
    else:
        reopen_non_regression = (t_reop * b_goals <= b_reop * t_goals) and (
            (t_reop * b_elig <= b_reop * t_elig) if (b_elig > 0 or t_elig > 0) else True
        )
    b_comp_frac = base_exact["completeness_frac"]
    t_comp_frac = treat_exact["completeness_frac"]
    assert b_comp_frac is not None and t_comp_frac is not None
    completeness_gate_ok = (b_comp_frac >= Fraction(95, 100)) and (
        t_comp_frac >= Fraction(95, 100)
    )
    gate_evidence_ok = (
        base_exact["gate_evidence_complete"] is True
        and treat_exact["gate_evidence_complete"] is True
    )
    zero_critical_regressions = treat["challenge_regressions"] == 0 and reopen_non_regression
    passes_six_month_gates = bool(
        zero_critical_regressions
        and completeness_gate_ok
        and gate_evidence_ok
        and interventions_gate_ok
        and time_gate_ok
        and cost_gate_ok
        and first_pass_gate_ok
    )
    return {
        "baseline": base,
        "treatment": treat,
        "first_pass_lift": first_pass_lift,
        "time_reduction_ratio": time_reduction_ratio,
        "cost_reduction_ratio": cost_reduction_ratio,
        "repair_reduction_ratio": repair_reduction_ratio,
        "intervention_reduction_ratio": intervention_reduction_ratio,
        "interventions_gate_ok": interventions_gate_ok,
        "cohorts_comparable": cohorts_comparable,
        "comparability_mismatches": comparability_mismatches,
        "savings_claim_eligible": savings_eligible,
        "zero_critical_regressions": zero_critical_regressions,
        "passes_six_month_gates": passes_six_month_gates,
    }
