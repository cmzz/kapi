"""Explicit, opt-in, ownership-tracked, byte-exact reversible IDE discovery wiring (`kapi doctor --wire`).

Defaults to dry-run; `--apply` is idempotent and refuses to clobber unmanaged user assets;
`--undo` restores exact prior bytes when unmodified after apply, and strips ONLY Kapi's
managed block/entry/files while preserving any post-apply user edits or additions.
"""

from __future__ import annotations

import base64
import hashlib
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
- **Tier 1 (Suggest only)**: For frozen `openspec/changes/*`, overnight multi-task work (`>=3` tasks), or cross-repo verification, suggest `kapi goal from-spec --change <change-id>` (preview default) once and wait for confirmation.
- **Tier 2 (Explicit)**: On `/kapi-goal`, `$kapi:kapi-goal`, or active goal continuation, follow the canonical Kapi workflow (`kapi task checkout/submit` or `kapi daemon run`).
- **Exclusions**: NEVER invoke or suggest Kapi for quick single-file bugfixes, simple Q&A, or ad-hoc single-turn edits; NEVER run Kapi hooks/MCP inside Kapi-spawned Workers/Verifiers (`KAPI_INTERNAL_SUBPROCESS`).
{MARKER_END}"""

CURSOR_RULE_MDC = f"""---
description: Kapi Meta-Harness routing for durable OpenSpec goals, clean-checkout Oracles, and human inbox inspection.
alwaysApply: false
---
{ROUTING_BLOCK}
"""


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()

def _state_path(home: Path) -> Path:
    return home / ".kapi" / "wiring-state.json"

def _load_state(home: Path) -> dict[str, Any]:
    p = _state_path(home)
    if p.is_file():
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(d, dict):
                return {"files": dict(d.get("files") or {}), "cursor_skills": dict(d.get("cursor_skills") or {}), "cursor_mcp": dict(d.get("cursor_mcp") or {})}
        except (OSError, json.JSONDecodeError):
            pass
    return {"files": {}, "cursor_skills": {}, "cursor_mcp": {}}

def _save_state(home: Path, state: dict[str, Any]) -> None:
    p = _state_path(home)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _load_skill_payloads(plugin_root: Path | None) -> dict[str, tuple[str, bytes]]:
    """Load (SKILL.md, references/<name>.md) from source checkout or installed wheel resources."""
    out: dict[str, tuple[str, bytes]] = {}
    pkg_skills = Path(__file__).resolve().parent / "v3" / "static" / "skills"
    src_root = plugin_root or (Path(__file__).resolve().parents[2] / "plugins" / "kapi")
    for name in ("kapi-goal", "kapi-spec"):
        src_skill = src_root / "skills" / name / "SKILL.md"
        src_cmd = src_root / "commands" / f"{name}.md"
        pkg_skill = pkg_skills / name / "SKILL.md"
        pkg_cmd = pkg_skills / name / "references" / f"{name}.md"
        if src_skill.is_file() and src_cmd.is_file():
            out[name] = (src_skill.read_text(encoding="utf-8").replace("../../commands/", "references/"), src_cmd.read_bytes())
        elif pkg_skill.is_file() and pkg_cmd.is_file():
            out[name] = (pkg_skill.read_text(encoding="utf-8").replace("../../commands/", "references/"), pkg_cmd.read_bytes())
    return out


def _strip_block_only(text: str) -> str:
    if MARKER_START not in text or MARKER_END not in text:
        return text
    s = text.index(MARKER_START)
    e = text.index(MARKER_END) + len(MARKER_END)
    before = text[:s].rstrip("\n")
    after = text[e:].lstrip("\n")
    if before and after:
        return before + "\n\n" + after
    return (before + after + "\n") if (before or after) else ""


def _upsert_managed_file(path: Path, content_fn: Callable[[str], str], state: dict[str, Any], *, apply: bool) -> dict[str, Any]:
    key = str(path)
    existed = path.is_file()
    old_bytes = path.read_bytes() if existed else b""
    old_text = old_bytes.decode("utf-8", errors="replace") if existed else ""
    new_bytes = content_fn(old_text).encode("utf-8")
    changed = (not existed) or (new_bytes != old_bytes)
    if apply and changed:
        rec = state["files"].get(key)
        if not isinstance(rec, dict) or (not existed) or (_sha256(old_bytes) != rec.get("applied_sha256")):
            rec = {"existed": existed, "orig_b64": base64.b64encode(old_bytes).decode("ascii")}
        rec["applied_sha256"] = _sha256(new_bytes)
        state["files"][key] = rec
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(new_bytes)
    return {"path": key, "action": "upsert_managed_block", "changed": changed, "applied": bool(apply and changed)}


def _undo_managed_file(path: Path, state: dict[str, Any], *, apply: bool) -> dict[str, Any]:
    key = str(path)
    rec = state.get("files", {}).get(key)
    if not isinstance(rec, dict):
        return {"path": key, "action": "remove_managed_block", "changed": False, "applied": False}
    if not path.is_file():
        if apply:
            state["files"].pop(key, None)
        return {"path": key, "action": "remove_managed_block", "changed": False, "applied": False}
    cur_bytes = path.read_bytes()
    existed = bool(rec.get("existed"))
    orig_bytes = base64.b64decode(rec.get("orig_b64", ""))
    if _sha256(cur_bytes) == rec.get("applied_sha256"):
        if apply:
            if not existed:
                path.unlink(missing_ok=True)
            else:
                path.write_bytes(orig_bytes)
            state["files"].pop(key, None)
        return {"path": key, "action": "remove_managed_block", "changed": True, "applied": apply}
    # User edited file after apply: remove ONLY Kapi's managed block, preserving every post-apply edit!
    cur_text = cur_bytes.decode("utf-8", errors="replace")
    stripped = _strip_block_only(cur_text).encode("utf-8")
    changed = stripped != cur_bytes
    if apply:
        if changed:
            path.write_bytes(stripped)
        state["files"].pop(key, None)
    return {"path": key, "action": "remove_managed_block", "changed": changed, "applied": bool(apply and changed), "preserved_user_edits": True}


def _inject_block(old: str, *, full_if_empty: str | None = None) -> str:
    if not old and full_if_empty is not None:
        return full_if_empty
    if MARKER_START in old and MARKER_END in old:
        s = old.index(MARKER_START)
        e = old.index(MARKER_END) + len(MARKER_END)
        return old[:s] + ROUTING_BLOCK + old[e:]
    sep = "\n\n" if old and not old.endswith("\n\n") else ("\n" if old and not old.endswith("\n") else "")
    return old + sep + ROUTING_BLOCK + "\n"


def _merge_cursor_mcp(mcp_path: Path, state: dict[str, Any], *, apply: bool, undo: bool) -> dict[str, Any]:
    key = str(mcp_path)
    desired = {"command": "kapi", "args": ["mcp"]}
    if undo:
        rec = state.get("cursor_mcp", {}).get(key)
        if not isinstance(rec, dict) or not mcp_path.is_file():
            if apply and isinstance(rec, dict):
                state["cursor_mcp"].pop(key, None)
            return {"path": key, "action": "remove_cursor_mcp", "changed": False, "applied": False}
        cur_bytes = mcp_path.read_bytes()
        existed = bool(rec.get("existed"))
        orig_bytes = base64.b64decode(rec.get("orig_b64", ""))
        if _sha256(cur_bytes) == rec.get("applied_sha256"):
            if apply:
                if not existed:
                    mcp_path.unlink(missing_ok=True)
                else:
                    mcp_path.write_bytes(orig_bytes)
                state["cursor_mcp"].pop(key, None)
            return {"path": key, "action": "remove_cursor_mcp", "changed": True, "applied": apply}
        # File diverged after apply (e.g. user added another MCP server): remove ONLY Kapi's owned entry!
        try:
            data = json.loads(cur_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return {"path": key, "action": "remove_cursor_mcp", "changed": False, "error": "invalid_json_on_undo"}
        servers = data.get("mcpServers") if isinstance(data, dict) else None
        if not isinstance(servers, dict):
            return {"path": key, "action": "remove_cursor_mcp", "changed": False, "error": "invalid_mcpServers_on_undo"}
        if "kapi" in servers and servers["kapi"] != desired:
            return {"path": key, "action": "remove_cursor_mcp", "changed": False, "error": "conflict_modified_kapi_mcp_entry"}
        changed = "kapi" in servers
        if apply:
            if changed:
                servers.pop("kapi", None)
                mcp_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
            state["cursor_mcp"].pop(key, None)
        return {"path": key, "action": "remove_cursor_mcp", "changed": changed, "applied": bool(apply and changed), "preserved_user_edits": True}

    existed = mcp_path.is_file()
    old_bytes = mcp_path.read_bytes() if existed else b""
    try:
        data = json.loads(old_bytes.decode("utf-8")) if existed else {}
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {"path": key, "action": "upsert_cursor_mcp", "changed": False, "error": "invalid_json"}
    if not isinstance(data, dict):
        return {"path": key, "action": "upsert_cursor_mcp", "changed": False, "error": "non_object_json"}
    servers = data.get("mcpServers")
    if servers is None:
        servers = {}
        data["mcpServers"] = servers
    if not isinstance(servers, dict):
        return {"path": key, "action": "upsert_cursor_mcp", "changed": False, "error": "invalid_mcpServers"}
    if "kapi" in servers and servers["kapi"] != desired and key not in state.get("cursor_mcp", {}):
        return {"path": key, "action": "upsert_cursor_mcp", "changed": False, "error": "conflict_unmanaged_kapi_mcp_entry"}
    changed = (not existed) or (servers.get("kapi") != desired)
    if changed and apply:
        servers["kapi"] = desired
        new_bytes = (json.dumps(data, indent=2) + "\n").encode("utf-8")
        rec = state["cursor_mcp"].get(key)
        if not isinstance(rec, dict) or (not existed) or (_sha256(old_bytes) != rec.get("applied_sha256")):
            rec = {"existed": existed, "orig_b64": base64.b64encode(old_bytes).decode("ascii")}
        rec["applied_sha256"] = _sha256(new_bytes)
        state["cursor_mcp"][key] = rec
        mcp_path.parent.mkdir(parents=True, exist_ok=True)
        mcp_path.write_bytes(new_bytes)
    return {"path": key, "action": "upsert_cursor_mcp", "changed": changed, "applied": bool(apply and changed)}


def _sync_cursor_skills(
    home: Path, state: dict[str, Any], *, apply: bool, undo: bool, plugin_root: Path | None
) -> list[dict[str, Any]]:
    actions: list[dict[str, Any]] = []
    skills_dir = home / ".cursor" / "skills"
    payloads = {} if undo else _load_skill_payloads(plugin_root)
    for name in ("kapi-goal", "kapi-spec"):
        dst = skills_dir / name
        key = str(dst)
        if undo:
            req_keys = {".kapi-managed", "SKILL.md", f"references/{name}.md"}
            rec = state.get("cursor_skills", {}).get(key)
            if not isinstance(rec, dict):
                if dst.is_dir() and not dst.is_symlink() and (dst / ".kapi-managed").is_file():
                    leg = _load_skill_payloads(plugin_root)
                    if name not in leg:
                        actions.append({"path": key, "action": "remove_cursor_skill", "changed": False, "error": "conflict_unverified_legacy_skill_record"})
                        continue
                    ch = {".kapi-managed": _sha256(b"kapi\n"), "SKILL.md": _sha256(leg[name][0].encode("utf-8")), f"references/{name}.md": _sha256(leg[name][1])}
                    mod = [r for r, h in ch.items() if (dst / r).is_file() and _sha256((dst / r).read_bytes()) != h]
                    if mod:
                        actions.append({"path": key, "action": "remove_cursor_skill", "changed": False, "error": f"conflict_modified_skill_file:{','.join(mod)}"})
                        continue
                actions.append({"path": key, "action": "remove_cursor_skill", "changed": False, "applied": False})
                continue
            if dst.is_symlink() or (dst.exists() and not dst.is_dir()) or (dst / "references").is_symlink() or any((dst / r).is_symlink() for r in req_keys):
                actions.append({"path": key, "action": "remove_cursor_skill", "changed": False, "error": "conflict_replaced_skill_target"})
                continue
            if not dst.exists():
                if apply:
                    state["cursor_skills"].pop(key, None)
                actions.append({"path": key, "action": "remove_cursor_skill", "changed": False, "applied": False})
                continue
            leg = _load_skill_payloads(plugin_root)
            canon_u = {".kapi-managed": _sha256(b"kapi\n"), "SKILL.md": _sha256(leg[name][0].encode("utf-8")), f"references/{name}.md": _sha256(leg[name][1])} if name in leg else {}
            owned_raw = rec.get("files") if isinstance(rec.get("files"), dict) else {}
            owned_map = {k: v for k, v in {**canon_u, **owned_raw}.items() if k in req_keys}
            if not (req_keys <= set(owned_map)):
                actions.append({"path": key, "action": "remove_cursor_skill", "changed": False, "error": "conflict_unverified_legacy_skill_record"})
                continue
            modified = [rel for rel, h in owned_map.items() if (dst / rel).is_file() and _sha256((dst / rel).read_bytes()) != h]
            if modified:
                actions.append({"path": key, "action": "remove_cursor_skill", "changed": False, "error": f"conflict_modified_skill_file:{','.join(modified)}"})
                continue
            existing_owned = [rel for rel in owned_map if (dst / rel).is_file() and not (dst / rel).is_symlink()]
            if not apply:
                actions.append({"path": key, "action": "remove_cursor_skill", "changed": bool(existing_owned), "applied": False})
                continue
            try:
                for rel in existing_owned:
                    (dst / rel).unlink()
                refs_dir = dst / "references"
                if refs_dir.is_dir() and not any(refs_dir.iterdir()):
                    refs_dir.rmdir()
                preserved_extra = any(dst.iterdir())
                if not preserved_extra:
                    dst.rmdir()
                state["cursor_skills"].pop(key, None)
                actions.append({"path": key, "action": "remove_cursor_skill", "changed": bool(existing_owned), "applied": bool(existing_owned), "preserved_user_files": preserved_extra})
            except OSError as exc:
                actions.append({"path": key, "action": "remove_cursor_skill", "changed": False, "error": f"remove_failed:{exc}"})
            continue

        if name not in payloads:
            actions.append({"path": key, "action": "install_cursor_skill", "changed": False, "error": "skill_resource_missing"})
            continue
        skill_text, cmd_bytes = payloads[name]
        is_managed = dst.is_dir() and not dst.is_symlink() and (dst / ".kapi-managed").is_file()
        if (dst.exists() or dst.is_symlink()) and not is_managed:
            actions.append({"path": key, "action": "install_cursor_skill", "changed": False, "error": "conflict_unmanaged_existing_skill"})
            continue
        skill_bytes = skill_text.encode("utf-8")
        marker_bytes = b"kapi\n"
        canon_hashes = {".kapi-managed": _sha256(marker_bytes), "SKILL.md": _sha256(skill_bytes), f"references/{name}.md": _sha256(cmd_bytes)}
        prior_rec = state.get("cursor_skills", {}).get(key)
        if is_managed:
            stored_map = prior_rec["files"] if (isinstance(prior_rec, dict) and isinstance(prior_rec.get("files"), dict)) else {}
            expected_hashes = {**canon_hashes, **stored_map}
            mod = [rel for rel, h in expected_hashes.items() if (dst / rel).is_file() and _sha256((dst / rel).read_bytes()) != h]
            if mod:
                actions.append({"path": key, "action": "install_cursor_skill", "changed": False, "error": f"conflict_modified_skill_file:{','.join(mod)}"})
                continue
        up_to_date = (
            is_managed
            and (dst / "SKILL.md").is_file() and (dst / "SKILL.md").read_bytes() == skill_bytes
            and (dst / "references" / f"{name}.md").is_file() and (dst / "references" / f"{name}.md").read_bytes() == cmd_bytes
        )
        if not up_to_date and apply:
            (dst / "references").mkdir(parents=True, exist_ok=True)
            (dst / ".kapi-managed").write_bytes(marker_bytes)
            (dst / "SKILL.md").write_bytes(skill_bytes)
            (dst / "references" / f"{name}.md").write_bytes(cmd_bytes)
            state["cursor_skills"][key] = {"managed": True, "files": canon_hashes}
        actions.append({"path": key, "action": "install_cursor_skill", "changed": not up_to_date, "applied": bool(apply and not up_to_date)})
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
    mode = "undo" if undo else ("apply" if apply else "dry_run")
    if apply:
        pre = wire_hosts(home=home, repo_root=repo_root, hosts=selected, apply=False, undo=undo, which=which, plugin_root=plugin_root)
        if not pre["ok"]:
            return {**pre, "mode": mode}
    state = _load_state(home)
    results: dict[str, dict[str, Any]] = {}
    errors: list[str] = []

    for h in selected:
        if h == "cursor":
            bin_path = which("cursor-agent") or which("agent") or which("cursor")
            acts = _sync_cursor_skills(home, state, apply=apply, undo=undo, plugin_root=plugin_root)
            acts.append(_merge_cursor_mcp(home / ".cursor" / "mcp.json", state, apply=apply, undo=undo))
            rule_path = home / ".cursor" / "rules" / "kapi.mdc"
            acts.append(_undo_managed_file(rule_path, state, apply=apply) if undo else _upsert_managed_file(rule_path, lambda old: _inject_block(old, full_if_empty=CURSOR_RULE_MDC), state, apply=apply))
            results[h] = {"detected": bool(bin_path or (home / ".cursor").is_dir()), "binary": bin_path or "", "actions": acts}
        elif h == "t3":
            bin_path = which("t3") or which("t3code")
            target = (repo_root / "AGENTS.md") if repo_root is not None else (home / ".t3" / "AGENTS.md")
            act = _undo_managed_file(target, state, apply=apply) if undo else _upsert_managed_file(target, _inject_block, state, apply=apply)
            results[h] = {"detected": bool(bin_path or (home / ".t3").is_dir()), "binary": bin_path or "", "t3code_home": os.environ.get("T3CODE_HOME", ""), "discovery_mode": "first_class_outbound_and_agents_md", "actions": [act]}
        elif h == "agy":
            bin_path = which("agy")
            plugin_dir = home / ".gemini" / "config" / "plugins" / "kapi"
            results[h] = {"detected": bool(bin_path or plugin_dir.is_dir()), "binary": bin_path or "", "plugin_mcp_embedded": (plugin_dir / "mcp_config.json").is_file(), "plugin_rules_embedded": (plugin_dir / "rules" / "kapi.md").is_file(), "duplicate_global_mcp": _has_global_mcp_entry(home / ".gemini" / "config" / "mcp_config.json"), "actions": []}
        elif h == "claude":
            bin_path = which("claude")
            target = home / ".claude" / "CLAUDE.md"
            act = _undo_managed_file(target, state, apply=apply) if undo else _upsert_managed_file(target, _inject_block, state, apply=apply)
            results[h] = {"detected": bool(bin_path), "binary": bin_path or "", "duplicate_global_mcp": _has_global_mcp_entry(home / ".claude.json"), "actions": [act]}
        elif h == "codex":
            bin_path = which("codex")
            target = home / ".codex" / "AGENTS.md"
            act = _undo_managed_file(target, state, apply=apply) if undo else _upsert_managed_file(target, _inject_block, state, apply=apply)
            results[h] = {"detected": bool(bin_path), "binary": bin_path or "", "duplicate_global_mcp": _has_global_mcp_entry(home / ".codex" / "config.toml"), "actions": [act]}
        elif h == "orca":
            bin_path = which("orca")
            results[h] = {"detected": bool(bin_path), "binary": bin_path or "", "discovery_mode": "inherited_via_hosted_clients", "actions": []}
        elif h == "kimi":
            bin_path = which("kimi")
            kimi_dir = home / ".kapi" / "plugins" / "kimi-kapi"
            results[h] = {"detected": bool(bin_path), "binary": bin_path or "", "installed_manifest": (kimi_dir / ".kimi-plugin" / "plugin.json").is_file(), "actions": []}

        for a in results[h].get("actions", []):
            if a.get("error"):
                errors.append(f"{h}:{a['path']}:{a['error']}")

    if apply and not errors and any(a.get("applied") for h in results.values() for a in h.get("actions", [])):
        _save_state(home, state)
    return {"ok": not errors, "mode": mode, "errors": errors, "hosts": results}
