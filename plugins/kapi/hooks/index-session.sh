#!/usr/bin/env bash
# Provider-neutral SessionStart index for kapi.session.detect_via_hook.
# Best-effort only: a malformed payload or unwritable cache must never block startup.
#
# Runtime-host identification priority (add-kimi-native-runtime D5):
#   1. Explicit CLI `--runtime-host <value>` (only Kimi's manifest-declared hook
#      passes this today; Claude/Codex hooks.json invocations never pass argv
#      and are unaffected).
#   2. Existing `source` string containing "codex" (Codex back-compat, unchanged).
#   3. `data.runtime_host` payload field passed straight through (legacy fallback).
#   4. None of the above → unset; downstream interprets missing as "claude".

set -u

# Step-0 Zero-Pollution Gate: never inject context or recurse inside Kapi-spawned Workers/Verifiers.
if [ -n "${KAPI_INTERNAL_SUBPROCESS:-}" ]; then
    exit 0
fi

RUNTIME_HOST_ARG=""
while [ $# -gt 0 ]; do
    case "$1" in
        --runtime-host)
            RUNTIME_HOST_ARG="${2:-}"
            shift 2
            ;;
        *)
            shift
            ;;
    esac
done

INPUT="$(cat)"
KAPI_HOOK_RUNTIME_HOST_ARG="$RUNTIME_HOST_ARG" python3 -c '
import json
import os
import pathlib
import sqlite3
import sys

try:
    data = json.loads(sys.stdin.read())
    cwd = data.get("cwd")
    session_id = data.get("session_id")
    # Kimi'"'"'s SessionStart payload structurally never carries transcript_path
    # (design.md Verified Platform Facts #6); required fields are narrowed to
    # cwd/session_id so this partial-index case is not swallowed whole by the
    # except-Exception fallback below. Missing transcript_path is recorded as
    # an empty string rather than the record being dropped.
    if not all(isinstance(v, str) and v for v in (cwd, session_id)):
        raise ValueError("missing common session fields")
    transcript_path_raw = data.get("transcript_path")
    transcript_path = transcript_path_raw if isinstance(transcript_path_raw, str) else ""
    resolved_cwd = str(pathlib.Path(cwd).resolve())
    # kapi proj_key_for() mangles the path as given (no symlink resolution), so a
    # symlinked cwd must be indexed under both keys for detect_via_hook to hit.
    keys = {resolved_cwd.replace("/", "-") or "-"}
    if cwd.startswith("/"):
        keys.add(cwd.rstrip("/").replace("/", "-") or "-")
    cache_dir = pathlib.Path.home() / "task_log" / ".session-cache" / "by-cwd"
    cache_dir.mkdir(parents=True, exist_ok=True)
    explicit_runtime_host = os.environ.get("KAPI_HOOK_RUNTIME_HOST_ARG") or ""
    if explicit_runtime_host:
        runtime_host = explicit_runtime_host
    elif "codex" in str(data.get("source", "")).lower():
        runtime_host = "codex"
    else:
        runtime_host = data.get("runtime_host")
    record = {
        "session_id": session_id,
        "transcript_path": transcript_path,
        "cwd": resolved_cwd,
        "runtime_host": runtime_host,
    }
    line = json.dumps(record, ensure_ascii=False) + "\n"
    for proj_key in keys:
        with (cache_dir / f"{proj_key}.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(line)

    # Channel 2 (Tier-0 Gated Awareness): ONLY emit <=3 lines when this repo has an active Goal
    # or pending human decision. Emit strictly 0 bytes for repos without active Kapi work.
    cur = pathlib.Path(resolved_cwd)
    home_resolved = pathlib.Path.home().resolve()
    repo_root = None
    for cand in (cur, *cur.parents[:8]):
        if (cand / ".git").exists():
            repo_root = cand
            break
        if cand != home_resolved and (cand / ".kapi").exists():
            repo_root = cand
            break
    if repo_root is not None:
        mangled = str(repo_root.resolve()).replace("/", "-").lstrip("-") or "default"
        # Match canonical store.default_db_path() precedence (home ~/.kapi/v3/<mangled>/kapi-v3.db + legacy fallbacks).
        db_candidates = [
            home_resolved / ".kapi" / "v3" / mangled / "kapi-v3.db",
            home_resolved / ".kapi" / "v3" / mangled / "spine-v3.db",
            home_resolved / ".spine" / "v3" / mangled / "spine-v3.db",
        ]
        db_path = next((p for p in db_candidates if p.is_file()), None)
        if db_path is not None:
            conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=0.2)
            try:
                active_count = conn.execute(
                    "SELECT COUNT(*) FROM goals WHERE phase IN (\x27active\x27,\x27awaiting_coordinator\x27,\x27needs_human\x27,\x27paused_budget\x27)"
                ).fetchone()[0]
                goals = conn.execute(
                    "SELECT goal_id, phase FROM goals WHERE phase IN (\x27active\x27,\x27awaiting_coordinator\x27,\x27needs_human\x27,\x27paused_budget\x27) ORDER BY updated_at DESC LIMIT 2"
                ).fetchall()
                pending = conn.execute(
                    "SELECT COUNT(*) FROM human_approvals WHERE status = \x27pending\x27"
                ).fetchone()[0]
            finally:
                conn.close()
            if active_count or pending:
                top = ", ".join(f"{g[0]}({g[1]})" for g in goals[:2]) or "none"
                hub_url = os.environ.get("KAPI_HUB_URL") or "http://127.0.0.1:8770/#inbox"
                lines = [
                    f"[Kapi Active] {active_count} active goal(s), {pending} pending decision(s) in {repo_root.name}: {top}",
                ]
                if goals:
                    lines.append(f"Inspect: kapi goal digest --goal-id {goals[0][0]} | kapi inbox (MCP: kapi_goal_status / kapi_inbox_list)")
                else:
                    lines.append("Inspect: kapi inbox (MCP: kapi_inbox_list)")
                if pending:
                    lines.append(f"Human approval required (never auto-approve): kapi inbox decide --help | Hub: {hub_url}")
                sys.stdout.write("\n".join(lines) + "\n")
except Exception:
    pass
' <<<"$INPUT" 2>/dev/null || true

exit 0
