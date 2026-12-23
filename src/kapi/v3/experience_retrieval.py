"""Four-stage project experience retrieval with strict scope containment and abstention.

Enforces:
1. Hard project, role (never verifier/judge), profile fingerprint, and live evidence gates.
2. Full multiline read-only task directive and explicit applicability exclusion filters.
3. Strict path containment/intersection over ``write_scopes`` (never leaking across sibling files).
4. Explicit abstention below confidence threshold, non-disruptive canary routing (falling back
   to the established active incumbent for non-canary buckets), and max 1 injected card.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

from . import capabilities, contracts, experience as exp_store, experience_extract as extract, learning, remember, router
from .capabilities import sandbox
from .store import KapiStore

MIN_RETRIEVAL_SCORE = 0.45


def _resolve_effective_contract(
    task: dict[str, Any], contract: dict[str, Any] | None = None
) -> dict[str, Any] | None:
    raw = contract if isinstance(contract, dict) else task.get("contract")
    if not isinstance(raw, dict):
        return None
    if "write_scopes" not in raw and "protected_paths" not in raw and "sources" not in raw:
        return None
    return {
        **raw,
        "protected_paths": list(raw.get("protected_paths") or []),
        "sources": raw.get("sources") or [],
    }


def _validate_task_scope_entries(scopes: Any) -> list[str] | None:
    """Validate lossless POSIX task scopes while permitting canonical root wildcard ``'.'``."""
    return extract.validate_declared_task_scopes(scopes)


def _resolve_effective_task_scopes(
    task: dict[str, Any], contract: dict[str, Any] | None = None
) -> tuple[str | None, list[str] | None]:
    """Resolve effective authorized task write_scopes (inheriting goal contract when omitted)."""
    eff_contract = _resolve_effective_contract(task, contract)
    has_task_scopes = "write_scopes" in task and task.get("write_scopes") is not None
    if has_task_scopes:
        validated = _validate_task_scope_entries(task.get("write_scopes"))
        if validated is None:
            return "invalid_task_write_scopes", None
        if eff_contract is not None and "write_scopes" in eff_contract:
            try:
                validated = contracts.validate_scopes(eff_contract, validated)
            except (ValueError, TypeError, KeyError):
                return "invalid_task_write_scopes", None
        return None, validated
    if eff_contract is not None and "write_scopes" in eff_contract:
        try:
            inherited = contracts.validate_scopes(eff_contract, None)
        except (ValueError, TypeError, KeyError):
            return "invalid_task_write_scopes", None
        if _validate_task_scope_entries(inherited) is None:
            return "invalid_task_write_scopes", None
        return None, inherited
    return None, None


def is_readonly_task(task: dict[str, Any], *, contract: dict[str, Any] | None = None) -> bool:
    """Detect whether a task forbids modifications anywhere in subject/description or write_scopes."""
    kind = str(task.get("kind", "code")).strip().lower()
    if kind not in ("code", "plan", ""):
        return True
    scope_err, eff_scopes = _resolve_effective_task_scopes(task, contract)
    if scope_err is None and eff_scopes is not None and len(eff_scopes) == 0:
        if not task.get("allow_unscoped_plan"):
            return True
    return remember.is_readonly_directive_text(
        str(task.get("subject") or ""),
        str(task.get("description") or ""),
    )


def _scope_containment_score(task_scopes: list[str], exp_scopes: list[str]) -> tuple[float, list[str]]:
    """Require actual path equality or containment; sibling files in the same folder do NOT match."""
    if not task_scopes or not exp_scopes:
        return 0.0, []
    hits: list[str] = []
    for ts in task_scopes:
        for es in exp_scopes:
            if ts == es or ts.startswith(es.rstrip("/") + "/") or es.startswith(ts.rstrip("/") + "/"):
                hits.append(es)
    if hits:
        return 0.60, sorted(set(hits))
    return 0.0, []


def _canary_bucket(repo_root: str, exp_id: str, goal_id: str, task_id: str) -> int:
    seed = f"{repo_root}:{exp_id}:{goal_id}:{task_id}".encode("utf-8")
    return int.from_bytes(hashlib.sha256(seed).digest()[:4], "big") % 100


def _violates_applicability_excludes(exp: dict[str, Any], task: dict[str, Any]) -> bool:
    app = exp.get("applicability") or {}
    excludes = [str(x).strip().casefold() for x in (app.get("excludes") or []) if isinstance(x, str)]
    builtin_tags = {"read_only_inspection", "verifier_or_judge_role", "unrelated_write_scopes"}
    custom_excludes = [x for x in excludes if x and x not in builtin_tags]
    if not custom_excludes:
        return False
    corpus = f"{task.get('subject', '')}\n{task.get('description', '')}".casefold()
    return any(ex in corpus for ex in custom_excludes)


def observation_file_compatible_with_task(
    exp: dict[str, Any],
    task: dict[str, Any],
    *,
    deployed_mode: str | None = None,
    contract: dict[str, Any] | None = None,
) -> bool:
    """Verify a `skill_tool` capability's `observation_file` is writable within the task's scope and contract."""
    if str(exp.get("role") or "worker") == "planner" or str(task.get("kind") or "code").strip().lower() == "plan":
        return True
    cap = exp.get("capability_binding")
    if not isinstance(cap, dict) or cap.get("observation_file") is None:
        return True
    eff_mode = (
        str(deployed_mode)
        if deployed_mode is not None
        else str(exp.get("deployed_mode") or "skill_tool")
    )
    if eff_mode != "skill_tool":
        return True
    obs_p = cap.get("observation_file")
    if not isinstance(obs_p, str) or extract.validate_lossless_write_scopes([obs_p]) != [obs_p]:
        return False
    eff_contract = _resolve_effective_contract(task, contract)
    if eff_contract is not None and contracts._reserved(eff_contract, obs_p):
        return False
    scope_err, eff_scopes = _resolve_effective_task_scopes(task, eff_contract)
    if scope_err is not None:
        return False
    if eff_scopes is not None:
        if not eff_scopes or not any(contracts._inside(obs_p, sc) for sc in eff_scopes):
            return False
    return True


def score_experience_for_task(
    exp: dict[str, Any],
    task: dict[str, Any],
    *,
    deployed_mode: str | None = None,
    contract: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compute explainable scoped relevance score between one experience and a task."""
    if is_readonly_task(task, contract=contract):
        return {
            "score": 0.0,
            "anchored": False,
            "matched_scopes": [],
            "matched_scenarios": [],
            "matched_components": [],
            "matched_tokens": [],
            "reason": "readonly_excluded",
        }
    if _violates_applicability_excludes(exp, task):
        return {
            "score": 0.0,
            "anchored": False,
            "matched_scopes": [],
            "matched_scenarios": [],
            "matched_components": [],
            "matched_tokens": [],
            "reason": "applicability_excluded",
        }
    scope_err, eff_scopes = _resolve_effective_task_scopes(task, contract)
    if scope_err is not None:
        return {
            "score": 0.0,
            "anchored": False,
            "matched_scopes": [],
            "matched_scenarios": [],
            "matched_components": [],
            "matched_tokens": [],
            "reason": scope_err,
        }
    if not observation_file_compatible_with_task(
        exp, task, deployed_mode=deployed_mode, contract=contract
    ):
        return {
            "score": 0.0,
            "anchored": False,
            "matched_scopes": [],
            "matched_scenarios": [],
            "matched_components": [],
            "matched_tokens": [],
            "reason": "incompatible_observation_file_write_scope",
        }

    specific_scopes = [s for s in (eff_scopes or []) if s != "."]
    has_explicit_scopes = len(specific_scopes) > 0
    task_scopes = specific_scopes

    eff_contract = _resolve_effective_contract(task, contract)
    raw_exp_scopes = list(exp.get("write_scopes") or [])
    if eff_contract is not None and raw_exp_scopes:
        exp_scopes = [es for es in raw_exp_scopes if not contracts._reserved(eff_contract, es)]
        if not exp_scopes:
            return {
                "score": 0.0,
                "anchored": False,
                "matched_scopes": [],
                "matched_scenarios": [],
                "matched_components": [],
                "matched_tokens": [],
                "reason": "protected_experience_write_scope",
            }
    else:
        exp_scopes = raw_exp_scopes
    scope_score, matched_scopes = _scope_containment_score(task_scopes, exp_scopes)

    # Strict scope-boundary rule: disjoint explicit write_scopes ALWAYS block selection,
    # even when scenario_ids or domain tokens overlap!
    if has_explicit_scopes and exp_scopes and scope_score == 0.0:
        return {
            "score": 0.0,
            "anchored": False,
            "matched_scopes": [],
            "matched_scenarios": [],
            "matched_components": [],
            "matched_tokens": [],
            "reason": "disjoint_write_scopes",
        }

    task_scenarios = {
        str(s).strip() for s in (task.get("scenario_ids") or []) if isinstance(s, str) and s.strip()
    }
    exp_scenarios = set(exp.get("scenario_ids") or [])
    matched_scenarios = sorted(task_scenarios & exp_scenarios)
    scenario_score = 0.35 if matched_scenarios else 0.0

    text = f"{task.get('subject', '')} {task.get('description', '')}"
    text_lower = text.casefold()
    task_tokens = set(extract.extract_domain_tokens(text))

    exp_components = set(exp.get("components") or [])
    matched_components = sorted(
        c for c in exp_components if c in task_tokens or (len(c) >= 4 and c in text_lower)
    )
    component_score = min(0.30, 0.22 + 0.04 * len(matched_components)) if matched_components else 0.0

    exp_sig_tokens = set(exp.get("signature_tokens") or [])
    matched_tokens = sorted(task_tokens & exp_sig_tokens)
    token_score = min(0.30, 0.08 * len(matched_tokens))

    # Check applicability.requires when task supplies neither scopes nor scenarios
    app_requires = [str(x).casefold() for x in ((exp.get("applicability") or {}).get("requires") or [])]
    if app_requires and not matched_scopes and not matched_scenarios:
        req_hit = any(
            req in text_lower or Path(req).stem.casefold() in task_tokens
            for req in app_requires
            if req
        )
        if not req_hit:
            return {
                "score": 0.0,
                "anchored": False,
                "matched_scopes": [],
                "matched_scenarios": [],
                "matched_components": matched_components,
                "matched_tokens": matched_tokens,
                "reason": "applicability_requires_unmet",
            }

    anchored = bool(matched_scopes or matched_scenarios or (matched_components and len(matched_tokens) >= 2))
    total = round(scope_score + scenario_score + component_score + token_score, 4)
    return {
        "score": total if anchored else 0.0,
        "anchored": anchored,
        "matched_scopes": matched_scopes,
        "matched_scenarios": matched_scenarios,
        "matched_components": matched_components,
        "matched_tokens": matched_tokens,
        "reason": "scored" if anchored else "missing_anchor_match",
    }


