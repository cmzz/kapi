"""输出与时间戳工具。

所有 kapi 子命令通过 emit/emit_error 输出结果，保证 stdout 始终是单行 JSON，
stderr 用于人类可读的信息/警告。
"""

from __future__ import annotations

import json
import sys
import time
from datetime import datetime, timezone


def emit(data: dict) -> None:
    """输出单行 JSON 到 stdout（紧凑格式，不转义中文）。"""
    sys.stdout.write(json.dumps(data, ensure_ascii=False, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def emit_error(error_code: str, message: str, exit_code: int = 1) -> None:
    """输出错误 JSON 到 stdout 并退出。"""
    sys.stdout.write(
        json.dumps(
            {"ok": False, "error": error_code, "message": message},
            ensure_ascii=False,
            separators=(",", ":"),
        )
        + "\n"
    )
    sys.stdout.flush()
    sys.exit(exit_code)


def info(msg: str) -> None:
    """信息消息到 stderr。"""
    sys.stderr.write(f"[kapi] {msg}\n")


def warn(msg: str) -> None:
    """警告消息到 stderr。"""
    sys.stderr.write(f"[kapi:warn] {msg}\n")


def now_iso() -> str:
    """当前时间的 ISO 8601 字符串，含本地时区偏移。"""
    return datetime.now().astimezone().isoformat(timespec="seconds")


def now_ms() -> int:
    """当前时间的毫秒时间戳。"""
    return int(time.time() * 1000)


def now_utc_iso() -> str:
    """当前时间的 UTC ISO 8601 字符串（用于事件流，跨时区一致）。"""
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def has_lone_surrogate(s: str) -> bool:
    """字符串是否含至少一个孤立代理项码位（U+D800–U+DFFF）。

    round-4 fix，error-handling（F1）：``json.loads`` 对合法 JSON 转义序列
    （如 ``"\\ud800"``）不做 UTF-8 可编码性校验，会产出一个语法合法、但无法
    用 ``str.encode("utf-8")``（strict）编码的 Python ``str``——这类值能通过
    只检查"是否非空字符串"的 schema 校验，随后在任何 ``json.dumps(...,
    ensure_ascii=False)`` 或 ``.encode("utf-8")`` 边界非结构化崩溃
    （``UnicodeEncodeError``）。调用方应在结构化校验阶段用本函数拒绝这类值，
    不要等到编码边界才发现。
    """
    return any(0xD800 <= ord(ch) <= 0xDFFF for ch in s)


def escape_lone_surrogates(s: str) -> str:
    """把字符串中任何孤立代理项码位替换为其可见字面转义文本（如
    U+D800 → 字面 ``\\ud800`` 六个 ASCII 字符），其余合法字符原样保留、逐字
    可逆还原。用作自由文本渲染路径的最后一道防线（belt-and-suspenders）——
    正常情况下不可编码内容应已在更早的结构化校验阶段被拒绝，本函数只在
    校验层意外遗漏时兜底，防止渲染边界再度非结构化崩溃。
    """
    return s.encode("utf-8", errors="backslashreplace").decode("utf-8")
