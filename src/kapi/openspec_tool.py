"""Built-in OpenSpec version check, compatibility gate, and safe updater for Kapi.

Design invariants:
1. Default checks are strictly local-only and read-only (< 3s, zero network).
2. Upstream version lookups require explicit ``check_upstream=True`` (or cached within
   24h TTL under ``$KAPI_HOME/cache/openspec-version.json``) and degrade gracefully offline.
3. Automatic updates (``auto_mode=True``) ONLY apply minor/patch releases within the
   same major version; major-version transitions (e.g. 1.x -> 2.x) require explicit
   ``allow_major=True`` authorization.
4. Updates serialize under ``$KAPI_HOME/locks/openspec-update.lock``, pin exact SemVer
   (never floating ``@latest``), run with ``shell=False``, and smoke-test ``--version``
   after installation.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Callable

from . import _io, _legacy

OPENSPEC_PACKAGE = "@fission-ai/openspec"
TESTED_COMPAT_MIN = (1, 0, 0)
TESTED_COMPAT_MAX_MAJOR = 2
VERSION_CACHE_TTL_SEC = 86400
_SEMVER_RE = re.compile(r"\b(\d+)\.(\d+)\.(\d+)\b")
_STRICT_SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+$")


def parse_semver(raw: str | None) -> tuple[int, int, int] | None:
    if not raw:
        return None
    m = _SEMVER_RE.search(str(raw))
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)))


def _detect_install_source(resolved_path: str | None, kapi_home: Path) -> str:
    if not resolved_path:
        return "missing"
    try:
        real = str(Path(resolved_path).resolve())
    except OSError:
        real = resolved_path
    if str((kapi_home / "tools" / "openspec").resolve()) in real:
        return "kapi_managed"
    if "/homebrew/" in real or "/Cellar/" in real or "/usr/local/lib/node_modules/" in real:
        return "homebrew_npm"
    if "node_modules" in real:
        return "npm_global"
    return "other"


def _read_cached_latest(cache_file: Path, now: float) -> dict[str, Any] | None:
    if not cache_file.is_file():
        return None
    try:
        data = json.loads(cache_file.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("latest") and (now - float(data.get("checked_at") or 0.0)) < VERSION_CACHE_TTL_SEC:
            return data
    except (OSError, ValueError, TypeError):
        return None
    return None


def _fetch_upstream_latest(
    *,
    cache_file: Path,
    which: Callable[[str], str | None],
    runner: Callable[..., subprocess.CompletedProcess[str]],
    timeout_sec: float = 4.0,
    force_refresh: bool = False,
) -> tuple[str | None, str | None, bool]:
    """Return ``(latest_version, error_note, from_cache)`` without blocking offline."""
    now = time.time()
    if not force_refresh:
        cached = _read_cached_latest(cache_file, now)
        if cached:
            return str(cached["latest"]), None, True
    npm_bin = which("npm")
    if not npm_bin:
        return None, "npm_not_found", False
    try:
        proc = runner(
            [npm_bin, "view", OPENSPEC_PACKAGE, "version"],
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, f"upstream_unreachable:{exc}", False
    if proc.returncode != 0:
        return None, f"npm_view_failed:rc={proc.returncode}", False
    parsed = parse_semver((proc.stdout or "").strip())
    if not parsed:
        return None, "invalid_upstream_semver", False
    ver_str = f"{parsed[0]}.{parsed[1]}.{parsed[2]}"
    try:
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        cache_file.write_text(
            json.dumps({"package": OPENSPEC_PACKAGE, "latest": ver_str, "checked_at": now}, ensure_ascii=True),
            encoding="utf-8",
        )
    except OSError:
        pass
    return ver_str, None, False


def check_openspec_status(
    *,
    which: Callable[[str], str | None] = shutil.which,
    check_upstream: bool = False,
    force_refresh: bool = False,
    kapi_home: Path | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    timeout_sec: float = 3.0,
) -> dict[str, Any]:
    """Inspect local OpenSpec binary, version, compatibility, and optional upstream latest."""
    home = (kapi_home or _legacy.home_dir()).expanduser()
    resolved = which("openspec")
    install_source = _detect_install_source(resolved, home)
    installed_version: str | None = None
    installed_tuple: tuple[int, int, int] | None = None
    version_error: str | None = None

    if resolved:
        try:
            proc = runner([resolved, "--version"], capture_output=True, text=True, timeout=timeout_sec, check=False)
            if proc.returncode == 0:
                installed_tuple = parse_semver((proc.stdout or "") + "\n" + (proc.stderr or ""))
                if installed_tuple:
                    installed_version = f"{installed_tuple[0]}.{installed_tuple[1]}.{installed_tuple[2]}"
            else:
                version_error = f"rc={proc.returncode}"
        except (OSError, subprocess.TimeoutExpired) as exc:
            version_error = str(exc)

    compatible: bool | None = None
    if installed_tuple is not None:
        compatible = installed_tuple >= TESTED_COMPAT_MIN and installed_tuple[0] <= TESTED_COMPAT_MAX_MAJOR

    cache_file = home / "cache" / "openspec-version.json"
    latest_version: str | None = None
    upstream_error: str | None = None
    from_cache = False
    if check_upstream:
        latest_version, upstream_error, from_cache = _fetch_upstream_latest(
            cache_file=cache_file, which=which, runner=runner, force_refresh=force_refresh
        )
    else:
        cached = _read_cached_latest(cache_file, time.time())
        if cached:
            latest_version = str(cached["latest"])
            from_cache = True

    latest_tuple = parse_semver(latest_version)
    update_available = bool(installed_tuple and latest_tuple and latest_tuple > installed_tuple)
    is_major_upgrade = bool(installed_tuple and latest_tuple and latest_tuple[0] > installed_tuple[0])
    auto_update_eligible = bool(
        update_available
        and not is_major_upgrade
        and latest_tuple is not None
        and latest_tuple[0] <= TESTED_COMPAT_MAX_MAJOR
    )

    return {
        "ok": resolved is not None and (compatible is not False),
        "package": OPENSPEC_PACKAGE,
        "binary_path": resolved,
        "install_source": install_source,
        "installed_version": installed_version,
        "version_error": version_error,
        "tested_range": f">={TESTED_COMPAT_MIN[0]}.{TESTED_COMPAT_MIN[1]}.{TESTED_COMPAT_MIN[2]}, <{TESTED_COMPAT_MAX_MAJOR + 1}.0.0",
        "compatible": compatible,
        "latest_version": latest_version,
        "latest_from_cache": from_cache,
        "upstream_error": upstream_error,
        "update_available": update_available,
        "is_major_upgrade": is_major_upgrade,
        "auto_update_eligible": auto_update_eligible,
    }


def update_openspec(
    *,
    target_version: str | None = None,
    apply: bool = False,
    allow_major: bool = False,
    auto_mode: bool = False,
    prefix_dir: Path | None = None,
    which: Callable[[str], str | None] = shutil.which,
    kapi_home: Path | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> dict[str, Any]:
    """Preview or execute a compatibility-gated, file-locked OpenSpec CLI update."""
    home = (kapi_home or _legacy.home_dir()).expanduser()
    status = check_openspec_status(
        which=which,
        check_upstream=(target_version is None),
        force_refresh=(target_version is None),
        kapi_home=home,
        runner=runner,
    )
    resolved_target = (target_version or status.get("latest_version") or "").strip()
    if not resolved_target or not _STRICT_SEMVER_RE.match(resolved_target):
        return {
            "ok": False,
            "action": "blocked",
            "reason": status.get("upstream_error") or f"invalid_or_unknown_target_version:{resolved_target!r}",
            "status": status,
        }

    cur_tuple = parse_semver(status.get("installed_version"))
    tgt_tuple = parse_semver(resolved_target)
    assert tgt_tuple is not None
    if auto_mode and (cur_tuple is None or status.get("compatible") is not True):
        return {
            "ok": False,
            "action": "blocked",
            "reason": "installed_version_unknown_or_incompatible_for_auto_update",
            "installed_version": status.get("installed_version"),
            "target_version": resolved_target,
            "status": status,
        }
    if cur_tuple is not None and tgt_tuple <= cur_tuple:
        return {
            "ok": True,
            "action": "up_to_date",
            "installed_version": status["installed_version"],
            "target_version": resolved_target,
            "status": status,
        }

    is_major = bool(cur_tuple is not None and tgt_tuple[0] > cur_tuple[0])
    if tgt_tuple[0] > TESTED_COMPAT_MAX_MAJOR and (auto_mode or not allow_major):
        return {
            "ok": False,
            "action": "blocked",
            "reason": f"untested_major_version:{resolved_target}",
            "requires_flag": "--allow-major",
            "status": status,
        }
    if is_major and (auto_mode or not allow_major):
        return {
            "ok": False,
            "action": "major_upgrade_requires_confirmation",
            "reason": f"major_upgrade_blocked:{status.get('installed_version')}->{resolved_target}",
            "requires_flag": "--allow-major",
            "installed_version": status.get("installed_version"),
            "target_version": resolved_target,
            "status": status,
        }

    npm_bin = which("npm")
    if not npm_bin:
        return {"ok": False, "action": "blocked", "reason": "npm_not_found", "status": status}

    pkg_spec = f"{OPENSPEC_PACKAGE}@{resolved_target}"
    if prefix_dir is not None:
        install_argv = [npm_bin, "install", "--prefix", str(prefix_dir), pkg_spec, "--no-audit", "--no-fund"]
    else:
        install_argv = [npm_bin, "install", "-g", pkg_spec, "--no-audit", "--no-fund"]

    plan = {
        "ok": True,
        "action": "preview" if not apply else "update",
        "apply": bool(apply),
        "installed_version": status.get("installed_version"),
        "target_version": resolved_target,
        "is_major_upgrade": is_major,
        "install_source": status.get("install_source"),
        "install_argv": install_argv,
        "status": status,
    }
    if not apply:
        return plan

    lock_path = home / "locks" / "openspec-update.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            proc = runner(install_argv, capture_output=True, text=True, timeout=180, check=False)
            if proc.returncode != 0:
                return {
                    **plan,
                    "ok": False,
                    "action": "install_failed",
                    "exit_code": int(proc.returncode),
                    "stderr_tail": (proc.stderr or "")[-800:],
                }
            # Post-install smoke check
            if prefix_dir is not None:
                smoke_bin = str(Path(prefix_dir) / "node_modules" / ".bin" / "openspec")
                smoke_which = lambda name: smoke_bin if name == "openspec" else which(name)
            else:
                smoke_which = which
            after = check_openspec_status(which=smoke_which, check_upstream=False, kapi_home=home, runner=runner)
            verified = after.get("installed_version") == resolved_target
            return {
                **plan,
                "ok": verified,
                "action": "updated" if verified else "post_check_mismatch",
                "after_version": after.get("installed_version"),
                "after_binary_path": after.get("binary_path"),
            }
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)


def cli_openspec_status(args: argparse.Namespace) -> None:
    res = check_openspec_status(
        check_upstream=bool(getattr(args, "check_updates", False)),
        force_refresh=bool(getattr(args, "force_refresh", False)),
    )
    _io.emit(res)
    if not res.get("ok"):
        raise SystemExit(1)


def cli_openspec_update(args: argparse.Namespace) -> None:
    res = update_openspec(
        target_version=getattr(args, "target_version", None),
        apply=bool(getattr(args, "apply", False) or getattr(args, "yes", False)),
        allow_major=bool(getattr(args, "allow_major", False)),
        auto_mode=bool(getattr(args, "auto", False)),
    )
    _io.emit(res)
    if not res.get("ok"):
        raise SystemExit(1)
