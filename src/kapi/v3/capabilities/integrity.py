"""Typed referential integrity, write-scope boundary, and migration set conservation checker."""

from __future__ import annotations

import posixpath
from typing import Any


def _norm_scope_decl(path: str) -> str | None:
    if not isinstance(path, str) or not path or path != path.strip() or "\\" in path:
        return None
    if path.startswith("/"):
        return None
    norm = posixpath.normpath(path)
    if norm in (".", "..") or norm.startswith("../"):
        return None
    return norm


def _strict_rel_modified_path(path: Any) -> str | None:
    """Preserve POSIX filenames verbatim: never strip leading/trailing spaces or convert backslashes!"""
    if not isinstance(path, str) or not path or "\\" in path or path.startswith("/"):
        return None
    if path != path.strip():
        return None
    parts = path.split("/")
    if any(p in ("", ".", "..") for p in parts):
        return None
    return path


def _parse_partial_str_list(
    value: Any,
    err_code: str,
    parse_errors: list[ValueError],
    *,
    preserve_verbatim: bool = False,
) -> tuple[bool, list[str]]:
    if not isinstance(value, list):
        parse_errors.append(ValueError(err_code))
        return False, []
    out: list[str] = []
    all_ok = True
    for item in value:
        if not isinstance(item, str) or not item.strip():
            if all_ok:
                parse_errors.append(ValueError(err_code))
            all_ok = False
        else:
            out.append(item if preserve_verbatim else item.strip())
    return all_ok, out


