"""Project Check Ratchet（项目级确定性检查自进化引擎）.

实现目标项目仓库内确定性检查（L1~L4）的完整生命周期：
- ``init_checks_scaffold``：脚手架化 ``.kapi/checks/``（``manifest.toml``、``sgconfig.yml``）。
- ``prove_check``：Red-Before-Green 正向机械证伪（隔离 ``git worktree``、禁止恒绿与
  ``ImportError``/``RuntimeError`` 假红、支持 ``base_red`` 与 ``fixture_red`` 双模式、
  阳性对照、连续多次零波动、耗时预算校验）。
- ``promote_check``：校验 ``prove-receipt.json`` SHA-256 与异源 review ``blocking==0``，
  通过写前日志（``.promote.journal.json``）+ 文件锁 + 临时文件 ``os.replace`` 单调追加至
  ``.kapi/checks/manifest.toml`` 与 ``.kapi/verify.toml`` 的 ``protect_paths``，崩溃自动回滚。
- ``run_checks`` / ``retire_check`` / ``audit_checks``：0-Token 批量运行、显式退役与健康度审计。

严格遵守 ``CLAUDE.md`` 边界：本模块仅提供跨项目通用的原子编排与门禁，绝不包含任何
具体业务项目的规则内容。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import statistics
import subprocess
import tempfile
import time
import tomllib
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Callable

from . import review as _review
from . import state as _state
from .v3 import verify_recipes as _verify_recipes

MANIFEST_REL = ".kapi/checks/manifest.toml"
SGCONFIG_REL = ".kapi/checks/sgconfig.yml"
JOURNAL_REL = ".kapi/checks/.promote.journal.json"
LOCK_REL = ".kapi/checks/.manifest.lock"
VERIFY_TOML_REL = ".kapi/verify.toml"

VALID_LAYERS = frozenset({"L1", "L2", "L3", "L4"})
VALID_ENGINES = frozenset({"typecheck", "ast-grep", "ruff", "eslint", "semgrep", "invariant-test", "regression-test"})
VALID_PROOF_MODES = frozenset({"base_red", "fixture_red"})
ALLOWED_CHECK_PREFIXES = (".kapi/checks/", "tests/", "scripts/check-")
_SAFE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,63}$")


class RatchetError(ValueError):
    """Project Check Ratchet 确定性契约错误。"""


# ============================================================
# 路径与哈希工具（Fail-Closed）
# ============================================================


def _validate_check_id(check_id: str) -> str:
    if not isinstance(check_id, str) or not _SAFE_ID_RE.match(check_id):
        raise RatchetError(f"invalid_check_id:{check_id!r}")
    return check_id


def _clean_check_rel_path(raw: str) -> str:
    if not isinstance(raw, str) or not raw.strip() or "\\" in raw or "\0" in raw:
        raise RatchetError(f"invalid_check_file_scope:{raw!r}")
    p = Path(raw)
    if p.is_absolute() or ".." in p.parts or any(part.casefold() == ".git" for part in p.parts):
        raise RatchetError(f"invalid_check_file_scope:{raw}")
    norm = p.as_posix()
    if not any(norm.startswith(prefix) for prefix in ALLOWED_CHECK_PREFIXES):
        raise RatchetError(f"invalid_check_file_scope:{norm}")
    return norm


def _ensure_no_symlink_under(root: Path, rel: str) -> Path:
    root_res = root.resolve()
    cur = root_res
    for part in Path(rel).parts:
        cur = cur / part
        if cur.is_symlink():
            raise RatchetError(f"check_symlink_forbidden:{rel}")
    resolved = cur.resolve()
    try:
        resolved.relative_to(root_res)
    except ValueError as exc:
        raise RatchetError(f"invalid_check_file_scope:{rel}") from exc
    return resolved


def compute_files_digest(root: Path, rel_paths: list[str]) -> str:
    """对排序后的文件集合计算确定性 SHA-256 摘要。"""
    h = hashlib.sha256()
    for rel in sorted(set(rel_paths)):
        norm = _clean_check_rel_path(rel)
        target = _ensure_no_symlink_under(root, norm)
        if not target.is_file():
            raise RatchetError(f"check_file_missing:{norm}")
        data = target.read_bytes()
        h.update(norm.encode("utf-8"))
        h.update(b"\0")
        h.update(hashlib.sha256(data).hexdigest().encode("ascii"))
        h.update(b"\n")
    return h.hexdigest()


def _compute_bytes_map_digest(files_map: dict[str, bytes]) -> str:
    h = hashlib.sha256()
    for rel in sorted(files_map.keys()):
        h.update(rel.encode("utf-8"))
        h.update(b"\0")
        h.update(hashlib.sha256(files_map[rel]).hexdigest().encode("ascii"))
        h.update(b"\n")
    return h.hexdigest()


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.tmp.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


# ============================================================
# TOML 序列化（仅依赖标准库，零外部写入依赖）
# ============================================================


def _toml_str(val: str) -> str:
    return json.dumps(val, ensure_ascii=False)


def _toml_list(items: list[str]) -> str:
    return "[" + ", ".join(_toml_str(x) for x in items) + "]"


def dump_manifest_toml(manifest: dict[str, Any]) -> str:
    lines: list[str] = [f"version = {int(manifest.get('version', 1))}", ""]
    for chk in manifest.get("checks") or []:
        lines.append("[[checks]]")
        lines.append(f"id = {_toml_str(chk['id'])}")
        lines.append(f"layer = {_toml_str(chk['layer'])}")
        lines.append(f"engine = {_toml_str(chk['engine'])}")
        lines.append(f"status = {_toml_str(chk.get('status', 'active'))}")
        lines.append(f"files = {_toml_list(list(chk.get('files') or []))}")
        lines.append(f"command = {_toml_list(list(chk.get('command') or []))}")
        if chk.get("test_command"):
            lines.append(f"test_command = {_toml_list(list(chk['test_command']))}")
        lines.append(f"budget_ms = {int(chk.get('budget_ms', 5000))}")
        if chk.get("proof_mode"):
            lines.append(f"proof_mode = {_toml_str(chk['proof_mode'])}")
        if chk.get("origin_change"):
            lines.append(f"origin_change = {_toml_str(chk['origin_change'])}")
        if chk.get("origin_finding"):
            lines.append(f"origin_finding = {_toml_str(chk['origin_finding'])}")
        if chk.get("proven_red_commit"):
            lines.append(f"proven_red_commit = {_toml_str(chk['proven_red_commit'])}")
        if chk.get("proven_green_commit"):
            lines.append(f"proven_green_commit = {_toml_str(chk['proven_green_commit'])}")
        if chk.get("files_sha256"):
            lines.append(f"files_sha256 = {_toml_str(chk['files_sha256'])}")
        if chk.get("retired_reason"):
            lines.append(f"retired_reason = {_toml_str(chk['retired_reason'])}")
        if chk.get("superseded_by"):
            lines.append(f"superseded_by = {_toml_str(chk['superseded_by'])}")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _append_verify_check_toml(existing_text: str, new_recipe: dict[str, Any]) -> str:
    """单调追加新的 [[check]] 块，100% 保留既有注释、顶层 protect_paths、preflight.checks 与 [[checks]]。"""
    block = "\n".join(_dump_verify_check_block("check", new_recipe)).rstrip() + "\n"
    if not existing_text.strip():
        return f"version = 1\n\n{block}"
    return existing_text.rstrip() + "\n\n" + block


def _dump_verify_check_block(header: str, chk: dict[str, Any]) -> list[str]:
    lines = [f"[[{header}]]", f"name = {_toml_str(chk['name'])}"]
    if chk.get("argv") is not None:
        lines.append(f"argv = {_toml_list(list(chk['argv']))}")
    if chk.get("shell_cmd") is not None:
        lines.append(f"shell_cmd = {_toml_str(chk['shell_cmd'])}")
    if chk.get("cwd") and chk.get("cwd") != ".":
        lines.append(f"cwd = {_toml_str(chk['cwd'])}")
    if "timeout_sec" in chk:
        lines.append(f"timeout_sec = {int(chk['timeout_sec'])}")
    if "required" in chk:
        lines.append(f"required = {'true' if chk['required'] else 'false'}")
    if chk.get("requires_bin"):
        lines.append(f"requires_bin = {_toml_list(list(chk['requires_bin']))}")
    if chk.get("preflight_argv"):
        lines.append(f"preflight_argv = {_toml_list(list(chk['preflight_argv']))}")
    if chk.get("protect_paths"):
        lines.append(f"protect_paths = {_toml_list(list(chk['protect_paths']))}")
    lines.append("")
    return lines


def load_manifest(repo_root: Path) -> dict[str, Any]:
    path = repo_root / MANIFEST_REL
    if not path.is_file():
        return {"version": 1, "checks": []}
    with path.open("rb") as fh:
        data = tomllib.load(fh)
    if not isinstance(data, dict):
        raise RatchetError("invalid_manifest_toml")
    data.setdefault("version", 1)
    data.setdefault("checks", [])
    return data


# ============================================================
# WAL 崩溃恢复（Promote Journal）
# ============================================================


def recover_promote_journal(repo_root: Path) -> dict[str, Any]:
    """检测并按旧快照幂等回滚残留的 `.promote.journal.json`。"""
    journal_path = repo_root / JOURNAL_REL
    if not journal_path.is_file():
        return {"recovered": False}
    data = json.loads(journal_path.read_text(encoding="utf-8"))
    for key, rel in (("manifest_prev", MANIFEST_REL), ("verify_prev", VERIFY_TOML_REL)):
        snap = data.get(key)
        target = repo_root / rel
        if isinstance(snap, dict):
            if snap.get("existed"):
                _atomic_write_text(target, snap["content"])
            elif target.exists():
                target.unlink()
    journal_path.unlink(missing_ok=True)
    return {"recovered": True, "check_id": data.get("check_id")}


# ============================================================
# Scaffold 初始化
# ============================================================


def init_checks_scaffold(repo_root: Path) -> dict[str, Any]:
    """在目标仓库初始化 `.kapi/checks/` 目录结构与 `sgconfig.yml` / `manifest.toml`。"""
    repo = Path(repo_root).resolve()
    created: list[str] = []
    for rel_dir in (".kapi/checks/rules", ".kapi/checks/tests", "tests/invariants"):
        d = repo / rel_dir
        if not d.exists():
            d.mkdir(parents=True, exist_ok=True)
            created.append(rel_dir)

    manifest_path = repo / MANIFEST_REL
    if not manifest_path.exists():
        _atomic_write_text(manifest_path, dump_manifest_toml({"version": 1, "checks": []}))
        created.append(MANIFEST_REL)

    sgconfig_path = repo / SGCONFIG_REL
    if not sgconfig_path.exists():
        sg_yaml = ("ruleDirs:\n" "  - rules\n" "testConfigs:\n" "  - testDir: tests\n")
        _atomic_write_text(sgconfig_path, sg_yaml)
        created.append(SGCONFIG_REL)

    return {"ok": True, "repo_root": str(repo), "created": created, "manifest": MANIFEST_REL, "sgconfig": SGCONFIG_REL}


# ============================================================
# Git 隔离操作与 Red-Before-Green 正向证伪
# ============================================================


def _git_rev_parse(repo_root: Path, ref: str) -> str:
    proc = subprocess.run(["git", "rev-parse", "--verify", f"{ref}^{{commit}}"], cwd=repo_root, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RatchetError(f"git_ref_unreachable:{ref}")
    return proc.stdout.strip()


def _git_show_bytes(repo_root: Path, ref: str, rel: str) -> bytes:
    proc = subprocess.run(["git", "show", f"{ref}:{rel}"], cwd=repo_root, capture_output=True)
    if proc.returncode != 0:
        raise RatchetError(f"git_show_failed:{ref}:{rel}")
    return proc.stdout


def _check_ast_grep_fixture_controls(files_map: dict[str, bytes]) -> tuple[bool, str | None]:
    """校验 ast-grep 测试 YAML 至少包含 1 个 valid 与 1 个 invalid 样本。"""
    test_files = [(rel, raw) for rel, raw in files_map.items() if rel.startswith(".kapi/checks/tests/") and rel.endswith((".yml", ".yaml"))]
    if not test_files:
        return False, "ast_grep_missing_test_fixture"
    for rel, raw in test_files:
        text = raw.decode("utf-8", errors="replace")
        has_valid = bool(re.search(r"(?m)^\s*valid\s*:\s*(?:\n\s*-\s+\S|\[.+\])", text))
        has_invalid = bool(re.search(r"(?m)^\s*invalid\s*:\s*(?:\n\s*-\s+\S|\[.+\])", text))
        if has_valid and has_invalid:
            return True, None
    return False, "ast_grep_fixture_missing_valid_or_invalid_control"


def _verify_pytest_junit_red(
    xml_path: Path,
    expected_exception: str,
    check_files: list[str],
) -> tuple[bool, str | None]:
    """正向校验 pytest JUnit XML：目标 check_files 用例必须在 call 阶段以目标断言失败。"""
    if not xml_path.is_file():
        return False, "red_invalid_non_assertion_error"
    try:
        tree = ET.parse(xml_path)
    except ET.ParseError:
        return False, "red_invalid_non_assertion_error"
    root = tree.getroot()
    if root.findall(".//error"):
        return False, "red_invalid_non_assertion_error"

    target_modules = {Path(f).with_suffix("").as_posix().replace("/", ".") for f in check_files if f.endswith(".py")}
    target_paths = {Path(f).as_posix() for f in check_files if f.endswith(".py")}
    matched_target_failure = False
    for tc in root.findall(".//testcase"):
        fail = tc.find("failure")
        if fail is None:
            continue
        classname = (tc.attrib.get("classname") or "").strip()
        tc_file = (tc.attrib.get("file") or "").strip()
        if target_modules:
            in_target = ((tc_file and tc_file in target_paths) or any(classname == mod or classname.startswith(f"{mod}.") for mod in target_modules))
            if not in_target:
                continue
        ftype = (fail.attrib.get("type") or "").strip()
        msg = (fail.attrib.get("message") or "").strip()
        body = (fail.text or "").strip()
        # 若 JUnit XML 显式携带 failure.type，严禁被 message 覆盖冲突的异常类型
        if ftype:
            if ftype == expected_exception or ftype.endswith(f".{expected_exception}"):
                matched_target_failure = True
                break
            continue
        # 无 failure.type 时（pytest 默认 JUnit 格式），正向匹配断言/异常行
        is_pytest_assert = (expected_exception == "AssertionError" and (msg.startswith("assert ") or bool(re.search(r"(?m)^E\s+assert\s+", body))))
        if (
            is_pytest_assert
            or msg.startswith(f"{expected_exception}:")
            or msg == expected_exception
            or re.search(rf"(?m)^E\s+{re.escape(expected_exception)}\b", body)
        ):
            matched_target_failure = True
            break
    if matched_target_failure:
        return True, None
    return False, "red_invalid_non_assertion_error"


def _verify_ast_grep_json_red(stdout: str, check_id: str) -> tuple[bool, str | None]:
    try:
        matches = json.loads(stdout or "[]")
    except json.JSONDecodeError:
        return False, "red_invalid_engine_error"
    if not isinstance(matches, list):
        return False, "red_invalid_engine_error"
    if any(isinstance(m, dict) and m.get("ruleId") == check_id for m in matches):
        return True, None
    return False, "red_invalid_engine_error"


def _split_cmd_env(argv: list[str]) -> tuple[dict[str, str], list[str]]:
    from .v3 import verify_recipes as _vr

    env_overrides, cmd_argv = _vr.split_leading_env_argv(argv)
    return env_overrides, list(cmd_argv)


def _has_binary(argv: list[str], which_fn: Callable[[str], str | None]) -> bool:
    if not argv:
        return False
    try:
        _, cmd_argv = _split_cmd_env(argv)
    except Exception:
        return False
    if not cmd_argv:
        return False
    exe = cmd_argv[0]
    if "/" in exe:
        return Path(exe).exists()
    return which_fn(exe) is not None


def _run_cmd_with_env(
    runner: Callable[..., subprocess.CompletedProcess[str]],
    argv: list[str],
    *,
    cwd: str,
    timeout: int,
) -> subprocess.CompletedProcess[str]:
    env_overrides, cmd_argv = _split_cmd_env(argv)
    if env_overrides:
        merged_env = {**os.environ, **env_overrides}
        return runner(cmd_argv, shell=False, cwd=cwd, env=merged_env, capture_output=True, text=True, timeout=timeout)
    return runner(cmd_argv, shell=False, cwd=cwd, capture_output=True, text=True, timeout=timeout)


def prove_check(
    repo_root: Path,
    *,
    base_ref: str,
    head_ref: str,
    check_id: str,
    check_files: list[str],
    command: list[str],
    engine: str,
    layer: str = "L4",
    test_command: list[str] | None = None,
    budget_ms: int = 5000,
    repeat: int = 3,
    proof_mode: str = "base_red",
    expected_exception: str = "AssertionError",
    timeout_sec: int = 120,
    receipt_out: Path | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    which_fn: Callable[[str], str | None] = shutil.which,
) -> dict[str, Any]:
    """Red-Before-Green 正向机械证伪。"""
    repo = Path(repo_root).resolve()
    _validate_check_id(check_id)
    if layer not in VALID_LAYERS:
        raise RatchetError(f"invalid_layer:{layer}")
    if engine not in VALID_ENGINES:
        raise RatchetError(f"invalid_engine:{engine}")
    if proof_mode not in VALID_PROOF_MODES:
        raise RatchetError(f"invalid_proof_mode:{proof_mode}")
    if not command or not isinstance(command, list):
        raise RatchetError("invalid_command")
    if repeat < 1:
        raise RatchetError("invalid_repeat")
    if budget_ms <= 0:
        raise RatchetError("invalid_budget_ms")

    norm_files = sorted({_clean_check_rel_path(f) for f in check_files})
    if not norm_files:
        raise RatchetError("invalid_check_file_scope:empty")

    # 二进制存在性 & 安全前缀 Fail-Closed
    try:
        _, eff_cmd_argv = _split_cmd_env(command)
    except Exception as exc:
        return {"ok": True, "passed": False, "infra_blocked": True, "reason": f"infra_blocked:{exc}", "check_id": check_id}
    # ast-grep 强制始终执行 sg test（不允许自定义 test_command 绕过）
    effective_test_command = (
        [eff_cmd_argv[0], "test", "-c", SGCONFIG_REL, "--filter", f"^{check_id}$"]
        if (engine == "ast-grep" and eff_cmd_argv)
        else test_command
    )
    if effective_test_command:
        try:
            _, eff_test_argv = _split_cmd_env(effective_test_command)
        except Exception as exc:
            return {"ok": True, "passed": False, "infra_blocked": True, "reason": f"infra_blocked:{exc}", "check_id": check_id}
    else:
        eff_test_argv = []
    if not _has_binary(command, which_fn):
        return {"ok": True, "passed": False, "infra_blocked": True, "reason": f"infra_blocked:missing_bin:{eff_cmd_argv[0] if eff_cmd_argv else '?'}", "check_id": check_id}
    if effective_test_command and not _has_binary(effective_test_command, which_fn):
        return {"ok": True, "passed": False, "infra_blocked": True, "reason": f"infra_blocked:missing_bin:{eff_test_argv[0] if eff_test_argv else '?'}", "check_id": check_id}

    base_sha = _git_rev_parse(repo, base_ref)
    head_sha = _git_rev_parse(repo, head_ref)
    files_map = {rel: _git_show_bytes(repo, head_sha, rel) for rel in norm_files}
    files_digest = _compute_bytes_map_digest(files_map)

    if engine == "ast-grep":
        ok_ctrl, ctrl_err = _check_ast_grep_fixture_controls(files_map)
        if not ok_ctrl:
            return {"ok": True, "passed": False, "infra_blocked": False, "reason": ctrl_err, "check_id": check_id, "proof_mode": proof_mode}

    tmp_parent = Path(tempfile.mkdtemp(prefix="kapi-ratchet-prove-"))
    wt_base = tmp_parent / "base"
    wt_head = tmp_parent / "head"
    try:
        for wt_path, sha in ((wt_base, base_sha), (wt_head, head_sha)):
            add_proc = subprocess.run(["git", "worktree", "add", "--detach", str(wt_path), sha], cwd=repo, capture_output=True, text=True)
            if add_proc.returncode != 0:
                raise RatchetError(f"git_worktree_add_failed:{add_proc.stderr.strip()[:200]}")

        # 阶段 1：Red Proof
        red_verified = False
        if proof_mode == "base_red":
            for rel, raw in files_map.items():
                dst = wt_base / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_bytes(raw)

            if engine == "ast-grep":
                red_cmd = list(command)
                if "--json" not in red_cmd:
                    red_cmd.append("--json")
                proc = _run_cmd_with_env(runner, red_cmd, cwd=str(wt_base), timeout=timeout_sec)
                if proc.returncode == 0:
                    return _build_receipt(
                        check_id=check_id, layer=layer, engine=engine, proof_mode=proof_mode,
                        base_sha=base_sha, head_sha=head_sha, check_files=norm_files,
                        files_digest=files_digest, command=command, test_command=test_command,
                        budget_ms=budget_ms, red_verified=False, green_runs=0, median_ms=None,
                        passed=False, reason="check-did-not-fail-on-base", receipt_out=receipt_out,
                    )
                ok_red, red_err = _verify_ast_grep_json_red(proc.stdout or "", check_id)
                if not ok_red:
                    return _build_receipt(
                        check_id=check_id, layer=layer, engine=engine, proof_mode=proof_mode,
                        base_sha=base_sha, head_sha=head_sha, check_files=norm_files,
                        files_digest=files_digest, command=command, test_command=test_command,
                        budget_ms=budget_ms, red_verified=False, green_runs=0, median_ms=None,
                        passed=False, reason=red_err, receipt_out=receipt_out,
                    )
                red_verified = True
            elif engine in ("invariant-test", "regression-test"):
                junit_path = tmp_parent / "base-red-junit.xml"
                red_cmd = [*command, f"--junitxml={junit_path}"]
                proc = _run_cmd_with_env(runner, red_cmd, cwd=str(wt_base), timeout=timeout_sec)
                if proc.returncode == 0:
                    return _build_receipt(
                        check_id=check_id, layer=layer, engine=engine, proof_mode=proof_mode,
                        base_sha=base_sha, head_sha=head_sha, check_files=norm_files,
                        files_digest=files_digest, command=command, test_command=test_command,
                        budget_ms=budget_ms, red_verified=False, green_runs=0, median_ms=None,
                        passed=False, reason="check-did-not-fail-on-base", receipt_out=receipt_out,
                    )
                if proc.returncode != 1:
                    return _build_receipt(
                        check_id=check_id, layer=layer, engine=engine, proof_mode=proof_mode,
                        base_sha=base_sha, head_sha=head_sha, check_files=norm_files,
                        files_digest=files_digest, command=command, test_command=test_command,
                        budget_ms=budget_ms, red_verified=False, green_runs=0, median_ms=None,
                        passed=False, reason="red_invalid_non_assertion_error", receipt_out=receipt_out,
                    )
                ok_red, red_err = _verify_pytest_junit_red(junit_path, expected_exception, norm_files)
                if not ok_red:
                    return _build_receipt(
                        check_id=check_id, layer=layer, engine=engine, proof_mode=proof_mode,
                        base_sha=base_sha, head_sha=head_sha, check_files=norm_files,
                        files_digest=files_digest, command=command, test_command=test_command,
                        budget_ms=budget_ms, red_verified=False, green_runs=0, median_ms=None,
                        passed=False, reason=red_err, receipt_out=receipt_out,
                    )
                red_verified = True
            else:
                proc = _run_cmd_with_env(runner, command, cwd=str(wt_base), timeout=timeout_sec)
                if proc.returncode == 0:
                    return _build_receipt(
                        check_id=check_id, layer=layer, engine=engine, proof_mode=proof_mode,
                        base_sha=base_sha, head_sha=head_sha, check_files=norm_files,
                        files_digest=files_digest, command=command, test_command=test_command,
                        budget_ms=budget_ms, red_verified=False, green_runs=0, median_ms=None,
                        passed=False, reason="check-did-not-fail-on-base", receipt_out=receipt_out,
                    )
                combined_err = (proc.stderr or "") + "\n" + (proc.stdout or "")
                if proc.returncode != 1 or any(
                    tok in combined_err for tok in ("ImportError", "ModuleNotFoundError", "SyntaxError", "Traceback (most recent call last)")
                ):
                    return _build_receipt(
                        check_id=check_id, layer=layer, engine=engine, proof_mode=proof_mode,
                        base_sha=base_sha, head_sha=head_sha, check_files=norm_files,
                        files_digest=files_digest, command=command, test_command=test_command,
                        budget_ms=budget_ms, red_verified=False, green_runs=0, median_ms=None,
                        passed=False, reason="red_invalid_non_assertion_error", receipt_out=receipt_out,
                    )
                red_verified = True
        else:
            # fixture_red：必须由 test_command 验证正反例 fixture 全绿
            if not effective_test_command:
                return _build_receipt(
                    check_id=check_id, layer=layer, engine=engine, proof_mode=proof_mode,
                    base_sha=base_sha, head_sha=head_sha, check_files=norm_files,
                    files_digest=files_digest, command=command, test_command=effective_test_command,
                    budget_ms=budget_ms, red_verified=False, green_runs=0, median_ms=None,
                    passed=False, reason="fixture_red_requires_test_command", receipt_out=receipt_out,
                )
            tproc = _run_cmd_with_env(runner, effective_test_command, cwd=str(wt_head), timeout=timeout_sec)
            if tproc.returncode != 0:
                return _build_receipt(
                    check_id=check_id, layer=layer, engine=engine, proof_mode=proof_mode,
                    base_sha=base_sha, head_sha=head_sha, check_files=norm_files,
                    files_digest=files_digest, command=command, test_command=effective_test_command,
                    budget_ms=budget_ms, red_verified=False, green_runs=0, median_ms=None,
                    passed=False, reason="fixture_test_failed", receipt_out=receipt_out,
                )
            red_verified = True

        # 阶段 2：ast-grep / test_command 对照验真（base_red 下若配置或默认有 test_command 必跑绿）
        if proof_mode == "base_red" and effective_test_command:
            tproc = _run_cmd_with_env(runner, effective_test_command, cwd=str(wt_head), timeout=timeout_sec)
            if tproc.returncode != 0:
                return _build_receipt(
                    check_id=check_id, layer=layer, engine=engine, proof_mode=proof_mode,
                    base_sha=base_sha, head_sha=head_sha, check_files=norm_files,
                    files_digest=files_digest, command=command, test_command=effective_test_command,
                    budget_ms=budget_ms, red_verified=red_verified, green_runs=0, median_ms=None,
                    passed=False, reason="control_test_failed", receipt_out=receipt_out,
                )

        # 阶段 3：Green & Stability Proof（连续 repeat 次零波动 + 耗时预算）
        durations_ms: list[int] = []
        for idx in range(repeat):
            t0 = time.monotonic()
            gproc = _run_cmd_with_env(runner, command, cwd=str(wt_head), timeout=timeout_sec)
            elapsed_ms = int((time.monotonic() - t0) * 1000)
            durations_ms.append(elapsed_ms)
            if gproc.returncode != 0:
                return _build_receipt(
                    check_id=check_id, layer=layer, engine=engine, proof_mode=proof_mode,
                    base_sha=base_sha, head_sha=head_sha, check_files=norm_files,
                    files_digest=files_digest, command=command, test_command=test_command,
                    budget_ms=budget_ms, red_verified=red_verified, green_runs=idx,
                    median_ms=int(statistics.median(durations_ms)), passed=False,
                    reason="check-flaky-or-failed-on-head", receipt_out=receipt_out,
                )

        median_ms = int(statistics.median(durations_ms))
        if median_ms > budget_ms:
            return _build_receipt(
                check_id=check_id, layer=layer, engine=engine, proof_mode=proof_mode,
                base_sha=base_sha, head_sha=head_sha, check_files=norm_files,
                files_digest=files_digest, command=command, test_command=test_command,
                budget_ms=budget_ms, red_verified=red_verified, green_runs=repeat,
                median_ms=median_ms, passed=False, reason="check-budget-exceeded",
                receipt_out=receipt_out,
            )

        return _build_receipt(
            check_id=check_id, layer=layer, engine=engine, proof_mode=proof_mode,
            base_sha=base_sha, head_sha=head_sha, check_files=norm_files,
            files_digest=files_digest, command=command, test_command=test_command,
            budget_ms=budget_ms, red_verified=red_verified, green_runs=repeat,
            median_ms=median_ms, passed=True, reason=None, receipt_out=receipt_out,
        )
    finally:
        for wt_path in (wt_base, wt_head):
            if wt_path.exists():
                subprocess.run(["git", "worktree", "remove", "--force", str(wt_path)], cwd=repo, capture_output=True)
        shutil.rmtree(tmp_parent, ignore_errors=True)


def _build_receipt(
    *,
    check_id: str,
    layer: str,
    engine: str,
    proof_mode: str,
    base_sha: str,
    head_sha: str,
    check_files: list[str],
    files_digest: str,
    command: list[str],
    test_command: list[str] | None,
    budget_ms: int,
    red_verified: bool,
    green_runs: int,
    median_ms: int | None,
    passed: bool,
    reason: str | None,
    receipt_out: Path | None,
) -> dict[str, Any]:
    receipt: dict[str, Any] = {
        "ok": True,
        "schema_version": 1,
        "check_id": check_id,
        "layer": layer,
        "engine": engine,
        "proof_mode": proof_mode,
        "base_sha": base_sha,
        "head_sha": head_sha,
        "check_files": check_files,
        "check_files_sha256": files_digest,
        "command": command,
        "test_command": test_command,
        "budget_ms": budget_ms,
        "red_verified": red_verified,
        "green_runs": green_runs,
        "median_ms": median_ms,
        "passed": passed,
        "infra_blocked": False,
        "reason": reason,
    }
    if receipt_out is not None:
        _atomic_write_text(receipt_out, json.dumps(receipt, ensure_ascii=False, indent=2) + "\n")
    return receipt


# ============================================================
# WAL 原子晋升（Promote）
# ============================================================


def promote_check(
    repo_root: Path,
    *,
    receipt_path: Path,
    review_path: Path,
    origin_change: str = "",
    origin_finding: str = "",
) -> dict[str, Any]:
    """校验 prove 凭据与异源 review 后，经 WAL 事务单调追加至 manifest.toml 与 verify.toml。"""
    repo = Path(repo_root).resolve()
    lock_path = repo / LOCK_REL
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_fh = _state.acquire_state_lock(lock_path)
    try:
        recover_promote_journal(repo)

        receipt = json.loads(Path(receipt_path).read_text(encoding="utf-8"))
        if not receipt.get("passed"):
            raise RatchetError(f"prove_receipt_not_passed:{receipt.get('reason')}")
        check_id = _validate_check_id(receipt["check_id"])
        check_files = [str(x) for x in receipt.get("check_files") or []]
        live_digest = compute_files_digest(repo, check_files)
        if live_digest != receipt.get("check_files_sha256"):
            raise RatchetError("prove_receipt_digest_mismatch")

        review_data = json.loads(Path(review_path).read_text(encoding="utf-8"))
        if not isinstance(review_data, dict):
            raise RatchetError("review_invalid_object")
        if review_data.get("mutated_repos"):
            raise RatchetError("review_checkout_mutated")
        raw_verdict = str(review_data.get("verdict") or "").strip().lower()
        # P1-12: Accept both "approve" and documented advisory-only "passed-with-advisory" (src/kapi/review.py:135)
        if raw_verdict not in ("approve", "passed-with-advisory"):
            raise RatchetError(f"review_verdict_not_approve:{raw_verdict or 'missing'}")
        cand_commits = review_data.get("candidate_commits")
        if isinstance(cand_commits, dict) and cand_commits:
            receipt_head = str(receipt.get("head_sha") or "").strip().lower()
            if receipt_head:
                matched_commit = False
                for sha in cand_commits.values():
                    sha_s = str(sha or "").strip().lower()
                    # Require >=12 hex chars AND compare entire shorter SHA against longer SHA!
                    if (
                        len(sha_s) >= 12
                        and len(receipt_head) >= 12
                        and all(c in "0123456789abcdef" for c in sha_s)
                        and all(c in "0123456789abcdef" for c in receipt_head)
                    ):
                        shorter, longer = (sha_s, receipt_head) if len(sha_s) <= len(receipt_head) else (receipt_head, sha_s)
                        if longer.startswith(shorter):
                            matched_commit = True
                            break
                if not matched_commit:
                    raise RatchetError("review_commit_mismatch")
        if review_data.get("escalation_findings"):
            raise RatchetError("review_has_escalation_findings")
        # Catch ReadonlyReviewResult.to_dict()["blocking"] AND any high/critical finding unless explicitly `in_scope is False`
        raw_blocking = review_data.get("blocking")
        if (isinstance(raw_blocking, list) and len(raw_blocking) > 0) or (
            isinstance(raw_blocking, int) and not isinstance(raw_blocking, bool) and raw_blocking > 0
        ):
            raise RatchetError("review_not_approved:readonly_blocking_present")
        for f_item in review_data.get("findings") or ():
            if isinstance(f_item, dict):
                scope_val = f_item.get("in_scope")
                if scope_val is False:
                    continue
                f_sev = str(f_item.get("severity") or "").strip().lower()
                f_dt = str(f_item.get("defect_type") or "").strip().lower()
                if f_sev in ("critical", "high") and f_dt not in ("style", "noise"):
                    raise RatchetError(f"review_not_approved:unscoped_{f_sev}_finding")
        parsed_review = _review.parse_review(review_data)
        if parsed_review["blocking"] != 0:
            raise RatchetError(f"review_not_approved:blocking={parsed_review['blocking']}")

        manifest_path = repo / MANIFEST_REL
        verify_path = repo / VERIFY_TOML_REL
        journal_path = repo / JOURNAL_REL

        manifest_prev = {"existed": manifest_path.is_file(), "content": manifest_path.read_text(encoding="utf-8") if manifest_path.is_file() else ""}
        verify_prev = {"existed": verify_path.is_file(), "content": verify_path.read_text(encoding="utf-8") if verify_path.is_file() else ""}

        manifest = load_manifest(repo)
        if any(c.get("id") == check_id and c.get("status") == "active" for c in manifest["checks"]):
            raise RatchetError(f"check_already_active:{check_id}")

        new_entry: dict[str, Any] = {
            "id": check_id,
            "layer": receipt["layer"],
            "engine": receipt["engine"],
            "status": "active",
            "files": check_files,
            "command": list(receipt["command"]),
            "budget_ms": int(receipt["budget_ms"]),
            "proof_mode": receipt["proof_mode"],
            "proven_red_commit": receipt["base_sha"][:12],
            "proven_green_commit": receipt["head_sha"][:12],
            "files_sha256": live_digest,
        }
        if receipt.get("test_command"):
            new_entry["test_command"] = list(receipt["test_command"])
        if origin_change:
            new_entry["origin_change"] = origin_change
        if origin_finding:
            new_entry["origin_finding"] = origin_finding

        manifest["checks"].append(new_entry)
        new_manifest_text = dump_manifest_toml(manifest)

        existing_verify_text = verify_prev["content"] if verify_prev["existed"] else ""
        if verify_path.is_file():
            with verify_path.open("rb") as fh:
                verify_raw = tomllib.load(fh)
        else:
            verify_raw = {"version": 1, "check": []}
        existing_checks = (verify_raw.get("check") or []) + (verify_raw.get("checks") or [])

        # 单调追加：原文件末尾追加 [[check]]，100% 保留原有顶层 protect_paths、preflight.checks 与注释
        recipe_name = f"ratchet-{check_id}"
        protect_list = sorted(set([MANIFEST_REL, *check_files]))
        if receipt["engine"] == "ast-grep" and (repo / SGCONFIG_REL).is_file():
            protect_list = sorted(set([*protect_list, SGCONFIG_REL]))
        new_recipe: dict[str, Any] = {
            "name": recipe_name,
            "argv": list(receipt["command"]),
            "timeout_sec": max(30, int(receipt["budget_ms"] // 1000) * 5 + 30),
            "required": True,
            "protect_paths": protect_list,
        }
        if receipt["engine"] == "ast-grep":
            new_recipe["requires_bin"] = [receipt["command"][0]]
        existing_names = {c.get("name") for c in existing_checks if isinstance(c, dict)}
        if recipe_name not in existing_names:
            new_verify_text = _append_verify_check_toml(existing_verify_text, new_recipe)
        else:
            new_verify_text = existing_verify_text

        # 写前日志（WAL）
        journal_payload = {"check_id": check_id, "manifest_prev": manifest_prev, "verify_prev": verify_prev}
        _atomic_write_text(journal_path, json.dumps(journal_payload, ensure_ascii=False, indent=2) + "\n")

        try:
            _atomic_write_text(manifest_path, new_manifest_text)
            _atomic_write_text(verify_path, new_verify_text)
            # 校验 verify.toml 合法性（含 protect_paths → protected_paths 派生）
            cfg = _verify_recipes.load_verify_config(repo, VERIFY_TOML_REL)
        except Exception:
            recover_promote_journal(repo)
            raise

        journal_path.unlink(missing_ok=True)
        return {"ok": True, "promoted": True, "check_id": check_id, "recipe_name": recipe_name, "protected_paths": list(cfg.protected_paths)}
    finally:
        _state.release_state_lock(lock_fh)


# ============================================================
# 0-Token 批量运行 / 显式退役 / 健康度审计
# ============================================================


def _recover_journal_locked(repo: Path) -> dict[str, Any]:
    """在持有 `.manifest.lock` 文件锁的前提下恢复残留 journal，避免并发误回滚正在执行的 promote。"""
    journal_path = repo / JOURNAL_REL
    if not journal_path.is_file():
        return {"recovered": False}
    lock_path = repo / LOCK_REL
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_fh = _state.acquire_state_lock(lock_path)
    try:
        return recover_promote_journal(repo)
    finally:
        _state.release_state_lock(lock_fh)


def run_checks(
    repo_root: Path,
    *,
    layer: str | None = None,
    check_id: str | None = None,
    timeout_sec: int = 120,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    which_fn: Callable[[str], str | None] = shutil.which,
) -> dict[str, Any]:
    """批量运行 manifest 中所有 active checks。"""
    repo = Path(repo_root).resolve()
    _recover_journal_locked(repo)
    manifest = load_manifest(repo)
    targets = [
        c for c in manifest.get("checks") or []
        if c.get("status", "active") == "active"
        and (layer is None or c.get("layer") == layer)
        and (check_id is None or c.get("id") == check_id)
    ]

    results: list[dict[str, Any]] = []
    all_passed = True
    infra_blocked = False
    for chk in targets:
        cmd = list(chk.get("command") or [])
        try:
            _, eff_cmd = _split_cmd_env(cmd)
        except Exception as exc:
            infra_blocked = True
            all_passed = False
            results.append({
                "id": chk["id"],
                "layer": chk["layer"],
                "engine": chk["engine"],
                "passed": False,
                "infra_blocked": True,
                "reason": str(exc),
                "duration_ms": 0,
            })
            continue
        if not _has_binary(cmd, which_fn):
            infra_blocked = True
            all_passed = False
            results.append({
                "id": chk["id"],
                "layer": chk["layer"],
                "engine": chk["engine"],
                "passed": False,
                "infra_blocked": True,
                "reason": f"missing_bin:{eff_cmd[0] if eff_cmd else '?'}",
                "duration_ms": 0,
            })
            continue
        t0 = time.monotonic()
        try:
            proc = _run_cmd_with_env(runner, cmd, cwd=str(repo), timeout=timeout_sec)
            elapsed_ms = int((time.monotonic() - t0) * 1000)
            ok = proc.returncode == 0
            if not ok:
                all_passed = False
            results.append({
                "id": chk["id"],
                "layer": chk["layer"],
                "engine": chk["engine"],
                "passed": ok,
                "infra_blocked": False,
                "exit_code": proc.returncode,
                "duration_ms": elapsed_ms,
                "budget_ms": int(chk.get("budget_ms", 5000)),
                "over_budget": elapsed_ms > int(chk.get("budget_ms", 5000)),
            })
        except subprocess.TimeoutExpired:
            all_passed = False
            results.append({
                "id": chk["id"],
                "layer": chk["layer"],
                "engine": chk["engine"],
                "passed": False,
                "infra_blocked": False,
                "timed_out": True,
                "duration_ms": timeout_sec * 1000,
            })

    return {
        "ok": True,
        "passed": all_passed,
        "infra_blocked": infra_blocked,
        "total": len(results),
        "failed": sum(1 for r in results if not r["passed"]),
        "results": results,
    }


def retire_check(
    repo_root: Path,
    *,
    check_id: str,
    reason: str,
    superseded_by: str | None = None,
) -> dict[str, Any]:
    """显式退役或合并旧 Check（保留台账历史，不静默删除）。"""
    repo = Path(repo_root).resolve()
    _validate_check_id(check_id)
    if not isinstance(reason, str) or not reason.strip():
        raise RatchetError("retire_reason_required")
    if superseded_by is not None:
        _validate_check_id(superseded_by)

    lock_path = repo / LOCK_REL
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_fh = _state.acquire_state_lock(lock_path)
    try:
        recover_promote_journal(repo)
        manifest = load_manifest(repo)
        target = next((c for c in manifest["checks"] if c.get("id") == check_id), None)
        if target is None:
            raise RatchetError(f"check_not_found:{check_id}")
        if target.get("status") != "active":
            raise RatchetError(f"check_not_active:{check_id}")

        target["status"] = "superseded" if superseded_by else "retired"
        target["retired_reason"] = reason.strip()
        if superseded_by:
            target["superseded_by"] = superseded_by
        _atomic_write_text(repo / MANIFEST_REL, dump_manifest_toml(manifest))
        return {"ok": True, "check_id": check_id, "status": target["status"], "reason": target["retired_reason"], "superseded_by": superseded_by}
    finally:
        _state.release_state_lock(lock_fh)


def audit_checks(
    repo_root: Path,
    *,
    which_fn: Callable[[str], str | None] = shutil.which,
) -> dict[str, Any]:
    """扫描项目棘轮健康度：状态分布、缺失二进制、缺失受保护文件。"""
    repo = Path(repo_root).resolve()
    recovered = _recover_journal_locked(repo)
    manifest = load_manifest(repo)
    checks = manifest.get("checks") or []
    active = [c for c in checks if c.get("status", "active") == "active"]
    retired = [c for c in checks if c.get("status") in ("retired", "superseded")]
    by_layer: dict[str, int] = {}
    missing_bins: set[str] = set()
    missing_files: list[str] = []
    for c in active:
        by_layer[c["layer"]] = by_layer.get(c["layer"], 0) + 1
        cmd = list(c.get("command") or [])
        if cmd and not _has_binary(cmd, which_fn):
            try:
                _, eff_cmd = _split_cmd_env(cmd)
                missing_bins.add(eff_cmd[0] if eff_cmd else cmd[0])
            except Exception:
                missing_bins.add(cmd[0])
        for rel in c.get("files") or []:
            if not (repo / rel).is_file():
                missing_files.append(rel)
    return {
        "ok": True,
        "journal_recovered": recovered["recovered"],
        "active_count": len(active),
        "retired_count": len(retired),
        "by_layer": by_layer,
        "missing_bins": sorted(missing_bins),
        "missing_files": sorted(set(missing_files)),
    }


# ============================================================
# CLI 薄封装（kapi checks {init,prove,promote,run,retire,audit}）
# ============================================================


def _resolve_repo_for_cli(args) -> Path:
    from . import paths as _paths

    raw = getattr(args, "repo", None)
    if raw:
        return Path(raw).resolve()
    return _paths.detect_repo_root()


def cli_init(args) -> None:
    from . import _io

    try:
        out = init_checks_scaffold(_resolve_repo_for_cli(args))
    except Exception as exc:
        _io.emit_error("checks_init_failed", str(exc), exit_code=1)
        return
    _io.emit(out)


def cli_prove(args) -> None:
    from . import _io, telemetry as _telemetry

    try:
        repo = _resolve_repo_for_cli(args)
        check_files = [x.strip() for x in (args.files or "").split(",") if x.strip()]
        command = json.loads(args.command_json)
        test_command = json.loads(args.test_command_json) if getattr(args, "test_command_json", None) else None
        receipt_out = Path(args.receipt_out) if getattr(args, "receipt_out", None) else None
        out = prove_check(
            repo,
            base_ref=args.base,
            head_ref=args.head,
            check_id=args.check_id,
            check_files=check_files,
            command=command,
            engine=args.engine,
            layer=args.layer,
            test_command=test_command,
            budget_ms=args.budget_ms,
            repeat=args.repeat,
            proof_mode=args.proof_mode,
            expected_exception=args.expected_exception,
            receipt_out=receipt_out,
        )
        _telemetry.emit_event({
            "kind": "check.proven",
            "proj_key": repo.name,
            "check_id": args.check_id,
            "layer": args.layer,
            "engine": args.engine,
            "proof_mode": args.proof_mode,
            "passed": bool(out.get("passed")),
            "median_ms": out.get("median_ms"),
        })
    except Exception as exc:
        _io.emit_error("checks_prove_failed", str(exc), exit_code=1)
        return
    _io.emit(out)
    if not out.get("passed"):
        raise SystemExit(1)


def cli_promote(args) -> None:
    from . import _io, telemetry as _telemetry

    try:
        repo = _resolve_repo_for_cli(args)
        out = promote_check(
            repo,
            receipt_path=Path(args.prove_receipt),
            review_path=Path(args.review),
            origin_change=args.origin_change or "",
            origin_finding=args.origin_finding or "",
        )
        manifest = load_manifest(repo)
        entry = next((c for c in manifest["checks"] if c.get("id") == out["check_id"]), {})
        _telemetry.emit_event({
            "kind": "check.promoted",
            "proj_key": repo.name,
            "check_id": out["check_id"],
            "layer": entry.get("layer", "?"),
            "engine": entry.get("engine", "?"),
            "recipe_name": out["recipe_name"],
        })
    except Exception as exc:
        _io.emit_error("checks_promote_failed", str(exc), exit_code=1)
        return
    _io.emit(out)


def cli_run(args) -> None:
    from . import _io, telemetry as _telemetry

    try:
        repo = _resolve_repo_for_cli(args)
        out = run_checks(repo, layer=args.layer, check_id=args.check_id)
        for row in out.get("results") or []:
            if not row.get("passed") and not row.get("infra_blocked"):
                _telemetry.emit_event({
                    "kind": "check.caught",
                    "proj_key": repo.name,
                    "check_id": row["id"],
                    "layer": row["layer"],
                    "engine": row["engine"],
                    "duration_ms": row.get("duration_ms", 0),
                })
    except Exception as exc:
        _io.emit_error("checks_run_failed", str(exc), exit_code=1)
        return
    _io.emit(out)
    if not out.get("passed"):
        raise SystemExit(1)


def cli_retire(args) -> None:
    from . import _io, telemetry as _telemetry

    try:
        repo = _resolve_repo_for_cli(args)
        out = retire_check(repo, check_id=args.check_id, reason=args.reason, superseded_by=args.superseded_by)
        _telemetry.emit_event({
            "kind": "check.retired",
            "proj_key": repo.name,
            "check_id": out["check_id"],
            "status": out["status"],
            "reason": out["reason"],
            "superseded_by": out.get("superseded_by"),
        })
    except Exception as exc:
        _io.emit_error("checks_retire_failed", str(exc), exit_code=1)
        return
    _io.emit(out)


def _slugify_check_id(raw: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (raw or "").lower()).strip("-")
    slug = slug[:48].strip("-") or "defect-invariant"
    if not slug[0].isalnum():
        slug = f"r-{slug}"
    return slug


def draft_check_from_finding(
    repo_root: Path,
    *,
    finding: dict[str, Any],
    rejected_sha: str,
    fixed_sha: str,
    check_id: str | None = None,
    write: bool = False,
    overwrite: bool = False,
) -> dict[str, Any]:
    """Scaffold a Red-Before-Green provable Ratchet check from a confirmed blocking finding.

    Uses `(rejected_sha, fixed_sha)` so `kapi checks prove` can mechanically verify:
    1. RED on `rejected_sha` (fails with `AssertionError` / rule hit),
    2. GREEN 3x consecutively on `fixed_sha`.
    """
    repo = Path(repo_root).resolve()
    proposal = finding.get("check_proposal") if isinstance(finding.get("check_proposal"), dict) else {}
    engine_raw = str(proposal.get("engine") or "invariant-test").strip().lower()
    engine = engine_raw if engine_raw in VALID_ENGINES else "invariant-test"
    layer_raw = str(proposal.get("layer") or "L3").strip().upper()
    layer = layer_raw if layer_raw in VALID_LAYERS else "L3"

    raw_title = str(proposal.get("title") or finding.get("defect_type") or "defect-invariant")
    cid = _validate_check_id(check_id or _slugify_check_id(f"ratchet-{raw_title}"))
    py_slug = cid.replace("-", "_")
    target_file = str(finding.get("file") or "")
    target_line = int(finding.get("line") or 1)
    issue_txt = str(finding.get("issue") or "Regression invariant from confirmed finding").strip()
    fix_txt = str(finding.get("fix") or "").strip()
    rule_hint = str(proposal.get("rule_hint") or issue_txt).strip()

    extra_files: list[tuple[str, str]] = []
    if engine == "ast-grep":
        rel_path = f".kapi/checks/rules/{cid}.yml"
        content = (
            f"id: {cid}\n"
            f"language: Python\n"
            f"severity: error\n"
            f"message: {json.dumps(issue_txt, ensure_ascii=False)}\n"
            f"# Origin: {target_file}:{target_line}\n"
            f"# Hint: {rule_hint}\n"
            f"rule:\n"
            f"  pattern: $TODO_PATTERN\n"
        )
        # P1-11: Always pair ast-grep rules with mandatory valid/invalid test fixture!
        fixture_rel = f".kapi/checks/tests/{cid}-test.yml"
        fixture_content = (
            f"id: {cid}\n"
            "valid:\n"
            "  - \"# Replace with compliant code sample\"\n"
            "invalid:\n"
            "  - \"# Replace with violating code sample from rejected_sha\"\n"
        )
        extra_files.append((fixture_rel, fixture_content))
        prove_cmd = ["sg", "scan", "-c", SGCONFIG_REL, "--rule", rel_path, "--json"]
    else:
        rel_path = f"tests/invariants/test_{py_slug}.py"
        content = (
            f'"""Auto-drafted Kapi Ratchet Invariant: {cid}.\n\n'
            f"Origin Finding: {finding.get('finding_id', '')} ({target_file}:{target_line})\n"
            f"Issue: {issue_txt}\n"
            f"Fix: {fix_txt}\n"
            f"Hint: {rule_hint}\n"
            f"Proven Pair: rejected={rejected_sha[:12]} -> fixed={fixed_sha[:12]}\n"
            '"""\n\n'
            "from __future__ import annotations\n\n"
            "from pathlib import Path\n\n\n"
            f"def test_{py_slug}_invariant() -> None:\n"
            f"    target = Path({json.dumps(target_file)})\n"
            f"    assert target.is_file(), f'Expected target file {{target}} to exist'\n"
            "    # Replace this assertion with the minimal invariant that FAILS on rejected_sha\n"
            "    # and PASSES on fixed_sha, then commit this file and run `kapi checks prove`.\n"
            "    raise AssertionError('Replace placeholder with failing-on-rejected_sha invariant')\n"
        )
        prove_cmd = ["uv", "run", "pytest", "-q", rel_path]

    all_draft_files: list[tuple[str, str]] = [(_clean_check_rel_path(rel_path), content)]
    for ef_rel, ef_body in extra_files:
        all_draft_files.append((_clean_check_rel_path(ef_rel), ef_body))
    norm_rel = all_draft_files[0][0]
    drafted_paths = [p for p, _ in all_draft_files]
    written = False
    if write:
        for fp, _ in all_draft_files:
            out_p = _ensure_no_symlink_under(repo, fp)
            if out_p.exists() and not overwrite:
                raise RatchetError(f"draft_file_already_exists:{fp}")
        for fp, body in all_draft_files:
            out_p = _ensure_no_symlink_under(repo, fp)
            _atomic_write_text(out_p, body)
        written = True

    # P1-11: Point `--head` at `HEAD` (commit containing the completed check file),
    # while keeping `origin_fixed_sha` as provenance!
    prove_cli = (
        f"kapi checks prove --base {rejected_sha} --head HEAD "
        f"--id {cid} --files {','.join(drafted_paths)} --engine {engine} --layer {layer} "
        f"--command-json {json.dumps(json.dumps(prove_cmd))} "
        f"--receipt-out .kapi/checks/{cid}.prove-receipt.json"
    )
    return {
        "ok": True,
        "check_id": cid,
        "layer": layer,
        "engine": engine,
        "file": norm_rel,
        "files": drafted_paths,
        "written": written,
        "rejected_sha": rejected_sha,
        "fixed_sha": fixed_sha,
        "origin_fixed_sha": fixed_sha,
        "origin_finding": str(finding.get("finding_id") or ""),
        "command": prove_cmd,
        "prove_cli": prove_cli,
        "content": content,
        **({"extra_files": {fp: body for fp, body in all_draft_files[1:]}} if len(all_draft_files) > 1 else {}),
    }


