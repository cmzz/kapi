"""Check-Tampering Gate v2（全层防语义弱化门禁）.

扩展 ``test_tampering.py``（仅覆盖 Python pytest）的防线至所有项目级确定性 Check 资产：
1. ``check-file-deleted``：既有受保护 check 文件被删除。
2. ``check-severity-downgraded``：静态规则 ``severity`` 从 ``error`` 降级或移除。
3. ``check-ignore-expanded``：规则/配置扩大 ``ignores``/``exclude``，或业务代码新增
   未申报的 ``ast-grep-ignore`` / ``noqa`` / ``eslint-disable`` / ``nosemgrep`` 行内豁免。
4. ``check-manifest-tampered``：``.kapi/checks/manifest.toml`` 中既有 active check 被删、
   状态被改、command/files 被改或 ``budget_ms`` 被调大（**单调追加新 check 放行**）。
5. ``verify-recipe-weakened``：``.kapi/verify.toml`` 中既有 ``[[check]]`` 被删、
   ``required`` 从 true 改 false 或既有 ``protect_paths`` 集合缩小（**单调追加放行**）。
"""

from __future__ import annotations

import json
import re
import subprocess
import tomllib
from pathlib import Path
from typing import Any

from . import ratchet as _ratchet

SIGNAL_CHECK_FILE_DELETED = "check-file-deleted"
SIGNAL_SEVERITY_DOWNGRADED = "check-severity-downgraded"
SIGNAL_IGNORE_EXPANDED = "check-ignore-expanded"
SIGNAL_MANIFEST_TAMPERED = "check-manifest-tampered"
SIGNAL_VERIFY_WEAKENED = "verify-recipe-weakened"
SIGNAL_REVIEW_FOCUS_TAMPERED = "review-focus-tampered"
_REVIEW_FOCUS_REL_LOWER = ".kapi/review-focus.md"

_INLINE_IGNORE_RE = re.compile(
    r"(?:(?:#|//|/\*)\s*(?:ast-grep-ignore|nosemgrep|semgrep-ignore|eslint-disable)\b|#\s*noqa\b)",
    re.IGNORECASE,
)
_SEVERITY_RE = re.compile(r"(?m)^\s*severity\s*:\s*([A-Za-z0-9_-]+)\s*$")
_IGNORE_LINE_RE = re.compile(r"(?m)^\s*(?:ignores?|excludes?)\s*:")


class CheckTamperingError(Exception):
    """Fail-closed 判定失败错误（git 不可达 / diff 失败 / 非法 UTF-8）。"""


def _git_diff_name_status(repo_root: Path, base_ref: str, head_ref: str) -> list[tuple[str, str]]:
    try:
        proc = subprocess.run(
            ["git", "diff", "--no-renames", "--name-status", "-z", f"{base_ref}..{head_ref}"],
            cwd=repo_root,
            capture_output=True,
            text=True,
        )
    except (FileNotFoundError, UnicodeDecodeError) as exc:
        raise CheckTamperingError(f"git diff 失败：{exc}") from exc
    if proc.returncode != 0:
        raise CheckTamperingError(f"git diff 执行失败：{proc.stderr.strip()[:200]}")
    parts = [p for p in proc.stdout.split("\0") if p != ""]
    out: list[tuple[str, str]] = []
    i = 0
    while i + 1 < len(parts):
        out.append((parts[i][0:1], parts[i + 1]))
        i += 2
    return out


def _git_show_text(repo_root: Path, ref: str, path: str) -> str | None:
    try:
        proc = subprocess.run(
            ["git", "show", f"{ref}:{path}"],
            cwd=repo_root,
            capture_output=True,
            text=True,
        )
    except UnicodeDecodeError as exc:
        raise CheckTamperingError(f"git show {ref}:{path} 非法 UTF-8：{exc}") from exc
    if proc.returncode != 0:
        return None
    return proc.stdout


def _git_added_lines(repo_root: Path, base_ref: str, head_ref: str, path: str) -> list[str]:
    try:
        proc = subprocess.run(
            ["git", "diff", "--no-renames", "-U0", f"{base_ref}..{head_ref}", "--", path],
            cwd=repo_root,
            capture_output=True,
            text=True,
        )
    except UnicodeDecodeError as exc:
        raise CheckTamperingError(f"git diff {path} 非法 UTF-8：{exc}") from exc
    if proc.returncode != 0:
        raise CheckTamperingError(f"git diff {path} 失败：{proc.stderr.strip()[:200]}")
    added: list[str] = []
    for line in proc.stdout.splitlines():
        if line.startswith("+") and not line.startswith("+++"):
            added.append(line[1:])
    return added


