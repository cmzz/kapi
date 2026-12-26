"""Kapi executive digest and read-only loopback dashboard."""
from __future__ import annotations

import html
import json
import time
from contextlib import nullcontext
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

from kapi import __version__
from . import oracle, policy
from .store import NotFoundError, KapiStore


_LEASED = {"reserved", "running", "verifying"}


def _compact_review_finding(row: Any) -> dict[str, Any] | None:
    if not isinstance(row, dict):
        return None
    out: dict[str, Any] = {}
    for key, lim in (
        ("severity", 24),
        ("defect_type", 40),
        ("repo", 80),
        ("file", 200),
        ("issue", 500),
        ("fix", 500),
        ("remediation", 500),
        ("escalation_reason", 120),
    ):
        val = row.get(key)
        if isinstance(val, str) and val.strip():
            out[key] = oracle._redact(val.strip())[:lim]
    line = row.get("line")
    if isinstance(line, int) and not isinstance(line, bool):
        out["line"] = line
    if "anchored" in row:
        out["anchored"] = bool(row["anchored"])
    return out or None


def format_evidence_review_projection(ev_rev: dict[str, Any] | None) -> dict[str, Any]:
    """Project persisted evidence_review into a bounded, redacted, actionable dict.

    Surfaces verifier summary/reason AND structured blocking/escalation findings from
    `readonly_review` so `kapi task submit`, `kapi goal show`, `kapi goal digest`,
    `kapi mcp`, and retry worker prompts never turn rejections into an opaque black box.
    """
    if not isinstance(ev_rev, dict) or not ev_rev:
        return {}
    out: dict[str, Any] = {}
    for key in (
        "status",
        "verifier_profile",
        "verifier_vendor",
        "verifier_model",
        "verdict",
        "candidate_commit",
    ):
        if key in ev_rev and ev_rev[key] is not None:
            out[key] = ev_rev[key]

    ro = ev_rev.get("readonly_review") if isinstance(ev_rev.get("readonly_review"), dict) else None
    if "verdict" not in out and ro and ro.get("verdict") is not None:
        out["verdict"] = ro.get("verdict")
    raw_rej = ev_rev.get("rejection_reason")
    if isinstance(raw_rej, str) and raw_rej.strip():
        out["rejection_reason"] = oracle._redact(raw_rej.strip())[:300]
    raw_reason = ev_rev.get("reason") or (ro.get("summary") if ro else None) or ev_rev.get("summary")
    if isinstance(raw_reason, str) and raw_reason.strip():
        out["reason"] = oracle._redact(raw_reason.strip())[:600]

    missing_ids = ev_rev.get("missing_ids")
    if isinstance(missing_ids, list) and missing_ids:
        out["missing_ids"] = [str(m) for m in missing_ids[:20]]

    if ro:
        raw_blocking = ro.get("blocking") if isinstance(ro.get("blocking"), list) else []
        blocking = [f for f in (_compact_review_finding(r) for r in raw_blocking[:12]) if f]
        if blocking:
            out["blocking_findings"] = blocking
        raw_esc = ro.get("escalation_findings") if isinstance(ro.get("escalation_findings"), list) else []
        escalation = [f for f in (_compact_review_finding(r) for r in raw_esc[:8]) if f]
        if escalation:
            out["escalation_findings"] = escalation
        raw_nb = ro.get("non_blocking") if isinstance(ro.get("non_blocking"), list) else []
        if raw_nb:
            out["non_blocking_count"] = len(raw_nb)
    return out


def _safe_attempt_projection(att: dict[str, Any], now: float) -> dict[str, Any]:
    """Preserve the recorded status. Only reconciliation can close an expired lease."""
    lease = {}
    if att["status"] in _LEASED:
        expiry = att["lease_expires_at"]
        lease = {
            "lease_expires_at": expiry,
            "health": "lease_expired" if expiry <= now else "lease_current",
        }
        if att["status"] != "verifying":
            lease["dispatch_deadline"] = att.get("dispatch_deadline")
    return {
        **lease,
        "attempt_id": att["attempt_id"],
        "task_id": att["task_id"],
        "provider": att["provider"],
        "identity": att.get("generator_vendor"),
        "profile_hash": att.get("profile_hash"),
        "settlement": att.get("usage_source"),
        "external_kind": att.get("external_kind"),
        "review": format_evidence_review_projection(att.get("evidence_review")),
        "model": att["model"],
        "status": att["status"],
        "candidate_commit": att.get("candidate_commit"),
        "reserved_usd": att.get("reserved_usd"),
        "actual_usd": att.get("actual_usd"),
        "rejection_reason": att.get("rejection_reason"),
        "created_at": att.get("created_at"),
        "updated_at": att.get("updated_at"),
    }