def check_integrity(spec: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    """Verify source citations, revoked source exclusion, scope containment, and migration sets."""
    if not isinstance(spec, dict) or not isinstance(payload, dict):
        raise ValueError("invalid_integrity_input")

    allowed_spec_keys = {
        "check_citations",
        "allowed_write_scopes",
        "check_set_conservation",
        "allow_superset",
    }
    if not set(spec) <= allowed_spec_keys:
        raise ValueError("invalid_integrity_spec")
    for bool_key in ("check_citations", "check_set_conservation", "allow_superset"):
        if bool_key in spec and type(spec[bool_key]) is not bool:
            raise ValueError("invalid_integrity_spec")

    allowed_scopes: list[str] = []
    if "allowed_write_scopes" in spec:
        allowed_scopes_raw = spec["allowed_write_scopes"]
        if not isinstance(allowed_scopes_raw, list):
            raise ValueError("invalid_allowed_write_scopes")
        for raw_sc in allowed_scopes_raw:
            norm_sc = _norm_scope_decl(raw_sc)
            if norm_sc is None:
                raise ValueError("invalid_allowed_write_scopes")
            allowed_scopes.append(norm_sc)

    failed: list[str] = []
    missing: list[str] = []
    parse_errors: list[ValueError] = []
    if payload.get("_invalid_observation_file"):
        parse_errors.append(ValueError("invalid_observation_json"))
    payload_dups = payload.get("_duplicate_json_keys") if isinstance(payload.get("_duplicate_json_keys"), dict) else None
    if payload_dups is not None:
        parse_errors.append(ValueError("duplicate_observation_json_key"))

    def _int_field_cands(field_name: str) -> list[Any]:
        from . import json_strict_equal

        cands: list[Any] = []
        if field_name in payload:
            cands.append(payload[field_name])
        if payload_dups is not None and isinstance(payload_dups.get(field_name), list):
            for alt_v in payload_dups[field_name]:
                if not any(json_strict_equal(alt_v, ex) for ex in cands):
                    cands.append(alt_v)
        return cands

    if spec.get("check_citations", False):
        if "valid_sources" not in payload or "claims" not in payload:
            for k in ("valid_sources", "claims"):
                if k not in payload:
                    missing.append(k)
        if "withdrawn_sources" in payload:
            withdrawn: set[str] = set()
            for wd_c in _int_field_cands("withdrawn_sources"):
                _, wd_vals = _parse_partial_str_list(wd_c, "invalid_withdrawn_sources", parse_errors)
                withdrawn |= set(wd_vals)
        else:
            withdrawn = set()
        valid_source_sets: list[set[str]] = []
        if "valid_sources" in payload:
            for vs_c in _int_field_cands("valid_sources"):
                vs_ok, vs_vals = _parse_partial_str_list(vs_c, "invalid_valid_sources", parse_errors)
                if vs_ok:
                    valid_source_sets.append(set(vs_vals))
        if "claims" in payload:
            for claims in _int_field_cands("claims"):
                if not isinstance(claims, list):
                    parse_errors.append(ValueError("invalid_claims_list"))
                    continue
                for claim in claims:
                    if not isinstance(claim, dict):
                        parse_errors.append(ValueError("invalid_claim_entry"))
                        continue
                    if "_duplicate_json_keys" in claim:
                        parse_errors.append(ValueError("duplicate_observation_json_key"))
                    cdups = claim.get("_duplicate_json_keys")
                    src_lists: list[Any] = [claim.get("sources")]
                    if isinstance(cdups, dict) and isinstance(cdups.get("sources"), list):
                        from . import json_strict_equal as _jse_src

                        for alt_s in cdups["sources"]:
                            if not any(_jse_src(alt_s, ex) for ex in src_lists):
                                src_lists.append(alt_s)
                    for slist in src_lists:
                        s_ok, refs = _parse_partial_str_list(slist, "invalid_claim_entry", parse_errors)
                        if s_ok and not refs and "uncited_claim" not in failed:
                            failed.append("uncited_claim")
                        for ref in refs:
                            if ref in withdrawn:
                                if "withdrawn_source_cited" not in failed:
                                    failed.append("withdrawn_source_cited")
                            elif valid_source_sets and any(ref not in vs_set for vs_set in valid_source_sets):
                                if "dangling_evidence_reference" not in failed:
                                    failed.append("dangling_evidence_reference")

    if "allowed_write_scopes" in spec:
        if "modified_paths" not in payload:
            missing.append("modified_paths")
        else:
            for mod_paths in _int_field_cands("modified_paths"):
                if not isinstance(mod_paths, list):
                    parse_errors.append(ValueError("invalid_modified_paths"))
                    continue
                for raw_p in mod_paths:
                    norm_p = _strict_rel_modified_path(raw_p)
                    if norm_p is None or not allowed_scopes or not any(
                        norm_p == sc or norm_p.startswith(sc.rstrip("/") + "/")
                        for sc in allowed_scopes
                    ):
                        if "out_of_scope_modification" not in failed:
                            failed.append("out_of_scope_modification")

    if spec.get("check_set_conservation", False):
        if "before_ids" not in payload or "after_ids" not in payload:
            for k in ("before_ids", "after_ids"):
                if k not in payload:
                    missing.append(k)
        else:
            before_cands = [
                _parse_partial_str_list(bc, "invalid_migration_sets", parse_errors, preserve_verbatim=True)
                for bc in _int_field_cands("before_ids")
            ]
            after_cands = [
                _parse_partial_str_list(ac, "invalid_migration_sets", parse_errors, preserve_verbatim=True)
                for ac in _int_field_cands("after_ids")
            ]
            for b_ok, b_vals in before_cands:
                b_set = set(b_vals)
                for a_ok, a_vals in after_cands:
                    a_set = set(a_vals)
                    if a_ok and b_set and (b_set - a_set) and "lost_records_on_migration" not in failed:
                        failed.append("lost_records_on_migration")
                    if (
                        b_ok
                        and a_set
                        and not spec.get("allow_superset", False)
                        and (a_set - b_set)
                        and "unexpected_extra_records_on_migration" not in failed
                    ):
                        failed.append("unexpected_extra_records_on_migration")

    if parse_errors:
        if failed:
            return {
                "capability": "integrity.contract.v1",
                "result": "failed",
                "missing": missing,
                "failed": failed,
            }
        raise parse_errors[0]
    verdict = "failed" if failed else ("incomplete" if missing else "consistent")
    return {
        "capability": "integrity.contract.v1",
        "result": verdict,
        "missing": missing,
        "failed": failed,
    }
