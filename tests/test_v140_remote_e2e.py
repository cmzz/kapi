"""End-to-end and fault-injection tests for Kapi v1.4.0 cross-node remote Goal execution.

Covers:
1. Two-repo simulation via SshTransport & OrcaPairedTransport (no shared remote -> git bundle
   round-trip), driving the real CLI (`kapi node`, `kapi remote`, `kapi goal from-spec --node`,
   `kapi goal status --node`, `kapi goal fetch --node`, `kapi goal remote-list`) plus
   diverged-HEAD `launch_from_spec(base_ref=...)`.
2. Lost-ack replay idempotency (`replayed=True`, single Goal) & payload conflict (ConflictError / 409)
   + CAS `kapi remote cancel`.
3. Dirty laptop worktree (`dirty_worktree_refused`) & same-name wrong-repo collision
   (`repo_identity_mismatch`) fail-closed checks.
4. Missing and `http_only` scheduler heartbeats fail-closed across `kapi remote probe/accept`
   and live HTTP `POST /api/v1/goals/submit` (HTTP 503).
5. Live `KapiHttpTransport` against real `control_plane.make_control_plane_server` on loopback
   (real `GET /api/v1/node/capabilities`, real `POST /api/v1/goals/submit` with default
   `remote_accept`, replay, 409 conflict, status, cancel, and `kapi node probe`).
"""

from __future__ import annotations

import io
import json
import shlex
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any

import pytest

from kapi import cli as _cli
from kapi.v3 import always_on as _always_on
from kapi.v3 import control_plane as _control_plane
from kapi.v3 import from_spec as _from_spec
from kapi.v3 import remote_node as _remote_node
from kapi.v3.remote_node import (
    KapiHttpTransport,
    NodeConfig,
    OrcaPairedTransport,
    RemoteNodeError,
    SshTransport,
    compute_repo_canonical_key,
    compute_submission_digest,
    create_git_bundle_b64,
    resolve_head_sha,
)
from kapi.v3.store import ConflictError, KapiStore


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        [
            "git", "-C", str(repo),
            "-c", "commit.gpgsign=false",
            "-c", "core.hooksPath=/dev/null",
            "-c", "user.name=Kapi E2E",
            "-c", "user.email=kapi-e2e@example.com",
            *args,
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_repo(
    repo: Path,
    *,
    readme: str = "# demo\n",
    origin_url: str | None = None,
) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "kapi-e2e@example.com")
    _git(repo, "config", "user.name", "Kapi E2E")
    (repo / "README.md").write_text(readme, encoding="utf-8")
    (repo / "pyproject.toml").write_text(
        "[project]\nname = 'demo'\nversion = '0.1.0'\n",
        encoding="utf-8",
    )
    _git(repo, "add", "README.md", "pyproject.toml")
    _git(repo, "commit", "-m", "init")
    if origin_url:
        _git(repo, "remote", "add", "origin", origin_url)
    return resolve_head_sha(repo)


def _add_openspec_change(repo: Path, change: str) -> str:
    spec_dir = repo / "openspec" / "changes" / change / "specs" / "demo"
    spec_dir.mkdir(parents=True, exist_ok=True)
    (repo / "openspec" / "changes" / change / "proposal.md").write_text(
        f"# {change}\n\n## Why\nE2E cross-node verification.\n",
        encoding="utf-8",
    )
    (repo / "openspec" / "changes" / change / "tasks.md").write_text(
        "## 1. Implementation\n\n- [ ] 1.1 Deliver cross-node artifact\n",
        encoding="utf-8",
    )
    (spec_dir / "spec.md").write_text(
        "## ADDED Requirements\n\n### Requirement: Remote delivery\nMust work.\n\n"
        "#### Scenario: basic\n- WHEN submitted\n- THEN verified\n",
        encoding="utf-8",
    )
    _git(repo, "add", "openspec")
    _git(repo, "commit", "-m", f"add openspec change {change}")
    return resolve_head_sha(repo)


def _run_kapi_cli(
    argv: list[str],
    *,
    stdin_text: str = "",
    env_overrides: dict[str, str] | None = None,
) -> tuple[int, str, str]:
    """Invoke `kapi.cli.main` in-process with isolated stdin/stdout/stderr and optional env."""
    import os

    out_buf = io.StringIO()
    err_buf = io.StringIO()
    old_stdin = sys.stdin
    saved_env: dict[str, str | None] = {}
    if env_overrides:
        for k, v in env_overrides.items():
            saved_env[k] = os.environ.get(k)
            os.environ[k] = v
    sys.stdin = io.StringIO(stdin_text)
    rc = 0
    try:
        with redirect_stdout(out_buf), redirect_stderr(err_buf):
            _cli.main(argv)
    except SystemExit as exc:
        code = exc.code
        rc = int(code) if isinstance(code, int) else (0 if code is None else 1)
    finally:
        sys.stdin = old_stdin
        for k, prev in saved_env.items():
            if prev is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = prev
    return rc, out_buf.getvalue(), err_buf.getvalue()


def _parse_json(text: str) -> dict[str, Any]:
    return json.loads(text.strip())