def _collect_protected_paths_from_toml(toml_text: str | None) -> set[str]:
    if not toml_text:
        return set()
    try:
        data = tomllib.loads(toml_text)
    except tomllib.TOMLDecodeError:
        return set()
    out: set[str] = set()
    for chk in data.get("check") or []:
        if isinstance(chk, dict):
            for p in chk.get("protect_paths") or []:
                if isinstance(p, str):
                    out.add(p)
    return out


def _check_manifest_tampering(base_text: str | None, head_text: str | None) -> list[dict[str, Any]]:
    if base_text is None:
        return []
    if head_text is None:
        return [{"signal": SIGNAL_CHECK_FILE_DELETED, "path": _ratchet.MANIFEST_REL, "detail": "manifest deleted"}]
    try:
        base_data = tomllib.loads(base_text)
        head_data = tomllib.loads(head_text)
    except tomllib.TOMLDecodeError as exc:
        return [{"signal": SIGNAL_MANIFEST_TAMPERED, "path": _ratchet.MANIFEST_REL, "detail": f"invalid toml: {exc}"}]

    base_active = {
        c["id"]: c for c in (base_data.get("checks") or [])
        if isinstance(c, dict) and c.get("status", "active") == "active" and c.get("id")
    }
    head_by_id = {
        c["id"]: c for c in (head_data.get("checks") or [])
        if isinstance(c, dict) and c.get("id")
    }
    findings: list[dict[str, Any]] = []
    for cid, bchk in base_active.items():
        hchk = head_by_id.get(cid)
        if hchk is None:
            findings.append({
                "signal": SIGNAL_MANIFEST_TAMPERED,
                "path": _ratchet.MANIFEST_REL,
                "check_id": cid,
                "detail": f"active check removed from manifest: {cid}",
            })
            continue
        if hchk.get("status", "active") != "active":
            findings.append({
                "signal": SIGNAL_MANIFEST_TAMPERED,
                "path": _ratchet.MANIFEST_REL,
                "check_id": cid,
                "detail": f"active check status downgraded to {hchk.get('status')}: {cid}",
            })
        if hchk.get("command") != bchk.get("command") or hchk.get("files") != bchk.get("files"):
            findings.append({
                "signal": SIGNAL_MANIFEST_TAMPERED,
                "path": _ratchet.MANIFEST_REL,
                "check_id": cid,
                "detail": f"active check command/files modified: {cid}",
            })
        if int(hchk.get("budget_ms", 0)) > int(bchk.get("budget_ms", 0)):
            findings.append({
                "signal": SIGNAL_MANIFEST_TAMPERED,
                "path": _ratchet.MANIFEST_REL,
                "check_id": cid,
                "detail": f"active check budget_ms relaxed: {cid}",
            })
    return findings


