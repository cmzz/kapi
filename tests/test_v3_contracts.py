"""Real disposable repositories + subprocess checks for the 3.2 acceptance protocol."""

import copy
import hashlib
import json
import subprocess
from pathlib import Path

import pytest

from kapi.v3 import contracts, oracle


SPEC = "openspec/changes/export/specs/compat/spec.md"
DELTA = """## ADDED Requirements
### Requirement: Export

Exports MUST support legacy readers and rollback.

#### Scenario: Legacy
- **WHEN** a legacy file exists
- **THEN** load the file

#### Scenario: Rollback
- **WHEN** rolling back
- **THEN** legacy values are restored
"""

SCRIPT = """import json, os
from pathlib import Path

request = json.loads(Path(os.environ["KAPI_ORACLE_INPUT"]).read_text())
out = Path(os.environ["KAPI_ORACLE_OUT"])
scope = os.environ["KAPI_ORACLE_SCOPE"]
assert scope == request["scope"]
assert Path(os.environ["KAPI_ORACLE_SPEC"], "manifest.json").is_file()
supported = ["compat/export/legacy", "compat/export/rollback"]
if scope == "describe":
    assert Path("score").read_text() == "10"
    out.write_text(json.dumps({"version": 2, "scenario_ids": supported}))
    raise SystemExit(0)
metric = float(Path("score").read_text())
checks = []
for i, label in enumerate(request["scenario_ids"]):
    valid = label == supported[0] or metric >= 30
    artifact = out.parent / f"evidence-{i}.txt"
    artifact.write_text(f"{label} verified={valid}")
    checks.append({"id":label, "passed":valid, "evidence":artifact.name})
payload = {"version":2, "metric":metric, "checks":checks,
           "passed":scope != "baseline" and all(c["passed"] for c in checks)}
# TEST_BODY
out.write_text(json.dumps(payload))
"""


def git(repo, *args):
    return subprocess.check_output(
        ["git", "-C", str(repo), "-c", "commit.gpgsign=false", *args], text=True
    ).strip()


@pytest.fixture()
def repo(tmp_path: Path):
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-b", "main")
    git(root, "config", "user.email", "test@example.com")
    git(root, "config", "user.name", "Test")
    (root / "judge.py").write_text(SCRIPT)
    (root / "score").write_text("10")
    git(root, "add", ".")
    git(root, "commit", "-m", "initial")
    path = root / SPEC
    path.parent.mkdir(parents=True)
    path.write_text(DELTA)
    (root / "openspec/changes/export/proposal.md").write_text(
        "## Non-Goals\n\nNo publishing\n\n## Impact\n\nnone"
    )
    return root


def preview(repo, **kwargs):
    return contracts.compile_contract(
        repo,
        "export",
        oracle_cmd="python3 judge.py",
        protected_paths=["judge.py"],
        target_metric=30,
        **kwargs,
    )


def clean_copy(repo, tmp_path):
    dest = tmp_path / "new checkout"
    git(repo, "clone", "--quiet", "--shared", str(repo), str(dest))
    return dest


def verify(clean, contract, **kw):
    return oracle.run_oracle(
        worktree=clean, contract=contract, oracle_cmd="python3 judge.py", **kw
    )


