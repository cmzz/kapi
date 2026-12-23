"""Typed sequence continuity, chunk deduplication, and continuous state-chain checker."""

from __future__ import annotations

from typing import Any


def check_sequence_stream(spec: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    """Verify chunk sequence ordering/deduplication and continuous legal state transitions."""
    if not isinstance(spec, dict) or not isinstance(payload, dict):
        raise ValueError("invalid_sequence_input")

    allowed_spec_keys = {"start_seq", "require_eof", "allow_empty_stream", "allowed_transitions"}
    if not set(spec) <= allowed_spec_keys:
        raise ValueError("invalid_sequence_spec")
    start_seq = spec.get("start_seq", 0)
    require_eof = spec.get("require_eof", True)
    allow_empty = spec.get("allow_empty_stream", False)
    if type(start_seq) is not int or start_seq < 0 or type(require_eof) is not bool or type(allow_empty) is not bool:
        raise ValueError("invalid_sequence_spec")

    allowed_transitions: dict[str, set[str]] | None = None
    if "allowed_transitions" in spec:
        raw_tr = spec["allowed_transitions"]
        if not isinstance(raw_tr, dict) or any(
            not isinstance(src, str) or not isinstance(dsts, list) or not all(isinstance(d, str) for d in dsts)
            for src, dsts in raw_tr.items()
        ):
            raise ValueError("invalid_allowed_transitions")
        allowed_transitions = {src: set(dsts) for src, dsts in raw_tr.items()}

    failed: list[str] = []
    missing: list[str] = []
    parse_errors: list[ValueError] = []
    if payload.get("_invalid_observation_file"):
        parse_errors.append(ValueError("invalid_observation_json"))
    payload_dups = payload.get("_duplicate_json_keys") if isinstance(payload.get("_duplicate_json_keys"), dict) else None
    if payload_dups is not None:
        parse_errors.append(ValueError("duplicate_observation_json_key"))

    def _seq_field_cands(field_name: str) -> list[Any]:
        from . import json_strict_equal

        cands: list[Any] = []
        if field_name in payload:
            cands.append(payload[field_name])
        if payload_dups is not None and isinstance(payload_dups.get(field_name), list):
            for alt_v in payload_dups[field_name]:
                if not any(json_strict_equal(alt_v, ex) for ex in cands):
                    cands.append(alt_v)
        return cands

    chunks: list[int] = []
    if "committed_chunks" not in payload:
        missing.append("committed_chunks")
    else:
        eof_cands = _seq_field_cands("eof_sealed") or [None]
        for raw_chunks in _seq_field_cands("committed_chunks"):
            if not isinstance(raw_chunks, list):
                parse_errors.append(ValueError("invalid_committed_chunks"))
            elif not all(type(x) is int and x >= 0 for x in raw_chunks):
                parse_errors.append(ValueError("invalid_committed_chunks"))
                valid_ints = [x for x in raw_chunks if type(x) is int and x >= 0]
                if len(set(valid_ints)) != len(valid_ints) and "duplicate_sequence_committed" not in failed:
                    failed.append("duplicate_sequence_committed")
                if valid_ints != sorted(valid_ints) and "out_of_order_commit" not in failed:
                    failed.append("out_of_order_commit")
            else:
                chunks = raw_chunks
                if not chunks:
                    if not allow_empty and "empty_committed_stream" not in failed:
                        failed.append("empty_committed_stream")
                else:
                    if len(set(chunks)) != len(chunks) and "duplicate_sequence_committed" not in failed:
                        failed.append("duplicate_sequence_committed")
                    unique_sorted = sorted(set(chunks))
                    expected_range = list(range(start_seq, start_seq + len(unique_sorted)))
                    if unique_sorted != expected_range and "missing_sequence_gap" not in failed:
                        failed.append("missing_sequence_gap")
                    if chunks != sorted(chunks) and "out_of_order_commit" not in failed:
                        failed.append("out_of_order_commit")

                if require_eof and any(ec is not True for ec in eof_cands) and "unhandled_truncated_tail" not in failed:
                    failed.append("unhandled_truncated_tail")

    if allowed_transitions is not None and "transitions" not in payload:
        missing.append("transitions")
    for transitions in (_seq_field_cands("transitions") or [[]]):
        if not isinstance(transitions, list):
            parse_errors.append(ValueError("invalid_transitions"))
        else:
            prev_dst: str | None = None
            for step in transitions:
                if not isinstance(step, (list, tuple)) or len(step) != 2 or not all(isinstance(s, str) and s for s in step):
                    parse_errors.append(ValueError("invalid_transition_pair"))
                    prev_dst = None
                    continue
                src, dst = step[0], step[1]
                if prev_dst is not None and src != prev_dst:
                    if "discontinuous_transition_chain" not in failed:
                        failed.append("discontinuous_transition_chain")
                prev_dst = dst
                if allowed_transitions is not None and dst not in allowed_transitions.get(src, set()):
                    if "illegal_state_regression" not in failed:
                        failed.append("illegal_state_regression")

    if parse_errors:
        if failed:
            return {
                "capability": "sequence.stream.v1",
                "result": "failed",
                "missing": missing,
                "failed": failed,
            }
        raise parse_errors[0]

    if "committed_chunks" in missing:
        return {
            "capability": "sequence.stream.v1",
            "result": "failed" if failed else "incomplete",
            "missing": missing,
            "failed": failed,
        }

    return {
        "capability": "sequence.stream.v1",
        "result": "failed" if failed else ("incomplete" if missing else "consistent"),
        "missing": missing,
        "failed": failed,
        "counts": {
            "committed_count": len(chunks),
            "unique_count": len(set(chunks)),
        },
    }
