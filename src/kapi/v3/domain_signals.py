"""0-Token Deterministic Persistence, DDL, Read/Write Sibling & ORM-Test Radar (`domain_signals.py`, Kapi v3.3.0).

Pure-stdlib, zero-LLM-token, two-stage persistence analyzer:
- Stage 1 (Fast Path): scans BOTH added (`+`) and removed (`-`) diff hunks across changed files
  using strict two-tier predicates (explicit SQL clauses OR DB/ORM import-corroborated calls) so
  non-SQL repositories pay 0ms discovery overhead and 0 extra prompt tokens.
- Stage 2 (Conditional): ONLY when Stage 1 fires, performs bounded committed-tree searches to
  surface:
  1. Real repository DDL / migration / schema files matching touched tables (`ddl_files`).
  2. Read/write sibling query, `LEFT JOIN`, `COALESCE`, batch, and cache paths referencing the
     same tables (`read_write_siblings`).
  3. Explicit `analysis_gaps` (truncation, dynamic SQL, external schema caveat).

Security & Adjudication Invariant:
- All outputs live under `impact_map["domain_context"]`, strictly isolated from
  `adjudicator.py._impact_corroborates()` so advisory targets NEVER inflate single-reviewer E1
  findings into blocking E2 rejects.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path
from typing import Any

from .review_plan import normalize_finding_path

_HUNK_HEADER_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")

_SQL_FILE_EXTS = (".sql", ".prisma")
_SKIP_NON_CODE_EXTS = (".md", ".markdown", ".rst", ".txt", ".lock", ".svg", ".png", ".jpg", ".gif", ".pdf", ".json", ".toml", ".yaml", ".yml")
_DDL_PATH_RE = re.compile(
    r"(?:^|/)(?:migrations?|migrate|schemas?|ddl|db|sql)(?:/|$)|\.(?:sql|prisma)$|schema\.rb$",
    re.IGNORECASE,
)

# Tier-1 Strong SQL syntax triggers (high precision — require SQL verb + clause pairing)
_SQL_DDL_RE = re.compile(
    r"\b(?:CREATE\s+(?:UNIQUE\s+)?(?:TABLE|INDEX)|ALTER\s+TABLE|DROP\s+(?:TABLE|INDEX)|ADD\s+(?:UNIQUE\s+)?(?:KEY|INDEX|CONSTRAINT)|PRIMARY\s+KEY|FOREIGN\s+KEY|COLLATE\s+[A-Za-z0-9_]+)\b",
    re.IGNORECASE,
)
_SQL_DML_RE = re.compile(
    r"(?:\bSELECT\b.{0,120}\bFROM\b|\bINSERT\s+(?:IGNORE\s+)?INTO\b|\bUPDATE\s+[`\"']?[A-Za-z_][A-Za-z0-9_.]*[`\"']?\s+SET\b|\bDELETE\s+FROM\b|\bLEFT\s+(?:OUTER\s+)?JOIN\b|\bRIGHT\s+(?:OUTER\s+)?JOIN\b|\bINNER\s+JOIN\b|\bCOALESCE\s*\(|\bIFNULL\s*\(|\bON\s+CONFLICT\b|\bON\s+DUPLICATE\s+KEY\s+UPDATE\b)",
    re.IGNORECASE,
)
_SQL_TX_LOCK_RE = re.compile(
    r"\b(?:FOR\s+UPDATE(?!\s+in\b)(?:\s+SKIP\s+LOCKED|\s+NOWAIT)?|FOR\s+SHARE(?!\s+in\b)|LOCK\s+IN\s+SHARE\s+MODE|SAVEPOINT\s+[A-Za-z_][A-Za-z0-9_]*|ROLLBACK\s+TO\s+(?:SAVEPOINT\s+)?[A-Za-z_]|SET\s+(?:SESSION\s+|GLOBAL\s+)?TRANSACTION\s+ISOLATION\s+LEVEL|ISOLATION\s+LEVEL\s+(?:READ\s+COMMITTED|REPEATABLE\s+READ|SERIALIZABLE)|TRANSACTION\s+ISOLATION\s+LEVEL\s+(?:READ\s+COMMITTED|REPEATABLE\s+READ|SERIALIZABLE))\b",
    re.IGNORECASE,
)
_SQL_FOUR_STATE_RE = re.compile(
    r"(?:\b(?:COALESCE|IFNULL|NULLIF|TRIM|LTRIM|RTRIM|CHAR_LENGTH)\s*\(|\bIS\s+(?:NOT\s+)?NULL\b|\bCOLLATE\b)",
    re.IGNORECASE,
)

# Tier-2 Corroborated DB/ORM imports (file-level context) + ORM/tx/test call patterns
_DB_IMPORT_RE = re.compile(
    r"""(?:"database/sql"|"gorm\.io/|"github\.com/jmoiron/sqlx|"entgo\.io/|"github\.com/jackc/pgx|"github\.com/DATA-DOG/go-sqlmock|"github\.com/go-sql-driver/mysql|\bsqlalchemy\b|\bpsycopg\b|\bpymysql\b|\bmysqlclient\b|\bprisma\b|\bdrizzle-orm\b|\btypeorm\b|\bknex\b|\bsequelize\b|\bkysely\b|\bbetter-sqlite3\b|\bsqlite3\b)""",
    re.IGNORECASE,
)
_ORM_TX_CALL_RE = re.compile(
    r"(?:\b(?:BeginTx|SkipDefaultTransaction|clause\.OnConflict|clause\.Locking|SavePoint|RollbackTo|sql\.TxOptions|IsolationLevel|sql\.LevelReadCommitted|sql\.LevelRepeatableRead|sql\.LevelSerializable|ExpectBegin|ExpectCommit|ExpectRollback|ExpectExec|ExpectQuery|sqlmock\.New|prisma\.\$transaction|sequelize\.transaction)\b|\.Transaction\s*\()"
)
_ORM_WRITE_OR_BOUNDARY_RE = re.compile(
    r"(?:\b(?:OnConflict|DoUpdates|DoNothing|UpdateColumn|FirstOrCreate|sql\.NullString|sql\.NullBool|sql\.NullInt|strings\.TrimSpace|TrimSpace|omitempty)\b|\b(?:Updates|Create|Delete|Assign|Omit|Select)\s*\()"
)
_TEST_FILE_RE = re.compile(r"(?:_test\.go$|(?:^|/)test_[^/]+\.py$|[^/]+_test\.py$|\.(?:test|spec)\.(?:ts|tsx|js|jsx|mjs|cjs)$)", re.IGNORECASE)

# Dialect & ORM detectors (strictly repo/file-evidenced!)
_DIALECT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("mysql", re.compile(r"\b(?:go-sql-driver/mysql|gorm\.io/driver/mysql|pymysql|mysqlclient|ON\s+DUPLICATE\s+KEY|LOCK\s+IN\s+SHARE\s+MODE|InnoDB|utf8mb4|AUTO_INCREMENT)\b", re.IGNORECASE)),
    ("postgres", re.compile(r"\b(?:jackc/pgx|lib/pq|gorm\.io/driver/postgres|psycopg|ON\s+CONFLICT\s*\(|ILIKE|JSONB|BIGSERIAL)\b", re.IGNORECASE)),
    ("sqlite", re.compile(r"\b(?:gorm\.io/driver/sqlite|mattn/go-sqlite3|modernc\.org/sqlite|better-sqlite3|sqlite3|PRAGMA\s+journal_mode)\b", re.IGNORECASE)),
)
_ORM_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("gorm", re.compile(r"\b(?:gorm\.io/gorm|SkipDefaultTransaction|clause\.OnConflict|clause\.Locking)\b")),
    ("sqlmock", re.compile(r"\b(?:DATA-DOG/go-sqlmock|sqlmock\.New|ExpectExec|ExpectQuery)\b")),
    ("sqlx", re.compile(r"\b(?:jmoiron/sqlx)\b")),
    ("sqlalchemy", re.compile(r"\b(?:sqlalchemy)\b", re.IGNORECASE)),
    ("prisma", re.compile(r"\b(?:@prisma/client|prisma\.\$transaction)\b")),
    ("drizzle", re.compile(r"\b(?:drizzle-orm)\b")),
    ("kysely", re.compile(r"\b(?:kysely)\b")),
)

# Table name extractors from SQL & Go/ORM code (explicit ORM declarations prioritized over SQL regex!)
_SQL_TABLE_RE = re.compile(
    r"\b(?:FROM|JOIN|INTO|UPDATE|ALTER\s+TABLE|CREATE\s+TABLE(?:\s+IF\s+NOT\s+EXISTS)?|CREATE\s+(?:UNIQUE\s+)?INDEX\s+(?:IF\s+NOT\s+EXISTS\s+)?[`\"']?[A-Za-z_][A-Za-z0-9_]*[`\"']?\s+ON)\s+[`\"']?(?:[A-Za-z_][A-Za-z0-9_]*\.)?([A-Za-z_][A-Za-z0-9_]{2,63})[`\"']?",
    re.IGNORECASE,
)
_NON_SQL_IMPORT_OR_COMMENT_RE = re.compile(
    r"^\s*(?:from\s+[A-Za-z_][A-Za-z0-9_.]*\s+import\b|import\s+.+\s+from\b|#|//|/\*|\*)"
)
_SQL_LINE_CORROBORATOR_RE = re.compile(
    r"\b(?:SELECT|INSERT|UPDATE|DELETE|CREATE\s+(?:UNIQUE\s+)?(?:TABLE|INDEX)|ALTER\s+TABLE|LEFT\s+(?:OUTER\s+)?JOIN|INNER\s+JOIN|RIGHT\s+JOIN|FROM\s+[`\"']?[A-Za-z_][A-Za-z0-9_]*[`\"']?\s+(?:WHERE|JOIN|AS|LEFT|INNER|RIGHT|ORDER|GROUP|LIMIT|SET|ON))\b",
    re.IGNORECASE,
)
_GO_TABLENAME_RE = re.compile(
    r"""TableName\s*\(\s*\)\s*string\s*\{\s*return\s+["'`]([A-Za-z_][A-Za-z0-9_]{2,63})["'`]"""
)
_ORM_TABLE_CALL_RE = re.compile(r"""\.Table\s*\(\s*["'`]([A-Za-z_][A-Za-z0-9_]{2,63})["'`]\s*\)""")

_TABLE_STOPWORDS = frozenset({
    "select", "from", "where", "values", "set", "and", "or", "not", "null", "true", "false",
    "inner", "left", "right", "outer", "join", "group", "order", "limit", "offset", "having",
    "union", "all", "distinct", "case", "when", "then", "else", "end", "as", "on", "in", "is",
    "exists", "between", "like", "into", "update", "delete", "insert", "create", "alter", "drop",
    "table", "index", "key", "primary", "foreign", "unique", "constraint", "default", "begin",
    "commit", "rollback", "savepoint", "data", "item", "items", "type", "types", "value",
    "status", "config", "test", "tests", "info", "temp", "tmp", "result", "results", "error",
    "dual", "information_schema", "conflict", "duplicate",
})

_READER_LINE_RE = re.compile(
    r"(?:\b(?:LEFT\s+(?:OUTER\s+)?JOIN|JOIN|SELECT|Batch|MGet|Cache|Redis)\b|\b(?:COALESCE|IFNULL|Find|First|Take|Scan|Pluck|Preload|Query|QueryRow|QueryContext|QueryRowContext)\s*\()",
    re.IGNORECASE,
)

_MAX_SCAN_FILES = 60
_MAX_DDL_FILES = 8
_MAX_SIBLINGS = 16
_MAX_TABLES = 8
_MAX_TX_SITES = 10


def _git(repo_root: Path, *args: str, timeout: int = 20) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_OPTIONAL_LOCKS"] = "0"
    return subprocess.run(
        ["git", "-C", str(repo_root), "-c", "core.hooksPath=/dev/null", "--no-optional-locks", "--literal-pathspecs", *args],
        cwd=str(repo_root) if repo_root.is_dir() else None,
        env=env,
        capture_output=True,
        text=True,
        errors="replace",
        timeout=timeout,
        check=False,
    )


def _git_show(repo_root: Path, ref: str, rel_path: str) -> str | None:
    proc = _git(repo_root, "show", f"{ref}:{rel_path}")
    return proc.stdout if proc.returncode == 0 else None


def _changed_hunk_lines(
    repo_root: Path, base_sha: str, candidate_sha: str, rel_path: str
) -> list[tuple[str, int, str]]:
    """Return BOTH added (`'+'`) and removed (`'-'`) diff lines as `(side, lineno, text)`.

    Tracks `in_hunk` state explicitly so deleted SQL comments (`-- comment`, rendered as `--- comment`)
    are NEVER mistaken for diff file headers!
    """
    proc = _git(
        repo_root,
        "diff",
        "--no-ext-diff",
        "--no-renames",
        "-U0",
        f"{base_sha}..{candidate_sha}",
        "--",
        rel_path,
    )
    if proc.returncode != 0:
        return []
    out: list[tuple[str, int, str]] = []
    old_ln = 0
    new_ln = 0
    in_hunk = False
    for ln in (proc.stdout or "").splitlines():
        if ln.startswith("diff --git "):
            in_hunk = False
            continue
        m = _HUNK_HEADER_RE.match(ln)
        if m:
            old_ln = int(m.group(1))
            new_ln = int(m.group(3))
            in_hunk = True
            continue
        if not in_hunk:
            continue
        if ln.startswith("+"):
            out.append(("+", new_ln, ln[1:]))
            new_ln += 1
        elif ln.startswith("-"):
            out.append(("-", old_ln, ln[1:]))
            old_ln += 1
    return out


def _extract_tables_from_text(text: str, *, is_sql_file: bool = False) -> list[str]:
    """Extract table/model names, prioritizing explicit ORM declarations and SQL-corroborated lines."""
    found: list[str] = []

    def _add(raw_name: str) -> None:
        raw = raw_name.strip()
        low = raw.lower()
        if len(raw) < 3 or low in _TABLE_STOPWORDS or low.isdigit():
            return
        if raw not in found:
            found.append(raw)

    # 1. Explicit ORM table declarations ALWAYS take priority over generic SQL text regex (skipping comments!)
    active_lines = [
        line for line in text.splitlines() if is_sql_file or not _NON_SQL_IMPORT_OR_COMMENT_RE.match(line)
    ]
    uncommented = "\n".join(active_lines)
    for pat in (_GO_TABLENAME_RE, _ORM_TABLE_CALL_RE):
        for m in pat.finditer(uncommented):
            _add(m.group(1))

    # 2. SQL clause extraction: require SQL corroboration on non-SQL source files
    for line in active_lines:
        if not is_sql_file and not _SQL_LINE_CORROBORATOR_RE.search(line):
            continue
        for m in _SQL_TABLE_RE.finditer(line):
            _add(m.group(1))
    return found


def _classify_reader_kind(line_text: str) -> str:
    low = line_text.lower()
    if "left join" in low or "left outer join" in low or " join " in low:
        return "join_reader"
    if "coalesce(" in low or "ifnull(" in low:
        return "coalesce_reader"
    if "redis" in low or "cache" in low or "mget" in low:
        return "cache_path"
    if "batch" in low or " in (" in low or " in ?" in low:
        return "batch_reader"
    return "query_reader"


def _discover_repo_ddl_files(
    repo_root: Path,
    candidate_sha: str,
    touched_tables: list[str],
) -> tuple[list[dict[str, Any]], int, bool]:
    """Find tracked DDL/migration/schema files in `candidate_sha`, searching in bounded batches."""
    ls_proc = _git(repo_root, "ls-tree", "-r", "--name-only", "-z", candidate_sha)
    if ls_proc.returncode != 0:
        return [], 0, False
    ddl_candidates = [
        normalize_finding_path(p)
        for p in (ls_proc.stdout or "").split("\0")
        if p.strip() and _DDL_PATH_RE.search(p) and not p.lower().endswith((".md", ".txt", ".json", ".toml"))
    ]
    ddl_candidates = sorted(set(p for p in ddl_candidates if p))
    if not ddl_candidates:
        return [], 0, False

    max_searched = 600
    search_pool = ddl_candidates[-max_searched:] if len(ddl_candidates) > max_searched else ddl_candidates
    truncated_pool = len(ddl_candidates) > max_searched
    batch_size = 100

    matched: list[dict[str, Any]] = []
    seen_files: set[str] = set()
    # Search across bounded batches (newest/last migrations included!) for touched table declarations
    for tbl in touched_tables[:_MAX_TABLES]:
        for start in range(0, len(search_pool), batch_size):
            batch = search_pool[start : start + batch_size]
            g_proc = _git(repo_root, "grep", "-n", "-i", "-I", "-F", "-e", tbl, candidate_sha, "--", *batch)
            if g_proc.returncode != 0:
                continue
            for ln in (g_proc.stdout or "").splitlines():
                parts = ln.split(":", 3)
                if len(parts) < 4:
                    continue
                fp = normalize_finding_path(parts[1])
                if not fp or fp in seen_files:
                    continue
                snippet = parts[3].strip()
                if not _SQL_DDL_RE.search(snippet):
                    continue
                try:
                    lineno = int(parts[2])
                except ValueError:
                    lineno = 1
                seen_files.add(fp)
                matched.append({"file": fp, "line": lineno, "table": tbl, "snippet": snippet[:120]})
                if len(matched) >= _MAX_DDL_FILES:
                    break
            if len(matched) >= _MAX_DDL_FILES:
                break
        if len(matched) >= _MAX_DDL_FILES:
            break

    # If no specific table matched, still surface latest migration/schema files as DDL entry points
    if not matched:
        for fp in reversed(search_pool):
            if fp.endswith(_SQL_FILE_EXTS) or "schema" in fp.lower() or "migration" in fp.lower():
                matched.append({"file": fp, "line": 1, "table": None, "snippet": "repo schema/migration file"})
                seen_files.add(fp)
                if len(matched) >= _MAX_DDL_FILES:
                    break

    omitted = max(0, len(ddl_candidates) - len(seen_files))
    return matched, omitted, truncated_pool


def _find_read_write_siblings(
    repo_root: Path,
    candidate_sha: str,
    touched_tables: list[str],
    changed_files: set[str],
) -> tuple[list[dict[str, Any]], int]:
    """Discover untouched read/join/coalesce/batch/cache siblings (including `.sql` query files) for `touched_tables`."""
    siblings: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, int]] = set()
    total_hits = 0

    for tbl in touched_tables[:_MAX_TABLES]:
        # Skip overly short names to avoid noisy grep hits
        if len(tbl) < 4:
            continue
        g_proc = _git(repo_root, "grep", "-n", "-I", "-F", "-w", "-e", tbl, candidate_sha, "--")
        if g_proc.returncode != 0:
            continue
        per_tbl = 0
        for ln in (g_proc.stdout or "").splitlines():
            parts = ln.split(":", 3)
            if len(parts) < 4:
                continue
            fp = normalize_finding_path(parts[1])
            if not fp or fp in changed_files:
                continue
            low_fp = fp.lower()
            if low_fp.startswith(("docs/", "openspec/", ".kapi/")) or low_fp.endswith(_SKIP_NON_CODE_EXTS):
                continue
            if _TEST_FILE_RE.search(fp):
                continue
            snippet = parts[3].strip()
            if fp.endswith(_SQL_FILE_EXTS) and _SQL_DDL_RE.search(snippet):
                continue
            if not _READER_LINE_RE.search(snippet):
                continue
            try:
                lineno = int(parts[2])
            except ValueError:
                continue
            if (fp, lineno) in seen_keys:
                continue
            seen_keys.add((fp, lineno))
            total_hits += 1
            if len(siblings) < _MAX_SIBLINGS and per_tbl < 6:
                siblings.append({
                    "table": tbl,
                    "file": fp,
                    "line": lineno,
                    "relation": _classify_reader_kind(snippet),
                    "snippet": snippet[:120],
                })
                per_tbl += 1

    omitted = max(0, total_hits - len(siblings))
    return siblings, omitted


