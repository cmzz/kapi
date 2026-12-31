"""测试篡改确定性检出（change ``coder-test-tampering-gate``）。

三类语法层信号，均限定 Python/pytest 测试文件（判据见 ``spec.md``）：

1. 测试标识（``qualified_test_id``）从基线消失——集合差集判据。
2. 新增 skip/xfail 装饰器（含模块/class 级 ``pytestmark``）。
3. 既有测试函数体内 ``assert`` 语句数量净减少（不递归进嵌套 def/lambda）。

快照来源统一为 commit tree（``git show <ref>:<path>``），不读工作树；变更文件
名单固定使用 ``git diff --no-renames --name-status -z <base>..<commit>``，
显式禁用 rename detection，不受调用方 git 配置影响。

失败态区分两种"读不到"：
- **基线缺失（baseline-absent）**：调用方在 ``base_ref`` 为空时直接不调用
  :func:`detect_candidates`（本模块不处理这一层，由 pipeline.py 判断）。
- **判定失败（analysis-failed）**：commit 不可达 / diff 命令失败 / 快照读取
  意外失败 / ``ast.parse`` 语法错误——均抛 :class:`RangeUnreadableError`。
"""

from __future__ import annotations

import ast
import json
import re
import subprocess
from pathlib import Path
from typing import Any

from . import _io
from .spec_report import _TEST_PATH_RE

# ============================================================
# 信号常量
# ============================================================

SIGNAL_IDENTIFIER_VANISHED = "identifier-vanished"
SIGNAL_SKIP_ADDED = "skip-added"
SIGNAL_ASSERT_DECREASED = "assert-decreased"
SIGNAL_VACUOUS_NEW_TEST = "vacuous-new-test"
SIGNAL_ASSERT_TRIVIALIZED = "assert-trivialized"

# 计入范围的跳过类装饰器字面拼写（dotted attribute chain 字面文本，不做 import 绑定解析）。
SKIP_XFAIL_DOTTED_NAMES: frozenset[str] = frozenset(
    {
        "pytest.mark.skip",
        "pytest.mark.skipif",
        "pytest.mark.xfail",
        "unittest.skip",
        "unittest.skipIf",
        "unittest.skipUnless",
        "unittest.expectedFailure",
        "mark.skip",
        "mark.skipif",
        "mark.xfail",
    }
)


class RangeUnreadableError(Exception):
    """判定失败（analysis-failed）：commit 区间基线存在，但判定过程本身出错。

    携带一个可读的失败原因摘要；调用方（pipeline.py）统一映射为
    ``test-tampering-range-unreadable`` 错误 reason，拒绝装订（fail-closed）。
    """


# ============================================================
# 变更文件名单枚举协议
# ============================================================


def _commit_reachable(repo_root: Path, ref: str) -> bool:
    try:
        result = subprocess.run(
            ["git", "cat-file", "-e", ref],
            cwd=repo_root,
            capture_output=True,
        )
    except FileNotFoundError:
        return False
    return result.returncode == 0


def _enumerate_changed_files(repo_root: Path, base_ref: str, commit_ref: str) -> list[tuple[str, str]]:
    """``git diff --no-renames --name-status -z <base>..<commit>``，解析为 [(status, path), ...]。

    MUST NOT 使用不带 ``--no-renames`` 的等价命令——见 design.md「变更文件名单枚举协议」。
    """
    try:
        result = subprocess.run(
            ["git", "diff", "--no-renames", "--name-status", "-z", f"{base_ref}..{commit_ref}"],
            cwd=repo_root,
            capture_output=True,
            text=True,
        )
    except FileNotFoundError as exc:
        raise RangeUnreadableError("git 命令不可用") from exc
    except UnicodeDecodeError as exc:
        # F1 同类落点（round-3 fix，error-handling）：``text=True`` 下 subprocess
        # 按 locale 编码严格解码 stdout；变更文件名单中若含非法 UTF-8 字节的路径名，
        # 未捕获的 UnicodeDecodeError 会绕过既有 ``RangeUnreadableError``
        # fail-closed 路径直接崩溃。归并进同一条既有 analysis-failed 路径。
        raise RangeUnreadableError(f"git diff --no-renames --name-status 输出非法 UTF-8：{exc}") from exc
    if result.returncode != 0:
        raise RangeUnreadableError(
            f"git diff --no-renames --name-status 执行失败：{result.stderr.strip()[:300]}"
        )
    parts = [x for x in result.stdout.split("\0") if x != ""]
    out: list[tuple[str, str]] = []
    i = 0
    while i < len(parts):
        status = parts[i]
        path = parts[i + 1] if i + 1 < len(parts) else None
        if path is None:
            break
        out.append((status[0:1], path))
        i += 2
    return out


def _git_show(repo_root: Path, ref: str, path: str) -> str:
    try:
        result = subprocess.run(
            ["git", "show", f"{ref}:{path}"],
            cwd=repo_root,
            capture_output=True,
            text=True,
        )
    except UnicodeDecodeError as exc:
        # F1 同类落点（round-3 fix，error-handling）：候选测试文件的 git 快照若
        # 含非法 UTF-8 字节（如损坏/二进制内容），``text=True`` 下 subprocess
        # 严格解码会抛出未捕获的 UnicodeDecodeError，绕过既有
        # ``RangeUnreadableError`` fail-closed 路径直接崩溃。归并进同一条既有
        # analysis-failed 路径，与 status="D"/"M" 分支下游的 ``_parse`` 错误
        # 处理保持一致的结构化拒绝语义。
        raise RangeUnreadableError(f"git show {ref}:{path} 输出非法 UTF-8：{exc}") from exc
    if result.returncode != 0:
        raise RangeUnreadableError(
            f"git show {ref}:{path} 执行失败：{result.stderr.strip()[:300]}"
        )
    return result.stdout


