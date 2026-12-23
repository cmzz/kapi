"""Kapi 1.0 keeps reading Agent Spine (npc) locations until 2.0."""

from pathlib import Path

from kapi import _legacy
from kapi.config import candidate_config_paths


def test_project_dir_prefers_new_and_falls_back_to_legacy(tmp_path: Path):
    assert _legacy.project_dir(tmp_path) == tmp_path / ".kapi"
    (tmp_path / ".npc").mkdir()
    assert _legacy.project_dir(tmp_path) == tmp_path / ".npc"
    (tmp_path / ".kapi").mkdir()
    assert _legacy.project_dir(tmp_path) == tmp_path / ".kapi"


def test_user_config_dir_prefers_new_and_falls_back_to_legacy(tmp_path: Path):
    assert _legacy.user_config_dir(tmp_path) == tmp_path / ".config" / "kapi"
    (tmp_path / ".config" / "npc").mkdir(parents=True)
    assert _legacy.user_config_dir(tmp_path) == tmp_path / ".config" / "npc"
    (tmp_path / ".config" / "kapi").mkdir()
    assert _legacy.user_config_dir(tmp_path) == tmp_path / ".config" / "kapi"


def test_candidate_config_paths_read_legacy_project_config(tmp_path: Path):
    repo, home = tmp_path / "repo", tmp_path / "home"
    (repo / ".npc").mkdir(parents=True)
    paths = candidate_config_paths(repo, home=home)
    assert paths[0] == repo / ".npc" / "config.toml"
    assert paths[1] == home / ".config" / "kapi" / "config.toml"


def test_migrate_env_mirrors_without_overriding():
    env = {"NPC_FOO": "legacy", "NPC_BAR": "legacy", "KAPI_BAR": "explicit", "OTHER": "x"}
    _legacy.migrate_env(env)
    assert env["KAPI_FOO"] == "legacy"
    assert env["KAPI_BAR"] == "explicit"
    assert "KAPI_OTHER" not in env


def test_read_per_change_pointer_falls_back_to_legacy_file(tmp_path: Path):
    import json

    from kapi.paths import read_per_change_pointer

    (tmp_path / ".npc-run-pointer.json").write_text(json.dumps({"parent_run_ts": "legacy"}))
    assert read_per_change_pointer(tmp_path) == {"parent_run_ts": "legacy"}
    (tmp_path / ".kapi-run-pointer.json").write_text(json.dumps({"parent_run_ts": "new"}))
    assert read_per_change_pointer(tmp_path) == {"parent_run_ts": "new"}
