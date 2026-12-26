"""Cross-host contracts, exercised through the actual CLI, Git, Oracle and SQLite."""

import json
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from kapi import __version__
from kapi.cli import main
from kapi.v3 import digest, router
from kapi.v3.store import KapiStore
from test_v3_contracts import repo as repo


ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "plugins/kapi"
PROJECT = """
[goal]
generator = "ollama"
verifier = "deepseek"
budget_policy = "soft"
daily_budget_usd = 2
total_budget_usd = 5
[changes.export]
oracle_cmd = "python3 judge.py"
protected_path = ["judge.py"]
write_scope = ["score"]
target_metric = 30
[profiles.opencode]
model = "openai/gpt-5"
[profiles.qoder]
vendor = "alibaba"
model = "qwen3-coder-plus"
[profiles.t3code]
provider = "codex"
model = "gpt-5"
[profiles.gpt]
model = "gpt-5"
input_usd_per_1m = 1.0
output_usd_per_1m = 2.0
"""


@pytest.fixture
def cli(repo, tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(repo)
    monkeypatch.setenv("HOME", str(tmp_path))
    (repo / ".kapi").mkdir()
    (repo / ".kapi/v3-router.toml").write_text(PROJECT)
    db = tmp_path / "goals.db"

    def call(*args, failed=False):
        command = ["goal", "--db", str(db), *args]
        if failed:
            with pytest.raises(SystemExit):
                main(command)
        else:
            main(command)
        data = json.loads(capsys.readouterr().out)
        assert data["ok"] is not failed
        return data

    return call, db


@pytest.mark.parametrize("host", ("codex", "claude", "agy"))
@pytest.mark.parametrize(
    "worker",
    (
        "codex",
        "cc",
        "agy",
        "opencode",
        "qoder",
        "qwen-code",
        "kimi-code",
        "zcode",
        "t3code",
        "gpt",
    ),
)
def test_host_worker_combinations(cli, host, worker, monkeypatch):
    """The preview and confirmed route are independent of host selection. No paid calls."""
    monkeypatch.setattr(router, "_probe", lambda *a: "")
    call, db = cli
    args = [
        "create",
        "--change",
        "export",
        "--request-id",
        "req",
        "--host",
        host,
        "--generator",
        worker,
        "--budget-policy",
        "soft",
    ]
    pre = call(*args, "--preview")
    assert not db.exists()
    profile = router.resolve_profile(worker)
    assert pre["host"] == host
    assert pre["readiness"]["worker"]["requested_model"] == profile.model
    result = call(*args, "--expect-digest", pre["digest"])["goal"]
    assert result["generator_profile"] == profile.name
    assert result["created_by"] == host
    assert result["profile_hash"] == router.profile_fingerprint(profile)
    assert result["contract"]["contract_digest"] == pre["digest"]
    assert result["contract"]["policy"]["roles"]["worker"]["name"] == profile.name
    assert result["contract"]["write_scopes"] == ["score"]
    assert result["phase"] == "active" and not result["start_key"]
    assert not KapiStore(db).list_attempts(result["goal_id"])


def _create(call, host="codex", *extra):
    args = [
        "create",
        "--host",
        host,
        "--change",
        "export",
        "--request-id",
        "req",
        *extra,
    ]
    token = call(*args, "--preview")["digest"]
    return call(*args, "--expect-digest", token)["goal"]


def test_resume_interrupted_host_registration(cli):
    call, db = cli
    goal = _create(call)
    assert goal["budget_policy"] == "hard"
    assert goal["generator_profile"] == "ollama" and goal["daily_budget_usd"] == 2
    assert _create(call, "agy")["goal_id"] == goal["goal_id"]
    gid = ["--goal-id", goal["goal_id"]]
    first = [
        "add-task",
        *gid,
        "--task-key",
        "one",
        "--description",
        "fix",
        "--subject",
        "first",
    ]
    second = [
        "add-task",
        *gid,
        "--task-key",
        "two",
        "--description",
        "check",
        "--subject",
        "second",
        "--kind",
        "verify",
        "--scenario",
        "compat/export/rollback",
    ]
    task = call(*first, "--host", "codex")["task"]
    partial = call("show", *gid, "--host", "claude")["plan_digest"]
    assert call(*first, "--host", "agy")["task"] == task
    call(*first[:-1], "other", "--host", "agy", failed=True)
    call(*second, "--host", "agy", "--depends-on", task["task_id"])
    start = ["start", *gid, "--start-key", "ready", "--plan-digest"]
    call(*start, partial, failed=True)
    complete = call("show", *gid, "--host", "claude")
    assert complete["summary"]["model_review"] == "disabled"
    assert complete["summary"]["next_action"] == "confirm_plan"
    assert complete["summary"]["required"] == len(complete["summary"]["missing"]) == 2
    for caller in ("agy", "codex"):
        call(*start, complete["plan_digest"], "--host", caller)
    store = KapiStore(db)
    assert len(store.list_goals()) == 1
    assert len(store.list_tasks(gid[1])) == 2
    assert store.count_events(gid[1], "goal.started") == 1
    history = call("digest", *gid, "--host", "kimi")["history"]
    assert {entry["host"] for entry in history} >= {"codex", "claude", "agy", "kimi"}


def test_preview_requires_explicit_policy_and_request(cli, repo):
    call, db = cli
    args = ["create", "--change", "export"]
    call(*args, "--generator", "codex", "--preview", failed=True)
    pre = call(*args, "--preview")
    call(*args, "--expect-digest", pre["digest"], failed=True)
    call(*args, "--request-id", "new", failed=True)
    call(
        *args,
        "--request-id",
        "new",
        "--expect-digest",
        pre["digest"],
        "--total-budget-usd",
        "100",
        failed=True,
    )
    call(*args, "--planner", "codex", "--preview", failed=True)
    assert not db.exists()
    (repo / ".kapi/v3-router.toml").write_text(
        PROJECT + '\n[profiles.ollama]\nmodel="qwen3"\n'
    )
    call(*args, "--request-id", "new", "--expect-digest", pre["digest"], failed=True)


def test_approval_revision_checked_once_in_writer_transaction(cli):
    call, db = cli
    goal = _create(call)
    gid = goal["goal_id"]
    store = KapiStore(db)
    pending = store.request_human_approval(
        goal_id=gid, kind="approval", title="Confirm"
    )
    args = ["approve", "--approval-id", pending["approval_id"], "--add-budget-usd", "3"]
    call(*args, "--host", "agy", failed=True)
    call(*args, "--host", "claude", "--revision", "0", failed=True)
    call(*args, "--host", "agy", "--revision", str(goal["revision"]))
    repeat = call(
        *args, "--host", "codex", "--revision", str(goal["revision"]), failed=True
    )
    assert "already decided" in repeat["message"]
    assert store.count_events(gid, "approval.decided") == 1
    assert store.get_goal(gid)["total_budget_usd"] == 8


def test_set_worker_rechecks_budget_revision_attempts_and_source(cli, monkeypatch):
    monkeypatch.setenv("DASHSCOPE_API_KEY", "isolated-placeholder")
    monkeypatch.setenv("MOONSHOT_API_KEY", "isolated-placeholder")
    call, db = cli
    goal = _create(call)
    gid = goal["goal_id"]
    store = KapiStore(db)
    args = [
        "set-worker",
        "--host",
        "agy",
        "--goal-id",
        gid,
        "--revision",
        "1",
        "--worker",
    ]
    call(*args, "deepseek", "--preview", failed=True)
    token = call(*args, "kimi", "--preview")["digest"]
    call(*args, "kimi", "--expect-digest", "stale", failed=True)
    updated = call(*args, "kimi", "--expect-digest", token)["goal"]
    assert updated["profile_hash"] != goal["profile_hash"]
    assert updated["revision"] == 2 and updated["generator_profile"] == "kimi"
    call(*args, "kimi", "--expect-digest", token, failed=True)
    task = store.add_task(gid, task_key="pending", subject="edit", description="compat")
    current = store.start(gid, store.plan_digest(gid), "ready")
    args[6] = str(current["revision"])
    token = call(*args, "ollama", "--preview")["digest"]
    store.reserve_attempt(
        goal_id=gid,
        task_id=task["task_id"],
        provider="kimi",
        model="kimi-k2.5",
        estimated_max_usd=0.1,
        base_commit=current["base_sha"],
    )
    err = call(*args, "ollama", "--expect-digest", token, failed=True)
    assert "pending work" in err["message"]
    assert store.count_events(gid, "goal.worker_changed") == 1


def test_plugin_version_and_minimal_native_package(tmp_path):
    assert (
        tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
        == __version__
    )
    packages = tomllib.loads((ROOT / "uv.lock").read_text())["package"]
    assert [pkg["version"] for pkg in packages if pkg["name"] == "kapi"] == [__version__]
    marketplace = json.loads((ROOT / ".claude-plugin/marketplace.json").read_text())
    [entry] = [p for p in marketplace["plugins"] if p["name"] == "kapi"]
    for host in ("claude", "codex", "kimi"):
        manifest = json.loads((PLUGIN / f".{host}-plugin/plugin.json").read_text())
        assert manifest["version"] == __version__
        assert manifest["repository"] == manifest["homepage"] == entry["homepage"]
    bundle = tmp_path / "bundle"
    subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts/build_goal_plugin.py"),
            "--out",
            str(bundle),
        ],
        check=True,
    )
    assert {
        p.relative_to(bundle).as_posix() for p in bundle.rglob("*") if p.is_file()
    } == {
        ".antigravity-plugin/plugin.json",
        "assets/logo.png",
        "mcp_config.json",
        "rules/kapi.md",
        "skills/kapi-goal/SKILL.md",
        "skills/kapi-goal/references/kapi-goal.md",
        "skills/kapi-spec/SKILL.md",
        "skills/kapi-spec/references/kapi-spec.md",
    }
    native = json.loads((bundle / ".antigravity-plugin/plugin.json").read_text())
    assert native["version"] == __version__
    assert native["logo"] == "./assets/logo.png"
    assert (bundle / "assets/logo.png").read_bytes() == (ROOT / "docs/assets/kapi-logo.png").read_bytes()
    assert (bundle / "skills/kapi-goal/references/kapi-goal.md").read_bytes() == (
        PLUGIN / "commands/kapi-goal.md"
    ).read_bytes()
    if shutil.which("agy"):
        subprocess.run(
            ["agy", "plugin", "validate", str(bundle), "--strict", "--json"],
            check=True,
            timeout=30,
        )


