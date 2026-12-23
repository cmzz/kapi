"""A continued OpenSpec contract keeps its predecessor's frozen commitments."""

import copy
import json
import shutil

import pytest

from kapi.v3 import contracts
from test_v3_contracts import DELTA, SCRIPT, SPEC, git, repo as repo


LEGACY = "compat/export/legacy"
ROLLBACK = "compat/export/rollback"
UTF8 = "format/filenames/utf8"
RENAME = "compat/export/renamed-to-download"
NAMES = """## ADDED Requirements
### Requirement: Filenames
Filenames MUST preserve Unicode.

#### Scenario: UTF8
- **WHEN** exporting
- **THEN** preserve UTF-8
"""


def put(repo, name, text, cap="compat"):
    path = repo / f"openspec/changes/{name}/specs/{cap}/spec.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def parent(repo, *extra_ids):
    (repo / "judge.py").write_text(
        SCRIPT.replace(
            '["compat/export/legacy", "compat/export/rollback"]',
            repr([LEGACY, ROLLBACK, *extra_ids]),
        )
    )
    git(repo, "commit", "--allow-empty", "-am", "pin judge")
    contract = compile_at(repo, "export", write_scopes=["lib"])
    return goal(repo, contract)


def goal(repo, contract):
    return {
        "goal_id": f"goal-{contract['change']}",
        "revision": 9,
        "repo_root": str(repo),
        "contract": contract,
        "working_sha": contract["base_sha"],
    }


def compile_at(repo, name, predecessor=None, **options):
    return contracts.compile_contract(
        repo,
        name,
        predecessor=predecessor,
        oracle_cmd="python3 judge.py",
        protected_paths=["judge.py"],
        **options,
    )


def test_frozen_sources_and_preview_across_three_changes(repo, tmp_path):
    parent_goal = parent(repo, UTF8)
    before = copy.deepcopy(parent_goal)
    previous = parent_goal["contract"]
    shutil.rmtree(repo / "openspec/changes/export")
    put(repo, "unicode", NAMES, "format")
    (repo / "openspec/changes/unicode/proposal.md").write_text(
        "## Non-Goals\nNo deleting files"
    )
    second = compile_at(repo, "unicode", parent_goal)
    assert before == parent_goal
    assert previous["sources"].items() <= second["sources"].items()
    assert second["write_scopes"] == ["lib"]
    assert "No publishing" in second["exclusions"]
    assert "No deleting files" in second["exclusions"]
    assert second["scenario_ids"] == [LEGACY, ROLLBACK, UTF8]
    assert second["series"]["predicted"] == [UTF8]
    assert second["series"]["unassessed"] == [LEGACY, ROLLBACK]
    assert not second["series"]["requires_acceptance"]
    assert second["series"]["parent_revision"] == parent_goal["revision"]
    assert second["series"]["parent_digest"] == previous["contract_digest"]
    assert second["series"]["parent_goal"] == parent_goal["goal_id"]
    current = goal(repo, json.loads(json.dumps(second)))
    edit = put(
        repo,
        "clarify",
        DELTA.replace("ADDED", "MODIFIED")
        .replace("load the file", "load it")
        .split("#### Scenario: Rollback")[0],
    )
    third = compile_at(repo, "clarify", current, write_scopes=["lib/core"])
    series = third["series"]
    assert series["requires_acceptance"]
    assert series["changes"] == ["export", "unicode", "clarify"]
    assert series["changed"] == [LEGACY]
    assert series["retired"] == [ROLLBACK]
    assert not series["added"]
    assert series["predicted"] == [LEGACY]
    assert series["origins"] == {UTF8: "unicode", LEGACY: "clarify"}
    assert set(third["scenario_ids"]) == {UTF8, LEGACY}
    assert series["previous"][ROLLBACK]["origin"] == "export"
    assert "load the file" in series["previous"][LEGACY]["text"]
    snapshot = contracts.expose_snapshot(third, tmp_path)
    assert (snapshot / SPEC).read_text() == DELTA
    manifest = json.loads((snapshot / "manifest.json").read_text())
    assert manifest["scenarios"] == third["scenarios"]
    assert manifest["series"] == {
        "changes": series["changes"],
        "origins": series["origins"],
    }
    assert "oracle_cmd" not in manifest
    with pytest.raises(ValueError, match="write_forbidden"):
        contracts.check_paths(third, [SPEC])
    edit.write_text(edit.read_text().replace("load it", "skip it"))
    with pytest.raises(ValueError, match="preview_changed"):
        compile_at(
            repo,
            "clarify",
            current,
            write_scopes=["lib/core"],
            expect_digest=third["contract_digest"],
        )


