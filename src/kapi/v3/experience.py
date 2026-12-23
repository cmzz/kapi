"""Evidence-bound project experience registry, transactional rollout matrix, and rollback.

Lazily creates ``learn_experiences``, ``learn_extractions``, and
``learn_experience_uses`` ONLY when learning is actively configured on a repository.
"""

from __future__ import annotations

import copy
from collections import deque
import hashlib
import json
import math
import os
import subprocess
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

from .. import _legacy
from . import contracts, experience_extract as extract, learning, oracle, policy, remember, router
from .store import KapiStore, default_db_path

STATES = ("candidate", "qualified", "shadow", "canary", "active", "retired", "disabled")
EXTRACTION_LEASE_SEC = 120.0
IRREVERSIBLE_FAILURE_OUTCOMES = frozenset({"counterexample", "duplicate_effect", "cost_overrun"})

_EXP_TABLES = (
    """CREATE TABLE IF NOT EXISTS learn_experiences(
        project TEXT NOT NULL,
        id TEXT NOT NULL,
        family TEXT NOT NULL,
        kind TEXT NOT NULL,
        payload TEXT NOT NULL,
        state TEXT NOT NULL,
        canary_percent INTEGER NOT NULL DEFAULT 0,
        deployed_mode TEXT NOT NULL DEFAULT 'skill',
        parent TEXT,
        prior_state TEXT,
        prior_canary_percent INTEGER NOT NULL DEFAULT 0,
        created REAL NOT NULL,
        activated REAL,
        reason TEXT,
        PRIMARY KEY(project, id)
    )""",
    """CREATE UNIQUE INDEX IF NOT EXISTS learn_exp_one_active
       ON learn_experiences(project, family) WHERE state='active'""",
    """CREATE UNIQUE INDEX IF NOT EXISTS learn_exp_one_canary
       ON learn_experiences(project, family) WHERE state='canary'""",
    """CREATE TABLE IF NOT EXISTS learn_extractions(
        project TEXT NOT NULL,
        extraction_id TEXT NOT NULL,
        source_id TEXT NOT NULL,
        status TEXT NOT NULL,
        reserved_usd REAL NOT NULL,
        actual_usd REAL,
        created REAL NOT NULL,
        expires REAL NOT NULL,
        PRIMARY KEY(project, extraction_id)
    )""",
    """CREATE TABLE IF NOT EXISTS learn_experience_uses(
        project TEXT NOT NULL,
        dispatch TEXT NOT NULL,
        experience_id TEXT NOT NULL,
        role TEXT NOT NULL,
        goal_id TEXT NOT NULL,
        task_id TEXT,
        config TEXT NOT NULL,
        prompt_sha TEXT NOT NULL,
        phase TEXT NOT NULL,
        observably_used INTEGER NOT NULL DEFAULT 0,
        outcome TEXT NOT NULL DEFAULT 'unknown',
        cost_usd REAL,
        created REAL NOT NULL,
        deployed_mode TEXT NOT NULL DEFAULT 'skill',
        resolved_at REAL,
        PRIMARY KEY(project, dispatch)
    )""",
)


def _table_exists(conn, name: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
        ).fetchone()
        is not None
    )


def _ensure_extraction_columns_in_conn(conn) -> None:
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(learn_extractions)")}
    if "known_usd" not in cols:
        conn.execute("ALTER TABLE learn_extractions ADD COLUMN known_usd REAL")


def _ensure_use_columns_in_conn(conn) -> None:
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(learn_experience_uses)")}
    if "deployed_mode" not in cols:
        conn.execute(
            "ALTER TABLE learn_experience_uses ADD COLUMN deployed_mode TEXT NOT NULL DEFAULT 'skill'"
        )
    if "resolved_at" not in cols:
        conn.execute(
            "ALTER TABLE learn_experience_uses ADD COLUMN resolved_at REAL"
        )


def ensure_tables(conn) -> None:
    for ddl in _EXP_TABLES:
        conn.execute(ddl)
    _ensure_extraction_columns_in_conn(conn)
    _ensure_use_columns_in_conn(conn)


def _settle_or_reopen_extraction_in_conn(
    conn,
    *,
    repo_root: str,
    ext_id: str,
    measured_cost: float,
    status_if_unsettled: str,
) -> bool:
    """Persist measured extraction invoice; reopen reconciliation if an earlier manual settlement conflicts."""
    _ensure_extraction_columns_in_conn(conn)
    erow = conn.execute(
        "SELECT status, actual_usd, known_usd FROM learn_extractions WHERE project=? AND extraction_id=?",
        (repo_root, ext_id),
    ).fetchone()
    if erow is None:
        return False
    raw_kn = erow["known_usd"]
    prior_kn = (
        float(raw_kn)
        if (raw_kn is not None and type(raw_kn) in (int, float) and math.isfinite(float(raw_kn)) and float(raw_kn) >= 0.0)
        else 0.0
    )
    new_known = max(prior_kn, float(measured_cost))
    if erow["actual_usd"] is None:
        conn.execute(
            "UPDATE learn_extractions SET status=?, actual_usd=?, known_usd=? WHERE project=? AND extraction_id=?",
            (status_if_unsettled, float(measured_cost), new_known, repo_root, ext_id),
        )
        return True
    raw_prev = erow["actual_usd"]
    prev_ok = type(raw_prev) in (int, float) and math.isfinite(float(raw_prev)) and float(raw_prev) >= 0.0
    if not prev_ok or abs(float(measured_cost) - float(raw_prev)) > 1e-9:
        reopen_status = "over_budget" if status_if_unsettled == "over_budget" else "unknown"
        conn.execute(
            "UPDATE learn_extractions SET status=?, actual_usd=NULL, known_usd=? WHERE project=? AND extraction_id=?",
            (reopen_status, new_known, repo_root, ext_id),
        )
        return False
    conn.execute(
        "UPDATE learn_extractions SET known_usd=? WHERE project=? AND extraction_id=?",
        (new_known, repo_root, ext_id),
    )
    return False


def _read_experience(row) -> dict[str, Any]:
    payload = json.loads(row["payload"])
    expected = contracts.digest({k: payload[k] for k in extract.CANONICAL_DIGEST_KEYS})
    if (
        expected != row["id"]
        or payload.get("id") != row["id"]
        or payload.get("family") != row["family"]
        or payload.get("project") != row["project"]
        or row["deployed_mode"] not in ("skill", "skill_tool")
        or (row["deployed_mode"] == "skill_tool" and not isinstance(payload.get("capability_binding"), dict))
        or (payload.get("role") == "planner" and (row["deployed_mode"] == "skill_tool" or payload.get("capability_binding") is not None))
    ):
        raise ValueError("experience_content_drift")
    return payload


def _eligible_repair_sources(conn, repo: str) -> list[dict[str, Any]]:
    """Collect verified repair / challenge sources independent of any prior assisted goals."""
    if not remember.enabled(conn, repo):
        return []
    root = str(Path(repo).resolve())
    assisted_goals = learning._assisted_goals(conn, root)

    goals, blocked, vetoes, comparisons, stages = {}, set(), set(), [], []
    for e in conn.execute(
        """SELECT e.*, s.body, s.event_id IS NOT NULL AS ready FROM remember_events e
           LEFT JOIN remember_summaries s ON e.event_id=s.event_id AND s.format=?
           WHERE repo=? ORDER BY e.event_id""",
        (remember._FORMAT, root),
    ):
        gid = e["goal_id"]
        if e["kind"] == "goal" and e["status"] == "verified" and e["ready"]:
            goals[gid] = e
        elif e["kind"] == "task" and e["status"] == "verified" and e["ready"]:
            stages.append(e)
        elif e["kind"] == "correction":
            if e["status"] == "revoked":
                goals.pop(gid, None)
            elif e["status"] == "vetoed":
                vetoes.add(gid)
            elif e["status"] == "challenged":
                try:
                    facts = json.loads(e["facts"] or "{}")
                except (TypeError, ValueError):
                    continue
                if not isinstance(facts, dict):
                    continue
                b_sha_f = facts.get("base_sha")
                c_sha_f = facts.get("candidate_sha")
                if bool(facts.get("fixed") or facts.get("still_failing")) and isinstance(b_sha_f, str) and b_sha_f:
                    blocked.add(b_sha_f)
                if not facts.get("candidate_passed", True):
                    if isinstance(c_sha_f, str) and c_sha_f:
                        blocked.add(c_sha_f)
                elif (
                    bool(facts.get("fixed"))
                    and not bool(facts.get("regressed"))
                    and e["ready"]
                    and isinstance(b_sha_f, str)
                    and isinstance(c_sha_f, str)
                ):
                    comparisons.append((gid, facts))

    valid_deliveries: dict[str, dict[str, Any]] = {}
    for gid, event in goals.items():
        if gid in vetoes or gid in assisted_goals:
            continue
        grow = conn.execute(
            """SELECT * FROM goals WHERE goal_id=? AND repo_root=?
               AND phase='verified' AND final_json IS NOT NULL AND contract_json IS NOT NULL""",
            (gid, root),
        ).fetchone()
        if grow:
            try:
                valid_deliveries[gid] = remember._delivery(conn, grow, event)
            except Exception:
                continue

    challenge_pairs_by_sha: dict[str, list[dict[str, Any]]] = {}
    seen_challenge_keys: set[tuple[str, str, str]] = set()
    for gid, facts in comparisons:
        orig = valid_deliveries.get(gid)
        if (
            orig
            and orig["sha"] == facts["base_sha"]
            and orig["contract"]["contract_digest"] == facts["contract_digest"]
            and facts["candidate_sha"] != facts["base_sha"]
            and facts["scenario_count"]
        ):
            comp_key = (
                str(facts["base_sha"]),
                str(facts["candidate_sha"]),
                str(facts.get("comparison_digest") or facts.get("suite_digest") or ""),
            )
            if comp_key in seen_challenge_keys:
                continue
            seen_challenge_keys.add(comp_key)
            challenge_pairs_by_sha.setdefault(str(facts["candidate_sha"]), []).append(
                dict(facts, original_result=orig["digest"])
            )

    collected: list[dict[str, Any]] = []
    seen_shas: set[str] = set()
    for event in stages:
        gid, tid = event["goal_id"], event["task_id"]
        delivery = valid_deliveries.get(gid)
        if not delivery or delivery["sha"] in blocked:
            continue
        facts = json.loads(event["facts"])
        aid = facts.get("attempt_id")
        sha = delivery["chain"].get(aid)
        if (
            not sha
            or sha in blocked
            or sha in seen_shas
            or sha != facts.get("candidate_sha")
            or sha == facts.get("base_sha")
            or not facts.get("scenario_count")
            or facts.get("contract_digest") != delivery["contract"]["contract_digest"]
        ):
            continue
        row = conn.execute(
            """SELECT a.attempt_id, a.candidate_commit, a.base_commit, a.oracle_receipt_json,
                      t.subject, t.description, t.scenario_ids_json, t.write_scopes_json
               FROM attempts a JOIN tasks t ON t.task_id=a.task_id AND t.goal_id=a.goal_id
               WHERE a.attempt_id=? AND a.goal_id=? AND a.task_id=? AND a.status='verified'
                 AND a.rejection_reason IS NULL AND a.no_change=0 AND t.status='verified'
                 AND t.revision=? AND t.kind='code'""",
            (aid, gid, tid, event["revision"]),
        ).fetchone()
        if not row or row["base_commit"] != facts.get("base_sha"):
            continue
        ids = json.loads(row["scenario_ids_json"])
        scopes = json.loads(row["write_scopes_json"])
        receipt = json.loads(row["oracle_receipt_json"])
        if not ids or receipt.get("passed") is not True or facts.get("result_digest") != receipt.get("result_digest"):
            continue
        try:
            oracle.validate_receipt(
                delivery["contract"], receipt, scope="stage", candidate_commit=sha, scenario_ids=ids
            )
        except Exception:
            continue

        rejected_row = None
        prior_digest = None
        for old in conn.execute(
            """SELECT attempt_id, candidate_commit, oracle_receipt_json, rejection_reason
               FROM attempts
               WHERE goal_id=? AND task_id=? AND status='rejected' AND base_commit=?
                 AND candidate_commit != ?
                 AND rowid < (SELECT rowid FROM attempts WHERE attempt_id=?)
               ORDER BY rowid DESC""",
            (gid, tid, row["base_commit"], row["candidate_commit"], aid),
        ):
            try:
                orec = json.loads(old["oracle_receipt_json"])
                oracle.validate_receipt(
                    delivery["contract"],
                    orec,
                    scope="stage",
                    candidate_commit=old["candidate_commit"],
                    scenario_ids=ids,
                )
                if orec.get("passed") is False:
                    rejected_row = dict(old)
                    prior_digest = orec["result_digest"]
                    break
            except Exception:
                continue

        matching_pairs = (
            [p for p in challenge_pairs_by_sha.get(sha, []) if p["base_sha"] == row["base_commit"]]
            if sha == delivery["sha"]
            else []
        )
        if rejected_row is None and not matching_pairs:
            continue

        task_bundle = {
            "subject": row["subject"],
            "description": row["description"],
            "scenario_ids": ids,
            "write_scopes": scopes,
            "base_commit": row["base_commit"],
        }
        base_source_id = policy.digest([root, delivery["root"], tid])
        # Never combine evidence from two different historical counterexamples (e.g., stage repair B->C
        # and challenge comparison A->C) into one mixed card (`R25-P1-05`), and never let later challenge
        # comparisons displace earlier valid challenge evidence digests (`R27-P1-04`).
        if not matching_pairs:
            ev_digest = policy.digest(
                [
                    facts["contract_digest"],
                    aid,
                    facts["result_digest"],
                    prior_digest,
                    delivery["digest"],
                    None,
                    ids,
                    scopes,
                ]
            )
            collected.append(
                {
                    "source": {
                        "source_id": base_source_id,
                        "goal_id": gid,
                        "task_id": tid,
                        "attempt_id": aid,
                        "candidate_sha": sha,
                        "delivery_sha": delivery["sha"],
                        "evidence_digest": ev_digest,
                    },
                    "task": dict(task_bundle),
                    "rejected_attempt": rejected_row,
                    "challenge_pair": None,
                }
            )
        else:
            used_source_ids: set[str] = set()
            same_ce_pairs = [
                p
                for p in matching_pairs
                if rejected_row is not None and rejected_row.get("candidate_commit") == p.get("base_sha")
            ]
            distinct_ce_pairs = [
                p
                for p in matching_pairs
                if not (rejected_row is not None and rejected_row.get("candidate_commit") == p.get("base_sha"))
            ]
            if rejected_row is not None:
                stage_ev_digest = policy.digest(
                    [
                        facts["contract_digest"],
                        aid,
                        facts["result_digest"],
                        prior_digest,
                        delivery["digest"],
                        None,
                        ids,
                        scopes,
                    ]
                )
                used_source_ids.add(base_source_id)
                collected.append(
                    {
                        "source": {
                            "source_id": base_source_id,
                            "goal_id": gid,
                            "task_id": tid,
                            "attempt_id": aid,
                            "candidate_sha": sha,
                            "delivery_sha": delivery["sha"],
                            "evidence_digest": stage_ev_digest,
                        },
                        "task": dict(task_bundle),
                        "rejected_attempt": rejected_row,
                        "challenge_pair": None,
                    }
                )
            for p_idx, pair in enumerate(same_ce_pairs):
                comb_sid = (
                    base_source_id
                    if (p_idx == 0 and base_source_id not in used_source_ids)
                    else policy.digest(
                        [
                            root,
                            delivery["root"],
                            tid,
                            "combined_challenge",
                            pair.get("comparison_digest") or pair.get("suite_digest") or p_idx,
                        ]
                    )
                )
                used_source_ids.add(comb_sid)
                comb_ev_digest = policy.digest(
                    [
                        facts["contract_digest"],
                        aid,
                        facts["result_digest"],
                        prior_digest,
                        delivery["digest"],
                        pair,
                        ids,
                        scopes,
                    ]
                )
                collected.append(
                    {
                        "source": {
                            "source_id": comb_sid,
                            "goal_id": gid,
                            "task_id": tid,
                            "attempt_id": aid,
                            "candidate_sha": sha,
                            "delivery_sha": delivery["sha"],
                            "evidence_digest": comb_ev_digest,
                        },
                        "task": dict(task_bundle),
                        "rejected_attempt": rejected_row,
                        "challenge_pair": pair,
                    }
                )
            for p_idx, pair in enumerate(distinct_ce_pairs):
                chal_sid = (
                    base_source_id
                    if (rejected_row is None and p_idx == 0 and base_source_id not in used_source_ids)
                    else policy.digest(
                        [
                            root,
                            delivery["root"],
                            tid,
                            "challenge",
                            pair.get("comparison_digest") or pair.get("suite_digest") or p_idx,
                        ]
                    )
                )
                used_source_ids.add(chal_sid)
                chal_ev_digest = policy.digest(
                    [
                        facts["contract_digest"],
                        aid,
                        facts["result_digest"],
                        None,
                        delivery["digest"],
                        pair,
                        ids,
                        scopes,
                    ]
                )
                collected.append(
                    {
                        "source": {
                            "source_id": chal_sid,
                            "goal_id": gid,
                            "task_id": tid,
                            "attempt_id": aid,
                            "candidate_sha": sha,
                            "delivery_sha": delivery["sha"],
                            "evidence_digest": chal_ev_digest,
                        },
                        "task": dict(task_bundle),
                        "rejected_attempt": None,
                        "challenge_pair": pair,
                    }
                )
        seen_shas.add(sha)
    return collected


