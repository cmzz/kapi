"""OS-level no-network, credential-isolated, read-only filesystem sandbox for capabilities & probes.

Enforces:
- Symlink-free script staging via ``O_NOFOLLOW`` file descriptors before path resolution;
- Outbound/inbound network denial;
- Global filesystem write denial outside an isolated ephemeral scratch directory;
- Host user-home & credential directory read isolation (blocking ``~/.ssh``, ``~/.aws``,
  ``~/.gnupg``, ``~/.kapi``, ``~/.codex``, ``~/.claude``, ``~/.config``, and unrelated
  ``$HOME`` paths, allowing only the target checkout, runtime Python prefixes, and scratch);
- Process-group ``SIGKILL`` cleanup on timeout, CPU/file-size rlimits, and bounded streaming
  output reads (preventing orphan subprocesses and unbounded stdout memory exhaustion).
"""

from __future__ import annotations

import ctypes
import errno
import json
import os
import resource
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from ... import _legacy

_SENSITIVE_HOME_SUBDIRS = (
    ".ssh",
    ".aws",
    ".gnupg",
    _legacy.HOME_DIRNAME,
    _legacy.LEGACY_HOME_DIRNAME,  # Kapi <= 1.0.0 data dir
    ".codex",
    ".claude",
    ".config",
    ".netrc",
    "Library/Keychains",
)


def _escape_sbpl(path: Path) -> str:
    return str(path.resolve()).replace("\\", "\\\\").replace('"', '\\"')


def _real_user_home() -> Path:
    try:
        import pwd

        return Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()
    except Exception:
        return Path.home().resolve()


def _runtime_read_roots(scratch_dir: Path, work_cwd: Path) -> list[Path]:
    pkg_root = Path(__file__).resolve().parents[3]
    exe_root = Path(sys.executable).resolve().parents[1]
    roots = [
        scratch_dir.resolve(),
        work_cwd.resolve(),
        pkg_root,
        Path(sys.prefix).resolve(),
        Path(sys.base_prefix).resolve(),
        exe_root,
    ]
    dedup: list[Path] = []
    seen: set[str] = set()
    for r in roots:
        key = str(r)
        if key not in seen and r.exists():
            seen.add(key)
            dedup.append(r)
    return dedup


def _validate_work_cwd_not_sensitive(work_cwd: Path, home: Path) -> None:
    resolved = work_cwd.resolve()
    if resolved == home:
        raise ValueError("sandbox_cwd_cannot_be_user_home")
    for rel in _SENSITIVE_HOME_SUBDIRS:
        sens = (home / rel).resolve()
        if resolved == sens or resolved.is_relative_to(sens):
            raise ValueError("sandbox_cwd_inside_sensitive_directory")


def _macos_sbpl_profile(
    scratch_dir: Path,
    work_cwd: Path,
    *,
    extra_denied_reads: list[Path] | None = None,
) -> str:
    home = _real_user_home()
    _validate_work_cwd_not_sensitive(work_cwd, home)
    scratch_esc = _escape_sbpl(scratch_dir)
    home_esc = _escape_sbpl(home)
    roots = _runtime_read_roots(scratch_dir, work_cwd)
    allow_reads = " ".join(f'(subpath "{_escape_sbpl(p)}")' for p in roots)
    ancestor_dirs: set[Path] = {home}
    for r in roots:
        cur = r
        while cur != cur.parent and cur.is_relative_to(home):
            ancestor_dirs.add(cur.parent)
            cur = cur.parent
            if cur == home:
                break
    ancestor_literals = " ".join(f'(literal "{_escape_sbpl(p)}")' for p in sorted(ancestor_dirs))
    sensitive_denies = " ".join(
        f'(subpath "{_escape_sbpl(home / rel)}")' for rel in _SENSITIVE_HOME_SUBDIRS
    )
    extra_denies = " ".join(
        f'(subpath "{_escape_sbpl(p)}")' for p in (extra_denied_reads or [])
    )
    # In Apple Seatbelt SBPL, later more-specific rules override earlier ones:
    # 1. Deny all network & all writes (re-allow scratch + /dev/null).
    # 2. Deny all reads under $HOME, re-allow only ancestor metadata traversal + runtime/work/scratch.
    # 3. Final unconditional deny on sensitive credential/ledger directories and any test probes.
    return (
        "(version 1)"
        "(allow default)"
        "(deny network*)"
        "(deny file-write*)"
        f'(allow file-write* (literal "/dev/null") (subpath "{scratch_esc}"))'
        f'(deny file-read* (subpath "{home_esc}"))'
        f"(allow file-read-metadata {ancestor_literals})"
        f"(allow file-read* {ancestor_literals} {allow_reads})"
        f"(deny file-read* {sensitive_denies} {extra_denies})"
    )


