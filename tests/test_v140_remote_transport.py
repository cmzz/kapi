"""Unit tests for Kapi v1.4.0 cross-node remote registry, Git anchoring, and transports."""

from __future__ import annotations

import json
import os
import shlex
import stat
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

from kapi.v3 import always_on, remote_node
from kapi.v3.remote_node import (
    KapiHttpTransport,
    NodeConfig,
    OrcaPairedTransport,
    RemoteNodeError,
    SshTransport,
    apply_git_bundle_b64,
    assert_clean_worktree,
    compute_repo_canonical_key,
    compute_submission_digest,
    create_git_bundle_b64,
    fetch_goal_from_node,
    get_node,
    get_remote_receipt,
    list_remote_receipts,
    load_nodes,
    make_transport,
    normalize_git_remote_url,
    record_remote_receipt,
    remote_accept,
    remote_cancel,
    remote_export_bundle,
    remote_probe,
    remote_status,
    remove_node,
    resolve_head_sha,
    resolve_node_spec,
    save_node,
    submit_goal_to_node,
)
from kapi.v3.store import ConflictError, KapiStore


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        [
            "git", "-C", str(repo),
            "-c", "commit.gpgsign=false",
            "-c", "core.hooksPath=/dev/null",
            "-c", "user.name=Kapi Test",
            "-c", "user.email=kapi-test@example.com",
            *args,
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_git_repo(
    repo: Path,
    *,
    origin_url: str | None = None,
    with_spec_change: str | None = None,
    readme_text: str = "# test repo\n",
) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "kapi-test@example.com")
    _git(repo, "config", "user.name", "Kapi Test")
    (repo / "README.md").write_text(readme_text, encoding="utf-8")
    (repo / "pyproject.toml").write_text("[project]\nname = 'demo'\nversion = '0.1.0'\n", encoding="utf-8")
    if with_spec_change:
        spec_dir = repo / "openspec" / "changes" / with_spec_change / "specs" / "demo"
        spec_dir.mkdir(parents=True, exist_ok=True)
        (repo / "openspec" / "changes" / with_spec_change / "proposal.md").write_text(
            "# Demo Change\n\n## Why\nTest remote accept.\n", encoding="utf-8"
        )
        (repo / "openspec" / "changes" / with_spec_change / "tasks.md").write_text(
            "## 1. Impl\n\n- [ ] 1.1 Update README\n", encoding="utf-8"
        )
        (spec_dir / "spec.md").write_text(
            "## ADDED Requirements\n\n### Requirement: Demo\nMust work.\n\n"
            "#### Scenario: basic\n- WHEN invoked\n- THEN succeeds\n",
            encoding="utf-8",
        )
    _git(repo, "add", "README.md", "pyproject.toml")
    if with_spec_change:
        _git(repo, "add", "openspec")
    _git(repo, "commit", "-m", "initial commit")
    if origin_url:
        _git(repo, "remote", "add", "origin", origin_url)
    return resolve_head_sha(repo)


def _write_heartbeat(db_path: Path, *, mode: str = "serve", age_sec: float = 0.0) -> Path:
    from kapi.v3 import always_on

    eff_mode = "serve" if mode == "scheduler" else mode
    return always_on.write_scheduler_heartbeat(
        db_path,
        mode=eff_mode,
        poll_sec=5.0,
        active_goals=1,
        now_ts=time.time() - age_sec,
    )


# ---------------------------------------------------------------------------
# 1. Secret-Free Node Registry (`nodes.toml`) & Receipt Tracker
# ---------------------------------------------------------------------------