def live_evidence_digests(conn, repo: str) -> set[str]:
    return {item["source"]["evidence_digest"] for item in _eligible_repair_sources(conn, repo)}


def _is_budget_overrun_reason(rej: str) -> bool:
    r = (rej or "").strip().lower()
    if not r or "stay within budget" in r or "unsupported_hard_budget_worker" in r:
        return False
    return any(
        tok in r
        for tok in (
            "budget_cap_exceeded",
            "budget cap exceeded",
            "budget cap reached",
            "exceeded max_budget_usd",
            "budget_violation",
            "exceeds single-turn budget ceiling",
        )
    )


def _scopes_overlap(scopes_a: list[str], scopes_b: list[str]) -> list[str]:
    hits: list[str] = []
    for sa in scopes_a:
        for sb in scopes_b:
            if sa == sb or sa.startswith(sb.rstrip("/") + "/") or sb.startswith(sa.rstrip("/") + "/"):
                hits.append(sb)
    return sorted(set(hits))


def experiences_compete_for_traffic(cand: dict[str, Any], inc: dict[str, Any]) -> bool:
    """Return True when ``cand`` and ``inc`` share ``(role, config)`` and can compete on eligible live tasks."""
    if cand.get("role") != inc.get("role") or cand.get("config") != inc.get("config"):
        return False
    if cand.get("family") == inc.get("family"):
        return True
    cand_raw = [str(s) for s in (cand.get("write_scopes") or []) if isinstance(s, str) and s]
    inc_raw = [str(s) for s in (inc.get("write_scopes") or []) if isinstance(s, str) and s]
    cand_spec = [s for s in cand_raw if s != "."]
    inc_spec = [s for s in inc_raw if s != "."]
    if cand_spec and inc_spec and _scopes_overlap(cand_spec, inc_spec):
        return True
    if "." in cand_raw or "." in inc_raw:
        return True
    cand_scen = set(cand.get("scenario_ids") or [])
    inc_scen = set(inc.get("scenario_ids") or [])
    if cand_scen & inc_scen:
        return True
    cand_comp = set(cand.get("components") or [])
    inc_comp = set(inc.get("components") or [])
    if (cand_comp & inc_comp) and (not cand_spec or not inc_spec):
        return True
    if not cand_spec and not inc_spec and not cand_scen and not inc_scen:
        return True
    return False


def experience_eval_key(doc: dict[str, Any], deployed_mode: str = "skill") -> str:
    canonical_sub = (
        {k: doc[k] for k in extract.CANONICAL_DIGEST_KEYS if k in doc}
        if any(k in doc for k in extract.CANONICAL_DIGEST_KEYS)
        else doc
    )
    doc_sha = hashlib.sha256(json.dumps(canonical_sub, sort_keys=True).encode("utf-8")).hexdigest()[:16]
    return f"{doc.get('id', '')}:{doc_sha}:{deployed_mode or 'skill'}"


def _incumbent_matches_cases_manifest(
    inc_doc: dict[str, Any],
    cases_manifest: list[dict[str, Any]] | None,
    *,
    inc_mode: str | None = None,
) -> bool:
    if not cases_manifest:
        return False
    eff_mode = str(inc_mode or inc_doc.get("deployed_mode") or "skill")
    inc_eval_k = experience_eval_key(inc_doc, eff_mode)
    inc_raw = [str(s) for s in (inc_doc.get("write_scopes") or []) if isinstance(s, str) and s]
    inc_spec = [s for s in inc_raw if s != "."]
    inc_scen = {str(s).strip() for s in (inc_doc.get("scenario_ids") or []) if isinstance(s, str) and str(s).strip()}
    inc_comp_exact_hashes = {
        hashlib.sha256(str(c).casefold().encode("utf-8")).hexdigest()[:16]
        for c in (inc_doc.get("components") or [])
        if isinstance(c, str) and c
    }
    inc_comp_sub4_hashes = {
        hashlib.sha256(str(c).casefold().encode("utf-8")).hexdigest()[:16]
        for c in (inc_doc.get("components") or [])
        if isinstance(c, str) and len(c) >= 4
    }
    for cm in cases_manifest:
        if not isinstance(cm, dict):
            continue
        if isinstance(cm.get("evaluated_exp_keys"), list):
            eval_keys = {str(k) for k in cm["evaluated_exp_keys"] if isinstance(k, str)}
            if inc_eval_k in eval_keys:
                elig_keys = {str(k) for k in (cm.get("eligible_exp_keys") or []) if isinstance(k, str)}
                if inc_eval_k in elig_keys:
                    return True
                continue
        raw_cm_scopes = cm.get("write_scopes")
        is_unscoped = bool(cm.get("unscoped")) or ("write_scopes" in cm and raw_cm_scopes is None)
        cm_raw = [str(s) for s in (raw_cm_scopes or []) if isinstance(s, str) and s]
        cm_spec = [s for s in cm_raw if s != "."]
        cm_scen = {str(s).strip() for s in (cm.get("scenario_ids") or []) if isinstance(s, str) and str(s).strip()}
        cm_tok_hashes = {str(h) for h in (cm.get("token_hashes") or []) if isinstance(h, str) and h}
        cm_sub4_hashes = {str(h) for h in (cm.get("substr4_hashes") or []) if isinstance(h, str) and h}
        has_comp_match = bool(inc_comp_exact_hashes & cm_tok_hashes) or bool(
            inc_comp_sub4_hashes & cm_sub4_hashes
        )
        if "." in cm_raw:
            if "token_hashes" not in cm and "substr4_hashes" not in cm:
                return True
            if (inc_scen & cm_scen) or (not inc_spec and not inc_scen) or has_comp_match:
                return True
        if "." in inc_raw and (cm_spec or is_unscoped):
            return True
        if cm_spec and inc_spec:
            if _scopes_overlap(cm_spec, inc_spec):
                return True
        else:
            if inc_scen & cm_scen:
                return True
            if not cm_spec and is_unscoped:
                if not inc_spec and not inc_scen:
                    return True
                if has_comp_match:
                    return True
            elif cm_spec and not inc_spec and not inc_scen:
                return True
    return False


def experience_subsumes_incumbent(
    challenger: dict[str, Any],
    incumbent: dict[str, Any],
    *,
    challenger_mode: str | None = None,
    incumbent_mode: str | None = None,
) -> bool:
    """Return True when ``challenger`` covers 100% of ``incumbent``'s write_scopes, scenarios, components, and safety mode."""
    if challenger.get("role") != incumbent.get("role") or challenger.get("config") != incumbent.get("config"):
        return False
    if challenger.get("family") == incumbent.get("family"):
        return True
    eff_inc_mode = str(incumbent_mode or incumbent.get("deployed_mode") or "skill")
    eff_ch_mode = str(challenger_mode or challenger.get("deployed_mode") or "skill")
    if eff_inc_mode == "skill_tool":
        if eff_ch_mode != "skill_tool" or challenger.get("capability_binding") != incumbent.get("capability_binding"):
            return False
    ch_raw = [str(s) for s in (challenger.get("write_scopes") or []) if isinstance(s, str) and s]
    inc_raw = [str(s) for s in (incumbent.get("write_scopes") or []) if isinstance(s, str) and s]
    if "." not in ch_raw:
        if "." in inc_raw:
            return False
        if bool(inc_raw) != bool(ch_raw):
            return False
        for is_ in inc_raw:
            if not any(is_ == cs or is_.startswith(cs.rstrip("/") + "/") for cs in ch_raw):
                return False
    if not (set(incumbent.get("scenario_ids") or []) <= set(challenger.get("scenario_ids") or [])):
        return False
    if not (set(incumbent.get("components") or []) <= set(challenger.get("components") or [])):
        return False
    ch_app = challenger.get("applicability") or {}
    inc_app = incumbent.get("applicability") or {}
    ch_req = {str(x).strip().casefold() for x in (ch_app.get("requires") or []) if isinstance(x, str) and x.strip()}
    inc_req = {str(x).strip().casefold() for x in (inc_app.get("requires") or []) if isinstance(x, str) and x.strip()}
    if not (ch_req <= inc_req):
        return False
    builtin_ex = {"read_only_inspection", "verifier_or_judge_role", "unrelated_write_scopes"}
    ch_ex = {str(x).strip().casefold() for x in (ch_app.get("excludes") or []) if isinstance(x, str) and x.strip()} - builtin_ex
    inc_ex = {str(x).strip().casefold() for x in (inc_app.get("excludes") or []) if isinstance(x, str) and x.strip()} - builtin_ex
    return ch_ex <= inc_ex


def _incumbent_matches_live_cases(
    inc_doc: dict[str, Any],
    live_cases: list[tuple[dict[str, Any], dict[str, Any] | None]] | None,
    *,
    inc_mode: str | None = None,
) -> bool:
    if not live_cases:
        return False
    from . import experience_retrieval as retrieval

    eff_mode = str(inc_mode or inc_doc.get("deployed_mode") or "skill")
    for task_d, contract_d in live_cases:
        if not isinstance(task_d, dict):
            continue
        ok, _ = retrieval.task_is_eligible_for_experience(
            inc_doc, task_d, deployed_mode=eff_mode, contract=contract_d
        )
        if ok:
            return True
    return False


def _incumbent_definitely_covers_manifest_case(
    inc_doc: dict[str, Any],
    inc_mode: str,
    cm: dict[str, Any],
    cand_payload: dict[str, Any],
) -> bool:
    eff_mode = str(inc_mode or inc_doc.get("deployed_mode") or "skill")
    inc_eval_k = experience_eval_key(inc_doc, eff_mode)
    if isinstance(cm.get("evaluated_exp_keys"), list):
        eval_keys = {str(k) for k in cm["evaluated_exp_keys"] if isinstance(k, str)}
        if inc_eval_k in eval_keys:
            elig_keys = {str(k) for k in (cm.get("eligible_exp_keys") or []) if isinstance(k, str)}
            return inc_eval_k in elig_keys
    if not _incumbent_matches_cases_manifest(inc_doc, [cm], inc_mode=eff_mode):
        return False
    inc_app = inc_doc.get("applicability") or {}
    cand_app = cand_payload.get("applicability") or {}
    builtin_ex = {"read_only_inspection", "verifier_or_judge_role", "unrelated_write_scopes"}
    inc_ex = {str(x).strip().casefold() for x in (inc_app.get("excludes") or []) if isinstance(x, str) and x.strip()} - builtin_ex
    cand_ex = {str(x).strip().casefold() for x in (cand_app.get("excludes") or []) if isinstance(x, str) and x.strip()} - builtin_ex
    if not (inc_ex <= cand_ex):
        return False
    inc_req = {str(x).strip().casefold() for x in (inc_app.get("requires") or []) if isinstance(x, str) and x.strip()}
    cand_req = {str(x).strip().casefold() for x in (cand_app.get("requires") or []) if isinstance(x, str) and x.strip()}
    if not (inc_req <= cand_req):
        return False
    if eff_mode == "skill_tool":
        cap_b = inc_doc.get("capability_binding")
        obs_f = cap_b.get("observation_file") if isinstance(cap_b, dict) else None
        if isinstance(obs_f, str) and obs_f:
            raw_cm_sc = cm.get("write_scopes")
            cm_sc = [str(s) for s in (raw_cm_sc or []) if isinstance(s, str) and s]
            if cm_sc and "." not in cm_sc:
                if not any(obs_f == sc or obs_f.startswith(sc.rstrip("/") + "/") for sc in cm_sc):
                    return False
    return True