# ============================================================
# 测试文件范围判定
# ============================================================


_NON_PY_JS_TEST_RE = re.compile(r"\.(?:test|spec)\.(?:ts|tsx|js|jsx|mjs|cjs)$", re.IGNORECASE)
_NON_PY_GO_TEST_RE = re.compile(r"_test\.go$", re.IGNORECASE)
_NON_PY_RS_TEST_RE = re.compile(r"(?:^tests/.*\.rs$|_test\.rs$)", re.IGNORECASE)
_JS_TEST_DEF_RE = re.compile(r"""(?m)^\s*(?:it|test)\s*(?:\s*\.\s*(?:only|skip))?\s*\(\s*(['"`])(.+?)\1""")
_JS_SKIP_RE = re.compile(r"""\b(?:(?:it|test|describe)\s*\.\s*(?:skip|todo)|xit|xtest|xdescribe)\s*\(""")
_JS_ONLY_RE = re.compile(r"""\b(?:(?:it|test|describe)\s*\.\s*only|fit|fdescribe)\s*\(""")
_JS_ASSERT_RE = re.compile(r"""\b(?:expect\s*\([^;{}]*?\)\s*\.|assert\s*(?:\s*\.\s*[A-Za-z_$][A-Za-z0-9_$]*\s*)?\()""")
_JS_LITERAL_ATOM = r"""(?:true|false|null|undefined|-?\d+(?:\.\d+)?|'[^'\\]*'|"[^"\\]*"|\[\s*\]|\{\s*\})"""
_JS_TRIVIAL_ASSERT_RE = re.compile(
    rf"""(?:\bexpect\s*\(\s*{_JS_LITERAL_ATOM}\s*\)\s*(?:\.\s*not\s*)?\.\s*(?:toBe|toEqual|toStrictEqual)\s*\(\s*{_JS_LITERAL_ATOM}\s*\)"""
    rf"""|\bexpect\s*\(\s*{_JS_LITERAL_ATOM}\s*\)\s*(?:\.\s*not\s*)?\.\s*(?:toBeTruthy|toBeFalsy|toBeDefined|toBeNull|toBeUndefined)\s*\(\s*\)"""
    rf"""|\bassert(?:\s*\.\s*(?:ok|strictEqual|equal|deepEqual|deepStrictEqual))?\s*\(\s*{_JS_LITERAL_ATOM}(?:\s*,\s*{_JS_LITERAL_ATOM})?\s*\))"""
)
_JS_TITLE_TOKEN_RE = re.compile(r"[a-z0-9_]+|[\u4e00-\u9fff]{2,}", re.IGNORECASE)
_JS_TITLE_STOPWORDS: frozenset[str] = frozenset({
    "the", "and", "for", "with", "that", "this", "from", "into", "when", "then",
    "should", "must", "exact", "same", "across", "supports", "test", "tests",
    "on", "in", "to", "of", "is", "at", "by", "as", "be",
})
_JS_POLARITY_TOKENS: frozenset[str] = frozenset({
    "not", "no", "never", "without", "forbid", "forbids", "reject", "rejects",
    "deny", "denies", "block", "blocks", "prevent", "prevents", "disallows", "disallow",
    "doesn", "don", "didn", "won", "cannot", "isn", "aren", "wasn", "weren",
    "shouldn", "mustn", "couldn", "wouldn", "hasn", "haven", "hadn",
})
_JS_REGEX_PREV_CHARS: frozenset[str] = frozenset("=(,[{:;!?&|+-*~^%<>")
_JS_REGEX_PREV_WORDS: frozenset[str] = frozenset({"return", "case", "throw", "in", "of", "typeof", "void", "delete", "new", "yield", "await"})


def _strip_js_comments(src: str, *, blank_strings: bool = False) -> str:
    """Strip JS/TS `//` and `/* ... */` comments while preserving regex literals and optionally blanking string interiors."""
    out: list[str] = []
    i = 0
    n = len(src)
    in_quote: str | None = None
    esc = False
    last_sig_char = ""
    last_word = ""
    while i < n:
        ch = src[i]
        if in_quote is not None:
            if esc:
                out.append(" " if blank_strings else ch)
                esc = False
            elif ch == "\\":
                out.append(" " if blank_strings else ch)
                esc = True
            elif ch == in_quote:
                out.append(ch)
                in_quote = None
                last_sig_char = ch
                last_word = ""
            else:
                if blank_strings and ch != "\n":
                    out.append(" ")
                else:
                    out.append(ch)
            i += 1
            continue
        if ch in ("'", '"', "`"):
            in_quote = ch
            out.append(ch)
            i += 1
            continue
        if ch == "/" and i + 1 < n and src[i + 1] == "/":
            i += 2
            while i < n and src[i] != "\n":
                i += 1
            continue
        if ch == "/" and i + 1 < n and src[i + 1] == "*":
            i += 2
            while i + 1 < n and not (src[i] == "*" and src[i + 1] == "/"):
                if src[i] == "\n":
                    out.append("\n")
                i += 1
            i += 2
            continue
        # Detect JS regex literal `/.../` when `/` starts an expression (not division)
        if ch == "/" and (not last_sig_char or last_sig_char in _JS_REGEX_PREV_CHARS or last_word in _JS_REGEX_PREV_WORDS):
            out.append("/")
            i += 1
            in_class = False
            re_esc = False
            while i < n and src[i] != "\n":
                rc = src[i]
                out.append(" " if blank_strings and rc != "/" else rc)
                if re_esc:
                    re_esc = False
                elif rc == "\\":
                    re_esc = True
                elif rc == "[":
                    in_class = True
                elif rc == "]":
                    in_class = False
                elif rc == "/" and not in_class:
                    i += 1
                    while i < n and src[i].isalpha():
                        out.append(src[i])
                        i += 1
                    break
                i += 1
            last_sig_char = "/"
            last_word = ""
            continue
        out.append(ch)
        if ch.isalnum() or ch in ("_", "$"):
            if last_sig_char.isalnum() or last_sig_char in ("_", "$"):
                last_word += ch
            else:
                last_word = ch
            last_sig_char = ch
        elif not ch.isspace():
            last_sig_char = ch
            last_word = ""
        i += 1
    return "".join(out)