def test_nodes_registry_save_load_remove_and_permissions(tmp_path: Path):
    nodes_file = tmp_path / "nodes.toml"
    cfg = NodeConfig(
        name="mac-mini",
        transport="ssh",
        ssh_target="ethan@100.64.0.10",
        remote_repo_root="/Users/ethan/Workspace/kapi",
        remote_runtime="local",
        control_plane_url="http://100.64.0.10:8765",
        token_env="MAC_MINI_KAPI_TOKEN",
        default_generator="claude",
        default_verifier="codex",
    )
    save_node(cfg, path=nodes_file)
    assert nodes_file.is_file()
    mode = stat.S_IMODE(nodes_file.stat().st_mode)
    assert mode == 0o600

    loaded = load_nodes(nodes_file)
    assert list(loaded.keys()) == ["mac-mini"]
    assert loaded["mac-mini"] == cfg
    assert get_node("mac-mini", path=nodes_file) == cfg

    # Ad-hoc and registered resolution
    assert resolve_node_spec("mac-mini", nodes_path=nodes_file).ssh_target == "ethan@100.64.0.10"
    overridden = resolve_node_spec("mac-mini", nodes_path=nodes_file, remote_runtime="orca")
    assert overridden.remote_runtime == "orca"

    adhoc_orca = resolve_node_spec("orca:mac-mini-paired", remote_repo_root="/srv/repo")
    assert adhoc_orca.transport == "orca_paired"
    assert adhoc_orca.orca_environment == "mac-mini-paired"
    assert adhoc_orca.remote_repo_root == "/srv/repo"

    adhoc_ssh = resolve_node_spec("ssh:ethan@192.168.1.50")
    assert adhoc_ssh.transport == "ssh"
    assert adhoc_ssh.ssh_target == "ethan@192.168.1.50"

    adhoc_http = resolve_node_spec("http://127.0.0.1:8765")
    assert adhoc_http.transport == "http"
    assert adhoc_http.control_plane_url == "http://127.0.0.1:8765"
    assert adhoc_http.token_env == "KAPI_CONTROL_PLANE_TOKEN"

    assert remove_node("mac-mini", path=nodes_file) is True
    assert remove_node("mac-mini", path=nodes_file) is False
    with pytest.raises(RemoteNodeError) as exc:
        get_node("mac-mini", path=nodes_file)
    assert exc.value.code == "node_not_found"


@pytest.mark.parametrize(
    "bad_toml",
    [
        '[nodes.mini]\ntransport = "http"\ncontrol_plane_url = "http://127.0.0.1:8765"\ntoken = "secret123"\n',
        '[nodes.mini]\ntransport = "http"\ncontrol_plane_url = "http://127.0.0.1:8765"\nbearer_token = "secret123"\n',
        '[nodes.mini]\ntransport = "ssh"\nssh_target = "u@host"\npassword = "pw"\n',
        '[nodes.mini]\ntransport = "ssh"\nssh_target = "u@host"\napi_key = "sk-123"\n',
    ],
)
def test_nodes_registry_rejects_inline_secrets(tmp_path: Path, bad_toml: str):
    nodes_file = tmp_path / "nodes.toml"
    nodes_file.write_text(bad_toml, encoding="utf-8")
    with pytest.raises(RemoteNodeError) as exc:
        load_nodes(nodes_file)
    assert exc.value.code == "invalid_node_config"


def test_node_config_rejects_control_chars_bad_token_env_and_public_host():
    with pytest.raises(RemoteNodeError) as exc:
        NodeConfig(name="mini", transport="ssh", ssh_target="u@host\nwhoami")
    assert exc.value.code == "invalid_node_config"

    with pytest.raises(RemoteNodeError) as exc:
        NodeConfig(name="mini", transport="ssh", ssh_target="-oProxyCommand=evil")
    assert exc.value.code == "invalid_node_config"

    with pytest.raises(RemoteNodeError) as exc:
        NodeConfig(
            name="mini",
            transport="http",
            control_plane_url="http://127.0.0.1:8765",
            token_env="sk-live-not-an-env-var",
        )
    assert exc.value.code == "invalid_node_config"

    with pytest.raises(RemoteNodeError) as exc:
        NodeConfig(
            name="public-bad",
            transport="http",
            control_plane_url="http://8.8.8.8:8765",
            token_env="KAPI_TOKEN",
        )
    assert exc.value.code == "invalid_node_config"

    with pytest.raises(RemoteNodeError) as exc:
        NodeConfig(name="../escape", transport="ssh", ssh_target="u@host")
    assert exc.value.code == "invalid_node_config"