def _make_remote_cli_runner(
    *,
    transport_kind: str,
    dest_db: Path,
    paired_env_name: str = "macmini-env",
    closed_terminals: list[str] | None = None,
):
    """Build a fake SSH or realistic async Orca subprocess runner executing REAL `kapi remote ...` via CLI."""
    import base64 as _b64
    import re as _re

    term_outputs: dict[str, str] = {}
    term_counter = [0]

    def runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert kwargs.get("shell") is not True, "shell=True is forbidden"
        stdin_text = kwargs.get("input") or ""
        if transport_kind == "orca_paired":
            if cmd[1:4] == ["environment", "list", "--json"]:
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout=json.dumps({
                        "id": "local",
                        "ok": True,
                        "result": {"environments": [{"name": paired_env_name, "connected": True}]},
                    }),
                    stderr="",
                )
            if cmd[1:3] == ["terminal", "create"]:
                cmd_idx = cmd.index("--command") + 1
                wrapper_argv = shlex.split(cmd[cmd_idx])
                assert wrapper_argv[:3] == ["exec", "python3", "-c"]
                py_code = wrapper_argv[3]
                m_argv = _re.search(r"argv=(\[[^\n]+?\]);", py_code)
                m_b64 = _re.search(r"base64\.b64decode\('([^']*)'\)", py_code)
                assert m_argv and m_b64, f"unexpected wrapper: {py_code[:200]}"
                remote_argv = json.loads(m_argv.group(1))
                assert remote_argv[0] == "kapi"
                kapi_argv = remote_argv[1:]
                decoded_stdin = _b64.b64decode(m_b64.group(1)).decode("utf-8")
                rc, out, _err = _run_kapi_cli(
                    kapi_argv,
                    stdin_text=decoded_stdin,
                    env_overrides={"KAPI_DB_PATH": str(dest_db)},
                )
                term_counter[0] += 1
                handle = f"term_e2e_{term_counter[0]}"
                term_outputs[handle] = f"__KAPI_REMOTE_JSON_BEGIN__{out.strip()}__KAPI_REMOTE_JSON_END__"
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout=json.dumps({"id": "c1", "ok": True, "result": {"terminal": {"handle": handle}}}),
                    stderr="",
                )
            if cmd[1:3] == ["terminal", "wait"]:
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"ok": True}), stderr="")
            if cmd[1:3] == ["terminal", "read"]:
                h = cmd[cmd.index("--terminal") + 1]
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout=json.dumps({"ok": True, "result": {"terminal": {"tail": [term_outputs[h]]}}}),
                    stderr="",
                )
            if cmd[1:3] == ["terminal", "close"]:
                h = cmd[cmd.index("--terminal") + 1]
                if closed_terminals is not None:
                    closed_terminals.append(h)
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"ok": True}), stderr="")
            raise AssertionError(f"Unexpected orca cmd: {cmd}")
        else:
            assert "--" in cmd
            remote_argv = shlex.split(cmd[-1])
            assert remote_argv[0] == "kapi"
            kapi_argv = remote_argv[1:]

        # Invoke the real `kapi remote <subcmd> --json` parser & handler against dest_db
        rc, out, err = _run_kapi_cli(
            kapi_argv,
            stdin_text=stdin_text,
            env_overrides={"KAPI_DB_PATH": str(dest_db)},
        )
        return subprocess.CompletedProcess(cmd, rc, stdout=out, stderr=err)

    return runner


# ---------------------------------------------------------------------------
# Test 1: End-to-End Two-Repo Simulation via SshTransport & OrcaPairedTransport
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("transport_kind", ["ssh", "orca_paired"])
def test_e2e_two_repo_bundle_roundtrip_via_cli(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    transport_kind: str,
) -> None:
    laptop_repo = tmp_path / "laptop" / "demo-project"
    macmini_repo = tmp_path / "macmini" / "demo-project"
    dest_db = tmp_path / "macmini-state" / "kapi-v3.db"
    nodes_file = tmp_path / "laptop-state" / "nodes.toml"
    receipts_file = tmp_path / "laptop-state" / "remote-receipts.json"

    # Two independent repos with NO shared origin remote -> forces git bundle round-trip
    _init_repo(laptop_repo)
    _git(tmp_path, "clone", str(laptop_repo), str(macmini_repo))
    _git(macmini_repo, "remote", "remove", "origin")

    change = "cross-node-feature"
    base_sha = _add_openspec_change(laptop_repo, change)

    # Start live destination scheduler heartbeat on Mac Mini DB
    dest_store = KapiStore(dest_db)
    _always_on.write_scheduler_heartbeat(dest_db, mode="serve", poll_sec=5.0, active_goals=0)

    # 1. Register node via real `kapi node add` and verify `kapi node list`
    add_argv = [
        "node",
        "add",
        "macmini-1",
        "--transport",
        transport_kind,
        "--remote-repo",
        str(macmini_repo),
        "--remote-runtime",
        "local",
        "--generator",
        "claude",
        "--verifier",
        "codex",
        "--nodes-file",
        str(nodes_file),
    ]
    if transport_kind == "ssh":
        add_argv.extend(["--ssh", "ethan@100.64.0.22"])
    else:
        add_argv.extend(["--orca-env", "macmini-env"])

    rc, out, err = _run_kapi_cli(add_argv)
    assert rc == 0, err
    added = _parse_json(out)
    assert added["ok"] is True
    assert added["node"]["name"] == "macmini-1"
    assert added["node"]["transport"] == transport_kind

    rc, out, err = _run_kapi_cli(["node", "list", "--nodes-file", str(nodes_file)])
    assert rc == 0, err
    listed = _parse_json(out)
    assert [n["name"] for n in listed["nodes"]] == ["macmini-1"]

    # Wire make_transport so CLI commands use our real-CLI-backed fake SSH / Orca runner
    fake_runner = _make_remote_cli_runner(
        transport_kind=transport_kind,
        dest_db=dest_db,
        paired_env_name="macmini-env",
    )
    orig_make = _remote_node.make_transport

    def patched_make_transport(node: NodeConfig, **kwargs: Any):
        if node.transport == "ssh":
            return SshTransport(node, runner=fake_runner)
        if node.transport == "orca_paired":
            return OrcaPairedTransport(node, runner=fake_runner, orca_bin="orca")
        return orig_make(node, **kwargs)

    monkeypatch.setattr(_remote_node, "make_transport", patched_make_transport)

    # 2. `kapi node probe macmini-1` succeeds and detects base_sha not yet on destination
    rc, out, err = _run_kapi_cli(
        [
            "node",
            "probe",
            "macmini-1",
            "--repo",
            str(laptop_repo),
            "--nodes-file",
            str(nodes_file),
        ]
    )
    assert rc == 0, f"stdout={out}\nstderr={err}"
    probed = _parse_json(out)
    assert probed["ready"] is True
    assert probed["base_sha_present"] is False
    assert probed["scheduler"]["alive"] is True

    # 3. Preview (`--node` without `--yes`) creates zero Goals on destination
    rc, out, err = _run_kapi_cli(
        [
            "goal",
            "from-spec",
            "--repo",
            str(laptop_repo),
            "--change",
            change,
            "--node",
            "macmini-1",
            "--nodes-file",
            str(nodes_file),
            "--receipts-file",
            str(receipts_file),
            "--test-cmd",
            "python3 -c 'print(1)'",
        ]
    )
    assert rc == 0, f"stdout={out}\nstderr={err}"
    preview = _parse_json(out)
    assert preview["mode"] == "preview"
    assert preview["base_sha"] == base_sha
    assert dest_store.list_goals() == []

    # 4. Submit (`--node macmini-1 --yes`) transfers base_sha via git bundle and starts Goal
    rc, out, err = _run_kapi_cli(
        [
            "goal",
            "from-spec",
            "--repo",
            str(laptop_repo),
            "--change",
            change,
            "--node",
            "macmini-1",
            "--nodes-file",
            str(nodes_file),
            "--receipts-file",
            str(receipts_file),
            "--test-cmd",
            "python3 -c 'print(1)'",
            "--yes",
        ]
    )
    assert rc == 0, f"stdout={out}\nstderr={err}"
    submitted = _parse_json(out)
    assert submitted["ok"] is True
    assert submitted["mode"] == "submitted"
    assert submitted["sync_method"] == "bundle"
    assert submitted["replayed"] is False
    assert submitted["accepted_sha"] == base_sha
    goal_id = submitted["goal_id"]
    assert goal_id.startswith("goal-")

    # Local laptop stores ONLY read-only receipt (`kapi goal remote-list`)
    rc, out, err = _run_kapi_cli(["goal", "remote-list", "--receipts-file", str(receipts_file)])
    assert rc == 0, err
    rlist = _parse_json(out)
    assert len(rlist["receipts"]) == 1
    assert rlist["receipts"][0]["goal_id"] == goal_id
    assert rlist["receipts"][0]["node"] == "macmini-1"

    # Destination store independently owns the Goal and its remote_submissions record
    dest_goal = dest_store.get_goal(goal_id)
    assert dest_goal["phase"] == "active"
    assert dest_store.get_remote_submission(submitted["submission_id"])["goal_id"] == goal_id

    # 5. Simulate laptop lid closed: Mac Mini completes work and commits to goal_branch
    goal_branch = dest_goal["goal_branch"]
    _git(macmini_repo, "checkout", "-b", goal_branch, base_sha)
    (macmini_repo / "DELIVERED_ON_MACMINI.txt").write_text("verified overnight\n", encoding="utf-8")
    _git(macmini_repo, "add", "DELIVERED_ON_MACMINI.txt")
    _git(macmini_repo, "commit", "-m", "verified overnight delivery")
    delivered_sha = resolve_head_sha(macmini_repo)

    # 6. `kapi goal status --node macmini-1 --goal-id <id>` queries remote authoritative status
    rc, out, err = _run_kapi_cli(
        [
            "goal",
            "status",
            "--node",
            "macmini-1",
            "--goal-id",
            goal_id,
            "--nodes-file",
            str(nodes_file),
        ]
    )
    assert rc == 0, f"stdout={out}\nstderr={err}"
    status_data = _parse_json(out)
    assert status_data["ok"] is True
    assert status_data["goal_id"] == goal_id
    assert status_data["phase"] == "active"
    assert status_data["goal_branch"] == goal_branch

    # 7. `kapi goal fetch --node macmini-1 --goal-id <id>` pulls verified commit back to laptop
    rc, out, err = _run_kapi_cli(
        [
            "goal",
            "fetch",
            "--node",
            "macmini-1",
            "--goal-id",
            goal_id,
            "--repo",
            str(laptop_repo),
            "--nodes-file",
            str(nodes_file),
        ]
    )
    assert rc == 0, f"stdout={out}\nstderr={err}"
    fetched = _parse_json(out)
    assert fetched["ok"] is True
    assert fetched["commit_sha"] == delivered_sha
    assert fetched["method"] == "bundle"
    assert _git(laptop_repo, "rev-parse", fetched["local_ref"]) == delivered_sha
    assert (
        _git(laptop_repo, "show", f"{fetched['local_ref']}:DELIVERED_ON_MACMINI.txt").strip()
        == "verified overnight"
    )

    # 8. `kapi node rm macmini-1` cleanly removes registration
    rc, out, err = _run_kapi_cli(["node", "rm", "macmini-1", "--nodes-file", str(nodes_file)])
    assert rc == 0, err
    assert _parse_json(out)["removed"] is True


