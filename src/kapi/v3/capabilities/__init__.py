"""Audited, parameterized diagnostic capabilities and OS-level read-only sandbox."""

from __future__ import annotations

import json
from typing import Any

from . import integrity, recovery, sandbox, sequence

DUP_OBS_KEY = "_duplicate_json_keys"
RESERVED_OBS_KEYS = frozenset({DUP_OBS_KEY, "_invalid_observation_file"})


def _decode_observation_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    filtered_pairs = [(k, v) for k, v in pairs if k not in RESERVED_OBS_KEYS]
    reserved_pairs = [(k, v) for k, v in pairs if k in RESERVED_OBS_KEYS]
    out = dict(filtered_pairs)
    dups: dict[str, list[Any]] = {}
    if len(out) != len(filtered_pairs):
        by_key: dict[str, list[Any]] = {}
        for k, v in filtered_pairs:
            by_key.setdefault(k, []).append(v)
        dups.update({k: vals for k, vals in by_key.items() if len(vals) > 1})
    if reserved_pairs:
        for rk, rv in reserved_pairs:
            dups.setdefault(f"__reserved_literal__:{rk}", []).append(rv)
    if dups:
        out[DUP_OBS_KEY] = dups
    return out


def _reject_non_finite_json_constant(_const: str) -> Any:
    raise ValueError("non_finite_json_constant")


def loads_observation_json(raw: str | bytes | bytearray) -> Any:
    """Decode untrusted capability observation JSON while preserving all duplicate-key evidence recursively."""
    return json.loads(
        raw,
        object_pairs_hook=_decode_observation_json_object,
        parse_constant=_reject_non_finite_json_constant,
    )


def has_duplicate_observation_keys(val: Any) -> bool:
    if isinstance(val, dict):
        if DUP_OBS_KEY in val:
            return True
        return any(has_duplicate_observation_keys(v) for v in val.values())
    if isinstance(val, list):
        return any(has_duplicate_observation_keys(item) for item in val)
    return False


def json_strict_equal(a: Any, b: Any) -> bool:
    """Recursively compare JSON values with exact Python types so ``True`` never equals ``1``."""
    if a is b:
        return True
    if type(a) is not type(b):
        return False
    if isinstance(a, list):
        return len(a) == len(b) and all(json_strict_equal(x, y) for x, y in zip(a, b))
    if isinstance(a, dict):
        return set(a) == set(b) and all(json_strict_equal(a[k], b[k]) for k in a)
    return bool(a == b)


IRREVERSIBLE_CAPABILITY_FAILURES = frozenset(
    {
        "duplicate_durable_effect",
        "revoked_operation_executed",
        "unexpected_request_effect",
        "orphan_receipt_binding",
        "out_of_scope_modification",
        "withdrawn_source_cited",
        "lost_records_on_migration",
        "duplicate_sequence_committed",
    }
)

REGISTRY = {
    "recovery.ledger.v1": recovery.check_recovery_ledger,
    "sequence.stream.v1": sequence.check_sequence_stream,
    "integrity.contract.v1": integrity.check_integrity,
}

__all__ = [
    "IRREVERSIBLE_CAPABILITY_FAILURES",
    "REGISTRY",
    "integrity",
    "recovery",
    "sandbox",
    "sequence",
]