def task_is_eligible_for_experience(
    exp: dict[str, Any],
    task: dict[str, Any],
    *,
    deployed_mode: str | None = None,
    contract: dict[str, Any] | None = None,
) -> tuple[bool, dict[str, Any]]:
    diag = score_experience_for_task(exp, task, deployed_mode=deployed_mode, contract=contract)
    return bool(diag["anchored"] and diag["score"] >= MIN_RETRIEVAL_SCORE), diag


def _deployment_supported_on_host(
    deployed_mode: str,
    payload: dict[str, Any],
    *,
    sandbox_available: bool | None = None,
) -> bool:
    if deployed_mode != "skill_tool":
        return True
    cap = payload.get("capability_binding")
    if not isinstance(cap, dict) or cap.get("capability") not in capabilities.REGISTRY:
        return False
    if sandbox_available is not None:
        return bool(sandbox_available)
    return bool(sandbox.detect_os_sandbox().get("available"))


def retrieve_experience(
    store: KapiStore,
    repo: str | Path,
    task: dict[str, Any],
    *,
    role: str,
    profile: router.ModelProfile,
    goal_id: str = "",
    dispatch_id: str | None = None,
    worker_config: str | None = None,
) -> dict[str, Any]:
    """Retrieve at most 1 eligible project experience card, preserving incumbent on non-canary traffic."""
    repo_root = str(Path(repo).resolve())
    if role not in ("worker", "planner"):
        return {"selected": None, "inject": False, "reason": "prohibited_role"}
    if profile.adapter == "handoff":
        return {"selected": None, "inject": False, "reason": "unverified_adapter"}
    if role == "planner" and (not isinstance(worker_config, str) or not worker_config.strip()):
        return {"selected": None, "inject": False, "reason": "unverified_worker_profile"}
    if is_readonly_task(task):
        return {"selected": None, "inject": False, "reason": "readonly_excluded"}

    config = router.profile_fingerprint(profile)
    # Probe OS sandbox OUTSIDE BEGIN IMMEDIATE, and ONLY when a task-relevant skill_tool candidate exists!
    needs_sandbox_probe = False
    if role == "worker":
        with store._ro() as ro_conn:
            ro_contract: dict[str, Any] | None = None
            if goal_id and exp_store._table_exists(ro_conn, "goals"):
                ro_grow = ro_conn.execute(
                    "SELECT contract_json FROM goals WHERE goal_id=? AND repo_root=?",
                    (goal_id, repo_root),
                ).fetchone()
                if ro_grow is not None and ro_grow["contract_json"]:
                    try:
                        parsed_ro_gc = json.loads(ro_grow["contract_json"])
                        if isinstance(parsed_ro_gc, dict):
                            ro_contract = parsed_ro_gc
                    except ValueError:
                        ro_contract = None
            if (
                not is_readonly_task(task, contract=ro_contract)
                and learning._active(ro_conn, repo_root)
                and exp_store._table_exists(ro_conn, "learn_experiences")
            ):
                for ro_row in ro_conn.execute(
                    """SELECT * FROM learn_experiences
                       WHERE project=? AND state IN ('active', 'canary', 'shadow', 'retired')
                         AND deployed_mode='skill_tool'""",
                    (repo_root,),
                ):
                    try:
                        ro_payload = exp_store._read_experience(ro_row)
                    except Exception:
                        continue
                    if (
                        ro_payload.get("role") == role
                        and ro_payload.get("config") == config
                        and task_is_eligible_for_experience(
                            ro_payload, task, deployed_mode="skill_tool", contract=ro_contract
                        )[0]
                    ):
                        needs_sandbox_probe = True
                        break
    host_sb_ok = bool(sandbox.detect_os_sandbox().get("available")) if needs_sandbox_probe else False
    goal_contract: dict[str, Any] | None = None
    with store._tx() as conn:
        pol = learning._active(conn, repo_root)
        if not pol:
            return {"selected": None, "inject": False, "reason": "learning_disabled"}
        if pol["role"] != role or pol["config"] != config:
            return {"selected": None, "inject": False, "reason": "policy_role_or_config_mismatch"}
        if not exp_store._table_exists(conn, "learn_experiences"):
            return {"selected": None, "inject": False, "reason": "no_experiences"}
        if goal_id and exp_store._table_exists(conn, "goals"):
            grow = conn.execute(
                "SELECT contract_json FROM goals WHERE goal_id=? AND repo_root=?",
                (goal_id, repo_root),
            ).fetchone()
            if grow is not None and grow["contract_json"]:
                try:
                    parsed_gc = json.loads(grow["contract_json"])
                    if isinstance(parsed_gc, dict):
                        goal_contract = parsed_gc
                except ValueError:
                    goal_contract = None
        if is_readonly_task(task, contract=goal_contract):
            return {"selected": None, "inject": False, "reason": "readonly_excluded"}
        exp_store.audit_experiences(conn, repo_root)
        rows = conn.execute(
            """SELECT * FROM learn_experiences
               WHERE project=? AND state IN ('active', 'canary', 'shadow')
               ORDER BY created DESC""",
            (repo_root,),
        ).fetchall()
        live_refs = exp_store.live_evidence_digests(conn, repo_root)

        eligible: list[tuple[float, dict[str, Any], Any, dict[str, Any]]] = []
        for row in rows:
            if exp_store._experience_retire_reason(conn, repo_root, row, live_refs) is not None:
                continue
            payload = exp_store._read_experience(row)
            if payload["role"] != role or payload["config"] != config:
                continue
            row_mode = str(row["deployed_mode"])
            ok, diag = task_is_eligible_for_experience(
                payload, task, deployed_mode=row_mode, contract=goal_contract
            )
            if not ok:
                continue
            if row["state"] == "canary" or role == "planner":
                if (
                    exp_store._trusted_trial_status_in_conn(
                        conn,
                        repo_root,
                        row,
                        expected_mode=str(row["deployed_mode"]),
                        check_incumbent=(row["state"] != "active"),
                        expected_worker_config=worker_config if role == "planner" else None,
                    )
                    is not None
                ):
                    continue
            if not _deployment_supported_on_host(
                str(row["deployed_mode"]), payload, sandbox_available=host_sb_ok
            ):
                continue
            eligible.append((diag["score"], payload, row, diag))

        if not eligible:
            return {"selected": None, "inject": False, "reason": "abstained_low_confidence"}

        task_id = str(task.get("task_id") or "")
        # Evaluate canary challengers first, falling back seamlessly to active incumbents for non-canary buckets!
        canaries = sorted(
            [e for e in eligible if e[2]["state"] == "canary"],
            key=lambda x: (x[0], float(x[2]["activated"] or 0.0)),
            reverse=True,
        )
        actives = sorted(
            [e for e in eligible if e[2]["state"] == "active"],
            key=lambda x: (x[0], float(x[2]["activated"] or 0.0)),
            reverse=True,
        )
        shadows = sorted(
            [e for e in eligible if e[2]["state"] == "shadow"],
            key=lambda x: (x[0], float(x[2]["created"] or 0.0)),
            reverse=True,
        )

        chosen_tuple: tuple[float, dict[str, Any], Any, dict[str, Any]] | None = None
        inject = False
        phase = "shadow"
        shadow_observations: list[tuple[dict[str, Any], Any]] = []

        for c_item in canaries:
            _, c_payload, c_row, _ = c_item
            bucket = _canary_bucket(repo_root, c_payload["id"], goal_id, task_id)
            if bucket < int(c_row["canary_percent"]):
                chosen_tuple = c_item
                inject = True
                phase = "matched"
                break
            else:
                shadow_observations.append((c_payload, c_row))

        if chosen_tuple is None and actives:
            chosen_tuple = actives[0]
            inject = True
            phase = "matched"

        if chosen_tuple is None and shadows:
            chosen_tuple = shadows[0]
            inject = False
            phase = "shadow"

        # Always record eligible shadow-state challengers EVEN WHEN an active incumbent or canary is selected!
        chosen_id = chosen_tuple[1]["id"] if chosen_tuple is not None else None
        seen_shadow_ids = {p["id"] for p, _ in shadow_observations}
        for _, s_payload, s_row, _ in shadows:
            if s_payload["id"] != chosen_id and s_payload["id"] not in seen_shadow_ids:
                shadow_observations.append((s_payload, s_row))
                seen_shadow_ids.add(s_payload["id"])

        pending_fs_bindings: list[tuple[str, str, str, str]] = []

        if chosen_tuple is None and shadow_observations:
            # Canary existed with no active incumbent and bucket missed canary_percent
            c_payload, c_row = shadow_observations[0]
            if dispatch_id:
                primary_mode = str(c_row["deployed_mode"])
                ok_primary, ins_primary = exp_store.bind_experience_use_in_conn(
                    conn,
                    repo_root=repo_root,
                    dispatch=dispatch_id,
                    experience_id=c_payload["id"],
                    role=role,
                    goal_id=goal_id,
                    task_id=task_id or None,
                    config=config,
                    prompt_text=extract.effective_experience_body(c_payload, deployed_mode=primary_mode),
                    phase="shadow",
                    deployed_mode=primary_mode,
                )
                if not ok_primary:
                    return {
                        "selected": None,
                        "inject": False,
                        "phase": "none",
                        "body": None,
                        "reason": "dispatch_id_conflict",
                    }
                if ins_primary:
                    pending_fs_bindings.append((dispatch_id, c_payload["id"], primary_mode, "shadow"))
                for s_payload, s_row in shadow_observations[1:]:
                    sec_disp = f"shadow-{dispatch_id}-{s_payload['id'][:8]}"
                    sec_mode = str(s_row["deployed_mode"])
                    _, ins_sec = exp_store.bind_experience_use_in_conn(
                        conn,
                        repo_root=repo_root,
                        dispatch=sec_disp,
                        experience_id=s_payload["id"],
                        role=role,
                        goal_id=goal_id,
                        task_id=task_id or None,
                        config=config,
                        prompt_text=extract.effective_experience_body(s_payload, deployed_mode=sec_mode),
                        phase="shadow",
                        deployed_mode=sec_mode,
                    )
                    if ins_sec:
                        pending_fs_bindings.append((sec_disp, s_payload["id"], sec_mode, "shadow"))
            holdback_diag = score_experience_for_task(
                c_payload, task, deployed_mode=str(c_row["deployed_mode"]), contract=goal_contract
            )
            ret_doc = {
                "selected": c_payload["id"],
                "state": str(c_row["state"]),
                "deployed_mode": str(c_row["deployed_mode"]),
                "inject": False,
                "phase": "shadow",
                "body": None,
                "token_estimate": c_payload["token_estimate"],
                "score": holdback_diag["score"],
                "diagnostics": holdback_diag,
                "shadow_candidates": [s_p["id"] for s_p, _ in shadow_observations],
                "reason": "canary_holdback_observed",
            }
        else:
            assert chosen_tuple is not None
            best_score, best_payload, best_row, best_diag = chosen_tuple
            deployed_mode = str(best_row["deployed_mode"])
            rendered_body = extract.effective_experience_body(
                best_payload, deployed_mode=deployed_mode, dispatch_id=dispatch_id
            )
            if dispatch_id:
                ok_bind, ins_main = exp_store.bind_experience_use_in_conn(
                    conn,
                    repo_root=repo_root,
                    dispatch=dispatch_id,
                    experience_id=best_payload["id"],
                    role=role,
                    goal_id=goal_id,
                    task_id=task_id or None,
                    config=config,
                    prompt_text=rendered_body,
                    phase=phase,
                    deployed_mode=deployed_mode,
                )
                if not ok_bind:
                    return {
                        "selected": None,
                        "inject": False,
                        "phase": "none",
                        "body": None,
                        "reason": "dispatch_id_conflict",
                    }
                if ins_main:
                    pending_fs_bindings.append((dispatch_id, best_payload["id"], deployed_mode, phase))
                for s_payload, s_row in shadow_observations:
                    sh_disp = f"shadow-{dispatch_id}-{s_payload['id'][:8]}"
                    sh_mode = str(s_row["deployed_mode"])
                    _, ins_sh = exp_store.bind_experience_use_in_conn(
                        conn,
                        repo_root=repo_root,
                        dispatch=sh_disp,
                        experience_id=s_payload["id"],
                        role=role,
                        goal_id=goal_id,
                        task_id=task_id or None,
                        config=config,
                        prompt_text=extract.effective_experience_body(s_payload, deployed_mode=sh_mode),
                        phase="shadow",
                        deployed_mode=sh_mode,
                    )
                    if ins_sh:
                        pending_fs_bindings.append((sh_disp, s_payload["id"], sh_mode, "shadow"))
            ret_doc = {
                "selected": best_payload["id"],
                "state": str(best_row["state"]),
                "deployed_mode": deployed_mode,
                "inject": inject,
                "phase": phase,
                "body": rendered_body if inject else None,
                "token_estimate": extract.estimate_tokens(rendered_body),
                "score": best_score,
                "diagnostics": best_diag,
                "shadow_candidates": [s_p["id"] for s_p, _ in shadow_observations],
                "reason": "matched" if inject else "shadow_observed",
            }

    for disp_b, exp_b, mode_b, phase_b in pending_fs_bindings:
        exp_store.write_dispatch_db_binding(
            store,
            repo_root,
            disp_b,
            exp_b,
            deployed_mode=mode_b,
            phase=phase_b,
        )
    return ret_doc
