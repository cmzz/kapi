"""Tests for Kapi 3.0 HarnessGym ToolRegistry and BoundedMemoryStore."""

from __future__ import annotations

from pathlib import Path

import pytest

from kapi.v3.registry import (
    MAX_MEMORY_INDEX_BYTES,
    MAX_MEMORY_INDEX_LINES,
    BoundedMemoryStore,
    SecretLeakageError,
    ToolRegistry,
)


def test_tool_registry_qualifies_good_tool_and_quarantines_bad_tool(tmp_path: Path) -> None:
    reg = ToolRegistry(tmp_path / "reg")

    good_script = tmp_path / "bench_helper.py"
    good_script.write_text("print('BENCH_OK')\n", encoding="utf-8")
    reg.register_candidate(
        name="bench-helper",
        script_path=good_script,
        test_cmd="python3 bench_helper.py",
        description="Fast micro-benchmark parser",
    )
    q_good = reg.qualify("bench-helper")
    assert q_good["status"] == "qualified"
    assert [t["name"] for t in reg.list_qualified()] == ["bench-helper"]

    # Tampering with qualified tool on disk hides it from list_qualified()
    Path(q_good["path"]).write_text("print('TAMPERED')\n", encoding="utf-8")
    assert reg.list_qualified() == []

    # Bad tool gets quarantined and is invisible to list_qualified()
    bad_script = tmp_path / "broken.py"
    bad_script.write_text("import sys; sys.exit(1)\n", encoding="utf-8")
    reg.register_candidate(
        name="broken-tool",
        script_path=bad_script,
        test_cmd="python3 broken.py",
        description="Broken tool",
    )
    q_bad = reg.qualify("broken-tool")
    assert q_bad["status"] == "quarantined"
    assert reg.list_qualified() == []


def test_bounded_memory_blocks_secrets_and_enforces_size_caps(tmp_path: Path) -> None:
    mem = BoundedMemoryStore(tmp_path / "mem")

    with pytest.raises(SecretLeakageError):
        mem.write_topic("creds", "Keys", "DEEPSEEK_API_KEY=sk-" + "12345678" * 3)

    with pytest.raises(SecretLeakageError):
        mem.consolidate(
            verified_facts=[("f1", "Title", "Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.abcdef123456")],
        )

    # Enforces < 200 lines & < 25KB even with 400 facts
    many_facts = [(f"fact-{i}", f"Fact {i}", "x" * 120) for i in range(400)]
    res = mem.consolidate(verified_facts=many_facts, falsified_routes=["commit abc: OOM on large input"])
    assert res["lines"] <= MAX_MEMORY_INDEX_LINES
    assert res["bytes"] <= MAX_MEMORY_INDEX_BYTES