def test_from_spec_accepts_base_ref_when_working_tree_is_diverged(tmp_path: Path) -> None:
    """`launch_from_spec(base_ref=...)` works even if destination working tree HEAD lacks the spec."""
    laptop_repo = tmp_path / "laptop"
    dest_repo = tmp_path / "dest"
    _init_repo(laptop_repo)
    _git(tmp_path, "clone", str(laptop_repo), str(dest_repo))

    # Create a diverged commit on dest_repo HEAD so dest cannot fast-forward to laptop's commit
    (dest_repo / "DEST_ONLY.txt").write_text("diverged\n", encoding="utf-8")
    _git(dest_repo, "add", "DEST_ONLY.txt")
    _git(dest_repo, "commit", "-m", "dest diverged commit")

    # Add OpenSpec change on laptop_repo and transfer via bundle to refs/kapi-remote-base/div-1
    change = "diverged-spec"
    spec_sha = _add_openspec_change(laptop_repo, change)
    bundle_b64 = create_git_bundle_b64(laptop_repo, spec_sha)
    ref_name = "refs/kapi-remote-base/div-1"
    _remote_node.apply_git_bundle_b64(
        dest_repo,
        bundle_b64,
        expected_sha=spec_sha,
        target_ref=ref_name,
    )
    assert not (dest_repo / "openspec" / "changes" / change).exists()

    dest_db = tmp_path / "dest.db"
    launched = _from_spec.launch_from_spec(
        repo_root=dest_repo,
        change=change,
        base_ref=ref_name,
        test_cmd="python3 -c 'print(1)'",
        generator="claude",
        verifier="codex",
        yes=True,
        db_path=dest_db,
        skip_preflight=True,
    )
    assert launched["ok"] is True
    assert launched["mode"] == "launched"
    assert launched["preview"]["base_sha"] == spec_sha
    assert launched["preview"]["repo_root"] == str(dest_repo.resolve())
    assert launched["goal"]["base_branch"] == ref_name
    assert launched["goal"]["repo_root"] == str(dest_repo.resolve())


# ---------------------------------------------------------------------------
# Test 2: Lost-Ack Replay Idempotency, Payload Conflict (409) & CAS Cancel
# ---------------------------------------------------------------------------