def build_digest_data(store: KapiStore, goal_id: str) -> dict[str, Any]:
    # Do not let a concurrent add-task give a short list the digest of a longer plan.
    with store._ro() as conn:
        conn.execute("BEGIN")
        return _snapshot(_Snapshot(conn), goal_id)


def build_incremental_digest(
    store: KapiStore,
    goal_id: str,
    *,
    since: str | None = None,
    event_limit: int = 500,
) -> dict[str, Any]:
    """Build single-snapshot incremental digest with ``prefix_hash``, ``cursor``, ``delta``, and ``refs``.

    Reads snapshot state and ascending events strictly after ``since`` inside ONE SQLite
    read transaction so concurrent writes can never skew cursor advancement or drop events.
    """
    import hashlib as _hashlib

    since_seq = 0
    since_rev = 0
    if since:
        parts = str(since).split(":", 1)
        try:
            since_seq = max(0, int(parts[0]))
            since_rev = int(parts[1]) if len(parts) > 1 else 0
        except ValueError:
            since_seq = 0
            since_rev = 0

    limit = max(1, int(event_limit))
    with store._ro() as conn:
        conn.execute("BEGIN")
        snap_store = _Snapshot(conn)
        full = _snapshot(snap_store, goal_id)
        goal = full["goal"]

        # Read active constraints from the same snapshot (table may not exist yet on fresh DBs)
        active_constraints: list[dict[str, Any]] = []
        tbl = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='goal_constraints'"
        ).fetchone()
        if tbl is not None:
            crows = conn.execute(
                "SELECT * FROM goal_constraints WHERE goal_id = ? AND status = 'active' "
                "ORDER BY created_at ASC, rowid ASC",
                (goal_id,),
            ).fetchall()
            active_constraints = [dict(r) for r in crows]

        if not since:
            max_row = conn.execute(
                "SELECT COALESCE(MAX(seq), 0) AS max_seq FROM events WHERE goal_id = ?",
                (goal_id,),
            ).fetchone()
            delivered_seq = int(max_row["max_seq"]) if max_row else 0
            delta_events: list[dict[str, Any]] = []
            has_more = False
        else:
            ev_rows = conn.execute(
                "SELECT * FROM events WHERE goal_id = ? AND seq > ? ORDER BY seq ASC LIMIT ?",
                (goal_id, since_seq, limit + 1),
            ).fetchall()
            has_more = len(ev_rows) > limit
            sliced = ev_rows[:limit]
            delta_events = []
            for r in sliced:
                d = dict(r)
                d["payload"] = json.loads(d.pop("payload_json"))
                delta_events.append(d)
            delivered_seq = int(delta_events[-1]["seq"]) if delta_events else since_seq

    prefix_material = {
        "goal_id": goal["goal_id"],
        "title": goal.get("title"),
        "objective": goal.get("objective"),
        "base_branch": goal.get("base_branch"),
        "oracle_cmd": goal.get("oracle_cmd"),
        "protected_paths": goal.get("protected_paths"),
    }
    prefix_hash = _hashlib.sha256(
        json.dumps(prefix_material, sort_keys=True, ensure_ascii=True).encode("utf-8")
    ).hexdigest()[:16]

    cur_rev = int(goal.get("revision") or 1)
    cursor = f"{delivered_seq}:{cur_rev}"
    refs = {
        "goal_id": goal_id,
        "latest_checkpoint": (full["checkpoints"][-1]["commit_sha"] if full["checkpoints"] else goal.get("base_sha")),
        "pending_approval_ids": [a["approval_id"] for a in full["pending_approvals"]],
        "active_constraint_ids": [c["constraint_id"] for c in active_constraints],
    }

    if not since:
        return {
            **full,
            "prefix_hash": prefix_hash,
            "cursor": cursor,
            "refs": refs,
            "incremental": False,
        }

    unchanged = (len(delta_events) == 0) and (cur_rev == since_rev)
    return {
        "ok": True,
        "incremental": True,
        "unchanged": unchanged,
        "has_more": has_more,
        "prefix_hash": prefix_hash,
        "cursor": cursor,
        "since": since,
        "summary": full["summary"],
        "task_counts": full["task_counts"],
        "refs": refs,
        "delta": {
            "events": delta_events,
            "pending_approvals": full["pending_approvals"],
            "active_constraints": active_constraints,
        },
    }