def find_competing_incumbents_in_conn(
    conn,
    repo: str,
    row_or_payload: Any = None,
    *,
    family: str | None = None,
    exclude_id: str | None = None,
    cases_manifest: list[dict[str, Any]] | None = None,
    live_cases: list[tuple[dict[str, Any], dict[str, Any] | None]] | None = None,
) -> list[Any]:
    """Find all ``state='active'`` experiences in ``repo`` that compete for traffic with ``row_or_payload``."""
    cand_payload: dict[str, Any] | None = None
    cand_family = family
    eff_exclude = exclude_id
    if row_or_payload is not None:
        if isinstance(row_or_payload, dict) and "schema" in row_or_payload and "role" in row_or_payload:
            cand_payload = row_or_payload
            cand_family = str(cand_payload.get("family") or cand_family or "")
            if eff_exclude is None and cand_payload.get("id"):
                eff_exclude = str(cand_payload["id"])
        else:
            try:
                cand_family = str(row_or_payload["family"] or cand_family or "")
            except (KeyError, TypeError, IndexError):
                pass
            if eff_exclude is None:
                try:
                    eff_exclude = str(row_or_payload["id"])
                except (KeyError, TypeError, IndexError):
                    eff_exclude = None
            try:
                cand_payload = _read_experience(row_or_payload)
            except (ValueError, KeyError, TypeError):
                cand_payload = None
    elif eff_exclude:
        erow = conn.execute(
            "SELECT * FROM learn_experiences WHERE project=? AND id=?",
            (repo, eff_exclude),
        ).fetchone()
        if erow is not None:
            cand_family = str(erow["family"] or cand_family or "")
            try:
                cand_payload = _read_experience(erow)
            except (ValueError, KeyError, TypeError):
                cand_payload = None

    if cand_payload is None:
        if not cand_family:
            return []
        exact_only = conn.execute(
            "SELECT * FROM learn_experiences WHERE project=? AND family=? AND state='active' AND id!=? LIMIT 1",
            (repo, cand_family, str(eff_exclude or "")),
        ).fetchone()
        return [exact_only] if exact_only is not None else []

    active_rows = conn.execute(
        "SELECT * FROM learn_experiences WHERE project=? AND state='active' AND id!=?",
        (repo, str(eff_exclude or "")),
    ).fetchall()
    cand_spec = [str(s) for s in (cand_payload.get("write_scopes") or []) if isinstance(s, str) and s and s != "."]
    cand_scen = set(cand_payload.get("scenario_ids") or [])
    scored: list[tuple[tuple[int, int, int, float, float, str], Any]] = []
    for r in active_rows:
        try:
            inc_doc = _read_experience(r)
        except (ValueError, KeyError, TypeError):
            if cand_family and str(r["family"]) == cand_family:
                scored.append(((0, 0, 0, 0.0, 0.0, str(r["id"])), r))
            continue
        if inc_doc.get("role") != cand_payload.get("role") or inc_doc.get("config") != cand_payload.get("config"):
            continue
        inc_mode_s = str(r["deployed_mode"] or inc_doc.get("deployed_mode") or "skill")
        if not (
            experiences_compete_for_traffic(cand_payload, inc_doc)
            or _incumbent_matches_cases_manifest(inc_doc, cases_manifest, inc_mode=inc_mode_s)
            or _incumbent_matches_live_cases(inc_doc, live_cases, inc_mode=inc_mode_s)
        ):
            continue
        inc_spec = [str(s) for s in (inc_doc.get("write_scopes") or []) if isinstance(s, str) and s and s != "."]
        inc_scen = set(inc_doc.get("scenario_ids") or [])
        sort_key = (
            0 if (cand_family and str(r["family"]) == cand_family) else 1,
            -len(cand_scen & inc_scen),
            -len(_scopes_overlap(cand_spec, inc_spec)),
            -float(r["activated"] or 0.0),
            -float(r["created"] or 0.0),
            str(r["id"]),
        )
        scored.append((sort_key, r))
    scored.sort(key=lambda item: item[0])
    return [item[1] for item in scored]


def find_competing_legacy_skills_in_conn(
    conn,
    repo: str,
    row_or_payload: Any = None,
    *,
    exp_inc_rows: list[Any] | None = None,
    cases_manifest: list[dict[str, Any]] | None = None,
    live_cases: list[tuple[dict[str, Any], dict[str, Any] | None]] | None = None,
) -> list[tuple[Any, dict[str, Any]]]:
    """Find active, usable legacy 4.2 ``learn_skills`` rows that receive production traffic when no active 5.0 experience covers a case."""
    if not _table_exists(conn, "learn_skills"):
        return []
    cand_payload: dict[str, Any] | None = None
    if row_or_payload is not None:
        if isinstance(row_or_payload, dict) and "schema" in row_or_payload and "role" in row_or_payload:
            cand_payload = row_or_payload
        else:
            try:
                cand_payload = _read_experience(row_or_payload)
            except (ValueError, KeyError, TypeError):
                cand_payload = None
    if cand_payload is None:
        return []
    skill_rows = conn.execute(
        "SELECT * FROM learn_skills WHERE project=? AND state='active' ORDER BY activated DESC, created DESC, id ASC",
        (repo,),
    ).fetchall()
    if not skill_rows:
        return []
    exp_entries: list[tuple[dict[str, Any], str]] = []
    for er in exp_inc_rows or []:
        try:
            ed_doc = _read_experience(er)
            ed_mode = str(er["deployed_mode"] or ed_doc.get("deployed_mode") or "skill")
            exp_entries.append((ed_doc, ed_mode))
        except (ValueError, KeyError, TypeError):
            continue

    uncovered_methods: set[str] = set()
    if live_cases:
        from . import experience_retrieval as retrieval

        for task_d, contract_d in live_cases:
            if not isinstance(task_d, dict):
                continue
            if any(
                retrieval.task_is_eligible_for_experience(
                    ed, task_d, deployed_mode=em, contract=contract_d
                )[0]
                for ed, em in exp_entries
            ):
                continue
            if not retrieval.is_readonly_task(task_d, contract=contract_d):
                m_live = remember.method_for(task_d)
                if m_live:
                    uncovered_methods.add(m_live)
    elif cases_manifest:
        for cm in cases_manifest:
            if not isinstance(cm, dict):
                continue
            if any(
                _incumbent_definitely_covers_manifest_case(ed, em, cm, cand_payload)
                for ed, em in exp_entries
            ):
                continue
            if "legacy_method" in cm:
                m_cm = cm.get("legacy_method")
                if isinstance(m_cm, str) and m_cm:
                    uncovered_methods.add(m_cm)
            elif not exp_entries:
                dom_fb = str(cand_payload.get("domain") or "")
                if dom_fb in learning._METHODS:
                    uncovered_methods.add(dom_fb)
    else:
        if not any(
            experience_subsumes_incumbent(ed, cand_payload, incumbent_mode=em)
            for ed, em in exp_entries
        ):
            dom = str(cand_payload.get("domain") or "")
            if dom in learning._METHODS:
                uncovered_methods.add(dom)
            else:
                inferred_m = remember.method_for(
                    {
                        "kind": "code",
                        "subject": str(cand_payload.get("trigger") or ""),
                        "description": f"{cand_payload.get('failure_signature', '')} {cand_payload.get('remedy', '')}",
                    }
                )
                if inferred_m:
                    uncovered_methods.add(inferred_m)

    if not uncovered_methods:
        return []
    out: list[tuple[Any, dict[str, Any]]] = []
    for srow in skill_rows:
        if not learning._usable(conn, repo, srow):
            continue
        try:
            sdoc = learning._read(srow)
        except (ValueError, KeyError, TypeError):
            continue
        if (
            sdoc.get("role") == cand_payload.get("role")
            and sdoc.get("config") == cand_payload.get("config")
            and sdoc.get("method") in uncovered_methods
        ):
            out.append((srow, sdoc))
    return out


def find_incumbent_row_in_conn(
    conn,
    repo: str,
    row_or_payload: Any = None,
    *,
    family: str | None = None,
    exclude_id: str | None = None,
) -> Any | None:
    competing = find_competing_incumbents_in_conn(
        conn, repo, row_or_payload, family=family, exclude_id=exclude_id
    )
    return competing[0] if competing else None


def incumbent_signature_for_rows(
    inc_rows: list[Any],
    legacy_skills: list[tuple[Any, dict[str, Any]]] | None = None,
) -> tuple[str | None, str | None, str | None]:
    leg_list = list(legacy_skills or [])
    if not inc_rows and not leg_list:
        return None, None, None
    if len(inc_rows) == 1 and not leg_list:
        inc = inc_rows[0]
        inc_mode = str(inc["deployed_mode"])
        try:
            inc_doc = _read_experience(inc)
            inc_body = extract.effective_experience_body(inc_doc, deployed_mode=inc_mode)
        except (ValueError, KeyError, TypeError):
            return str(inc["id"]), inc_mode, None
        inc_sha = hashlib.sha256(inc_body.encode("utf-8")).hexdigest()
        return str(inc["id"]), inc_mode, inc_sha
    if not inc_rows and len(leg_list) == 1:
        _, sdoc = leg_list[0]
        sbody = str(sdoc["body"])
        return f"legacy:{sdoc['id']}", "legacy_skill", hashlib.sha256(sbody.encode("utf-8")).hexdigest()
    ids: list[str] = []
    modes: list[str] = []
    parts: list[str] = []
    for inc in inc_rows:
        iid = str(inc["id"])
        imode = str(inc["deployed_mode"])
        ids.append(iid)
        modes.append(imode)
        try:
            inc_doc = _read_experience(inc)
            inc_body = extract.effective_experience_body(inc_doc, deployed_mode=imode)
        except (ValueError, KeyError, TypeError):
            return ",".join(ids), ",".join(modes), None
        parts.append(f"{iid}:{imode}:{inc_body}")
    for _, sdoc in leg_list:
        lid = f"legacy:{sdoc['id']}"
        lmode = "legacy_skill"
        lbody = str(sdoc["body"])
        ids.append(lid)
        modes.append(lmode)
        parts.append(f"{lid}:{lmode}:{lbody}")
    combined_sha = hashlib.sha256("\n---\n".join(parts).encode("utf-8")).hexdigest()
    return ",".join(ids), ",".join(modes), combined_sha


def _incumbent_signature_in_conn(
    conn, repo: str, family: str, exclude_id: str, *, row: Any = None
) -> tuple[str | None, str | None, str | None]:
    competing = find_competing_incumbents_in_conn(
        conn, repo, row, family=family, exclude_id=exclude_id
    )
    return incumbent_signature_for_rows(competing)


def _trusted_trial_status_in_conn(
    conn,
    repo: str,
    row,
    *,
    expected_mode: str | None = None,
    check_incumbent: bool = False,
    expected_worker_config: str | None = None,
) -> str | None:
    if not _table_exists(conn, "learn_trials"):
        return "missing_trusted_trial"
    try:
        payload = _read_experience(row)
    except (ValueError, KeyError, TypeError):
        return "experience_content_drift"
    exp_body_sha = hashlib.sha256(payload["body"].encode("utf-8")).hexdigest()
    target_mode = str(expected_mode or row["deployed_mode"] or "skill")
    is_planner = payload.get("role") == "planner"
    competing_inc_rows = (
        find_competing_incumbents_in_conn(
            conn, repo, row, family=str(row["family"]), exclude_id=str(row["id"])
        )
        if check_incumbent
        else []
    )
    competing_leg_skills = (
        find_competing_legacy_skills_in_conn(
            conn, repo, row, exp_inc_rows=competing_inc_rows
        )
        if check_incumbent
        else []
    )
    inc_sig = (
        incumbent_signature_for_rows(competing_inc_rows, legacy_skills=competing_leg_skills)
        if check_incumbent
        else (None, None, None)
    )
    inc_worker_cfg: str | None = None
    if check_incumbent and is_planner and competing_inc_rows:
        inc_cfgs: set[str] = set()
        for inc_row in competing_inc_rows:
            iw = evaluated_worker_config_in_conn(conn, repo, inc_row)
            if iw is None:
                return "missing_trusted_trial"
            inc_cfgs.add(iw)
        if len(inc_cfgs) > 1:
            return "worker_config_mismatch"
        inc_worker_cfg = next(iter(inc_cfgs))

    trows = conn.execute(
        """SELECT * FROM learn_trials
           WHERE project=? AND skill=? AND status='settled'""",
        (repo, row["id"]),
    ).fetchall()
    found_passing = False
    found_worker_mismatch = False
    for tr in trows:
        res = learning.trusted_trial_receipt_doc(tr, for_experience=True)
        if res is None:
            continue
        if "recommended_arm" not in res or str(res.get("recommended_arm")) != target_mode:
            continue
        if "experience_body_sha256" not in res or str(res.get("experience_body_sha256")) != exp_body_sha:
            continue
        if not all(k in res for k in ("incumbent_id", "incumbent_mode", "incumbent_body_sha256")):
            continue
        tr_manifest = res.get("cases_manifest") if isinstance(res.get("cases_manifest"), list) else None
        tr_inc_rows = (
            find_competing_incumbents_in_conn(
                conn,
                repo,
                row,
                family=str(row["family"]),
                exclude_id=str(row["id"]),
                cases_manifest=tr_manifest,
            )
            if check_incumbent
            else competing_inc_rows
        )
        tr_leg_skills = (
            find_competing_legacy_skills_in_conn(
                conn,
                repo,
                row,
                exp_inc_rows=tr_inc_rows,
                cases_manifest=tr_manifest,
            )
            if check_incumbent
            else competing_leg_skills
        )
        tr_inc_sig = (
            incumbent_signature_for_rows(tr_inc_rows, legacy_skills=tr_leg_skills)
            if check_incumbent
            else inc_sig
        )
        tr_inc_worker_cfg = inc_worker_cfg
        if check_incumbent and is_planner and tr_inc_rows:
            tr_cfgs: set[str] = set()
            missing_tr_inc_w = False
            for tr_ir in tr_inc_rows:
                tiw = evaluated_worker_config_in_conn(conn, repo, tr_ir)
                if tiw is None:
                    missing_tr_inc_w = True
                    break
                tr_cfgs.add(tiw)
            if missing_tr_inc_w:
                return "missing_trusted_trial"
            if len(tr_cfgs) > 1:
                return "worker_config_mismatch"
            tr_inc_worker_cfg = next(iter(tr_cfgs))
        if is_planner:
            w_cfg = res.get("worker_config")
            if not isinstance(w_cfg, str) or not w_cfg.strip():
                continue
            if expected_worker_config is not None and w_cfg != expected_worker_config:
                found_worker_mismatch = True
                continue
            if tr_inc_worker_cfg is not None and w_cfg != tr_inc_worker_cfg:
                found_worker_mismatch = True
                continue
        found_passing = True
        if not check_incumbent:
            return None
        if (
            res.get("incumbent_id") == tr_inc_sig[0]
            and res.get("incumbent_mode") == tr_inc_sig[1]
            and res.get("incumbent_body_sha256") == tr_inc_sig[2]
        ):
            return None
    if check_incumbent and found_passing:
        return "stale_incumbent_comparison"
    if found_worker_mismatch:
        return "worker_config_mismatch"
    return "missing_trusted_trial"


