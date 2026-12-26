"""Shared process & RESULT-line primitives used by spec_pipeline and readonly_review."""

from __future__ import annotations

import re
import sys
from pathlib import Path

from . import _io

RESULT_REQUIRED_KEYS: dict[str, frozenset[str]] = {
    "implement": frozenset({"commit", "tasks", "tests", "summary"}),
    "fix": frozenset({
        "commit", "fixed", "tests", "summary",
        "categories_scanned", "regressions_added",
    }),
    "failure": frozenset({"commit", "tests", "summary", "notes"}),
    "spec_write": frozenset({"change", "artifacts", "validate", "summary"}),
    "spec_fix": frozenset({"change", "fixed", "validate", "summary"}),
    "spec_interrogate": frozenset({"change", "artifacts", "summary"}),
}


def _portable_timeout_bin(override: Path | None = None) -> Path:
    if override:
        return override
    p = Path.home() / ".local" / "bin" / "portable-timeout"
    if not p.is_file():
        raise FileNotFoundError(f"portable-timeout 未安装：{p}（请先运行 kapi init）")
    return p


def _is_failure_schema(parsed: dict) -> bool:
    return parsed.get("commit") == "-" and parsed.get("tests") == "fail"


def _missing_required_keys(parsed: dict, phase: str) -> list[str]:
    required = RESULT_REQUIRED_KEYS.get(phase, frozenset())
    return sorted(k for k in required if k not in parsed)


def _parse_result_line(text: str) -> dict | None:
    if "RESULT:" not in text:
        return None
    for line in reversed(text.splitlines()):
        line = line.strip()
        if not line.startswith("RESULT:"):
            continue
        rest = line[len("RESULT:") :].strip()
        out: dict[str, str] = {}
        tokens = re.split(r"\s+(?=[a-zA-Z_]+=)", rest)
        for tok in tokens:
            if "=" not in tok:
                continue
            k, _, v = tok.partition("=")
            out[k.strip()] = v.strip()
        return out
    return None


def _parse_and_validate_result_line(
    text: str, phase: str
) -> tuple[dict | None, list[str]]:
    parsed = _parse_result_line(text)
    if parsed is None:
        return None, []
    check_phase = "failure" if _is_failure_schema(parsed) else phase
    missing = _missing_required_keys(parsed, check_phase)
    return parsed, missing


def _emit_and_exit(result: dict) -> None:
    _io.emit(result)
    if not result.get("ok", False):
        sys.exit(1)