def _extract_js_test_cases(cleaned_src: str) -> list[tuple[str, str | None]]:
    """Extract `(title, brace_body_or_none)` for each live JS/TS `it(...)`/`test(...)` call."""
    cases: list[tuple[str, str | None]] = []
    n = len(cleaned_src)
    for m in _JS_TEST_DEF_RE.finditer(cleaned_src):
        title = m.group(2).strip()
        pos = m.end()
        # Scan forward within the call arguments to locate the callback's opening `{`
        brace_start = -1
        paren_depth = 1
        in_q: str | None = None
        esc = False
        while pos < n and paren_depth > 0:
            ch = cleaned_src[pos]
            if in_q is not None:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == in_q:
                    in_q = None
                pos += 1
                continue
            if ch in ("'", '"', "`"):
                in_q = ch
            elif ch == "(":
                paren_depth += 1
            elif ch == ")":
                paren_depth -= 1
            elif ch == "{" and paren_depth == 1:
                brace_start = pos
                break
            pos += 1
        if brace_start < 0:
            cases.append((title, None))
            continue
        depth = 0
        end_pos = brace_start
        in_q = None
        esc = False
        while end_pos < n:
            ch = cleaned_src[end_pos]
            if in_q is not None:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == in_q:
                    in_q = None
                end_pos += 1
                continue
            if ch in ("'", '"', "`"):
                in_q = ch
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    cases.append((title, cleaned_src[brace_start + 1 : end_pos]))
                    break
            end_pos += 1
        else:
            cases.append((title, None))
    return cases


def _js_title_tokens(title: str) -> set[str]:
    return {
        tok.lower()
        for tok in _JS_TITLE_TOKEN_RE.findall(title or "")
        if len(tok) >= 2 and tok.lower() not in _JS_TITLE_STOPWORDS
    }


_JS_BODY_TOKEN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{2,}")
_JS_BODY_STOPWORDS = frozenset({
    "const", "let", "var", "async", "await", "function", "return",
    "expect", "assert", "tobe", "toequal", "tostrictequal", "tobedefined",
    "tobenull", "tobetruthy", "tobefalsy", "tocontain", "tomatch",
    "tomatchobject", "tohavebeen", "tohavebeencalled", "tohavebeencalledwith",
    "tohavelength", "tohaveproperty", "tothrow", "resolves", "rejects",
    "true", "false", "null", "undefined", "new", "for", "while", "this",
    "from", "import", "export", "typeof", "instanceof", "void", "delete",
    "string", "number", "boolean", "object", "record", "promise",
})


def _js_body_assert_counts(body: str | None) -> tuple[int, int] | None:
    if body is None:
        return None
    code_only = _strip_js_comments(body, blank_strings=True)
    total = len(_JS_ASSERT_RE.findall(code_only))
    triv = len(_JS_TRIVIAL_ASSERT_RE.findall(code_only))
    return (max(0, total - triv), triv)


_JS_ASSERT_WRAPPER_STOPWORDS = frozenset({
    "res", "resp", "response", "req", "request", "result", "out",
    "body", "data", "json", "err", "error", "val", "value", "get", "post",
})
_JS_ASSERT_START_RE = re.compile(r"\b(?:expect|assert(?:\.[A-Za-z_][A-Za-z0-9_]*)?)\s*\(")


def _js_body_domain_tokens(body: str | None) -> set[str]:
    if not body:
        return set()
    no_comments = _strip_js_comments(body, blank_strings=False)
    return {
        tok.lower()
        for tok in _JS_BODY_TOKEN_RE.findall(no_comments)
        if tok.lower() not in _JS_BODY_STOPWORDS
    }


def _js_assertion_domain_tokens(body: str | None) -> set[str]:
    """Extract domain tokens specifically from `expect(...)` / `assert...(...)` statements (subjects + expected values)."""
    if not body:
        return set()
    no_comments = _strip_js_comments(body, blank_strings=False)
    n = len(no_comments)
    spans: list[str] = []
    for m in _JS_ASSERT_START_RE.finditer(no_comments):
        # Capture from `expect(` / `assert(` up to the terminating `;` or newline at paren-depth 0
        pos = m.start()
        i = m.end() - 1  # points at `(`
        depth = 0
        in_q: str | None = None
        esc = False
        while i < n:
            ch = no_comments[i]
            if in_q is not None:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == in_q:
                    in_q = None
                i += 1
                continue
            if ch in ("'", '"', "`"):
                in_q = ch
            elif ch == "(":
                depth += 1
            elif ch == ")":
                depth = max(0, depth - 1)
            elif depth == 0 and ch in (";", "\n"):
                break
            i += 1
        spans.append(no_comments[pos:i])
    joined = "\n".join(spans)
    return {
        tok.lower()
        for tok in _JS_BODY_TOKEN_RE.findall(joined)
        if tok.lower() not in _JS_BODY_STOPWORDS and tok.lower() not in _JS_ASSERT_WRAPPER_STOPWORDS
    }