def evaluated_worker_config_in_conn(conn, repo: str, row) -> str | None:
    """Return the worker profile fingerprint verified by ``row``'s passing trusted trial."""
    if not _table_exists(conn, "learn_trials"):
        return None
    try:
        payload = _read_experience(row)
    except (ValueError, KeyError, TypeError):
        return None
    exp_body_sha = hashlib.sha256(payload["body"].encode("utf-8")).hexdigest()
    target_mode = str(row["deployed_mode"] or "skill")
    for tr in conn.execute(
        """SELECT * FROM learn_trials
           WHERE project=? AND skill=? AND status='settled'
           ORDER BY started DESC""",
        (repo, row["id"]),
    ).fetchall():
        res = learning.trusted_trial_receipt_doc(tr, for_experience=True)
        if (
            res is not None
            and res.get("recommended_arm") == target_mode
            and res.get("experience_body_sha256") == exp_body_sha
            and all(k in res for k in ("incumbent_id", "incumbent_mode", "incumbent_body_sha256"))
        ):
            w_cfg = res.get("worker_config")
            if isinstance(w_cfg, str) and w_cfg.strip():
                return w_cfg
    return None


def _has_passing_trusted_trial_in_conn(conn, repo: str, exp_id: str) -> bool:
    if not _table_exists(conn, "learn_experiences"):
        return False
    row = conn.execute(
        "SELECT * FROM learn_experiences WHERE project=? AND id=?", (repo, exp_id)
    ).fetchone()
    if row is None:
        return False
    return _trusted_trial_status_in_conn(conn, repo, row, check_incumbent=False) is None


def _demote_stale_challengers_in_conn(
    conn, repo: str, family: str | None = None, *, now: float | None = None
) -> list[str]:
    """Reset any non-active challenger whose trusted trial no longer matches its competing active incumbent(s)."""
    _ = family
    now_ts = time.time() if now is None else float(now)
    demoted: list[str] = []
    challengers = conn.execute(
        """SELECT * FROM learn_experiences
           WHERE project=? AND state IN ('qualified', 'shadow', 'canary')""",
        (repo,),
    ).fetchall()
    for ch in challengers:
        status = _trusted_trial_status_in_conn(
            conn, repo, ch, expected_mode=str(ch["deployed_mode"]), check_incumbent=True
        )
        if status == "stale_incumbent_comparison":
            conn.execute(
                """UPDATE learn_experiences
                   SET state='candidate', canary_percent=0, activated=?,
                       reason='stale_incumbent_reevaluation_required'
                   WHERE project=? AND id=?""",
                (now_ts, repo, ch["id"]),
            )
            demoted.append(str(ch["id"]))
    return demoted


def _is_tamper_rejection_reason(rej: str) -> bool:
    rej_clean = str(rej or "").lower().replace("test_tampering_range_unreadable", "")
    return "tamper" in rej_clean


def _experience_retire_reason(
    conn, repo: str, row, live_refs: set[str], *, now: float | None = None
) -> str | None:
    try:
        payload = _read_experience(row)
    except (ValueError, KeyError, TypeError):
        return "experience_content_drift"
    if not set(payload["evidence_refs"]) <= live_refs:
        return "evidence_revoked_or_challenged"
    if any(learning._counterexample(conn, repo, gid) for gid in payload.get("goal_ids", [])):
        return "source_counterexample"
    if str(row["state"]) == "candidate":
        now_ts = time.time() if now is None else float(now)
        candidate_since = float(row["created"])
        if (
            str(row["reason"] or "") == "stale_incumbent_reevaluation_required"
            and _has_passing_trusted_trial_in_conn(conn, repo, str(row["id"]))
        ):
            if row["activated"] is not None:
                candidate_since = max(candidate_since, float(row["activated"]))
            manifests_to_check: list[list[dict[str, Any]] | None] = [None]
            if _table_exists(conn, "learn_trials"):
                exp_body_sha = hashlib.sha256(payload["body"].encode("utf-8")).hexdigest()
                for tr_r in conn.execute(
                    """SELECT * FROM learn_trials
                       WHERE project=? AND skill=? AND status='settled'
                       ORDER BY started DESC""",
                    (repo, row["id"]),
                ).fetchall():
                    tr_doc = learning.trusted_trial_receipt_doc(tr_r, for_experience=True)
                    if tr_doc is not None and tr_doc.get("experience_body_sha256") == exp_body_sha:
                        tr_man = tr_doc.get("cases_manifest")
                        if isinstance(tr_man, list):
                            manifests_to_check.append(tr_man)
            for man_chk in manifests_to_check:
                comp_inc_rows = find_competing_incumbents_in_conn(
                    conn,
                    repo,
                    row,
                    family=str(row["family"]),
                    exclude_id=str(row["id"]),
                    cases_manifest=man_chk,
                )
                comp_leg_pairs = find_competing_legacy_skills_in_conn(
                    conn,
                    repo,
                    row,
                    exp_inc_rows=comp_inc_rows,
                    cases_manifest=man_chk,
                )
                for c_row in comp_inc_rows:
                    act_ts = float(c_row["activated"] or 0.0)
                    if act_ts > candidate_since:
                        candidate_since = act_ts
                for leg_row, _leg_doc in comp_leg_pairs:
                    leg_act_ts = float(leg_row["activated"] or 0.0)
                    if leg_act_ts > candidate_since:
                        candidate_since = leg_act_ts
        if now_ts - candidate_since > 14 * learning.DAY:
            return "expired_candidate"
    if row["state"] in ("qualified", "shadow", "canary", "active", "retired"):
        trial_err = _trusted_trial_status_in_conn(
            conn,
            repo,
            row,
            expected_mode=str(row["deployed_mode"]),
            check_incumbent=False,
        )
        if trial_err is not None:
            return trial_err
    if _table_exists(conn, "learn_experience_uses"):
        has_resolved_col = "resolved_at" in {
            r["name"] for r in conn.execute("PRAGMA table_info(learn_experience_uses)")
        }
        resolved_expr = (
            "COALESCE(u.resolved_at, a.updated_at, u.created)"
            if has_resolved_col
            else "COALESCE(a.updated_at, u.created)"
        )
        prod_uses = conn.execute(
            f"""SELECT u.phase, u.observably_used, u.goal_id, u.outcome, u.created,
                       a.status, a.rejection_reason,
                       {resolved_expr} AS resolved_ts
                FROM learn_experience_uses u
                LEFT JOIN attempts a ON a.attempt_id=u.dispatch
                WHERE u.project=? AND u.experience_id=?
                  AND u.phase IN ('matched', 'loaded', 'uncertain')
                ORDER BY resolved_ts DESC, u.created DESC, u.rowid DESC""",
            (repo, row["id"]),
        ).fetchall()
        # Any SINGLE confirmed counterexample, duplicate effect, tampering, or budget breach across
        # matched / loaded / uncertain production dispatches triggers immediate rollback!
        for u in prod_uses:
            if (
                u["outcome"] in ("counterexample", "duplicate_effect")
                or int(u["observably_used"] or 0) == -2
                or learning._counterexample(conn, repo, u["goal_id"])
            ):
                return "runtime_counterexample"
            rej = str(u["rejection_reason"] or "")
            if _is_tamper_rejection_reason(rej):
                return "runtime_counterexample"
            if u["outcome"] == "cost_overrun" or _is_budget_overrun_reason(rej):
                return "runtime_cost_overrun"
        dispatched_uses = [u for u in prod_uses if u["phase"] in ("loaded", "uncertain")]
        # Evaluate ALL chronological adjacent pairs of RESOLVED outcomes (including terminal failed/timed_out
        # uncertain dispatches, while excluding genuinely unresolved attempts) so neither pending dispatches,
        # consecutive CLI timeouts, nor a later concurrent success can mask 2 consecutive failures!
        resolved_uses = [
            u
            for u in dispatched_uses
            if u["status"] in ("verified", "timed_out", "rejected", "failed")
            or u["outcome"] in ("verified", "failed")
        ]

        def _is_failed_use(u) -> bool:
            return u["status"] in ("timed_out", "rejected", "failed") or u["outcome"] == "failed"

        if any(
            _is_failed_use(resolved_uses[i]) and _is_failed_use(resolved_uses[i + 1])
            for i in range(len(resolved_uses) - 1)
        ):
            return "consecutive_failures"
        if row["state"] in ("active", "canary") and row["activated"]:
            latest_created = max(
                [float(row["activated"]), *(float(u["created"]) for u in dispatched_uses)]
            )
            if time.time() - latest_created > 30 * learning.DAY:
                return "idle"
    return None


def _fallback_experience(conn, repo: str, row, reason: str, live_refs: set[str]) -> str | None:
    was_active = row["state"] == "active"
    conn.execute(
        "UPDATE learn_experiences SET state='disabled', canary_percent=0, reason=? WHERE project=? AND id=?",
        (reason, repo, row["id"]),
    )
    # If a canary challenger failed while an active incumbent already exists, keep the incumbent untouched!
    existing_active = find_incumbent_row_in_conn(
        conn, repo, row, family=str(row["family"]), exclude_id=str(row["id"])
    )
    if existing_active is not None and not was_active:
        return str(existing_active["id"])
    if not was_active:
        return None

    try:
        row_payload = _read_experience(row)
    except (ValueError, KeyError, TypeError):
        row_payload = None

    root_branches = [p.strip() for p in str(row["parent"] or "").split(",") if p.strip()]
    seen = {str(row["id"])}
    restored_ids: list[str] = []
    queue: deque[tuple[Any, dict[str, Any] | None, str]] = deque(
        (row, row_payload, p) for p in root_branches if p not in seen
    )
    while queue:
        edge_child_row, edge_child_payload, cand_parent_id = queue.popleft()
        if cand_parent_id in seen:
            continue
        seen.add(cand_parent_id)
        prior = conn.execute(
            "SELECT * FROM learn_experiences WHERE project=? AND id=?", (repo, cand_parent_id)
        ).fetchone()
        if prior is None:
            continue
        prior_payload: dict[str, Any] | None = None
        try:
            prior_payload = _read_experience(prior)
        except (ValueError, KeyError, TypeError):
            prior_payload = None
        if prior["family"] != edge_child_row["family"]:
            if (
                edge_child_payload is None
                or prior_payload is None
                or not experience_subsumes_incumbent(
                    edge_child_payload,
                    prior_payload,
                    challenger_mode=str(edge_child_row["deployed_mode"]),
                    incumbent_mode=str(prior["deployed_mode"]),
                )
            ):
                continue
        if prior["state"] == "retired" and _experience_retire_reason(conn, repo, prior, live_refs) is None:
            restore_state = prior["prior_state"] if prior["prior_state"] in ("active", "canary") else "active"
            family_occupied = conn.execute(
                "SELECT 1 FROM learn_experiences WHERE project=? AND family=? AND state=? LIMIT 1",
                (repo, prior["family"], restore_state),
            ).fetchone()
            subsumed_by_live_active = False
            if prior_payload is not None:
                live_actives = conn.execute(
                    "SELECT * FROM learn_experiences WHERE project=? AND state='active'",
                    (repo,),
                ).fetchall()
                for act_row in live_actives:
                    try:
                        act_doc = _read_experience(act_row)
                    except (ValueError, KeyError, TypeError):
                        continue
                    if experience_subsumes_incumbent(
                        act_doc,
                        prior_payload,
                        challenger_mode=str(act_row["deployed_mode"]),
                        incumbent_mode=str(prior["deployed_mode"]),
                    ):
                        subsumed_by_live_active = True
                        break
            if subsumed_by_live_active:
                # Already completely superseded by a surviving live active experience -> prune this ancestor subtree
                # while continuing to process sibling branches remaining in `queue` (`SB-R46-P1-01` & `R46-P1-01`).
                continue
            if family_occupied is None:
                restore_pct = (
                    int(prior["prior_canary_percent"])
                    if restore_state == "canary" and 1 <= int(prior["prior_canary_percent"] or 0) <= 99
                    else (100 if restore_state == "active" else 0)
                )
                conn.execute(
                    """UPDATE learn_experiences
                       SET state=?, canary_percent=?, reason='rollback', activated=?
                       WHERE project=? AND id=?""",
                    (restore_state, restore_pct, time.time(), repo, cand_parent_id),
                )
                restored_ids.append(str(cand_parent_id))
                # Do NOT expand `cand_parent_id`'s older ancestors once restored, but continue restoring siblings in `queue`!
                continue
        for next_p in (p.strip() for p in str(prior["parent"] or "").split(",") if p.strip()):
            if next_p not in seen:
                queue.append((prior, prior_payload, next_p))

    _demote_stale_challengers_in_conn(conn, repo, str(row["family"]))
    if restored_ids:
        return restored_ids[0]
    live_fallback = find_incumbent_row_in_conn(
        conn, repo, row, family=str(row["family"]), exclude_id=str(row["id"])
    )
    if live_fallback is not None:
        return str(live_fallback["id"])
    return None