def test_remote_receipts_tracker_roundtrip(tmp_path: Path):
    receipts_path = tmp_path / "remote-receipts.json"
    assert list_remote_receipts(receipts_path) == []
    r1 = record_remote_receipt(
        {"submission_id": "sub-1", "goal_id": "goal-aaa", "node": "mac-mini"},
        path=receipts_path,
    )
    assert stat.S_IMODE(receipts_path.stat().st_mode) == 0o600
    assert get_remote_receipt("goal-aaa", path=receipts_path)["submission_id"] == "sub-1"
    assert get_remote_receipt("sub-1", path=receipts_path)["goal_id"] == "goal-aaa"
    assert r1["recorded_at"] > 0

    # Upsert updates existing receipt instead of duplicating
    record_remote_receipt(
        {"submission_id": "sub-1", "goal_id": "goal-aaa", "phase": "verified"},
        path=receipts_path,
    )
    items = list_remote_receipts(receipts_path)
    assert len(items) == 1
    assert items[0]["phase"] == "verified"


# ---------------------------------------------------------------------------
# 2. Git Anchoring, Dirty Check, Canonical Key, Digest & Bundle Round-Trip
# ---------------------------------------------------------------------------


def test_assert_clean_worktree_rejects_dirty_files(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    assert_clean_worktree(repo)

    # Untracked file triggers fail-closed refusal
    untracked = repo / "scratch.txt"
    untracked.write_text("dirty\n", encoding="utf-8")
    with pytest.raises(RemoteNodeError) as exc:
        assert_clean_worktree(repo)
    assert exc.value.code == "dirty_worktree_refused"
    untracked.unlink()

    # Tracked modification triggers fail-closed refusal
    (repo / "README.md").write_text("modified\n", encoding="utf-8")
    with pytest.raises(RemoteNodeError) as exc:
        assert_clean_worktree(repo)
    assert exc.value.code == "dirty_worktree_refused"


def test_repo_canonical_key_normalization_and_root_fallback(tmp_path: Path):
    assert normalize_git_remote_url("git@github.com:Acme/Kapi.git") == "github.com/acme/kapi"
    assert normalize_git_remote_url("ssh://git@github.com:22/Acme/Kapi.git") == "github.com/acme/kapi"
    assert normalize_git_remote_url("https://github.com/acme/kapi.git") == "github.com/acme/kapi"
    assert normalize_git_remote_url("https://github.com/acme/kapi/") == "github.com/acme/kapi"

    repo_ssh = tmp_path / "r_ssh"
    repo_https = tmp_path / "r_https"
    _init_git_repo(repo_ssh, origin_url="git@github.com:Acme/Kapi.git")
    _init_git_repo(repo_https, origin_url="https://github.com/acme/kapi")
    assert compute_repo_canonical_key(repo_ssh) == compute_repo_canonical_key(repo_https) == "github.com/acme/kapi"

    repo_no_origin = tmp_path / "r_local"
    root_sha = _init_git_repo(repo_no_origin)
    assert compute_repo_canonical_key(repo_no_origin) == f"root:{root_sha}"


def test_submission_digest_determinism():
    base_payload = {
        "repo_canonical_key": "github.com/acme/kapi",
        "base_sha": "a" * 40,
        "change": "kapi-1-4-cross-node",
        "generator": "claude",
        "verifier": "codex",
        "verifier_review": "milestone",
        "budget_policy": "observe",
        "remote_runtime": "local",
        "max_concurrency": 2,
        "verify_config": ".kapi/verify.toml",
        "test_cmd": "",
        "write_scopes": ["tests/b.py", "src/a.py"],
    }
    reordered = dict(base_payload)
    reordered["write_scopes"] = ["src/a.py", "tests/b.py"]
    reordered["bundle_b64"] = "ignored-transport-field"
    reordered["submission_id"] = "ignored-id"

    d1 = compute_submission_digest(base_payload)
    d2 = compute_submission_digest(reordered)
    assert len(d1) == 64
    assert d1 == d2

    mutated = dict(base_payload)
    mutated["base_sha"] = "b" * 40
    assert compute_submission_digest(mutated) != d1


def test_git_bundle_roundtrip_and_sha_mismatch(tmp_path: Path):
    src_repo = tmp_path / "src_repo"
    dst_repo = tmp_path / "dst_repo"
    sha1 = _init_git_repo(src_repo)
    _git(tmp_path, "clone", str(src_repo), str(dst_repo))

    # Add a new commit only on src_repo
    (src_repo / "feature.py").write_text("VALUE = 42\n", encoding="utf-8")
    _git(src_repo, "add", "feature.py")
    _git(src_repo, "commit", "-m", "add feature")
    sha2 = resolve_head_sha(src_repo)
    assert sha2 != sha1

    # Size cap check
    with pytest.raises(RemoteNodeError) as exc:
        create_git_bundle_b64(src_repo, sha2, max_bytes=16)
    assert exc.value.code == "bundle_too_large"

    bundle_b64 = create_git_bundle_b64(src_repo, sha2)
    applied = apply_git_bundle_b64(
        dst_repo,
        bundle_b64,
        expected_sha=sha2,
        target_ref="refs/kapi-remote-base/test-sub",
    )
    assert applied == sha2
    assert _git(dst_repo, "rev-parse", "refs/kapi-remote-base/test-sub") == sha2

    # SHA mismatch rejected fail-closed
    wrong_sha = "f" * 40
    with pytest.raises(RemoteNodeError) as exc:
        apply_git_bundle_b64(
            dst_repo,
            bundle_b64,
            expected_sha=wrong_sha,
            target_ref="refs/kapi-remote-base/bad-sub",
        )
    assert exc.value.code == "base_sha_mismatch"


# ---------------------------------------------------------------------------
# 3. Transports: OrcaPairedTransport, SshTransport, KapiHttpTransport
# ---------------------------------------------------------------------------


def test_orca_paired_transport_checks_env_and_invokes_remote():
    node = NodeConfig(
        name="mini-orca",
        transport="orca_paired",
        orca_environment="mac-mini",
        remote_repo_root="/Users/ethan/Workspace/kapi",
    )
    calls: list[tuple[list[str], str | None]] = []

    def fake_runner(cmd, **kwargs):
        assert kwargs.get("shell") is not True
        calls.append((list(cmd), kwargs.get("input")))
        if cmd[1:4] == ["environment", "list", "--json"]:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps({"id": "local", "ok": True, "result": {"environments": [{"name": "mac-mini", "connected": True}]}}),
                stderr="",
            )
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout=json.dumps({"ok": True, "ready": True, "kapi_version": "1.4.0"}),
            stderr="",
        )

    tx = make_transport(node, runner=fake_runner, orca_bin="orca")
    assert isinstance(tx, OrcaPairedTransport)
    res = tx.probe({"repo_canonical_key": "github.com/acme/kapi"})
    assert res["ready"] is True
    assert len(calls) == 2
    assert calls[0][0] == ["orca", "environment", "list", "--json"]
    assert calls[1][0][:5] == ["orca", "terminal", "create", "--environment", "mac-mini"]
    assert "--json" in calls[1][0]
    assert "--command" in calls[1][0]
    assert json.loads(calls[1][1] or "{}")["repo_canonical_key"] == "github.com/acme/kapi"

    # Unknown paired server fails closed
    def missing_env_runner(cmd, **kwargs):
        return subprocess.CompletedProcess(
            cmd, 0, stdout=json.dumps({"environments": [{"name": "other-box", "connected": True}]}), stderr=""
        )

    tx_missing = OrcaPairedTransport(node, runner=missing_env_runner, orca_bin="orca")
    with pytest.raises(RemoteNodeError) as exc:
        tx_missing.probe({})
    assert exc.value.code == "paired_environment_not_found"