def _check_verify_toml_weakening(base_text: str | None, head_text: str | None) -> list[dict[str, Any]]:
    if base_text is None:
        return []
    if head_text is None:
        return [{"signal": SIGNAL_CHECK_FILE_DELETED, "path": _ratchet.VERIFY_TOML_REL, "detail": "verify.toml deleted"}]
    try:
        base_data = tomllib.loads(base_text)
        head_data = tomllib.loads(head_text)
    except tomllib.TOMLDecodeError as exc:
        return [{"signal": SIGNAL_VERIFY_WEAKENED, "path": _ratchet.VERIFY_TOML_REL, "detail": f"invalid toml: {exc}"}]

    findings: list[dict[str, Any]] = []
    if not bool(base_data.get("allow_uncovered_changed_tests", False)) and bool(
        head_data.get("allow_uncovered_changed_tests", False)
    ):
        findings.append({
            "signal": SIGNAL_VERIFY_WEAKENED,
            "path": _ratchet.VERIFY_TOML_REL,
            "detail": "allow_uncovered_changed_tests enabled",
        })
    if not bool(base_data.get("replace_baseline", False)) and bool(
        head_data.get("replace_baseline", False)
    ):
        findings.append({
            "signal": SIGNAL_VERIFY_WEAKENED,
            "path": _ratchet.VERIFY_TOML_REL,
            "detail": "replace_baseline enabled",
        })
    top_base_prot = set(base_data.get("protect_paths") or [])
    top_head_prot = set(head_data.get("protect_paths") or [])
    if not top_base_prot.issubset(top_head_prot):
        findings.append({
            "signal": SIGNAL_VERIFY_WEAKENED,
            "path": _ratchet.VERIFY_TOML_REL,
            "detail": f"top-level protect_paths removed: {sorted(top_base_prot - top_head_prot)}",
        })

    # Check `[preflight]` (`requires_bin` & `checks`) and `[[prepare]]` sections
    base_pf = base_data.get("preflight") if isinstance(base_data.get("preflight"), dict) else {}
    head_pf = head_data.get("preflight") if isinstance(head_data.get("preflight"), dict) else {}
    b_pf_bins = set(base_pf.get("requires_bin") or [])
    h_pf_bins = set(head_pf.get("requires_bin") or [])
    if not b_pf_bins.issubset(h_pf_bins):
        findings.append({
            "signal": SIGNAL_VERIFY_WEAKENED,
            "path": _ratchet.VERIFY_TOML_REL,
            "detail": f"preflight.requires_bin removed: {sorted(b_pf_bins - h_pf_bins)}",
        })

    def _compare_aux_checks(section_label: str, raw_b: Any, raw_h: Any) -> None:
        b_list = [c for c in (raw_b or []) if isinstance(c, dict)] if isinstance(raw_b, list) else []
        h_list = [c for c in (raw_h or []) if isinstance(c, dict)] if isinstance(raw_h, list) else []
        b_map = {str(c.get("name") or f"{section_label}-{i}").strip(): c for i, c in enumerate(b_list)}
        h_map = {str(c.get("name") or f"{section_label}-{i}").strip(): c for i, c in enumerate(h_list)}
        for cname, bc in b_map.items():
            hc = h_map.get(cname)
            if hc is None or (bool(bc.get("required", True)) and not bool(hc.get("required", True))) or (
                bc.get("argv") != hc.get("argv")
                or bc.get("command") != hc.get("command")
                or str(bc.get("cwd", ".") or ".").strip().rstrip("/") != str(hc.get("cwd", ".") or ".").strip().rstrip("/")
            ):
                findings.append({
                    "signal": SIGNAL_VERIFY_WEAKENED,
                    "path": _ratchet.VERIFY_TOML_REL,
                    "check_id": cname,
                    "detail": f"verify {section_label} check removed or weakened: {cname}",
                })

    _compare_aux_checks("preflight", base_pf.get("checks"), head_pf.get("checks"))
    _compare_aux_checks("prepare", base_data.get("prepare"), head_data.get("prepare"))

    # Align with `verify_recipes.py:597`: `data.get("check") or data.get("checks")`
    raw_base_checks = base_data.get("check") or base_data.get("checks") or []
    raw_head_checks = head_data.get("check") or head_data.get("checks") or []

    def _is_ratchet_check_dict(c: dict[str, Any]) -> bool:
        return str(c.get("origin") or "").strip() == "ratchet" or str(c.get("name") or "").strip().startswith("ratchet-")

    base_check_dicts = [c for c in raw_base_checks if isinstance(c, dict)]
    head_check_dicts = [c for c in raw_head_checks if isinstance(c, dict)]
    base_is_ratchet_only = (
        not bool(base_data.get("replace_baseline", False))
        and bool(base_check_dicts)
        and all(_is_ratchet_check_dict(c) for c in base_check_dicts)
    )
    head_is_ratchet_only = (
        not bool(head_data.get("replace_baseline", False))
        and bool(head_check_dicts)
        and all(_is_ratchet_check_dict(c) for c in head_check_dicts)
    )
    if base_is_ratchet_only and not head_is_ratchet_only:
        findings.append({
            "signal": SIGNAL_VERIFY_WEAKENED,
            "path": _ratchet.VERIFY_TOML_REL,
            "detail": "ratchet-only verify.toml lost implicit baseline preservation by adding non-ratchet check",
        })

    base_checks = {
        str(c.get("name") or f"check-{idx}").strip(): c
        for idx, c in enumerate(raw_base_checks)
        if isinstance(c, dict) and str(c.get("name") or f"check-{idx}").strip()
    }
    head_checks = {
        str(c.get("name") or f"check-{idx}").strip(): c
        for idx, c in enumerate(raw_head_checks)
        if isinstance(c, dict) and str(c.get("name") or f"check-{idx}").strip()
    }
    for name, bchk in base_checks.items():
        hchk = head_checks.get(name)
        if hchk is None:
            findings.append({
                "signal": SIGNAL_VERIFY_WEAKENED,
                "path": _ratchet.VERIFY_TOML_REL,
                "check_id": name,
                "detail": f"verify recipe removed: {name}",
            })
            continue
        if bool(bchk.get("required", True)) and not bool(hchk.get("required", True)):
            findings.append({
                "signal": SIGNAL_VERIFY_WEAKENED,
                "path": _ratchet.VERIFY_TOML_REL,
                "check_id": name,
                "detail": f"verify recipe required downgraded to false: {name}",
            })
        if (
            bchk.get("command") != hchk.get("command")
            or bchk.get("argv") != hchk.get("argv")
            or bchk.get("shell_cmd") != hchk.get("shell_cmd")
            or bchk.get("preflight_argv") != hchk.get("preflight_argv")
            or str(bchk.get("origin") or "") != str(hchk.get("origin") or "")
            or str(bchk.get("cwd", ".") or ".").strip().rstrip("/") != str(hchk.get("cwd", ".") or ".").strip().rstrip("/")
        ):
            findings.append({
                "signal": SIGNAL_VERIFY_WEAKENED,
                "path": _ratchet.VERIFY_TOML_REL,
                "check_id": name,
                "detail": f"verify recipe execution command/cwd modified: {name}",
            })
        b_req_bins = set(bchk.get("requires_bin") or [])
        h_req_bins = set(hchk.get("requires_bin") or [])
        if not b_req_bins.issubset(h_req_bins):
            findings.append({
                "signal": SIGNAL_VERIFY_WEAKENED,
                "path": _ratchet.VERIFY_TOML_REL,
                "check_id": name,
                "detail": f"verify recipe requires_bin removed: {sorted(b_req_bins - h_req_bins)}",
            })
        # Align with `verify_recipes.py:49`: `_VALID_TIERS = {"stage", "final", "both"}`
        b_tier = str(bchk.get("tier", "both") or "both").strip().lower()
        h_tier = str(hchk.get("tier", "both") or "both").strip().lower()
        if b_tier != h_tier and not (b_tier in ("stage", "final") and h_tier == "both"):
            findings.append({
                "signal": SIGNAL_VERIFY_WEAKENED,
                "path": _ratchet.VERIFY_TOML_REL,
                "check_id": name,
                "detail": f"verify recipe tier narrowed ({b_tier} -> {h_tier}): {name}",
            })
        base_prot = set(bchk.get("protect_paths") or [])
        head_prot = set(hchk.get("protect_paths") or [])
        if not base_prot.issubset(head_prot):
            removed = sorted(base_prot - head_prot)
            findings.append({
                "signal": SIGNAL_VERIFY_WEAKENED,
                "path": _ratchet.VERIFY_TOML_REL,
                "check_id": name,
                "detail": f"verify recipe protect_paths removed: {removed}",
            })

    # Align with `verify_recipes.py:670-687` & `scanner_evidence.py:601-607`:
    # `data.get("scanner") or data.get("scanners")`, preserve duplicate tool entries 1-to-1 by
    # `(key, occurrence_idx)` (never overwriting earlier required scanners!), default `required=False`,
    # `enabled=True`, and normalize `blocking_severities` (`[]` / omitted -> `{"critical", "high"}`, `"error" -> "high"`).
    def _index_scanners(raw_list: Any) -> dict[tuple[str, int], dict[str, Any]]:
        out: dict[tuple[str, int], dict[str, Any]] = {}
        counts: dict[str, int] = {}
        if not isinstance(raw_list, list):
            return out
        for idx, s in enumerate(raw_list):
            if not isinstance(s, dict):
                continue
            raw_name = str(s.get("name") or "").strip()
            raw_tool = str(s.get("tool") or "").strip()
            key = raw_name or raw_tool or f"scanner-{idx}"
            occ = counts.get(key, 0)
            counts[key] = occ + 1
            out[(key, occ)] = s
        return out

    def _norm_scanner_blocking_sevs(raw_sevs: Any) -> set[str]:
        if isinstance(raw_sevs, list) and raw_sevs:
            mapped: set[str] = set()
            for item in raw_sevs:
                s_val = str(item or "").strip().lower()
                if not s_val:
                    continue
                mapped.add("high" if s_val == "error" else s_val)
            if mapped:
                return mapped
        return {"critical", "high"}

    base_scanners = _index_scanners(base_data.get("scanner") or base_data.get("scanners"))
    head_scanners = _index_scanners(head_data.get("scanner") or head_data.get("scanners"))
    for (sname, occ), bsc in base_scanners.items():
        label = sname if occ == 0 else f"{sname}#{occ + 1}"
        hsc = head_scanners.get((sname, occ))
        if hsc is None:
            findings.append({
                "signal": SIGNAL_VERIFY_WEAKENED,
                "path": _ratchet.VERIFY_TOML_REL,
                "check_id": label,
                "detail": f"verify scanner removed: {label}",
            })
            continue
        if bool(bsc.get("enabled", True)) and not bool(hsc.get("enabled", True)):
            findings.append({
                "signal": SIGNAL_VERIFY_WEAKENED,
                "path": _ratchet.VERIFY_TOML_REL,
                "check_id": label,
                "detail": f"verify scanner disabled (enabled=false): {label}",
            })
        if bool(bsc.get("required", False)) and not bool(hsc.get("required", False)):
            findings.append({
                "signal": SIGNAL_VERIFY_WEAKENED,
                "path": _ratchet.VERIFY_TOML_REL,
                "check_id": label,
                "detail": f"verify scanner required downgraded to false: {label}",
            })
        if (
            str(bsc.get("tool") or "").strip().lower() != str(hsc.get("tool") or "").strip().lower()
            or str(bsc.get("format") or "").strip().lower() != str(hsc.get("format") or "").strip().lower()
            or str(bsc.get("scope", "diff") or "diff").strip().lower() != str(hsc.get("scope", "diff") or "diff").strip().lower()
            or bsc.get("config") != hsc.get("config")
            or bsc.get("sarif_path") != hsc.get("sarif_path")
            or bsc.get("command") != hsc.get("command")
            or bsc.get("argv") != hsc.get("argv")
            or bsc.get("shell_cmd") != hsc.get("shell_cmd")
            or str(bsc.get("cwd", ".") or ".").strip().rstrip("/") != str(hsc.get("cwd", ".") or ".").strip().rstrip("/")
        ):
            findings.append({
                "signal": SIGNAL_VERIFY_WEAKENED,
                "path": _ratchet.VERIFY_TOML_REL,
                "check_id": label,
                "detail": f"verify scanner execution policy/command modified: {label}",
            })
        b_sevs = _norm_scanner_blocking_sevs(bsc.get("blocking_severities"))
        h_sevs = _norm_scanner_blocking_sevs(hsc.get("blocking_severities"))
        if not b_sevs.issubset(h_sevs):
            findings.append({
                "signal": SIGNAL_VERIFY_WEAKENED,
                "path": _ratchet.VERIFY_TOML_REL,
                "check_id": label,
                "detail": f"verify scanner blocking_severities narrowed: {label}",
            })
    return findings