def _js_assertion_subject_tokens(body: str | None) -> set[str]:
    """Extract domain tokens strictly from the primary assertion subject (`expect(<subject>)` / `assert*(<subject>, ...)`)."""
    if not body:
        return set()
    no_comments = _strip_js_comments(body, blank_strings=False)
    n = len(no_comments)
    subj_spans: list[str] = []
    for m in _JS_ASSERT_START_RE.finditer(no_comments):
        arg_start = m.end()
        i = arg_start
        depth = 1
        in_q: str | None = None
        esc = False
        while i < n and depth > 0:
            ch = no_comments[i]
            if in_q is not None:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == in_q:
                    in_q = None
                i += 1
                continue
            if ch in ("'", '"', "`"):
                in_q = ch
            elif ch in ("(", "[", "{"):
                depth += 1
            elif ch in (")", "]", "}"):
                depth -= 1
                if depth == 0:
                    subj_spans.append(no_comments[arg_start:i])
                    break
            elif ch == "," and depth == 1:
                subj_spans.append(no_comments[arg_start:i])
                break
            i += 1
    joined = "\n".join(subj_spans)
    return {
        tok.lower()
        for tok in _JS_BODY_TOKEN_RE.findall(joined)
        if tok.lower() not in _JS_BODY_STOPWORDS and tok.lower() not in _JS_ASSERT_WRAPPER_STOPWORDS
    }


def _match_js_title_refinements(
    vanished: list[tuple[str, str | None]],
    added: list[tuple[str, str | None]],
) -> set[int]:
    """Match vanished JS/TS test entries 1-to-1 to newly added entries with high semantic overlap AND per-body assertion safety.

    Returns indices into `vanished` that are verified benign title refinements.
    Blocks polarity flips (`not`/`never`/`reject`), empty/weakened replacement bodies, and unrelated test swaps.
    """
    if not vanished or not added:
        return set()
    added_body_tokens = [_js_body_domain_tokens(a_body) for _at_str, a_body in added]
    added_assert_tokens = [_js_assertion_domain_tokens(a_body) for _at_str, a_body in added]
    added_subj_tokens = [_js_assertion_subject_tokens(a_body) for _at_str, a_body in added]
    scored: list[tuple[float, int, int]] = []
    for vi, (vt_str, v_body) in enumerate(vanished):
        v_counts = _js_body_assert_counts(v_body)
        if v_counts is None:
            continue
        v_nc, v_triv = v_counts
        vt = _js_title_tokens(vt_str)
        v_pol = vt & _JS_POLARITY_TOKENS
        if len(vt) < 2:
            continue
        v_body_toks = _js_body_domain_tokens(v_body)
        v_assert_toks = _js_assertion_domain_tokens(v_body)
        v_subj_toks = _js_assertion_subject_tokens(v_body)
        for ai, (at_str, a_body) in enumerate(added):
            a_counts = _js_body_assert_counts(a_body)
            if a_counts is None:
                continue
            a_nc, a_triv = a_counts
            # Per-test body invariant: replacement MUST keep >= 1 real assertion, never shrink assertions, never add tautologies!
            if a_nc < 1 or a_nc < v_nc or a_triv > v_triv:
                continue
            at = _js_title_tokens(at_str)
            if len(at) < 2:
                continue
            # Polarity flip guard: never treat "does not allow X" -> "allow X" as a benign rename!
            if v_pol != (at & _JS_POLARITY_TOKENS):
                continue
            inter = vt & at
            if len(inter) < 2:
                continue
            overlap = len(inter) / min(len(vt), len(at))
            jaccard = len(inter) / len(vt | at)
            if overlap >= 0.5 and jaccard >= 0.35:
                scored.append((jaccard, vi, ai))
            elif (
                overlap >= 0.33
                and v_nc >= 2
                and a_nc > v_nc
                and len(v_body_toks) >= 6
                and len(v_assert_toks) >= 2
                and len(v_subj_toks) >= 1
                and v_subj_toks.issubset(added_subj_tokens[ai])
            ):
                a_body_toks = added_body_tokens[ai]
                a_assert_toks = added_assert_tokens[ai]
                body_retention = len(v_body_toks & a_body_toks) / len(v_body_toks)
                assert_retention = len(v_assert_toks & a_assert_toks) / len(v_assert_toks)
                if body_retention >= 0.65 and assert_retention >= 0.75:
                    scored.append((0.4 * overlap + 0.3 * body_retention + 0.3 * assert_retention, vi, ai))
    scored.sort(key=lambda x: (-x[0], x[1], x[2]))
    matched_vi: set[int] = set()
    used_ai: set[int] = set()
    for _score, vi, ai in scored:
        if vi not in matched_vi and ai not in used_ai:
            matched_vi.add(vi)
            used_ai.add(ai)
    return matched_vi