def _linux_bwrap_args(
    bwrap_bin: str,
    scratch_dir: Path,
    work_cwd: Path,
    inner_cmd: list[str],
    *,
    extra_denied_reads: list[Path] | None = None,
) -> list[str]:
    home = _real_user_home()
    _validate_work_cwd_not_sensitive(work_cwd, home)
    args = [
        bwrap_bin,
        "--ro-bind", "/", "/",
        "--dev", "/dev",
        "--proc", "/proc",
        "--unshare-net",
        "--die-with-parent",
        "--tmpfs", str(home),
    ]
    for root in _runtime_read_roots(scratch_dir, work_cwd):
        if root != scratch_dir.resolve():
            args.extend(["--ro-bind", str(root), str(root)])
    args.extend(["--bind", str(scratch_dir.resolve()), str(scratch_dir.resolve())])
    for rel in _SENSITIVE_HOME_SUBDIRS:
        sens = home / rel
        if sens.is_dir():
            args.extend(["--tmpfs", str(sens)])
    for p in extra_denied_reads or []:
        if p.is_dir():
            args.extend(["--tmpfs", str(p.resolve())])
    args.extend(inner_cmd)
    return args


def _read_regular_nonsymlink_bytes(script_path: str | Path, *, max_bytes: int = 524_288) -> bytes:
    raw = Path(script_path)
    if raw.is_symlink():
        raise ValueError("invalid_sandbox_script")
    if raw.is_absolute():
        cur = Path(raw.anchor)
        macos_root_links = {"var", "tmp", "etc"} if sys.platform == "darwin" else set()
        for idx, part in enumerate(raw.parts[1:]):
            cur = cur / part
            if cur.is_symlink():
                if idx == 0 and part in macos_root_links:
                    continue
                raise ValueError("invalid_sandbox_script")
    else:
        cur = Path.cwd()
        for part in raw.parts:
            cur = cur / part
            if cur.is_symlink():
                raise ValueError("invalid_sandbox_script")
    try:
        parent_dir = raw.parent.resolve(strict=True)
    except OSError as exc:
        raise ValueError("invalid_sandbox_script") from exc
    target = parent_dir / raw.name
    if target.is_symlink():
        raise ValueError("invalid_sandbox_script")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(target), flags)
    except OSError as exc:
        raise ValueError("invalid_sandbox_script") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_size > max_bytes:
            raise ValueError("invalid_sandbox_script")
        chunks: list[bytes] = []
        total = 0
        while True:
            buf = os.read(fd, 65536)
            if not buf:
                break
            total += len(buf)
            if total > max_bytes:
                raise ValueError("invalid_sandbox_script")
            chunks.append(buf)
        return b"".join(chunks)
    finally:
        os.close(fd)