def audit_experiences(conn, repo: str) -> list[dict[str, Any]]:
    """Audit project experiences, preserving irreversible safety outcomes and rolling back immediately."""
    if not _table_exists(conn, "learn_experiences"):
        return []
    now = time.time()
    if _table_exists(conn, "learn_extractions"):
        conn.execute(
            "UPDATE learn_extractions SET status='unknown' WHERE project=? AND status='running' AND expires<=?",
            (repo, now),
        )
    if _table_exists(conn, "learn_experience_uses"):
        _ensure_use_columns_in_conn(conn)
        # Recover orphaned 'matched' worker observations (e.g. crash/exception after dispatch) using
        # authoritative terminal attempt evidence (while excluding preflight skips).
        if _table_exists(conn, "attempts"):
            conn.execute(
                """UPDATE learn_experience_uses
                   SET phase = CASE
                     WHEN (
                       COALESCE((SELECT a.rejection_reason FROM attempts a WHERE a.attempt_id=dispatch), '') LIKE 'preflight_skipped%'
                       OR COALESCE((SELECT a.rejection_reason FROM attempts a WHERE a.attempt_id=dispatch), '') LIKE 'missing required API key%'
                       OR COALESCE((SELECT a.rejection_reason FROM attempts a WHERE a.attempt_id=dispatch), '') LIKE 'profile % has invalid base_url%'
                       OR COALESCE((SELECT a.rejection_reason FROM attempts a WHERE a.attempt_id=dispatch), '') LIKE 'prompt exceeds%'
                       OR COALESCE((SELECT a.rejection_reason FROM attempts a WHERE a.attempt_id=dispatch), '') LIKE '%binary not found%'
                       OR COALESCE((SELECT a.rejection_reason FROM attempts a WHERE a.attempt_id=dispatch), '') = 'unsupported_hard_budget_worker'
                     ) THEN 'not_sent'
                     WHEN LOWER(TRIM(COALESCE((SELECT a.usage_source FROM attempts a WHERE a.attempt_id=dispatch),''),?)) IN ('','reserved','estimated','unknown','unmeasured')
                     THEN 'uncertain'
                     ELSE 'loaded'
                   END
                   WHERE project=? AND role='worker' AND phase='matched'
                     AND EXISTS (
                       SELECT 1 FROM attempts a
                       WHERE a.attempt_id=learn_experience_uses.dispatch
                         AND a.status IN ('verified', 'rejected', 'timed_out', 'failed')
                     )""",
                (remember.SQLITE_UNICODE_WHITESPACE, repo),
            )
        # Sync attempt outcomes WITHOUT overwriting irreversible counterexample / duplicate_effect / cost_overrun flags!
        conn.execute(
            """UPDATE learn_experience_uses SET
               outcome = CASE
                 WHEN outcome IN ('counterexample', 'duplicate_effect', 'cost_overrun') THEN outcome
                 WHEN (
                   LOWER(COALESCE((SELECT a.rejection_reason FROM attempts a WHERE a.attempt_id=dispatch), '')) NOT LIKE '%stay within budget%'
                   AND (
                     LOWER(COALESCE((SELECT a.rejection_reason FROM attempts a WHERE a.attempt_id=dispatch), '')) LIKE '%budget_cap_exceeded%'
                     OR LOWER(COALESCE((SELECT a.rejection_reason FROM attempts a WHERE a.attempt_id=dispatch), '')) LIKE '%budget cap exceeded%'
                     OR LOWER(COALESCE((SELECT a.rejection_reason FROM attempts a WHERE a.attempt_id=dispatch), '')) LIKE '%budget cap reached%'
                     OR LOWER(COALESCE((SELECT a.rejection_reason FROM attempts a WHERE a.attempt_id=dispatch), '')) LIKE '%exceeded max_budget_usd%'
                     OR LOWER(COALESCE((SELECT a.rejection_reason FROM attempts a WHERE a.attempt_id=dispatch), '')) LIKE '%budget_violation%'
                     OR LOWER(COALESCE((SELECT a.rejection_reason FROM attempts a WHERE a.attempt_id=dispatch), '')) LIKE '%exceeds single-turn budget ceiling%'
                   )
                 ) THEN 'cost_overrun'
                 WHEN REPLACE(LOWER(COALESCE((SELECT a.rejection_reason FROM attempts a WHERE a.attempt_id=dispatch), '')), 'test_tampering_range_unreadable', '') LIKE '%tamper%' THEN 'counterexample'
                 WHEN outcome = 'failed' THEN 'failed'
                 ELSE CASE (SELECT a.status FROM attempts a WHERE a.attempt_id=dispatch)
                   WHEN 'verified' THEN 'verified'
                   WHEN 'rejected' THEN 'failed'
                   WHEN 'timed_out' THEN 'failed'
                   WHEN 'failed' THEN 'failed'
                   ELSE outcome END
               END,
               cost_usd = COALESCE(
                 (SELECT CASE WHEN a.usage_source IS NOT NULL AND LOWER(TRIM(a.usage_source,?)) NOT IN ('','reserved','estimated','unknown','unmeasured') THEN a.actual_usd END FROM attempts a WHERE a.attempt_id=dispatch),
                 cost_usd
               ),
               resolved_at = COALESCE(
                 resolved_at,
                 (
                   SELECT CASE
                     WHEN a.status IN ('verified', 'rejected', 'timed_out', 'failed') THEN a.updated_at
                   END
                   FROM attempts a WHERE a.attempt_id=dispatch
                 )
               )
               WHERE project=? AND role='worker' AND phase IN ('loaded', 'uncertain')""",
            (remember.SQLITE_UNICODE_WHITESPACE, repo),
        )
        for eu_row in conn.execute(
            """SELECT eu.dispatch, eu.phase, eu.cost_usd, a.status AS attempt_status, a.actual_usd, a.usage_source
               FROM learn_experience_uses eu
               JOIN attempts a ON a.attempt_id = eu.dispatch
               WHERE eu.project=? AND eu.role='worker' AND eu.phase IN ('loaded', 'uncertain')""",
            (repo,),
        ).fetchall():
            att_status = str(eu_row["attempt_status"] or "")
            raw_us = eu_row["usage_source"]
            if att_status in ("reserved", "running"):
                continue
            has_measured_usage = (
                eu_row["actual_usd"] is not None
                and learning.is_affirmative_measured_usage_source(raw_us)
            )
            if not has_measured_usage:
                if eu_row["phase"] != "uncertain" or eu_row["cost_usd"] is not None:
                    conn.execute(
                        "UPDATE learn_experience_uses SET phase='uncertain', cost_usd=NULL WHERE project=? AND dispatch=? AND role='worker'",
                        (repo, eu_row["dispatch"]),
                    )
        # Supersede any earlier 'offered' initial-plan drafts on the same goal so at most ONE
        # sealed initial plan observation per goal can ever upgrade on goal completion/abortion!
        conn.execute(
            """UPDATE learn_experience_uses
               SET phase = 'not_sent'
               WHERE project=? AND role='planner' AND phase='offered'
                 AND rowid != (
                   SELECT u2.rowid FROM learn_experience_uses u2
                   WHERE u2.project=learn_experience_uses.project
                     AND u2.goal_id=learn_experience_uses.goal_id
                     AND u2.role='planner'
                     AND u2.phase='offered'
                   ORDER BY u2.created DESC, u2.rowid DESC
                   LIMIT 1
                 )""",
            (repo,),
        )
        # If a goal was sealed via Kapi 5.0+ `store.start` (which records a JSON string `$.adopted_offer`
        # on `goal.started`), any un-adopted leftover `phase='offered'` row MUST transition to `not_sent`
        # while preserving historical pre-5.0 events that omitted `adopted_offer` (`json_type IS NULL`)!
        if _table_exists(conn, "events"):
            conn.execute(
                """UPDATE learn_experience_uses
                   SET phase = 'not_sent'
                   WHERE project=? AND role='planner' AND phase='offered'
                     AND (
                       SELECT json_type(ev.payload_json, '$.adopted_offer')
                       FROM events ev
                       WHERE ev.goal_id=learn_experience_uses.goal_id AND ev.kind='goal.started'
                       ORDER BY ev.seq DESC LIMIT 1
                     ) = 'text'
                     AND (
                       SELECT json_extract(ev.payload_json, '$.adopted_offer')
                       FROM events ev
                       WHERE ev.goal_id=learn_experience_uses.goal_id AND ev.kind='goal.started'
                       ORDER BY ev.seq DESC LIMIT 1
                     ) != learn_experience_uses.dispatch""",
                (repo,),
            )
        # Reconcile orphaned autonomous-replan auxiliary reservations reclaimed after a daemon crash
        # (`R23-P2-02` & `R24-P1-04`, covering crashes BOTH before `observe` at `matched/unknown` AND after
        # `observe` before `apply_replan` at `loaded/unknown` or `uncertain/unknown`) while skipping any
        # replan whose `goal.replanned` event already committed!
        not_applied_clause = (
            """AND NOT EXISTS (
                 SELECT 1 FROM events evp
                 WHERE evp.goal_id=learn_experience_uses.goal_id
                   AND evp.kind='goal.replanned'
                   AND json_extract(evp.payload_json, '$.reservation_id') = learn_experience_uses.dispatch
               )"""
            if _table_exists(conn, "events")
            else ""
        )
        if _table_exists(conn, "budget_ledger"):
            conn.execute(
                f"""UPDATE learn_experience_uses
                   SET phase = 'uncertain',
                       outcome = CASE
                         WHEN outcome IN ('counterexample', 'duplicate_effect', 'cost_overrun') THEN outcome
                         ELSE 'failed'
                       END,
                       resolved_at = COALESCE(
                         resolved_at,
                         (
                           SELECT bl.created_at FROM budget_ledger bl
                           WHERE bl.goal_id=learn_experience_uses.goal_id
                             AND bl.entry_type='settle'
                             AND bl.note='reclaimed:' || learn_experience_uses.dispatch
                           ORDER BY bl.created_at ASC LIMIT 1
                         ),
                         ?
                       )
                   WHERE project=? AND role='planner'
                     AND phase IN ('matched', 'loaded', 'uncertain')
                     AND outcome='unknown'
                     AND dispatch NOT LIKE 'plan-%'
                     {not_applied_clause}
                     AND EXISTS (
                       SELECT 1 FROM budget_ledger bl
                       WHERE bl.goal_id=learn_experience_uses.goal_id
                         AND bl.entry_type='settle'
                         AND bl.note='reclaimed:' || learn_experience_uses.dispatch
                     )""",
                (now, repo),
            )
            conn.execute(
                f"""UPDATE learn_experience_uses
                   SET phase = 'not_sent',
                       resolved_at = COALESCE(
                         resolved_at,
                         (
                           SELECT bl.created_at FROM budget_ledger bl
                           WHERE bl.goal_id=learn_experience_uses.goal_id
                             AND bl.entry_type='release'
                             AND bl.note='release:' || learn_experience_uses.dispatch
                           ORDER BY bl.created_at ASC LIMIT 1
                         ),
                         ?
                       )
                   WHERE project=? AND role='planner'
                     AND phase='matched'
                     AND outcome='unknown'
                     AND dispatch NOT LIKE 'plan-%'
                     {not_applied_clause}
                     AND EXISTS (
                       SELECT 1 FROM budget_ledger bl
                       WHERE bl.goal_id=learn_experience_uses.goal_id
                         AND bl.entry_type='release'
                         AND bl.note='release:' || learn_experience_uses.dispatch
                     )
                     AND NOT EXISTS (
                       SELECT 1 FROM budget_ledger bl2
                       WHERE bl2.goal_id=learn_experience_uses.goal_id
                         AND bl2.entry_type='settle'
                         AND bl2.note='reclaimed:' || learn_experience_uses.dispatch
                     )""",
                (now, repo),
            )
        if _table_exists(conn, "events"):
            conn.execute(
                f"""UPDATE learn_experience_uses
                   SET phase = 'uncertain',
                       outcome = CASE
                         WHEN outcome IN ('counterexample', 'duplicate_effect', 'cost_overrun') THEN outcome
                         ELSE 'failed'
                       END,
                       resolved_at = COALESCE(
                         resolved_at,
                         (
                           SELECT ev.created_at FROM events ev
                           WHERE ev.goal_id=learn_experience_uses.goal_id
                             AND ev.kind='goal.replan_reclaimed'
                             AND json_extract(ev.payload_json, '$.reservation_id') = learn_experience_uses.dispatch
                           ORDER BY ev.seq ASC LIMIT 1
                         ),
                         ?
                       )
                   WHERE project=? AND role='planner'
                     AND phase IN ('matched', 'loaded', 'uncertain')
                     AND outcome='unknown'
                     AND dispatch NOT LIKE 'plan-%'
                     {not_applied_clause}
                     AND EXISTS (
                       SELECT 1 FROM events ev
                       WHERE ev.goal_id=learn_experience_uses.goal_id
                         AND ev.kind='goal.replan_reclaimed'
                         AND json_extract(ev.payload_json, '$.reservation_id') = learn_experience_uses.dispatch
                     )""",
                (now, repo),
            )
        # Synchronize BOTH initial planner offers (`plan-%`) AND applied autonomous replans (`goal.replanned`
        # matching `$.reservation_id = dispatch`, `R24-P1-03`) against authoritative Goal outcomes, preserving
        # the immutable first resolution timestamp `resolved_at`!
        applied_replan_expr = (
            """(
                 dispatch NOT LIKE 'plan-%'
                 AND phase IN ('matched', 'loaded', 'uncertain')
                 AND EXISTS (
                   SELECT 1 FROM events evp
                   WHERE evp.goal_id=learn_experience_uses.goal_id
                     AND evp.kind='goal.replanned'
                     AND json_extract(evp.payload_json, '$.reservation_id') = learn_experience_uses.dispatch
                 )
               )"""
            if _table_exists(conn, "events")
            else "0"
        )
        goal_verified_expr = """(
          (SELECT g.phase FROM goals g WHERE g.goal_id=learn_experience_uses.goal_id) = 'verified'
          AND (
            (SELECT g.contract_json FROM goals g WHERE g.goal_id=learn_experience_uses.goal_id) IS NULL
            OR (SELECT g.final_json FROM goals g WHERE g.goal_id=learn_experience_uses.goal_id) IS NOT NULL
          )
        )"""
        goal_aborted_expr = "(SELECT g.phase FROM goals g WHERE g.goal_id=learn_experience_uses.goal_id) = 'aborted'"
        eligible_planner_expr = f"""(
          (phase IN ('loaded', 'matched') AND dispatch LIKE 'plan-%')
          OR (
            phase = 'offered'
            AND (SELECT g.start_key FROM goals g WHERE g.goal_id=learn_experience_uses.goal_id) IS NOT NULL
          )
          OR {applied_replan_expr}
        )"""
        conn.execute(
            f"""UPDATE learn_experience_uses SET
               phase = CASE
                 WHEN (
                   (phase = 'matched' AND dispatch LIKE 'plan-%')
                   OR (
                     phase = 'offered'
                     AND (SELECT g.start_key FROM goals g WHERE g.goal_id=learn_experience_uses.goal_id) IS NOT NULL
                   )
                   OR (phase = 'matched' AND {applied_replan_expr})
                 )
                 AND ({goal_verified_expr} OR {goal_aborted_expr})
                 THEN 'loaded'
                 ELSE phase
               END,
               outcome = CASE
                 WHEN outcome IN ('counterexample', 'duplicate_effect', 'cost_overrun', 'failed') THEN outcome
                 WHEN {eligible_planner_expr} AND {goal_verified_expr}
                 THEN 'verified'
                 WHEN {eligible_planner_expr} AND {goal_aborted_expr}
                 THEN 'failed'
                 ELSE outcome
               END,
               resolved_at = CASE
                 WHEN outcome = 'unknown' AND {eligible_planner_expr} AND ({goal_verified_expr} OR {goal_aborted_expr})
                 THEN COALESCE((SELECT g.updated_at FROM goals g WHERE g.goal_id=learn_experience_uses.goal_id), ?)
                 WHEN resolved_at IS NOT NULL THEN resolved_at
                 WHEN {eligible_planner_expr} AND ({goal_verified_expr} OR {goal_aborted_expr})
                 THEN COALESCE((SELECT g.updated_at FROM goals g WHERE g.goal_id=learn_experience_uses.goal_id), ?)
                 ELSE resolved_at
               END
               WHERE project=? AND role='planner' AND phase IN ('loaded', 'matched', 'offered', 'uncertain')""",
            (now, now, repo),
        )
        for u in conn.execute(
            "SELECT DISTINCT goal_id FROM learn_experience_uses WHERE project=? AND phase IN ('matched', 'loaded', 'uncertain')",
            (repo,),
        ).fetchall():
            if learning._counterexample(conn, repo, u["goal_id"]):
                conn.execute(
                    """UPDATE learn_experience_uses
                       SET outcome='counterexample', resolved_at=COALESCE(resolved_at, ?)
                       WHERE project=? AND goal_id=? AND phase IN ('matched', 'loaded', 'uncertain')""",
                    (now, repo, u["goal_id"]),
                )
        conn.execute(
            """UPDATE learn_experience_uses
               SET resolved_at = COALESCE(resolved_at, ?)
               WHERE project=? AND resolved_at IS NULL AND (outcome != 'unknown' OR phase = 'not_sent')""",
            (now, repo),
        )

    live_refs = live_evidence_digests(conn, repo)
    actions: list[dict[str, Any]] = []
    rows = conn.execute(
        """SELECT * FROM learn_experiences
           WHERE project=? AND state IN ('active', 'canary', 'shadow', 'qualified', 'retired', 'candidate')
           ORDER BY state='active' DESC, state='canary' DESC, created DESC""",
        (repo,),
    ).fetchall()
    for snap_row in rows:
        row = conn.execute(
            "SELECT * FROM learn_experiences WHERE project=? AND id=?",
            (repo, snap_row["id"]),
        ).fetchone()
        if row is None or row["state"] == "disabled":
            continue
        state = row["state"]
        reason = _experience_retire_reason(conn, repo, row, live_refs, now=now)
        if reason:
            if state in ("active", "canary"):
                restored = _fallback_experience(conn, repo, row, reason, live_refs)
                actions.append({"id": row["id"], "action": "rolled_back", "reason": reason, "restored": restored})
            else:
                conn.execute(
                    "UPDATE learn_experiences SET state='disabled', canary_percent=0, reason=? WHERE project=? AND id=?",
                    (reason, repo, row["id"]),
                )
                actions.append({"id": row["id"], "action": "disabled", "reason": reason})
    for demoted_id in _demote_stale_challengers_in_conn(conn, repo, now=now):
        actions.append(
            {
                "id": demoted_id,
                "action": "demoted_to_candidate",
                "reason": "stale_incumbent_reevaluation_required",
            }
        )
    return actions