def test_preview_binds_dirty_specs_only_and_survives_checkout_change(repo, tmp_path):
    (repo / "score").write_text("22")
    (repo / "judge.py").write_text("raise SystemExit(1)")
    (repo / "openspec/changes/export/notes.txt").write_text("not in scope")
    contract = preview(repo)
    assert contract["uncommitted"] == ["openspec/changes/export/proposal.md", SPEC]
    assert contract["exclusions"] == "No publishing"
    assert contract["protected_hashes"] == {
        "judge.py": hashlib.sha256(SCRIPT.encode()).hexdigest()
    }
    assert preview(repo, expect_digest=contract["contract_digest"]) == contract
    (repo / SPEC).write_text(
        DELTA.replace("file exists", "file exists in cold storage")
    )
    with pytest.raises(ValueError, match="preview_changed"):
        preview(repo, expect_digest=contract["contract_digest"])
    clean = clean_copy(repo, tmp_path)
    assert (clean / "score").read_text() == "10"
    snapshot = contracts.expose_snapshot(contract, clean)
    assert (snapshot / SPEC).read_text() == DELTA
    assert not (snapshot / "openspec/changes/export/notes.txt").exists()
    assert "protected_hashes" not in (snapshot / "manifest.json").read_text()
    assert not git(clean, "status", "--porcelain")
    (snapshot / SPEC).chmod(0o644)
    (snapshot / SPEC).write_text("wrong")
    contracts.expose_snapshot(contract, clean)
    assert (snapshot / SPEC).read_text() == DELTA
    contracts.remove_snapshot(contract, clean)
    assert not snapshot.exists()
    contract["sources"][SPEC] = "wrong"
    with pytest.raises(ValueError, match="corrupt"):
        contracts.expose_snapshot(contract, clean)


@pytest.mark.parametrize(
    ("delta", "reason"),
    [
        ("", "missing_delta"),
        (DELTA.replace("Rollback", "Legacy"), "duplicate_scenario"),
        (
            DELTA.replace("Rollback", "Unmapped"),
            "missing_assertions:compat/export/unmapped",
        ),
        (DELTA.replace("#### Scenario: Legacy", "### Scenario: Legacy"), "bad_heading"),
        (DELTA.split("####")[0], "missing_scenarios"),
        (DELTA.replace("ADDED", "MODIFIED"), "unknown_requirement"),
    ],
)
def test_invalid_contract_is_never_silently_downgraded(repo, delta, reason):
    (repo / SPEC).write_text(delta)
    with pytest.raises(ValueError, match=reason):
        preview(repo)


def test_old_semantics_of_removed_and_renamed_requirements(repo):
    old = repo / "openspec/specs/compat/spec.md"
    old.parent.mkdir(parents=True)
    old.write_text("""## Requirements
### Requirement: Delete
This old behavior MUST be removed.

### Requirement: Original
The interface MUST keep compatibility.
""")
    (repo / SPEC).write_text("""## REMOVED Requirements
### Requirement: Delete
**Reason**: unused

## RENAMED Requirements
- FROM: `### Requirement: Original`
- TO: `### Requirement: New`
""")
    (repo / "judge.py").write_text(
        SCRIPT.replace("compat/export/legacy", "compat/delete/removed").replace(
            "compat/export/rollback", "compat/original/renamed-to-new"
        )
    )
    git(repo, "commit", "-am", "support deltas")
    contract = preview(repo)
    assert contract["scenario_ids"] == [
        "compat/delete/removed",
        "compat/original/renamed-to-new",
    ]
    assert "old behavior" in contract["scenarios"][0]["text"]
    assert "keep compatibility" in contract["scenarios"][1]["text"]


def test_authorized_paths_and_protected_files(repo):
    read_only = preview(repo)
    with pytest.raises(ValueError, match="write_forbidden"):
        contracts.check_paths(read_only, ["score"])
    writable = preview(repo, write_scopes=["score", "lib/"])
    contracts.check_paths(writable, ["lib/x/y"], ["lib/x"])
    for bad in ("lib/../../judge.py", "/etc", "lib-other", "lib/y", ".git/index"):
        with pytest.raises(ValueError):
            contracts.check_paths(writable, [bad], ["lib/x"])
    with pytest.raises(ValueError, match="scope_exceeded"):
        contracts.validate_scopes(writable, ["."])
    broad = preview(repo, write_scopes=["."])
    for path in ("JUDGE.py", SPEC, ".kapi-spec/manifest.json", "src/kapi/store.py"):
        with pytest.raises(ValueError, match="write_forbidden"):
            contracts.check_paths(broad, [path])