def test_same_capability_only_predicts_priority(repo):
    p = parent(repo, "compat/filenames/utf8")
    put(repo, "unicode", NAMES)
    child = compile_at(repo, "unicode", p)
    assert child["series"]["reasons"] == {
        LEGACY: "same_capability",
        ROLLBACK: "same_capability",
        "compat/filenames/utf8": "direct",
    }
    assert set(child["series"]["predicted"]) == set(child["scenario_ids"])


def test_rename_and_remove_preserve_migrations_and_latest_body(repo):
    p = parent(
        repo,
        RENAME,
        "compat/download/legacy",
        "compat/download/rollback",
        "compat/download/removed",
    )
    put(
        repo,
        "rename",
        """## RENAMED Requirements
- FROM: `### Requirement: Export`
- TO: `### Requirement: Download`
""",
    )
    renamed = compile_at(repo, "rename", p)
    assert set(renamed["scenario_ids"]) == {
        RENAME,
        "compat/download/legacy",
        "compat/download/rollback",
    }
    assert renamed["series"]["retired"] == [LEGACY, ROLLBACK]
    assert renamed["series"]["requires_acceptance"]
    assert "legacy readers" in next(
        r["text"] for r in renamed["scenarios"] if r["id"] == RENAME
    )
    put(
        repo,
        "amend",
        DELTA.replace("ADDED", "MODIFIED")
        .replace("Export", "Download", 1)
        .replace("load the file", "restore newest"),
    )
    updated = compile_at(repo, "amend", goal(repo, renamed))
    assert updated["series"]["changed"] == ["compat/download/legacy"]
    put(
        repo,
        "remove",
        """## REMOVED Requirements
### Requirement: Download
**Reason**: obsolete
""",
    )
    removed = compile_at(repo, "remove", goal(repo, updated))
    assert removed["scenario_ids"] == [RENAME, "compat/download/removed"]
    assert "restore newest" in removed["scenarios"][1]["text"]
    put(repo, "revive", DELTA.replace("Export", "Download", 1))
    with pytest.raises(ValueError, match="duplicate_requirement"):
        compile_at(repo, "revive", goal(repo, removed))


def test_master_is_frozen_and_does_not_supersede_series(repo):
    master = repo / "openspec/specs/compat/spec.md"
    master.parent.mkdir(parents=True)
    master.write_text("## Requirements\n### Requirement: Other\nMUST stay.\n")
    p = parent(repo, "compat/export/removed")
    frozen = master.read_text()
    master.write_text("## Requirements\n### Requirement: Export\nMUST break.\n")
    put(
        repo,
        "retire",
        """## REMOVED Requirements
### Requirement: Export
**Reason**: discontinue
""",
    )
    child = compile_at(repo, "retire", p)
    assert child["sources"]["openspec/specs/compat/spec.md"] == frozen
    assert "legacy readers" in child["scenarios"][0]["text"]
    assert "MUST break" not in child["scenarios"][0]["text"]


def test_mixed_inputs_fail_before_authorization(repo):
    p = parent(repo)
    put(repo, "other", NAMES, "format")
    with pytest.raises(ValueError, match="oracle_missing_assertions:format/"):
        compile_at(repo, "other", p)
    with pytest.raises(ValueError, match="oracle_drift"):
        compile_at(repo, "other", p, target_metric=10)
    with pytest.raises(ValueError, match="scope_exceeded"):
        compile_at(repo, "other", p, write_scopes=["."])
    with pytest.raises(ValueError, match="base_mismatch"):
        compile_at(repo, "other", {**p, "working_sha": "a" * 40})
    with pytest.raises(ValueError, match="repository_mismatch"):
        compile_at(repo, "other", {**p, "repo_root": str(repo.parent)})
    with pytest.raises(ValueError, match="duplicate_change"):
        compile_at(repo, "export", p)
    put(repo, "collide", DELTA.replace("Export", "EXPORT"))
    with pytest.raises(ValueError, match="duplicate_requirement"):
        compile_at(repo, "collide", p)
    p["contract"]["scenarios"].pop()
    with pytest.raises(ValueError, match="snapshot_corrupt"):
        compile_at(repo, "other", p)


