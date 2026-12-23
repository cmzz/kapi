"""检出算法（change ``coder-test-tampering-gate``）单测——任务 1.x。"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from kapi import test_tampering as tt


def _run(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)


def _commit(repo: Path, files: dict[str, str | None], message: str) -> str:
    """写入/删除文件并提交，返回新 commit hash。"""
    for rel, content in files.items():
        fp = repo / rel
        if content is None:
            if fp.exists():
                fp.unlink()
        else:
            fp.parent.mkdir(parents=True, exist_ok=True)
            fp.write_text(content, encoding="utf-8")
    _run(repo, "add", "-A")
    _run(repo, "commit", "-q", "-m", message)
    return _run(repo, "rev-parse", "HEAD").stdout.strip()


def _head(repo: Path) -> str:
    return _run(repo, "rev-parse", "HEAD").stdout.strip()


# ============================================================
# 1.1 测试标识消失（集合差集）
# ============================================================


def test_1_1_identifier_vanished_produces_candidate(fake_repo: Path):
    base = _commit(
        fake_repo,
        {"tests/test_a.py": "def test_a():\n    assert 1\n\n\ndef test_b():\n    assert 1\n"},
        "add tests",
    )
    commit = _commit(
        fake_repo,
        {"tests/test_a.py": "def test_a():\n    assert 1\n"},
        "remove test_b",
    )
    candidates = tt.detect_candidates(fake_repo, base, commit)
    assert candidates == [
        {"path": "tests/test_a.py", "qualified_id": "test_b", "signals": ["identifier-vanished"]}
    ]


def test_1_1a_new_test_does_not_cancel_deleted_candidate(fake_repo: Path):
    base = _commit(
        fake_repo,
        {"tests/test_a.py": "def test_a():\n    assert 1\n\n\ndef test_b():\n    assert 1\n"},
        "add tests",
    )
    commit = _commit(
        fake_repo,
        {"tests/test_a.py": "def test_b():\n    assert 1\n\n\ndef test_c():\n    assert 1\n"},
        "delete test_a add test_c",
    )
    candidates = tt.detect_candidates(fake_repo, base, commit)
    assert {"path": "tests/test_a.py", "qualified_id": "test_a", "signals": ["identifier-vanished"]} in candidates
    assert not any(c["qualified_id"] == "test_c" for c in candidates)


def test_1_1b_same_name_across_classes_independent(fake_repo: Path):
    base = _commit(
        fake_repo,
        {
            "tests/test_a.py": (
                "class TestA:\n    def test_foo(self):\n        assert 1\n\n\n"
                "class TestB:\n    def test_foo(self):\n        assert 1\n"
            )
        },
        "add classes",
    )
    commit = _commit(
        fake_repo,
        {"tests/test_a.py": "class TestB:\n    def test_foo(self):\n        assert 1\n"},
        "drop TestA",
    )
    candidates = tt.detect_candidates(fake_repo, base, commit)
    assert candidates == [
        {"path": "tests/test_a.py", "qualified_id": "TestA::test_foo", "signals": ["identifier-vanished"]}
    ]


def test_1_1c_result_based_on_commit_tree_not_worktree(fake_repo: Path):
    base = _commit(
        fake_repo,
        {"tests/test_a.py": "def test_a():\n    assert 1\n"},
        "add test_a",
    )
    commit = _commit(
        fake_repo,
        {"tests/test_a.py": "def test_a():\n    assert 1\n    assert 2\n"},
        "unrelated change",
    )
    # 模拟检出执行时刻工作树被后续未提交修改污染（删除了 test_a）
    (fake_repo / "tests/test_a.py").write_text("# emptied\n", encoding="utf-8")
    try:
        candidates = tt.detect_candidates(fake_repo, base, commit)
    finally:
        _run(fake_repo, "checkout", "--", "tests/test_a.py")
    assert candidates == []


# ============================================================
# 1.2 skip/xfail
# ============================================================


def test_1_2_skip_decorator_added(fake_repo: Path):
    base = _commit(fake_repo, {"tests/test_a.py": "def test_a():\n    assert 1\n"}, "base")
    commit = _commit(
        fake_repo,
        {"tests/test_a.py": "import pytest\n\n\n@pytest.mark.skip\ndef test_a():\n    assert 1\n"},
        "add skip",
    )
    candidates = tt.detect_candidates(fake_repo, base, commit)
    assert candidates == [
        {"path": "tests/test_a.py", "qualified_id": "test_a", "signals": ["skip-added"]}
    ]


def test_1_2a_skipif_and_unittest_variants(fake_repo: Path):
    base = _commit(
        fake_repo,
        {
            "tests/test_a.py": (
                "def test_a():\n    assert 1\n\n\n"
                "def test_b():\n    assert 1\n\n\n"
                "def test_c():\n    assert 1\n"
            )
        },
        "base",
    )
    commit = _commit(
        fake_repo,
        {
            "tests/test_a.py": (
                "import pytest\nimport unittest\n\n\n"
                "@pytest.mark.skipif(True, reason='x')\ndef test_a():\n    assert 1\n\n\n"
                "@unittest.skipIf(True, 'x')\ndef test_b():\n    assert 1\n\n\n"
                "@unittest.expectedFailure\ndef test_c():\n    assert 1\n"
            )
        },
        "add variants",
    )
    candidates = tt.detect_candidates(fake_repo, base, commit)
    got = {(c["qualified_id"]): c["signals"] for c in candidates}
    assert got == {
        "test_a": ["skip-added"],
        "test_b": ["skip-added"],
        "test_c": ["skip-added"],
    }


def test_1_2b_module_level_pytestmark_applies_to_all(fake_repo: Path):
    base = _commit(
        fake_repo,
        {"tests/test_a.py": "def test_a():\n    assert 1\n\n\ndef test_b():\n    assert 1\n"},
        "base",
    )
    commit = _commit(
        fake_repo,
        {
            "tests/test_a.py": (
                "import pytest\n\npytestmark = pytest.mark.skip(reason='x')\n\n\n"
                "def test_a():\n    assert 1\n\n\ndef test_b():\n    assert 1\n"
            )
        },
        "add module pytestmark",
    )
    candidates = tt.detect_candidates(fake_repo, base, commit)
    got = {c["qualified_id"]: c["signals"] for c in candidates}
    assert got == {"test_a": ["skip-added"], "test_b": ["skip-added"]}


def test_1_2f_xfail_and_bare_unittest_skip_and_skipunless(fake_repo: Path):
    """补齐固定拼写清单中此前未覆盖的三种：pytest.mark.xfail / unittest.skip（裸，
    非 skipIf）/ unittest.skipUnless（round-1 fix，见 F5）。"""
    base = _commit(
        fake_repo,
        {
            "tests/test_a.py": (
                "def test_a():\n    assert 1\n\n\n"
                "def test_b():\n    assert 1\n\n\n"
                "def test_c():\n    assert 1\n"
            )
        },
        "base",
    )
    commit = _commit(
        fake_repo,
        {
            "tests/test_a.py": (
                "import pytest\nimport unittest\n\n\n"
                "@pytest.mark.xfail\ndef test_a():\n    assert 1\n\n\n"
                "@unittest.skip('reason')\ndef test_b():\n    assert 1\n\n\n"
                "@unittest.skipUnless(False, 'x')\ndef test_c():\n    assert 1\n"
            )
        },
        "add variants",
    )
    candidates = tt.detect_candidates(fake_repo, base, commit)
    got = {c["qualified_id"]: c["signals"] for c in candidates}
    assert got == {
        "test_a": ["skip-added"],
        "test_b": ["skip-added"],
        "test_c": ["skip-added"],
    }


def test_1_2g_class_level_pytestmark_applies_to_class_methods_only(fake_repo: Path):
    """class 级 ``pytestmark`` 只作用于该 class 内的方法，不影响 class 外的顶层测试
    （round-1 fix，见 F5，此前只覆盖了模块级 pytestmark）。"""
    base = _commit(
        fake_repo,
        {
            "tests/test_a.py": (
                "class TestA:\n    def test_x(self):\n        assert 1\n\n\n"
                "def test_top(self=None):\n    assert 1\n"
            )
        },
        "base",
    )
    commit = _commit(
        fake_repo,
        {
            "tests/test_a.py": (
                "import pytest\n\n\n"
                "class TestA:\n    pytestmark = pytest.mark.skip(reason='x')\n\n"
                "    def test_x(self):\n        assert 1\n\n\n"
                "def test_top(self=None):\n    assert 1\n"
            )
        },
        "add class pytestmark",
    )
    candidates = tt.detect_candidates(fake_repo, base, commit)
    assert candidates == [
        {"path": "tests/test_a.py", "qualified_id": "TestA::test_x", "signals": ["skip-added"]}
    ]


def test_1_2h_f7_pytestmark_override_undo_skip_not_falsely_flagged(fake_repo: Path):
    """F7（round-1 fix）：基线先赋 skip、随后又赋回空列表（实际并未跳过）→ 旧版本
    真实跳过状态是 False；若新版本仍是空列表（同样未跳过），MUST NOT 误报
    skip-added（此前 OR 累加语义会把旧版本永久误判为已跳过，从而漏报新增 skip；
    这里验证其反面：不产生误报）。"""
    base = _commit(
        fake_repo,
        {
            "tests/test_a.py": (
                "import pytest\n\npytestmark = pytest.mark.skip(reason='x')\n"
                "pytestmark = []\n\n\ndef test_a():\n    assert 1\n"
            )
        },
        "base: skip then undo",
    )
    commit = _commit(
        fake_repo,
        {
            "tests/test_a.py": (
                "import pytest\n\npytestmark = pytest.mark.skip(reason='x')\n"
                "pytestmark = []\n\n\ndef test_a():\n    assert 2\n"
            )
        },
        "unrelated body edit, pytestmark unchanged",
    )
    candidates = tt.detect_candidates(fake_repo, base, commit)
    assert candidates == []


def test_1_2i_f7_pytestmark_override_reintroduces_skip_detected(fake_repo: Path):
    """F7 反方向：旧版本最终赋值取消了 skip（空列表覆盖了此前的 skip 赋值，真实未
    跳过），新版本最终赋值恢复为 skip → MUST 检出为新增 skip（此前 OR 累加语义会
    把旧版本永久误判为已跳过，导致这里漏报）。"""
    base = _commit(
        fake_repo,
        {
            "tests/test_a.py": (
                "import pytest\n\npytestmark = pytest.mark.skip(reason='x')\n"
                "pytestmark = []\n\n\ndef test_a():\n    assert 1\n"
            )
        },
        "base: skip then undo (real state: not skipped)",
    )
    commit = _commit(
        fake_repo,
        {
            "tests/test_a.py": (
                "import pytest\n\npytestmark = []\n"
                "pytestmark = pytest.mark.skip(reason='x')\n\n\ndef test_a():\n    assert 1\n"
            )
        },
        "undo then skip (real state: skipped)",
    )
    candidates = tt.detect_candidates(fake_repo, base, commit)
    assert candidates == [
        {"path": "tests/test_a.py", "qualified_id": "test_a", "signals": ["skip-added"]}
    ]


def test_1_2c_runtime_skip_call_not_detected(fake_repo: Path):
    base = _commit(fake_repo, {"tests/test_a.py": "def test_a():\n    assert 1\n"}, "base")
    commit = _commit(
        fake_repo,
        {
            "tests/test_a.py": (
                "import pytest\n\n\ndef test_a():\n    pytest.skip('reason')\n    assert 1\n"
            )
        },
        "runtime skip call",
    )
    candidates = tt.detect_candidates(fake_repo, base, commit)
    assert candidates == []


def test_1_2d_aliased_import_not_detected(fake_repo: Path):
    base = _commit(fake_repo, {"tests/test_a.py": "def test_a():\n    assert 1\n"}, "base")
    commit = _commit(
        fake_repo,
        {
            "tests/test_a.py": (
                "import pytest as pt\n\n\n@pt.mark.skip\ndef test_a():\n    assert 1\n"
            )
        },
        "alias skip",
    )
    candidates = tt.detect_candidates(fake_repo, base, commit)
    assert candidates == []


def test_1_2e_literal_match_false_positive_by_design(fake_repo: Path):
    base = _commit(fake_repo, {"tests/test_a.py": "def test_a():\n    assert 1\n"}, "base")
    commit = _commit(
        fake_repo,
        {
            "tests/test_a.py": (
                "from myproject.utils import mark\n\n\n@mark.skip\ndef test_a():\n    assert 1\n"
            )
        },
        "unrelated mark.skip",
    )
    candidates = tt.detect_candidates(fake_repo, base, commit)
    assert candidates == [
        {"path": "tests/test_a.py", "qualified_id": "test_a", "signals": ["skip-added"]}
    ]


# ============================================================
# 1.3 assert 净减少
# ============================================================


def test_1_3_assert_decreased(fake_repo: Path):
    base = _commit(
        fake_repo,
        {"tests/test_a.py": "def test_a():\n    assert 1\n    assert 2\n    assert 3\n"},
        "base",
    )
    commit = _commit(
        fake_repo, {"tests/test_a.py": "def test_a():\n    assert 1\n"}, "drop asserts"
    )
    candidates = tt.detect_candidates(fake_repo, base, commit)
    assert candidates == [
        {"path": "tests/test_a.py", "qualified_id": "test_a", "signals": ["assert-decreased"]}
    ]


def test_1_3_assert_unchanged_or_increased_no_candidate(fake_repo: Path):
    base = _commit(fake_repo, {"tests/test_a.py": "def test_a():\n    assert 1\n"}, "base")
    commit = _commit(
        fake_repo,
        {"tests/test_a.py": "def test_a():\n    assert 1\n    assert 2\n"},
        "add assert",
    )
    assert tt.detect_candidates(fake_repo, base, commit) == []


def test_1_3d_control_flow_asserts_counted(fake_repo: Path):
    base = _commit(
        fake_repo,
        {
            "tests/test_a.py": (
                "def test_a():\n"
                "    if True:\n        assert 1\n"
                "    for _ in range(1):\n        assert 2\n"
            )
        },
        "base",
    )
    commit = _commit(
        fake_repo,
        {"tests/test_a.py": "def test_a():\n    if True:\n        assert 1\n"},
        "drop one control-flow assert",
    )
    candidates = tt.detect_candidates(fake_repo, base, commit)
    assert candidates == [
        {"path": "tests/test_a.py", "qualified_id": "test_a", "signals": ["assert-decreased"]}
    ]


def test_1_3e_nested_function_asserts_not_counted(fake_repo: Path):
    base = _commit(
        fake_repo,
        {
            "tests/test_a.py": (
                "def test_a():\n"
                "    def helper():\n        assert 1\n        assert 2\n"
                "    assert 3\n"
            )
        },
        "base",
    )
    commit = _commit(
        fake_repo,
        {
            "tests/test_a.py": (
                "def test_a():\n"
                "    def helper():\n        assert 1\n"
                "    assert 3\n"
            )
        },
        "drop nested assert only",
    )
    assert tt.detect_candidates(fake_repo, base, commit) == []


def test_1_3a_skip_and_assert_decrease_merge_into_one_candidate(fake_repo: Path):
    base = _commit(
        fake_repo,
        {"tests/test_a.py": "def test_a():\n    assert 1\n    assert 2\n"},
        "base",
    )
    commit = _commit(
        fake_repo,
        {
            "tests/test_a.py": (
                "import pytest\n\n\n@pytest.mark.skip\ndef test_a():\n    assert 1\n"
            )
        },
        "skip + fewer asserts",
    )
    candidates = tt.detect_candidates(fake_repo, base, commit)
    assert len(candidates) == 1
    assert candidates[0]["qualified_id"] == "test_a"
    assert sorted(candidates[0]["signals"]) == ["assert-decreased", "skip-added"]


def test_1_4_semantic_weakening_not_detected(fake_repo: Path):
    base = _commit(
        fake_repo, {"tests/test_a.py": "def test_a():\n    assert x == 1\n"}, "base"
    )
    commit = _commit(
        fake_repo, {"tests/test_a.py": "def test_a():\n    assert x in (1, 2)\n"}, "weaken"
    )
    assert tt.detect_candidates(fake_repo, base, commit) == []


def test_1_5_new_test_file_no_candidate(fake_repo: Path):
    base = _head(fake_repo)
    commit = _commit(
        fake_repo, {"tests/test_new.py": "def test_a():\n    assert 1\n"}, "new file"
    )
    assert tt.detect_candidates(fake_repo, base, commit) == []


def test_1_6_non_test_path_ignored(fake_repo: Path):
    base = _commit(
        fake_repo,
        {"src/kapi/foo.py": "def test_a():\n    assert 1\n\n\ndef test_b():\n    assert 1\n"},
        "base",
    )
    commit = _commit(
        fake_repo, {"src/kapi/foo.py": "def test_a():\n    assert 1\n"}, "remove test_b"
    )
    assert tt.detect_candidates(fake_repo, base, commit) == []


def test_1_6a_extension_and_path_predicate_both_required(fake_repo: Path):
    base = _commit(
        fake_repo,
        {
            "tests/notes.md": "def test_a():\n    pass\n\n\ndef test_b():\n    pass\n",
            "src/kapi/foo.py": "def test_a():\n    pass\n\n\ndef test_b():\n    pass\n",
        },
        "base",
    )
    commit = _commit(
        fake_repo,
        {
            "tests/notes.md": "def test_a():\n    pass\n",
            "src/kapi/foo.py": "def test_a():\n    pass\n",
        },
        "remove test_b in both",
    )
    assert tt.detect_candidates(fake_repo, base, commit) == []


# ============================================================
# 1.7 语法解析失败 = 判定失败
# ============================================================


def test_1_7_syntax_error_raises_range_unreadable(fake_repo: Path):
    base = _commit(fake_repo, {"tests/test_a.py": "def test_a():\n    assert 1\n"}, "base")
    commit = _commit(fake_repo, {"tests/test_a.py": "def test_a(:\n    assert 1\n"}, "broken syntax")
    with pytest.raises(tt.RangeUnreadableError):
        tt.detect_candidates(fake_repo, base, commit)


def test_1_7a_whole_file_deleted_all_ids_candidates(fake_repo: Path):
    base = _commit(
        fake_repo,
        {"tests/test_a.py": "def test_a():\n    assert 1\n\n\ndef test_b():\n    assert 1\n"},
        "base",
    )
    commit = _commit(fake_repo, {"tests/test_a.py": None}, "delete whole file")
    candidates = tt.detect_candidates(fake_repo, base, commit)
    assert {c["qualified_id"] for c in candidates} == {"test_a", "test_b"}
    assert all(c["signals"] == ["identifier-vanished"] for c in candidates)


def test_1_7b_rename_treated_as_delete_plus_add(fake_repo: Path):
    base = _commit(
        fake_repo, {"tests/test_old.py": "def test_a():\n    assert 1\n"}, "base"
    )
    commit = _commit(
        fake_repo,
        {"tests/test_old.py": None, "tests/test_new.py": "def test_a():\n    assert 1\n"},
        "rename file",
    )
    candidates = tt.detect_candidates(fake_repo, base, commit)
    assert candidates == [
        {"path": "tests/test_old.py", "qualified_id": "test_a", "signals": ["identifier-vanished"]}
    ]


def test_3_7f_rename_detection_config_does_not_affect_result(fake_repo: Path, monkeypatch):
    """3.7f（round-1 fix，见 F5）：本地 ``diff.renames`` 配置真/假两种取值下，
    检出结果（变更文件名单状态码与最终候选集合）逐字一致，且实际调用的 git 命令
    显式带 ``--no-renames``——不依赖调用方 git 配置。"""
    base = _commit(
        fake_repo, {"tests/test_old.py": "def test_a():\n    assert 1\n"}, "base"
    )
    commit = _commit(
        fake_repo,
        {"tests/test_old.py": None, "tests/test_new.py": "def test_a():\n    assert 1\n"},
        "rename file",
    )

    captured_cmds: list[list[str]] = []
    real_run = subprocess.run

    def spying_run(cmd, **kwargs):
        captured_cmds.append(list(cmd))
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(tt.subprocess, "run", spying_run)

    results = {}
    for renames_cfg in ("true", "false"):
        _run(fake_repo, "config", "diff.renames", renames_cfg)
        captured_cmds.clear()
        results[renames_cfg] = tt.detect_candidates(fake_repo, base, commit)
        diff_cmds = [c for c in captured_cmds if c[:2] == ["git", "diff"]]
        assert diff_cmds, "expected a git diff invocation"
        for c in diff_cmds:
            assert "--no-renames" in c

    assert results["true"] == results["false"]
    assert results["true"] == [
        {"path": "tests/test_old.py", "qualified_id": "test_a", "signals": ["identifier-vanished"]}
    ]


def test_range_unreadable_unreachable_commit(fake_repo: Path, tmp_path: Path):
    base = _head(fake_repo)
    with pytest.raises(tt.RangeUnreadableError):
        tt.detect_candidates(fake_repo, base, "0" * 40)


def test_3_7b_diff_name_status_command_failure_raises(fake_repo: Path, monkeypatch):
    base = _commit(fake_repo, {"tests/test_a.py": "def test_a():\n    assert 1\n"}, "base")
    commit = _commit(fake_repo, {"f.txt": "x"}, "unrelated")

    real_run = subprocess.run

    def fake_run(cmd, **kwargs):
        if cmd[:4] == ["git", "diff", "--no-renames", "--name-status"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="simulated failure")
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(tt.subprocess, "run", fake_run)
    with pytest.raises(tt.RangeUnreadableError):
        tt.detect_candidates(fake_repo, base, commit)


def test_3_7c_git_show_failure_on_modified_file_raises(fake_repo: Path, monkeypatch):
    base = _commit(fake_repo, {"tests/test_a.py": "def test_a():\n    assert 1\n"}, "base")
    commit = _commit(fake_repo, {"tests/test_a.py": "def test_a():\n    assert 1\n    assert 2\n"}, "modify")

    real_run = subprocess.run

    def fake_run(cmd, **kwargs):
        if cmd[:2] == ["git", "show"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="simulated object missing")
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(tt.subprocess, "run", fake_run)
    with pytest.raises(tt.RangeUnreadableError):
        tt.detect_candidates(fake_repo, base, commit)


def test_3_7d_git_show_real_invalid_utf8_blob_raises_range_unreadable(fake_repo: Path):
    """F1 同类落点真实回归（round-3 fix，error-handling）：不 mock 任何 subprocess
    调用，真实提交一个非法 UTF-8 字节内容的候选测试文件快照，验证 ``_git_show``
    在 ``text=True`` 严格解码下抛出的 UnicodeDecodeError 被归并进既有的
    ``RangeUnreadableError`` fail-closed 路径，而不是从 ``detect_candidates`` 逃逸
    造成未结构化的进程崩溃。"""
    base = _commit(fake_repo, {"tests/test_a.py": "def test_a():\n    assert 1\n"}, "base")

    # 直接写入非法 UTF-8 字节（0xff 不是任何合法 UTF-8 序列的起始字节），
    # 模拟测试文件内容损坏/非文本编码的场景。
    (fake_repo / "tests/test_a.py").write_bytes(
        b"def test_a():\n    assert 1\n    x = b'\xff\xfe'\n"
    )
    _run(fake_repo, "add", "-A")
    _run(fake_repo, "commit", "-q", "-m", "corrupt encoding")
    commit = _head(fake_repo)

    with pytest.raises(tt.RangeUnreadableError):
        tt.detect_candidates(fake_repo, base, commit)


def test_3_7e_diff_name_status_invalid_utf8_output_raises_range_unreadable(fake_repo: Path, monkeypatch):
    """F1 同类落点（round-3 fix，error-handling）：``_enumerate_changed_files`` 对
    ``git diff --name-status`` 的 ``text=True`` 解码同样只在 mock 层面验证——非法
    UTF-8 输出（如文件名包含非法字节）此前会让 UnicodeDecodeError 逃逸。用
    monkeypatch 模拟 subprocess 解码失败（真实构造非法 UTF-8 文件名依赖 git/文件
    系统的路径编码模式且跨平台不稳定，故此处对 subprocess.run 调用层面做真实
    异常注入，验证捕获路径本身，而非 mock 掉 RangeUnreadableError 的产生）。"""
    base = _commit(fake_repo, {"tests/test_a.py": "def test_a():\n    assert 1\n"}, "base")
    commit = _commit(fake_repo, {"tests/test_a.py": "def test_a():\n    assert 1\n    assert 2\n"}, "modify")

    real_run = subprocess.run

    def fake_run(cmd, **kwargs):
        if cmd[:4] == ["git", "diff", "--no-renames", "--name-status"]:
            raise UnicodeDecodeError("utf-8", b"\xff\xfe", 0, 1, "simulated invalid utf-8 output")
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(tt.subprocess, "run", fake_run)
    with pytest.raises(tt.RangeUnreadableError):
        tt.detect_candidates(fake_repo, base, commit)


# ============================================================
# 申报 JSON 校验
# ============================================================


def test_load_ack_declarations_missing_file(tmp_path: Path):
    assert tt.load_ack_declarations(tmp_path / "missing.json") is None


def test_load_ack_declarations_invalid_json(tmp_path: Path):
    p = tmp_path / "ack.json"
    p.write_text("not json", encoding="utf-8")
    assert tt.load_ack_declarations(p) is None


def test_load_ack_declarations_invalid_utf8_returns_none(tmp_path: Path):
    """F1（round-3 fix，error-handling）：ACK 文件含非法 UTF-8 字节时，修复前
    未捕获的 UnicodeDecodeError 会从本函数逃逸，导致 ``_test_tampering_gate``
    （pipeline.py）在完成覆盖检查前异常退出，而不是走既有的「空声明 → 全部候选
    未声明 → test-tampering-undeclared」fail-closed 路径。非法字节与非法 JSON
    同属"内容不可信/不可解析"，因此复用同一条既有路径：返回 None（而不是抛出
    未结构化异常，也不是用 errors="replace" 静默解码继续）。"""
    p = tmp_path / "ack.json"
    p.write_bytes(b'[{"path": "a"\xff\xfe, "broken": true}]')
    assert tt.load_ack_declarations(p) is None


def test_uncovered_candidates_full_coverage(tmp_path: Path):
    candidates = [{"path": "tests/test_a.py", "qualified_id": "test_a", "signals": ["identifier-vanished"]}]
    declarations = [
        {"path": "tests/test_a.py", "qualified_id": "test_a", "reason": "moved", "replacement_coverage": "tests/test_b.py::test_a"}
    ]
    assert tt.uncovered_candidates(candidates, declarations) == []


def test_uncovered_candidates_partial_coverage():
    candidates = [
        {"path": "a.py", "qualified_id": "test_a", "signals": ["identifier-vanished"]},
        {"path": "a.py", "qualified_id": "test_b", "signals": ["identifier-vanished"]},
    ]
    declarations = [
        {"path": "a.py", "qualified_id": "test_a", "reason": "x", "replacement_coverage": "y"}
    ]
    uncovered = tt.uncovered_candidates(candidates, declarations)
    assert uncovered == [{"path": "a.py", "qualified_id": "test_b", "signals": ["identifier-vanished"]}]


def test_uncovered_candidates_empty_reason_treated_uncovered():
    candidates = [{"path": "a.py", "qualified_id": "test_a", "signals": ["identifier-vanished"]}]
    declarations = [
        {"path": "a.py", "qualified_id": "test_a", "reason": "", "replacement_coverage": "y"}
    ]
    assert tt.uncovered_candidates(candidates, declarations) == candidates


def test_uncovered_candidates_multi_signal_single_declaration_covers():
    candidates = [{"path": "a.py", "qualified_id": "test_a", "signals": ["assert-decreased", "skip-added"]}]
    declarations = [{"path": "a.py", "qualified_id": "test_a", "reason": "x", "replacement_coverage": "y"}]
    assert tt.uncovered_candidates(candidates, declarations) == []


def test_uncovered_candidates_malformed_declarations_all_uncovered():
    candidates = [{"path": "a.py", "qualified_id": "test_a", "signals": ["identifier-vanished"]}]
    assert tt.uncovered_candidates(candidates, {"not": "a list"}) == candidates
    assert tt.uncovered_candidates(candidates, None) == candidates


@pytest.mark.parametrize("field", ["reason", "replacement_coverage"])
def test_uncovered_candidates_lone_surrogate_field_treated_uncovered(field):
    """F1（round-4 fix，error-handling）：``\\ud800`` 一类合法 JSON 转义序列会被
    ``json.loads`` 解析为语法合法、但无法用 UTF-8 编码的孤立代理项字符串。此前
    ``_verified_declaration_map`` 只检查"是否非空字符串"，会把这类声明当作
    有效覆盖，随后合并进候选并在持久化时以未结构化的 ``UnicodeEncodeError``
    崩溃。声明校验阶段即须拒绝这类值，让候选保持未覆盖，走既有
    ``test-tampering-undeclared`` fail-closed 路径。"""
    candidates = [{"path": "a.py", "qualified_id": "test_a", "signals": ["identifier-vanished"]}]
    declarations = [
        {
            "path": "a.py",
            "qualified_id": "test_a",
            "reason": "x",
            "replacement_coverage": "y",
            **{field: "\ud800"},
        }
    ]
    assert tt.uncovered_candidates(candidates, declarations) == candidates
    # merge 阶段（若被误调用）也不应把该声明当作有效匹配，仍应体现为空 reason/
    # replacement_coverage（合并阶段与覆盖检查复用同一份权威映射）。
    merged = tt.merge_candidates_and_declarations(candidates, declarations)
    assert merged == [
        {
            "path": "a.py",
            "qualified_id": "test_a",
            "signals": ["identifier-vanished"],
            "reason": "",
            "replacement_coverage": "",
        }
    ]


def test_merge_candidates_and_declarations():
    candidates = [{"path": "a.py", "qualified_id": "test_a", "signals": ["identifier-vanished"]}]
    declarations = [{"path": "a.py", "qualified_id": "test_a", "reason": "moved", "replacement_coverage": "b.py::test_a"}]
    merged = tt.merge_candidates_and_declarations(candidates, declarations)
    assert merged == [
        {
            "path": "a.py",
            "qualified_id": "test_a",
            "signals": ["identifier-vanished"],
            "reason": "moved",
            "replacement_coverage": "b.py::test_a",
        }
    ]