def test_host_digest_matches_clean_final_oracle(cli, repo, tmp_path, monkeypatch):
    """One real local handoff and full independent acceptance. No model or product certification."""
    from kapi.v3 import daemon

    call, db = cli
    goal = _create(call, "claude", "--generator", "zcode", "--budget-policy", "soft")
    gid = goal["goal_id"]
    call(
        "add-task",
        "--host",
        "agy",
        "--goal-id",
        gid,
        "--task-key",
        "edit",
        "--subject",
        "Support export",
        "--description",
        "Verify rollback",
        "--scenario",
        "compat/export/rollback",
    )
    plan = call("show", "--host", "codex", "--goal-id", gid)["plan_digest"]
    call(
        "start",
        "--host",
        "codex",
        "--goal-id",
        gid,
        "--start-key",
        "start",
        "--plan-digest",
        plan,
    )
    ticket = call("handoff", "--host", "agy", "export", "--goal-id", gid)
    (Path(ticket["worktree"]) / "score").write_text("35")
    call(
        "handoff",
        "--host",
        "agy",
        "import",
        "--goal-id",
        gid,
        "--attempt-id",
        ticket["attempt_id"],
        "--handoff-id",
        ticket["handoff_id"],
    )
    store = KapiStore(db)
    before = digest.build_digest_data(store, gid)["summary"]
    assert not before["delivery_sha"] and before["passed"] == 1
    daemon.run_tick(
        store,
        gid,
        dispatch_fn=lambda *a, **kw: pytest.fail("model not required for final"),
    )
    data = call("digest", "--host", "kimi", "--goal-id", gid)
    summary = data["summary"]
    assert (
        summary["delivery_sha"] == before["current_sha"]
        and summary["required"] == summary["passed"] == 2
    )
    assert (
        summary["model_review"] == "disabled"
        and summary["next_action"] == "release_requires_authorization"
    )
    assert summary["baseline"] == 10 and summary["target"] == 30
    assert ticket["handoff_id"] not in json.dumps(data)
    assert "lease_token" not in json.dumps(data)
    page = digest.render_dashboard_html(store, gid)
    assert summary["delivery_sha"] in page and "model review disabled" in page