class _Snapshot(KapiStore):
    def __init__(self, conn):
        self.conn = conn

    def _ro(self):
        return nullcontext(self.conn)


def _summary(goal, tasks, attempts, checkpoints, approvals, now):
    current = checkpoints[-1]["commit_sha"] if checkpoints else goal["base_sha"]
    checkpoint_shas = {cp["commit_sha"] for cp in checkpoints if cp.get("commit_sha")}
    if current:
        checkpoint_shas.add(current)
    if goal.get("base_sha"):
        checkpoint_shas.add(goal["base_sha"])
    contract = goal["contract"]
    is_command_gate = bool(contract and contract.get("coverage_mode") == "command_gate")
    required = (
        set(contract.get("required_recipe_ids") or [])
        if is_command_gate
        else (set(contract["scenario_ids"]) if contract else set())
    )
    proof = {}
    cumulative_proof = {}
    final = False
    review = None
    reviewed = {}
    for att in attempts:
        receipt = att.get("oracle_receipt")
        task = tasks.get(att["task_id"])
        att_sha = att.get("candidate_commit")
        if (not contract or not task or task["status"] != "verified" or att["status"] != "verified"
                or not att_sha or att_sha not in checkpoint_shas
                or att.get("rejection_reason") is not None
                or not isinstance(receipt, dict) or receipt.get("passed") is not True):
            continue
        scope = "final" if task["kind"] == "final" else "stage"
        is_current = att_sha == current
        if scope == "final" and (not is_current or not oracle.final_bound(goal, task, att, current)):
            continue
        ids = task["scenario_ids"]
        try:
            oracle.validate_receipt(contract, receipt, scope=scope, candidate_commit=att_sha, scenario_ids=ids)
        except (KeyError, TypeError, ValueError):
            continue
        for check in receipt["checks"]:
            if check["passed"]:
                if check["id"] not in cumulative_proof:
                    cumulative_proof[check["id"]] = {"attempt_id": att["attempt_id"], "commit": att_sha, **check}
                if is_current and check["id"] not in proof:
                    proof[check["id"]] = {"attempt_id": att["attempt_id"], **check}
        if is_current and scope == "final":
            final = True
        if is_current and att.get("evidence_review") and not review:
            reviewed = _safe_attempt_projection(att, now)["review"]
            review = reviewed.get("status")
    verified = goal["phase"] == "verified" and (final if contract else bool(current))
    # Use all attempts, not just the newest 20 shown in the activity feed.
    expiries = [a["lease_expires_at"] for a in attempts if a["status"] in _LEASED]
    expired = sum(expiry <= now for expiry in expiries)
    waiting = goal["wait_kind"]
    if approvals:
        action = "approval_required"
    elif goal["phase"] in ("paused", "aborted", "needs_human"):
        action = goal["blocked_code"] or goal["phase"]
    elif verified:
        action = "release_requires_authorization"
    elif goal["phase"] == "verified":
        action = "inspect_receipt"
    elif waiting:
        action = waiting
    elif contract and not goal["start_key"]:
        action = "confirm_plan"
    elif expired:
        action = "reconcile"
    elif goal["generator_profile"] == "zcode":
        action = "handoff"
    else:
        action = "daemon"
    return {
        "scope": contract["change"] if contract else "unbound",
        "current_sha": current, "delivery_sha": current if verified else None,
        "required": len(required) if contract else None, "passed": len(proof) if contract else None,
        "missing": sorted(required - proof.keys()), "proof": proof,
        "cumulative_passed": len(cumulative_proof) if contract else None,
        "cumulative_missing": sorted(required - cumulative_proof.keys()),
        "baseline": (goal["baseline"] or {}).get("metric_value"), "target": goal["target_metric"],
        "next_action": action, "wake_at": goal["wake_at"], "reason": goal["blocked_message"],
        "expired_leases": expired, "lease_expires_at": min(expiries, default=None),
        "verification": ("accepted" if verified else "incomplete") if contract else "legacy_unbound",
        "model_review": "disabled" if goal["verifier_review_mode"] == "off" else (review or "not_reviewed"),
        "review_result": reviewed, "release": "not_authorized",
        "elapsed_sec": max(0, int((goal["updated_at"] if goal["phase"] in ("verified", "aborted")
                                    else now) - goal["created_at"])),
    }


