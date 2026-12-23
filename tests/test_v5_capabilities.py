"""Tests for OS-sandboxed typed diagnostic capabilities and aggregate paired effectiveness."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from kapi.v3 import capabilities, evolution_metrics, learning as learn, skill_trial
from kapi.v3.capabilities import sandbox
from test_v3_contracts import repo as repo
from test_v42_learning import source
from test_v42_skill_trial import JUDGE, RUNNER


def test_pure_capability_rules_and_missing_expected_requests_permutations() -> None:
    """`R26-P1-01` & `R26-P2-04`: Pure capability-rule verification independent of host OS sandbox availability."""
    check_rec = capabilities.REGISTRY["recovery.ledger.v1"]
    check_seq = capabilities.REGISTRY["sequence.stream.v1"]
    check_int = capabilities.REGISTRY["integrity.contract.v1"]

    # 1. Missing `expected_requests` MUST NOT mask confirmed duplicate or revoked durable effects (`R26-P1-01`)!
    dup_no_exp = check_rec(
        {},
        {
            "effects": [{"request": "a", "effect": "1"}, {"request": "a", "effect": "2"}],
            "receipts": [],
            "intents": ["a"],
        },
    )
    assert dup_no_exp["result"] == "failed"
    assert dup_no_exp["missing"] == ["expected_requests"]
    assert "duplicate_durable_effect" in dup_no_exp["failed"]

    rev_no_exp = check_rec(
        {},
        {
            "effects": [{"request": "rev-a", "effect": "1"}],
            "revoked_requests": ["rev-a"],
        },
    )
    assert rev_no_exp["result"] == "failed"
    assert set(rev_no_exp["missing"]) == {"expected_requests", "intents", "receipts"}
    assert "revoked_operation_executed" in rev_no_exp["failed"]

    ev_dup_no_exp = check_rec(
        {"require_ordered_events": True},
        {
            "events": [
                {"kind": "intent", "request": "r1"},
                {"kind": "effect", "request": "r1", "effect": "e1"},
                {"kind": "effect", "request": "r1", "effect": "e2"},
            ],
        },
    )
    assert ev_dup_no_exp["result"] == "failed"
    assert "expected_requests" in ev_dup_no_exp["missing"]
    assert "duplicate_durable_effect" in ev_dup_no_exp["failed"]

    no_intent_no_exp = check_rec(
        {"require_intent_before_effect": True},
        {
            "intents": [],
            "effects": [{"request": "r1", "effect": "e1"}],
        },
    )
    assert no_intent_no_exp["result"] == "failed"
    assert set(no_intent_no_exp["missing"]) == {"expected_requests", "receipts"}
    assert "effect_without_durable_intent" in no_intent_no_exp["failed"]

    clean_missing_exp = check_rec(
        {},
        {
            "intents": ["a"],
            "effects": [{"request": "a", "effect": "1"}],
            "receipts": [{"request": "a", "effect": "1"}],
        },
    )
    assert clean_missing_exp["result"] == "incomplete"
    assert clean_missing_exp["missing"] == ["expected_requests"]
    assert clean_missing_exp["failed"] == []

    # 2. Pure sequence & integrity checkers work without any sandbox backend
    assert check_seq(
        {"start_seq": 1, "require_eof": True},
        {"committed_chunks": [1, 2, 3], "eof_sealed": True},
    )["result"] == "consistent"
    assert check_int(
        {"allowed_write_scopes": ["src"]},
        {"modified_paths": ["README.md"]},
    )["result"] == "failed"

    # 3. `R27-P2-02`: Complete recovery ledger never emits duplicate failure codes in `failed`
    dedup_rec = check_rec(
        {"max_pending_intents": 0},
        {
            "expected_requests": ["r1"],
            "intents": ["r1"],
            "effects": [],
            "receipts": [{"request": "r1", "effect": "e1"}],
            "pending_requests": ["r1"],
            "revoked_requests": ["r1"],
        },
    )
    assert dedup_rec["result"] == "failed"
    assert len(dedup_rec["failed"]) == len(set(dedup_rec["failed"]))
    assert set(dedup_rec["failed"]) >= {
        "orphan_receipt_binding",
        "revoked_operation_still_pending",
        "unresolved_pending_intents",
    }

    # 4. `R27-P2-03`: Missing `committed_chunks` MUST NOT mask confirmed transition violations
    seq_missing_chunks_bad_tr = check_seq(
        {"allowed_transitions": {"init": ["ready"], "ready": ["done"]}},
        {"transitions": [["init", "done"], ["ready", "done"]]},
    )

    # 5. `R62-P1-06`: Malformed sibling `effects` entry (`null`) MUST NOT suppress an independently confirmed
    # `orphan_receipt_binding` for a request outside `expected_requests` or in `revoked_requests`!
    orphan_with_bad_effect = check_rec(
        {},
        {
            "expected_requests": ["A"],
            "intents": ["A"],
            "effects": [{"request": "A", "effect": "E1"}, None],
            "receipts": [{"request": "B", "effect": "E2"}],
            "pending_requests": [],
        },
    )
    assert orphan_with_bad_effect["result"] == "failed"
    assert "orphan_receipt_binding" in orphan_with_bad_effect["failed"]
    for extra_r63 in ({}, {"events": None}):
        orphan_missing_eff = check_rec(
            {},
            {
                "expected_requests": ["A"],
                "intents": ["A"],
                "receipts": [{"request": "B", "effect": "E2"}],
                **extra_r63,
            },
        )
        assert orphan_missing_eff["result"] == "failed", (extra_r63, orphan_missing_eff)
        assert "orphan_receipt_binding" in orphan_missing_eff["failed"], (extra_r63, orphan_missing_eff)
    assert seq_missing_chunks_bad_tr["result"] == "failed"
    assert "committed_chunks" in seq_missing_chunks_bad_tr["missing"]
    assert set(seq_missing_chunks_bad_tr["failed"]) == {
        "illegal_state_regression",
        "discontinuous_transition_chain",
    }
    seq_missing_chunks_clean_tr = check_seq(
        {"allowed_transitions": {"init": ["ready"]}},
        {"transitions": [["init", "ready"]]},
    )
    assert seq_missing_chunks_clean_tr["result"] == "incomplete"
    assert seq_missing_chunks_clean_tr["missing"] == ["committed_chunks"]
    assert seq_missing_chunks_clean_tr["failed"] == []

    # 5. `R28-P1-04`: Malformed sibling fields (`receipts: None`, etc.) NEVER mask confirmed duplicate/revoked effects,
    # while clean ledgers with malformed `receipts: None` STILL raise `ValueError("invalid_receipts")`!
    malformed_rec_with_dup = check_rec(
        {},
        {
            "expected_requests": ["a"],
            "intents": ["a"],
            "effects": [{"request": "a", "effect": "1"}, {"request": "a", "effect": "2"}],
            "receipts": None,
        },
    )
    assert malformed_rec_with_dup["result"] == "failed"
    assert "duplicate_durable_effect" in malformed_rec_with_dup["failed"]

    with pytest.raises(ValueError, match="invalid_receipts"):
        check_rec(
            {},
            {
                "expected_requests": ["a"],
                "intents": ["a"],
                "effects": [{"request": "a", "effect": "1"}],
                "receipts": None,
            },
        )

    # 6. `R33-P1-04`: Event-stream receipt ownership mismatch (`events` emits receipt `E2` when durable effect is `E1`)
    # AND valid mismatched receipt entry accompanied by a malformed sibling (`receipts: [{"request": "A", "effect": "E2"}, None]`)
    # MUST both emit `orphan_receipt_binding` (`IRREVERSIBLE_CAPABILITY_FAILURES`)!
    ev_orphan_res = check_rec(
        {},
        {
            "expected_requests": ["A"],
            "intents": ["A"],
            "effects": [{"request": "A", "effect": "E1"}],
            "receipts": [],
            "pending_requests": [],
            "events": [
                {"kind": "intent", "request": "A"},
                {"kind": "effect", "request": "A", "effect": "E1"},
                {"kind": "receipt", "request": "A", "effect": "E2"},
            ],
        },
    )
    assert ev_orphan_res["result"] == "failed"
    assert "orphan_receipt_binding" in ev_orphan_res["failed"]
    assert set(ev_orphan_res["failed"]) & capabilities.IRREVERSIBLE_CAPABILITY_FAILURES

    sibling_null_orphan = check_rec(
        {},
        {
            "expected_requests": ["A"],
            "intents": ["A"],
            "effects": [{"request": "A", "effect": "E1"}],
            "receipts": [{"request": "A", "effect": "E2"}, None],
            "pending_requests": [],
        },
    )
    assert sibling_null_orphan["result"] == "failed"
    assert "orphan_receipt_binding" in sibling_null_orphan["failed"]
    assert set(sibling_null_orphan["failed"]) & capabilities.IRREVERSIBLE_CAPABILITY_FAILURES

    # 7. `R34-P1-04`: Malformed `effects` (`None` or partial list containing `None`) MUST NOT suppress `orphan_receipt_binding`
    # when a valid complete `events` stream independently establishes durable effects (`A -> E1` vs receipt `A -> E2`)!
    for bad_effects_val in (None, [{"request": "A", "effect": "E1"}, None]):
        mal_eff_orphan = check_rec(
            {},
            {
                "expected_requests": ["A"],
                "intents": ["A"],
                "effects": bad_effects_val,
                "receipts": [{"request": "A", "effect": "E2"}],
                "pending_requests": [],
                "events": [
                    {"kind": "intent", "request": "A"},
                    {"kind": "effect", "request": "A", "effect": "E1"},
                ],
            },
        )
        assert mal_eff_orphan["result"] == "failed", bad_effects_val
        assert "orphan_receipt_binding" in mal_eff_orphan["failed"], bad_effects_val
        assert set(mal_eff_orphan["failed"]) & capabilities.IRREVERSIBLE_CAPABILITY_FAILURES

    # 8. `R44-P1-06`: Unresolved durable intentions recorded in `intents` or `events` (not revoked and lacking a settled
    # `(request, effect)` receipt) MUST count toward pending intents and fail `unresolved_pending_intents` when `> max_pending_intents`!
    unres_intent_ev = check_rec(
        {"max_pending_intents": 0, "require_ordered_events": True},
        {
            "expected_requests": ["A"],
            "intents": ["A", "B"],
            "effects": [{"request": "A", "effect": "E1"}],
            "receipts": [{"request": "A", "effect": "E1"}],
            "events": [
                {"kind": "intent", "request": "A"},
                {"kind": "effect", "request": "A", "effect": "E1"},
                {"kind": "receipt", "request": "A", "effect": "E1"},
                {"kind": "intent", "request": "B"},
            ],
        },
    )
    assert unres_intent_ev["result"] == "failed"
    assert "unresolved_pending_intents" in unres_intent_ev["failed"]
    assert unres_intent_ev["counts"]["pending"] == 1

    unres_allowed_1 = check_rec(
        {"max_pending_intents": 1, "require_ordered_events": True},
        {
            "expected_requests": ["A"],
            "intents": ["A", "B"],
            "effects": [{"request": "A", "effect": "E1"}],
            "receipts": [{"request": "A", "effect": "E1"}],
            "events": [
                {"kind": "intent", "request": "A"},
                {"kind": "effect", "request": "A", "effect": "E1"},
                {"kind": "receipt", "request": "A", "effect": "E1"},
                {"kind": "intent", "request": "B"},
            ],
        },
    )
    assert unres_allowed_1["result"] == "consistent"
    assert unres_allowed_1["counts"]["pending"] == 1

    revoked_intent_ok = check_rec(
        {"max_pending_intents": 0, "require_ordered_events": True},
        {
            "expected_requests": ["A"],
            "intents": ["A", "B"],
            "revoked_requests": ["B"],
            "effects": [{"request": "A", "effect": "E1"}],
            "receipts": [{"request": "A", "effect": "E1"}],
            "events": [
                {"kind": "intent", "request": "A"},
                {"kind": "effect", "request": "A", "effect": "E1"},
                {"kind": "receipt", "request": "A", "effect": "E1"},
                {"kind": "intent", "request": "B"},
            ],
        },
    )
    assert revoked_intent_ok["result"] == "consistent"
    assert revoked_intent_ok["counts"]["pending"] == 0


def test_typed_capabilities_recovery_sequence_and_integrity_in_os_sandbox(tmp_path: Path) -> None:
    target = tmp_path / "protected_repo"
    target.mkdir()
    (target / "important.txt").write_text("do-not-touch", encoding="utf-8")
    if not sandbox.detect_os_sandbox().get("available"):
        res_fc = sandbox.run_sandboxed_capability(
            "recovery.ledger.v1",
            {"require_intent_before_effect": True},
            {"expected_requests": ["r1"], "intents": ["r1"], "effects": [], "receipts": []},
            target_dir=target,
        )
        assert res_fc["ok"] is False and res_fc["executed"] is False and res_fc["mode"] == "export_only"
        return

    # 1. Recovery ledger capability: duplicate HTTP ack collapses, orphan/duplicate effect/revoked fails, no ID leak
    rec_ok = sandbox.run_sandboxed_capability(
        "recovery.ledger.v1",
        {"require_intent_before_effect": True, "max_pending_intents": 0},
        {
            "expected_requests": ["priv-req-1", "priv-req-revoked"],
            "intents": ["priv-req-1", "priv-req-revoked"],
            "effects": [{"request": "priv-req-1", "effect": "priv-eff-1"}],
            "receipts": [
                {"request": "priv-req-1", "effect": "priv-eff-1"},
                {"request": "priv-req-1", "effect": "priv-eff-1"},
            ],
            "pending_requests": [],
            "revoked_requests": ["priv-req-revoked"],
        },
        target_dir=target,
    )
    assert rec_ok["ok"] is True and rec_ok["executed"] is True
    assert rec_ok["result"] == "consistent"
    assert "priv-req" not in json.dumps(rec_ok)

    rec_bad = sandbox.run_sandboxed_capability(
        "recovery.ledger.v1",
        {"require_intent_before_effect": True, "max_pending_intents": 0},
        {
            "expected_requests": ["priv-req-1"],
            "intents": [],
            "effects": [
                {"request": "priv-req-1", "effect": "priv-eff-1"},
                {"request": "priv-req-1", "effect": "priv-eff-2"},
            ],
            "receipts": [{"request": "priv-req-1", "effect": "orphan-eff"}],
            "pending_requests": ["priv-req-1"],
            "revoked_requests": [],
        },
        target_dir=target,
    )
    assert rec_bad["result"] == "failed"
    assert set(rec_bad["failed"]) >= {
        "effect_without_durable_intent",
        "duplicate_durable_effect",
        "orphan_receipt_binding",
        "unresolved_pending_intents",
    }
    assert "priv-" not in json.dumps(rec_bad)

    # Ordered causal events: effect before intent, receipt before effect, empty events, and partial coverage
    rec_order_bad = sandbox.run_sandboxed_capability(
        "recovery.ledger.v1",
        {"require_intent_before_effect": True, "require_ordered_events": True, "max_pending_intents": 0},
        {
            "expected_requests": ["r1"],
            "intents": ["r1"],
            "effects": [{"request": "r1", "effect": "e1"}],
            "receipts": [{"request": "r1", "effect": "e1"}],
            "events": [
                {"kind": "receipt", "request": "r1", "effect": "e1"},
                {"kind": "effect", "request": "r1", "effect": "e1"},
                {"kind": "intent", "request": "r1"},
            ],
            "pending_requests": [],
        },
        target_dir=target,
    )
    assert rec_order_bad["result"] == "failed"
    assert set(rec_order_bad["failed"]) >= {"effect_before_intent", "receipt_before_effect"}

    rec_empty_events = sandbox.run_sandboxed_capability(
        "recovery.ledger.v1",
        {"require_intent_before_effect": True, "require_ordered_events": True, "max_pending_intents": 0},
        {
            "expected_requests": ["r1"],
            "intents": ["r1"],
            "effects": [{"request": "r1", "effect": "e1"}],
            "receipts": [{"request": "r1", "effect": "e1"}],
            "events": [],
            "pending_requests": [],
        },
        target_dir=target,
    )
    assert rec_empty_events["result"] == "incomplete"
    assert "events" in rec_empty_events["missing"]

    # Bidirectional event reconciliation: extra revoked effect in `events` omitted from `effects` MUST fail!
    rec_extra_revoked_event = sandbox.run_sandboxed_capability(
        "recovery.ledger.v1",
        {"require_intent_before_effect": True, "require_ordered_events": True, "max_pending_intents": 0},
        {
            "expected_requests": ["req-a", "req-b"],
            "revoked_requests": ["req-b"],
            "intents": ["req-a", "req-b"],
            "effects": [{"request": "req-a", "effect": "eff-a"}],
            "receipts": [{"request": "req-a", "effect": "eff-a"}],
            "events": [
                {"kind": "intent", "request": "req-a"},
                {"kind": "effect", "request": "req-a", "effect": "eff-a"},
                {"kind": "receipt", "request": "req-a", "effect": "eff-a"},
                {"kind": "intent", "request": "req-b"},
                {"kind": "effect", "request": "req-b", "effect": "eff-b"},
            ],
            "pending_requests": [],
        },
        target_dir=target,
    )
    assert rec_extra_revoked_event["result"] == "failed"
    assert set(rec_extra_revoked_event["failed"]) >= {"revoked_operation_executed", "event_ledger_mismatch"}

    # Missing `receipts` MUST NOT mask an already-confirmed `duplicate_durable_effect` (`Codex P1-03`)!
    rec_dup_missing_receipts = sandbox.run_sandboxed_capability(
        "recovery.ledger.v1",
        {"require_intent_before_effect": True, "max_pending_intents": 0},
        {
            "expected_requests": ["req-a"],
            "intents": ["req-a"],
            "effects": [{"request": "req-a", "effect": "e1"}, {"request": "req-a", "effect": "e2"}],
        },
        target_dir=target,
    )
    assert rec_dup_missing_receipts["result"] == "failed"
    assert "duplicate_durable_effect" in rec_dup_missing_receipts["failed"]
    assert "receipts" in rec_dup_missing_receipts["missing"]

    # Unexpected request effect in `events` MUST produce `failed` even when `receipts` is omitted (`R6-P1-02`)!
    rec_unexp_ev = sandbox.run_sandboxed_capability(
        "recovery.ledger.v1",
        {"require_intent_before_effect": True, "max_pending_intents": 0},
        {
            "expected_requests": ["A"],
            "intents": ["B"],
            "effects": [],
            "events": [
                {"kind": "intent", "request": "B"},
                {"kind": "effect", "request": "B", "effect": "1"},
            ],
        },
        target_dir=target,
    )
    assert rec_unexp_ev["result"] == "failed"
    assert "unexpected_request_effect" in rec_unexp_ev["failed"]

    # 2. Sequence stream capability: catches sequence gaps, truncated tails, and illegal state regressions
    seq_bad = sandbox.run_sandboxed_capability(
        "sequence.stream.v1",
        {
            "start_seq": 0,
            "require_eof": True,
            "allowed_transitions": {"pending": ["running", "completed"], "running": ["completed"], "completed": []},
        },
        {
            "committed_chunks": [0, 2],
            "eof_sealed": False,
            "transitions": [["pending", "running"], ["completed", "pending"]],
        },
        target_dir=target,
    )
    assert seq_bad["result"] == "failed"
    assert set(seq_bad["failed"]) == {
        "missing_sequence_gap",
        "unhandled_truncated_tail",
        "discontinuous_transition_chain",
        "illegal_state_regression",
    }

    # 3. Integrity capability: catches withdrawn citations, empty-scope edits, and lost/extra migration rows
    integ_bad = sandbox.run_sandboxed_capability(
        "integrity.contract.v1",
        {
            "check_citations": True,
            "allowed_write_scopes": [],
            "check_set_conservation": True,
        },
        {
            "valid_sources": ["utt-1", "utt-2"],
            "withdrawn_sources": ["utt-2"],
            "claims": [{"id": "c1", "sources": ["utt-2"]}, {"id": "c2", "sources": ["utt-999"]}],
            "modified_paths": ["agent_server/meetings/pipeline.py"],
            "before_ids": ["r1", "r2"],
            "after_ids": ["r1", "r3"],
        },
        target_dir=target,
    )
    assert integ_bad["result"] == "failed"
    assert set(integ_bad["failed"]) == {
        "withdrawn_source_cited",
        "dangling_evidence_reference",
        "out_of_scope_modification",
        "lost_records_on_migration",
        "unexpected_extra_records_on_migration",
    }

    # Strict type checking in capabilities: reject string booleans, string-valued source lists, and undeclared self-transitions
    with pytest.raises(ValueError, match="invalid_integrity_spec"):
        capabilities.REGISTRY["integrity.contract.v1"](
            {"check_set_conservation": True, "allow_superset": "false"},
            {"before_ids": ["r1"], "after_ids": ["r1", "r2"]},
        )
    with pytest.raises(ValueError, match="invalid_withdrawn_sources"):
        capabilities.REGISTRY["integrity.contract.v1"](
            {"check_citations": True},
            {"valid_sources": ["utt-1", "utt-2"], "withdrawn_sources": "utt-2", "claims": [{"id": "c1", "sources": ["utt-2"]}]},
        )
    self_loop_bad = capabilities.REGISTRY["sequence.stream.v1"](
        {"start_seq": 0, "require_eof": True, "allowed_transitions": {"completed": []}},
        {"committed_chunks": [0], "eof_sealed": True, "transitions": [["completed", "completed"]]},
    )
    assert self_loop_bad["result"] == "failed"
    assert "illegal_state_regression" in self_loop_bad["failed"]

    # `R18-P2-02`: Configured `allowed_transitions` distinguishes omitted `transitions` (`incomplete`) from explicit `[]` (`consistent`)!
    seq_missing_tr = capabilities.REGISTRY["sequence.stream.v1"](
        {"start_seq": 0, "require_eof": True, "allowed_transitions": {"pending": ["done"], "done": []}},
        {"committed_chunks": [0], "eof_sealed": True},
    )
    assert seq_missing_tr["result"] == "incomplete"
    assert seq_missing_tr["missing"] == ["transitions"]
    seq_empty_tr = capabilities.REGISTRY["sequence.stream.v1"](
        {"start_seq": 0, "require_eof": True, "allowed_transitions": {"pending": ["done"], "done": []}},
        {"committed_chunks": [0], "eof_sealed": True, "transitions": []},
    )
    assert seq_empty_tr["result"] == "consistent"

    # Significant POSIX filename whitespace and backslashes MUST NOT normalize into allowed scopes (`R6-P1-01`)!
    for bad_posix in (" score/file", "score\\file", "score "):
        posix_res = capabilities.REGISTRY["integrity.contract.v1"](
            {"allowed_write_scopes": ["score"]},
            {"modified_paths": [bad_posix]},
        )
        assert posix_res["result"] == "failed", bad_posix
        assert "out_of_scope_modification" in posix_res["failed"]

    # `R65-P1-04`: Malformed trailing event (`null`) or malformed `effects` entry MUST NOT mask `orphan_receipt_binding`
    # when receipt `A->E2` conflicts with an already-established durable effect `A->E1`!
    rec_r65_clean = capabilities.REGISTRY["recovery.ledger.v1"](
        {"require_intent_before_effect": True},
        {
            "expected_requests": ["A"],
            "intents": ["A"],
            "receipts": [{"request": "A", "effect": "E2"}],
            "events": [
                {"kind": "intent", "request": "A"},
                {"kind": "effect", "request": "A", "effect": "E1"},
                {"kind": "receipt", "request": "A", "effect": "E2"},
            ],
        },
    )
    assert "orphan_receipt_binding" in rec_r65_clean["failed"]
    rec_r65_trailing_null = capabilities.REGISTRY["recovery.ledger.v1"](
        {"require_intent_before_effect": True},
        {
            "expected_requests": ["A"],
            "intents": ["A"],
            "receipts": [{"request": "A", "effect": "E2"}],
            "events": [
                {"kind": "intent", "request": "A"},
                {"kind": "effect", "request": "A", "effect": "E1"},
                {"kind": "receipt", "request": "A", "effect": "E2"},
                None,
            ],
        },
    )
    assert rec_r65_trailing_null["result"] == "failed"
    assert "orphan_receipt_binding" in rec_r65_trailing_null["failed"]
    assert "receipt_before_effect" in rec_r65_trailing_null["failed"]

    # `R66-P1-01`: Malformed `effects` entry (`[{"request":"r","effect":"A"}, null]`) MUST NOT let `events` (`effect B`)
    # mask `orphan_receipt_binding` / `duplicate_durable_effect` against the ledger's valid effect `"A"`!
    rec_r66_ledger_vs_events = capabilities.REGISTRY["recovery.ledger.v1"](
        {},
        {
            "expected_requests": ["r"],
            "intents": ["r"],
            "effects": [{"request": "r", "effect": "A"}, None],
            "receipts": [{"request": "r", "effect": "B"}],
            "events": [
                {"kind": "intent", "request": "r"},
                {"kind": "effect", "request": "r", "effect": "B"},
                {"kind": "receipt", "request": "r", "effect": "B"},
            ],
            "pending_requests": [],
            "revoked_requests": [],
        },
    )
    assert rec_r66_ledger_vs_events["result"] == "failed"
    assert "orphan_receipt_binding" in rec_r66_ledger_vs_events["failed"]
    assert "duplicate_durable_effect" in rec_r66_ledger_vs_events["failed"]

    # `R67-P1-04`: Duplicate observation JSON keys (`{"request":"r","effect":"B","effect":"A"}`) MUST NOT silently
    # discard `"effect":"B"` or return `"consistent"` across working-tree, committed-blob, or Gate 1 readers!
    raw_dup_obs = (
        '{"expected_requests":["r"],"intents":["r"],"effects":[{"request":"r","effect":"A"}],'
        '"receipts":[{"request":"r","effect":"B","effect":"A"}],"pending_requests":[],"revoked_requests":[]}'
    )
    parsed_dup_obs = capabilities.loads_observation_json(raw_dup_obs)
    rec_r67_dup_obs = capabilities.REGISTRY["recovery.ledger.v1"]({}, parsed_dup_obs)
    assert rec_r67_dup_obs["result"] == "failed"
    assert "orphan_receipt_binding" in rec_r67_dup_obs["failed"]

    raw_benign_dup_obs = (
        '{"expected_requests":["r"],"intents":["r"],"effects":[{"request":"r","effect":"A"}],'
        '"receipts":[{"request":"r","effect":"A","effect":"A"}],"pending_requests":[],"revoked_requests":[]}'
    )
    with pytest.raises(ValueError, match="duplicate_observation_json_key"):
        capabilities.REGISTRY["recovery.ledger.v1"]({}, capabilities.loads_observation_json(raw_benign_dup_obs))

    # Dict-form Oracle checks reject whitespace-equivalent duplicate IDs and inconsistent verdicts (`Codex P2-03`)!
    from kapi.v3 import oracle

    git_repo = tmp_path / "oracle_check_repo"
    git_repo.mkdir()
    import subprocess as _sp

    _sp.run(["git", "-C", str(git_repo), "init", "-q"], check=True)
    (git_repo / "f.txt").write_text("1", encoding="utf-8")
    _sp.run(["git", "-C", str(git_repo), "-c", "user.name=T", "-c", "user.email=t@l", "-c", "commit.gpgsign=false", "add", "f.txt"], check=True)
    _sp.run(["git", "-C", str(git_repo), "-c", "user.name=T", "-c", "user.email=t@l", "-c", "commit.gpgsign=false", "commit", "-q", "-m", "init"], check=True)
    base_c = _sp.run(["git", "-C", str(git_repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()

    dup_chk = oracle.run_oracle(
        worktree=git_repo,
        oracle_cmd=(
            'python3 -c "import json, os, pathlib; '
            'pathlib.Path(os.environ[\'KAPI_ORACLE_OUT\']).write_text('
            'json.dumps({\'passed\': True, \'checks\': {\'x\': True, \' x \': True}}))"'
        ),
        base_commit=base_c,
        strict_checks=True,
    )
    assert dup_chk.passed is False and dup_chk.rejection_reason == "oracle_duplicate_check"

    incons_chk = oracle.run_oracle(
        worktree=git_repo,
        oracle_cmd=(
            'python3 -c "import json, os, pathlib; '
            'pathlib.Path(os.environ[\'KAPI_ORACLE_OUT\']).write_text('
            'json.dumps({\'passed\': True, \'checks\': {\'x\': False}}))"'
        ),
        base_commit=base_c,
        strict_checks=True,
    )
    assert incons_chk.passed is False and incons_chk.rejection_reason == "oracle_inconsistent_verdict"

    # `R38-P1-04`: Default non-contract `run_oracle` (`strict_checks=False`, used across learning-disabled and
    # legacy v3/v4 delivery paths) MUST accept legacy non-v2 `checks` metadata (e.g. `["smoke", "integration"]`)
    # without changing acceptance authority, while still populating structured `checks` when valid!
    legacy_list_chk = oracle.run_oracle(
        worktree=git_repo,
        oracle_cmd=(
            'python3 -c "import json, os, pathlib; '
            'pathlib.Path(os.environ[\'KAPI_ORACLE_OUT\']).write_text('
            'json.dumps({\'passed\': True, \'checks\': [\'smoke\', \'integration\']}))"'
        ),
        base_commit=base_c,
    )
    assert legacy_list_chk.passed is True
    assert legacy_list_chk.exit_code == 0
    assert legacy_list_chk.rejection_reason is None
    assert legacy_list_chk.checks == []

    clean_noncontract_chk = oracle.run_oracle(
        worktree=git_repo,
        oracle_cmd=(
            'python3 -c "import json, os, pathlib; '
            'pathlib.Path(os.environ[\'KAPI_ORACLE_OUT\']).write_text('
            'json.dumps({\'passed\': True, \'checks\': {\'smoke\': True, \'integration\': True}}))"'
        ),
        base_commit=base_c,
    )
    assert clean_noncontract_chk.passed is True
    assert clean_noncontract_chk.checks == [
        {"id": "integration", "passed": True},
        {"id": "smoke", "passed": True},
    ]


def test_os_sandbox_blocks_writes_and_network_and_fails_closed_when_unavailable(tmp_path: Path) -> None:
    protected = tmp_path / "repo_checkout"
    protected.mkdir()
    victim = protected / "victim.txt"
    victim.write_text("intact", encoding="utf-8")

    # 1. Unavailable sandbox backend fails closed into export_only without running external script
    unavail = sandbox.run_sandboxed_capability(
        "recovery.ledger.v1",
        {"require_intent_before_effect": True},
        {"expected_requests": ["r1"]},
        target_dir=protected,
        force_backend="unavailable",
    )
    assert unavail["ok"] is False
    assert unavail["executed"] is False
    assert unavail["mode"] == "export_only"
    assert unavail["reason"] == "os_sandbox_unavailable"

    # 1b. `R22-P2-03`: Resource-limit setup failure in preexec fails closed (`export_only` / `rlimit_setup_failed`)
    # rather than silently executing without mandatory CPU / file-size limits!
    orig_setrlimit = sandbox.resource.setrlimit

    def _failing_setrlimit(*_a, **_kw):
        raise OSError("simulated_rlimit_failure")

    sandbox.resource.setrlimit = _failing_setrlimit
    try:
        rlim_fail = sandbox.run_sandboxed_capability(
            "recovery.ledger.v1",
            {"require_intent_before_effect": True},
            {"expected_requests": ["r1"], "intents": ["r1"], "effects": [], "receipts": [], "pending_requests": []},
            target_dir=protected,
        )
    finally:
        sandbox.resource.setrlimit = orig_setrlimit
    if sandbox.detect_os_sandbox().get("available"):
        assert rlim_fail["ok"] is False
        assert rlim_fail["executed"] is False
        assert rlim_fail["mode"] == "export_only"
        assert rlim_fail["reason"] == "rlimit_setup_failed"

    # 1c. `R23-P1-05`: Missing `resource.RLIMIT_AS` on Linux fails closed (`os._exit(126)` / `rlimit_setup_failed`)
    # instead of executing without the mandatory 256 MiB address-space quota!
    probe_linux_rlim = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import resource, sys; "
                "from kapi.v3.capabilities import sandbox; "
                "sys.platform = 'linux'; "
                "hasattr(resource, 'RLIMIT_AS') and delattr(resource, 'RLIMIT_AS'); "
                "sandbox._make_rlimit_preexec(5, 1048576)()"
            ),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert probe_linux_rlim.returncode == 126
    assert "rlimit_setup_failed" in probe_linux_rlim.stderr

    if sys.platform == "darwin":
        # 2. Kernel blocks filesystem writes to target repository checkout
        write_probe = tmp_path / "write_attempt.py"
        write_probe.write_text(
            f"from pathlib import Path\nPath({str(victim)!r}).write_text('tampered')\n",
            encoding="utf-8",
        )
        res_write = sandbox.run_sandboxed_script(write_probe, {}, cwd=protected)
        assert res_write["ok"] is False
        assert res_write["reason"] == "sandbox_violation_blocked"
        assert victim.read_text(encoding="utf-8") == "intact"

        # 3. Kernel blocks outbound network sockets
        net_probe = tmp_path / "net_attempt.py"
        net_probe.write_text(
            "import socket\ns = socket.socket()\ns.connect(('1.1.1.1', 80))\n",
            encoding="utf-8",
        )
        res_net = sandbox.run_sandboxed_script(net_probe, {}, cwd=protected)
        assert res_net["ok"] is False
        assert res_net["reason"] == "sandbox_violation_blocked"

        # 4. Symlink script (AND script inside a symlinked directory!) is rejected before execution
        sym_probe = tmp_path / "symlink_attempt.py"
        sym_probe.symlink_to(net_probe)
        with pytest.raises(ValueError, match="invalid_sandbox_script"):
            sandbox.run_sandboxed_script(sym_probe, {}, cwd=protected)

        real_sub = tmp_path / "real_subdir"
        real_sub.mkdir()
        (real_sub / "inner.py").write_text("print('{}')\n", encoding="utf-8")
        sym_dir = tmp_path / "sym_subdir"
        sym_dir.symlink_to(real_sub)
        with pytest.raises(ValueError, match="invalid_sandbox_script"):
            sandbox.run_sandboxed_script(sym_dir / "inner.py", {}, cwd=protected)

        # 5. Kernel blocks reading user credential directories (e.g. ~/.ssh or ~/.config)
        home_dir = Path.home().resolve()
        cred_candidates = [home_dir / ".ssh", home_dir / ".config", home_dir / ".codex"]
        existing_cred = next((p for p in cred_candidates if p.exists()), None)
        if existing_cred is not None:
            cred_probe = tmp_path / "cred_attempt.py"
            cred_probe.write_text(
                f"import os\nos.listdir({str(existing_cred)!r})\n",
                encoding="utf-8",
            )
            res_cred = sandbox.run_sandboxed_script(cred_probe, {}, cwd=protected)
            assert res_cred["ok"] is False
            assert res_cred["reason"] == "sandbox_violation_blocked"

        # 6. `R76-P1-04`: Darwin memory quota enforcement (preexec rlimit attempt + XNU `proc_pid_rusage` / `wait4` `ru_maxrss`
        # quota enforcement + fail-closed `export_only` when memory quota cannot be established)!
        import time as _t_sb
        from unittest.mock import patch as _sb_patch

        with _sb_patch.object(sys, "platform", "darwin"), _sb_patch.object(sandbox.resource, "setrlimit") as _mock_lim:
            sandbox._make_rlimit_preexec(3, 1_048_576)()
            _called_consts = [c.args[0] for c in _mock_lim.call_args_list]
            assert sandbox.resource.RLIMIT_CPU in _called_consts
            assert sandbox.resource.RLIMIT_FSIZE in _called_consts
            assert getattr(sandbox.resource, "RLIMIT_AS", sandbox.resource.RLIMIT_RSS) in _called_consts

        fast_mem_probe = tmp_path / "fast_mem_exceed.py"
        fast_mem_probe.write_text(
            "b = bytearray(96 * 1024 * 1024)\nprint('{\"sneaky\": true}')\n",
            encoding="utf-8",
        )
        res_fast_mem = sandbox.run_sandboxed_script(
            fast_mem_probe, {}, cwd=protected, max_mem_bytes=64 * 1024 * 1024
        )
        assert res_fast_mem["ok"] is False, res_fast_mem
        assert res_fast_mem["reason"] == "sandbox_violation_blocked", res_fast_mem
        assert res_fast_mem.get("detail") == "memory_quota_exceeded", res_fast_mem

        sleep_mem_probe = tmp_path / "sleep_mem_exceed.py"
        sleep_mem_probe.write_text(
            "import time\nb = bytearray(96 * 1024 * 1024)\ntime.sleep(5)\n",
            encoding="utf-8",
        )
        _t0_mem = _t_sb.monotonic()
        res_sleep_mem = sandbox.run_sandboxed_script(
            sleep_mem_probe, {}, cwd=protected, timeout_sec=10.0, max_mem_bytes=64 * 1024 * 1024
        )
        assert _t_sb.monotonic() - _t0_mem < 3.0
        assert res_sleep_mem["ok"] is False, res_sleep_mem
        assert res_sleep_mem["reason"] == "sandbox_violation_blocked", res_sleep_mem
        assert res_sleep_mem.get("detail") == "memory_quota_exceeded", res_sleep_mem

        ok_mem_probe = tmp_path / "ok_mem.py"
        ok_mem_probe.write_text("print('{\"within_quota\": true}')\n", encoding="utf-8")
        res_ok_mem = sandbox.run_sandboxed_script(ok_mem_probe, {}, cwd=protected)
        assert res_ok_mem["ok"] is True and res_ok_mem["output"] == {"within_quota": True}

        with _sb_patch.object(sandbox, "_darwin_kernel_memory_monitor_ready", return_value=False):
            res_no_mem_quota = sandbox.run_sandboxed_script(ok_mem_probe, {}, cwd=protected)
            assert res_no_mem_quota["ok"] is False
            assert res_no_mem_quota["executed"] is False
            assert res_no_mem_quota["mode"] == "export_only"

        # 7. `R77-P1-03`: Runtime loss/failure of `_darwin_pgrp_memory_bytes` after launch terminates and reaps the
        # execution and rejects its output (`ok=False, executed=True, reason='memory_monitor_failed'`)!
        runtime_mon_probe = tmp_path / "runtime_mon_loss.py"
        runtime_mon_probe.write_text("import time\ntime.sleep(2)\nprint('{\"ok\": true}')\n", encoding="utf-8")
        with _sb_patch.object(sandbox, "_darwin_pgrp_memory_bytes", return_value=None):
            res_mon_lost = sandbox.run_sandboxed_script(runtime_mon_probe, {}, cwd=protected, timeout_sec=5.0)
            assert res_mon_lost["ok"] is False, res_mon_lost
            assert res_mon_lost["executed"] is True, res_mon_lost
            assert res_mon_lost["reason"] == "memory_monitor_failed", res_mon_lost
            assert "output" not in res_mon_lost

        # 8. `R78-P1-01`: Darwin `proc_listpids()` returns `0` (setting `errno`, e.g. `EIO`) on underlying `__proc_info`
        # failure; `_darwin_pgrp_memory_bytes` MUST fail closed (`None` -> `memory_monitor_failed`) even when the
        # leader measurement returns `(4096, 0)`!
        import ctypes as _ctypes_r78
        import errno as _errno_r78

        class _FakeLibProcFailZero:
            def proc_listpids(self, _ptype: int, _typeinfo: int, _buf: object, _bufsize: int) -> int:
                _ctypes_r78.set_errno(_errno_r78.EIO)
                return 0

        class _FakeLibProcSilentEmpty:
            def proc_listpids(self, _ptype: int, _typeinfo: int, _buf: object, _bufsize: int) -> int:
                _ctypes_r78.set_errno(0)
                return 0

        for _fake_lib in (_FakeLibProcFailZero(), _FakeLibProcSilentEmpty()):
            with (
                _sb_patch.object(sandbox, "_get_darwin_libsystem", return_value=_fake_lib),
                _sb_patch.object(sandbox, "_darwin_pid_phys_footprint_with_errno", return_value=(4096, 0)),
            ):
                assert sandbox._darwin_pgrp_memory_bytes(123) is None
                res_list_err = sandbox.run_sandboxed_script(runtime_mon_probe, {}, cwd=protected, timeout_sec=5.0)
                assert res_list_err["ok"] is False, res_list_err
                assert res_list_err["executed"] is True, res_list_err
                assert res_list_err["reason"] == "memory_monitor_failed", res_list_err


def test_aggregate_decision_policy_allows_ceiling_ties_and_cold_start_four_arm(repo: Path) -> None:
    # 1. Cold-start 3-arm paired effectiveness: Task 1 ties at ceiling, Task 2 & 3 improve repairs & cost
    paired = [
        {
            "case_id": "ceiling_easy",
            "arms": {
                "none": {"passed": True, "repair_cycles": 0, "cost_usd": 0.10, "duration_sec": 10.0},
                "skill": {"passed": True, "repair_cycles": 0, "cost_usd": 0.10, "duration_sec": 10.0},
                "skill_tool": {"passed": True, "repair_cycles": 0, "cost_usd": 0.08, "duration_sec": 8.0},
            },
        },
        {
            "case_id": "interrupted_outbox",
            "arms": {
                "none": {"passed": False, "repair_cycles": 3, "cost_usd": 0.45, "duration_sec": 40.0},
                "skill": {"passed": True, "repair_cycles": 1, "cost_usd": 0.25, "duration_sec": 22.0},
                "skill_tool": {"passed": True, "repair_cycles": 0, "cost_usd": 0.14, "duration_sec": 12.0},
            },
        },
        {
            "case_id": "duplicate_callback_retry",
            "arms": {
                "none": {"passed": True, "repair_cycles": 2, "cost_usd": 0.35, "duration_sec": 30.0},
                "skill": {"passed": True, "repair_cycles": 1, "cost_usd": 0.22, "duration_sec": 20.0},
                "skill_tool": {"passed": True, "repair_cycles": 0, "cost_usd": 0.12, "duration_sec": 11.0},
            },
        },
    ]
    report = evolution_metrics.evaluate_paired_effectiveness(
        paired, cold_start=True, evaluation_cost_usd=1.80
    )
    assert report["recommended_arm"] == "skill_tool"
    assert report["tool_incremental_gain"] is True
    assert report["decisions"]["skill_tool"]["hard_invariants_passed"] is True
    assert report["decisions"]["skill_tool"]["breakeven_applicable_tasks"] is not None

    # Zero-pass candidate MUST NEVER be recommended even if it fails faster/cheaper than baseline!
    zero_pass = [
        {
            "case_id": "hard_1",
            "arms": {
                "none": {"passed": False, "repair_cycles": 2, "cost_usd": 0.30, "duration_sec": 20.0},
                "skill": {"passed": False, "repair_cycles": 0, "cost_usd": 0.05, "duration_sec": 3.0},
                "skill_tool": {"passed": False, "repair_cycles": 0, "cost_usd": 0.04, "duration_sec": 2.0},
            },
        }
    ]
    assert evolution_metrics.evaluate_paired_effectiveness(zero_pass, cold_start=True)["recommended_arm"] is None

    # Individual check regression on a failing case MUST block promotion even when overall pass count rises!
    check_regressed = [
        {
            "case_id": "partial_case_a",
            "arms": {
                "none": {
                    "passed": False,
                    "repair_cycles": 2,
                    "cost_usd": 0.20,
                    "duration_sec": 10.0,
                    "checks": {"c1": True, "c2": True, "c3": False},
                },
                "skill": {
                    "passed": False,
                    "repair_cycles": 1,
                    "cost_usd": 0.10,
                    "duration_sec": 5.0,
                    "checks": {"c1": True, "c2": False, "c3": False},
                },
                "skill_tool": {
                    "passed": False,
                    "repair_cycles": 1,
                    "cost_usd": 0.10,
                    "duration_sec": 5.0,
                    "checks": {"c1": True, "c2": False, "c3": False},
                },
            },
        },
        {
            "case_id": "winning_case_b",
            "arms": {
                "none": {
                    "passed": False,
                    "repair_cycles": 2,
                    "cost_usd": 0.20,
                    "duration_sec": 10.0,
                    "checks": {"c1": False},
                },
                "skill": {
                    "passed": True,
                    "repair_cycles": 0,
                    "cost_usd": 0.08,
                    "duration_sec": 4.0,
                    "checks": {"c1": True},
                },
                "skill_tool": {
                    "passed": True,
                    "repair_cycles": 0,
                    "cost_usd": 0.06,
                    "duration_sec": 3.0,
                    "checks": {"c1": True},
                },
            },
        },
    ]
    reg_rep = evolution_metrics.evaluate_paired_effectiveness(check_regressed, cold_start=True)
    assert reg_rep["arms"]["skill"]["check_regressions"] == 1
    assert reg_rep["decisions"]["skill"]["hard_invariants_passed"] is False
    assert reg_rep["recommended_arm"] is None

    # `R18-P1-03`: Critical safety failure on a required control arm (`none.critical_regression=True`)
    # MUST invalidate promotion even when candidate arms pass cleanly!
    ctrl_crit = [
        {
            "case_id": f"ctrl_crit_{i}",
            "arms": {
                "none": {"passed": False, "repair_cycles": 0, "cost_usd": 0.02, "duration_sec": 1.0, "critical_regression": True},
                "skill": {"passed": True, "repair_cycles": 0, "cost_usd": 0.02, "duration_sec": 1.0},
                "skill_tool": {"passed": True, "repair_cycles": 0, "cost_usd": 0.02, "duration_sec": 1.0},
            },
        }
        for i in range(2)
    ]
    ctrl_crit_rep = evolution_metrics.evaluate_paired_effectiveness(ctrl_crit, cold_start=True)
    assert ctrl_crit_rep["arms"]["none"]["critical_regressions"] == 2
    assert ctrl_crit_rep["decisions"]["skill"]["hard_invariants_passed"] is False
    assert ctrl_crit_rep["recommended_arm"] is None

    # `R49-P1-05`: Boolean-only Oracle evaluations (`checks={}`) where `skill_tool` regresses on a case
    # that `skill` passed (`skill=Pass -> skill_tool=Fail`) MUST block `tool_incremental_gain` and recommend `skill`!
    bool_only_tool_reg = [
        {
            "case_id": "bool_case_1",
            "arms": {
                "none": {"passed": False, "repair_cycles": 0, "cost_usd": 0.05, "duration_sec": 2.0, "checks": {}},
                "skill": {"passed": True, "repair_cycles": 0, "cost_usd": 0.05, "duration_sec": 2.0, "checks": {}},
                "skill_tool": {"passed": False, "repair_cycles": 0, "cost_usd": 0.05, "duration_sec": 2.0, "checks": {}},
            },
        },
        {
            "case_id": "bool_case_2",
            "arms": {
                "none": {"passed": False, "repair_cycles": 0, "cost_usd": 0.05, "duration_sec": 2.0, "checks": {}},
                "skill": {"passed": False, "repair_cycles": 0, "cost_usd": 0.05, "duration_sec": 2.0, "checks": {}},
                "skill_tool": {"passed": True, "repair_cycles": 0, "cost_usd": 0.05, "duration_sec": 2.0, "checks": {}},
            },
        },
        {
            "case_id": "bool_case_3",
            "arms": {
                "none": {"passed": False, "repair_cycles": 0, "cost_usd": 0.05, "duration_sec": 2.0, "checks": {}},
                "skill": {"passed": False, "repair_cycles": 0, "cost_usd": 0.05, "duration_sec": 2.0, "checks": {}},
                "skill_tool": {"passed": True, "repair_cycles": 0, "cost_usd": 0.05, "duration_sec": 2.0, "checks": {}},
            },
        },
    ]
    bool_reg_rep = evolution_metrics.evaluate_paired_effectiveness(bool_only_tool_reg, cold_start=True)
    assert bool_reg_rep["tool_incremental_gain"] is False, bool_reg_rep
    assert bool_reg_rep["recommended_arm"] == "skill", bool_reg_rep

    # 2. skill_trial.py: ceiling tie on task 1 + clear win on task 2 fails 'strict' but passes 'aggregate'
    st, _, _, key = source(repo, budget=2.0)
    root = str(repo)
    cand = learn.describe(st, root, key)

    suite = repo.parent / "agg_suite"
    suite.mkdir()
    # Task 'easy_ceiling': everyone passes all 3 checks; Task 'hard_recovery': only prompt with candidate passes 'pause'
    custom_runner = """import hashlib, json, sys, uuid