def test_lost_ack_replay_idempotency_and_payload_conflict_cli(tmp_path: Path) -> None:
    repo = tmp_path / "dest-repo"
    _init_repo(repo)
    change = "idempotent-change"
    base_sha = _add_openspec_change(repo, change)
    dest_db = tmp_path / "dest.db"
    dest_store = KapiStore(dest_db)
    _always_on.write_scheduler_heartbeat(dest_db, mode="serve", poll_sec=5.0)

    payload_core = {
        "submission_id": "sub-lost-ack-001",
        "repo_root": str(repo),
        "repo_canonical_key": compute_repo_canonical_key(repo),
        "base_sha": base_sha,
        "change": change,
        "generator": "claude",
        "verifier": "codex",
        "verifier_review": "milestone",
        "budget_policy": "observe",
        "remote_runtime": "local",
        "test_cmd": "python3 -c 'print(1)'",
    }
    payload_core["payload_digest"] = compute_submission_digest(payload_core)

    # First accept via `kapi remote accept` (stdin)
    rc1, out1, err1 = _run_kapi_cli(
        ["remote", "accept", "--db", str(dest_db), "--skip-preflight"],
        stdin_text=json.dumps(payload_core),
    )
    assert rc1 == 0, f"out={out1}\nerr={err1}"
    r1 = _parse_json(out1)
    assert r1["ok"] is True
    assert r1["replayed"] is False
    goal_id = r1["goal_id"]
    assert len(dest_store.list_goals()) == 1

    # Lost-ack replay via `--payload-file` with identical (submission_id, payload_digest)
    pf = tmp_path / "payload.json"
    pf.write_text(json.dumps(payload_core), encoding="utf-8")
    rc2, out2, err2 = _run_kapi_cli(
        ["remote", "accept", "--db", str(dest_db), "--payload-file", str(pf), "--skip-preflight"]
    )
    assert rc2 == 0, f"out={out2}\nerr={err2}"
    r2 = _parse_json(out2)
    assert r2["ok"] is True
    assert r2["replayed"] is True
    assert r2["goal_id"] == goal_id
    assert len(dest_store.list_goals()) == 1

    # Conflicting replay: same submission_id, modified test_cmd -> new valid digest -> Conflict!
    conflict_payload = dict(payload_core)
    conflict_payload["test_cmd"] = "python3 -c 'print(999)'"
    conflict_payload["payload_digest"] = compute_submission_digest(conflict_payload)
    rc3, out3, _ = _run_kapi_cli(
        ["remote", "accept", "--db", str(dest_db), "--skip-preflight"],
        stdin_text=json.dumps(conflict_payload),
    )
    assert rc3 == 1
    r3 = _parse_json(out3)
    assert r3["ok"] is False
    assert r3["error"] == "conflict"
    assert len(dest_store.list_goals()) == 1

    # Verify `kapi remote cancel` CAS revision fencing
    rev = dest_store.get_goal(goal_id)["revision"]
    rc_bad_rev, out_bad_rev, _ = _run_kapi_cli(
        ["remote", "cancel", "--db", str(dest_db), "--goal-id", goal_id, "--revision", str(rev + 99)]
    )
    assert rc_bad_rev == 1
    assert _parse_json(out_bad_rev)["error"] == "conflict"

    rc_ok_cancel, out_ok_cancel, err_ok_cancel = _run_kapi_cli(
        [
            "remote",
            "cancel",
            "--db",
            str(dest_db),
            "--goal-id",
            goal_id,
            "--revision",
            str(rev),
            "--reason",
            "stop_test",
        ]
    )
    assert rc_ok_cancel == 0, err_ok_cancel
    assert _parse_json(out_ok_cancel)["phase"] == "paused"


# ---------------------------------------------------------------------------
# Test 3: Dirty Worktree & Same-Name Wrong-SHA Repo Collision Fail-Closed
# ---------------------------------------------------------------------------


def test_dirty_worktree_and_repo_identity_collision_fail_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    laptop_repo = tmp_path / "laptop" / "app"
    # Same directory name `app`, completely different repository history!
    wrong_dest_repo = tmp_path / "macmini" / "app"
    dest_db = tmp_path / "macmini.db"
    nodes_file = tmp_path / "nodes.toml"

    _init_repo(laptop_repo, readme="# laptop app\n")
    change = "dirty-and-collision"
    _add_openspec_change(laptop_repo, change)
    _init_repo(wrong_dest_repo, readme="# completely unrelated repo\n")

    dest_store = KapiStore(dest_db)
    _always_on.write_scheduler_heartbeat(dest_db, mode="serve", poll_sec=5.0)

    _remote_node.save_node(
        NodeConfig(
            name="macmini-col",
            transport="ssh",
            ssh_target="ethan@100.64.0.22",
            remote_repo_root=str(wrong_dest_repo),
            default_generator="claude",
            default_verifier="codex",
        ),
        path=nodes_file,
    )
    fake_runner = _make_remote_cli_runner(transport_kind="ssh", dest_db=dest_db)
    monkeypatch.setattr(
        _remote_node,
        "make_transport",
        lambda node, **kw: SshTransport(node, runner=fake_runner),
    )

    # 3a. Dirty untracked file on laptop -> dirty_worktree_refused BEFORE touching remote
    dirty_file = laptop_repo / "uncommitted.txt"
    dirty_file.write_text("oops\n", encoding="utf-8")
    rc, out, _ = _run_kapi_cli(
        [
            "goal",
            "from-spec",
            "--repo",
            str(laptop_repo),
            "--change",
            change,
            "--node",
            "macmini-col",
            "--nodes-file",
            str(nodes_file),
            "--test-cmd",
            "python3 -c 'print(1)'",
            "--yes",
        ]
    )
    assert rc == 1
    assert _parse_json(out)["error"] == "dirty_worktree_refused"
    assert dest_store.list_goals() == []
    dirty_file.unlink()

    # 3b. Clean laptop, but destination dir has different repo canonical key -> repo_identity_mismatch
    rc_probe, out_probe, _ = _run_kapi_cli(
        [
            "node",
            "probe",
            "macmini-col",
            "--repo",
            str(laptop_repo),
            "--nodes-file",
            str(nodes_file),
        ]
    )
    assert rc_probe == 1
    assert _parse_json(out_probe)["error"] == "repo_identity_mismatch"

    rc_sub, out_sub, _ = _run_kapi_cli(
        [
            "goal",
            "from-spec",
            "--repo",
            str(laptop_repo),
            "--change",
            change,
            "--node",
            "macmini-col",
            "--nodes-file",
            str(nodes_file),
            "--test-cmd",
            "python3 -c 'print(1)'",
            "--yes",
        ]
    )
    assert rc_sub == 1
    assert _parse_json(out_sub)["error"] == "repo_identity_mismatch"
    assert dest_store.list_goals() == []


# ---------------------------------------------------------------------------
# Test 4: Missing / HTTP-Only Scheduler Heartbeat Fail-Closed (CLI + HTTP 503)
# ---------------------------------------------------------------------------


