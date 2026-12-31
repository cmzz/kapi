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

    base_checks = {
        c["name"]: c for c in (base_data.get("check") or [])
        if isinstance(c, dict) and c.get("name")
    }
    head_checks = {
        c["name"]: c for c in (head_data.get("check") or [])
        if isinstance(c, dict) and c.get("name")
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
        if bchk.get("required", True) is True and hchk.get("required", True) is False:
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
            or str(bchk.get("cwd", ".") or ".") != str(hchk.get("cwd", ".") or ".")
        ):
            findings.append({
                "signal": SIGNAL_VERIFY_WEAKENED,
                "path": _ratchet.VERIFY_TOML_REL,
                "check_id": name,
                "detail": f"verify recipe execution command/cwd modified: {name}",
            })
        b_tier = str(bchk.get("tier", "both") or "both").strip().lower()
        h_tier = str(hchk.get("tier", "both") or "both").strip().lower()
        if b_tier != h_tier and not (b_tier in ("preflight", "final") and h_tier == "both"):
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

    base_scanners = {
        s["name"]: s for s in (base_data.get("scanner") or [])
        if isinstance(s, dict) and s.get("name")
    }
    head_scanners = {
        s["name"]: s for s in (head_data.get("scanner") or [])
        if isinstance(s, dict) and s.get("name")
    }
    for sname, bsc in base_scanners.items():
        hsc = head_scanners.get(sname)
        if hsc is None:
            findings.append({
                "signal": SIGNAL_VERIFY_WEAKENED,
                "path": _ratchet.VERIFY_TOML_REL,
                "check_id": sname,
                "detail": f"verify scanner removed: {sname}",
            })
            continue
        if bsc.get("required", True) is True and hsc.get("required", True) is False:
            findings.append({
                "signal": SIGNAL_VERIFY_WEAKENED,
                "path": _ratchet.VERIFY_TOML_REL,
                "check_id": sname,
                "detail": f"verify scanner required downgraded to false: {sname}",
            })
        if (
            bsc.get("command") != hsc.get("command")
            or bsc.get("argv") != hsc.get("argv")
            or bsc.get("shell_cmd") != hsc.get("shell_cmd")
            or str(bsc.get("cwd", ".") or ".") != str(hsc.get("cwd", ".") or ".")
        ):
            findings.append({
                "signal": SIGNAL_VERIFY_WEAKENED,
                "path": _ratchet.VERIFY_TOML_REL,
                "check_id": sname,
                "detail": f"verify scanner execution command/cwd modified: {sname}",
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