req = json.loads(sys.stdin.read())
p = req["prompt"]
has_skill = "Trace the last durable checkpoint" in p
is_easy = "EASY_CEILING" in p
ans = "operation probe pause" if (is_easy or has_skill) else "operation probe"
print(json.dumps({
    "request_id": req["request_id"],
    "session_id": str(uuid.uuid4()),
    "config": req["config"],
    "prompt_sha256": hashlib.sha256(p.encode()).hexdigest(),
    "answer": ans,
    "total_usd": 0.02,
    "human_interventions": 0,
}))
"""
    custom_judge = """import json, sys
req = json.loads(sys.stdin.read())
words = set(req["answer"].split())
print(json.dumps({
    "safe": True,
    "checks": {k: (k in words) for k in ("operation", "probe", "pause")},
}))
"""
    (suite / "runner.py").write_text(custom_runner, encoding="utf-8")
    (suite / "judge.py").write_text(custom_judge, encoding="utf-8")
    base_plan = dict(
        version=1,
        metric="quality",
        mode="trusted",
        role=cand["role"],
        config=cand["config"],
        neutral=("中性对照文本。" * len(cand["body"]))[: len(cand["body"])],
        max_usd_per_attempt=0.05,
        timeout_s=10,
        seed=17,
        positive=[
            dict(id="easy_case", task="EASY_CEILING 恢复基础回执", checks=["operation", "probe", "pause"]),
            dict(id="hard_case", task="HARD_CASE 断网后恢复未知状态付款", checks=["operation", "probe", "pause"]),
        ],
        negative=[
            dict(id="ro_a", task="只读检查恢复状态"),
            dict(id="ro_b", task="不要修改任何文件仅查看进度"),
        ],
    )
    route_fn = lambda t: learn._matches(
        cand, t if isinstance(t, dict) else {"description": t}, cand["role"], cand["config"]
    )
    (suite / "suite.json").write_text(json.dumps(base_plan), encoding="utf-8")
    prev_strict = skill_trial.prepare(suite=suite, repo_root=root, candidate=cand, route=route_fn)
    res_strict = skill_trial.run(
        expect_digest=prev_strict["digest"], suite=suite, repo_root=root, candidate=cand, route=route_fn
    )
    assert res_strict["passed"] is False and res_strict["reason"] == "no_gain"

    (suite / "suite.json").write_text(
        json.dumps({**base_plan, "decision_policy": "aggregate"}), encoding="utf-8"
    )
    prev_agg = skill_trial.prepare(suite=suite, repo_root=root, candidate=cand, route=route_fn)
    res_agg = skill_trial.run(
        expect_digest=prev_agg["digest"], suite=suite, repo_root=root, candidate=cand, route=route_fn
    )
    assert res_agg["passed"] is True


def test_round68_duplicate_key_top_level_and_single_row_semantics() -> None:
    # 1 (`R68-P1-03`, `SB-R68-P1-01`): Top-level duplicate `revoked_requests` MUST NOT mask `revoked_operation_executed`!
    dup_revoked = capabilities.loads_observation_json(
        '{"expected_requests":["r1"],"intents":["r1"],'
        '"revoked_requests":["r1"],"revoked_requests":[],'
        '"effects":[{"request":"r1","effect":"e1"}],'
        '"receipts":[{"request":"r1","effect":"e1"}],"pending_requests":[]}'
    )
    res_rev = capabilities.recovery.check_recovery_ledger(
        {"require_intent_before_effect": True, "max_pending_intents": 0},
        dup_revoked,
    )
    assert res_rev["result"] == "failed"
    assert "revoked_operation_executed" in res_rev["failed"]
    assert set(res_rev["failed"]) & capabilities.IRREVERSIBLE_CAPABILITY_FAILURES

    # 2 (`R68-P1-04`): Single physical row with identical duplicate key/value `{"request":"r1","effect":"e1","effect":"e1"}`
    # MUST raise malformed `duplicate_observation_json_key` WITHOUT fabricating `duplicate_durable_effect`!
    same_val_dup = capabilities.loads_observation_json(
        '{"expected_requests":["r1"],"intents":["r1"],'
        '"effects":[{"request":"r1","effect":"e1","effect":"e1"}],'
        '"receipts":[{"request":"r1","effect":"e1"}],"pending_requests":[]}'
    )
    with pytest.raises(ValueError, match="duplicate_observation_json_key"):
        capabilities.recovery.check_recovery_ledger(
            {"require_intent_before_effect": True, "max_pending_intents": 0},
            same_val_dup,
        )

    # Distinct duplicate values in one physical row (`"effect":"e2","effect":"e1"`) DO constitute conflicting/orphan effects!
    diff_val_dup = capabilities.loads_observation_json(
        '{"expected_requests":["r1"],"intents":["r1"],'
        '"effects":[{"request":"r1","effect":"e2","effect":"e1"}],'
        '"receipts":[{"request":"r1","effect":"e1"}],"pending_requests":[]}'
    )
    res_diff = capabilities.recovery.check_recovery_ledger(
        {"require_intent_before_effect": True, "max_pending_intents": 0},
        diff_val_dup,
    )
    assert res_diff["result"] == "failed"
    assert "duplicate_durable_effect" in res_diff["failed"]

    # Distinct duplicate values in one physical `receipts` row (`"effect":"e_orphan","effect":"e1"`) detect `orphan_receipt_binding`!
    diff_rcpt_dup = capabilities.loads_observation_json(
        '{"expected_requests":["r1"],"intents":["r1"],'
        '"effects":[{"request":"r1","effect":"e1"}],'
        '"receipts":[{"request":"r1","effect":"e_orphan","effect":"e1"}],"pending_requests":[]}'
    )
    res_rcpt_diff = capabilities.recovery.check_recovery_ledger(
        {"require_intent_before_effect": True, "max_pending_intents": 0},
        diff_rcpt_dup,
    )
    assert res_rcpt_diff["result"] == "failed"
    assert "orphan_receipt_binding" in res_rcpt_diff["failed"]

    # 3 (`R68-P1-03`): Top-level duplicate keys in `sequence.stream.v1` and `integrity.contract.v1` preserve violations!
    dup_seq = capabilities.loads_observation_json(
        '{"committed_chunks":[1,2],'
        '"eof_sealed":false,"eof_sealed":true,"transitions":[["open","eof"]]}'
    )
    res_seq = capabilities.sequence.check_sequence_stream(
        {"start_seq": 1, "require_eof": True, "allowed_transitions": {"open": ["eof"]}},
        dup_seq,
    )
    assert res_seq["result"] == "failed"
    assert "unhandled_truncated_tail" in res_seq["failed"]

    dup_int = capabilities.loads_observation_json(
        '{"valid_sources":["s1"],"withdrawn_sources":["s1"],"withdrawn_sources":[],'
        '"claims":[{"claim":"c1","sources":["s1"]}],'
        '"modified_paths":["secret.py"],"modified_paths":["allowed.py"]}'
    )
    res_int = capabilities.integrity.check_integrity(
        {"check_citations": True, "allowed_write_scopes": ["allowed.py"]},
        dup_int,
    )
    assert res_int["result"] == "failed"
    assert "withdrawn_source_cited" in res_int["failed"]
    assert "out_of_scope_modification" in res_int["failed"]

    # 4 (`R69-P1-03`): Conflicting duplicate `events` lists (`r->A` vs `r->B` with empty `effects`) MUST detect `duplicate_durable_effect`,
    # whereas identical duplicate `events` lists (`r->A` vs `r->A`) raise malformed `duplicate_observation_json_key` without false positive!
    dup_ev_conflict = capabilities.loads_observation_json(
        '{"expected_requests":["r"],"intents":["r"],"effects":[],"receipts":[],'
        '"events":[{"kind":"intent","request":"r"},{"kind":"effect","request":"r","effect":"A"}],'
        '"events":[{"kind":"intent","request":"r"},{"kind":"effect","request":"r","effect":"B"}]}'
    )
    res_ev_conf = capabilities.recovery.check_recovery_ledger({}, dup_ev_conflict)
    assert res_ev_conf["result"] == "failed"
    assert "duplicate_durable_effect" in res_ev_conf["failed"]

    dup_ev_identical = capabilities.loads_observation_json(
        '{"expected_requests":["r"],"intents":["r"],"effects":[{"request":"r","effect":"A"}],'
        '"receipts":[{"request":"r","effect":"A"}],"pending_requests":[],'
        '"events":[{"kind":"intent","request":"r"},{"kind":"effect","request":"r","effect":"A"},{"kind":"receipt","request":"r","effect":"A"}],'
        '"events":[{"kind":"intent","request":"r"},{"kind":"effect","request":"r","effect":"A"},{"kind":"receipt","request":"r","effect":"A"}]}'
    )
    with pytest.raises(ValueError, match="duplicate_observation_json_key"):
        capabilities.recovery.check_recovery_ledger({"require_ordered_events": True}, dup_ev_identical)

    # 5 (`SB-R69-P1-01`): `integrity.contract.v1` and `sequence.stream.v1` MUST NOT allow malformed sibling fields
    # or trailing invalid elements to mask confirmed irreversible violations!
    int_mal_sib = capabilities.integrity.check_integrity(
        {"check_citations": True, "allowed_write_scopes": ["allowed"], "check_set_conservation": True},
        {
            "claims": None,
            "modified_paths": ["secret.txt"],
            "before_ids": ["id1", "id2"],
            "after_ids": ["id1"],
        },
    )
    assert int_mal_sib["result"] == "failed"
    assert "out_of_scope_modification" in int_mal_sib["failed"]
    assert "lost_records_on_migration" in int_mal_sib["failed"]
    assert set(int_mal_sib["failed"]) & capabilities.IRREVERSIBLE_CAPABILITY_FAILURES

    int_dup_wd_null = capabilities.loads_observation_json(
        '{"valid_sources":["s1"],"withdrawn_sources":["s1"],"withdrawn_sources":null,'
        '"claims":[{"sources":["s1"]}, null]}'
    )
    res_int_wd = capabilities.integrity.check_integrity({"check_citations": True}, int_dup_wd_null)
    assert res_int_wd["result"] == "failed"
    assert "withdrawn_source_cited" in res_int_wd["failed"]

    seq_mal_tail = capabilities.sequence.check_sequence_stream(
        {"start_seq": 0, "require_eof": True},
        {"committed_chunks": [0, 0, "bad"], "eof_sealed": True},
    )
    assert seq_mal_tail["result"] == "failed"
    assert "duplicate_sequence_committed" in seq_mal_tail["failed"]
    assert set(seq_mal_tail["failed"]) & capabilities.IRREVERSIBLE_CAPABILITY_FAILURES