def _snapshot(store, goal_id):
    goal = store.get_goal(goal_id)
    budget = store.get_budget_snapshot(goal_id).to_dict()
    tasks = store.list_tasks(goal_id)
    checkpoints = store.list_checkpoints(goal_id)
    approvals = store.list_approvals(goal_id, status="pending")
    falsified = store.list_evidence(goal_id, kind="falsified_route", limit=10)
    records = store.list_attempts(goal_id)
    now = time.time()
    summary = _summary(goal, {t["task_id"]: t for t in tasks}, records, checkpoints, approvals, now)
    attempts = [_safe_attempt_projection(a, now) for a in records[:20]]
    events = [{"kind": ev["kind"], "at": ev["created_at"], "host": ev["payload"].get("host"),
               **({"change": ev["payload"]} if ev["kind"] == "goal.worker_changed" else {})}
              for ev in store.list_events(goal_id) if ev["kind"].startswith(("host.", "goal.", "approval."))]
    if goal["contract"]:
        goal["contract"].pop("sources", None)
    goal.pop("holdout_hashes", None)
    goal.pop("holdout_dir", None)
    goal.pop("start_key", None)

    task_counts: dict[str, int] = {}
    for t in tasks:
        task_counts[t["status"]] = task_counts.get(t["status"], 0) + 1

    return {
        "summary": summary, "history": events, "goal": goal,
        "plan_digest": store.plan_digest(goal_id) if goal["contract"] else None,
        "required_tasks": policy.required(store.conn, goal_id) if goal["contract"] else None,
        "budget": budget,
        "task_counts": task_counts,
        "tasks": tasks,
        "checkpoints": checkpoints,
        "pending_approvals": approvals,
        "recent_falsified_routes": falsified,
        "recent_attempts": attempts,
    }


def _lease_notice(summary: dict[str, Any]) -> str:
    expiry = summary["lease_expires_at"]
    if expiry is None:
        return ""
    state = f"{summary['expired_leases']} expired" if summary["expired_leases"] else "current"
    return f"Lease · {state} · earliest expiry {time.strftime('%Y-%m-%d %H:%M:%S UTC', time.gmtime(expiry))}"