def test_ssh_transport_uses_stdin_json_and_no_shell_true():
    node = NodeConfig(
        name="mini-ssh",
        transport="ssh",
        ssh_target="ethan@100.64.0.10",
        remote_repo_root="/Users/ethan/Workspace/kapi",
        db_path="/Users/ethan/.kapi/v3/kapi-v3.db",
    )
    recorded: list[tuple[list[str], str | None, dict[str, Any]]] = []

    def fake_runner(cmd, **kwargs):
        assert "shell" not in kwargs or kwargs["shell"] is False
        recorded.append((list(cmd), kwargs.get("input"), dict(kwargs)))
        remote_argv = shlex.split(cmd[-1])
        sub = remote_argv[-2]
        if sub == "probe":
            out = {"ok": True, "ready": True, "base_sha_present": False}
        elif sub == "accept":
            out = {"ok": True, "goal_id": "goal-123", "replayed": False, "accepted_sha": "a" * 40}
        elif sub == "status":
            out = {"ok": True, "goal_id": "goal-123", "phase": "active", "revision": 2}
        elif sub == "cancel":
            out = {"ok": True, "goal_id": "goal-123", "phase": "paused", "revision": 3}
        else:
            out = {"ok": True}
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(out), stderr="")

    tx = make_transport(node, runner=fake_runner)
    assert isinstance(tx, SshTransport)

    secret_payload = {"submission_id": "sub-1", "change": "demo; rm -rf /", "base_sha": "a" * 40}
    res = tx.submit_goal(secret_payload)
    assert res["goal_id"] == "goal-123"

    cmd, stdin_data, _ = recorded[0]
    assert cmd == [
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=10",
        "--",
        "ethan@100.64.0.10",
        "kapi --db /Users/ethan/.kapi/v3/kapi-v3.db remote accept --json",
    ]
    # Ensure payload never leaked into argv
    assert all("rm -rf" not in arg for arg in cmd)
    assert json.loads(stdin_data or "{}") == secret_payload

    assert tx.status("goal-123")["phase"] == "active"
    assert tx.cancel("goal-123", expected_revision=2, reason="stop")["phase"] == "paused"