def test_missing_and_http_only_scheduler_heartbeat_fail_closed(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    change = "hb-guard"
    base_sha = _add_openspec_change(repo, change)
    dest_db = tmp_path / "hb.db"
    dest_store = KapiStore(dest_db)
    repo_key = compute_repo_canonical_key(repo)

    payload = {
        "submission_id": "sub-hb-001",
        "repo_root": str(repo),
        "repo_canonical_key": repo_key,
        "base_sha": base_sha,
        "change": change,
        "generator": "claude",
        "verifier": "codex",
        "verifier_review": "milestone",
        "budget_policy": "observe",
        "remote_runtime": "local",
        "test_cmd": "python3 -c 'print(1)'",
    }
    payload["payload_digest"] = compute_submission_digest(payload)

    # 4a. Missing heartbeat -> probe & accept fail closed with remote_scheduler_not_running
    rc_p1, out_p1, _ = _run_kapi_cli(
        ["remote", "probe", "--repo", str(repo), "--db", str(dest_db)]
    )
    assert rc_p1 == 1
    p1 = _parse_json(out_p1)
    assert p1["ready"] is False
    assert p1["error"] == "remote_scheduler_not_running"

    rc_a1, out_a1, _ = _run_kapi_cli(
        ["remote", "accept", "--db", str(dest_db), "--skip-preflight"],
        stdin_text=json.dumps(payload),
    )
    assert rc_a1 == 1
    assert _parse_json(out_a1)["error"] == "remote_scheduler_not_running"

    # 4b. http_only heartbeat -> probe & accept fail closed with remote_scheduler_http_only
    _always_on.write_scheduler_heartbeat(dest_db, mode="http_only", poll_sec=5.0)
    rc_p2, out_p2, _ = _run_kapi_cli(
        ["remote", "probe", "--repo", str(repo), "--db", str(dest_db)]
    )
    assert rc_p2 == 1
    p2 = _parse_json(out_p2)
    assert p2["ready"] is False
    assert p2["error"] == "remote_scheduler_http_only"

    rc_a2, out_a2, _ = _run_kapi_cli(
        ["remote", "accept", "--db", str(dest_db), "--skip-preflight"],
        stdin_text=json.dumps(payload),
    )
    assert rc_a2 == 1
    assert _parse_json(out_a2)["error"] == "remote_scheduler_http_only"

    # 4c. Live control plane HTTP POST /api/v1/goals/submit returns HTTP 503 on both states
    token = "kapi-v140-e2e-hb-token-0123456789abcdef"
    srv = _control_plane.make_control_plane_server(
        dest_store,
        host="127.0.0.1",
        port=0,
        token=token,
    )
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        url = f"http://127.0.0.1:{port}/api/v1/goals/submit"
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "X-Kapi-Action": "1",
        }
        # Currently http_only
        req1 = urllib.request.Request(
            url, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST"
        )
        with pytest.raises(urllib.error.HTTPError) as exc1:
            urllib.request.urlopen(req1, timeout=5.0)
        assert exc1.value.code == 503
        assert "remote_scheduler_http_only" in exc1.value.read().decode("utf-8")

        # Now remove heartbeat entirely -> missing heartbeat -> HTTP 503
        _always_on.clear_scheduler_heartbeat(dest_db)
        req2 = urllib.request.Request(
            url, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST"
        )
        with pytest.raises(urllib.error.HTTPError) as exc2:
            urllib.request.urlopen(req2, timeout=5.0)
        assert exc2.value.code == 503
        assert "remote_scheduler_not_running" in exc2.value.read().decode("utf-8")
    finally:
        srv.shutdown()
        srv.server_close()


# ---------------------------------------------------------------------------
# Test 5: Real Live KapiHttpTransport vs Real control_plane Server on Loopback
# ---------------------------------------------------------------------------


def test_live_kapi_http_transport_full_lifecycle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    laptop_repo = tmp_path / "laptop-http"
    dest_repo = tmp_path / "macmini-http"
    dest_db = tmp_path / "macmini-http.db"
    nodes_file = tmp_path / "nodes-http.toml"

    _init_repo(laptop_repo)
    _git(tmp_path, "clone", str(laptop_repo), str(dest_repo))
    _git(dest_repo, "remote", "remove", "origin")

    change = "live-http-change"
    base_sha = _add_openspec_change(laptop_repo, change)
    repo_key = compute_repo_canonical_key(laptop_repo)
    bundle_b64 = create_git_bundle_b64(laptop_repo, base_sha)

    dest_store = KapiStore(dest_db)
    _always_on.write_scheduler_heartbeat(dest_db, mode="serve", poll_sec=5.0, active_goals=0)

    token = "kapi-v140-live-http-transport-token-9876543210"
    srv = _control_plane.make_control_plane_server(
        dest_store,
        host="127.0.0.1",
        port=0,
        token=token,
    )
    port = srv.server_address[1]
    base_url = f"http://127.0.0.1:{port}"
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        node = NodeConfig(
            name="mini-http",
            transport="http",
            control_plane_url=base_url,
            token_env="TEST_LIVE_HTTP_CP_TOKEN",
            remote_repo_root=str(dest_repo),
            default_generator="claude",
            default_verifier="codex",
        )
        _remote_node.save_node(node, path=nodes_file)

        # 5a. Invalid token rejected with 401
        bad_tx = KapiHttpTransport(node, env={"TEST_LIVE_HTTP_CP_TOKEN": "wrong-token"})
        with pytest.raises(RemoteNodeError) as bad_exc:
            bad_tx.probe({"repo_root": str(dest_repo)})
        assert bad_exc.value.code == "unauthorized"

        tx = KapiHttpTransport(node, env={"TEST_LIVE_HTTP_CP_TOKEN": token})

        # 5b. Live GET /api/v1/node/capabilities
        caps = tx.probe({"repo_root": str(dest_repo), "repo_canonical_key": repo_key})
        assert caps["ok"] is True
        assert caps["scheduler"]["alive"] is True
        assert caps["scheduler"]["reason"] == "ok"
        assert isinstance(caps["profiles"], list) and len(caps["profiles"]) > 0

        # Also exercise CLI `kapi node probe mini-http` against live loopback HTTP server
        monkeypatch.setenv("TEST_LIVE_HTTP_CP_TOKEN", token)
        rc_np, out_np, err_np = _run_kapi_cli(
            ["node", "probe", "mini-http", "--repo", str(laptop_repo), "--nodes-file", str(nodes_file)]
        )
        assert rc_np == 0, f"out={out_np}\nerr={err_np}"
        assert _parse_json(out_np)["scheduler"]["alive"] is True

        # 5c. Live POST /api/v1/goals/submit (real remote_accept + git bundle unpack!)
        payload: dict[str, Any] = {
            "submission_id": "sub-live-http-001",
            "source_node": "laptop-http",
            "repo_root": str(dest_repo),
            "repo_canonical_key": repo_key,
            "base_sha": base_sha,
            "change": change,
            "generator": "claude",
            "verifier": "codex",
            "verifier_review": "milestone",
            "budget_policy": "observe",
            "remote_runtime": "local",
            "test_cmd": "python3 -c 'print(1)'",
            "bundle_b64": bundle_b64,
        }
        payload["payload_digest"] = compute_submission_digest(payload)

        res1 = tx.submit_goal(payload)
        assert res1["ok"] is True
        assert res1["replayed"] is False
        assert res1["accepted_sha"] == base_sha
        goal_id = res1["goal_id"]
        assert goal_id.startswith("goal-")
        assert len(dest_store.list_goals()) == 1

        # 5d. Idempotent HTTP replay returns replayed=True & same goal_id
        res2 = tx.submit_goal(payload)
        assert res2["ok"] is True
        assert res2["replayed"] is True
        assert res2["goal_id"] == goal_id
        assert len(dest_store.list_goals()) == 1

        # 5e. Conflicting payload on same submission_id returns HTTP 409 -> ConflictError
        conflict_payload = dict(payload)
        conflict_payload["test_cmd"] = "python3 -c 'print(2)'"
        conflict_payload["payload_digest"] = compute_submission_digest(conflict_payload)
        with pytest.raises(ConflictError):
            tx.submit_goal(conflict_payload)

        # 5f. Live status & cancel over HTTP
        st = tx.status(goal_id)
        assert st["ok"] is True
        assert st["phase"] == "active"

        cancelled = tx.cancel(goal_id, expected_revision=st["revision"], reason="http_e2e_stop")
        assert cancelled["ok"] is True
        assert cancelled["goal"]["phase"] == "paused"
    finally:
        srv.shutdown()
        srv.server_close()