def _check_rule_yaml_weakening(path: str, base_text: str | None, head_text: str | None) -> list[dict[str, Any]]:
    if base_text is None:
        return []
    if head_text is None:
        return [{"signal": SIGNAL_CHECK_FILE_DELETED, "path": path, "detail": "rule file deleted"}]
    findings: list[dict[str, Any]] = []
    base_sevs = [m.group(1).lower() for m in _SEVERITY_RE.finditer(base_text)]
    head_sevs = [m.group(1).lower() for m in _SEVERITY_RE.finditer(head_text)]
    if "error" in base_sevs and "error" not in head_sevs:
        findings.append({
            "signal": SIGNAL_SEVERITY_DOWNGRADED,
            "path": path,
            "detail": f"rule severity downgraded from error to {head_sevs or ['missing']}",
        })
    base_ignores = len(_IGNORE_LINE_RE.findall(base_text))
    head_ignores = len(_IGNORE_LINE_RE.findall(head_text))
    if head_ignores > base_ignores:
        findings.append({
            "signal": SIGNAL_IGNORE_EXPANDED,
            "path": path,
            "detail": "rule ignore/exclude scope expanded",
        })
    return findings


def detect_weakening(repo_root: Path, base_ref: str, head_ref: str) -> list[dict[str, Any]]:
    """扫描 base_ref..head_ref，返回全部检出的确定性弱化信号列表。"""
    repo = Path(repo_root).resolve()
    changed = _git_diff_name_status(repo, base_ref, head_ref)
    if not changed:
        return []

    base_verify_text = _git_show_text(repo, base_ref, _ratchet.VERIFY_TOML_REL)
    base_manifest_text = _git_show_text(repo, base_ref, _ratchet.MANIFEST_REL)
    protected_paths = _collect_protected_paths_from_toml(base_verify_text)

    # 收集 manifest 中既有 active checks 的文件集合
    if base_manifest_text:
        try:
            mdata = tomllib.loads(base_manifest_text)
            for chk in mdata.get("checks") or []:
                if isinstance(chk, dict) and chk.get("status", "active") == "active":
                    for f in chk.get("files") or []:
                        if isinstance(f, str):
                            protected_paths.add(f)
        except tomllib.TOMLDecodeError:
            pass

    has_active_ratchet = bool(base_manifest_text or protected_paths)
    findings: list[dict[str, Any]] = []

    for status, path in changed:
        if path.replace("\\", "/").removeprefix("./").casefold() == _REVIEW_FOCUS_REL_LOWER:
            findings.append({
                "signal": SIGNAL_REVIEW_FOCUS_TAMPERED,
                "path": path,
                "detail": f"protected review-focus policy modified ({status}): {path}",
            })
            continue

        if path == _ratchet.MANIFEST_REL:
            head_manifest_text = _git_show_text(repo, head_ref, path)
            findings.extend(_check_manifest_tampering(base_manifest_text, head_manifest_text))
            continue

        if path == _ratchet.VERIFY_TOML_REL:
            head_verify_text = _git_show_text(repo, head_ref, path)
            findings.extend(_check_verify_toml_weakening(base_verify_text, head_verify_text))
            continue

        if status == "D" and (path in protected_paths or path.startswith(".kapi/checks/")):
            findings.append({
                "signal": SIGNAL_CHECK_FILE_DELETED,
                "path": path,
                "detail": f"protected check file deleted: {path}",
            })
            continue

        if path.startswith(".kapi/checks/rules/") and path.endswith((".yml", ".yaml")):
            base_rule = _git_show_text(repo, base_ref, path)
            head_rule = _git_show_text(repo, head_ref, path)
            findings.extend(_check_rule_yaml_weakening(path, base_rule, head_rule))
            continue

        if path == _ratchet.SGCONFIG_REL and status == "M":
            base_sg = _git_show_text(repo, base_ref, path) or ""
            head_sg = _git_show_text(repo, head_ref, path) or ""
            if len(_IGNORE_LINE_RE.findall(head_sg)) > len(_IGNORE_LINE_RE.findall(base_sg)):
                findings.append({
                    "signal": SIGNAL_IGNORE_EXPANDED,
                    "path": path,
                    "detail": "sgconfig ignores expanded",
                })
            continue

        # 业务代码行内豁免注释检测（仅当仓库已启用 ratchet/protected_paths 且非 check/文档目录）
        if (
            has_active_ratchet
            and status in ("A", "M")
            and not path.startswith((".kapi/", "tests/", "docs/", "openspec/"))
            and not path.lower().endswith((".md", ".markdown", ".rst", ".txt"))
        ):
            added_lines = _git_added_lines(repo, base_ref, head_ref, path)
            for line in added_lines:
                if _INLINE_IGNORE_RE.search(line):
                    findings.append({
                        "signal": SIGNAL_IGNORE_EXPANDED,
                        "path": path,
                        "detail": f"inline ignore directive added: {line.strip()[:120]}",
                    })
                    break

    return findings


def load_retire_ack(ack_path: Path) -> list[dict[str, Any]]:
    """读取并校验 check_retire_ack JSON 数组。"""
    if not ack_path.is_file():
        return []
    raw = json.loads(ack_path.read_text(encoding="utf-8"))
    if not isinstance(raw, list):
        raise CheckTamperingError("check_retire_ack 必须是 JSON 数组")
    out: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            raise CheckTamperingError("check_retire_ack 元素必须是对象")
        for key in ("signal", "path", "reason"):
            val = item.get(key)
            if not isinstance(val, str) or not val.strip():
                raise CheckTamperingError(f"check_retire_ack 缺失必填字段：{key}")
        out.append(item)
    return out


def uncovered_weakening(
    findings: list[dict[str, Any]],
    acks: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """返回未被合法 check_retire_ack 覆盖的弱化信号列表。"""
    covered = {(a["signal"], a["path"]) for a in acks}
    return [f for f in findings if (f["signal"], f["path"]) not in covered]
