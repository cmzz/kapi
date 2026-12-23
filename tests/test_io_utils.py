"""``kapi._io`` 编码相关小工具的单测。

F1（round-4 fix，error-handling，change coder-test-tampering-gate）：
``has_lone_surrogate`` / ``escape_lone_surrogates`` 是本轮新增的共享工具，
供 ``test_tampering.py`` 的声明校验与 ``focus.py`` 的 schema 校验/渲染兜底
共用，避免结构化校验遗漏孤立代理项码位（合法 JSON 转义序列 ``\\ud800`` 一类
内容能通过 ``json.loads``，但无法用 ``str.encode("utf-8")`` 严格编码）。
"""

from __future__ import annotations

from kapi import _io


def test_has_lone_surrogate_true_for_lone_surrogate():
    assert _io.has_lone_surrogate("\ud800") is True
    assert _io.has_lone_surrogate("prefix\ud800suffix") is True
    # 代理项区间边界值
    assert _io.has_lone_surrogate("\udfff") is True


def test_has_lone_surrogate_false_for_normal_and_non_ascii_text():
    assert _io.has_lone_surrogate("") is False
    assert _io.has_lone_surrogate("plain ascii") is False
    assert _io.has_lone_surrogate("中文文本") is False
    # emoji（代理项对组成的合法 astral 字符，不是"孤立"代理项）
    assert _io.has_lone_surrogate("\U0001F600") is False


def test_escape_lone_surrogates_makes_string_utf8_encodable():
    s = "prefix\ud800suffix"
    escaped = _io.escape_lone_surrogates(s)
    # 转义后必须能被严格 UTF-8 编码（这正是本函数存在的意义）。
    escaped.encode("utf-8")
    assert "\\ud800" in escaped
    assert "prefix" in escaped and "suffix" in escaped
    assert _io.has_lone_surrogate(escaped) is False


def test_escape_lone_surrogates_preserves_valid_content_unchanged():
    s = "héllo 中文 \U0001F600 world"
    assert _io.escape_lone_surrogates(s) == s