class _DarwinRUsageInfoV0(ctypes.Structure):
    _fields_ = [
        ("ri_uuid", ctypes.c_uint8 * 16),
        ("ri_user_time", ctypes.c_uint64),
        ("ri_system_time", ctypes.c_uint64),
        ("ri_pkg_idle_wkups", ctypes.c_uint64),
        ("ri_interrupt_wkups", ctypes.c_uint64),
        ("ri_pageins", ctypes.c_uint64),
        ("ri_wired_size", ctypes.c_uint64),
        ("ri_resident_size", ctypes.c_uint64),
        ("ri_phys_footprint", ctypes.c_uint64),
        ("ri_proc_start_abstime", ctypes.c_uint64),
        ("ri_proc_exit_abstime", ctypes.c_uint64),
    ]


_DARWIN_LIBSYSTEM: Any = None
_DARWIN_PROC_PGRP_ONLY = 2


def _get_darwin_libsystem() -> Any:
    global _DARWIN_LIBSYSTEM
    if _DARWIN_LIBSYSTEM is None:
        lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
        lib.proc_pid_rusage.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
        lib.proc_pid_rusage.restype = ctypes.c_int
        lib.proc_listpids.argtypes = [ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_int]
        lib.proc_listpids.restype = ctypes.c_int
        _DARWIN_LIBSYSTEM = lib
    return _DARWIN_LIBSYSTEM


def _darwin_pid_phys_footprint_with_errno(pid: int) -> tuple[int | None, int]:
    try:
        lib = _get_darwin_libsystem()
        info = _DarwinRUsageInfoV0()
        ctypes.set_errno(0)
        if lib.proc_pid_rusage(int(pid), 0, ctypes.byref(info)) != 0:
            return None, int(ctypes.get_errno())
        return max(int(info.ri_phys_footprint), int(info.ri_resident_size)), 0
    except Exception:
        return None, errno.EINVAL


def _darwin_pid_phys_footprint_bytes(pid: int) -> int | None:
    mem, _ = _darwin_pid_phys_footprint_with_errno(pid)
    return mem


def _darwin_pgrp_memory_bytes(pgid: int) -> int | None:
    try:
        lib = _get_darwin_libsystem()
        pids: list[int] | None = None
        for cap in (256, 1024, 4096):
            buf = (ctypes.c_int * cap)()
            ctypes.set_errno(0)
            nbytes = lib.proc_listpids(_DARWIN_PROC_PGRP_ONLY, int(pgid), buf, ctypes.sizeof(buf))
            list_err = int(ctypes.get_errno())
            if nbytes <= 0 or list_err != 0:
                return None
            if nbytes < ctypes.sizeof(buf):
                count = int(nbytes) // ctypes.sizeof(ctypes.c_int)
                pids = [int(buf[i]) for i in range(count) if int(buf[i]) > 0]
                break
        if not pids or int(pgid) not in pids:
            return None
        target_pids = set(pids)
        total = 0
        observed = False
        for pid in target_pids:
            mem, err = _darwin_pid_phys_footprint_with_errno(pid)
            if mem is not None:
                total += mem
                observed = True
            elif pid == int(pgid) or err != errno.ESRCH:
                return None
        return total if observed else None
    except Exception:
        return None


def _darwin_kernel_memory_monitor_ready() -> bool:
    if sys.platform != "darwin" or not hasattr(os, "wait4"):
        return False
    probe = _darwin_pid_phys_footprint_bytes(os.getpid())
    return probe is not None and probe > 0