def test_distinct_baseline_stage_final_and_recovery(repo, tmp_path):
    c = preview(repo, write_scopes=["score"])
    wt = clean_copy(repo, tmp_path)
    baseline = verify(wt, c, scope="baseline")
    assert (
        not baseline.passed and baseline.exit_code == 0 and baseline.metric_value == 10
    )
    oracle.validate_receipt(
        c, baseline.to_dict(), scope="baseline", candidate_commit=c["base_sha"]
    )
    stage_ids = c["scenario_ids"][:1]
    stage = verify(wt, c, scope="stage", scenario_ids=stage_ids)
    assert stage.passed and len(stage.checks) == 1
    oracle.validate_receipt(
        c,
        stage.to_dict(),
        scope="stage",
        candidate_commit=c["base_sha"],
        scenario_ids=stage_ids,
    )
    with pytest.raises(ValueError, match="binding_mismatch"):
        oracle.validate_receipt(
            c, stage.to_dict(), scope="final", candidate_commit=c["base_sha"]
        )
    final = verify(wt, c, scope="final", scenario_ids=stage_ids)
    assert not final.passed and len(final.checks) == 2
    assert final.checks[1]["passed"] is False
    (wt / "score").write_text("30")
    git(
        wt,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.com",
        "commit",
        "-am",
        "satisfy",
    )
    sha = git(wt, "rev-parse", "HEAD")
    assert not verify(wt, c, scope="baseline").passed
    assert not verify(wt, c, scope="final", candidate_commit=c["base_sha"]).passed
    passed = verify(wt, c, scope="final", candidate_commit=sha)
    assert (
        passed.passed and passed.metric_value == 30 and passed.candidate_commit == sha
    )
    rec = json.loads(json.dumps(passed.to_dict()))
    assert oracle.OracleReceipt.from_dict(rec).to_dict() == rec
    oracle.validate_receipt(c, rec, scope="final", candidate_commit=sha)
    for field in (
        "candidate_commit",
        "input_digest",
        "oracle_digest",
        "contract_digest",
        "oracle_cmd",
    ):
        with pytest.raises(ValueError, match="binding_mismatch"):
            oracle.validate_receipt(
                c, {**rec, field: "other"}, scope="final", candidate_commit=sha
            )
    altered = copy.deepcopy(rec)
    altered["checks"][0]["content"] += " changed"
    with pytest.raises(ValueError, match="evidence_mismatch"):
        oracle.validate_receipt(c, altered, scope="final", candidate_commit=sha)
    with pytest.raises(ValueError, match="result_mismatch"):
        oracle.validate_receipt(
            c, {**rec, "metric_value": 42}, scope="final", candidate_commit=sha
        )


@pytest.mark.parametrize(
    ("edit", "reason"),
    [
        ("payload.pop('version')", "v2_required"),
        ("payload['passed']='true'", "passed_invalid"),
        ("payload['metric']=float('nan')", "metric_non_finite"),
        ("payload.pop('metric')", "missing_metric"),
        ("checks.append(checks[0])", "duplicate_check"),
        ("checks[0]['id']='unknown'", "coverage_mismatch"),
        ("checks.pop()", "coverage_mismatch"),
        ("payload['passed']=True", "inconsistent_verdict"),
        ("checks[0]['passed']=1", "invalid_check"),
        ("checks[0]['evidence']='../other'", "invalid_artifact_path"),
        ("artifact.unlink()", "invalid_artifact_path"),
        (
            "artifact.unlink(); artifact.symlink_to(Path.cwd()/'score')",
            "invalid_artifact_path",
        ),
        ("artifact.write_text('x'*65537)", "artifact_too_large"),
        ("Path('score').write_text('99')", "tampering_post_run"),
    ],
)
def test_v2_receipts_fail_closed(repo, tmp_path, edit, reason):
    (repo / "judge.py").write_text(SCRIPT.replace("# TEST_BODY", edit))
    git(repo, "commit", "-am", "exercise malformed receipt")
    c = preview(repo)
    wt = clean_copy(repo, tmp_path)
    rec = verify(wt, c, scope="final")
    assert not rec.passed and rec.exit_code != 0
    assert reason in rec.rejection_reason


