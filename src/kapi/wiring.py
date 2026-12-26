"""Explicit, opt-in, reversible IDE ↔ Kapi discovery wiring (`kapi doctor --wire`).

Channels managed safely (always dry-run by default; idempotent `--apply`; zero-diff `--undo`):
- Cursor (`cursor`): `~/.cursor/skills/{kapi-goal,kapi-spec}`, single-instance `kapi` entry in
  `~/.cursor/mcp.json`, and `~/.cursor/rules/kapi.mdc`.
- T3Code (`t3`): detects `t3` binary + `T3CODE_HOME`; manages marked 6-line routing block in
  repo `AGENTS.md` (when inside a repo) or `~/.t3/AGENTS.md`.
- Antigravity (`agy`): verifies plugin-embedded `mcp_config.json` + `rules/kapi.md` (never touches
  `~/.gemini/GEMINI.md` and flags duplicate global MCP entries).
- Claude Code (`claude`): verifies single-instance plugin `.mcp.json` (flags duplicate global MCP);
  optional managed routing block in `~/.claude/CLAUDE.md` only when explicitly wired.
- Codex (`codex`): verifies single-instance plugin `.mcp.json` (flags duplicate global `[mcp_servers.kapi]`);
  optional managed routing block in `~/.codex/AGENTS.md` only when explicitly wired.
- Orca (`orca`): detects `orca` binary & reports hosted-client inheritance status.
- Kimi (`kimi`): detects `kimi` binary & reports Kimi plugin manifest availability.
"""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from typing import Any, Callable

MARKER_START = "<!-- kapi:managed:start -->"
MARKER_END = "<!-- kapi:managed:end -->"
ALL_HOSTS = ("agy", "claude", "codex", "cursor", "t3", "orca", "kimi")

ROUTING_BLOCK = f"""{MARKER_START}
## Kapi Meta-Harness Routing (Tier-0/1/2)
- **Tier 0 (Awareness)**: When `.kapi/` has an active goal or pending inbox item, inspect read-only via `kapi_goal_status` / `kapi_inbox_list` (never auto-approve human decisions).
- **Tier 1 (Suggest only)**: For frozen `openspec/changes/*`, overnight multi-task work (`>=3` tasks), or cross-repo verification, suggest `kapi goal from-spec --preview` once and wait for confirmation.
- **Tier 2 (Explicit)**: On `/kapi-goal`, `$kapi:kapi-goal`, or active goal continuation, follow the canonical Kapi workflow (`kapi task checkout/submit` or `kapi daemon run`).
- **Exclusions**: NEVER invoke or suggest Kapi for quick single-file bugfixes, simple Q&A, or ad-hoc single-turn edits; NEVER run Kapi hooks/MCP inside Kapi-spawned Workers/Verifiers (`KAPI_INTERNAL_SUBPROCESS`).
{MARKER_END}"""

CURSOR_RULE_MDC = f"""---
description: Kapi Meta-Harness routing for durable OpenSpec goals, clean-checkout Oracles, and human inbox inspection.
alwaysApply: false
---
{ROUTING_BLOCK}
"""


def _plugin_source_root() -> Path | None:
    cand = Path(__file__).resolve().parents[2] / "plugins" / "kapi"
    return cand if (cand / "skills" / "kapi-goal" / "SKILL.md").is_file() else None


def _upsert_marked_block(path: Path, block: str, *, apply: bool) -> dict[str, Any]:
    existed = path.is_file()
    old = path.read_text(encoding="utf-8") if existed else ""
    if MARKER_START in old and MARKER_END in old:
        s = old.index(MARKER_START)
        e = old.index(MARKER_END) + len(MARKER_END)
        new = old[:s] + block + old[e:]
    else:
        sep = "\n\n" if old and not old.endswith("\n\n") else ("\n" if old and not old.endswith("\n") else "")
        new = old + sep + block + "\n"
    changed = new != old
    if apply and changed:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(new, encoding="utf-8")
    return {"path": str(path), "action": "upsert_managed_block", "changed": changed, "applied": bool(apply and changed)}