def _make_rlimit_preexec(
    cpu_sec: int,
    max_file_bytes: int,
    max_mem_bytes: int = 256 * 1024 * 1024,
):
    def _set_clamped_rlimit(rl_const: int, soft_target: int, hard_target: int) -> None:
        _, cur_hard = resource.getrlimit(rl_const)
        if cur_hard != resource.RLIM_INFINITY:
            eff_hard = min(hard_target, cur_hard)
            eff_soft = min(soft_target, eff_hard)
        else:
            eff_soft, eff_hard = soft_target, hard_target
        resource.setrlimit(rl_const, (eff_soft, eff_hard))

    def _preexec() -> None:
        try:
            _set_clamped_rlimit(resource.RLIMIT_CPU, cpu_sec, cpu_sec + 1)
            _set_clamped_rlimit(resource.RLIMIT_FSIZE, max_file_bytes, max_file_bytes)
            if sys.platform.startswith("linux"):
                rl_as = getattr(resource, "RLIMIT_AS", None)
                if rl_as is None:
                    raise OSError("RLIMIT_AS_unavailable")
                _set_clamped_rlimit(rl_as, max_mem_bytes, max_mem_bytes)
            elif sys.platform == "darwin":
                rl_mem = getattr(resource, "RLIMIT_AS", getattr(resource, "RLIMIT_RSS", None))
                rlim_applied = False
                if rl_mem is not None:
                    try:
                        _set_clamped_rlimit(rl_mem, max_mem_bytes, max_mem_bytes)
                        rlim_applied = True
                    except (ValueError, OSError):
                        rlim_applied = False
                if not rlim_applied and not _darwin_kernel_memory_monitor_ready():
                    raise OSError("darwin_memory_quota_unavailable")
            else:
                rl_other = getattr(resource, "RLIMIT_AS", None)
                if rl_other is None:
                    raise OSError("RLIMIT_AS_unavailable")
                _set_clamped_rlimit(rl_other, max_mem_bytes, max_mem_bytes)
        except (ValueError, OSError):
            try:
                os.write(2, b"rlimit_setup_failed\n")
            except OSError:
                pass
            os._exit(126)

    return _preexec


_SANDBOX_DETECT_CACHE: dict[tuple[str, str | None], dict[str, Any]] = {}