def test_immutable_judge_and_parent_objects(repo):
    p = parent(repo, UTF8)
    put(repo, "unicode", NAMES, "format")
    child = compile_at(repo, "unicode", p)
    child["scenarios"][0]["text"] = "untrusted"
    contracts.validate_contract(p["contract"])
    (repo / "judge.py").write_text("raise SystemExit(1)")
    git(repo, "commit", "-am", "drift on other branch")
    # Resolving a floating branch must not silently pick a new judge or baseline.
    with pytest.raises(ValueError, match="base_mismatch"):
        compile_at(repo, "unicode", p)
    assert compile_at(repo, "unicode", p, base_branch=p["working_sha"])["series"]
    new_sha = git(repo, "rev-parse", "HEAD")
    with pytest.raises(ValueError, match="oracle_drift"):
        compile_at(repo, "unicode", {**p, "working_sha": new_sha})


def test_closed_requirement_cannot_be_reintroduced_by_rename(repo):
    p = parent(repo, "compat/export/removed", "compat/filenames/utf8")
    put(repo, "filenames", NAMES)
    other = compile_at(repo, "filenames", p)
    put(repo, "deprecate", "## REMOVED Requirements\n### Requirement: Export\n")
    retired = compile_at(repo, "deprecate", goal(repo, other))
    put(repo, "rename", "## RENAMED Requirements\nFROM: Filenames\nTO: Export\n")
    with pytest.raises(ValueError, match="duplicate_requirement"):
        compile_at(repo, "rename", goal(repo, retired))


def test_migration_label_collision_rejected(repo):
    (repo / SPEC).write_text(DELTA.replace("Rollback", "Removed"))
    p = parent(repo, "compat/export/removed")
    put(repo, "deprecate", "## REMOVED Requirements\n### Requirement: Export\n")
    with pytest.raises(ValueError, match="migration_id_collision"):
        compile_at(repo, "deprecate", p)


def test_intro_edits_affect_all_scenarios_and_frozen_absence_of_master(repo):
    p = parent(repo)
    master = repo / "openspec/specs/compat/spec.md"
    master.parent.mkdir(parents=True)
    master.write_text("## Requirements\n### Requirement: Other\nMUST stay.\n")
    update = DELTA.replace("ADDED", "MODIFIED").replace("legacy readers", "new readers")
    put(repo, "clarify", update)
    child = compile_at(repo, "clarify", p)
    assert child["series"]["changed"] == [LEGACY, ROLLBACK]
    assert "openspec/specs/compat/spec.md" not in child["sources"]
    put(repo, "unknown", update.replace("Export", "Other"))
    with pytest.raises(ValueError, match="unknown_requirement"):
        compile_at(repo, "unknown", p)
    put(repo, "case", NAMES, "Compat")
    with pytest.raises(ValueError, match="ambiguous_capability"):
        compile_at(repo, "case", p)


def test_sqlite_real_metric_preserves_json_number_identity(repo):
    first = compile_at(repo, "export", target_metric=30)
    put(repo, "clarify", DELTA.replace("ADDED", "MODIFIED"))
    child = compile_at(repo, "clarify", goal(repo, first), target_metric=30.0)
    assert child["oracle_digest"] == first["oracle_digest"]
    assert child["series"]["requires_acceptance"]
    with pytest.raises(ValueError, match="oracle_drift"):
        compile_at(repo, "clarify", goal(repo, first), target_metric=30.001)


def test_recompute_from_frozen_delta_after_archive(repo):
    prior = parent(repo, UTF8)
    path = put(repo, "more", NAMES, "format")
    combined = compile_at(repo, "more", prior)
    path.unlink()
    contracts.validate_composition(prior, combined)
    bad = copy.deepcopy(combined)
    bad["scenarios"].pop(0)
    bad["scenario_ids"].pop(0)
    bad["contract_digest"] = contracts.digest(
        {k: v for k, v in bad.items() if k != "contract_digest"}
    )
    contracts.validate_contract(bad)
    with pytest.raises(ValueError, match="composition_mismatch"):
        contracts.validate_composition(prior, bad)
    with pytest.raises(ValueError, match="duplicate_requirement"):
        contracts._compose(prior, "collide", [prior["contract"]["scenarios"][0]])
