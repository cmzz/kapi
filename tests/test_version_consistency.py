"""守 `src/kapi/__init__.py::__version__` 与 `pyproject.toml` 的 version 一致。

背景（2026-08-06 发版时踩到）：两处版本号各写各的、无同步机制。发 1.7.0 时只 bump 了
`pyproject.toml`，`__version__` 仍是 1.6.0，导致 `uv tool install` 装的是 1.7.0、
而 `kapi --version` 自报 1.6.0。

危害不止于显示错误：`kapi --version` 是判断「已安装快照是否已更新」的唯一入口，
自报失真会让任何依赖它的核验（如信任根/快照漂移判定）得出错误结论。
"""

from __future__ import annotations

import pathlib
import re

import kapi


def _pyproject_version() -> str:
    root = pathlib.Path(__file__).resolve().parents[1]
    text = (root / "pyproject.toml").read_text(encoding="utf-8")
    m = re.search(r'^version\s*=\s*"([^"]+)"', text, flags=re.M)
    assert m is not None, "pyproject.toml 中未找到 version 字段"
    return m.group(1)


def test_package_version_matches_pyproject() -> None:
    assert kapi.__version__ == _pyproject_version(), (
        f"版本号漂移：kapi.__version__={kapi.__version__!r} "
        f"≠ pyproject.toml version={_pyproject_version()!r}；"
        "两处 MUST 同步 bump"
    )