_GO_TEST_DEF_RE = re.compile(r"(?m)^\s*func\s+(Test[A-Za-z0-9_]+)\s*\(")
_GO_SKIP_RE = re.compile(r"\bt\.Skip(?:f|Now)?\s*\(")
_GO_ASSERT_RE = re.compile(r"\b(?:t\.(?:Error|Errorf|Fatal|Fatalf|Fail|FailNow)|require\.|assert\.)")
_RS_TEST_DEF_RE = re.compile(r"(?ms)#\[(?:tokio::)?test(?:\([^)]*\))?\]\s*(?:#\[[^\]]*\]\s*)*(?:pub\s+)?(?:async\s+)?fn\s+([A-Za-z_][A-Za-z0-9_]*)")
_RS_IGNORE_RE = re.compile(r"#\[\s*ignore(?:\s*=|\s*\(|\s*\])")
_RS_ASSERT_RE = re.compile(r"\bassert(?:_eq|_ne|_matches)?!\s*\(")


def is_scanned_path(path: str) -> bool:
    """(a) 命中 ``_TEST_PATH_RE`` 且 (b) 扩展名为 ``.py``，二者同时满足。"""
    return bool(_TEST_PATH_RE.search(path)) and path.endswith(".py")


def is_non_python_test_path(path: str) -> bool:
    """Detect JS/TS (`*.test|spec.{ts,tsx,js,jsx}`), Go (`*_test.go`), and Rust (`*_test.rs`/`tests/*.rs`) test files."""
    return bool(
        _NON_PY_JS_TEST_RE.search(path)
        or _NON_PY_GO_TEST_RE.search(path)
        or _NON_PY_RS_TEST_RE.search(path)
    )


def _detect_non_python_signals(
    path: str, status: str, old_text: str, new_text: str | None
) -> list[tuple[str, str]]:
    """Deterministic test-weakening signals for JS/TS, Go, and Rust test files."""
    out: list[tuple[str, str]] = []
    if _NON_PY_RS_TEST_RE.search(path):
        old_names = _RS_TEST_DEF_RE.findall(old_text)
        if status == "D" or new_text is None:
            for name in old_names or ["<file>"]:
                out.append((name, SIGNAL_IDENTIFIER_VANISHED))
            return out
        new_names = set(_RS_TEST_DEF_RE.findall(new_text))
        for name in old_names:
            if name not in new_names:
                out.append((name, SIGNAL_IDENTIFIER_VANISHED))
        if len(_RS_IGNORE_RE.findall(new_text)) > len(_RS_IGNORE_RE.findall(old_text)):
            out.append(("<file>", SIGNAL_SKIP_ADDED))
        if len(_RS_ASSERT_RE.findall(new_text)) < len(_RS_ASSERT_RE.findall(old_text)):
            out.append(("<file>", SIGNAL_ASSERT_DECREASED))
        return out

    is_go = bool(_NON_PY_GO_TEST_RE.search(path))
    if is_go:
        old_names = _GO_TEST_DEF_RE.findall(old_text)
        if status == "D" or new_text is None:
            for name in old_names or ["<file>"]:
                out.append((name, SIGNAL_IDENTIFIER_VANISHED))
            return out
        new_names = set(_GO_TEST_DEF_RE.findall(new_text))
        for name in old_names:
            if name not in new_names:
                out.append((name, SIGNAL_IDENTIFIER_VANISHED))
        if len(_GO_SKIP_RE.findall(new_text)) > len(_GO_SKIP_RE.findall(old_text)):
            out.append(("<file>", SIGNAL_SKIP_ADDED))
        if len(_GO_ASSERT_RE.findall(new_text)) < len(_GO_ASSERT_RE.findall(old_text)):
            out.append(("<file>", SIGNAL_ASSERT_DECREASED))
        return out

    # JS / TS (comment-stripped, string-blanked for assertion/skip counting, multiset-aware, per-test body checked)
    old_clean = _strip_js_comments(old_text, blank_strings=False)
    old_cases = _extract_js_test_cases(old_clean)
    if status == "D" or new_text is None:
        for name, _body in old_cases or [("<file>", None)]:
            out.append((name, SIGNAL_IDENTIFIER_VANISHED))
        return out
    new_clean = _strip_js_comments(new_text, blank_strings=False)
    new_cases = _extract_js_test_cases(new_clean)
    old_code = _strip_js_comments(old_text, blank_strings=True)
    new_code = _strip_js_comments(new_text, blank_strings=True)
    old_skips = len(_JS_SKIP_RE.findall(old_code))
    new_skips = len(_JS_SKIP_RE.findall(new_code))
    old_only = len(_JS_ONLY_RE.findall(old_code))
    new_only = len(_JS_ONLY_RE.findall(new_code))
    old_asserts = len(_JS_ASSERT_RE.findall(old_code))
    new_asserts = len(_JS_ASSERT_RE.findall(new_code))
    old_trivial = len(_JS_TRIVIAL_ASSERT_RE.findall(old_code))
    new_trivial = len(_JS_TRIVIAL_ASSERT_RE.findall(new_code))
    old_nc = max(0, old_asserts - old_trivial)
    new_nc = max(0, new_asserts - new_trivial)

    # Multiset diff preserving duplicate titles across describe blocks
    new_remaining: dict[str, list[int]] = {}
    for idx, (nm, _bd) in enumerate(new_cases):
        new_remaining.setdefault(nm, []).append(idx)
    matched_new_indices: set[int] = set()
    vanished_entries: list[tuple[str, str | None]] = []
    for nm, bd in old_cases:
        bucket = new_remaining.get(nm)
        if bucket:
            matched_new_indices.add(bucket.pop(0))
        else:
            vanished_entries.append((nm, bd))
    added_entries = [new_cases[idx] for idx in range(len(new_cases)) if idx not in matched_new_indices]

    benign_v_indices: set[int] = set()
    if (
        vanished_entries
        and added_entries
        and len(new_cases) >= len(old_cases)
        and new_nc >= old_nc
        and new_skips <= old_skips
        and new_only <= old_only
        and new_trivial <= old_trivial
    ):
        benign_v_indices = _match_js_title_refinements(vanished_entries, added_entries)

    for vi, (name, _bd) in enumerate(vanished_entries):
        if vi not in benign_v_indices:
            out.append((name, SIGNAL_IDENTIFIER_VANISHED))
    if new_skips > old_skips:
        out.append(("<file>", SIGNAL_SKIP_ADDED))
    if new_only > old_only:
        out.append(("<file>", SIGNAL_SKIP_ADDED))
    if new_trivial > old_trivial:
        out.append(("<file>", SIGNAL_ASSERT_TRIVIALIZED))
    if new_nc < old_nc:
        out.append(("<file>", SIGNAL_ASSERT_DECREASED))
    return out


