"""Independent verification runner for Kapi v1.3.0 self-iteration Goal.

Runs core regression suites + all present `tests/test_v130_*.py` suites in a clean
isolated HOME so user-local ~/.codex/config.toml never perturbs default profile tests.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path


def main() -> int:
    repo = Path(__file__).resolve().parents[1]
    base_tests = [
        "tests/test_v120_harness_creativity.py",
        "tests/test_v111_runtime_ergonomics.py",
        "tests/test_v42_daemon_health.py",
        "tests/test_v3_store.py",
    ]
    v130_tests = sorted(str(p.relative_to(repo)) for p in (repo / "tests").glob("test_v130_*.py"))
    targets = [t for t in base_tests if (repo / t).is_file()] + v130_tests
    if not targets:
        print("No test targets found", file=sys.stderr)
        return 2
    with tempfile.TemporaryDirectory(prefix="kapi-verify-home-") as clean_home:
        env = dict(os.environ)
        env["HOME"] = clean_home
        env["OPENSPEC_TELEMETRY"] = "0"
        cmd = [sys.executable, "-m", "pytest", "-q", *targets]
        proc = subprocess.run(cmd, cwd=str(repo), env=env)
        return int(proc.returncode)


if __name__ == "__main__":
    raise SystemExit(main())