def audit_repo_experiences(store: KapiStore, repo: str | Path) -> list[dict[str, Any]]:
    repo_root = str(Path(repo).resolve())
    with store._tx() as conn:
        if not _table_exists(conn, "learn_experiences"):
            return []
        return audit_experiences(conn, repo_root)


def extract_experiences(
    store: KapiStore,
    repo: str | Path,
    *,
    extractor_fn: extract.ModelExtractorFn | None = None,
    max_call_usd: float = extract.MAX_EXTRACTION_USD,
    capability_binding: dict[str, Any] | None = None,
    max_delivery_spend_ratio: float = learning.MAX_DELIVERY_SPEND_RATIO,
    bootstrap_allowance_usd: float = learning.MAX_BOOTSTRAP_ALLOWANCE_USD,
) -> dict[str, Any]:
    """Drain remember queue and extract structured project experiences with strict budget/provenance checks."""
    repo_root = str(Path(repo).resolve())
    remember.drain(store, repo_root)
    if type(max_call_usd) not in (int, float) or not math.isfinite(float(max_call_usd)) or float(max_call_usd) < 0:
        raise ValueError("invalid_extraction_budget")
    if (
        type(max_delivery_spend_ratio) not in (int, float)
        or not math.isfinite(float(max_delivery_spend_ratio))
        or not (0.0 < float(max_delivery_spend_ratio) <= learning.MAX_DELIVERY_SPEND_RATIO + 1e-12)
        or type(bootstrap_allowance_usd) not in (int, float)
        or not math.isfinite(float(bootstrap_allowance_usd))
        or not (0.0 <= float(bootstrap_allowance_usd) <= learning.MAX_BOOTSTRAP_ALLOWANCE_USD + 1e-12)
    ):
        raise ValueError("invalid_delivery_spend_ratio")
    max_budget = min(float(max_call_usd), extract.MAX_EXTRACTION_USD)

    with store._tx() as conn:
        pol = learning._active(conn, repo_root)
        if not pol:
            return {"enabled": False, "created": [], "audited": []}
        ensure_tables(conn)
        audited = audit_experiences(conn, repo_root)
        bundles = _eligible_repair_sources(conn, repo_root)
        role, config = str(pol["role"]), str(pol["config"])

    created: list[str] = []
    for item in bundles:
        src = item["source"]
        det = extract.build_deterministic_experience(
            repo_root=repo_root,
            role=role,
            config=config,
            source=src,
            task_row=item["task"],
            rejected_attempt=item["rejected_attempt"],
            challenge_pair=item["challenge_pair"],
            capability_binding=capability_binding,
        )
        if det is None:
            continue

        candidate: dict[str, Any] | None = det
        ext_id: str | None = None
        if extractor_fn is not None and max_budget > 0:
            ext_id = contracts.digest(["extract-v1", repo_root, src["evidence_digest"], role, config])
            with store._tx() as conn:
                pol = learning._active(conn, repo_root)
                if not pol or pol["role"] != role or pol["config"] != config:
                    break
                ensure_tables(conn)
                now = time.time()
                ledger = learning._ledger_totals_in_conn(conn, repo_root, now)
                if ledger["reconciliation_required"]:
                    raise ValueError("learning_reconciliation_required")
                already = conn.execute(
                    "SELECT status FROM learn_extractions WHERE project=? AND extraction_id=?",
                    (repo_root, ext_id),
                ).fetchone()
                if already is not None:
                    # Do not repeat a paid extraction for the same source!
                    continue
                if (
                    ledger["total_used"] + max_budget > float(pol["total"]) + 1e-9
                    or ledger["daily_used"] + max_budget > float(pol["daily"]) + 1e-9
                ):
                    raise ValueError("insufficient_learning_budget")
                learning._enforce_delivery_spend_ratio_in_conn(
                    conn,
                    repo_root,
                    now,
                    max_budget,
                    ratio_cap=max_delivery_spend_ratio,
                    window_days=30.0,
                    bootstrap_usd=bootstrap_allowance_usd,
                )
                conn.execute(
                    """INSERT INTO learn_extractions(
                           project, extraction_id, source_id, status, reserved_usd, actual_usd, created, expires, known_usd
                       ) VALUES (?,?,?,'running',?,NULL,?,?,NULL)""",
                    (repo_root, ext_id, src["source_id"], max_budget, now, now + EXTRACTION_LEASE_SEC),
                )

            raw_model_exp: dict[str, Any] | None = None
            measured_cost: float | None = None
            over_budget = False
            provenance_before = {
                k: copy.deepcopy(v)
                for k, v in det.items()
                if k not in extract.MODEL_EDITABLE_FIELDS
            }
            try:
                raw_model_exp, cost_val = extractor_fn(copy.deepcopy(det), max_budget)
                if (
                    cost_val is not None
                    and type(cost_val) in (int, float)
                    and math.isfinite(float(cost_val))
                    and float(cost_val) >= 0.0
                ):
                    measured_cost = float(cost_val)
                    if measured_cost > max_budget + 1e-9:
                        over_budget = True
            except Exception:
                measured_cost = None

            if measured_cost is None:
                # Unknown spend: preserve NULL for mandatory reconciliation; never fabricate settled cost!
                with store._tx() as conn:
                    conn.execute(
                        "UPDATE learn_extractions SET status='unknown', actual_usd=NULL WHERE project=? AND extraction_id=? AND actual_usd IS NULL",
                        (repo_root, ext_id),
                    )
                raise ValueError("learning_reconciliation_required")

            if over_budget:
                # Record true overrun amount (or reopen conflicting prior manual settlement) and reject untrusted output!
                with store._tx() as conn:
                    _settle_or_reopen_extraction_in_conn(
                        conn,
                        repo_root=repo_root,
                        ext_id=ext_id,
                        measured_cost=measured_cost,
                        status_if_unsettled="over_budget",
                    )
                raise ValueError("extraction_over_budget")

            try:
                if any(det.get(pk) != pv for pk, pv in provenance_before.items()):
                    raise ValueError("model_extraction_attempted_provenance_override")
                merged = extract.merge_model_extraction(det, raw_model_exp or {})
                if any(merged.get(pk) != pv for pk, pv in provenance_before.items()):
                    raise ValueError("model_extraction_attempted_provenance_override")
                candidate = extract.validate_experience_payload(
                    merged, allowed_evidence_refs={src["evidence_digest"]}
                )
            except Exception:
                # Model output violated provenance/specificity schema -> discard candidate, settle real cost
                candidate = None

            with store._tx() as conn:
                pol = learning._active(conn, repo_root)
                ext_row = conn.execute(
                    "SELECT status, expires FROM learn_extractions WHERE project=? AND extraction_id=?",
                    (repo_root, ext_id),
                ).fetchone()
                now = time.time()
                lease_valid = (
                    pol is not None
                    and pol["role"] == role
                    and pol["config"] == config
                    and ext_row is not None
                    and ext_row["status"] == "running"
                    and float(ext_row["expires"]) > now
                )
                settled_fresh = _settle_or_reopen_extraction_in_conn(
                    conn,
                    repo_root=repo_root,
                    ext_id=ext_id,
                    measured_cost=measured_cost,
                    status_if_unsettled="settled" if lease_valid else "revoked",
                )
                if not settled_fresh or not lease_valid or candidate is None:
                    continue
                if src["evidence_digest"] not in live_evidence_digests(conn, repo_root):
                    continue
                incumbent = conn.execute(
                    "SELECT id FROM learn_experiences WHERE project=? AND family=? AND state='active' LIMIT 1",
                    (repo_root, candidate["family"]),
                ).fetchone()
                cur = conn.execute(
                    """INSERT OR IGNORE INTO learn_experiences
                       VALUES (?,?,?,?,?,'candidate',0,?,?,NULL,0,?,NULL,'awaiting_gate1')""",
                    (
                        repo_root,
                        candidate["id"],
                        candidate["family"],
                        candidate["kind"],
                        json.dumps(candidate, sort_keys=True, ensure_ascii=False),
                        candidate["deployed_mode"],
                        incumbent["id"] if incumbent else None,
                        now,
                    ),
                )
                if cur.rowcount == 1:
                    created.append(candidate["id"])
            continue

        # Deterministic $0 extraction path
        if candidate is None:
            continue
        with store._tx() as conn:
            pol = learning._active(conn, repo_root)
            if not pol or pol["role"] != role or pol["config"] != config:
                break
            ensure_tables(conn)
            if src["evidence_digest"] not in live_evidence_digests(conn, repo_root):
                continue
            incumbent = conn.execute(
                "SELECT id FROM learn_experiences WHERE project=? AND family=? AND state='active' LIMIT 1",
                (repo_root, candidate["family"]),
            ).fetchone()
            cur = conn.execute(
                """INSERT OR IGNORE INTO learn_experiences
                   VALUES (?,?,?,?,?,'candidate',0,?,?,NULL,0,?,NULL,'awaiting_gate1')""",
                (
                    repo_root,
                    candidate["id"],
                    candidate["family"],
                    candidate["kind"],
                    json.dumps(candidate, sort_keys=True, ensure_ascii=False),
                    candidate["deployed_mode"],
                    incumbent["id"] if incumbent else None,
                    time.time(),
                ),
            )
            if cur.rowcount == 1:
                created.append(candidate["id"])
    return {"enabled": True, "created": created, "audited": audited}


def list_experiences(
    store: KapiStore,
    repo: str | Path,
    *,
    states: tuple[str, ...] | None = None,
    public_only: bool = False,
) -> list[dict[str, Any]]:
    repo_root = str(Path(repo).resolve())
    with store._ro() as conn:
        if not _table_exists(conn, "learn_experiences"):
            return []
        rows = conn.execute(
            "SELECT * FROM learn_experiences WHERE project=? ORDER BY created DESC, rowid DESC",
            (repo_root,),
        ).fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        if states is not None and r["state"] not in states:
            continue
        try:
            payload = _read_experience(r)
        except Exception:
            payload = {"id": r["id"], "corrupted": True}
        full = {
            **payload,
            "state": r["state"],
            "canary_percent": int(r["canary_percent"]),
            "deployed_mode": r["deployed_mode"],
            "parent": r["parent"],
            "prior_state": r["prior_state"],
            "prior_canary_percent": int(r["prior_canary_percent"] or 0),
            "created": r["created"],
            "activated": None if r["state"] in ("candidate", "qualified") else r["activated"],
            "reason": r["reason"],
        }
        out.append(extract.public_experience_view(full) if public_only and not full.get("corrupted") else full)
    return out