def _detect_os_sandbox_uncached(*, force_backend: str | None = None) -> dict[str, Any]:
    """Detect and self-test write denial, network denial, and private-read denial."""
    if force_backend == "unavailable":
        return {"available": False, "backend": None, "reason": "forced_unavailable"}

    if (force_backend in (None, "sandbox-exec")) and sys.platform == "darwin":
        sb_bin = "/usr/bin/sandbox-exec"
        if Path(sb_bin).is_file() and os.access(sb_bin, os.X_OK):
            try:
                with tempfile.TemporaryDirectory(prefix="kapi-sbcheck-") as td:
                    root = Path(td).resolve()
                    ro = root / "ro"
                    scratch = root / "scratch"
                    secret = root / "secret_probe"
                    ro.mkdir()
                    scratch.mkdir()
                    secret.mkdir()
                    (secret / "token.txt").write_text("top-secret", encoding="utf-8")
                    prof = _macos_sbpl_profile(scratch, ro, extra_denied_reads=[secret])
                    env = {"HOME": str(scratch), "TMPDIR": str(scratch), "PATH": os.defpath, "LC_ALL": "C"}
                    deny_write = subprocess.run(
                        [sb_bin, "-p", prof, sys.executable, "-I", "-B", "-c", f"open({str(ro / 'probe')!r}, 'w')"],
                        capture_output=True,
                        text=True,
                        env=env,
                        timeout=5,
                        check=False,
                    )
                    # UDP sendto succeeds without a listener when network is permitted, and fails with PermissionError under SBPL
                    deny_net = subprocess.run(
                        [
                            sb_bin, "-p", prof, sys.executable, "-I", "-B", "-c",
                            "import socket; s=socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.sendto(b'x', ('127.0.0.1', 9))",
                        ],
                        capture_output=True,
                        text=True,
                        env=env,
                        timeout=5,
                        check=False,
                    )
                    deny_read = subprocess.run(
                        [
                            sb_bin, "-p", prof, sys.executable, "-I", "-B", "-c",
                            f"open({str(secret / 'token.txt')!r}).read()",
                        ],
                        capture_output=True,
                        text=True,
                        env=env,
                        timeout=5,
                        check=False,
                    )
                    ok_proc = subprocess.run(
                        [sb_bin, "-p", prof, sys.executable, "-I", "-B", "-c", "print('ok')"],
                        capture_output=True,
                        text=True,
                        env=env,
                        timeout=5,
                        check=False,
                    )
                    net_err = (deny_net.stderr or "").lower()
                    net_policy_denied = deny_net.returncode != 0 and (
                        "permissionerror" in net_err or "operation not permitted" in net_err
                    )
                    if (
                        deny_write.returncode != 0
                        and net_policy_denied
                        and deny_read.returncode != 0
                        and ok_proc.returncode == 0
                        and ok_proc.stdout.strip() == "ok"
                    ):
                        if not _darwin_kernel_memory_monitor_ready():
                            return {"available": False, "backend": None, "reason": "memory_quota_unavailable"}
                        return {"available": True, "backend": "sandbox-exec", "binary": sb_bin}
            except (OSError, subprocess.SubprocessError, ValueError):
                return {"available": False, "backend": None, "reason": "sandbox_exec_selftest_failed"}
        return {"available": False, "backend": None, "reason": "sandbox_exec_unavailable"}

    if (force_backend in (None, "bwrap")) and sys.platform.startswith("linux"):
        bw = shutil.which("bwrap")
        if bw:
            try:
                with tempfile.TemporaryDirectory(prefix="kapi-bwcheck-") as td:
                    root = Path(td).resolve()
                    ro = root / "ro"
                    scratch = root / "scratch"
                    secret = root / "secret_probe"
                    ro.mkdir()
                    scratch.mkdir()
                    secret.mkdir()
                    (secret / "token.txt").write_text("top-secret", encoding="utf-8")
                    env = {"HOME": str(scratch), "TMPDIR": str(scratch), "PATH": os.defpath, "LC_ALL": "C"}
                    deny_write = subprocess.run(
                        _linux_bwrap_args(
                            bw, scratch, ro,
                            [sys.executable, "-I", "-B", "-c", f"open({str(ro / 'probe')!r}, 'w')"],
                            extra_denied_reads=[secret],
                        ),
                        capture_output=True,
                        env=env,
                        timeout=5,
                        check=False,
                    )
                    deny_net = subprocess.run(
                        _linux_bwrap_args(
                            bw, scratch, ro,
                            [
                                sys.executable, "-I", "-B", "-c",
                                "import socket; s=socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.sendto(b'x', ('8.8.8.8', 53))",
                            ],
                            extra_denied_reads=[secret],
                        ),
                        capture_output=True,
                        text=True,
                        env=env,
                        timeout=5,
                        check=False,
                    )
                    deny_read = subprocess.run(
                        _linux_bwrap_args(
                            bw, scratch, ro,
                            [sys.executable, "-I", "-B", "-c", f"open({str(secret / 'token.txt')!r}).read()"],
                            extra_denied_reads=[secret],
                        ),
                        capture_output=True,
                        env=env,
                        timeout=5,
                        check=False,
                    )
                    ok_proc = subprocess.run(
                        _linux_bwrap_args(
                            bw, scratch, ro,
                            [sys.executable, "-I", "-B", "-c", "print('ok')"],
                            extra_denied_reads=[secret],
                        ),
                        capture_output=True,
                        text=True,
                        env=env,
                        timeout=5,
                        check=False,
                    )
                    if (
                        deny_write.returncode != 0
                        and deny_net.returncode != 0
                        and deny_read.returncode != 0
                        and ok_proc.returncode == 0
                        and ok_proc.stdout.strip() == "ok"
                    ):
                        return {"available": True, "backend": "bwrap", "binary": bw}
            except (OSError, subprocess.SubprocessError, ValueError):
                return {"available": False, "backend": None, "reason": "bwrap_selftest_failed"}
        return {"available": False, "backend": None, "reason": "bwrap_unavailable"}

    return {"available": False, "backend": None, "reason": f"unsupported_platform:{sys.platform}"}