def render_digest_markdown(store: KapiStore, goal_id: str) -> str:
    d = build_digest_data(store, goal_id)
    g = d["goal"]
    b = d["budget"]
    s = d["summary"]
    cum_note = (
        f" (cumulative: {s['cumulative_passed']}/{s['required']})"
        if s["required"] is not None
        else ""
    )
    lines = [
        f"# Kapi {__version__} Executive Digest — {g['title']}",
        "",
        f"- **Goal ID**: `{g['goal_id']}` (rev `{g['revision']}`) | **Phase**: `{g['phase']}`",
        f"- **Scope** {s['scope']} · current {s['current_sha']} · delivery {s['delivery_sha']}",
        f"- **Acceptance** {s['verification']} · {s['passed']}/{s['required']}{cum_note} · gaps {', '.join(s['missing']) or '—'}",
        f"- **Baseline** {s['baseline']} · target {s['target']} · model review {s['model_review']}",
        f"- **Spend** ${b['total_committed_usd']:.6f} committed + ${b['total_reserved_usd']:.6f} reserved",
        f"- **Next** {s['next_action']} · wake {s['wake_at']} · {s['reason'] or ''}",
        f"- **Worker** {g['generator_profile']} · created by {g['created_by'] or 'legacy'}",
        f"- **Best Verified Metric**: `{g['best_metric']}` (direction=`{g['metric_direction']}`, target=`{g['target_metric']}`)",
        f"- **Rounds**: `{g['rounds_completed']}/{g['max_rounds']}` | **No-Progress Streak**: `{g['no_progress_streak']}/{g['max_no_progress_rounds']}`",
        f"- **Budget (Total)**: `${b['total_used_usd']:.4f} / ${b['total_budget_usd']:.2f}` | **Today ({b['utc_day']})**: `${b['today_used_usd']:.4f} / ${b['daily_budget_usd']:.2f}`",
        "",
        "## Task Summary",
    ]
    if notice := _lease_notice(s):
        lines.insert(4, "- " + notice)
    for st, cnt in sorted(d["task_counts"].items()):
        lines.append(f"- `{st}`: {cnt}")

    if d["pending_approvals"]:
        lines.append("")
        lines.append("## Action Required (Pending Human Sign-Off)")
        for a in d["pending_approvals"]:
            lines.append(f"- **`{a['approval_id']}`** [{a['kind']}]: {a['title']}")

    if d["checkpoints"]:
        lines.append("")
        lines.append("## Verified Checkpoints (Hill-Climbing Trajectory)")
        for cp in d["checkpoints"][-10:]:
            lines.append(
                f"- `{cp['checkpoint_id']}` commit=`{cp['commit_sha'][:10]}` metric=`{cp['metric_value']}`"
            )

    if d["recent_falsified_routes"]:
        lines.append("")
        lines.append("## Recent Falsified Routes")
        for ev in d["recent_falsified_routes"][:5]:
            lines.append(f"- `{ev.get('commit_sha') or '-'}` — {ev['summary']}")

    rejected_reviews = [
        a for a in d.get("recent_attempts") or []
        if isinstance(a.get("review"), dict)
        and (
            a["review"].get("blocking_findings")
            or a["review"].get("escalation_findings")
            or (a["review"].get("status") == "reject" and a["review"].get("reason"))
        )
    ]
    if rejected_reviews:
        lines.append("")
        lines.append("## Latest Review Findings")
        for att_r in rejected_reviews[:2]:
            rev = att_r["review"]
            lines.append(
                f"- Attempt `{att_r['attempt_id']}` ({rev.get('verifier_profile') or 'verifier'}, "
                f"status=`{rev.get('status')}`, reason=`{rev.get('rejection_reason') or '-'}`): "
                f"{rev.get('reason') or ''}"
            )
            for f in (rev.get("blocking_findings") or [])[:8]:
                loc = f"{f.get('file') or '?'}:{f.get('line') or '?'}"
                fix_txt = f" | fix: {f['fix']}" if f.get("fix") else ""
                lines.append(
                    f"  - [{f.get('severity', 'high')}/{f.get('defect_type', 'bug')}] `{loc}`: "
                    f"{f.get('issue', '')}{fix_txt}"
                )
            for f in (rev.get("escalation_findings") or [])[:4]:
                loc = f"{f.get('file') or '?'}:{f.get('line') or '?'}"
                lines.append(
                    f"  - [escalation/{f.get('severity', 'critical')}] `{loc}`: {f.get('issue', '')}"
                )

    return "\n".join(lines) + "\n"


def _render_svg_chart(checkpoints: list[dict[str, Any]]) -> str:
    pts = [
        (i, float(cp["metric_value"]))
        for i, cp in enumerate(checkpoints)
        if cp.get("metric_value") is not None
    ]
    if not pts:
        return "<p class='meta'>No verified metric checkpoints yet.</p>"
    w, h, pad = 560, 160, 24
    ys = [p[1] for p in pts]
    ymin, ymax = min(ys), max(ys)
    span = (ymax - ymin) if ymax > ymin else 1.0
    coords = []
    for idx, val in pts:
        x = pad + (idx / max(1, len(pts) - 1)) * (w - 2 * pad)
        y = h - pad - ((val - ymin) / span) * (h - 2 * pad)
        coords.append((round(x, 1), round(y, 1), val))
    poly = " ".join(f"{x},{y}" for x, y, _ in coords)
    dots = "".join(
        f"<circle cx='{x}' cy='{y}' r='4' fill='#0071e3'><title>{val}</title></circle>"
        for x, y, val in coords
    )
    return (
        f"<svg viewBox='0 0 {w} {h}' style='width:100%;max-width:{w}px;height:auto'>"
        f"<polyline fill='none' stroke='#0071e3' stroke-width='2.5' points='{poly}'/>"
        f"{dots}</svg>"
    )