def _apply_transition_in_conn(
    conn,
    repo_root: str,
    experience_id: str,
    *,
    target_state: str,
    canary_percent: int = 0,
    reason: str = "manual",
    allow_candidate_qualify: bool = False,
    deployed_mode: str | None = None,
) -> dict[str, Any]:
    """Enforce legal lifecycle transitions and mandatory stage observations inside caller's transaction."""
    if target_state not in STATES:
        raise ValueError("invalid_experience_state")
    if target_state == "canary" and int(canary_percent) not in (10, 25, 50):
        raise ValueError("invalid_canary_percent")
    ensure_tables(conn)
    audit_experiences(conn, repo_root)

    row = conn.execute(
        "SELECT * FROM learn_experiences WHERE project=? AND id=?",
        (repo_root, experience_id),
    ).fetchone()
    if row is None:
        raise ValueError("unknown_experience")

    cur_state = str(row["state"])
    cur_pct = int(row["canary_percent"] or 0)
    live_refs = live_evidence_digests(conn, repo_root)

    if target_state == "disabled":
        if cur_state in ("active", "canary"):
            _fallback_experience(conn, repo_root, row, reason, live_refs)
        elif cur_state != "disabled":
            conn.execute(
                "UPDATE learn_experiences SET state='disabled', canary_percent=0, reason=? WHERE project=? AND id=?",
                (reason, repo_root, experience_id),
            )
        return dict(
            conn.execute(
                "SELECT * FROM learn_experiences WHERE project=? AND id=?", (repo_root, experience_id)
            ).fetchone()
        )

    # Terminal state guard: disabled experiences can NEVER be reopened!
    if cur_state == "disabled":
        raise ValueError("disabled_experience_terminal")
    if cur_state == "retired":
        raise ValueError("retired_experience_requires_rollback")

    pol = learning._active(conn, repo_root)
    if not pol:
        raise ValueError("learning_disabled")

    payload = _read_experience(row)
    if payload["role"] != pol["role"] or payload["config"] != pol["config"]:
        raise ValueError("policy_config_mismatch")

    # Idempotent no-op when already active: never disturb a live canary challenger or reset activated!
    if cur_state == "active" and target_state == "active":
        trial_err = _trusted_trial_status_in_conn(
            conn, repo_root, row, expected_mode=str(row["deployed_mode"]), check_incumbent=False
        )
        if trial_err is not None:
            raise ValueError(trial_err)
        retire_err = _experience_retire_reason(conn, repo_root, row, live_refs)
        if retire_err is not None:
            raise ValueError(retire_err)
        return dict(row)

    next_deployed_mode = str(deployed_mode or row["deployed_mode"] or "skill")
    if next_deployed_mode not in ("skill", "skill_tool"):
        raise ValueError("invalid_deployed_mode")
    if next_deployed_mode == "skill_tool" and not isinstance(payload.get("capability_binding"), dict):
        raise ValueError("skill_tool_requires_capability_binding")
    if payload.get("role") == "planner" and next_deployed_mode == "skill_tool":
        raise ValueError("planner_role_forbids_capability_binding")

    # Every non-active promotion MUST have a settled, passing trusted trial bound to the CURRENT active incumbent!
    trial_err = _trusted_trial_status_in_conn(
        conn,
        repo_root,
        row,
        expected_mode=next_deployed_mode,
        check_incumbent=True,
    )
    if trial_err is not None:
        raise ValueError(trial_err)

    retire_err = _experience_retire_reason(conn, repo_root, row, live_refs)
    if retire_err is not None and not (cur_state == "candidate" and retire_err == "missing_trusted_trial"):
        raise ValueError(retire_err)

    # Enforce strict step progression matrix: every promotion MUST traverse shadow -> canary(10->25->50) -> active
    allowed_next: dict[str, set[str]] = {
        "candidate": {"qualified", "shadow"} if allow_candidate_qualify else set(),
        "qualified": {"shadow"},
        "shadow": {"canary"},
        "canary": {"canary", "active"},
        "active": {"active"},
    }
    if target_state not in allowed_next.get(cur_state, set()):
        raise ValueError("illegal_experience_state_transition")

    expected_canary_step = {0: 10, 10: 25, 25: 50}
    if cur_state == "shadow" and target_state == "canary" and int(canary_percent) != 10:
        raise ValueError("invalid_canary_step_progression")
    if cur_state == "canary" and target_state == "canary":
        if int(canary_percent) != expected_canary_step.get(cur_pct):
            raise ValueError("invalid_canary_step_progression")
    if cur_state == "canary" and target_state == "active" and cur_pct != 50:
        raise ValueError("invalid_canary_step_progression")

    # Authoritative mandatory stage observation checks (cannot be bypassed by any public caller!)
    if _table_exists(conn, "learn_experience_uses"):
        if cur_state == "shadow" and target_state == "canary":
            since_ts = float(row["activated"] or 0.0)
            if since_ts <= 0.0:
                raise ValueError("insufficient_shadow_observations")
            obs_count = int(
                conn.execute(
                    """SELECT COUNT(*) FROM learn_experience_uses
                       WHERE project=? AND experience_id=?
                         AND phase IN ('shadow', 'matched', 'loaded')
                         AND created >= ?""",
                    (repo_root, experience_id, since_ts),
                ).fetchone()[0]
            )
            if obs_count < 1:
                raise ValueError("insufficient_shadow_observations")
        elif cur_state == "canary" and target_state in ("canary", "active"):
            since_ts = float(row["activated"] or 0.0)
            tool_clause = " AND u.observably_used = 1" if str(row["deployed_mode"]) == "skill_tool" else ""
            has_attempts_tbl = _table_exists(conn, "attempts")
            has_goals_tbl = _table_exists(conn, "goals")
            has_events_tbl = _table_exists(conn, "events")
            att_join = "LEFT JOIN attempts a ON a.attempt_id = u.dispatch" if has_attempts_tbl else ""
            goal_join = "LEFT JOIN goals g ON g.goal_id = u.goal_id" if has_goals_tbl else ""
            worker_auth_expr = (
                """(
                      u.role = 'worker'
                      AND a.attempt_id IS NOT NULL
                      AND a.goal_id = u.goal_id
                      AND a.status = 'verified'
                      AND a.actual_usd IS NOT NULL
                      AND LOWER(TRIM(COALESCE(a.usage_source, ''), ?)) NOT IN ('', 'reserved', 'estimated', 'unknown', 'unmeasured')
                    )"""
                if has_attempts_tbl
                else "0"
            )
            if has_goals_tbl:
                plan_offer_adopted_expr = (
                    """(
                          COALESCE((
                            SELECT json_type(ev.payload_json, '$.adopted_offer')
                            FROM events ev
                            WHERE ev.goal_id = u.goal_id AND ev.kind = 'goal.started'
                            ORDER BY ev.seq DESC LIMIT 1
                          ), 'null') != 'text'
                          OR (
                            SELECT json_extract(ev.payload_json, '$.adopted_offer')
                            FROM events ev
                            WHERE ev.goal_id = u.goal_id AND ev.kind = 'goal.started'
                            ORDER BY ev.seq DESC LIMIT 1
                          ) = u.dispatch
                        )"""
                    if has_events_tbl
                    else "1"
                )
                replan_applied_expr = (
                    """(
                          u.cost_usd IS NOT NULL
                          AND EXISTS (
                            SELECT 1 FROM events evp
                            WHERE evp.goal_id = u.goal_id
                              AND evp.kind = 'goal.replanned'
                              AND json_extract(evp.payload_json, '$.reservation_id') = u.dispatch
                          )
                        )"""
                    if has_events_tbl
                    else "0"
                )
                planner_auth_expr = f"""(
                      u.role = 'planner'
                      AND g.goal_id IS NOT NULL
                      AND g.phase = 'verified'
                      AND g.start_key IS NOT NULL
                      AND (g.contract_json IS NULL OR g.final_json IS NOT NULL)
                      AND (
                        (u.dispatch LIKE 'plan-%' AND {plan_offer_adopted_expr})
                        OR (u.dispatch NOT LIKE 'plan-%' AND {replan_applied_expr})
                      )
                    )"""
            else:
                planner_auth_expr = "0"
            auth_clause = f" AND ({worker_auth_expr} OR {planner_auth_expr})"
            q_params: tuple[Any, ...] = (
                (repo_root, experience_id, since_ts, remember.SQLITE_UNICODE_WHITESPACE)
                if has_attempts_tbl
                else (repo_root, experience_id, since_ts)
            )
            obs_count = int(
                conn.execute(
                    f"""SELECT COUNT(*) FROM learn_experience_uses u
                        {att_join}
                        {goal_join}
                        WHERE u.project=? AND u.experience_id=? AND u.phase='loaded'
                          AND u.outcome='verified'{tool_clause} AND u.created >= ?{auth_clause}""",
                    q_params,
                ).fetchone()[0]
            )
            if obs_count < 1:
                raise ValueError("insufficient_canary_observations")
    elif cur_state in ("shadow", "canary"):
        raise ValueError(
            "insufficient_shadow_observations" if cur_state == "shadow" else "insufficient_canary_observations"
        )

    now = time.time()
    parent_id = row["parent"]

    if target_state == "canary":
        # Retire any prior CANARY challenger in this family, while keeping the ACTIVE incumbent alive!
        prior_canary = conn.execute(
            "SELECT id, state, canary_percent FROM learn_experiences WHERE project=? AND family=? AND state='canary' AND id!=?",
            (repo_root, row["family"], experience_id),
        ).fetchone()
        if prior_canary is not None:
            conn.execute(
                """UPDATE learn_experiences
                   SET state='retired', prior_state='canary', prior_canary_percent=?, canary_percent=0, reason='replaced_canary'
                   WHERE project=? AND id=?""",
                (int(prior_canary["canary_percent"]), repo_root, prior_canary["id"]),
            )
        same_family_active = conn.execute(
            "SELECT id FROM learn_experiences WHERE project=? AND family=? AND state='active' AND id!=? LIMIT 1",
            (repo_root, row["family"], experience_id),
        ).fetchone()
        parent_id = str(same_family_active["id"]) if same_family_active is not None else None
        conn.execute(
            """UPDATE learn_experiences
               SET state='canary', canary_percent=?, deployed_mode=?, parent=?, activated=?, reason=?
               WHERE project=? AND id=?""",
            (int(canary_percent), next_deployed_mode, parent_id, now, reason, repo_root, experience_id),
        )
    elif target_state == "active":
        # Now challenger reaches 100% active: retire same-family active/canary rows AND any overlapping active incumbent
        # completely subsumed by this challenger (recording ONLY the active IDs actually displaced by this promotion in `parent`!).
        candidates_to_retire = conn.execute(
            """SELECT * FROM learn_experiences
               WHERE project=? AND state IN ('active', 'canary') AND id!=?""",
            (repo_root, experience_id),
        ).fetchall()
        displaced_same_family: list[str] = []
        displaced_cross_family: list[str] = []
        for inc in candidates_to_retire:
            same_family = str(inc["family"]) == str(row["family"])
            subsumed_active = False
            if not same_family and inc["state"] == "active":
                try:
                    inc_payload = _read_experience(inc)
                    subsumed_active = experience_subsumes_incumbent(
                        payload,
                        inc_payload,
                        challenger_mode=next_deployed_mode,
                        incumbent_mode=str(inc["deployed_mode"]),
                    )
                except (ValueError, KeyError, TypeError):
                    subsumed_active = False
            if not (same_family or subsumed_active):
                continue
            if inc["state"] == "active":
                if same_family:
                    displaced_same_family.append(str(inc["id"]))
                else:
                    displaced_cross_family.append(str(inc["id"]))
            conn.execute(
                """UPDATE learn_experiences
                   SET state='retired', prior_state=?, prior_canary_percent=?, canary_percent=0, reason='replaced'
                   WHERE project=? AND id=?""",
                (inc["state"], int(inc["canary_percent"]), repo_root, inc["id"]),
            )
        displaced_all = displaced_same_family + sorted(displaced_cross_family)
        parent_id = ",".join(displaced_all) if displaced_all else None
        conn.execute(
            """UPDATE learn_experiences
               SET state='active', canary_percent=100, deployed_mode=?, parent=?, activated=?, reason=?
               WHERE project=? AND id=?""",
            (next_deployed_mode, parent_id, now, reason, repo_root, experience_id),
        )
        _demote_stale_challengers_in_conn(conn, repo_root, str(row["family"]))
    else:
        stage_activated = now if target_state == "shadow" else None
        conn.execute(
            "UPDATE learn_experiences SET state=?, canary_percent=0, deployed_mode=?, activated=?, reason=? WHERE project=? AND id=?",
            (target_state, next_deployed_mode, stage_activated, reason, repo_root, experience_id),
        )

    return dict(
        conn.execute(
            "SELECT * FROM learn_experiences WHERE project=? AND id=?", (repo_root, experience_id)
        ).fetchone()
    )


def disable_evaluated_candidate(
    store: KapiStore,
    repo: str | Path,
    experience_id: str,
    *,
    expected_payload_digest: str,
    reason: str,
) -> bool:
    """Authoritatively disable a Gate-1-rejected candidate iff its identity and ``candidate`` state match."""
    repo_root = str(Path(repo).resolve())
    with store._tx() as conn:
        if not _table_exists(conn, "learn_experiences"):
            return False
        ensure_tables(conn)
        audit_experiences(conn, repo_root)
        row = conn.execute(
            "SELECT * FROM learn_experiences WHERE project=? AND id=?",
            (repo_root, experience_id),
        ).fetchone()
        if row is None or str(row["state"]) != "candidate":
            return False
        try:
            cur_doc = _read_experience(row)
        except (ValueError, TypeError, KeyError):
            return False
        if contracts.digest(cur_doc) != expected_payload_digest:
            return False
        cur = conn.execute(
            """UPDATE learn_experiences
               SET state='disabled', canary_percent=0, reason=?
               WHERE project=? AND id=? AND state='candidate'""",
            (reason, repo_root, experience_id),
        )
        return cur.rowcount == 1