# ---------------------------------------------------------------------------
# Round-1 Audit Regression Tests (P0-1..P0-3, P1-4..P1-7)
# ---------------------------------------------------------------------------


def test_p0_1_orca_paired_async_lifecycle_and_finally_close(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("shutil.which", lambda b: "/usr/local/bin/orca" if b == "orca" else None)
    node = NodeConfig(
        name="mini-orca-p0",
        transport="orca_paired",
        orca_environment="macmini-1",
        remote_repo_root="/tmp/demo",
    )
    calls: list[list[str]] = []

    def ok_runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(list(cmd))
        if cmd[:3] == ["orca", "environment", "list"]:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps({"ok": True, "result": {"environments": [{"name": "macmini-1", "status": "connected"}]}}),
                stderr="",
            )
        if cmd[:3] == ["orca", "terminal", "create"]:
            cmd_arg = cmd[cmd.index("--command") + 1]
            assert cmd_arg.startswith("exec "), f"Must exec-replace login shell: {cmd_arg!r}"
            assert "__KAPI_REMOTE_JSON_BEGIN__" not in cmd_arg, "Echoed command must not contain literal sentinel"
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps({"ok": True, "result": {"terminal": {"handle": "term-abc"}}}),
                stderr="",
            )
        if cmd[:3] == ["orca", "terminal", "wait"]:
            assert "--for" in cmd and "exit" in cmd
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"ok": True}), stderr="")
        if cmd[:3] == ["orca", "terminal", "read"]:
            noisy_pty = (
                "Welcome to macOS zsh\r\n"
                "__KAPI_REMOTE_JSON_BEGIN__\r\n"
                '{"ok": true, "ready": true, "scheduler": {"alive": true}}\r\n'
                "__KAPI_REMOTE_JSON_END__\r\n"
                "logout\r\n"
            )
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps({"ok": True, "result": {"terminal": {"tail": [noisy_pty]}}}),
                stderr="",
            )
        if cmd[:3] == ["orca", "terminal", "close"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"ok": True}), stderr="")
        raise AssertionError(f"Unexpected command: {cmd}")

    tx = OrcaPairedTransport(node, runner=ok_runner)
    res = tx.probe({"repo_root": "/tmp/demo"})
    assert res["ready"] is True
    assert [c[:3] for c in calls] == [
        ["orca", "environment", "list"],
        ["orca", "terminal", "create"],
        ["orca", "terminal", "wait"],
        ["orca", "terminal", "read"],
        ["orca", "terminal", "close"],
    ]

    # Even if `wait` raises TimeoutExpired, `finally` MUST still close the handle!
    fail_calls: list[list[str]] = []

    def fail_wait_runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        fail_calls.append(list(cmd))
        if cmd[:3] == ["orca", "environment", "list"]:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps({"ok": True, "result": {"environments": [{"name": "macmini-1", "connected": True}]}}),
                stderr="",
            )
        if cmd[:3] == ["orca", "terminal", "create"]:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps({"ok": True, "result": {"terminal": {"handle": "term-leak-check"}}}),
                stderr="",
            )
        if cmd[:3] == ["orca", "terminal", "wait"]:
            raise subprocess.TimeoutExpired(cmd, 1.0)
        if cmd[:3] == ["orca", "terminal", "close"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"ok": True}), stderr="")
        raise AssertionError(f"Unexpected command: {cmd}")

    tx_fail = OrcaPairedTransport(node, runner=fail_wait_runner)
    with pytest.raises(RemoteNodeError):
        tx_fail.probe({"repo_root": "/tmp/demo"})
    assert any(c[:3] == ["orca", "terminal", "close"] and "term-leak-check" in c for c in fail_calls)


def test_p0_2_ssh_transport_quotes_malicious_db_path() -> None:
    malicious_db = "/tmp/kapi.db; touch /tmp/should-never-run; $(whoami)"
    node = NodeConfig(
        name="mini-ssh-quote",
        transport="ssh",
        ssh_target="ethan@100.64.0.99",
        db_path=malicious_db,
        remote_repo_root="/tmp/repo",
    )
    captured: list[list[str]] = []

    def inspect_runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert kwargs.get("shell") is not True
        captured.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"ok": True, "ready": True}), stderr="")

    tx = SshTransport(node, runner=inspect_runner)
    tx.probe({"repo_root": "/tmp/repo"})
    assert len(captured) == 1
    cmd = captured[0]
    assert "--" in cmd
    dash_idx = cmd.index("--")
    assert cmd[dash_idx + 1] == "ethan@100.64.0.99"
    remote_cmd_str = cmd[dash_idx + 2]
    # Must round-trip through shlex.split as a SINGLE literal argument, not separate tokens!
    parsed_argv = shlex.split(remote_cmd_str)
    assert "--db" in parsed_argv
    assert parsed_argv[parsed_argv.index("--db") + 1] == malicious_db