def render_dashboard_html(store: KapiStore, goal_id: str | None = None) -> str:
    with store._ro() as conn:
        if not conn.in_transaction:
            conn.execute("BEGIN")
        snap = _Snapshot(conn)
        goals = snap.list_goals()
        selected = None
        if goal_id:
            selected = _snapshot(snap, goal_id)
        elif goals:
            selected = _snapshot(snap, goals[0]["goal_id"])

    if selected is None:
        body = "<div class='card'><p>No Kapi goals yet. Run <code>kapi goal create ...</code> to start.</p></div>"
    else:
        g = selected["goal"]
        b = selected["budget"]
        s = selected["summary"]
        trace = html.escape(json.dumps({"elapsed_sec": s["elapsed_sec"], "history": selected["history"],
            "attempts": selected["recent_attempts"], "evidence": s["proof"]}, ensure_ascii=False, indent=2))
        chart = _render_svg_chart(selected["checkpoints"])
        notice = _lease_notice(s)
        lease_html = f"<p class='warn-text'>{html.escape(notice)}</p>" if notice else ""
        tasks_rows = "".join(
            f"<tr><td><code>{html.escape(str(t['task_id']))}</code></td>"
            f"<td>{html.escape(str(t['subject']))}</td>"
            f"<td><span class='badge'>{html.escape(str(t['status']))}</span></td>"
            f"<td>{int(t['retry_count'])}/{int(t['max_retries'])}</td></tr>"
            for t in selected["tasks"]
        )
        approvals_html = "".join(
            f"<div class='card warn'><b>{html.escape(str(a['title']))}</b> "
            f"(<code>{html.escape(str(a['approval_id']))}</code>)</div>"
            for a in selected["pending_approvals"]
        ) or "<p class='meta'>No pending human approvals.</p>"
        verif_str = (
            f"{s['verification']} · {s['passed']}/{s['required']} · Missing {', '.join(s['missing']) or '—'}"
            if s["required"] is not None
            else f"{s['verification']} · Unbound contract"
        )
        baseline_str = "—" if s["baseline"] is None else str(s["baseline"])
        next_parts = [f"Next {s['next_action']}"]
        if s["wake_at"] is not None:
            next_parts.append(f"wake {s['wake_at']}")
        if s["reason"]:
            next_parts.append(str(s["reason"]))
        next_line = " · ".join(next_parts)
        body = f"""
        <div class='grid'>
          <div class='card'>
            <h3>{html.escape(str(g['title']))} <span class='badge'>{html.escape(str(g['phase']))}</span></h3>
            <p class='meta'>Goal <code>{html.escape(str(g['goal_id']))}</code> · rev {int(g['revision'])} ·
            Worker <code>{html.escape(str(g['generator_profile']))}</code></p>
            <p>Current <code>{html.escape(str(s['current_sha'] or '—'))}</code><br>
            Delivery <code>{html.escape(str(s['delivery_sha'] or '—'))}</code></p>
            <p>{html.escape(verif_str)}</p>
            <p>Baseline {html.escape(baseline_str)} · target {html.escape(str(s['target']))} · model review {html.escape(str(s['model_review']))}</p>
          </div>
          <div class='card'>
            <h3>Budget Ledger</h3>
            <p>Committed ${b['total_committed_usd']:.6f} · Reserved ${b['total_reserved_usd']:.6f}</p>
            {lease_html}
            <p>{html.escape(next_line)}</p>
            <p class='big'>${b['total_used_usd']:.4f} <span class='meta'>/ ${b['total_budget_usd']:.2f} total</span></p>
            <p class='meta'>Today ({html.escape(str(b['utc_day']))}): ${b['today_used_usd']:.4f} / ${b['daily_budget_usd']:.2f}</p>
          </div>
        </div>
        <details class="card"><summary>Evidence, worker and host history</summary><pre>{trace}</pre></details>
        <div class='card'><h3>Hill-Climbing Trajectory (Best: {html.escape(str(g['best_metric']))})</h3>{chart}</div>
        <div class='card'><h3>Pending Human Sign-Off</h3>{approvals_html}</div>
        <div class='card'><h3>Task Ready-Queue &amp; DAG</h3>
          <div class='table-scroll'><table><thead><tr><th>ID</th><th>Subject</th><th>Status</th><th>Retries</th></tr></thead>
          <tbody>{tasks_rows}</tbody></table></div>
        </div>
        """

    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Kapi {__version__} Mission Control</title>