def test_v2_redacts_evidence_before_persistence(repo, tmp_path):
    (repo / "judge.py").write_text(
        SCRIPT.replace("# TEST_BODY", "artifact.write_text('password=sensitive')")
    )
    git(repo, "commit", "-am", "sensitive artifact")
    c = preview(repo)
    rec = verify(
        clean_copy(repo, tmp_path), c, scope="stage", scenario_ids=c["scenario_ids"][:1]
    )
    assert rec.passed
    assert "sensitive" not in json.dumps(rec.to_dict())
    assert "[redacted]" in rec.checks[0]["content"]


def _claim(key: str, quote: str) -> dict:
    return {
        "id": key,
        "statement": "verified",
        "source_url": "oracle://result",
        "source_excerpt": quote,
        "evidence_strength": "strong",
        "challenge_status": "upheld",
    }


def _five_scenario_contract(repo):
    ids = [f"compat/export/s{i}" for i in range(5)]
    (repo / SPEC).write_text(
        "## ADDED Requirements\n### Requirement: Export\nExport MUST pass.\n"
        + "".join(
            f"#### Scenario: S{i}\n- **WHEN** exporting\n- **THEN** restore {i}\n"
            for i in range(5)
        )
    )
    (repo / "judge.py").write_text(
        SCRIPT.replace(
            '["compat/export/legacy", "compat/export/rollback"]', repr(ids)
        ).replace(
            'f"{label} verified={valid}"', 'f"{label} verified={valid} delta=+15.0"'
        )
    )
    git(repo, "commit", "-am", "judge five requirements")
    return preview(repo, write_scopes=["score"], verifier_review_mode="always"), ids


def _review_setup(repo, tmp_path):
    from kapi.v3.store import KapiStore

    c, ids = _five_scenario_contract(repo)
    wt = clean_copy(repo, tmp_path)
    (wt / "score").write_text("30")
    git(
        wt,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.com",
        "commit",
        "-am",
        "reach target",
    )
    rec = verify(wt, c, scope="stage", scenario_ids=ids)
    assert rec.passed
    store = KapiStore(tmp_path / "reviews.db")
    gid = store.create_goal(
        title="Group review",
        objective="时间" * 600 + "回滚",
        repo_root=wt,
        contract=c,
        target_metric=30,
        oracle_cmd=c["oracle_cmd"],
        protected_paths=c["protected_paths"],
        verifier_review_mode="always",
        verifier_profile="qwen",
    )["goal_id"]
    task = store.add_task(
        gid,
        task_key="first",
        subject="prove five",
        description="export",
        scenario_ids=ids,
    )
    store.start(gid, store.plan_digest(gid), "start")
    attempt = store.reserve_attempt(
        goal_id=gid,
        task_id=task["task_id"],
        provider="deepseek",
        model="deepseek-chat",
        estimated_max_usd=0.05,
        base_commit=c["base_sha"],
        generator_vendor="deepseek",
    )
    aid = attempt["attempt_id"]
    store.record_attempt_committed(
        attempt_id=aid,
        lease_token=attempt["lease_token"],
        candidate_commit=rec.candidate_commit,
        artifact_hash="h",
        actual_usd=0.01,
    )
    token = store.claim_attempt_for_verification(aid)
    store.record_oracle_receipt(
        attempt_id=aid, verify_token=token, receipt=rec.to_dict()
    )
    return store, gid, aid, token, wt, ids


def _approve(store, gid, aid, token, wt, claims):
    from kapi.v3 import daemon, router

    def dispatch(
        profile, prompt, cwd, enable_tools=True, max_budget_usd=None, **kwargs
    ):
        assert "回滚" in prompt and not enable_tools
        assert "compat/export/s4" in prompt
        return router.ExecutionResult(
            ok=True,
            output=json.dumps(
                {"verdict": "approve", "reason": "confirmed", "claims": claims}
            ),
            exit_code=0,
            provider=profile.name,
            model=profile.model,
            actual_usd=0.001,
        )

    attempt = store.get_attempt(aid)
    return daemon._run_independent_evidence_review(
        store=store,
        goal=store.get_goal(gid),
        ver_profile=router.resolve_profile("qwen"),
        attempt=attempt,
        cand_sha=attempt["candidate_commit"],
        receipt=oracle.OracleReceipt.from_dict(attempt["oracle_receipt"]),
        repo_root=wt,
        dispatch_fn=dispatch,
        verify_token=token,
    )


