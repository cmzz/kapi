"""CLI access to a project's private skill/experience register, outcomes, and trials."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

from .. import _io
from . import learn_queue, learning, remember, router

# Static, privacy-safe remediation hints keyed strictly by known identifier error codes.
# Never interpolates raw exception text or stdin payloads.
_DIAGNOSTIC_HINTS: dict[str, tuple[str, str]] = {
    "learning_disabled": (
        "Project learning is currently disabled for this repository.",
        "kapi learn enable --repo . --profile <profile> --role worker --total 0",
    ),
    "learning_project_missing": (
        "Target --repo directory does not exist.",
        "kapi learn status --repo <valid_repo_path>",
    ),
    "trial_not_confirmed_or_routing_failed": (
        "Preview digest mismatched or suite routing failed (positive miss / negative false positive).",
        "kapi learn trial --repo . --candidate <id> --suite <external_suite_dir>",
    ),
    "insufficient_learning_budget": (
        "Remaining total, daily, or per-skill learning budget is below the required reservation.",
        "kapi learn status --repo .",
    ),
    "learning_reconciliation_required": (
        "An interrupted learning trial or extraction has unknown actual spend and must be reconciled.",
        "kapi learn reconcile --repo . --digest <digest> --actual <usd>",
    ),
    "stale_candidate": (
        "Candidate is no longer in 'candidate' state, expired (14d), or its parent pointer moved.",
        "kapi learn status --repo .",
    ),
    "learning_evidence_changed": (
        "Underlying verified delivery evidence changed, was challenged, or was revoked.",
        "kapi learn drain --repo .",
    ),
    "pinned_recovery_pipe_required": (
        "Recovery ledger verification requires --expect-digest and piped JSON on stdin.",
        "kapi learn compose --repo . --candidate <id> --expect-digest <digest> --recovery-stdin < ledger.json",
    ),
    "missing_trusted_trial": (
        "Cannot advance rollout without a settled, passing trusted trial record.",
        "kapi learn evaluate --repo . --experience <id> --suite <external_suite.json> --profile <profile>",
    ),
    "insufficient_shadow_observations": (
        "Advancing from shadow to canary requires at least one observed shadow/matched request.",
        "kapi learn experiences --repo .",
    ),
    "insufficient_canary_observations": (
        "Advancing canary percentage requires at least one verified loaded execution at the current stage.",
        "kapi learn experiences --repo .",
    ),
    "disabled_experience_terminal": (
        "Disabled experiences are terminal and cannot be re-enabled without fresh evidence extraction.",
        "kapi learn experiences --repo . --extract",
    ),
    "unknown_experience": (
        "Specified experience ID was not found in this project's experience registry.",
        "kapi learn experiences --repo .",
    ),
    "external_suite_required": (
        "Evaluation suite file must reside outside the target repository checkout.",
        "kapi learn evaluate --repo . --experience <id> --suite /path/outside/repo/suite.json --profile <profile>",
    ),
    "promotion_pool_contamination": (
        "Promotion cases overlap extraction sources, published regressions, or duplicate task text.",
        "kapi learn experiences --repo .",
    ),
    "missing_protected_path": (
        "One or more declared protected Oracle paths do not exist at the case base commit.",
        "kapi learn evaluate --repo . --experience <id> --suite <external_suite.json> --profile <profile>",
    ),
    "capability_not_bound": (
        "This experience does not declare a diagnostic capability binding.",
        "kapi learn experiences --repo .",
    ),
    "reconciled_below_known_lower_bound": (
        "Reconciled actual USD cannot be lower than the trial's already observed lower-bound spend.",
        "kapi learn status --repo .",
    ),
    "evaluation_infrastructure_error": (
        "Evaluation aborted due to local git worktree, sandbox, or Oracle infrastructure error.",
        "kapi doctor",
    ),
    "worker_config_mismatch": (
        "Planner evaluation requires an explicit --worker-profile matching the active incumbent trial.",
        "kapi learn evaluate --repo . --experience <id> --suite <external_suite.json> --profile <planner> --worker-profile <worker>",
    ),
    "incompatible_observation_file_write_scope": (
        "Declared capability observation_file lies outside one or more promotion cases' authorized write_scopes.",
        "kapi learn evaluate --repo . --experience <id> --suite <external_suite.json> --profile <profile>",
    ),
    "invalid_observation_file_path": (
        "Declared capability observation_file is not a normalized relative workspace path.",
        "kapi learn experiences --repo .",
    ),
    "unrecoverable_trial_exposure": (
        "A prior learning trial had corrupted result metadata whose holdout exposure could not be verified.",
        "kapi learn status --repo .",
    ),
}


def _resolve_main_git_common_root(base: Path) -> Path | None:
    """Return the main Git repository root ONLY when ``base`` is a linked/detached worktree."""
    common = subprocess.run(
        ["git", "-C", str(base), "rev-parse", "--git-common-dir"],
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    if common.returncode == 0 and common.stdout.strip():
        raw_common = Path(common.stdout.strip())
        resolved_common = (base / raw_common).resolve() if not raw_common.is_absolute() else raw_common.resolve()
        if resolved_common.name == ".git" and resolved_common.parent.is_dir():
            cand = resolved_common.parent.resolve()
            if cand != base:
                return cand
    return None


def _read_bounded_stdin_json(max_bytes: int = 16_384) -> dict:
    if sys.stdin.isatty():
        raise ValueError("stdin_json_pipe_required")
    payload = sys.stdin.read(max_bytes + 1)
    if len(payload) > max_bytes or len(payload.encode("utf-8", errors="replace")) > max_bytes:
        raise ValueError("invalid_observations")

    def unique(pairs):
        if len(dict(pairs)) != len(pairs):
            raise ValueError("invalid_observations")
        return dict(pairs)

    try:
        doc = json.loads(
            payload,
            object_pairs_hook=unique,
            parse_constant=lambda _c: (_ for _ in ()).throw(ValueError("invalid_observations")),
        )
    except (ValueError, RecursionError):
        raise ValueError("invalid_observations") from None
    if type(doc) is not dict:
        raise ValueError("invalid_observations")
    return doc


def _read_bounded_observation_stdin_json(max_bytes: int = 16_384) -> dict:
    """Decode capability diagnostic stdin JSON while preserving duplicate-key evidence for irreversible checks."""
    from . import capabilities

    if sys.stdin.isatty():
        raise ValueError("stdin_json_pipe_required")
    payload = sys.stdin.read(max_bytes + 1)
    if len(payload) > max_bytes or len(payload.encode("utf-8", errors="replace")) > max_bytes:
        raise ValueError("invalid_observations")
    try:
        doc = capabilities.loads_observation_json(payload)
    except (ValueError, RecursionError):
        raise ValueError("invalid_observations") from None
    if type(doc) is not dict:
        raise ValueError("invalid_observations")
    return doc


def register(sub):
    group = sub.add_parser("learn", help="Project-private memory, A/B/C skill trials, and evidence-gated self-evolution")
    group.add_argument("--db")
    actions = group.add_subparsers(required=True, dest="learn_cmd")
    for action in (
        "legacy",
        "enable",
        "status",
        "drain",
        "history",
        "show",
        "compose",
        "trial",
        "enroll",
        "plan",
        "work",
        "stop",
        "reconcile",
        "outcomes",
        "experiences",
        "evaluate",
        "rollout",
        "check-capability",
    ):
        p = actions.add_parser(action)
        p.add_argument("--repo", default=".")
        p.add_argument("--db", default=argparse.SUPPRESS)
        if action == "legacy":
            p.add_argument("--result", required=True, type=Path)
        if action == "enable":
            p.add_argument("--profile", required=True)
            p.add_argument("--role", choices=("worker", "planner"), default="worker")
            p.add_argument("--total", type=float, default=0)
            p.add_argument("--daily", type=float)
            p.add_argument("--per-skill", type=float)
        if action == "compose":
            source = p.add_mutually_exclusive_group()
            source.add_argument(
                "--recovery-stdin",
                action="store_true",
                help="Read one private request/effect acknowledgment ledger from stdin",
            )
            source.add_argument("--facts", help="JSON object of aggregate integer observations")
            p.add_argument("--expect-digest")
        if action in ("show", "compose", "trial", "stop"):
            p.add_argument("--candidate", required=action != "stop")
        if action == "plan":
            p.add_argument("--goal-id", required=True)
            p.add_argument("--profile", required=True)
        if action == "work":
            p.add_argument("--watch", action="store_true")
        if action == "enroll":
            p.add_argument("--method", choices=sorted(learning._METHODS), required=True)
            p.add_argument(
                "--action",
                choices=sorted(learning._MOVES),
                action="append",
                required=True,
            )
        if action in ("trial", "enroll"):
            p.add_argument("--suite", required=True, type=Path)
            p.add_argument("--expect-digest")
        if action == "reconcile":
            p.add_argument("--digest", required=True)
            p.add_argument("--actual", type=float, required=True)
        if action == "experiences":
            p.add_argument("--extract", action="store_true", help="Drain and extract verified repair experiences")
            p.add_argument("--capability-json", help="Optional JSON capability binding {capability, spec} during --extract")
        if action == "evaluate":
            p.add_argument("--experience", required=True)
            p.add_argument("--suite", required=True, type=Path)
            p.add_argument("--profile", required=True)
            p.add_argument("--worker-profile", help="Optional generator/worker profile when evaluating planner experiences")
        if action == "rollout":
            p.add_argument("--experience", required=True)
            mode = p.add_mutually_exclusive_group(required=True)
            mode.add_argument("--advance", action="store_true")
            mode.add_argument("--disable", action="store_true")
        if action == "check-capability":
            p.add_argument("--experience", required=True)
            p.add_argument("--dispatch")
        p.set_defaults(handler=cmd, _cmd_path=f"learn {action}")


def _run(args):
    from . import host
    from .store import KapiStore, default_db_path

    if args.learn_cmd == "legacy":
        # The legacy reader must not even create the new database.
        doc = json.loads(args.result.read_text(encoding="utf-8"))
        if not isinstance(doc, dict):
            raise ValueError("invalid_legacy_result")
        return {"summary": remember.legacy_summary(doc)}
    from .cli_v3 import _resolve_repo_root

    repo_path = _resolve_repo_root(args.repo)
    repo = str(repo_path)
    if not repo_path.is_dir():
        raise ValueError("learning_project_missing")
    db_override = getattr(args, "db", None) or os.environ.get("KAPI_DB_PATH")

    def _make_store(db_p: Path):
        if hasattr(args, "caller"):
            return host.HostStore(
                db_p,
                args.caller,
                approval_id=getattr(args, "approval_id", None),
                revision=getattr(args, "revision", None),
            )
        return KapiStore(db_p)

    db_file = Path(db_override) if db_override else default_db_path(repo_path)
    store = None
    op = args.learn_cmd
    if op == "check-capability" and getattr(args, "dispatch", None):
        from . import experience as _exp_chk

        has_local_dispatch = False
        if db_file.exists():
            loc_store = _make_store(db_file)
            with loc_store._ro() as conn:
                if _exp_chk._table_exists(conn, "learn_experience_uses"):
                    has_local_dispatch = (
                        conn.execute(
                            "SELECT 1 FROM learn_experience_uses WHERE project=? AND dispatch=? AND experience_id=? LIMIT 1",
                            (repo, args.dispatch, args.experience),
                        ).fetchone()
                        is not None
                    )
            if has_local_dispatch:
                store = loc_store
        if not has_local_dispatch:
            main_root = _resolve_main_git_common_root(repo_path)
            if main_root is not None:
                main_db = Path(db_override) if db_override else default_db_path(main_root)
                if main_db.exists():
                    cand_store = _make_store(main_db)
                    owns_dispatch = False
                    with cand_store._ro() as conn:
                        if _exp_chk._table_exists(conn, "learn_experience_uses"):
                            owns_dispatch = (
                                conn.execute(
                                    "SELECT 1 FROM learn_experience_uses WHERE project=? AND dispatch=? AND experience_id=? LIMIT 1",
                                    (str(main_root), args.dispatch, args.experience),
                                ).fetchone()
                                is not None
                            )
                    if owns_dispatch:
                        has_local_dispatch = True
                        repo_path = main_root
                        repo = str(main_root)
                        db_file = main_db
                        store = cand_store
            if not has_local_dispatch:
                bound = _exp_chk.resolve_dispatch_db_binding(
                    repo_path,
                    args.dispatch,
                    args.experience,
                    main_root=main_root,
                )
                if bound is not None:
                    bound_repo, bound_db = bound
                    if not db_override or bound_db.resolve() == Path(db_override).resolve():
                        cand_store = _make_store(bound_db)
                        owns_bound = False
                        with cand_store._ro() as conn:
                            if _exp_chk._table_exists(conn, "learn_experience_uses"):
                                owns_bound = (
                                    conn.execute(
                                        "SELECT 1 FROM learn_experience_uses WHERE project=? AND dispatch=? AND experience_id=? LIMIT 1",
                                        (str(bound_repo), args.dispatch, args.experience),
                                    ).fetchone()
                                    is not None
                                )
                        if owns_bound:
                            has_local_dispatch = True
                            repo_path = bound_repo
                            repo = str(bound_repo)
                            db_file = bound_db
                            store = cand_store
    if op not in ("check-capability", "outcomes") and store is None:
        store = _make_store(db_file)
    if op == "enable":
        profile = router.resolve_profile(args.profile, router.load_goal_profiles(repo))
        return learning.configure(
            store,
            repo,
            profile=profile,
            role=args.role,
            total=args.total,
            daily=args.daily,
            per_skill=args.per_skill,
        )
    if op == "compose":
        from .evolution import compose

        facts = None
        if args.recovery_stdin:
            if not args.expect_digest or sys.stdin.isatty():
                raise ValueError("pinned_recovery_pipe_required")
            facts = _read_bounded_stdin_json(4096)
            return compose(store, repo, args.candidate, recovery=facts, expect_digest=args.expect_digest)
        if args.facts is not None:
            payload = args.facts
            if len(payload) > 4096:
                raise ValueError("invalid_observations")

            def unique(pairs):
                if len(dict(pairs)) != len(pairs):
                    raise ValueError("invalid_observations")
                return dict(pairs)

            try:
                facts = json.loads(payload, object_pairs_hook=unique)
            except (ValueError, RecursionError):
                raise ValueError("invalid_observations") from None
            if type(facts) is not dict:
                raise ValueError("invalid_observations")
        return compose(store, repo, args.candidate, facts=facts, expect_digest=args.expect_digest)
    if op == "outcomes":
        from . import outcomes

        if store is not None:
            return outcomes.project_repo_outcomes(store, repo)
        return outcomes.project_repo_outcomes_readonly(db_file, repo)
    if op == "experiences":
        from . import experience, oracle as _oracle

        cap_binding = None
        if args.capability_json:
            if not args.extract:
                raise ValueError("capability_binding_requires_extract")
            if len(args.capability_json) > 8192:
                raise ValueError("invalid_capability_binding")
            try:
                cap_binding = json.loads(args.capability_json, object_pairs_hook=_oracle._object)
            except (ValueError, RecursionError):
                raise ValueError("invalid_capability_binding") from None
            if type(cap_binding) is not dict:
                raise ValueError("invalid_capability_binding")

        extracted = (
            experience.extract_experiences(store, repo, capability_binding=cap_binding)
            if args.extract
            else None
        )
        return {
            "experiences": experience.list_experiences(store, repo, public_only=True),
            **({"extraction": extracted} if extracted is not None else {}),
        }
    if op == "evaluate":
        from . import evaluation

        profiles = router.load_goal_profiles(repo)
        profile = router.resolve_profile(args.profile, profiles)
        w_profile = (
            router.resolve_profile(args.worker_profile, profiles)
            if getattr(args, "worker_profile", None)
            else None
        )
        return evaluation.public_evaluation_view(
            evaluation.evaluate_from_suite_file(
                store, repo, args.experience, args.suite, profile=profile, worker_profile=w_profile
            )
        )
    if op == "rollout":
        from . import evaluation, experience, experience_extract as extract

        if args.disable:
            updated = experience.transition_experience(
                store, repo, args.experience, target_state="disabled", reason="manual"
            )
        else:
            updated = evaluation.advance_experience_rollout(store, repo, args.experience)
        return {"experience": extract.public_experience_view(updated)}
    if op == "check-capability":
        from . import capabilities, experience
        from .capabilities import sandbox

        def _get_inflight_dispatch_row(conn, dispatch_id: str, exp_id: str):
            if not experience._table_exists(conn, "learn_experience_uses"):
                return None
            row = conn.execute(
                """SELECT goal_id, phase, observably_used, outcome FROM learn_experience_uses
                   WHERE project=? AND dispatch=? AND experience_id=?
                     AND phase IN ('matched', 'loaded', 'offered', 'eval_probe')
                     AND deployed_mode='skill_tool'""",
                (repo, dispatch_id, exp_id),
            ).fetchone()
            if row is None:
                return None
            phase = str(row["phase"])
            if phase == "eval_probe":
                return row
            outcome = str(row["outcome"] or "unknown")
            if phase == "offered":
                if outcome not in ("unknown", "duplicate_effect", "counterexample"):
                    return None
                gid = row["goal_id"]
                if gid and experience._table_exists(conn, "goals"):
                    grow = conn.execute(
                        "SELECT phase, start_key FROM goals WHERE goal_id=? AND repo_root=?",
                        (gid, repo),
                    ).fetchone()
                    if grow is not None and (grow["start_key"] or str(grow["phase"]) not in ("active", "paused")):
                        return None
                return row
            if experience._table_exists(conn, "attempts"):
                arow = conn.execute(
                    "SELECT status FROM attempts WHERE attempt_id=?",
                    (dispatch_id,),
                ).fetchone()
                if arow is not None:
                    if str(arow["status"]) not in ("reserved", "running"):
                        return None
                    return row if outcome in ("unknown", "duplicate_effect", "counterexample") else None
            if phase == "matched" and outcome in ("unknown", "duplicate_effect", "counterexample"):
                return row
            if phase == "loaded" and outcome == "unknown":
                return row
            return None

        try:
            obs_payload = _read_bounded_observation_stdin_json(16_384)
        except ValueError as exc:
            if str(exc) == "invalid_observations" and args.dispatch and db_file.exists():
                if store is None:
                    store = _make_store(db_file)
                matches_err = [x for x in experience.list_experiences(store, repo) if x["id"] == args.experience]
                if (
                    matches_err
                    and not matches_err[0].get("corrupted")
                    and isinstance(matches_err[0].get("capability_binding"), dict)
                ):
                    with store._tx() as conn:
                        prow_err = _get_inflight_dispatch_row(conn, args.dispatch, args.experience)
                        if prow_err is not None:
                            prev_obs_err = int(prow_err["observably_used"] or 0)
                            already_irrev_err = (
                                prev_obs_err == -2
                                or str(prow_err["outcome"] or "") in experience.IRREVERSIBLE_FAILURE_OUTCOMES
                            )
                            if not already_irrev_err and prev_obs_err != -3:
                                conn.execute(
                                    """UPDATE learn_experience_uses
                                       SET observably_used=-1
                                       WHERE project=? AND dispatch=? AND experience_id=?""",
                                    (repo, args.dispatch, args.experience),
                                )
            raise
        if not db_file.exists():
            raise ValueError("unknown_experience")
        if store is None:
            store = _make_store(db_file)
        matches = [x for x in experience.list_experiences(store, repo) if x["id"] == args.experience]
        if not matches:
            raise ValueError("unknown_experience")
        exp_rec = matches[0]
        if exp_rec.get("corrupted"):
            raise ValueError("disabled_experience_terminal")
        if exp_rec.get("state") == "disabled":
            # Allow ONLY an already-injected, currently in-flight dispatch snapshot to finish its diagnostic check!
            has_inflight = False
            if args.dispatch:
                with store._ro() as conn:
                    has_inflight = _get_inflight_dispatch_row(conn, args.dispatch, args.experience) is not None
            if not has_inflight:
                raise ValueError("disabled_experience_terminal")
        elif args.dispatch:
            with store._ro() as conn:
                if _get_inflight_dispatch_row(conn, args.dispatch, args.experience) is None:
                    raise ValueError("dispatch_not_inflight")
        cap = exp_rec.get("capability_binding")
        if not isinstance(cap, dict):
            raise ValueError("capability_not_bound")
        res = sandbox.run_sandboxed_capability(
            cap["capability"], cap["spec"], obs_payload, target_dir=repo
        )
        is_infra_unavail = not bool(res.get("executed"))
        ok_consistent = bool(
            res.get("executed") and res.get("ok") and res.get("result") == "consistent"
        )
        failed_codes = {str(x) for x in (res.get("failed") or [])}
        has_irrev_violation = bool(failed_codes & capabilities.IRREVERSIBLE_CAPABILITY_FAILURES)
        irrev_outcome = (
            "duplicate_effect" if "duplicate_durable_effect" in failed_codes else "counterexample"
        )
        obs_code = (
            -3
            if is_infra_unavail
            else (1 if ok_consistent else (-2 if has_irrev_violation else -1))
        )
        if args.dispatch:
            with store._tx() as conn:
                prow = _get_inflight_dispatch_row(conn, args.dispatch, args.experience)
                if prow is None:
                    raise ValueError("dispatch_not_inflight")
                prev_obs_code = int(prow["observably_used"] or 0)
                already_irrev = (
                    prev_obs_code == -2
                    or str(prow["outcome"] or "") in experience.IRREVERSIBLE_FAILURE_OUTCOMES
                )
                if has_irrev_violation and str(prow["phase"]) != "eval_probe":
                    conn.execute(
                        """UPDATE learn_experience_uses
                           SET observably_used=-2,
                               outcome=CASE
                                 WHEN outcome='duplicate_effect' THEN 'duplicate_effect'
                                 WHEN outcome IN ('counterexample', 'cost_overrun') AND ? != 'duplicate_effect' THEN outcome
                                 ELSE ?
                               END
                           WHERE project=? AND dispatch=? AND experience_id=?""",
                        (irrev_outcome, irrev_outcome, repo, args.dispatch, args.experience),
                    )
                    experience.audit_experiences(conn, repo)
                elif not already_irrev and not (prev_obs_code == -3 and obs_code != -2):
                    conn.execute(
                        """UPDATE learn_experience_uses
                           SET observably_used=?
                           WHERE project=? AND dispatch=? AND experience_id=?""",
                        (obs_code, repo, args.dispatch, args.experience),
                    )
        return {
            "mode": "diagnostic",
            "executed": bool(res.get("executed")),
            "result": res.get("result", res.get("reason")),
            "failed": res.get("failed", []),
            "missing": res.get("missing", []),
        }
    if op == "show":
        return learning.describe(store, repo, args.candidate)
    if op == "history":
        return {"history": learning.history(store, repo)}
    if op == "drain":
        return learning.drain(store, repo)
    if op == "enroll":
        return learn_queue.enroll(
            store, repo, args.method, args.action, args.suite, args.expect_digest
        )
    if op == "plan":
        profile = router.resolve_profile(args.profile, router.load_goal_profiles(repo))
        return learning.initial_plan(store, repo, args.goal_id, profile)
    if op == "work":
        return learn_queue.run(store, repo, args.watch)
    if op == "trial":
        return learning.trial(
            store, repo, args.candidate, args.suite, args.expect_digest
        )
    if op == "stop":
        learning.stop(store, repo, args.candidate)
    if op == "reconcile":
        return learning.reconcile(store, repo, args.digest, args.actual)
    return learning.status(store, repo)


def cmd(args):
    try:
        result = _run(args)
    except Exception as exc:
        reason = str(exc)
        if (
            not isinstance(exc, ValueError)
            or not reason.isidentifier()
            or len(reason) > 80
        ):
            reason = type(exc).__name__
        hint_entry = _DIAGNOSTIC_HINTS.get(reason)
        if hint_entry is not None:
            payload = {
                "ok": False,
                "error": "learning_unavailable",
                "message": reason,
                "hint": hint_entry[0],
                "next_command": hint_entry[1],
            }
            sys.stdout.write(
                json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
            )
            sys.stdout.flush()
            sys.exit(1)
        _io.emit_error("learning_unavailable", reason, exit_code=1)
        return
    if isinstance(result, dict):
        r_reason = str(result.get("reason") or "")
        if (result.get("ok") is False or r_reason == "evaluation_infrastructure_error") and r_reason in _DIAGNOSTIC_HINTS:
            hint_entry = _DIAGNOSTIC_HINTS[r_reason]
            payload = {
                **result,
                "ok": False,
                "error": "learning_unavailable",
                "message": r_reason,
                "hint": hint_entry[0],
                "next_command": hint_entry[1],
            }
            sys.stdout.write(
                json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
            )
            sys.stdout.flush()
            sys.exit(1)
    _io.emit({"ok": True, **result})