def test_http_transport_sends_bearer_and_csrf_headers():
    node = NodeConfig(
        name="mini-http",
        transport="http",
        control_plane_url="http://100.64.0.10:8765",
        token_env="TEST_REMOTE_CP_TOKEN",
    )
    seen_requests: list[tuple[str, str, dict[str, str], bytes | None]] = []

    def fake_opener(req, timeout=30.0):
        hdrs = {k.lower(): v for k, v in req.header_items()}
        seen_requests.append((req.get_method(), req.full_url, hdrs, req.data))
        if "/api/v1/node/capabilities" in req.full_url:
            return 200, json.dumps({"ok": True, "ready": True, "scheduler": {"alive": True}})
        if "/api/v1/goals/submit" in req.full_url:
            body = json.loads((req.data or b"{}").decode("utf-8"))
            if body.get("force_conflict"):
                return 409, json.dumps({"ok": False, "error": "conflict", "message": "digest mismatch"})
            return 200, json.dumps({"ok": True, "goal_id": "goal-http-1", "replayed": False})
        if req.full_url.endswith("/api/goals"):
            return 200, json.dumps({"ok": True, "goals": [{"goal_id": "goal-http-1", "phase": "active", "revision": 4}]})
        if "/pause" in req.full_url:
            return 200, json.dumps({"ok": True, "goal": {"goal_id": "goal-http-1", "phase": "paused", "revision": 5}})
        return 404, json.dumps({"ok": False, "error": "not_found"})

    # Missing env var fails closed
    tx_no_tok = KapiHttpTransport(node, opener=fake_opener, env={})
    with pytest.raises(RemoteNodeError) as exc:
        tx_no_tok.probe({})
    assert exc.value.code == "missing_control_plane_token"

    tx = make_transport(node, opener=fake_opener, env={"TEST_REMOTE_CP_TOKEN": "s" * 32})
    assert isinstance(tx, KapiHttpTransport)
    assert tx.probe({"repo_canonical_key": "github.com/acme/kapi"})["ready"] is True
    assert tx.submit_goal({"submission_id": "sub-1"})["goal_id"] == "goal-http-1"
    assert tx.status("goal-http-1")["phase"] == "active"
    assert tx.cancel("goal-http-1", expected_revision=4)["goal"]["phase"] == "paused"

    # Verify headers: Bearer on all, X-Kapi-Action: 1 + Content-Type on POST
    assert seen_requests[0][0] == "GET"
    assert seen_requests[0][2]["authorization"] == f"Bearer {'s' * 32}"
    assert seen_requests[1][0] == "POST"
    assert seen_requests[1][2]["authorization"] == f"Bearer {'s' * 32}"
    assert seen_requests[1][2]["x-kapi-action"] == "1"
    assert seen_requests[1][2]["content-type"] == "application/json"

    # HTTP 409 maps to ConflictError
    with pytest.raises(ConflictError):
        tx.submit_goal({"submission_id": "sub-1", "force_conflict": True})