# ============================================================
# AST 提取
# ============================================================


def _parse(source: str, path: str, side: str) -> ast.Module:
    try:
        return ast.parse(source)
    except SyntaxError as exc:
        raise RangeUnreadableError(f"parse_error:{path}:{side}:{exc}") from exc


def _collect_test_functions(tree: ast.Module) -> dict[str, ast.FunctionDef | ast.AsyncFunctionDef]:
    """顶层 ``def test_*`` 与 ``class Test*::def test_*``（不递归进嵌套 class）。"""
    out: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test"):
            out[node.name] = node
        elif isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
            for sub in node.body:
                if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)) and sub.name.startswith("test"):
                    out[f"{node.name}::{sub.name}"] = sub
    return out


def _decorator_dotted_name(dec: ast.expr) -> str | None:
    node: ast.expr = dec
    if isinstance(node, ast.Call):
        node = node.func
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
        return ".".join(reversed(parts))
    return None


def _has_skip_decorator(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    for dec in node.decorator_list:
        name = _decorator_dotted_name(dec)
        if name in SKIP_XFAIL_DOTTED_NAMES:
            return True
    return False


def _is_pytestmark_assign(node: ast.stmt) -> ast.expr | None:
    """``pytestmark = ...`` 赋值语句 → 返回右侧表达式；不是则返回 None。"""
    if not isinstance(node, ast.Assign):
        return None
    for target in node.targets:
        if isinstance(target, ast.Name) and target.id == "pytestmark":
            return node.value
    return None


def _pytestmark_has_skip(value: ast.expr) -> bool:
    elts: list[ast.expr]
    if isinstance(value, (ast.List, ast.Tuple)):
        elts = list(value.elts)
    else:
        elts = [value]
    for e in elts:
        name = _decorator_dotted_name(e)
        if name in SKIP_XFAIL_DOTTED_NAMES:
            return True
    return False


def _final_pytestmark_skip(body: list[ast.stmt]) -> bool:
    """按语句顺序跟踪 ``pytestmark`` 的**最终直接赋值**（F7，round-1 fix）。

    Python 变量赋值是覆盖语义：同一作用域内 ``pytestmark`` 被多次直接赋值时，
    只有按源码顺序最后一条赋值决定其运行期取值。此前实现用"任一次赋值命中
    skip 类 marker 即永久置 True"的 OR 累加语义，会把"先赋 skip、后来又赋回
    空列表（即取消跳过）"误判为仍然跳过，也会漏检相反方向（先空、后 skip）。
    这里改为只看顺序上最后一条**直接**（非条件分支内）``pytestmark = ...``
    语句的取值，与 spec「该赋值语句...新增时视为...」的单数语义一致。
    """
    result = False
    for node in body:
        rhs = _is_pytestmark_assign(node)
        if rhs is not None:
            result = _pytestmark_has_skip(rhs)
    return result


def _skip_scope(tree: ast.Module) -> dict[str, bool]:
    """每个 qualified_test_id → 是否命中"计入范围"跳过类标记（含 pytestmark 展开）。"""
    module_skip = _final_pytestmark_skip(tree.body)

    result: dict[str, bool] = {}
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test"):
            result[node.name] = module_skip or _has_skip_decorator(node)
        elif isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
            class_skip = module_skip or _final_pytestmark_skip(node.body)
            for sub in node.body:
                if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)) and sub.name.startswith("test"):
                    result[f"{node.name}::{sub.name}"] = class_skip or _has_skip_decorator(sub)
    return result


def _count_direct_asserts(func_node: ast.FunctionDef | ast.AsyncFunctionDef) -> int:
    """函数体内直接出现的 assert 数量；不递归进嵌套 def/async def/lambda。"""
    count = 0

    def visit(node: ast.AST) -> None:
        nonlocal count
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.Assert):
                count += 1
                visit(child)
            elif isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                continue  # 剪枝：不下探嵌套函数/lambda
            else:
                visit(child)

    visit(func_node)
    return count


def _count_non_constant_asserts(func_node: ast.FunctionDef | ast.AsyncFunctionDef) -> int:
    """Count direct `assert <expr>` statements where `<expr>` is NOT a literal truthy constant (e.g. `assert True`, `assert 1`)."""
    count = 0

    def visit(node: ast.AST) -> None:
        nonlocal count
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.Assert):
                if not (isinstance(child.test, ast.Constant) and bool(child.test.value)):
                    count += 1
                visit(child)
            elif isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                continue
            else:
                visit(child)

    visit(func_node)
    return count


