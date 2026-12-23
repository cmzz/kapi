"""Profile selection follows the persisted project, even after a daemon restart."""

from kapi.v3 import daemon, router
from kapi.v3.store import KapiStore
from test_v3_contracts import repo as repo
from test_v3_delivery import add, start, tick
from test_v3_external import _t3
from test_v3_hosts import PROJECT, _create, cli as cli


def test_missing_project_profile_uses_home_then_builtin(
    cli, repo, tmp_path, monkeypatch
):
    call, _ = cli
    monkeypatch.chdir(tmp_path)
    (repo / ".kapi/v3-router.toml").unlink()
    (tmp_path / ".kapi").mkdir()
    (tmp_path / ".kapi/v3-router.toml").write_text('[profiles.ollama]\nmodel="cwd"\n')
    assert (
        router.load_goal_profiles(repo)["ollama"] == router.BUILTIN_PROFILES["ollama"]
    )

    user = tmp_path / ".config/kapi/v3-router.toml"
    user.parent.mkdir(parents=True)
    user.write_text('[profiles.ollama]\nmodel="home"\n')
    preview = call(
        "create",
        "--repo",
        str(repo),
        "--change",
        "export",
        "--worker",
        "ollama",
        "--verifier",
        "deepseek",
        "--oracle-cmd",
        "python3 judge.py",
        "--protected-path",
        "judge.py",
        "--write-scope",
        "score",
        "--preview",
    )
    assert preview["readiness"]["worker"]["requested_model"] == "home"


def test_create_switch_and_restart_pin_project_profile(
    cli, repo, tmp_path, monkeypatch
):
    call, db = cli
    monkeypatch.setattr(router, "_probe", lambda *args: "")
    monkeypatch.chdir(tmp_path)
    project = repo / ".kapi/v3-router.toml"
    config = (
        PROJECT
        + """
[profiles.codex]
model="gpt-5.4"
[profiles.ollama]
model="qwen3:8b"
"""
    )
    project.write_text(config)
    other = tmp_path / ".kapi/v3-router.toml"
    other.parent.mkdir()
    other.write_text('[profiles.ollama]\nmodel="unrelated"\n')
    goal = _create(
        call,
        "codex",
        "--repo",
        str(repo),
        "--worker",
        "codex",
        "--budget-policy",
        "soft",
    )
    initial = router.load_profiles(project)["codex"]
    assert goal["profile_hash"] == router.profile_fingerprint(initial)
    gid = goal["goal_id"]
    args = [
        "set-worker",
        "--goal-id",
        gid,
        "--revision",
        str(goal["revision"]),
        "--worker",
        "ollama",
    ]
    preview = call(*args, "--preview")
    assert preview["readiness"]["worker"]["requested_model"] == "qwen3:8b"
    call(*args, "--expect-digest", preview["digest"])
    store = KapiStore(db)
    add(store, gid, "upgrade", goal["contract"]["scenario_ids"])
    start(store, gid)

    # A stale launch-directory copy must never hide an edited project profile.
    other.write_text(config)
    project.write_text(config.replace("qwen3:8b", "qwen3:32b"))
    result = tick(KapiStore(db), gid)
    assert result["action"] == "config_error"
    assert result["error"] == "worker_profile_changed"
    assert not store.list_attempts(gid)
    project.write_text(config)
    other.unlink()
    assert tick(KapiStore(db), gid, score=30)["action"] == "promoted"
    assert store.list_attempts(gid)[0]["model"] == "qwen3:8b"


def test_standalone_reconcile_resumes_project_thread(repo, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    store, goal, att, profiles, tree = _t3(repo, tmp_path)
    (tree / "score").write_text("40")
    model = profiles["t3code"].model
    (repo / ".kapi").mkdir()
    (repo / ".kapi/v3-router.toml").write_text(
        f'[profiles.t3code]\nprovider="codex"\nmodel="{model}"\n'
    )
    resumed = []

    def resume(profile, **kwargs):
        resumed.append((profile.model, kwargs["attempt_id"]))
        return router.ExecutionResult(True, "done", 0, profile.name, profile.model)

    monkeypatch.setattr(router, "resume_t3", resume)
    daemon.reconcile_goal(KapiStore(store.db_path), goal["goal_id"])
    assert resumed == [(model, att["attempt_id"])]
    assert store.get_attempt(att["attempt_id"])["status"] == "committed"