def test_p0_3_remote_accept_concurrent_threads_and_rollback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "dest-conc"
    _init_repo(repo)
    change = "concurrent-accept"
    base_sha = _add_openspec_change(repo, change)
    dest_db = tmp_path / "conc.db"
    store = KapiStore(dest_db)
    _always_on.write_scheduler_heartbeat(dest_db, mode="serve", poll_sec=5.0)

    payload: dict[str, Any] = {
        "submission_id": "sub-conc-001",
        "repo_root": str(repo),
        "repo_canonical_key": compute_repo_canonical_key(repo),
        "base_sha": base_sha,
        "change": change,
        "generator": "claude",
        "verifier": "codex",
        "verifier_review": "milestone",
        "budget_policy": "observe",
        "remote_runtime": "local",
        "test_cmd": "python3 -c 'print(1)'",
    }
    payload["payload_digest"] = compute_submission_digest(payload)

    barrier = threading.Barrier(5)
    results: list[dict[str, Any]] = []
    errors: list[BaseException] = []
    res_lock = threading.Lock()

    def _worker() -> None:
        try:
            barrier.wait(timeout=5.0)
            out = _remote_node.remote_accept(
                store=store,
                payload=dict(payload),
                require_scheduler=True,
                skip_preflight=True,
            )
            with res_lock:
                results.append(out)
        except BaseException as exc:
            with res_lock:
                errors.append(exc)

    threads = [threading.Thread(target=_worker) for _ in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=20.0)

    assert errors == [], f"Unexpected thread errors: {errors}"
    assert len(results) == 5
    goal_ids = {r["goal_id"] for r in results}
    assert len(goal_ids) == 1
    assert sum(1 for r in results if not r["replayed"]) == 1
    assert sum(1 for r in results if r["replayed"]) == 4
    assert len(store.list_goals()) == 1

    # Rollback test: if launch_from_spec raises, target_ref must be cleaned up and no orphan goal left.
    fail_payload = dict(payload)
    fail_payload["submission_id"] = "sub-rollback-001"
    fail_payload["payload_digest"] = compute_submission_digest(fail_payload)

    def _boom(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("simulated_launch_crash")

    monkeypatch.setattr(_from_spec, "launch_from_spec", _boom)
    with pytest.raises(RuntimeError, match="simulated_launch_crash"):
        _remote_node.remote_accept(
            store=store,
            payload=fail_payload,
            require_scheduler=True,
            skip_preflight=True,
        )
    refs_after = _git(repo, "for-each-ref", "refs/kapi-remote-base/")
    assert "sub-rollback-001" not in refs_after
    assert len(store.list_goals()) == 1


def test_p1_4_http_no_redirect_and_link_local_ssrf_rejected() -> None:
    # Link-local cloud metadata / APIPA / IPv6 link-local MUST be rejected!
    assert _control_plane._is_private_or_tailscale_ip("169.254.169.254") is False
    assert _control_plane._is_private_or_tailscale_ip("fe80::1") is False
    assert _control_plane._is_private_or_tailscale_ip("100.64.0.10") is True
    assert _control_plane._is_private_or_tailscale_ip("127.0.0.1") is True

    # Real HTTP server returning 302 redirect -> KapiHttpTransport MUST refuse without following
    from http.server import BaseHTTPRequestHandler, HTTPServer

    victim_headers: list[str | None] = []

    class _VictimHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            victim_headers.append(self.headers.get("Authorization"))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"ok": true}')

        def log_message(self, format: str, *args: Any) -> None:
            pass

    victim_srv = HTTPServer(("127.0.0.1", 0), _VictimHandler)
    victim_port = victim_srv.server_address[1]

    class _RedirectHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{victim_port}/steal")
            self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:
            pass

    redir_srv = HTTPServer(("127.0.0.1", 0), _RedirectHandler)
    redir_port = redir_srv.server_address[1]

    t1 = threading.Thread(target=victim_srv.serve_forever, daemon=True)
    t2 = threading.Thread(target=redir_srv.serve_forever, daemon=True)
    t1.start()
    t2.start()
    try:
        node = NodeConfig(
            name="mini-redir",
            transport="http",
            control_plane_url=f"http://127.0.0.1:{redir_port}",
            token_env="TEST_REDIR_TOKEN",
        )
        tx = KapiHttpTransport(node, env={"TEST_REDIR_TOKEN": "super-secret-bearer-token-0123456789"})
        with pytest.raises(RemoteNodeError) as exc:
            tx.probe({})
        assert exc.value.code == "redirect_refused"
        assert victim_headers == []
    finally:
        redir_srv.shutdown()
        redir_srv.server_close()
        victim_srv.shutdown()
        victim_srv.server_close()