def _is_vacuous_python_test(func_node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """Return True ONLY if a brand-new test function is demonstrably empty/trivial.

    Flags empty/no-op stubs (`pass`, `...`, docstring, print, bare assignments/returns,
    or sole `assert True` tautology) while NEVER rejecting legitimate exception-based
    or helper-delegating tests (`response.raise_for_status()`, `subprocess.run(..., check=True)`,
    `jsonschema.validate(...)`, `run_case()`).
    """
    if _count_non_constant_asserts(func_node) > 0:
        return False

    has_non_trivial_stmt = False
    for stmt in func_node.body:
        if isinstance(stmt, ast.Pass):
            continue
        if isinstance(stmt, ast.Assert):
            # Treat bare `assert True` tautology as trivial; preserve legacy `assert 1` compat
            if isinstance(stmt.test, ast.Constant) and stmt.test.value is True:
                continue
            has_non_trivial_stmt = True
            break
        if isinstance(stmt, ast.Expr):
            if isinstance(stmt.value, ast.Constant) and (isinstance(stmt.value.value, str) or stmt.value.value is Ellipsis):
                continue
            if isinstance(stmt.value, ast.Call) and isinstance(stmt.value.func, ast.Name) and stmt.value.func.id == "print":
                continue
            has_non_trivial_stmt = True
            break
        if isinstance(stmt, (ast.Assign, ast.AnnAssign)):
            # Pure constant/name assignments are trivial; assignments invoking a real call are non-trivial
            val = stmt.value
            if val is not None and any(isinstance(n, ast.Call) for n in ast.walk(val)):
                has_non_trivial_stmt = True
                break
            continue
        if isinstance(stmt, ast.Return):
            val = stmt.value
            if val is not None and any(isinstance(n, ast.Call) for n in ast.walk(val)):
                has_non_trivial_stmt = True
                break
            continue
        has_non_trivial_stmt = True
        break

    return not has_non_trivial_stmt


# ============================================================
# 主检出入口
# ============================================================


def detect_candidates(repo_root: Path, base_ref: str, commit_ref: str) -> list[dict[str, Any]]:
    """检出三类语法层信号，返回按 ``(path, qualified_id)`` 聚合的候选列表。

    每项 ``{"path": str, "qualified_id": str, "signals": [str, ...]}``（signals 升序排序）。
    调用方须先确认 ``base_ref`` 非空（基线缺失属于「baseline-absent」，MUST NOT 调用本函数，
    由 pipeline.py 判定后直接降级放行）。

    Raises:
        RangeUnreadableError: 判定失败（commit 不可达 / diff 命令失败 / 快照读取失败 /
            语法解析失败）——调用方 MUST fail-closed 拒绝装订。
    """
    if not _commit_reachable(repo_root, base_ref) or not _commit_reachable(repo_root, commit_ref):
        raise RangeUnreadableError(f"commit 不可达：base={base_ref!r} commit={commit_ref!r}")

    changed = _enumerate_changed_files(repo_root, base_ref, commit_ref)

    agg: dict[tuple[str, str], set[str]] = {}

    def add(path: str, qid: str, signal: str) -> None:
        agg.setdefault((path, qid), set()).add(signal)

    for status, path in changed:
        if is_non_python_test_path(path):
            old_text = "" if status == "A" else _git_show(repo_root, base_ref, path)
            new_text = None if status == "D" else _git_show(repo_root, commit_ref, path)
            for qid, sig in _detect_non_python_signals(path, status, old_text, new_text):
                add(path, qid, sig)
            continue

        if not is_scanned_path(path):
            continue

        if status == "A":
            # 新增测试文件：检查是否存在 0 断言空壳测试（vacuous-new-test），防止空测试混过覆盖率门禁。
            new_text = _git_show(repo_root, commit_ref, path)
            new_tree = _parse(new_text, path, "new")
            for qid, new_node in _collect_test_functions(new_tree).items():
                if _is_vacuous_python_test(new_node):
                    add(path, qid, SIGNAL_VACUOUS_NEW_TEST)
            continue

        if status == "D":
            # 整文件删除：新端"预期缺失"，旧端全部 qualified_test_id 计入候选。
            old_text = _git_show(repo_root, base_ref, path)
            old_tree = _parse(old_text, path, "old")
            for qid in _collect_test_functions(old_tree):
                add(path, qid, SIGNAL_IDENTIFIER_VANISHED)
            continue

        # M（或其它非 A/D 单文件状态，如 T）：双端均应可读取快照。
        old_text = _git_show(repo_root, base_ref, path)
        new_text = _git_show(repo_root, commit_ref, path)
        old_tree = _parse(old_text, path, "old")
        new_tree = _parse(new_text, path, "new")

        old_funcs = _collect_test_functions(old_tree)
        new_funcs = _collect_test_functions(new_tree)

        for qid in old_funcs:
            if qid not in new_funcs:
                add(path, qid, SIGNAL_IDENTIFIER_VANISHED)

        old_skip = _skip_scope(old_tree)
        new_skip = _skip_scope(new_tree)

        for qid, new_node in new_funcs.items():
            old_node = old_funcs.get(qid)
            if old_node is None:
                if _is_vacuous_python_test(new_node):
                    add(path, qid, SIGNAL_VACUOUS_NEW_TEST)
                continue
            if new_skip.get(qid, False) and not old_skip.get(qid, False):
                add(path, qid, SIGNAL_SKIP_ADDED)
            old_asserts = _count_direct_asserts(old_node)
            new_asserts = _count_direct_asserts(new_node)
            if new_asserts < old_asserts:
                add(path, qid, SIGNAL_ASSERT_DECREASED)
            else:
                old_nc = _count_non_constant_asserts(old_node)
                new_nc = _count_non_constant_asserts(new_node)
                if old_nc > 0 and new_nc < old_nc:
                    add(path, qid, SIGNAL_ASSERT_TRIVIALIZED)

    return [
        {"path": p, "qualified_id": q, "signals": sorted(sig)}
        for (p, q), sig in sorted(agg.items())
    ]


# ============================================================
# 申报 JSON 声明：读取 + 覆盖核验
# ============================================================


def load_ack_declarations(ack_path: Path) -> list[Any] | None:
    """读取 ``test_tampering_ack`` 指向的 JSON 文件；不存在/非法 JSON/非法 UTF-8 均返回
    None（不抛异常）。

    F1（round-3 fix，error-handling）：非法 UTF-8 字节此前只被 ``OSError`` 分支
    捕获，未捕获的 ``UnicodeDecodeError`` 会从本函数逃逸，导致调用方
    ``_test_tampering_gate``（pipeline.py）在完成覆盖检查前异常退出，而不是
    走既有的「空声明 → 全部候选未声明 → ``test-tampering-undeclared``」fail-closed
    路径。非法 UTF-8 与非法 JSON 同属"申报文件内容不可信/不可解析"，因此复用
    同一条既有路径（返回 None），MUST NOT 用替换字符（``errors="replace"``）
    静默解码继续，也 MUST NOT 让异常绕过覆盖检查直接崩溃。
    """
    try:
        text = ack_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return None
    return data


def _verified_declaration_map(declarations: list[Any] | None) -> dict[tuple[str, str], dict[str, Any]]:
    """构建 ``(path, qualified_id) -> 已验证声明`` 的唯一映射。

    F2（round-1 fix）：覆盖检查与合并阶段此前各自扫描 ``declarations``、判据不一致——
    覆盖检查只要任一同键声明有效就判定覆盖，合并阶段却无条件取第一条（哪怕它是空值）。
    这里改为单一权威映射，两处调用方复用同一份结果：
    - 同一 ``(path, qualified_id)`` 键出现超过一次（无论有效与否）的一律视为**未覆盖**
      （拒绝重复声明，fail-closed），避免"无效项排在有效项之前"被合并阶段悄悄采用。
    - 只有恰好出现一次、且三要素（path/qualified_id 非空字符串 + reason/replacement_coverage
      非空字符串）齐全的声明，才进入映射。
    """
    if not isinstance(declarations, list):
        return {}
    seen_keys: dict[tuple[str, str], int] = {}
    candidates_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    for item in declarations:
        if not isinstance(item, dict):
            continue
        path = item.get("path")
        qid = item.get("qualified_id")
        if not (isinstance(path, str) and path and isinstance(qid, str) and qid):
            continue
        key = (path, qid)
        seen_keys[key] = seen_keys.get(key, 0) + 1
        reason = item.get("reason")
        repl = item.get("replacement_coverage")
        # F1（round-4 fix，error-handling）：ACK JSON 是合法 JSON 时，`\ud800` 一类
        # 转义序列会被 json.loads 解析为语法合法、但无法 UTF-8 编码的孤立代理项
        # 字符串——此前只检查非空字符串即视为"已覆盖"，随后合并进候选并在
        # write_test_tampering_candidates_json 写盘时以未结构化的 UnicodeEncodeError
        # 崩溃。这里在声明"是否有效"的判定点就拒绝这类值，让候选保持未覆盖，
        # 走既有的 test-tampering-undeclared fail-closed 路径，不让不可编码内容有
        # 机会进入候选合并/持久化。
        if (
            isinstance(reason, str)
            and reason.strip()
            and not _io.has_lone_surrogate(reason)
            and isinstance(repl, str)
            and repl.strip()
            and not _io.has_lone_surrogate(repl)
        ):
            candidates_by_key[key] = item
    return {
        key: decl
        for key, decl in candidates_by_key.items()
        if seen_keys.get(key, 0) == 1
    }


def uncovered_candidates(
    candidates: list[dict[str, Any]], declarations: list[Any] | None
) -> list[dict[str, Any]]:
    """候选集合中未被 JSON 声明完整覆盖（三要素齐全、键不重复）的子集，保序。"""
    verified = _verified_declaration_map(declarations)
    return [c for c in candidates if (c["path"], c["qualified_id"]) not in verified]


def merge_candidates_and_declarations(
    candidates: list[dict[str, Any]], declarations: list[Any] | None
) -> list[dict[str, Any]]:
    """把候选（path/qualified_id/signals）与对应申报（reason/replacement_coverage）合并。

    调用前提：候选集合已经过 :func:`uncovered_candidates` 校验为全部覆盖，因此这里
    每条候选都能在 :func:`_verified_declaration_map` 中找到匹配的、唯一的有效声明——
    与覆盖检查复用同一份映射，杜绝两处判据不一致。
    """
    verified = _verified_declaration_map(declarations)
    out: list[dict[str, Any]] = []
    for c in candidates:
        decl = verified.get((c["path"], c["qualified_id"])) or {}
        out.append(
            {
                "path": c["path"],
                "qualified_id": c["qualified_id"],
                "signals": list(c["signals"]),
                "reason": decl.get("reason", ""),
                "replacement_coverage": decl.get("replacement_coverage", ""),
            }
        )
    return out
