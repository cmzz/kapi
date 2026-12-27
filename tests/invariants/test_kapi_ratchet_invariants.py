"""Kapi 本仓自举确定性检查（Project Check Ratchet · L3 AST 与契约不变量）.

全部为 0-Token 纯本地确定性检查，通过 `.kapi/checks/manifest.toml` 与
`.kapi/verify.toml` 的 `protect_paths` 锁定，严禁在普通业务改动中弱化或删除。
"""

from __future__ import annotations

import ast
from pathlib import Path

from kapi import telemetry as _telemetry

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_ROOT = REPO_ROOT / "src" / "kapi"

# 经审计的受控执行器白名单（均受 SHA-256 契约或 sandbox 约束），严禁其他模块新增 shell=True。
_SHELL_TRUE_ALLOWLIST = frozenset({
    "src/kapi/v3/oracle.py",
    "src/kapi/v3/verify_recipes.py",
    "src/kapi/v3/registry.py",
})

# 既有受控 worktree 快照逻辑白名单，严禁其他模块新增裸 `git add -A`。
_GIT_ADD_ALL_ALLOWLIST = frozenset({
    "src/kapi/git_ops.py",
    "src/kapi/v3/daemon.py",
})


def test_no_unapproved_shell_true_in_src():
    """R-KAPI-1: 严禁白名单之外的任何 src/kapi 模块引入 shell=True。"""
    violations: list[str] = []
    for py_file in sorted(SRC_ROOT.rglob("*.py")):
        rel = py_file.relative_to(REPO_ROOT).as_posix()
        if rel in _SHELL_TRUE_ALLOWLIST:
            continue
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=rel)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                for kw in node.keywords:
                    if (
                        kw.arg == "shell"
                        and isinstance(kw.value, ast.Constant)
                        and kw.value.value is True
                    ):
                        violations.append(f"{rel}:{node.lineno}")
    assert not violations, f"发现未授权的 shell=True 调用：{violations}"


def test_no_unapproved_git_add_all_in_src():
    """R-KAPI-2: 严禁白名单之外的任何 src/kapi 模块构造 git add -A 或 git add .。"""
    violations: list[str] = []
    for py_file in sorted(SRC_ROOT.rglob("*.py")):
        rel = py_file.relative_to(REPO_ROOT).as_posix()
        if rel in _GIT_ADD_ALL_ALLOWLIST:
            continue
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=rel)
        for node in ast.walk(tree):
            if isinstance(node, (ast.List, ast.Tuple)):
                lits = [
                    e.value for e in node.elts
                    if isinstance(e, ast.Constant) and isinstance(e.value, str)
                ]
                if "add" in lits and ("-A" in lits or "." in lits):
                    violations.append(f"{rel}:{node.lineno}")
    assert not violations, f"发现未授权的 git add -A / . 构造：{violations}"


def test_ratchet_telemetry_contract_registered():
    """R-KAPI-3: ratchet.py 中所有 emit_event kind 必须全部登记在 EMIT_FIELD_CONTRACT。"""
    required_kinds = (
        "check.proposed",
        "check.proven",
        "check.promoted",
        "check.retired",
        "check.caught",
    )
    for kind in required_kinds:
        assert kind in _telemetry.EMIT_FIELD_CONTRACT, f"缺失 telemetry 契约：{kind}"
        assert _telemetry.EMIT_FIELD_CONTRACT[kind], f"telemetry 契约为空：{kind}"

    ratchet_src = SRC_ROOT / "ratchet.py"
    tree = ast.parse(ratchet_src.read_text(encoding="utf-8"))
    emitted: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and getattr(node.func, "attr", None) == "emit_event":
            for arg in node.args:
                if isinstance(arg, ast.Dict):
                    for k, v in zip(arg.keys, arg.values, strict=False):
                        if (
                            isinstance(k, ast.Constant)
                            and k.value == "kind"
                            and isinstance(v, ast.Constant)
                            and isinstance(v.value, str)
                        ):
                            emitted.add(v.value)
    assert emitted, "ratchet.py 应至少 emit 一类 check.* 事件"
    missing = emitted - set(_telemetry.EMIT_FIELD_CONTRACT.keys())
    assert not missing, f"ratchet.py 存在未登记的 telemetry kind：{sorted(missing)}"


