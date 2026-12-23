"""Cross-Run Qualified Tool Registry (HarnessGym) & Bounded Memory for Kapi 3.0.

Implements two Layer-3 memory pillars:
1. **ToolRegistry** ("The conversation resets, the registry does not"):
   5-stage lifecycle: register candidate -> qualify in a clean isolated temp
   workspace -> promote to ``qualified`` (with SHA-256) or ``quarantined``
   (invisible to future sessions) -> replay in subsequent runs.
2. **BoundedMemoryStore** (AutoDream-style consolidation):
   Maintains topic files and a strictly bounded ``MEMORY.md`` index
   (<200 lines and <25KB) while blocking secret leakage (API keys, private keys,
   bearer tokens) on every write.
"""

from __future__ import annotations

from kapi import __version__
from kapi import _legacy

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any


def default_registry_dir(db_path: Path | None = None) -> Path:
    """Canonical default HarnessGym ToolRegistry directory shared by CLI and daemon."""
    if db_path is not None and str(db_path) != ":memory:":
        candidate = Path(db_path).parent / "registry"
        if (candidate / "registry.json").is_file():
            return candidate
    return _legacy.prefer_existing(
        _legacy.home_dir() / "v3" / "registry",
        _legacy.legacy_home_dir() / "v3" / "registry",  # 1.0.0 及更早的 registry
    )


MAX_MEMORY_INDEX_LINES = 200
MAX_MEMORY_INDEX_BYTES = 25_000