<style>
:root{{
  color-scheme:light dark;
  --bg:#f5f5f7;--surface:#ffffff;--text:#1d1d1f;--muted:#6e6e73;
  --accent:#0071e3;--badge-bg:#e8f0fe;--border:#e5e5ea;--warn:#ff9f0a;
  --shadow:0 1px 4px rgba(0,0,0,.06);
}}
@media (prefers-color-scheme: dark){{
  :root{{
    --bg:#000000;--surface:#1c1c1e;--text:#f5f5f7;--muted:#98989d;
    --accent:#0a84ff;--badge-bg:rgba(10,132,255,.18);--border:#2c2c2e;--warn:#ffd60a;
    --shadow:0 2px 8px rgba(0,0,0,.45);
  }}
}}
*{{box-sizing:border-box}}
body{{font-family:-apple-system,BlinkMacSystemFont,"SF Pro Text",sans-serif;background:var(--bg);color:var(--text);margin:0;padding:24px;line-height:1.45}}
pre,code{{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;white-space:pre-wrap;overflow-wrap:anywhere}}
.wrap{{max-width:980px;margin:0 auto}}
.grid{{display:grid;grid-template-columns:2fr 1fr;gap:16px}}
.metrics-row{{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:12px;margin:10px 0}}
.stat{{font-size:18px;font-weight:600;margin-top:2px}}
.card{{background:var(--surface);border:1px solid var(--border);border-radius:14px;padding:18px 20px;margin-bottom:16px;box-shadow:var(--shadow)}}
.warn{{border-left:4px solid var(--warn)}}
.warn-text{{color:var(--warn);font-weight:500}}
.badge{{background:var(--badge-bg);color:var(--accent);padding:2px 9px;border-radius:999px;font-size:12px;font-weight:500}}
.meta{{color:var(--muted);font-size:13px}}
.big{{font-size:24px;font-weight:600;margin:6px 0}}
.table-scroll{{overflow-x:auto}}
table{{width:100%;border-collapse:collapse;font-size:13px}}
th,td{{text-align:left;padding:8px;border-bottom:1px solid var(--border)}}
@media (max-width: 820px){{
  body{{padding:14px}}
  .grid{{grid-template-columns:1fr}}
  .metrics-row{{grid-template-columns:repeat(2,minmax(0,1fr))}}
}}
</style></head><body><div class="wrap">
<h1>Kapi {__version__} · Mission Control</h1>{body}
</div></body></html>"""


def make_dashboard_server(
    store: KapiStore, host: str = "127.0.0.1", port: int = 8765
) -> ThreadingHTTPServer:
    """Create a loopback-only HTTP Mission Control server (caller calls ``serve_forever``)."""
    if host not in ("127.0.0.1", "localhost", "::1"):
        raise ValueError(f"Mission Control dashboard only binds loopback hosts, got {host!r}")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send(self, code: int, body: bytes, content_type: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            if parsed.path == "/api/goals":
                public = [{k: g[k] for k in ("goal_id", "phase", "title", "revision")} for g in store.list_goals()]
                data = json.dumps({"goals": public}, ensure_ascii=False).encode("utf-8")
                self._send(200, data, "application/json; charset=utf-8")
                return
            if parsed.path.startswith("/api/goals/"):
                gid = parsed.path.split("/")[3]
                try:
                    data = json.dumps(build_digest_data(store, gid), ensure_ascii=False).encode("utf-8")
                    self._send(200, data, "application/json; charset=utf-8")
                except NotFoundError:
                    self._send(404, b'{"error":"not_found"}', "application/json")
                return
            try:
                gid = parse_qs(parsed.query).get("goal_id", [None])[0]
                page = render_dashboard_html(store, gid).encode("utf-8")
            except NotFoundError:
                self._send(404, b'{"error":"not_found"}', "application/json")
                return
            self._send(200, page, "text/html; charset=utf-8")

    return ThreadingHTTPServer((host, port), Handler)
