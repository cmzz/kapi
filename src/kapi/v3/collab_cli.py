"""Explicit outer-loop authorization. The CLI registry contains no paid host."""

from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
from contextlib import closing
from dataclasses import asdict
from pathlib import Path

from .. import _io, _legacy
from . import cli_events, collab_local, router
from .collaboration import ARMS, CONTROLS, Mandate, Profile, execute
from .contracts import digest
from .store import default_db_path


def _read(file: Path, limit: int) -> bytes:
    with file.open("rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError("input too large")
    return data


def _profile(worker: str) -> Profile:
    if worker == collab_local.PROFILE.worker:
        return collab_local.PROFILE
    profile = router.resolve_profile(worker)
    # --help and the caller's capabilities are not admission evidence. Do
    # not even execute the configured binary on an inspection or preview.
    return Profile(
        profile.name,
        router.profile_fingerprint(profile),
        profile.model,
        (),
        (),
        None,
        "unverified",
    )


def _inspect(args) -> dict:
    profile = _profile(args.worker)
    result = {
        "profile": asdict(profile),
        "missing": sorted(set(CONTROLS) - set(profile.controls)),
        "automatic_swarm": False,
        "fallback": "unchanged_worker",
    }
    if args.events:
        protocol = router._protocol(router.resolve_profile(args.worker))
        if protocol not in ("codex", "agy"):
            raise ValueError("offline event inspection supports Codex and AGY")
        reply = cli_events.decode(protocol, _read(args.events, 4_194_304).decode())
        result.update(
            observed="subagents" if reply.children else "unknown",
            children=len(reply.children),
            board_seen=reply.board_seen,
            complete_metering=False,
            stopped=None,
            terminal_usage_records=sum(isinstance(r.get("usage"), dict) for r in reply.billing),
            failed=bool(reply.failure),
            incomplete=reply.incomplete,
        )
    return result


def _current(conn, request_id):
    row = conn.execute("SELECT * FROM collaboration_trials WHERE request_id=?", (request_id,)).fetchone()
    if row is None:
        raise ValueError("unknown request")
    if row["report"]:
        report = json.loads(row["report"])
    else:
        report = {
            "state": "cancel_requested" if row["cancel"] else "running_or_unconfirmed",
            "acceptance_granted": False,
        }
    return {
        "request_id": request_id,
        "digest": row["digest"],
        "plan": json.loads(row["plan"]),
        "report": report,
    }


def _default_collab_db() -> Path:
    db = default_db_path(Path.cwd()).with_name("collaboration.db")
    try:
        rel = db.relative_to(_legacy.home_dir())
    except ValueError:
        return db  # already next to a legacy goal database
    return _legacy.prefer_existing(db, _legacy.legacy_home_dir() / rel)


def _run(args) -> dict:
    if args.operation == "capabilities":
        return _inspect(args)
    db = args.db or _default_collab_db()
    if args.operation in ("cancel", "show"):
        if not db.is_file():
            raise ValueError("unknown request")
        with closing(sqlite3.connect(db)) as conn:
            conn.row_factory = sqlite3.Row
            if args.operation == "cancel":
                with conn:
                    conn.execute(
                        "UPDATE collaboration_trials SET cancel=1 WHERE request_id=? AND report IS NULL",
                        (args.request_id,),
                    )
            return _current(conn, args.request_id)
    data = _read(args.input, 8192) if args.input else collab_local.DEFAULT
    profile = _profile(args.worker)
    if profile == collab_local.PROFILE:
        collab_local.parse(data)
    plan = Mandate(
        args.request_id,
        args.level,
        args.task,
        args.scope,
        ARMS if args.operation == "compare" else (args.mode,),
        args.rounds,
        args.timeout_sec,
        args.budget_usd,
        hashlib.sha256(data).hexdigest(),
        profile,
        collab_local.JUDGE,
        digest(str(db.resolve())),
    )
    preview = plan.preview()
    key = digest(preview)
    if args.preview:
        return {"preview": preview, "digest": key}
    if key != args.expect_digest:
        raise ValueError("authorization_changed")
    if profile != collab_local.PROFILE or not preview["eligible"]:
        raise ValueError("unverified_worker_controls")
    db.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(db)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("""CREATE TABLE IF NOT EXISTS collaboration_trials(
            request_id TEXT PRIMARY KEY, digest TEXT NOT NULL, plan TEXT NOT NULL,
            cancel INTEGER NOT NULL DEFAULT 0, report TEXT)""")
        with conn:
            claim = conn.execute(
                """INSERT INTO collaboration_trials(request_id, digest, plan)
                   VALUES (?,?,?) ON CONFLICT(request_id) DO NOTHING""",
                (args.request_id, key, json.dumps(preview)),
            )
            if not claim.rowcount:
                current = _current(conn, args.request_id)
                if current["digest"] != key:
                    raise ValueError("request_id_conflict")
                return {**current, "replayed": True}

        def cancelled():
            return bool(
                conn.execute(
                    "SELECT cancel FROM collaboration_trials WHERE request_id=?", (args.request_id,)
                ).fetchone()[0]
            )

        findings = {}

        def score(sample, candidate):
            passed = collab_local.judge(sample, candidate)
            if passed:
                findings[hashlib.sha256(candidate).hexdigest()] = json.loads(candidate)["boundary"]
            return passed

        report = asyncio.run(execute(plan, key, data, collab_local.LocalHost, score, cancelled))
        # Fence a revoke between the final host check and publishing a result.
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            if cancelled():
                if report["state"] != "needs_review":
                    report["state"] = "stopped"
                report.update(comparable=False, quality_passes=0)
                for arm in report["arms"]:
                    arm.update(error="cancelled", quality_passed=None, candidate_sha256=None)
            for arm in report["arms"]:
                if arm["quality_passed"]:
                    arm["boundary"] = findings[arm["candidate_sha256"]]
            conn.execute(
                "UPDATE collaboration_trials SET report=? WHERE request_id=? AND report IS NULL",
                (json.dumps(report), args.request_id),
            )
        return _current(conn, args.request_id)


def _handle(args):
    try:
        result = _run(args)
    except (ValueError, OSError, sqlite3.Error, router.RouterError, RecursionError) as exc:
        _io.emit_error("collaboration_failed", str(exc))
    else:
        _io.emit({"ok": True, **result})


def register(sub) -> None:
    parser = sub.add_parser("collaboration", help="Authorized read-only multi-agent collaboration probes (solo/relay/swarm)")
    parser.add_argument("--db", type=Path, help="Isolated experiment ledger SQLite path")
    commands = parser.add_subparsers(dest="operation", required=True)
    for cmd in ("capabilities", "run", "compare", "show", "cancel"):
        item = commands.add_parser(cmd)
        item.set_defaults(handler=_handle, _cmd_path=f"collaboration {cmd}")
        if cmd != "capabilities":
            item.add_argument("--request-id", required=True)
        if cmd in ("show", "cancel"):
            continue
        item.add_argument("--worker", required=True)
        if cmd == "capabilities":
            item.add_argument("--events", type=Path, help="Audit Codex or AGY event stream offline")
            continue
        if cmd == "run":
            item.add_argument("--mode", required=True, choices=(*ARMS, "subagents"))
        item.add_argument("--level", choices=("inner", "outer"), required=True)
        item.add_argument("--task", required=True)
        item.add_argument("--scope", required=True)
        item.add_argument("--input", type=Path, help="Chunked sample JSON (defaults to built-in CRLF boundary case)")
        item.add_argument("--rounds", type=int, default=2)
        item.add_argument("--timeout-sec", type=float, default=5)
        item.add_argument("--budget-usd", type=float, default=0)
        auth = item.add_mutually_exclusive_group(required=True)
        auth.add_argument("--preview", action="store_true")
        auth.add_argument("--expect-digest")