# ---------------------------------------------------------------------------
# 4. Destination Handlers (`remote_probe`, `remote_accept`, `status`, `cancel`, `export`)
# ---------------------------------------------------------------------------


def test_remote_probe_rejects_repo_collision_and_missing_or_stale_scheduler(tmp_path: Path):
    store = KapiStore(tmp_path / "db" / "kapi-v3.db")
    repo_a = tmp_path / "same-name-a"
    repo_b = tmp_path / "same-name-b"
    sha_a = _init_git_repo(repo_a, readme_text="# repo A\n")
    _init_git_repo(repo_b, readme_text="# repo B (different project)\n")
    key_a = compute_repo_canonical_key(repo_a)
    key_b = compute_repo_canonical_key(repo_b)
    assert key_a != key_b

    # 1. Missing scheduler heartbeat -> rejected fail-closed
    res_no_hb = remote_probe(store=store, repo_root=repo_a, expected_repo_key=key_a, expected_base_sha=sha_a)
    assert res_no_hb["ready"] is False
    assert res_no_hb["error"] == "remote_scheduler_not_running"

    # 2. HTTP-only heartbeat -> rejected fail-closed
    _write_heartbeat(store.db_path, mode="http_only", age_sec=0.0)
    res_http_only = remote_probe(store=store, repo_root=repo_a, expected_repo_key=key_a)
    assert res_http_only["ready"] is False
    assert res_http_only["error"] == "remote_scheduler_http_only"

    # 3. Stale scheduler heartbeat -> rejected fail-closed
    _write_heartbeat(store.db_path, mode="serve", age_sec=120.0)
    res_stale = remote_probe(store=store, repo_root=repo_a, expected_repo_key=key_a, max_stale_sec=30.0)
    assert res_stale["ready"] is False
    assert res_stale["error"] in ("remote_scheduler_stale", "remote_scheduler_not_running")

    # 4. Fresh heartbeat, but destination repo has DIFFERENT canonical key (same-name directory collision!)
    _write_heartbeat(store.db_path, mode="scheduler", age_sec=0.0)
    res_collision = remote_probe(store=store, repo_root=repo_b, expected_repo_key=key_a, expected_base_sha=sha_a)
    assert res_collision["ready"] is False
    assert res_collision["error"] == "repo_identity_mismatch"

    # 5. Same-vendor generator/verifier rejected
    res_same_vendor = remote_probe(
        store=store,
        repo_root=repo_a,
        expected_repo_key=key_a,
        generator="claude",
        verifier="claude",
    )
    assert res_same_vendor["ready"] is False
    assert res_same_vendor["error"] == "cross_vendor_violation"

    # 6. Fresh heartbeat + matching repo + cross-vendor profiles -> ready!
    res_ok = remote_probe(
        store=store,
        repo_root=repo_a,
        expected_repo_key=key_a,
        expected_base_sha=sha_a,
        generator="claude",
        verifier="codex",
    )
    assert res_ok["ready"] is True
    assert res_ok["base_sha_present"] is True
    assert res_ok["profile_readiness"]["cross_vendor_ok"] is True