def transition_experience(
    store: KapiStore,
    repo: str | Path,
    experience_id: str,
    *,
    target_state: str,
    canary_percent: int = 0,
    reason: str = "manual",
) -> dict[str, Any]:
    """Transition an experience strictly through authorized states inside one transaction."""
    repo_root = str(Path(repo).resolve())
    pending_err: ValueError | None = None
    with store._tx() as conn:
        ensure_tables(conn)
        audit_experiences(conn, repo_root)
        conn.execute("SAVEPOINT sp_exp_transition")
        try:
            _apply_transition_in_conn(
                conn,
                repo_root,
                experience_id,
                target_state=target_state,
                canary_percent=canary_percent,
                reason=reason,
                allow_candidate_qualify=False,
            )
            conn.execute("RELEASE SAVEPOINT sp_exp_transition")
        except ValueError as exc:
            conn.execute("ROLLBACK TO SAVEPOINT sp_exp_transition")
            conn.execute("RELEASE SAVEPOINT sp_exp_transition")
            pending_err = exc
    if pending_err is not None:
        raise pending_err
    items = [x for x in list_experiences(store, repo_root) if x["id"] == experience_id]
    return items[0]


def _resolve_git_common_dir(repo_path: Path) -> Path | None:
    dot_git = repo_path / ".git"
    try:
        if dot_git.is_dir() and not dot_git.is_symlink():
            return dot_git.resolve()
        if dot_git.exists():
            proc = subprocess.run(
                ["git", "-C", str(repo_path), "rev-parse", "--git-common-dir"],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                raw_c = Path(proc.stdout.strip())
                res_c = (repo_path / raw_c).resolve() if not raw_c.is_absolute() else raw_c.resolve()
                if res_c.is_dir() and not res_c.is_symlink():
                    return res_c
    except (OSError, subprocess.SubprocessError):
        return None
    return None


def _git_common_dispatch_binding_dir(
    repo_path: Path, *, create: bool = False, legacy: bool = False
) -> Path | None:
    """Store worktree-shared bindings outside the repository and ``.git/`` under owner-only temp state."""
    common_git = _resolve_git_common_dir(repo_path)
    if common_git is None:
        return None
    base_dir = _uid_fallback_dispatch_binding_dir(create=create, legacy=legacy)
    if base_dir is None:
        return None
    common_hash = hashlib.sha256(str(common_git).encode("utf-8")).hexdigest()[:32]
    sub = base_dir / f"common-{common_hash}"
    try:
        if create:
            sub.mkdir(mode=0o700, parents=True, exist_ok=True)
        if create and (not sub.is_dir() or sub.is_symlink()):
            return None
        if hasattr(os, "getuid") and sub.exists() and sub.stat().st_uid != os.getuid():
            return None
        return sub
    except OSError:
        return None


def _uid_fallback_dispatch_binding_dir(*, create: bool, legacy: bool = False) -> Path | None:
    uid = os.getuid() if hasattr(os, "getuid") else 0
    prefix = _legacy.LEGACY_TEMP_PREFIX if legacy else _legacy.TEMP_PREFIX
    cand = Path(tempfile.gettempdir()) / f"{prefix}v5-dispatch-{uid}"
    try:
        if create and not legacy:  # legacy bindings are read-only
            cand.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not cand.exists() or cand.is_symlink() or not cand.is_dir():
            return None
        if hasattr(os, "getuid") and cand.stat().st_uid != uid:
            return None
        return cand
    except OSError:
        return None


def _dispatch_binding_filename(project_root: str, dispatch_id: str, experience_id: str) -> str:
    digest = hashlib.sha256(
        f"{project_root}\0{dispatch_id}\0{experience_id}".encode("utf-8")
    ).hexdigest()
    return f"{digest}.json"


def _dispatch_common_binding_filename(dispatch_id: str, experience_id: str) -> str:
    digest = hashlib.sha256(
        f"common\0{dispatch_id}\0{experience_id}".encode("utf-8")
    ).hexdigest()
    return f"{digest}.json"


def _atomic_write_binding_file(bdir: Path, fname: str, payload: bytes) -> None:
    target = bdir / fname
    tmp_name = bdir / f".tmp-{uuid.uuid4().hex}.json"
    fd = os.open(str(tmp_name), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(fd, payload)
    finally:
        os.close(fd)
    os.replace(str(tmp_name), str(target))


def write_dispatch_db_binding(
    store: Any,
    repo: str | Path,
    dispatch: str,
    experience_id: str,
    *,
    deployed_mode: str,
    phase: str,
) -> None:
    """Persist an owner-only non-worktree binding so interactive ``check-capability`` finds custom ``--db`` and linked-worktree stores."""
    if (
        str(deployed_mode) != "skill_tool"
        or phase not in ("matched", "loaded", "offered", "eval_probe")
        or not dispatch
        or not experience_id
    ):
        return
    raw_db = getattr(store, "db_path", None)
    if not raw_db:
        return
    try:
        resolved_repo = Path(repo).resolve()
        resolved_db = Path(raw_db).resolve()
        is_custom_db = resolved_db != default_db_path(resolved_repo).resolve()
        is_linked_worktree = (resolved_repo / ".git").is_file()
        if not is_custom_db and not is_linked_worktree:
            return
        common_bdir = _git_common_dispatch_binding_dir(resolved_repo, create=True)
        if common_bdir is not None:
            if common_bdir.is_symlink() or (hasattr(os, "getuid") and common_bdir.stat().st_uid != os.getuid()):
                common_bdir = None
        bdir = common_bdir if common_bdir is not None else _uid_fallback_dispatch_binding_dir(create=True)
        if bdir is None:
            return
        payload = json.dumps(
            {
                "project": str(resolved_repo),
                "dispatch": str(dispatch),
                "experience_id": str(experience_id),
                "db_path": str(resolved_db),
                "created_at": time.time(),
            },
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        _atomic_write_binding_file(
            bdir,
            _dispatch_binding_filename(str(resolved_repo), str(dispatch), str(experience_id)),
            payload,
        )
        if common_bdir is not None:
            _atomic_write_binding_file(
                common_bdir,
                _dispatch_common_binding_filename(str(dispatch), str(experience_id)),
                payload,
            )
    except (OSError, subprocess.SubprocessError):
        return


def resolve_dispatch_db_binding(
    repo_path: Path,
    dispatch_id: str,
    experience_id: str,
    *,
    main_root: Path | None = None,
) -> tuple[Path, Path] | None:
    """Resolve ``(owning_repo_path, db_path)`` for an interactive ``skill_tool`` dispatch across main or sibling linked worktrees."""
    if not dispatch_id or not experience_id:
        return None
    uid = os.getuid() if hasattr(os, "getuid") else None
    roots: list[Path] = [repo_path.resolve()]
    if main_root is not None:
        mr = main_root.resolve()
        if mr not in roots:
            roots.append(mr)

    def _read_verified_binding(bdir: Path, fname: str) -> dict[str, Any] | None:
        try:
            if not bdir.is_dir() or bdir.is_symlink():
                return None
            if uid is not None and bdir.stat().st_uid != uid:
                return None
            fpath = bdir / fname
            if not fpath.is_file() or fpath.is_symlink():
                return None
            st = fpath.stat()
            if uid is not None and st.st_uid != uid:
                return None
            if st.st_size > 16_384:
                return None
            doc = json.loads(fpath.read_text(encoding="utf-8"))
            if not isinstance(doc, dict):
                return None
            if (
                doc.get("dispatch") != dispatch_id
                or doc.get("experience_id") != experience_id
                or not isinstance(doc.get("project"), str)
                or not isinstance(doc.get("db_path"), str)
            ):
                return None
            return doc
        except (OSError, ValueError):
            return None

    for cand_root in roots:
        fname = _dispatch_binding_filename(str(cand_root), dispatch_id, experience_id)
        for bdir in (
            _git_common_dispatch_binding_dir(cand_root),
            _uid_fallback_dispatch_binding_dir(create=False),
            # Bindings written by Kapi <= 1.0.0 for dispatches still in flight.
            _git_common_dispatch_binding_dir(cand_root, legacy=True),
            _uid_fallback_dispatch_binding_dir(create=False, legacy=True),
        ):
            if bdir is None:
                continue
            doc = _read_verified_binding(bdir, fname)
            if doc is None or doc.get("project") != str(cand_root):
                continue
            db_cand = Path(doc["db_path"])
            if db_cand.is_file() and not db_cand.is_symlink():
                return cand_root, db_cand

    for legacy in (False, True):
        common_bdir = _git_common_dispatch_binding_dir(roots[0], legacy=legacy)
        if common_bdir is None:
            continue
        doc = _read_verified_binding(common_bdir, _dispatch_common_binding_filename(dispatch_id, experience_id))
        if doc is not None:
            try:
                owning_root = Path(doc["project"]).resolve()
                owning_common = _git_common_dispatch_binding_dir(owning_root, legacy=legacy)
                db_cand = Path(doc["db_path"])
                if (
                    owning_common is not None
                    and owning_common.resolve() == common_bdir.resolve()
                    and db_cand.is_file()
                    and not db_cand.is_symlink()
                ):
                    return owning_root, db_cand
            except OSError:
                pass
    return None


def bind_experience_use_in_conn(
    conn: Any,
    *,
    repo_root: str,
    dispatch: str,
    experience_id: str,
    role: str,
    goal_id: str,
    task_id: str | None,
    config: str,
    prompt_text: str,
    phase: str,
    observably_used: bool = False,
    outcome: str = "unknown",
    cost_usd: float | None = None,
    deployed_mode: str = "skill",
) -> tuple[bool, bool]:
    """Transactionally bind ``(repo_root, dispatch)`` or confirm an identical unresolved binding.

    Returns ``(bound_ok, newly_inserted)``.
    """
    if not learning._active(conn, repo_root):
        return False, False
    ensure_tables(conn)
    norm_mode = str(deployed_mode or "skill")
    prompt_sha = hashlib.sha256(prompt_text.encode("utf-8")).hexdigest()
    now_use = time.time()
    init_resolved = now_use if (outcome != "unknown" or phase == "not_sent") else None
    cur = conn.execute(
        """INSERT OR IGNORE INTO learn_experience_uses(
               project, dispatch, experience_id, role, goal_id, task_id,
               config, prompt_sha, phase, observably_used, outcome,
               cost_usd, created, deployed_mode, resolved_at
           ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            repo_root,
            dispatch,
            experience_id,
            role,
            goal_id,
            task_id,
            config,
            prompt_sha,
            phase,
            1 if observably_used else 0,
            outcome,
            cost_usd,
            now_use,
            norm_mode,
            init_resolved,
        ),
    )
    if cur.rowcount == 1:
        return True, True
    ex = conn.execute(
        """SELECT experience_id, role, goal_id, task_id, config, prompt_sha, phase, deployed_mode, outcome
           FROM learn_experience_uses WHERE project=? AND dispatch=?""",
        (repo_root, dispatch),
    ).fetchone()
    is_same = (
        ex is not None
        and str(ex["experience_id"]) == str(experience_id)
        and str(ex["role"]) == str(role)
        and str(ex["goal_id"]) == str(goal_id)
        and (ex["task_id"] or None) == (task_id or None)
        and str(ex["config"]) == str(config)
        and str(ex["prompt_sha"]) == prompt_sha
        and str(ex["phase"]) == str(phase)
        and str(ex["deployed_mode"] or "skill") == norm_mode
        and str(ex["outcome"] or "unknown") == "unknown"
    )
    return is_same, False


def record_experience_use(
    store: KapiStore,
    *,
    repo: str | Path,
    dispatch: str,
    experience_id: str,
    role: str,
    goal_id: str,
    task_id: str | None,
    config: str,
    prompt_text: str,
    phase: str,
    observably_used: bool = False,
    outcome: str = "unknown",
    cost_usd: float | None = None,
    deployed_mode: str = "skill",
) -> bool:
    repo_root = str(Path(repo).resolve())
    norm_mode = str(deployed_mode or "skill")
    with store._tx() as conn:
        _, inserted = bind_experience_use_in_conn(
            conn,
            repo_root=repo_root,
            dispatch=dispatch,
            experience_id=experience_id,
            role=role,
            goal_id=goal_id,
            task_id=task_id,
            config=config,
            prompt_text=prompt_text,
            phase=phase,
            observably_used=observably_used,
            outcome=outcome,
            cost_usd=cost_usd,
            deployed_mode=norm_mode,
        )
    if inserted:
        write_dispatch_db_binding(
            store,
            repo_root,
            dispatch,
            experience_id,
            deployed_mode=norm_mode,
            phase=phase,
        )
    return inserted


def observe_experience_dispatch(
    store: KapiStore,
    repo: str | Path,
    dispatch: str,
    *,
    dispatched: bool = True,
    uncertain: bool = False,
    observably_used: bool = False,
    actual_usd: float | None = None,
    outcome: str | None = None,
) -> None:
    repo_root = str(Path(repo).resolve())
    with store._tx() as conn:
        if not _table_exists(conn, "learn_experience_uses"):
            return
        row = conn.execute(
            "SELECT phase, observably_used, outcome FROM learn_experience_uses WHERE project=? AND dispatch=?",
            (repo_root, dispatch),
        ).fetchone()
        if row is None or row["phase"] in ("shadow", "eval_probe"):
            return
        phase = "uncertain" if uncertain else ("loaded" if dispatched else "not_sent")
        # Preserve terminal -2 (irreversible duplicate effect), -3 (infra error), and -1: NEVER clobber via bool(-1) or later +1!
        prev_obs = int(row["observably_used"] or 0)
        obs_flag = (
            -2
            if prev_obs == -2
            else (-3 if prev_obs == -3 else (1 if observably_used else prev_obs))
        )
        if row["outcome"] in IRREVERSIBLE_FAILURE_OUTCOMES:
            next_outcome = row["outcome"]
        else:
            next_outcome = outcome if outcome is not None else row["outcome"]
        _ensure_use_columns_in_conn(conn)
        now_obs = time.time()
        is_terminal_obs = bool(next_outcome != "unknown" or phase == "not_sent")
        conn.execute(
            """UPDATE learn_experience_uses
               SET phase=?, observably_used=?, outcome=?, cost_usd=COALESCE(?, cost_usd),
                   resolved_at=CASE WHEN ? THEN COALESCE(resolved_at, ?) ELSE resolved_at END
               WHERE project=? AND dispatch=?""",
            (phase, obs_flag, next_outcome, actual_usd, 1 if is_terminal_obs else 0, now_obs, repo_root, dispatch),
        )
        if next_outcome in ("failed", *IRREVERSIBLE_FAILURE_OUTCOMES):
            audit_experiences(conn, repo_root)
