"""Explicit, opt-in, ownership-tracked, byte-exact reversible IDE discovery wiring (`kapi doctor --wire`)."""
from __future__ import annotations
import base64, hashlib, json, os, shutil, stat as _stat
from pathlib import Path
from typing import Any, Callable

MARKER_START = "<!-- kapi:managed:start -->"
MARKER_END = "<!-- kapi:managed:end -->"
ALL_HOSTS = ("agy", "claude", "codex", "cursor", "t3", "orca", "kimi")

ROUTING_BLOCK = f"""{MARKER_START}
## Kapi Meta-Harness Routing (Tier-0/1/2)
- **Tier 0 (Awareness — 3-Second Situational Check)**: Before asking the user about existing project features/status OR starting new work, run read-only `kapi pulse --format markdown` (0 LLM tokens; surfaces sibling worktrees, unmerged branches, active OpenSpec changes, and recent gate receipts across all worktrees). When `.kapi/` has an active goal or pending inbox item, inspect read-only via `kapi_goal_status` / `kapi_inbox_list` (never auto-approve human decisions).
- **Tier 1 (Fresh-Start -> Fast-Track / Heavy Goal -> Clean Land)**:
  - **Before starting new work**: Always start from fresh upstream code (`kapi start <branch>` fetches + fast-forwards base `--ff-only` and opens an isolated worktree; or `kapi goal from-spec --sync-base`).
  - **Single-session features/fixes (`< 30 min`)**: Work natively at full speed in the hot session and finish with one-shot `kapi gate [--auto-deps] [--review codex --author-vendor <vendor>]` (clean-checkout Oracle + anti-tamper + cross-vendor audit without multi-worktree cold-start tax).
  - **Clean delivery closure**: After `kapi gate` passes (`merge_eligible=true`), close the loop with `kapi land` (syncs base `--ff-only`, merges safely, removes secondary worktree, deletes merged branch; NEVER auto-pushes unless the user explicitly asks for `--push`).
  - **Frozen `openspec/changes/*` overnight/multi-stream parallel work (`>=3` independent streams)** or cross-repo verification: Suggest `kapi goal from-spec --change <change-id> --batch-by-section --auto-deps --sync-base` (preview default) once and wait for confirmation.
- **Tier 2 (Explicit)**: On `/kapi-goal`, `$kapi:kapi-goal`, or active goal continuation, follow the canonical Kapi workflow (`kapi task checkout/submit` or `kapi daemon run`).
- **Exclusions**: NEVER invoke or suggest heavy `kapi goal` for quick single-file bugfixes, simple Q&A, or ad-hoc single-turn edits; NEVER run Kapi hooks/MCP inside Kapi-spawned Workers/Verifiers (`KAPI_INTERNAL_SUBPROCESS`).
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
    out: dict[str, tuple[str, bytes]] = {}
    pkg_skills = Path(__file__).resolve().parent / "v3" / "static" / "skills"
    src_root = plugin_root or (Path(__file__).resolve().parents[2] / "plugins" / "kapi")
    for name in ("kapi-goal", "kapi-spec"):
        for sk, cm in ((src_root / "skills" / name / "SKILL.md", src_root / "commands" / f"{name}.md"), (pkg_skills / name / "SKILL.md", pkg_skills / name / "references" / f"{name}.md")):
            if sk.is_file() and cm.is_file():
                out[name] = (sk.read_text(encoding="utf-8").replace("../../commands/", "references/"), cm.read_bytes())
                break
    return out


def _strip_block_only(text: str) -> str:
    if MARKER_START not in text or MARKER_END not in text:
        return text
    s, e = text.index(MARKER_START), text.index(MARKER_END) + len(MARKER_END)
    before, after = text[:s].rstrip("\n"), text[e:].lstrip("\n")
    return (before + "\n\n" + after) if (before and after) else ((before + after + "\n") if (before or after) else "")


def _is_non_regular_existing(p: Path) -> bool:
    try:
        return not _stat.S_ISREG(p.lstat().st_mode)
    except OSError:
        return False


def _bad_dir_chain(root: Path, leaf_dir: Path) -> str:
    cur, chain = leaf_dir, []
    while True:
        chain.append(cur)
        if cur == root or cur.parent == cur: break
        cur = cur.parent
    for p in reversed(chain):
        if p.is_symlink() or (p.exists() and not p.is_dir()):
            return "conflict_invalid_parent_directory"
    return ""


def _bad_file_target(path: Path, *, root: Path | None = None) -> str:
    if _is_non_regular_existing(path):
        return "conflict_non_regular_file_target"
    return _bad_dir_chain(root, path.parent) if root is not None else ("conflict_non_directory_parent" if (path.parent.is_symlink() or (path.parent.exists() and not path.parent.is_dir())) else "")


def _upsert_managed_file(path: Path, content_fn: Callable[[str], str], state: dict[str, Any], *, apply: bool, root: Path | None = None) -> dict[str, Any]:
    key = str(path)
    if err := _bad_file_target(path, root=root):
        return {"path": key, "action": "upsert_managed_block", "changed": False, "error": err}
    existed = path.is_file()
    old_bytes = path.read_bytes() if existed else b""
    new_bytes = content_fn(old_bytes.decode("utf-8", errors="replace") if existed else "").encode("utf-8")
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


def _undo_managed_file(path: Path, state: dict[str, Any], *, apply: bool, root: Path | None = None) -> dict[str, Any]:
    key = str(path)
    if err := _bad_file_target(path, root=root):
        return {"path": key, "action": "remove_managed_block", "changed": False, "error": err}
    rec = state.get("files", {}).get(key)
    if not isinstance(rec, dict):
        return {"path": key, "action": "remove_managed_block", "changed": False, "applied": False}
    if not path.is_file():
        if apply: state["files"].pop(key, None)
        return {"path": key, "action": "remove_managed_block", "changed": False, "applied": False}
    cur_bytes = path.read_bytes()
    if _sha256(cur_bytes) == rec.get("applied_sha256"):
        if apply:
            path.write_bytes(base64.b64decode(rec.get("orig_b64", ""))) if rec.get("existed") else path.unlink(missing_ok=True)
            state["files"].pop(key, None)
        return {"path": key, "action": "remove_managed_block", "changed": True, "applied": apply}
    stripped = _strip_block_only(cur_bytes.decode("utf-8", errors="replace")).encode("utf-8")
    changed = stripped != cur_bytes
    if apply:
        if changed: path.write_bytes(stripped)
        state["files"].pop(key, None)
    return {"path": key, "action": "remove_managed_block", "changed": changed, "applied": bool(apply and changed), "preserved_user_edits": True}


def _inject_block(old: str, *, full_if_empty: str | None = None) -> str:
    if not old and full_if_empty is not None:
        return full_if_empty
    if MARKER_START in old and MARKER_END in old:
        return old[:old.index(MARKER_START)] + ROUTING_BLOCK + old[old.index(MARKER_END) + len(MARKER_END):]
    sep = "\n\n" if old and not old.endswith("\n\n") else ("\n" if old and not old.endswith("\n") else "")
    return old + sep + ROUTING_BLOCK + "\n"


def _merge_cursor_mcp(mcp_path: Path, state: dict[str, Any], *, apply: bool, undo: bool, root: Path | None = None) -> dict[str, Any]:
    key = str(mcp_path)
    desired = {"command": "kapi", "args": ["mcp"]}
    if err := _bad_file_target(mcp_path, root=root):
        return {"path": key, "action": "remove_cursor_mcp" if undo else "upsert_cursor_mcp", "changed": False, "error": err}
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
    if "kapi" in servers and servers["kapi"] != desired:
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
    payloads = _load_skill_payloads(plugin_root)
    act_name = "remove_cursor_skill" if undo else "install_cursor_skill"

    def _err(key: str, code: str) -> None:
        actions.append({"path": key, "action": act_name, "changed": False, "error": code})

    if err := _bad_dir_chain(home, skills_dir):
        _err(str(skills_dir), err)
        return actions

    for name in ("kapi-goal", "kapi-spec"):
        dst, key = skills_dir / name, str(skills_dir / name)
        req_keys = {".kapi-managed", "SKILL.md", f"references/{name}.md"}
        canon_map = {".kapi-managed": _sha256(b"kapi\n"), "SKILL.md": _sha256(payloads[name][0].encode("utf-8")), f"references/{name}.md": _sha256(payloads[name][1])} if name in payloads else {}
        bad_tree = (
            dst.is_symlink() or (dst.exists() and not dst.is_dir())
            or (dst / "references").is_symlink() or ((dst / "references").exists() and not (dst / "references").is_dir())
            or any(_is_non_regular_existing(dst / r) for r in req_keys)
        )
        if undo:
            if bad_tree:
                _err(key, "conflict_replaced_skill_target"); continue
            rec = state.get("cursor_skills", {}).get(key)
            if not isinstance(rec, dict):
                if dst.is_dir() and (dst / ".kapi-managed").is_file():
                    if not canon_map:
                        _err(key, "conflict_unverified_legacy_skill_record"); continue
                    mod = [r for r, h in canon_map.items() if (dst / r).is_file() and _sha256((dst / r).read_bytes()) != h]
                    if mod:
                        _err(key, f"conflict_modified_skill_file:{','.join(mod)}"); continue
                actions.append({"path": key, "action": act_name, "changed": False, "applied": False}); continue
            if not dst.exists():
                if apply: state["cursor_skills"].pop(key, None)
                actions.append({"path": key, "action": act_name, "changed": False, "applied": False}); continue
            owned_raw = rec.get("files") if isinstance(rec.get("files"), dict) else {}
            owned_map = {k: v for k, v in {**canon_map, **owned_raw}.items() if k in req_keys}
            if not (req_keys <= set(owned_map)):
                _err(key, "conflict_unverified_legacy_skill_record"); continue
            mod = [r for r, h in owned_map.items() if (dst / r).is_file() and _sha256((dst / r).read_bytes()) != h]
            if mod:
                _err(key, f"conflict_modified_skill_file:{','.join(mod)}"); continue
            existing = [r for r in owned_map if (dst / r).is_file()]
            if not apply:
                actions.append({"path": key, "action": act_name, "changed": bool(existing), "applied": False}); continue
            try:
                for r in existing: (dst / r).unlink()
                refs = dst / "references"
                if refs.is_dir() and not any(refs.iterdir()): refs.rmdir()
                extra = any(dst.iterdir())
                if not extra: dst.rmdir()
                state["cursor_skills"].pop(key, None)
                actions.append({"path": key, "action": act_name, "changed": bool(existing), "applied": bool(existing), "preserved_user_files": extra})
            except OSError as exc:
                _err(key, f"remove_failed:{exc}")
            continue
        if not canon_map:
            _err(key, "skill_resource_missing"); continue
        if bad_tree:
            _err(key, "conflict_replaced_skill_target"); continue
        skill_bytes, cmd_bytes = payloads[name][0].encode("utf-8"), payloads[name][1]
        is_managed = dst.is_dir() and (dst / ".kapi-managed").is_file()
        if dst.exists() and not is_managed:
            _err(key, "conflict_unmanaged_existing_skill"); continue
        if is_managed:
            prior_rec = state.get("cursor_skills", {}).get(key)
            exp = {**canon_map, **(prior_rec["files"] if (isinstance(prior_rec, dict) and isinstance(prior_rec.get("files"), dict)) else {})}
            mod = [r for r, h in exp.items() if (dst / r).is_file() and _sha256((dst / r).read_bytes()) != h]
            if mod:
                _err(key, f"conflict_modified_skill_file:{','.join(mod)}"); continue
        up_to_date = is_managed and (dst / "SKILL.md").is_file() and (dst / "SKILL.md").read_bytes() == skill_bytes and (dst / "references" / f"{name}.md").is_file() and (dst / "references" / f"{name}.md").read_bytes() == cmd_bytes
        if not up_to_date and apply:
            (dst / "references").mkdir(parents=True, exist_ok=True)
            (dst / ".kapi-managed").write_bytes(b"kapi\n")
            (dst / "SKILL.md").write_bytes(skill_bytes)
            (dst / "references" / f"{name}.md").write_bytes(cmd_bytes)
            state["cursor_skills"][key] = {"managed": True, "files": canon_map}
        actions.append({"path": key, "action": act_name, "changed": not up_to_date, "applied": bool(apply and not up_to_date)})
    return actions


def _has_global_mcp_entry(path: Path, key: str = "kapi") -> bool:
    if not path.is_file(): return False
    try:
        raw = path.read_text(encoding="utf-8")
        if path.suffix == ".toml": return f"[mcp_servers.{key}]" in raw or f'[mcp_servers."{key}"]' in raw
        data = json.loads(raw)
        return isinstance(data, dict) and isinstance(data.get("mcpServers"), dict) and key in data["mcpServers"]
    except Exception:
        return False

def wire_hosts(*, home: Path, repo_root: Path | None = None, hosts: list[str] | None = None, apply: bool = False, undo: bool = False, which: Callable[[str], str | None] = shutil.which, plugin_root: Path | None = None) -> dict[str, Any]:
    """Plan, apply, or undo bidirectional Kapi discovery across selected hosts."""
    selected = list(dict.fromkeys(h.strip().lower() for h in (hosts or list(ALL_HOSTS)) if h.strip()))
    unknown = [h for h in selected if h not in ALL_HOSTS]
    if unknown:
        raise ValueError(f"unknown wiring host(s): {', '.join(unknown)} (valid: {', '.join(ALL_HOSTS)})")
    mode = "undo" if undo else ("apply" if apply else "dry_run")
    if st_err := _bad_file_target(_state_path(home), root=home):
        return {"ok": False, "mode": mode, "errors": [f"state:{_state_path(home)}:{st_err}"], "hosts": {}}
    if apply:
        pre = wire_hosts(home=home, repo_root=repo_root, hosts=selected, apply=False, undo=undo, which=which, plugin_root=plugin_root)
        if not pre["ok"]:
            return {**pre, "mode": mode}
    state = _load_state(home)
    orig_state_snap = json.dumps(state, sort_keys=True)
    results: dict[str, dict[str, Any]] = {}
    errors: list[str] = []

    for h in selected:
        if h == "cursor":
            bin_path = which("cursor-agent") or which("agent") or which("cursor")
            acts = _sync_cursor_skills(home, state, apply=apply, undo=undo, plugin_root=plugin_root)
            acts.append(_merge_cursor_mcp(home / ".cursor" / "mcp.json", state, apply=apply, undo=undo, root=home))
            rule_path = home / ".cursor" / "rules" / "kapi.mdc"
            acts.append(_undo_managed_file(rule_path, state, apply=apply, root=home) if undo else _upsert_managed_file(rule_path, lambda old: _inject_block(old, full_if_empty=CURSOR_RULE_MDC), state, apply=apply, root=home))
            results[h] = {"detected": bool(bin_path or (home / ".cursor").is_dir()), "binary": bin_path or "", "actions": acts}
        elif h == "t3":
            bin_path = which("t3") or which("t3code")
            target = (repo_root / "AGENTS.md") if repo_root is not None else (home / ".t3" / "AGENTS.md")
            t_root = repo_root if repo_root is not None else home
            act = _undo_managed_file(target, state, apply=apply, root=t_root) if undo else _upsert_managed_file(target, _inject_block, state, apply=apply, root=t_root)
            results[h] = {"detected": bool(bin_path or (home / ".t3").is_dir()), "binary": bin_path or "", "t3code_home": os.environ.get("T3CODE_HOME", ""), "discovery_mode": "first_class_outbound_and_agents_md", "actions": [act]}
        elif h == "agy":
            bin_path = which("agy")
            plugin_dir = home / ".gemini" / "config" / "plugins" / "kapi"
            results[h] = {"detected": bool(bin_path or plugin_dir.is_dir()), "binary": bin_path or "", "plugin_mcp_embedded": (plugin_dir / "mcp_config.json").is_file(), "plugin_rules_embedded": (plugin_dir / "rules" / "kapi.md").is_file(), "duplicate_global_mcp": _has_global_mcp_entry(home / ".gemini" / "config" / "mcp_config.json"), "actions": []}
        elif h == "claude":
            bin_path = which("claude")
            target = home / ".claude" / "CLAUDE.md"
            act = _undo_managed_file(target, state, apply=apply, root=home) if undo else _upsert_managed_file(target, _inject_block, state, apply=apply, root=home)
            results[h] = {"detected": bool(bin_path), "binary": bin_path or "", "duplicate_global_mcp": _has_global_mcp_entry(home / ".claude.json"), "actions": [act]}
        elif h == "codex":
            bin_path = which("codex")
            target = home / ".codex" / "AGENTS.md"
            act = _undo_managed_file(target, state, apply=apply, root=home) if undo else _upsert_managed_file(target, _inject_block, state, apply=apply, root=home)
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

    if apply and not errors and json.dumps(state, sort_keys=True) != orig_state_snap:
        _save_state(home, state)
    return {"ok": not errors, "mode": mode, "errors": errors, "hosts": results}