_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("openai_or_anthropic_key", re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b")),
    ("github_pat", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("private_key_block", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("bearer_token", re.compile(r"(?i)Authorization\s*:\s*Bearer\s+[A-Za-z0-9._-]{16,}")),
)


class SecretLeakageError(ValueError):
    """Raised when a memory write contains credential/secret material."""


def scan_secrets(text: str) -> list[str]:
    """Return list of matched secret pattern names."""
    hits: list[str] = []
    for name, pat in _SECRET_PATTERNS:
        if pat.search(text):
            hits.append(name)
    return hits


def _sha256_path(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


class ToolRegistry:
    """Cross-run qualified tool registry with clean-sandbox qualification."""

    def __init__(self, root_dir: Path):
        self.root_dir = Path(root_dir)
        self.tools_dir = self.root_dir / "tools"
        self.quarantine_dir = self.root_dir / "quarantine"
        self.manifest_path = self.root_dir / "registry.json"
        self.tools_dir.mkdir(parents=True, exist_ok=True)
        self.quarantine_dir.mkdir(parents=True, exist_ok=True)

    def _load(self) -> dict[str, dict[str, Any]]:
        if not self.manifest_path.is_file():
            return {}
        return json.loads(self.manifest_path.read_text(encoding="utf-8"))

    def _save(self, data: dict[str, dict[str, Any]]) -> None:
        tmp = self.manifest_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.manifest_path)

    def register_candidate(
        self,
        *,
        name: str,
        script_path: Path,
        test_cmd: str,
        description: str,
    ) -> dict[str, Any]:
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}", name):
            raise ValueError(f"invalid tool name: {name!r}")
        src = Path(script_path).resolve()
        if not src.is_file():
            raise FileNotFoundError(f"tool script not found: {src}")
        content = src.read_text(encoding="utf-8", errors="replace")
        secret_hits = scan_secrets(content)
        if secret_hits:
            raise SecretLeakageError(f"tool script contains secrets: {secret_hits}")

        dest_dir = self.tools_dir / name
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest_file = dest_dir / src.name
        shutil.copy2(src, dest_file)
        digest = _sha256_path(dest_file)

        manifest = self._load()
        entry = {
            "name": name,
            "filename": src.name,
            "path": str(dest_file),
            "sha256": digest,
            "test_cmd": test_cmd,
            "description": description,
            "status": "candidate",
            "updated_at": time.time(),
        }
        manifest[name] = entry
        self._save(manifest)
        return entry

    def qualify(
        self,
        name: str,
        *,
        test_cmd: str | None = None,
        timeout_sec: int = 60,
    ) -> dict[str, Any]:
        """Run qualification test in an isolated clean temp dir with scrubbed env and immutable bytes."""
        manifest = self._load()
        if name not in manifest:
            raise KeyError(f"tool not registered: {name}")
        entry = manifest[name]
        tool_file = Path(entry["path"])
        if not tool_file.is_file():
            entry["status"] = "quarantined"
            entry["quarantine_reason"] = "missing_script"
            self._save(manifest)
            return entry

        # Snapshot immutable bytes BEFORE testing so promoted hash == exact tested bytes
        tested_bytes = tool_file.read_bytes()
        tested_sha256 = hashlib.sha256(tested_bytes).hexdigest()
        effective_cmd = test_cmd if test_cmd is not None else entry["test_cmd"]
        scrubbed_env = {"PATH": "/usr/bin:/bin:/opt/homebrew/bin:/usr/local/bin"}

        with tempfile.TemporaryDirectory(prefix=f"kapi-qualify-{name}-") as tmp:
            clean_dir = Path(tmp)
            copied = clean_dir / tool_file.name
            copied.write_bytes(tested_bytes)
            try:
                proc = subprocess.run(
                    effective_cmd,
                    shell=True,
                    cwd=str(clean_dir),
                    env=scrubbed_env,
                    capture_output=True,
                    text=True,
                    timeout=timeout_sec,
                    check=False,
                )
                ok = proc.returncode == 0
                reason = "" if ok else f"qualify_failed:rc={proc.returncode}:{(proc.stderr or proc.stdout)[-400:]}"
            except subprocess.TimeoutExpired:
                ok = False
                reason = f"qualify_timeout:{timeout_sec}s"

        entry["updated_at"] = time.time()
        if ok:
            # Write exact tested immutable bytes to a dedicated qualified path
            qual_dir = self.root_dir / "qualified" / name
            qual_dir.mkdir(parents=True, exist_ok=True)
            qual_file = qual_dir / tool_file.name
            qual_file.write_bytes(tested_bytes)
            entry["path"] = str(qual_file)
            entry["status"] = "qualified"
            entry["sha256"] = tested_sha256
            entry.pop("quarantine_reason", None)
        else:
            q_dest = self.quarantine_dir / f"{name}-{tool_file.name}"
            q_dest.write_bytes(tested_bytes)
            if tool_file.is_file() and tool_file != q_dest:
                tool_file.unlink(missing_ok=True)
            entry["path"] = str(q_dest)
            entry["status"] = "quarantined"
            entry["quarantine_reason"] = reason
        manifest[name] = entry
        self._save(manifest)
        return entry

    def quarantine(self, name: str, reason: str = "manual_quarantine") -> dict[str, Any]:
        manifest = self._load()
        if name not in manifest:
            raise KeyError(f"tool not registered: {name}")
        entry = manifest[name]
        entry["status"] = "quarantined"
        entry["quarantine_reason"] = reason
        entry["updated_at"] = time.time()
        manifest[name] = entry
        self._save(manifest)
        return entry

    def list_qualified(self) -> list[dict[str, Any]]:
        """Return only qualified tools whose on-disk SHA-256 still matches the manifest."""
        manifest = self._load()
        out: list[dict[str, Any]] = []
        for entry in manifest.values():
            if entry.get("status") != "qualified":
                continue
            p = Path(entry["path"])
            if not p.is_file() or _sha256_path(p) != entry.get("sha256"):
                continue
            out.append(entry)
        return sorted(out, key=lambda x: x["name"])

    def list_all(self) -> list[dict[str, Any]]:
        return sorted(self._load().values(), key=lambda x: x["name"])


class BoundedMemoryStore:
    """Cross-session topic memory + strictly bounded ``MEMORY.md`` index with secret guard."""

    def __init__(self, memory_dir: Path):
        self.memory_dir = Path(memory_dir)
        self.memory_dir.mkdir(parents=True, exist_ok=True)
        self.index_path = self.memory_dir / "MEMORY.md"

    def write_topic(self, slug: str, title: str, content: str) -> Path:
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}", slug):
            raise ValueError(f"invalid memory slug: {slug!r}")
        hits = scan_secrets(content) + scan_secrets(title)
        if hits:
            raise SecretLeakageError(f"refused to persist secret material: {sorted(set(hits))}")
        topic_path = self.memory_dir / f"{slug}.md"
        topic_path.write_text(f"# {title}\n\n{content.strip()}\n", encoding="utf-8")
        return topic_path

    def consolidate(
        self,
        *,
        verified_facts: list[tuple[str, str, str]],
        falsified_routes: list[str] | None = None,
    ) -> dict[str, Any]:
        """Rebuild ``MEMORY.md`` index strictly under 200 lines & 25KB (deduplicated)."""
        lines: list[str] = [f"# Kapi {__version__} Memory Index", ""]
        seen: set[str] = set()

        for slug, title, hook in verified_facts:
            key = f"fact:{slug}"
            if key in seen:
                continue
            seen.add(key)
            short_hook = " ".join(hook.split())[:140]
            if scan_secrets(short_hook) or scan_secrets(title):
                raise SecretLeakageError(f"secret detected in memory entry {slug!r}")
            lines.append(f"- [{title}]({slug}.md) — {short_hook}")

        if falsified_routes:
            lines.append("")
            lines.append("## Falsified Routes (Do Not Repeat)")
            for route in falsified_routes:
                clean = " ".join(route.split())[:160]
                if clean in seen:
                    continue
                seen.add(clean)
                if scan_secrets(clean):
                    raise SecretLeakageError("secret detected in falsified route")
                lines.append(f"- {clean}")

        # Enforce hard line & byte caps
        bounded: list[str] = []
        total_bytes = 0
        for line in lines:
            encoded_len = len((line + "\n").encode("utf-8"))
            if len(bounded) >= MAX_MEMORY_INDEX_LINES or total_bytes + encoded_len > MAX_MEMORY_INDEX_BYTES:
                break
            bounded.append(line)
            total_bytes += encoded_len

        rendered = "\n".join(bounded) + "\n"
        fd, tmp_name = tempfile.mkstemp(dir=str(self.memory_dir), prefix=".MEMORY.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(rendered)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_name, self.index_path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
        return {
            "index_path": str(self.index_path),
            "lines": len(bounded),
            "bytes": len(rendered.encode("utf-8")),
        }