def test_v2_meta_harness_slimming_and_zero_trust_invariants():
    """R-KAPI-4: Permanent v2.0.0 Meta-Harness architecture & slimming redlines.

    1. Zero retired self-evolution / series / legacy single-terminal / HTTP coder loop modules.
    2. Total Python LOC across src/kapi/ stays <= 60,000.
    3. Zero NativeWorker provider modules import merge_queue_v3 or OracleReceipt.
    """
    retired_paths = (
        "v3/remember.py",
        "v3/learning.py",
        "v3/experience.py",
        "v3/evaluation.py",
        "v3/outcomes.py",
        "v3/evolution.py",
        "v3/skill_trial.py",
        "v3/series.py",
        "v3/series_store.py",
        "v3/worker_commands.py",
        "v3/capabilities",
        "pipeline.py",
        "coder.py",
        "auto_decide.py",
        "plan.py",
    )
    still_present = [rel for rel in retired_paths if (SRC_ROOT / rel).exists()]
    assert not still_present, f"Retired v1.x modules re-appeared: {still_present}"

    total_loc = sum(
        len(p.read_text(encoding="utf-8").splitlines())
        for p in SRC_ROOT.rglob("*.py")
    )
    assert total_loc <= 60_000, f"src/kapi/ LOC ({total_loc}) exceeded v2.0.0 60,000 LOC redline"

    providers_dir = SRC_ROOT / "v3" / "providers"
    assert providers_dir.is_dir(), "src/kapi/v3/providers/ missing"
    for py_file in sorted(providers_dir.glob("*.py")):
        src = py_file.read_text(encoding="utf-8")
        assert "merge_queue_v3" not in src, f"NativeWorker {py_file.name} must never touch merge_queue_v3"
        assert "OracleReceipt(" not in src, f"NativeWorker {py_file.name} must never construct OracleReceipt"


def find_orca_client_double_violations(tree: ast.AST, rel: str) -> list[str]:
    """Detect forbidden OrcaClient subclassing, patching, or monkeypatching in test ASTs."""
    violations: list[str] = []
    client_aliases: set[str] = {"OrcaClient"}

    def _is_orca_client_ref(node: ast.AST) -> bool:
        if isinstance(node, ast.Name):
            return node.id in client_aliases
        if isinstance(node, ast.Attribute):
            return node.attr == "OrcaClient"
        return False

    def _is_orca_client_str(node: ast.AST) -> bool:
        if not (isinstance(node, ast.Constant) and isinstance(node.value, str)):
            return False
        parts = [p for p in node.value.strip().split(".") if p]
        return any(part in client_aliases for part in parts)

    # Pass 1: fixed-point closure over imports (`OrcaClient as OC`) and chained assignments (`Client = OC`).
    all_nodes = list(ast.walk(tree))
    for node in all_nodes:
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name == "OrcaClient":
                    client_aliases.add(alias.asname or alias.name)
    changed = True
    while changed:
        changed = False
        for node in all_nodes:
            if isinstance(node, ast.Assign) and _is_orca_client_ref(node.value):
                for tgt in node.targets:
                    if isinstance(tgt, ast.Name) and tgt.id not in client_aliases:
                        client_aliases.add(tgt.id)
                        changed = True
            elif isinstance(node, ast.AnnAssign) and node.value is not None and _is_orca_client_ref(node.value):
                if isinstance(node.target, ast.Name) and node.target.id not in client_aliases:
                    client_aliases.add(node.target.id)
                    changed = True

    # Pass 2: flag subclassing, monkeypatch.setattr / patch / patch.object, and direct attribute assignment.
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            if any(_is_orca_client_ref(base) for base in node.bases):
                violations.append(f"{rel}:{node.lineno}:subclass:{node.name}")
        elif isinstance(node, ast.Call):
            func = node.func
            attr_name = func.attr if isinstance(func, ast.Attribute) else (func.id if isinstance(func, ast.Name) else "")
            if attr_name in ("setattr", "patch", "object"):
                kw_map = {kw.arg: kw.value for kw in node.keywords if kw.arg}
                target_nodes: list[ast.AST] = list(node.args[:2])
                for key in ("target", "name", "attribute"):
                    if key in kw_map:
                        target_nodes.append(kw_map[key])
                if any(_is_orca_client_ref(arg) or _is_orca_client_str(arg) for arg in target_nodes):
                    violations.append(f"{rel}:{node.lineno}:{attr_name}:OrcaClient")
        elif isinstance(node, ast.Assign):
            for tgt in node.targets:
                if isinstance(tgt, ast.Attribute) and (_is_orca_client_ref(tgt.value) or tgt.attr == "OrcaClient"):
                    violations.append(f"{rel}:{node.lineno}:assign:{tgt.attr}")
        elif isinstance(node, ast.AnnAssign):
            tgt = node.target
            if isinstance(tgt, ast.Attribute) and (_is_orca_client_ref(tgt.value) or tgt.attr == "OrcaClient"):
                violations.append(f"{rel}:{node.lineno}:assign:{tgt.attr}")
    return violations


def test_no_orca_client_subclass_or_monkeypatch_in_tests():
    """R-KAPI-5: Forbid subclassing or monkeypatching OrcaClient in tests; use real OrcaClient(runner=...)."""
    tests_root = REPO_ROOT / "tests"
    violations: list[str] = []
    for py_file in sorted(tests_root.rglob("*.py")):
        rel = py_file.relative_to(REPO_ROOT).as_posix()
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=rel)
        violations.extend(find_orca_client_double_violations(tree, rel))
    assert not violations, (
        "Tests must use real OrcaClient(runner=...) instead of subclassing/monkeypatching OrcaClient: "
        f"{violations}"
    )