def test_grouped_review_persists_progress_and_bounded_repair(repo, tmp_path):
    from kapi.v3.store import KapiStore

    store, gid, aid, token, wt, ids = _review_setup(repo, tmp_path)
    claims = [_claim(key, f"{key} verified=True") for key in ids]
    status, reason, _ = _approve(store, gid, aid, token, wt, claims[:4])
    assert (status, reason) == ("defer", "verifier_next_group")
    store = KapiStore(tmp_path / "reviews.db")
    attempt = store.get_attempt(aid)
    assert set(attempt["review_groups"]["approved"]) == set(ids[:4])
    assert attempt["evidence_review"]["status"] != "approve"
    token = store.claim_verifying_review_lease(aid)
    status, reason, _ = _approve(store, gid, aid, token, wt, [_claim(ids[4], "+15.0")])
    assert (status, reason) == ("defer", "verifier_short_claim_excerpt")
    assert store.get_attempt(aid)["review_groups"]["retried"] == ids[4:]
    token = store.claim_verifying_review_lease(aid)
    status, _, meta = _approve(store, gid, aid, token, wt, claims[4:])
    assert status == "approve"
    assert set(meta["groups"]["approved"]) == set(ids)
    assert store.get_budget_snapshot(gid).total_committed_usd == pytest.approx(0.013)


def test_missing_id_twice_preserves_candidate(repo, tmp_path):
    store, gid, aid, token, wt, ids = _review_setup(repo, tmp_path)
    claims = [_claim(ids[0], f"{ids[0]} verified=True")]
    status, _, meta = _approve(store, gid, aid, token, wt, claims)
    assert status == "defer" and meta["missing_ids"] == ids[1:4]
    token = store.claim_verifying_review_lease(aid)
    status, _, meta = _approve(store, gid, aid, token, wt, claims)
    assert status == "defer" and meta["needs_human"]
    assert store.get_goal(gid)["phase"] == "needs_human"
    assert store.get_attempt(aid)["status"] == "verifying"
    assert store.get_attempt(aid)["oracle_receipt"]["passed"]


def test_cross_id_quote_is_not_evidence(repo, tmp_path):
    store, gid, aid, token, wt, ids = _review_setup(repo, tmp_path)
    status, reason, _ = _approve(
        store, gid, aid, token, wt, [_claim(ids[1], f"{ids[0]} verified=True")]
    )
    assert status == "reject"
    assert reason == f"verifier_ungrounded_claim_excerpt:{ids[1]}"


def test_reject_unprotected_judge(repo):
    with pytest.raises(ValueError, match="unprotected_oracle_entrypoint"):
        contracts.compile_contract(
            repo, "export", oracle_cmd="python3 judge.py", protected_paths=["score"]
        )


def test_fenced_examples_do_not_create_or_hide_scenarios(repo):
    (repo / SPEC).write_text(
        DELTA + "\n```markdown\n#### Scenario: example\ncontent\n```\n"
    )
    c = preview(repo)
    assert c["scenario_ids"] == ["compat/export/legacy", "compat/export/rollback"]
    assert "MUST support" in c["scenarios"][0]["text"]
    assert "#### Scenario: example" in c["scenarios"][1]["text"]


def test_final_cannot_launder_changes_from_before_this_attempt(repo, tmp_path):
    contract = preview(repo, write_scopes=["score"])
    wt = clean_copy(repo, tmp_path)
    (wt / "unexpected").write_text("out of scope")
    git(wt, "add", "unexpected")
    git(
        wt,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.com",
        "commit",
        "-m",
        "bad checkpoint",
    )
    rec = verify(wt, contract, scope="final", base_commit=git(wt, "rev-parse", "HEAD"))
    assert not rec.passed and rec.tamper_violations == [
        "contract_write_forbidden:unexpected"
    ]