def cli_draft(args) -> None:
    from . import _io
    from .v3 import gate_session as _gate_session

    try:
        repo = _resolve_repo_for_cli(args)
        finding: dict[str, Any]
        rejected_sha = str(getattr(args, "base", None) or "").strip()
        fixed_sha = str(getattr(args, "head", None) or "").strip()
        if getattr(args, "finding_json", None):
            finding = json.loads(Path(args.finding_json).read_text(encoding="utf-8"))
            if not rejected_sha or not fixed_sha:
                raise RatchetError("draft_requires_base_and_head_with_finding_json")
        else:
            pair = _gate_session.find_ratchet_candidate_pair(
                repo_root=repo,
                session_id=getattr(args, "session_id", None),
                finding_id=getattr(args, "finding_id", None),
            )
            if pair is None:
                raise RatchetError("no_gate_rejected_to_fixed_pair_found")
            finding = dict(pair["finding"])
            rejected_sha = rejected_sha or str(pair["rejected_sha"])
            fixed_sha = fixed_sha or str(pair["fixed_sha"])

        out = draft_check_from_finding(
            repo,
            finding=finding,
            rejected_sha=rejected_sha,
            fixed_sha=fixed_sha,
            check_id=getattr(args, "check_id", None),
            write=bool(getattr(args, "write", False)),
            overwrite=bool(getattr(args, "overwrite", False)),
        )
    except Exception as exc:
        _io.emit_error("checks_draft_failed", str(exc), exit_code=1)
        return
    _io.emit(out)


