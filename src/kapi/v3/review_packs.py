"""Diff-Triggered Built-in Domain Review Packs (`review_packs.py`, Kapi v3.3.0).

Pure-stdlib, versioned, zero-tax domain verification packs activated ONLY by deterministic
`domain_signals.extract_domain_context()` signals:
- Non-SQL / non-DB repositories: `active_packs == []` -> **0 extra prompt tokens**.
- Active SQL / DB / ORM diffs: injects compact, evidence-grounded verification checklists
  (<= 1,800 chars total across all active packs) covering:
  1. `read-write-parity`: Four-state boundary truth table (explicit true / explicit false /
     blank-whitespace / NULL or missing row; TRIM & collation parity) + end-to-end read/write
     consistency sweep across LEFT JOIN / COALESCE / batch queries / read caches.
  2. `sql-rdbms`: Real repo DDL & index verification, FOR UPDATE lock acquisition ordering,
     RC vs RR transaction snapshot visibility, and concurrent-loser zero-write invariants.
  3. `orm-tx-test`: ORM transaction & test-framework fidelity (conditional GORM supplement
     for SkipDefaultTransaction / SAVEPOINT / OnConflict bound-arg count, plus sqlmock &
     test-dialect divergence).
"""

from __future__ import annotations

from typing import Any

PACK_VERSION = 1
MAX_TOTAL_PACK_CHARS = 1800


def select_domain_packs(domain_context: dict[str, Any] | None) -> list[str]:
    """Deterministically select applicable built-in review pack IDs from `domain_context`."""
    if not isinstance(domain_context, dict) or not domain_context:
        return []
    raw_sig = domain_context.get("signals")
    sig: dict[str, Any] = raw_sig if isinstance(raw_sig, dict) else {}

    has_sql_ddl = bool(sig.get("has_sql_ddl"))
    has_sql_dml = bool(sig.get("has_sql_dml"))
    has_tx_or_lock = bool(sig.get("has_tx_or_lock"))
    has_four_state = bool(sig.get("has_four_state_or_parity"))
    has_orm_tx_test = bool(sig.get("has_orm_tx_or_test"))
    has_rw_siblings = bool(domain_context.get("read_write_siblings"))
    has_tables = bool(domain_context.get("touched_tables"))

    selected: list[str] = []
    if has_four_state or (has_sql_dml and (has_rw_siblings or has_tables)):
        selected.append("read-write-parity")
    if has_sql_ddl or has_tx_or_lock or has_sql_dml:
        selected.append("sql-rdbms")
    if has_orm_tx_test:
        selected.append("orm-tx-test")
    return selected


def format_domain_packs_for_prompt(
    pack_ids: list[str],
    domain_context: dict[str, Any] | None = None,
) -> str:
    """Render selected built-in domain packs within `MAX_TOTAL_PACK_CHARS` (0 chars when empty)."""
    if not pack_ids:
        return ""
    ctx = domain_context if isinstance(domain_context, dict) else {}
    dialects = [str(d) for d in (ctx.get("dialects") or ()) if d]
    orms = [str(o) for o in (ctx.get("orms") or ()) if o]

    meta_bits: list[str] = []
    if dialects:
        meta_bits.append(f"dialects={','.join(dialects)}")
    if orms:
        meta_bits.append(f"orms={','.join(orms)}")
    meta_s = f" ({'; '.join(meta_bits)})" if meta_bits else ""

    lines: list[str] = [
        f"## Diff-Triggered Domain Verification Packs (v{PACK_VERSION}: {', '.join(pack_ids)}){meta_s}",
        "Rule: Emit `high`/`critical` ONLY with concrete counterexample + exact `file:line`; downgrade unverified schema/isolation guesses to `medium` or `infra-oracle-gap`.",
    ]

    if "read-write-parity" in pack_ids:
        lines.append(
            "- **[read-write-parity]** Verify SQL/app parity across explicit true, explicit false, blank/whitespace, and `NULL` vs missing `LEFT JOIN` row (incl. `TRIM` & collation). "
            "For sparse/state write changes, sweep ALL `LEFT JOIN`/`COALESCE`/batch/cache readers and report concrete write->read divergence (anchor changed writer or mark cross-path break as `contract-break`)."
        )

    if "sql-rdbms" in pack_ids:
        dialect_note = (
            f"Check real repo DDL/migrations (dialect: {', '.join(dialects)})"
            if dialects
            else "Check real repo DDL/migrations (do not assume MySQL-only rules)"
        )
        lines.append(
            f"- **[sql-rdbms]** {dialect_note} before citing index/uniqueness/collation bugs. "
            "Audit `FOR UPDATE` lock order (deadlock/gap-lock/unindexed scan), `RC` vs `RR` snapshot visibility, and concurrent-loser zero-write invariants."
        )

    if "orm-tx-test" in pack_ids:
        gorm_extra = (
            " GORM/sqlmock: check `SkipDefaultTransaction`, nested `SAVEPOINT`, and `OnConflict` SQL/bind-arg count."
            if ("gorm" in orms or "sqlmock" in orms)
            else ""
        )
        lines.append(
            "- **[orm-tx-test]** Compare prod ORM tx/conflict config vs test mocks/dialects (arg counts, implicit tx wrappers, SQLite vs MySQL/PG gaps); flag only mismatches where tests pass broken prod behavior."
            + gorm_extra
        )

    rendered = "\n".join(lines)
    if len(rendered) > MAX_TOTAL_PACK_CHARS:
        # Never mid-line slice: keep whole lines within cap
        kept: list[str] = []
        used = 0
        for ln in lines:
            add_len = len(ln) + (1 if kept else 0)
            if used + add_len > MAX_TOTAL_PACK_CHARS:
                break
            kept.append(ln)
            used += add_len
        rendered = "\n".join(kept)
    return rendered