def _remove_marked_block(path: Path, *, apply: bool) -> dict[str, Any]:
    if not path.is_file():
        return {"path": str(path), "action": "remove_managed_block", "changed": False, "applied": False}
    old = path.read_text(encoding="utf-8")
    if MARKER_START not in old or MARKER_END not in old:
        return {"path": str(path), "action": "remove_managed_block", "changed": False, "applied": False}
    s = old.index(MARKER_START)
    e = old.index(MARKER_END) + len(MARKER_END)
    before = old[:s].rstrip("\n")
    after = old[e:].lstrip("\n")
    new = (before + ("\n\n" + after if before and after else after) + "\n") if (before or after) else ""
    if apply:
        if not new:
            path.unlink(missing_ok=True)
        else:
            path.write_text(new, encoding="utf-8")
    return {"path": str(path), "action": "remove_managed_block", "changed": True, "applied": apply}


def _merge_cursor_mcp(mcp_path: Path, *, apply: bool, undo: bool) -> dict[str, Any]:
    existed = mcp_path.is_file()
    try:
        data = json.loads(mcp_path.read_text(encoding="utf-8")) if existed else {}
    except (OSError, json.JSONDecodeError):
        return {"path": str(mcp_path), "action": "cursor_mcp", "changed": False, "error": "invalid_json"}
    if not isinstance(data, dict):
        return {"path": str(mcp_path), "action": "cursor_mcp", "changed": False, "error": "non_object_json"}
    servers = data.get("mcpServers")
    if servers is None:
        servers = {}
        data["mcpServers"] = servers
    if not isinstance(servers, dict):
        return {"path": str(mcp_path), "action": "cursor_mcp", "changed": False, "error": "invalid_mcpServers"}
    desired = {"command": "kapi", "args": ["mcp"]}
    if undo:
        changed = "kapi" in servers
        if changed and apply:
            servers.pop("kapi", None)
            if not existed and not servers:
                mcp_path.unlink(missing_ok=True)
            else:
                mcp_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        return {"path": str(mcp_path), "action": "remove_cursor_mcp", "changed": changed, "applied": bool(apply and changed)}
    changed = servers.get("kapi") != desired
    if changed and apply:
        servers["kapi"] = desired
        mcp_path.parent.mkdir(parents=True, exist_ok=True)
        mcp_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return {"path": str(mcp_path), "action": "upsert_cursor_mcp", "changed": changed, "applied": bool(apply and changed)}


def _sync_cursor_skills(home: Path, *, apply: bool, undo: bool, plugin_root: Path | None) -> list[dict[str, Any]]:
    actions: list[dict[str, Any]] = []
    skills_dir = home / ".cursor" / "skills"
    for name in ("kapi-goal", "kapi-spec"):
        dst = skills_dir / name
        if undo:
            existed = dst.is_symlink() or dst.exists()
            if existed and apply:
                if dst.is_symlink() or dst.is_file():
                    dst.unlink(missing_ok=True)
                elif dst.is_dir() and (dst / ".kapi-managed").is_file():
                    shutil.rmtree(dst, ignore_errors=True)
            actions.append({"path": str(dst), "action": "remove_cursor_skill", "changed": existed, "applied": bool(apply and existed)})
            continue
        if plugin_root is None:
            actions.append({"path": str(dst), "action": "install_cursor_skill", "changed": False, "skipped": "plugin_source_not_found"})
            continue
        src = plugin_root / "skills" / name
        if not src.is_dir():
            continue
        already = dst.is_symlink() and dst.resolve() == src.resolve()
        if not already and apply:
            skills_dir.mkdir(parents=True, exist_ok=True)
            if dst.is_symlink() or dst.is_file():
                dst.unlink(missing_ok=True)
            elif dst.is_dir():
                shutil.rmtree(dst, ignore_errors=True)
            dst.symlink_to(src)
        actions.append({"path": str(dst), "action": "link_cursor_skill", "target": str(src), "changed": not already, "applied": bool(apply and not already)})
    return actions


def _has_global_mcp_entry(path: Path, key: str = "kapi") -> bool:
    if not path.is_file():
        return False
    try:
        raw = path.read_text(encoding="utf-8")
        if path.suffix == ".toml":
            return f"[mcp_servers.{key}]" in raw or f'[mcp_servers."{key}"]' in raw
        data = json.loads(raw)
        servers = data.get("mcpServers") if isinstance(data, dict) else None
        return isinstance(servers, dict) and key in servers
    except Exception:
        return False


