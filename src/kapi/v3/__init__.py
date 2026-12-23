"""Persistent goals and cross-change continuations for Kapi.

Core modules:
- ``store``: SQLite WAL transactional state, CAS Goal/Task, Attempt leases,
  hard reserve/settle BudgetLedger, Evidence/Falsified-Route index, Checkpoints,
  and Human Approval queue.
- ``router``: Multi-vendor CLI & OpenAI-compatible Chinese/OSS model router with
  cost tiering and cross-vendor Generator != Verifier enforcement.
- ``oracle``: Independent read-only Oracle & Anti-Reward-Hacking verifier.
- ``registry``: HarnessGym cross-run qualified tool registry & bounded memory.
- ``daemon``: Crash-recoverable autonomous outer loop & Zero-Token Waiter.
- ``digest``: Executive Digest & local HTTP Mission Control dashboard.
- ``contracts``: Frozen OpenSpec requirements and impact predictions.
- ``series_store`` and ``series``: Version continuity and read-only comparisons.
- ``cli_v3``: CLI subcommand wiring.
"""

from __future__ import annotations

from .policy import WRITER_VERSION as V3_SCHEMA_VERSION

__all__ = ["V3_SCHEMA_VERSION"]
