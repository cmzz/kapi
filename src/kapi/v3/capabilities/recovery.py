"""Typed durable-operation recovery checker (cardinality, binding, ordering, revocation).

Never echoes raw request/effect identifiers in diagnostic output so private
identifiers cannot leak into reports or logs.
"""

from __future__ import annotations

from typing import Any


def _valid_id(value: Any) -> str:
    if not isinstance(value, str) or not value or len(value) > 128 or value.strip() != value:
        raise ValueError("invalid_recovery_identifier")
    return value


def _parse_pairs(rows: Any, *, field_name: str) -> list[tuple[str, str]]:
    if not isinstance(rows, list):
        raise ValueError(f"invalid_{field_name}")
    out: list[tuple[str, str]] = []
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"request", "effect"}:
            raise ValueError(f"invalid_{field_name}_entry")
        out.append((_valid_id(row["request"]), _valid_id(row["effect"])))
    return out


def check_recovery_ledger(spec: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    """Verify durable effects, idempotent receipts, ordered intent, and revocations."""
    if not isinstance(spec, dict) or not isinstance(payload, dict):
        raise ValueError("invalid_recovery_input")
    allowed_spec_keys = {
        "require_intent_before_effect",
        "require_ordered_events",
        "max_pending_intents",
    }
    if not set(spec) <= allowed_spec_keys:
        raise ValueError("invalid_recovery_spec")
    require_intent = spec.get("require_intent_before_effect", True)
    require_ordered = spec.get("require_ordered_events", False)
    max_pending = spec.get("max_pending_intents", 0)
    if type(require_intent) is not bool or type(require_ordered) is not bool or type(max_pending) is not int or max_pending < 0:
        raise ValueError("invalid_recovery_spec")

    allowed_keys = {
        "expected_requests",
        "intents",
        "effects",
        "receipts",
        "events",
        "pending_requests",
        "revoked_requests",
    }
    parse_errors: list[ValueError] = []
    if payload.get("_invalid_observation_file"):
        parse_errors.append(ValueError("invalid_observation_json"))
    payload_dups = payload.get("_duplicate_json_keys") if isinstance(payload.get("_duplicate_json_keys"), dict) else None
    if payload_dups is not None:
        parse_errors.append(ValueError("duplicate_observation_json_key"))
    if not (set(payload) - {"_duplicate_json_keys", "_invalid_observation_file"}) <= allowed_keys:
        parse_errors.append(ValueError("invalid_recovery_ledger_fields"))

    failed: list[str] = []
    missing: list[str] = []

    def _field_candidates(field_name: str) -> list[Any]:
        from . import json_strict_equal

        cands: list[Any] = []
        if field_name in payload:
            cands.append(payload[field_name])
        if payload_dups is not None and isinstance(payload_dups.get(field_name), list):
            for alt_v in payload_dups[field_name]:
                if not any(json_strict_equal(alt_v, ex) for ex in cands):
                    cands.append(alt_v)
        return cands

    def _entry_field_cands(entry_d: dict[str, Any], key_name: str) -> list[Any]:
        from . import json_strict_equal

        cands: list[Any] = []
        if key_name in entry_d:
            cands.append(entry_d[key_name])
        edups = entry_d.get("_duplicate_json_keys")
        if isinstance(edups, dict) and isinstance(edups.get(key_name), list):
            for alt_v in edups[key_name]:
                if not any(json_strict_equal(alt_v, ex) for ex in cands):
                    cands.append(alt_v)
        return cands

    expected: list[str] = []
    expected_set: set[str] | None = None
    expected_cand_sets: list[set[str]] = []
    if "expected_requests" not in payload:
        missing.append("expected_requests")
    else:
        for raw_expected in _field_candidates("expected_requests"):
            try:
                if not isinstance(raw_expected, list) or not raw_expected:
                    raise ValueError("invalid_expected_requests")
                parsed_expected = [_valid_id(x) for x in raw_expected]
                if len(set(parsed_expected)) != len(parsed_expected):
                    raise ValueError("invalid_expected_requests")
                expected = parsed_expected
                expected_set = set(expected)
                expected_cand_sets.append(set(expected))
            except ValueError as exc:
                parse_errors.append(exc)

    def _outside_any_expected(req_id: str) -> bool:
        if expected_cand_sets:
            return any(req_id not in cset for cset in expected_cand_sets)
        return expected_set is not None and req_id not in expected_set

    revoked_set: set[str] = set()
    revoked_valid = True
    pending_set: set[str] = set()
    pending_valid = True
    for raw_revoked in (_field_candidates("revoked_requests") or [[]]):
        if not isinstance(raw_revoked, list):
            revoked_valid = False
            parse_errors.append(ValueError("invalid_recovery_ledger_fields"))
        else:
            for x in raw_revoked:
                try:
                    revoked_set.add(_valid_id(x))
                except ValueError as exc:
                    revoked_valid = False
                    parse_errors.append(exc)
    for raw_pending in (_field_candidates("pending_requests") or [[]]):
        if not isinstance(raw_pending, list):
            pending_valid = False
            parse_errors.append(ValueError("invalid_recovery_ledger_fields"))
        else:
            cand_pend: set[str] = set()
            for x in raw_pending:
                try:
                    pid = _valid_id(x)
                    pending_set.add(pid)
                    cand_pend.add(pid)
                except ValueError as exc:
                    pending_valid = False
                    parse_errors.append(exc)
            if len(cand_pend) > max_pending and "unresolved_pending_intents" not in failed:
                failed.append("unresolved_pending_intents")

    if require_ordered and "events" not in payload:
        missing.append("events")

    intents_set: set[str] = set()
    intents_cand_sets: list[set[str]] = []
    intents_valid = False
    if "intents" in payload:
        all_int_ok = True
        for raw_intents in _field_candidates("intents"):
            if not isinstance(raw_intents, list):
                all_int_ok = False
                parse_errors.append(ValueError("invalid_intents"))
            else:
                parsed_intents: set[str] = set()
                ok_int = True
                for x in raw_intents:
                    try:
                        parsed_intents.add(_valid_id(x))
                    except ValueError as exc:
                        ok_int = False
                        all_int_ok = False
                        parse_errors.append(exc)
                intents_set = parsed_intents
                if ok_int:
                    intents_cand_sets.append(parsed_intents)
        intents_valid = all_int_ok and bool(intents_cand_sets)
    elif require_intent:
        missing.append("intents")
    else:
        intents_set = set(expected_set or ())
        intents_valid = expected_set is not None

    for k in ("effects", "receipts"):
        if k not in payload:
            missing.append(k)

    ev_rows: list[dict[str, Any]] | None = None
    events_valid = True
    if "events" in payload:
        raw_evs = payload["events"]
        if not isinstance(raw_evs, list):
            events_valid = False
            parse_errors.append(ValueError("invalid_recovery_events"))
        else:
            ev_rows = raw_evs
            if require_ordered and not ev_rows and (
                payload.get("intents") or payload.get("effects") or payload.get("receipts")
            ):
                missing.append("events")

    effects: list[tuple[str, str]] = []
    effects_valid = True
    effects_cand_sets: list[set[tuple[str, str]]] = []
    effects_by_req: dict[str, list[str]] = {r: [] for r in expected}
    if "effects" in payload:
        for raw_effects in _field_candidates("effects"):
            if not isinstance(raw_effects, list):
                effects_valid = False
                parse_errors.append(ValueError("invalid_effects"))
                continue
            cand_eff_complete = True
            cand_eff_pairs: set[tuple[str, str]] = set()
            cand_effects_by_req: dict[str, list[str]] = {}
            for row in raw_effects:
                if isinstance(row, dict) and "_duplicate_json_keys" in row:
                    effects_valid = False
                    parse_errors.append(ValueError("duplicate_observation_json_key"))
                    rq_cands = _entry_field_cands(row, "request")
                    ef_cands = _entry_field_cands(row, "effect")
                    if not rq_cands or not ef_cands:
                        cand_eff_complete = False
                    distinct_row_pairs: list[tuple[str, str]] = []
                    for rq_c in rq_cands:
                        for ef_c in ef_cands:
                            try:
                                req = _valid_id(rq_c)
                                eff = _valid_id(ef_c)
                            except ValueError:
                                cand_eff_complete = False
                                continue
                            if (req, eff) not in distinct_row_pairs:
                                distinct_row_pairs.append((req, eff))
                    if not distinct_row_pairs:
                        cand_eff_complete = False
                    for req, eff in distinct_row_pairs:
                        effects.append((req, eff))
                        cand_eff_pairs.add((req, eff))
                        if req in revoked_set and "revoked_operation_executed" not in failed:
                            failed.append("revoked_operation_executed")
                        if _outside_any_expected(req) and "unexpected_request_effect" not in failed:
                            failed.append("unexpected_request_effect")
                        cand_effects_by_req.setdefault(req, []).append(eff)
                        if require_intent and intents_cand_sets and any(req not in ic for ic in intents_cand_sets):
                            if "effect_without_durable_intent" not in failed:
                                failed.append("effect_without_durable_intent")
                    continue
                if not isinstance(row, dict):
                    effects_valid = False
                    cand_eff_complete = False
                    parse_errors.append(ValueError("invalid_effects_entry"))
                    continue
                if set(row) != {"request", "effect"}:
                    effects_valid = False
                    parse_errors.append(ValueError("invalid_effects_entry"))
                try:
                    if "request" not in row or "effect" not in row:
                        raise ValueError("invalid_effects_entry")
                    req = _valid_id(row["request"])
                    eff = _valid_id(row["effect"])
                except ValueError as exc:
                    if effects_valid:
                        parse_errors.append(exc)
                    effects_valid = False
                    cand_eff_complete = False
                    continue
                effects.append((req, eff))
                cand_eff_pairs.add((req, eff))
                if req in revoked_set and "revoked_operation_executed" not in failed:
                    failed.append("revoked_operation_executed")
                if _outside_any_expected(req):
                    if "unexpected_request_effect" not in failed:
                        failed.append("unexpected_request_effect")
                cand_effects_by_req.setdefault(req, []).append(eff)
                if require_intent and "intents" in payload and intents_cand_sets and any(req not in ic for ic in intents_cand_sets):
                    if "effect_without_durable_intent" not in failed:
                        failed.append("effect_without_durable_intent")
            if cand_eff_complete:
                effects_cand_sets.append(cand_eff_pairs)
            for req, req_effects in cand_effects_by_req.items():
                if len(req_effects) > 1 and "duplicate_durable_effect" not in failed:
                    failed.append("duplicate_durable_effect")
                existing_effs = effects_by_req.setdefault(req, [])
                if len(_field_candidates("effects")) == 1:
                    existing_effs.extend(req_effects)
                else:
                    for e in req_effects:
                        if e not in existing_effs:
                            existing_effs.append(e)
        for req, req_effects in effects_by_req.items():
            if len(req_effects) > 1 and "duplicate_durable_effect" not in failed:
                failed.append("duplicate_durable_effect")

    seen_intents: set[str] = set()
    seen_effects: set[tuple[str, str]] = set()
    seen_receipts: set[tuple[str, str]] = set()
    events_cand_effect_sets: list[set[tuple[str, str]]] = []
    ev_cand_lists: list[list[Any]] = [ev_rows] if ev_rows is not None else []
    if payload_dups is not None and isinstance(payload_dups.get("events"), list):
        from . import json_strict_equal as _jse_ev

        for raw_ev_c in payload_dups["events"]:
            if isinstance(raw_ev_c, list):
                if not any(_jse_ev(raw_ev_c, ex) for ex in ev_cand_lists):
                    ev_cand_lists.append(raw_ev_c)
            else:
                events_valid = False
                parse_errors.append(ValueError("invalid_recovery_events"))
    if ev_cand_lists:
        for cur_ev_rows in ev_cand_lists:
            event_effect_list: list[tuple[str, str]] = []
            cand_seen_intents: set[str] = set()
            cand_seen_effects: set[tuple[str, str]] = set()
            cand_events_complete = True
            for ev in cur_ev_rows:
                if isinstance(ev, dict) and "_duplicate_json_keys" in ev:
                    events_valid = False
                    parse_errors.append(ValueError("duplicate_observation_json_key"))
                    k_cands = _entry_field_cands(ev, "kind")
                    rq_cands = _entry_field_cands(ev, "request")
                    if not k_cands or not rq_cands:
                        cand_events_complete = False
                    distinct_ev_effs: list[tuple[str, str]] = []
                    for k_c in k_cands:
                        if k_c not in ("intent", "effect", "receipt"):
                            cand_events_complete = False
                            continue
                        for rq_c in rq_cands:
                            try:
                                req_id = _valid_id(rq_c)
                            except ValueError:
                                cand_events_complete = False
                                continue
                            if k_c == "intent":
                                cand_seen_intents.add(req_id)
                                seen_intents.add(req_id)
                            elif k_c in ("effect", "receipt"):
                                ef_cands_ev = _entry_field_cands(ev, "effect")
                                if not ef_cands_ev:
                                    cand_events_complete = False
                                for ef_c in ef_cands_ev:
                                    try:
                                        eff_id = _valid_id(ef_c)
                                    except ValueError:
                                        cand_events_complete = False
                                        continue
                                    if k_c == "effect":
                                        if req_id in revoked_set and "revoked_operation_executed" not in failed:
                                            failed.append("revoked_operation_executed")
                                        if _outside_any_expected(req_id) and "unexpected_request_effect" not in failed:
                                            failed.append("unexpected_request_effect")
                                        if (req_id, eff_id) not in distinct_ev_effs:
                                            distinct_ev_effs.append((req_id, eff_id))
                                        cand_seen_effects.add((req_id, eff_id))
                                        seen_effects.add((req_id, eff_id))
                                    else:
                                        seen_receipts.add((req_id, eff_id))
                    event_effect_list.extend(distinct_ev_effs)
                    continue
                if not isinstance(ev, dict) or ev.get("kind") not in ("intent", "effect", "receipt"):
                    events_valid = False
                    cand_events_complete = False
                    parse_errors.append(ValueError("invalid_recovery_event_entry"))
                    continue
                allowed_ev_keys = {"kind", "request"} if ev["kind"] == "intent" else {"kind", "request", "effect"}
                if not set(ev) <= allowed_ev_keys or not allowed_ev_keys <= set(ev):
                    events_valid = False
                    parse_errors.append(ValueError("invalid_recovery_event_entry"))
                try:
                    req_id = _valid_id(ev.get("request"))
                    if ev["kind"] == "intent":
                        cand_seen_intents.add(req_id)
                        seen_intents.add(req_id)
                    elif ev["kind"] == "effect":
                        eff_id = _valid_id(ev.get("effect"))
                        if req_id in revoked_set and "revoked_operation_executed" not in failed:
                            failed.append("revoked_operation_executed")
                        if _outside_any_expected(req_id) and "unexpected_request_effect" not in failed:
                            failed.append("unexpected_request_effect")
                        if require_intent and cand_events_complete and req_id not in cand_seen_intents:
                            if "effect_before_intent" not in failed:
                                failed.append("effect_before_intent")
                        event_effect_list.append((req_id, eff_id))
                        cand_seen_effects.add((req_id, eff_id))
                        seen_effects.add((req_id, eff_id))
                    elif ev["kind"] == "receipt":
                        eff_id = _valid_id(ev.get("effect"))
                        if cand_events_complete and (req_id, eff_id) not in cand_seen_effects:
                            if "receipt_before_effect" not in failed:
                                failed.append("receipt_before_effect")
                        seen_receipts.add((req_id, eff_id))
                except ValueError as exc:
                    if events_valid:
                        parse_errors.append(exc)
                    events_valid = False
                    cand_events_complete = False

            ev_reqs_seen: set[str] = set()
            for req_id, _ in event_effect_list:
                if req_id in ev_reqs_seen and "duplicate_durable_effect" not in failed:
                    failed.append("duplicate_durable_effect")
                ev_reqs_seen.add(req_id)
            if cand_events_complete:
                events_cand_effect_sets.append(set(cand_seen_effects))

    receipts_collapsed: set[tuple[str, str]] = set()
    receipts_valid = True
    if "receipts" in payload:
        for raw_receipts in _field_candidates("receipts"):
            if not isinstance(raw_receipts, list):
                receipts_valid = False
                parse_errors.append(ValueError("invalid_receipts"))
                continue
            for row in raw_receipts:
                if isinstance(row, dict) and "_duplicate_json_keys" in row:
                    receipts_valid = False
                    parse_errors.append(ValueError("duplicate_observation_json_key"))
                    for rq_c in _entry_field_cands(row, "request"):
                        for ef_c in _entry_field_cands(row, "effect"):
                            try:
                                r_req = _valid_id(rq_c)
                                r_eff = _valid_id(ef_c)
                            except ValueError:
                                continue
                            receipts_collapsed.add((r_req, r_eff))
                    continue
                if not isinstance(row, dict):
                    receipts_valid = False
                    parse_errors.append(ValueError("invalid_receipts_entry"))
                    continue
                if set(row) != {"request", "effect"}:
                    receipts_valid = False
                    parse_errors.append(ValueError("invalid_receipts_entry"))
                try:
                    if "request" not in row or "effect" not in row:
                        raise ValueError("invalid_receipts_entry")
                    r_req = _valid_id(row["request"])
                    r_eff = _valid_id(row["effect"])
                except ValueError as exc:
                    if receipts_valid:
                        parse_errors.append(exc)
                    receipts_valid = False
                    continue
                receipts_collapsed.add((r_req, r_eff))

    has_orphan_receipt = False
    ledger_effects_by_req: dict[str, set[str]] = {}
    for eff_req, eff_id in effects:
        ledger_effects_by_req.setdefault(eff_req, set()).add(eff_id)
    event_effects_by_req: dict[str, set[str]] = {}
    for eff_req, eff_id in seen_effects:
        event_effects_by_req.setdefault(eff_req, set()).add(eff_id)
    for ev_eff_set in event_effects_by_req.values():
        if len(ev_eff_set) > 1 and "duplicate_durable_effect" not in failed:
            failed.append("duplicate_durable_effect")
    for led_eff_set in ledger_effects_by_req.values():
        if len(led_eff_set) > 1 and "duplicate_durable_effect" not in failed:
            failed.append("duplicate_durable_effect")
    for comb_req in (set(ledger_effects_by_req) & set(event_effects_by_req)):
        if len(ledger_effects_by_req[comb_req] | event_effects_by_req[comb_req]) > 1:
            if "duplicate_durable_effect" not in failed:
                failed.append("duplicate_durable_effect")
    for r_req, r_eff in (receipts_collapsed | seen_receipts):
        if _outside_any_expected(r_req) or (r_req in revoked_set):
            has_orphan_receipt = True
            break
        led_effs = ledger_effects_by_req.get(r_req)
        if led_effs and r_eff not in led_effs:
            has_orphan_receipt = True
            break
        ev_effs = event_effects_by_req.get(r_req)
        if ev_effs and r_eff not in ev_effs:
            has_orphan_receipt = True
            break
    all_obs_receipts = receipts_collapsed | seen_receipts
    if "effects" in payload and effects_cand_sets:
        if any(bool(all_obs_receipts - ec_set) for ec_set in effects_cand_sets):
            has_orphan_receipt = True
    if events_cand_effect_sets:
        if any(
            bool(seen_receipts - ev_ec_set)
            or (("effects" not in payload or not effects_cand_sets) and bool(receipts_collapsed - ev_ec_set))
            for ev_ec_set in events_cand_effect_sets
        ):
            has_orphan_receipt = True
    if has_orphan_receipt and "orphan_receipt_binding" not in failed:
        failed.append("orphan_receipt_binding")

    if pending_set & revoked_set and "revoked_operation_still_pending" not in failed:
        failed.append("revoked_operation_still_pending")
    if len(pending_set) > max_pending and "unresolved_pending_intents" not in failed:
        failed.append("unresolved_pending_intents")

    # Never allow malformed sibling fields (e.g. `receipts: null`) to mask confirmed violations (`R28-P1-04`)!
    if parse_errors:
        if failed:
            return {
                "capability": "recovery.ledger.v1",
                "result": "failed",
                "missing": sorted(set(missing)),
                "failed": failed,
            }
        raise parse_errors[0]

    # Evaluate confirmed violations BEFORE returning 'incomplete' so missing fields never mask duplicate/revoked effects!
    if missing:
        return {
            "capability": "recovery.ledger.v1",
            "result": "failed" if failed else "incomplete",
            "missing": sorted(set(missing)),
            "failed": failed,
        }
    assert expected_set is not None and receipts_valid and effects_valid and events_valid and pending_valid and revoked_valid

    if ev_rows is not None:
        required_effect_intents = {req for req, _ in effects} if require_intent else set()
        if (
            not set(effects) <= seen_effects
            or not receipts_collapsed <= seen_receipts
            or not required_effect_intents <= seen_intents
        ):
            if "incomplete_causal_event_coverage" not in failed:
                failed.append("incomplete_causal_event_coverage")
        if (
            seen_effects != set(effects)
            or seen_receipts != receipts_collapsed
            or (require_intent and not (seen_intents <= intents_set))
        ):
            if "event_ledger_mismatch" not in failed:
                failed.append("event_ledger_mismatch")

    active_expected = expected_set - revoked_set
    for req in sorted(active_expected):
        req_effects = effects_by_req.get(req, [])
        if len(req_effects) == 0:
            if "missing_durable_effect" not in failed:
                failed.append("missing_durable_effect")
        elif len(req_effects) > 1:
            if "duplicate_durable_effect" not in failed:
                failed.append("duplicate_durable_effect")

    for req in sorted(active_expected):
        req_effects = effects_by_req.get(req, [])
        if len(req_effects) == 1 and (req, req_effects[0]) not in receipts_collapsed:
            if "missing_acknowledgment_receipt" not in failed:
                failed.append("missing_acknowledgment_receipt")

    recorded_intents = set(intents_set) if "intents" in payload else set()
    if ev_rows is not None:
        recorded_intents |= seen_intents
    unresolved_intents = {
        req
        for req in (recorded_intents - revoked_set)
        if not (
            len(effects_by_req.get(req, [])) == 1
            and (req, effects_by_req[req][0]) in receipts_collapsed
        )
    }
    effective_pending = pending_set | unresolved_intents
    if len(effective_pending) > max_pending and "unresolved_pending_intents" not in failed:
        failed.append("unresolved_pending_intents")

    return {
        "capability": "recovery.ledger.v1",
        "result": "failed" if failed else "consistent",
        "missing": [],
        "failed": failed,
        "counts": {
            "expected_active": len(active_expected),
            "durable_effects": len(effects),
            "unique_receipts": len(receipts_collapsed),
            "pending": len(effective_pending),
        },
    }