def wire_hosts(
    *,
    home: Path,
    repo_root: Path | None = None,
    hosts: list[str] | None = None,
    apply: bool = False,
    undo: bool = False,
    which: Callable[[str], str | None] = shutil.which,
    plugin_root: Path | None = None,
) -> dict[str, Any]:
    """Plan, apply, or undo bidirectional Kapi discovery across selected hosts."""
    selected = [h.strip().lower() for h in (hosts or list(ALL_HOSTS)) if h.strip()]
    unknown = [h for h in selected if h not in ALL_HOSTS]
    if unknown:
        raise ValueError(f"unknown wiring host(s): {', '.join(unknown)} (valid: {', '.join(ALL_HOSTS)})")
    p_root = plugin_root if plugin_root is not None else _plugin_source_root()
    mode = "undo" if undo else ("apply" if apply else "dry_run")
    results: dict[str, dict[str, Any]] = {}

    for h in selected:
        if h == "cursor":
            bin_path = which("cursor-agent") or which("agent") or which("cursor")
            acts = _sync_cursor_skills(home, apply=apply, undo=undo, plugin_root=p_root)
            acts.append(_merge_cursor_mcp(home / ".cursor" / "mcp.json", apply=apply, undo=undo))
            rule_path = home / ".cursor" / "rules" / "kapi.mdc"
            if undo:
                ex = rule_path.is_file()
                if ex and apply:
                    rule_path.unlink(missing_ok=True)
                acts.append({"path": str(rule_path), "action": "remove_cursor_rule", "changed": ex, "applied": bool(apply and ex)})
            else:
                old = rule_path.read_text(encoding="utf-8") if rule_path.is_file() else ""
                ch = old != CURSOR_RULE_MDC
                if ch and apply:
                    rule_path.parent.mkdir(parents=True, exist_ok=True)
                    rule_path.write_text(CURSOR_RULE_MDC, encoding="utf-8")
                acts.append({"path": str(rule_path), "action": "write_cursor_rule", "changed": ch, "applied": bool(apply and ch)})
            results[h] = {"detected": bool(bin_path or (home / ".cursor").is_dir()), "binary": bin_path or "", "actions": acts}
        elif h == "t3":
            bin_path = which("t3") or which("t3code")
            target = (repo_root / "AGENTS.md") if repo_root is not None else (home / ".t3" / "AGENTS.md")
            act = _remove_marked_block(target, apply=apply) if undo else _upsert_marked_block(target, ROUTING_BLOCK, apply=apply)
            results[h] = {
                "detected": bool(bin_path or (home / ".t3").is_dir()),
                "binary": bin_path or "",
                "t3code_home": os.environ.get("T3CODE_HOME", ""),
                "discovery_mode": "first_class_outbound_and_agents_md",
                "actions": [act],
            }
        elif h == "agy":
            bin_path = which("agy")
            plugin_dir = home / ".gemini" / "config" / "plugins" / "kapi"
            dup = _has_global_mcp_entry(home / ".gemini" / "config" / "mcp_config.json")
            results[h] = {
                "detected": bool(bin_path or plugin_dir.is_dir()),
                "binary": bin_path or "",
                "plugin_mcp_embedded": (plugin_dir / "mcp_config.json").is_file(),
                "plugin_rules_embedded": (plugin_dir / "rules" / "kapi.md").is_file(),
                "duplicate_global_mcp": dup,
                "actions": [],
            }
        elif h == "claude":
            bin_path = which("claude")
            target = home / ".claude" / "CLAUDE.md"
            dup = _has_global_mcp_entry(home / ".claude.json")
            act = _remove_marked_block(target, apply=apply) if undo else _upsert_marked_block(target, ROUTING_BLOCK, apply=apply)
            results[h] = {"detected": bool(bin_path), "binary": bin_path or "", "duplicate_global_mcp": dup, "actions": [act]}
        elif h == "codex":
            bin_path = which("codex")
            target = home / ".codex" / "AGENTS.md"
            dup = _has_global_mcp_entry(home / ".codex" / "config.toml")
            act = _remove_marked_block(target, apply=apply) if undo else _upsert_marked_block(target, ROUTING_BLOCK, apply=apply)
            results[h] = {"detected": bool(bin_path), "binary": bin_path or "", "duplicate_global_mcp": dup, "actions": [act]}
        elif h == "orca":
            bin_path = which("orca")
            results[h] = {
                "detected": bool(bin_path),
                "binary": bin_path or "",
                "discovery_mode": "inherited_via_hosted_clients",
                "actions": [],
            }
        elif h == "kimi":
            bin_path = which("kimi")
            results[h] = {
                "detected": bool(bin_path),
                "binary": bin_path or "",
                "manifest_ready": bool(p_root and (p_root / ".kimi-plugin" / "plugin.json").is_file()),
                "actions": [],
            }

    return {"ok": True, "mode": mode, "hosts": results}