def extract_domain_context(
    repo_root: Path,
    base_sha: str,
    candidate_sha: str,
    *,
    changed_files: list[str] | None = None,
) -> dict[str, Any]:
    """Compute 0-token persistence/DDL/read-write/ORM-test context for `base_sha..candidate_sha`.

    Returns an empty dict `{}` for non-SQL/non-DB diffs so non-DB repos incur 0ms Stage-2 overhead
    and 0 extra prompt bytes!
    """
    if (base_sha and base_sha.startswith("-")) or (candidate_sha and candidate_sha.startswith("-")):
        return {}
    root = Path(repo_root).resolve()
    raw_files = list(changed_files or [])
    if not raw_files and base_sha and candidate_sha and base_sha != candidate_sha:
        nf = _git(root, "diff", "--no-ext-diff", "--no-renames", "--name-only", "-z", f"{base_sha}..{candidate_sha}")
        if nf.returncode == 0:
            raw_files = [normalize_finding_path(p) for p in (nf.stdout or "").split("\0") if p.strip()]
    else:
        raw_files = [normalize_finding_path(p) for p in raw_files if normalize_finding_path(p)]

    # Filter out docs/configs FIRST (never let markdown/lockfiles starve SQL/DB files behind a cap!)
    eligible: list[str] = []
    for fp in raw_files:
        low = fp.lower()
        if low.startswith(("docs/", "openspec/", ".kapi/")) or low.endswith(_SKIP_NON_CODE_EXTS):
            continue
        eligible.append(fp)

    # Prioritize `.sql` / migrations / schema files before general source files
    eligible.sort(key=lambda p: (0 if _DDL_PATH_RE.search(p) else 1, p))
    omitted_files = max(0, len(eligible) - _MAX_SCAN_FILES)
    scan_files = eligible[:_MAX_SCAN_FILES]
    changed_set = set(raw_files)

    has_sql_ddl = False
    has_sql_dml = False
    has_tx_or_lock = False
    has_four_state_or_parity = False
    has_orm_tx_or_test = False
    dialects: set[str] = set()
    orms: set[str] = set()
    hunk_tables: list[str] = []
    file_tables: list[str] = []
    tx_lock_sites: list[dict[str, Any]] = []
    orm_test_sites: list[dict[str, Any]] = []
    analysis_gaps: list[str] = []

    if omitted_files > 0:
        analysis_gaps.append(f"diff_file_scan_capped:{omitted_files}_files_omitted")

    for rel in scan_files:
        is_sql_file = rel.lower().endswith(_SQL_FILE_EXTS)
        is_test_file = bool(_TEST_FILE_RE.search(rel))
        hunk_lines = _changed_hunk_lines(root, base_sha, candidate_sha, rel)
        if not hunk_lines and not is_sql_file:
            continue

        # Read candidate (and base when deleted lines exist) to check DB/ORM import corroboration & dialects!
        cand_src = _git_show(root, candidate_sha, rel)
        base_src = ""
        has_deleted_lines = any(side == "-" for side, _, _ in hunk_lines)
        if cand_src is None or has_deleted_lines:
            base_src = _git_show(root, base_sha, rel) or ""
        src = cand_src if cand_src is not None else base_src
        has_db_import = is_sql_file or bool(_DB_IMPORT_RE.search(src)) or (has_deleted_lines and bool(_DB_IMPORT_RE.search(base_src)))

        file_has_sql_signal = is_sql_file
        if is_sql_file:
            has_sql_ddl = True
            for tbl in _extract_tables_from_text(src, is_sql_file=True):
                if tbl not in file_tables:
                    file_tables.append(tbl)

        for side, lineno, text in hunk_lines:
            if _SQL_DDL_RE.search(text):
                has_sql_ddl = True
                file_has_sql_signal = True
            if _SQL_DML_RE.search(text):
                has_sql_dml = True
                file_has_sql_signal = True
            if _SQL_TX_LOCK_RE.search(text):
                has_tx_or_lock = True
                file_has_sql_signal = True
                if len(tx_lock_sites) < _MAX_TX_SITES:
                    tx_lock_sites.append({"file": rel, "line": lineno, "side": side, "snippet": text.strip()[:120]})
            if _SQL_FOUR_STATE_RE.search(text) and (is_sql_file or has_db_import or _SQL_DML_RE.search(text)):
                has_four_state_or_parity = True
                file_has_sql_signal = True

            # Tier-2 corroborated ORM / tx / mock signals (ONLY when file has DB/ORM import or explicit SQL!)
            if has_db_import:
                if _ORM_TX_CALL_RE.search(text):
                    has_tx_or_lock = True
                    has_orm_tx_or_test = True
                    if len(tx_lock_sites) < _MAX_TX_SITES:
                        tx_lock_sites.append({"file": rel, "line": lineno, "side": side, "snippet": text.strip()[:120]})
                    if is_test_file and len(orm_test_sites) < _MAX_TX_SITES:
                        orm_test_sites.append({"file": rel, "line": lineno, "side": side, "snippet": text.strip()[:120]})
                elif _ORM_WRITE_OR_BOUNDARY_RE.search(text):
                    has_four_state_or_parity = True
                    if is_test_file:
                        has_orm_tx_or_test = True
                        if len(orm_test_sites) < _MAX_TX_SITES:
                            orm_test_sites.append({"file": rel, "line": lineno, "side": side, "snippet": text.strip()[:120]})
                elif is_test_file and (_SQL_DML_RE.search(text) or _SQL_TX_LOCK_RE.search(text)):
                    has_orm_tx_or_test = True
                    if len(orm_test_sites) < _MAX_TX_SITES:
                        orm_test_sites.append({"file": rel, "line": lineno, "side": side, "snippet": text.strip()[:120]})

            if has_db_import or file_has_sql_signal:
                for tbl in _extract_tables_from_text(text, is_sql_file=is_sql_file):
                    if tbl not in hunk_tables:
                        hunk_tables.append(tbl)

        if has_db_import or file_has_sql_signal:
            # Prioritize explicit ORM table declarations & SQL lines in the enclosing file if SQL/ORM changed
            if any(
                _SQL_DML_RE.search(t) or _SQL_DDL_RE.search(t) or _SQL_TX_LOCK_RE.search(t) or _ORM_TX_CALL_RE.search(t) or _ORM_WRITE_OR_BOUNDARY_RE.search(t)
                for _, _, t in hunk_lines
            ):
                for tbl in _extract_tables_from_text(src, is_sql_file=is_sql_file):
                    if tbl not in file_tables:
                        file_tables.append(tbl)
            combined_src = src + ("\n" + base_src if base_src else "")
            for dname, dpat in _DIALECT_PATTERNS:
                if dpat.search(combined_src):
                    dialects.add(dname)
            for oname, opat in _ORM_PATTERNS:
                if opat.search(combined_src):
                    orms.add(oname)

    # Fast-path exit: zero persistence signals -> return empty dict (0ms Stage 2, 0 prompt tokens!)
    any_signal = has_sql_ddl or has_sql_dml or has_tx_or_lock or has_four_state_or_parity or has_orm_tx_or_test
    if not any_signal:
        return {}

    touched_tables = list(dict.fromkeys([*hunk_tables, *file_tables]))[:_MAX_TABLES]

    # Stage 2: Conditional repo-wide DDL & read/write sibling discovery
    ddl_files, ddl_omitted, ddl_pool_truncated = _discover_repo_ddl_files(root, candidate_sha, touched_tables)
    rw_siblings, rw_omitted = _find_read_write_siblings(root, candidate_sha, touched_tables, changed_set)
    if not ddl_files:
        analysis_gaps.append("no_repo_ddl_found:verify_schema_and_indexes_carefully")
    if ddl_pool_truncated:
        analysis_gaps.append("ddl_search_pool_capped:latest_600_files_searched")
    if ddl_omitted > 0:
        analysis_gaps.append(f"ddl_files_truncated:{ddl_omitted}_omitted")
    if rw_omitted > 0:
        analysis_gaps.append(f"read_write_siblings_truncated:{rw_omitted}_omitted")
    analysis_gaps.append("dynamic_sql_and_external_caches_not_statically_exhaustive")

    return {
        "signals": {
            "has_sql_ddl": has_sql_ddl,
            "has_sql_dml": has_sql_dml,
            "has_tx_or_lock": has_tx_or_lock,
            "has_four_state_or_parity": has_four_state_or_parity,
            "has_orm_tx_or_test": has_orm_tx_or_test,
        },
        "dialects": sorted(dialects),
        "orms": sorted(orms),
        "touched_tables": touched_tables,
        "ddl_files": ddl_files,
        "ddl_omitted": ddl_omitted,
        "read_write_siblings": rw_siblings,
        "read_write_omitted": rw_omitted,
        "tx_lock_sites": tx_lock_sites,
        "orm_test_sites": orm_test_sites,
        "analysis_gaps": sorted(set(analysis_gaps))[:8],
    }