def test_remote_accept_replay_conflict_status_cancel_export_and_orchestrator(tmp_path: Path, monkeypatch):
    # Set up laptop repo and destination mirror repo (no shared remote -> forces bundle round-trip!)
    laptop_repo = tmp_path / "laptop"
    remote_repo = tmp_path / "remote"
    base_sha1 = _init_git_repo(laptop_repo)
    _git(tmp_path, "clone", str(laptop_repo), str(remote_repo))
    # Remove origin remote from both so bundle transport is exercised deterministically
    _git(remote_repo, "remote", "remove", "origin")

    # Add OpenSpec change commit ONLY on laptop_repo
    change = "demo-remote"
    spec_dir = laptop_repo / "openspec" / "changes" / change / "specs" / "demo"
    spec_dir.mkdir(parents=True, exist_ok=True)
    (laptop_repo / "openspec" / "changes" / change / "proposal.md").write_text(
        "# Demo\n\n## Why\nCross-node test.\n", encoding="utf-8"
    )
    (laptop_repo / "openspec" / "changes" / change / "tasks.md").write_text(
        "## 1. Work\n\n- [ ] 1.1 Implement demo\n", encoding="utf-8"
    )
    (spec_dir / "spec.md").write_text(
        "## ADDED Requirements\n\n### Requirement: Demo\nWorks.\n\n"
        "#### Scenario: ok\n- WHEN run\n- THEN passes\n",
        encoding="utf-8",
    )
    _git(laptop_repo, "add", "openspec")
    _git(laptop_repo, "commit", "-m", "add demo-remote openspec")
    base_sha2 = resolve_head_sha(laptop_repo)
    assert base_sha2 != base_sha1

    store = KapiStore(tmp_path / "remote-db" / "kapi-v3.db")
    _write_heartbeat(store.db_path, mode="scheduler", age_sec=0.0)

    # Simulate Task 1.1's store remote_submissions methods via in-memory dict on store
    submissions: dict[str, dict[str, Any]] = {}

    def fake_check(*, submission_id: str, payload_digest: str):
        rec = submissions.get(submission_id)
        if rec is None:
            return None
        if rec["payload_digest"] != payload_digest:
            raise ConflictError("payload_digest mismatch")
        return rec

    def fake_record(**kwargs):
        submissions[kwargs["submission_id"]] = dict(kwargs)
        return submissions[kwargs["submission_id"]]

    monkeypatch.setattr(store, "check_remote_submission", fake_check, raising=False)
    monkeypatch.setattr(store, "record_remote_submission", fake_record, raising=False)

    # Build an in-process SshTransport backed by destination handlers
    node = NodeConfig(
        name="mini-e2e",
        transport="ssh",
        ssh_target="ethan@100.64.0.10",
        remote_repo_root=str(remote_repo),
        remote_runtime="local",
        default_generator="claude",
        default_verifier="codex",
    )

    def local_ssh_bridge(cmd, **kwargs):
        remote_argv = shlex.split(cmd[-1])
        sub = remote_argv[-2]
        req = json.loads(kwargs.get("input") or "{}")
        try:
            if sub == "probe":
                out = remote_probe(
                    store=store,
                    repo_root=Path(req["repo_root"]),
                    expected_repo_key=req.get("expected_repo_key"),
                    expected_base_sha=req.get("expected_base_sha"),
                    generator=req.get("generator"),
                    verifier=req.get("verifier"),
                    remote_runtime=req.get("remote_runtime", "local"),
                )
            elif sub == "accept":
                out = remote_accept(store=store, payload=req, require_scheduler=True, skip_preflight=True)
            elif sub == "status":
                out = remote_status(store=store, goal_id=req["goal_id"])
            elif sub == "cancel":
                out = remote_cancel(
                    store=store,
                    goal_id=req["goal_id"],
                    expected_revision=req["expected_revision"],
                    reason=req.get("reason", "remote_cancel"),
                )
            elif sub == "export-bundle":
                out = remote_export_bundle(store=store, goal_id=req["goal_id"])
            else:
                out = {"ok": False, "error": "unknown_subcommand"}
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(out), stderr="")
        except ConflictError as exc:
            return subprocess.CompletedProcess(
                cmd, 1, stdout=json.dumps({"ok": False, "error": "conflict", "message": str(exc)}), stderr=""
            )
        except RemoteNodeError as exc:
            return subprocess.CompletedProcess(
                cmd, 1, stdout=json.dumps({"ok": False, "error": exc.code, "message": str(exc)}), stderr=""
            )

    tx = SshTransport(node, runner=local_ssh_bridge)
    receipts_file = tmp_path / "receipts.json"

    # Preview mode does not create a Goal
    preview = submit_goal_to_node(
        node=node,
        repo_root=laptop_repo,
        change=change,
        test_cmd="python3 -c 'print(1)'",
        yes=False,
        transport=tx,
        receipts_path=receipts_file,
    )
    assert preview["mode"] == "preview"
    assert preview["probe"]["base_sha_present"] is False
    assert store.list_goals() == []

    # Real submit transfers base_sha2 via git bundle and launches Goal on destination
    submitted = submit_goal_to_node(
        node=node,
        repo_root=laptop_repo,
        change=change,
        test_cmd="python3 -c 'print(1)'",
        yes=True,
        transport=tx,
        receipts_path=receipts_file,
    )
    assert submitted["mode"] == "submitted"
    assert submitted["sync_method"] == "bundle"
    assert submitted["replayed"] is False
    goal_id = submitted["goal_id"]
    assert goal_id.startswith("goal-")
    assert get_remote_receipt(goal_id, path=receipts_file)["node"] == "mini-e2e"

    # Idempotent replay returns same goal_id with replayed=True
    replayed = submit_goal_to_node(
        node=node,
        repo_root=laptop_repo,
        change=change,
        test_cmd="python3 -c 'print(1)'",
        submission_id=submitted["submission_id"],
        yes=True,
        transport=tx,
        receipts_path=receipts_file,
    )
    assert replayed["replayed"] is True
    assert replayed["goal_id"] == goal_id
    assert len(store.list_goals()) == 1

    # Tampered payload_digest fails closed
    bad_payload = {
        "submission_id": "sub-tampered",
        "payload_digest": "0" * 64,
        "repo_root": str(remote_repo),
        "repo_canonical_key": compute_repo_canonical_key(remote_repo),
        "base_sha": base_sha2,
        "change": change,
    }
    with pytest.raises(RemoteNodeError) as exc:
        remote_accept(store=store, payload=bad_payload, require_scheduler=True, skip_preflight=True)
    assert exc.value.code == "payload_digest_mismatch"

    # Conflicting digest on same submission_id raises ConflictError
    conflict_payload = {
        "submission_id": submitted["submission_id"],
        "repo_root": str(remote_repo),
        "repo_canonical_key": compute_repo_canonical_key(remote_repo),
        "base_sha": base_sha2,
        "change": change,
        "test_cmd": "python3 -c 'print(2)'",
        "generator": "claude",
        "verifier": "codex",
        "verifier_review": "milestone",
        "budget_policy": "observe",
        "remote_runtime": "local",
    }
    conflict_payload["payload_digest"] = compute_submission_digest(conflict_payload)
    with pytest.raises(ConflictError):
        remote_accept(store=store, payload=conflict_payload, require_scheduler=True, skip_preflight=True)

    # Status + cancel + result commit on goal_branch + verified fetch_result round-trip!
    st = tx.status(goal_id)
    assert st["goal_id"] == goal_id
    assert st["phase"] == "active"

    # Create a commit on remote goal_branch to simulate remote execution output
    goal_branch = st["goal_branch"]
    _git(remote_repo, "checkout", "-b", goal_branch, base_sha2)
    (remote_repo / "REMOTE_DONE.txt").write_text("executed on mac mini\n", encoding="utf-8")
    _git(remote_repo, "add", "REMOTE_DONE.txt")
    _git(remote_repo, "commit", "-m", "remote verified commit")
    result_sha = resolve_head_sha(remote_repo)

    fetched = fetch_goal_from_node(node=node, remote_goal_id=goal_id, local_repo=laptop_repo, transport=tx)
    assert fetched["ok"] is True
    assert fetched["commit_sha"] == result_sha
    assert _git(laptop_repo, "rev-parse", fetched["local_ref"]) == result_sha

    # Tampered export-bundle SHA triggers result_sha_mismatch fail-closed
    def bad_export_runner(cmd, **kwargs):
        bundle_b64 = create_git_bundle_b64(remote_repo, result_sha)
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout=json.dumps(
                {
                    "ok": True,
                    "goal_id": goal_id,
                    "goal_branch": goal_branch,
                    "commit_sha": "e" * 40,
                    "bundle_b64": bundle_b64,
                }
            ),
            stderr="",
        )

    bad_tx = SshTransport(node, runner=bad_export_runner)
    with pytest.raises(RemoteNodeError) as exc:
        fetch_goal_from_node(node=node, remote_goal_id=goal_id, local_repo=laptop_repo, transport=bad_tx)
    assert exc.value.code == "result_sha_mismatch"

    cancelled = tx.cancel(goal_id, expected_revision=st["revision"], reason="user_stop")
    assert cancelled["phase"] == "paused"