def test_partial_quotes_and_alternating_omissions_never_approve(repo, tmp_path):
    store, gid, aid, token, wt, ids = _review_setup(repo, tmp_path)
    claims = [_claim(key, f"{key} verified=True") for key in ids[:4]]
    status, _, meta = _approve(store, gid, aid, token, wt, claims[1:])
    assert status == "defer" and meta["missing_ids"] == ids[:1]
    token = store.claim_verifying_review_lease(aid)
    claims[-1]["challenge_status"] = "partially-upheld"
    status, _, meta = _approve(store, gid, aid, token, wt, claims)
    assert status == "defer" and meta["missing_ids"] == ids[3:4] and meta["needs_human"]
    assert store.get_attempt(aid)["review_groups"]["approved"] == {}


def test_unreviewable_group_never_loses_evidence(repo, tmp_path, monkeypatch):
    from kapi.v3 import evidence

    store, gid, aid, token, wt, ids = _review_setup(repo, tmp_path)
    monkeypatch.setattr(evidence, "_MAX_INPUT", 1024)
    status, reason, _ = _approve(store, gid, aid, token, wt, [])
    assert status == "defer" and reason == "verifier_group_exceeds_context:" + ids[0]
    assert store.get_attempt(aid)["oracle_receipt"]["passed"]
    assert store.get_goal(gid)["phase"] == "needs_human"
    assert store.get_budget_snapshot(gid).total_committed_usd == pytest.approx(0.01)


def test_real_judge_reviews_one_commit_across_restarts(repo, tmp_path):
    """A new process can finish pending groups without rerunning the writer."""
    from kapi.v3 import daemon, router
    from kapi.v3.store import KapiStore

    contract, ids = _five_scenario_contract(repo)
    db = tmp_path / "integration.db"
    store = KapiStore(db)
    gid = store.create_goal(
        title="Group review",
        objective="Verify each scenario",
        repo_root=repo,
        contract=contract,
        target_metric=30,
        oracle_cmd=contract["oracle_cmd"],
        max_rounds=1,
        protected_paths=contract["protected_paths"],
        verifier_review_mode="always",
        verifier_profile="qwen",
    )["goal_id"]
    store.add_task(
        gid,
        task_key="first",
        subject="prove five",
        description="export",
        scenario_ids=ids,
    )
    store.start(gid, store.plan_digest(gid), "start")
    calls = []

    def dispatch(
        profile, prompt, cwd, enable_tools=True, max_budget_usd=None, **kwargs
    ):
        if profile.name == "qwen":
            assert not enable_tools
            group = [
                line[4:] for line in prompt.splitlines() if line.startswith("ID: ")
            ]
            calls.append(group)
            result = json.dumps(
                {
                    "verdict": "approve",
                    "reason": "confirmed",
                    "claims": [_claim(key, f"{key} verified=True") for key in group],
                }
            )
        else:
            calls.append("writer")
            assert (Path(cwd) / ".kapi-spec" / SPEC).is_file()
            (Path(cwd) / "score").write_text("30")
            result = "done"
        return router.ExecutionResult(
            ok=True,
            output=result,
            exit_code=0,
            provider=profile.name,
            model=profile.model,
            actual_usd=0.001,
        )

    ticks = []
    for _ in range(6):
        store = KapiStore(db)
        ticks.append(
            daemon.run_tick(
                store, gid, dispatch_fn=dispatch, worktree_base=tmp_path / "work"
            )
        )
        if store.get_goal(gid)["phase"] == "verified":
            break
    assert store.get_goal(gid)["phase"] == "verified", (ticks, calls)
    assert calls == ["writer", ids[:4], ids[4:], ids[:4], ids[4:]]
    assert (repo / "score").read_text() == "10"