def detect_os_sandbox(*, force_backend: str | None = None) -> dict[str, Any]:
    """Memoized OS kernel sandbox capability probe so subprocess self-tests run at most once per backend."""
    cache_key = (sys.platform, force_backend)
    cached = _SANDBOX_DETECT_CACHE.get(cache_key)
    if cached is None:
        cached = _detect_os_sandbox_uncached(force_backend=force_backend)
        _SANDBOX_DETECT_CACHE[cache_key] = dict(cached)
    return dict(cached)


def _wrap_command(
    backend_info: dict[str, Any],
    inner_cmd: list[str],
    *,
    scratch_dir: Path,
    work_cwd: Path,
) -> list[str]:
    backend = backend_info["backend"]
    if backend == "sandbox-exec":
        return [
            backend_info["binary"],
            "-p",
            _macos_sbpl_profile(scratch_dir, work_cwd),
            *inner_cmd,
        ]
    if backend == "bwrap":
        return _linux_bwrap_args(backend_info["binary"], scratch_dir, work_cwd, inner_cmd)
    raise ValueError(f"unsupported_sandbox_backend:{backend}")


def run_sandboxed_script(
    script_path: str | Path,
    stdin_payload: dict[str, Any],
    *,
    cwd: str | Path | None = None,
    timeout_sec: float = 10.0,
    max_output_bytes: int = 262_144,
    max_mem_bytes: int = 256 * 1024 * 1024,
    force_backend: str | None = None,
) -> dict[str, Any]:
    """Run an external read-only Python diagnostic script inside an OS kernel sandbox."""
    script_bytes = _read_regular_nonsymlink_bytes(script_path)
    sb = detect_os_sandbox(force_backend=force_backend)
    if not sb["available"]:
        return {
            "ok": False,
            "executed": False,
            "mode": "export_only",
            "reason": "os_sandbox_unavailable",
            "detail": sb.get("reason"),
        }
    if sys.platform == "darwin" and not _darwin_kernel_memory_monitor_ready():
        return {
            "ok": False,
            "executed": False,
            "mode": "export_only",
            "reason": "memory_quota_unavailable",
            "detail": "darwin_memory_monitor_unavailable",
        }

    work_cwd = Path(cwd).resolve() if cwd is not None else Path(script_path).resolve().parent
    bounded_timeout = max(1.0, min(float(timeout_sec), 60.0))
    cpu_limit = max(2, int(bounded_timeout) + 2)
    fsize_limit = max(max_output_bytes * 2, 1_048_576)
    mem_limit = max(16 * 1024 * 1024, int(max_mem_bytes))

    with tempfile.TemporaryDirectory(prefix="kapi-sbrun-") as td:
        scratch = Path(td).resolve()
        staged_script = scratch / "probe.py"
        staged_script.write_bytes(script_bytes)
        env = {
            "HOME": str(scratch),
            "TMPDIR": str(scratch),
            "PATH": os.defpath,
            "LC_ALL": "C",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        cmd = _wrap_command(
            sb,
            [sys.executable, "-I", "-B", str(staged_script)],
            scratch_dir=scratch,
            work_cwd=work_cwd,
        )
        raw_in = json.dumps(stdin_payload, allow_nan=False).encode("utf-8")
        mem_exceeded = False
        mem_monitor_failed = False
        wait_status_lost = False
        peak_rss_bytes = 0

        with (
            tempfile.TemporaryFile() as in_fp,
            tempfile.TemporaryFile() as out_fp,
            tempfile.TemporaryFile() as err_fp,
        ):
            in_fp.write(raw_in)
            in_fp.flush()
            in_fp.seek(0)
            with subprocess.Popen(
                cmd,
                cwd=str(work_cwd),
                env=env,
                stdin=in_fp,
                stdout=out_fp,
                stderr=err_fp,
                start_new_session=True,
                preexec_fn=_make_rlimit_preexec(cpu_limit, fsize_limit, mem_limit),
            ) as proc:
                deadline = time.monotonic() + bounded_timeout
                if hasattr(os, "wait4"):
                    while True:
                        try:
                            wpid, status, rusage = os.wait4(proc.pid, os.WNOHANG)
                        except ChildProcessError:
                            wait_status_lost = True
                            rc = proc.returncode if (proc.returncode is not None and proc.returncode != 0) else -1
                            proc.returncode = rc
                            break
                        if wpid == proc.pid:
                            proc.returncode = os.waitstatus_to_exitcode(status)
                            rc = proc.returncode
                            try:
                                os.killpg(proc.pid, signal.SIGKILL)
                            except (OSError, AttributeError):
                                pass
                            peak_rss_bytes = (
                                int(rusage.ru_maxrss)
                                if sys.platform == "darwin"
                                else int(rusage.ru_maxrss) * 1024
                            )
                            if peak_rss_bytes > mem_limit:
                                mem_exceeded = True
                            break
                        if sys.platform == "darwin":
                            live_mem = _darwin_pgrp_memory_bytes(proc.pid)
                            if live_mem is None:
                                mem_monitor_failed = True
                                try:
                                    os.killpg(proc.pid, signal.SIGKILL)
                                except (OSError, AttributeError):
                                    try:
                                        proc.kill()
                                    except OSError:
                                        pass
                                try:
                                    _, mstatus, _ = os.wait4(proc.pid, 0)
                                    proc.returncode = os.waitstatus_to_exitcode(mstatus)
                                except ChildProcessError:
                                    if proc.returncode is None:
                                        proc.returncode = -signal.SIGKILL
                                rc = proc.returncode
                                break
                            if live_mem > mem_limit:
                                mem_exceeded = True
                                try:
                                    os.killpg(proc.pid, signal.SIGKILL)
                                except (OSError, AttributeError):
                                    try:
                                        proc.kill()
                                    except OSError:
                                        pass
                                try:
                                    _, kstatus, krusage = os.wait4(proc.pid, 0)
                                    proc.returncode = os.waitstatus_to_exitcode(kstatus)
                                    peak_rss_bytes = max(int(krusage.ru_maxrss), live_mem)
                                except ChildProcessError:
                                    if proc.returncode is None:
                                        proc.returncode = -signal.SIGKILL
                                    peak_rss_bytes = live_mem
                                rc = proc.returncode
                                break
                        if time.monotonic() >= deadline:
                            try:
                                os.killpg(proc.pid, signal.SIGKILL)
                            except (OSError, AttributeError):
                                try:
                                    proc.kill()
                                except OSError:
                                    pass
                            try:
                                _, tstatus, _ = os.wait4(proc.pid, 0)
                                proc.returncode = os.waitstatus_to_exitcode(tstatus)
                            except ChildProcessError:
                                if proc.returncode is None:
                                    proc.returncode = -signal.SIGKILL
                            return {
                                "ok": False,
                                "executed": True,
                                "backend": sb["backend"],
                                "reason": "sandbox_timeout",
                            }
                        time.sleep(0.005)
                else:
                    try:
                        proc.wait(timeout=bounded_timeout)
                    except subprocess.TimeoutExpired:
                        try:
                            os.killpg(proc.pid, signal.SIGKILL)
                        except (OSError, AttributeError):
                            proc.kill()
                        proc.wait()
                        return {
                            "ok": False,
                            "executed": True,
                            "backend": sb["backend"],
                            "reason": "sandbox_timeout",
                        }
                    rc = proc.returncode

            out_fp.seek(0)
            stdout_bytes = out_fp.read(max_output_bytes + 1)
            err_fp.seek(0)
            stderr_bytes = err_fp.read(16_384)

        if wait_status_lost:
            return {
                "ok": False,
                "executed": True,
                "backend": sb["backend"],
                "exit_code": rc,
                "reason": "wait_status_unavailable",
                "detail": "child_reaped_without_exit_status",
            }
        if mem_monitor_failed:
            return {
                "ok": False,
                "executed": True,
                "backend": sb["backend"],
                "exit_code": rc,
                "reason": "memory_monitor_failed",
                "detail": "darwin_pgrp_memory_unavailable_during_execution",
            }
        if mem_exceeded:
            return {
                "ok": False,
                "executed": True,
                "backend": sb["backend"],
                "exit_code": rc,
                "reason": "sandbox_violation_blocked",
                "detail": "memory_quota_exceeded",
            }

        if len(stdout_bytes) > max_output_bytes:
            return {
                "ok": False,
                "executed": True,
                "backend": sb["backend"],
                "reason": "sandbox_output_too_large",
            }
        if rc != 0:
            stderr_text = stderr_bytes.decode("utf-8", errors="replace").lower()
            if rc == 126 and "rlimit_setup_failed" in stderr_text:
                return {
                    "ok": False,
                    "executed": False,
                    "mode": "export_only",
                    "backend": sb["backend"],
                    "exit_code": rc,
                    "reason": "rlimit_setup_failed",
                }
            blocked = any(
                kw in stderr_text
                for kw in (
                    "operation not permitted",
                    "permissionerror",
                    "read-only file system",
                    "erofs",
                    "network is unreachable",
                    "file size limit",
                    "memoryerror",
                )
            ) or rc in (-signal.SIGXFSZ, -signal.SIGXCPU)
            return {
                "ok": False,
                "executed": True,
                "backend": sb["backend"],
                "exit_code": rc,
                "reason": "sandbox_violation_blocked" if blocked else "script_failed",
            }
        try:
            parsed = json.loads(stdout_bytes.decode("utf-8"))
        except ValueError:
            return {
                "ok": False,
                "executed": True,
                "backend": sb["backend"],
                "reason": "invalid_json_output",
            }
        if not isinstance(parsed, dict):
            return {
                "ok": False,
                "executed": True,
                "backend": sb["backend"],
                "reason": "invalid_json_output",
            }
        return {
            "ok": True,
            "executed": True,
            "backend": sb["backend"],
            "output": parsed,
        }


def run_sandboxed_capability(
    capability_name: str,
    spec: dict[str, Any],
    payload: dict[str, Any],
    *,
    target_dir: str | Path | None = None,
    timeout_sec: float = 10.0,
    force_backend: str | None = None,
) -> dict[str, Any]:
    """Execute a registered typed capability inside an OS-sandboxed subprocess."""
    from . import REGISTRY

    if capability_name not in REGISTRY:
        raise ValueError(f"unknown_capability:{capability_name}")
    sb = detect_os_sandbox(force_backend=force_backend)
    if not sb["available"]:
        return {
            "ok": False,
            "executed": False,
            "mode": "export_only",
            "reason": "os_sandbox_unavailable",
            "capability": capability_name,
            "spec": spec,
        }

    pkg_root = str(Path(__file__).resolve().parents[3])
    runner_code = (
        "import json, sys\n"
        f"sys.path.insert(0, {pkg_root!r})\n"
        "from kapi.v3.capabilities import REGISTRY\n"
        "req = json.loads(sys.stdin.read())\n"
        "fn = REGISTRY[req['capability']]\n"
        "out = fn(req['spec'], req['payload'])\n"
        "sys.stdout.write(json.dumps(out, allow_nan=False))\n"
    )
    work_dir = Path(target_dir).resolve() if target_dir is not None else Path(pkg_root)
    with tempfile.TemporaryDirectory(prefix="kapi-cap-") as td:
        script = Path(td).resolve() / "cap_runner.py"
        script.write_text(runner_code, encoding="utf-8")
        res = run_sandboxed_script(
            script,
            {"capability": capability_name, "spec": spec, "payload": payload},
            cwd=work_dir,
            timeout_sec=timeout_sec,
            force_backend=force_backend,
        )
    if not res["ok"]:
        return res
    return {
        "ok": True,
        "executed": True,
        "backend": res["backend"],
        **res["output"],
    }