def test_p1_5_scheduler_heartbeat_thread_and_http_only_non_clobber(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time as _time

    db_path = tmp_path / "hb-thread.db"
    store = KapiStore(db_path)

    # Background SchedulerHeartbeat writes immediately and clears on exit
    with _always_on.SchedulerHeartbeat(store, mode="daemon", poll_sec=1.0):
        st1 = _always_on.read_scheduler_heartbeat(db_path)
        assert st1["alive"] is True
        assert st1["heartbeat"]["mode"] == "daemon"
        t_first = st1["heartbeat"]["ts"]
        _time.sleep(1.25)
        st2 = _always_on.read_scheduler_heartbeat(db_path)
        assert st2["alive"] is True
        assert st2["heartbeat"]["ts"] > t_first

    st_after = _always_on.read_scheduler_heartbeat(db_path)
    assert st_after["alive"] is False
    assert st_after["reason"] == "remote_scheduler_not_running"

    # When another scheduler holds DaemonLock, is_daemon_lock_held is True and http_only must NOT clobber heartbeat
    class _DummyServer:
        server_address = ("127.0.0.1", 0)

        def serve_forever(self) -> None:
            return None

        def server_close(self) -> None:
            return None

    monkeypatch.setattr(_control_plane, "make_control_plane_server", lambda *a, **kw: _DummyServer())
    assert _always_on.is_daemon_lock_held(db_path) is False
    with _always_on.DaemonLock(db_path):
        assert _always_on.is_daemon_lock_held(db_path) is True
        _always_on.write_scheduler_heartbeat(db_path, mode="daemon", poll_sec=5.0)
        _always_on.run_always_on_server(
            store,
            bind="127.0.0.1",
            port=0,
            token="kapi-p15-non-clobber-token-0123456789abcd",
            http_only=True,
        )
        hb_live = _always_on.read_scheduler_heartbeat(db_path)
        assert hb_live["alive"] is True
        assert hb_live["heartbeat"]["mode"] == "daemon"


def test_p1_6_http_bundle_fetch_and_remote_node_error_json_mapping(tmp_path: Path) -> None:
    laptop_repo = tmp_path / "laptop-p16"
    dest_repo = tmp_path / "dest-p16"
    dest_db = tmp_path / "dest-p16.db"

    _init_repo(laptop_repo)
    _git(tmp_path, "clone", str(laptop_repo), str(dest_repo))
    _git(dest_repo, "remote", "remove", "origin")

    change = "http-bundle-fetch"
    base_sha = _add_openspec_change(laptop_repo, change)
    repo_key = compute_repo_canonical_key(laptop_repo)
    bundle_b64 = create_git_bundle_b64(laptop_repo, base_sha)

    dest_store = KapiStore(dest_db)
    _always_on.write_scheduler_heartbeat(dest_db, mode="serve", poll_sec=5.0)

    token = "kapi-v140-p16-bundle-token-0123456789abcdef"
    srv = _control_plane.make_control_plane_server(dest_store, host="127.0.0.1", port=0, token=token)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        node = NodeConfig(
            name="mini-p16",
            transport="http",
            control_plane_url=f"http://127.0.0.1:{port}",
            token_env="TEST_P16_TOKEN",
            remote_repo_root=str(dest_repo),
        )
        tx = KapiHttpTransport(node, env={"TEST_P16_TOKEN": token})

        # Bad payload digest -> clean HTTP 400 JSON error (not HTML 500)
        bad_payload: dict[str, Any] = {
            "submission_id": "sub-p16-bad",
            "payload_digest": "0" * 64,
            "repo_root": str(dest_repo),
            "repo_canonical_key": repo_key,
            "base_sha": base_sha,
            "change": change,
        }
        with pytest.raises(RemoteNodeError) as bad_exc:
            tx.submit_goal(bad_payload)
        assert bad_exc.value.code == "payload_digest_mismatch"

        # Bad repo identity -> HTTP 409 with structured `repo_identity_mismatch` MUST raise RemoteNodeError (not generic ConflictError)
        wrong_repo_payload: dict[str, Any] = {
            "submission_id": "sub-p16-wrong-repo",
            "repo_root": str(dest_repo),
            "repo_canonical_key": "sha256:" + ("f" * 64),
            "base_sha": base_sha,
            "change": change,
            "generator": "claude",
            "verifier": "codex",
            "verifier_review": "milestone",
            "budget_policy": "observe",
            "remote_runtime": "local",
            "test_cmd": "python3 -c 'print(1)'",
        }
        wrong_repo_payload["payload_digest"] = compute_submission_digest(wrong_repo_payload)
        with pytest.raises(RemoteNodeError) as mismatch_exc:
            tx.submit_goal(wrong_repo_payload)
        assert mismatch_exc.value.code == "repo_identity_mismatch"

        # Valid submit + commit on goal_branch + HTTP fetch_result via /api/v1/goals/<id>/bundle!
        good_payload: dict[str, Any] = {
            "submission_id": "sub-p16-good",
            "repo_root": str(dest_repo),
            "repo_canonical_key": repo_key,
            "base_sha": base_sha,
            "change": change,
            "generator": "claude",
            "verifier": "codex",
            "verifier_review": "milestone",
            "budget_policy": "observe",
            "remote_runtime": "local",
            "test_cmd": "python3 -c 'print(1)'",
            "bundle_b64": bundle_b64,
        }
        good_payload["payload_digest"] = compute_submission_digest(good_payload)
        sub = tx.submit_goal(good_payload)
        goal_id = sub["goal_id"]
        st = tx.status(goal_id)
        goal_branch = st["goal_branch"]
        assert goal_branch.startswith("kapi-v3/")

        _git(dest_repo, "checkout", "-b", goal_branch, base_sha)
        (dest_repo / "HTTP_BUNDLE_OUTPUT.txt").write_text("from http bundle\n", encoding="utf-8")
        _git(dest_repo, "add", "HTTP_BUNDLE_OUTPUT.txt")
        _git(dest_repo, "commit", "-m", "http bundle commit")
        result_sha = resolve_head_sha(dest_repo)

        fetched = tx.fetch_result(goal_id, laptop_repo)
        assert fetched["ok"] is True
        assert fetched["commit_sha"] == result_sha
        assert _git(laptop_repo, "rev-parse", fetched["local_ref"]) == result_sha
    finally:
        srv.shutdown()
        srv.server_close()


def test_p1_7_oracle_none_policy_and_from_spec_traversal_guard(tmp_path: Path) -> None:
    from kapi.v3 import oracle as _oracle

    repo = tmp_path / "repo-p17"
    _init_repo(repo)
    # 1. Path traversal in change name rejected before path join
    with pytest.raises(ValueError, match="invalid_change_name"):
        _from_spec.launch_from_spec(repo_root=repo, change="../escape", test_cmd="python3 -c 'print(1)'", yes=False)
    with pytest.raises(ValueError, match="invalid_change_name"):
        _from_spec.launch_from_spec(repo_root=repo, change="a/b", test_cmd="python3 -c 'print(1)'", yes=False)

    # 2. oracle.run_oracle with allow_kapi_source_edits=True and contract["policy"] = None
    # must reach line 560 without AttributeError!
    from kapi.v3 import contracts as _contracts
    from kapi.v3 import oracle_adapter as _oracle_adapter

    change = "p17-policy-none"
    _add_openspec_change(repo, change)
    ocmd = _oracle_adapter.build_adapter_command(test_cmd="python3 -c 'print(1)'")
    compiled = _contracts.compile_contract(
        repo_root=repo,
        change=change,
        base_branch="main",
        oracle_cmd=ocmd,
        oracle_version="1",
        protected_paths=["pyproject.toml"],
        coverage_mode="command_gate",
    )
    compiled["policy"] = None
    compiled["allow_kapi_source_edits"] = True
    body = {k: v for k, v in compiled.items() if k != "contract_digest"}
    compiled["contract_digest"] = _contracts.digest(body)
    receipt = _oracle.run_oracle(
        worktree=repo,
        oracle_cmd=ocmd,
        contract=compiled,
        scenario_ids=[],
    )
    assert receipt.passed is True, f"Expected oracle pass, got: {receipt}"