def cli_audit(args) -> None:
    from . import _io

    try:
        repo = _resolve_repo_for_cli(args)
        out = audit_checks(repo)
    except Exception as exc:
        _io.emit_error("checks_audit_failed", str(exc), exit_code=1)
        return
    _io.emit(out)


def cli_harden(args) -> None:
    import shlex as _shlex
    from . import _io
    from .v3 import mutation as _mutation

    try:
        repo = _resolve_repo_for_cli(args)
        head_ref = str(getattr(args, "head", "HEAD") or "HEAD").strip()
        if not head_ref or head_ref.startswith("-"):
            raise RatchetError(f"invalid_head_ref:{head_ref!r}")
        head_sha = _git_rev_parse(repo, head_ref)
        raw_base = getattr(args, "base", None)
        if raw_base:
            base_ref = str(raw_base).strip()
            if not base_ref or base_ref.startswith("-"):
                raise RatchetError(f"invalid_base_ref:{base_ref!r}")
            base_sha = _git_rev_parse(repo, base_ref)
        else:
            mb = subprocess.run(
                ["git", "-C", str(repo), "-c", "core.hooksPath=/dev/null", "merge-base", "main", head_sha],
                capture_output=True,
                text=True,
                check=False,
            )
            if mb.returncode == 0 and mb.stdout.strip() and mb.stdout.strip() != head_sha:
                base_sha = mb.stdout.strip()
            else:
                base_sha = _git_rev_parse(repo, f"{head_sha}~1")
        raw_tc = getattr(args, "test_cmd", None)
        test_argv = _shlex.split(raw_tc) if raw_tc else None
        mres = _mutation.run_diff_mutation_suite(
            repo,
            base_sha,
            head_sha,
            mode=str(getattr(args, "mode", "sampled") or "sampled"),
            mutant_budget=int(getattr(args, "mutant_budget", 12) or 12),
            test_argv=test_argv,
        )
        mres["base_sha"] = base_sha
        mres["head_sha"] = head_sha
        mres["ratchet_hardening_candidates"] = _mutation.draft_ratchet_candidates_from_mutants(mres)
    except Exception as exc:
        _io.emit_error("checks_harden_failed", str(exc), exit_code=1)
        return
    _io.emit(mres)
