"""Always-on Mac Mini / Linux host service management & single-instance daemon lock (Kapi v1.3.0).

Zero external dependencies (pure Python stdlib: fcntl, plistlib, os, pathlib, subprocess, threading).
- `DaemonLock`: OS-level `fcntl.flock(LOCK_EX | LOCK_NB)` preventing duplicate daemons on the same SQLite DB.
- `render_launchd_plist` / `install_launchd_service` / `uninstall_launchd_service` / `launchd_service_status`:
  Mac Mini `LaunchAgents` deployment without EVER embedding plaintext tokens or webhook secrets in XML.
- `render_systemd_unit` & `render_docker_compose`: optional Linux VPS / container templates.
- `format_progress_line`: human-readable live stderr progress lines so `kapi daemon run` is never an Empty log.
- `run_always_on_server`: unified foreground process combining `DaemonLock` + optional mobile Control Plane + daemon loop.
"""

from __future__ import annotations

import fcntl
import json
import math
import os
import plistlib
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

from .. import __version__
from . import control_plane as _control_plane
from . import daemon as _daemon
from . import notifications as _notifications
from .store import KapiStore

_SAFE_LABEL_RE = re.compile(r"[^a-zA-Z0-9_.-]+")


class DaemonAlreadyRunningError(RuntimeError):
    """Raised when another Kapi daemon process already holds the DB single-instance lock."""


class DaemonLock:
    """Non-blocking OS-level `fcntl.flock` mutex preventing two daemons from colliding on the same DB."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path).resolve()
        self.lock_path = self.db_path.parent / f"{self.db_path.stem}.daemon.lock"
        self._fd: int | None = None

    def acquire(self) -> None:
        if self._fd is not None:
            return
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(self.lock_path), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            existing = ""
            try:
                existing = os.pread(fd, 256, 0).decode("utf-8", errors="replace").strip()
            except OSError:
                pass
            os.close(fd)
            detail = f" ({existing})" if existing else ""
            raise DaemonAlreadyRunningError(
                f"kapi daemon already running for {self.db_path}{detail}"
            ) from exc
        except Exception:
            os.close(fd)
            raise
        try:
            os.ftruncate(fd, 0)
            os.lseek(fd, 0, os.SEEK_SET)
            os.write(fd, f"pid={os.getpid()} started_at={int(time.time())}\n".encode("ascii"))
        except OSError:
            pass
        self._fd = fd

    def release(self) -> None:
        if self._fd is None:
            return
        fd = self._fd
        self._fd = None
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            os.close(fd)
        except OSError:
            pass

    def __enter__(self) -> DaemonLock:
        self.acquire()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.release()


def _sanitize_label(label: str) -> str:
    slug = _SAFE_LABEL_RE.sub("-", (label or "default").strip()).strip("-.")
    return slug or "default"


def _reject_control_chars(val: str, field_name: str) -> str:
    if any(ch in val for ch in ("\r", "\n", "\0")):
        raise ValueError(f"invalid_{field_name}: control characters forbidden")
    return val


def _validate_service_bind(bind: str) -> str:
    clean = _reject_control_chars((bind or "").strip(), "bind")
    # Reuse control_plane bind validator with a placeholder strong token to reject 0.0.0.0 / :: / public IPs
    _control_plane.validate_bind_host(clean, token="x" * _control_plane.MIN_TOKEN_LENGTH, allow_unsafe_bind=False)
    return clean


def _default_kapi_bin() -> str:
    found = shutil.which("kapi")
    if found:
        return found
    cand = Path(sys.executable).parent / "kapi"
    if cand.is_file():
        return str(cand)
    return "kapi"


def render_launchd_plist(
    *,
    label: str = "default",
    db_path: Path | None = None,
    kapi_bin: str | None = None,
    bind: str = "127.0.0.1",
    port: int = 8765,
    poll_sec: float = 5.0,
    with_control_plane: bool = True,
    token_file: Path | None = None,
    notify_config_path: Path | None = None,
    log_dir: Path | None = None,
    path_env: str | None = None,
) -> bytes:
    """Render a secret-free macOS LaunchAgent plist for Mac Mini 24x7 execution."""
    slug = _sanitize_label(label)
    service_label = f"com.kapi.daemon.{slug}"
    exe = _reject_control_chars(kapi_bin or _default_kapi_bin(), "kapi_bin")
    logs = (log_dir or (Path.home() / ".kapi" / "logs")).expanduser()
    _reject_control_chars(str(logs), "log_dir")

    if with_control_plane:
        safe_bind = _validate_service_bind(bind)
        argv = [exe, "serve", "--bind", safe_bind, "--port", str(int(port)), "--poll-sec", str(poll_sec)]
        if token_file is not None:
            tf_str = _reject_control_chars(str(Path(token_file).expanduser()), "token_file")
            argv.extend(["--token-file", tf_str])
    else:
        argv = [exe, "daemon", "run", "--poll-sec", str(poll_sec)]

    if db_path is not None:
        argv.extend(["--db", _reject_control_chars(str(Path(db_path).expanduser()), "db_path")])

    env_vars: dict[str, str] = {
        "PYTHONUNBUFFERED": "1",
        "PATH": path_env or os.environ.get("PATH") or "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin",
    }
    if notify_config_path is not None:
        env_vars["KAPI_NOTIFY_CONFIG"] = str(Path(notify_config_path).expanduser())

    plist_obj: dict[str, Any] = {
        "Label": service_label,
        "ProgramArguments": argv,
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 10,
        "ProcessType": "Background",
        "StandardOutPath": str(logs / f"{service_label}.out.log"),
        "StandardErrorPath": str(logs / f"{service_label}.err.log"),
        "EnvironmentVariables": env_vars,
    }
    return plistlib.dumps(plist_obj, fmt=plistlib.FMT_XML, sort_keys=True)


def install_launchd_service(
    *,
    label: str = "default",
    db_path: Path | None = None,
    kapi_bin: str | None = None,
    bind: str = "127.0.0.1",
    port: int = 8765,
    poll_sec: float = 5.0,
    with_control_plane: bool = True,
    token_file: Path | None = None,
    notify_config_path: Path | None = None,
    launch_agents_dir: Path | None = None,
    log_dir: Path | None = None,
    load: bool = True,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> dict[str, Any]:
    """Write and optionally load a macOS LaunchAgent plist (never embeds secrets)."""
    slug = _sanitize_label(label)
    service_label = f"com.kapi.daemon.{slug}"
    agents_dir = (launch_agents_dir or (Path.home() / "Library" / "LaunchAgents")).expanduser()
    logs = (log_dir or (Path.home() / ".kapi" / "logs")).expanduser()
    agents_dir.mkdir(parents=True, exist_ok=True)
    logs.mkdir(parents=True, exist_ok=True)

    plist_bytes = render_launchd_plist(
        label=slug,
        db_path=db_path,
        kapi_bin=kapi_bin,
        bind=bind,
        port=port,
        poll_sec=poll_sec,
        with_control_plane=with_control_plane,
        token_file=token_file,
        notify_config_path=notify_config_path,
        log_dir=logs,
    )
    plist_path = agents_dir / f"{service_label}.plist"
    plist_path.write_bytes(plist_bytes)

    loaded = False
    launchctl_note = ""
    if load:
        uid = os.getuid()
        runner(["launchctl", "bootout", f"gui/{uid}/{service_label}"], capture_output=True, text=True, check=False)
        proc = runner(["launchctl", "bootstrap", f"gui/{uid}", str(plist_path)], capture_output=True, text=True, check=False)
        loaded = proc.returncode == 0
        launchctl_note = (proc.stderr or proc.stdout or "").strip()[:240]

    return {
        "ok": True,
        "target": "launchd",
        "label": service_label,
        "plist_path": str(plist_path),
        "log_dir": str(logs),
        "loaded": loaded,
        "launchctl_note": launchctl_note,
    }


def uninstall_launchd_service(
    *,
    label: str = "default",
    launch_agents_dir: Path | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> dict[str, Any]:
    slug = _sanitize_label(label)
    service_label = f"com.kapi.daemon.{slug}"
    agents_dir = (launch_agents_dir or (Path.home() / "Library" / "LaunchAgents")).expanduser()
    plist_path = agents_dir / f"{service_label}.plist"
    uid = os.getuid()
    runner(["launchctl", "bootout", f"gui/{uid}/{service_label}"], capture_output=True, text=True, check=False)
    removed = False
    if plist_path.exists():
        plist_path.unlink()
        removed = True
    return {"ok": True, "label": service_label, "plist_path": str(plist_path), "removed": removed}


def launchd_service_status(
    *,
    label: str = "default",
    launch_agents_dir: Path | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> dict[str, Any]:
    slug = _sanitize_label(label)
    service_label = f"com.kapi.daemon.{slug}"
    agents_dir = (launch_agents_dir or (Path.home() / "Library" / "LaunchAgents")).expanduser()
    plist_path = agents_dir / f"{service_label}.plist"
    uid = os.getuid()
    proc = runner(["launchctl", "print", f"gui/{uid}/{service_label}"], capture_output=True, text=True, check=False)
    return {
        "ok": True,
        "label": service_label,
        "installed": plist_path.is_file(),
        "plist_path": str(plist_path),
        "loaded": proc.returncode == 0,
    }


def _systemd_quote_arg(arg: str) -> str:
    _reject_control_chars(arg, "systemd_arg")
    escaped = arg.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
    if any(ch.isspace() for ch in escaped) or '"' in arg or "'" in arg or not escaped:
        return f'"{escaped}"'
    return escaped


def render_systemd_unit(
    *,
    label: str = "default",
    db_path: Path | None = None,
    kapi_bin: str | None = None,
    bind: str = "127.0.0.1",
    port: int = 8765,
    poll_sec: float = 5.0,
    with_control_plane: bool = True,
) -> str:
    """Render an optional secret-free Linux systemd user service unit."""
    slug = _sanitize_label(label)
    exe = _reject_control_chars(kapi_bin or _default_kapi_bin(), "kapi_bin")
    if with_control_plane:
        safe_bind = _validate_service_bind(bind)
        cmd_parts = [exe, "serve", "--bind", safe_bind, "--port", str(int(port)), "--poll-sec", str(poll_sec)]
    else:
        cmd_parts = [exe, "daemon", "run", "--poll-sec", str(poll_sec)]
    if db_path is not None:
        cmd_parts.extend(["--db", _reject_control_chars(str(Path(db_path).expanduser()), "db_path")])
    exec_start = " ".join(_systemd_quote_arg(p) for p in cmd_parts)
    return (
        f"[Unit]\n"
        f"Description=Kapi Always-On Daemon ({slug})\n"
        f"After=network-online.target\n\n"
        f"[Service]\n"
        f"Type=simple\n"
        f"ExecStart={exec_start}\n"
        f"Restart=always\n"
        f"RestartSec=10\n"
        f"Environment=PYTHONUNBUFFERED=1\n\n"
        f"[Install]\n"
        f"WantedBy=default.target\n"
    )


def render_docker_compose(
    *,
    label: str = "default",
    bind: str = "127.0.0.1",
    port: int = 8765,
    poll_sec: float = 5.0,
) -> str:
    """Render an optional zero-Postgres single-container Docker Compose template."""
    slug = _sanitize_label(label)
    safe_bind = _validate_service_bind(bind)
    port_spec = f"[{safe_bind}]:{int(port)}:{int(port)}" if ":" in safe_bind else f"{safe_bind}:{int(port)}:{int(port)}"
    return (
        f"services:\n"
        f"  kapi-{slug}:\n"
        f"    image: python:3.13-slim\n"
        f"    restart: unless-stopped\n"
        f"    working_dir: /workspace\n"
        f"    command: [\"kapi\", \"serve\", \"--bind\", \"0.0.0.0\", \"--port\", \"{int(port)}\", \"--allow-unsafe-bind\", \"--poll-sec\", \"{poll_sec}\"]\n"
        f"    ports:\n"
        f"      - \"{port_spec}\"\n"
        f"    volumes:\n"
        f"      - ./:/workspace\n"
        f"      - ~/.kapi:/root/.kapi\n"
        f"    environment:\n"
        f"      - PYTHONUNBUFFERED=1\n"
        f"      # Supply secrets via .env or ~/.kapi/notify.toml + ~/.kapi/control-plane.token (never hardcode here)\n"
    )


def format_progress_line(result: dict[str, Any]) -> str:
    """Format a concise, single-line real-time progress entry for stderr across all hosts."""
    ts = time.strftime("%H:%M:%S")
    gid = str(result.get("goal_id") or "")[:18]
    act = str(result.get("action") or "tick")
    aid = str(result.get("attempt_id") or "")
    detail = str(result.get("reason") or result.get("error") or "")
    parts = [f"[kapi {ts}]", f"goal={gid}" if gid else "", f"action={act}"]
    if aid:
        parts.append(f"attempt={aid}")
    if detail:
        parts.append(f"detail={detail[:120]}")
    return " ".join(p for p in parts if p)


def heartbeat_path_for_db(db_path: Path) -> Path:
    """Return sibling heartbeat JSON path for a SQLite store DB."""
    resolved = Path(db_path).resolve()
    return resolved.parent / f"{resolved.stem}.heartbeat.json"


def write_scheduler_heartbeat(
    db_path: Path,
    *,
    mode: str = "serve",
    poll_sec: float = 5.0,
    active_goals: int = 0,
    now_ts: float | None = None,
) -> Path:
    """Atomically write scheduler liveness heartbeat JSON (0600 temp file + os.replace)."""
    hb_path = heartbeat_path_for_db(db_path)
    hb_path.parent.mkdir(parents=True, exist_ok=True)
    ts = float(now_ts) if now_ts is not None else time.time()
    payload = {
        "pid": os.getpid(),
        "ts": ts,
        "mode": str(mode),
        "poll_sec": float(poll_sec),
        "active_goals": int(active_goals),
        "version": __version__,
    }
    raw = (json.dumps(payload, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")
    tmp_path = hb_path.parent / f".{hb_path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, raw)
        os.fsync(fd)
    except Exception:
        os.close(fd)
        tmp_path.unlink(missing_ok=True)
        raise
    else:
        os.close(fd)
    try:
        os.chmod(tmp_path, 0o600)
    except OSError:
        pass
    try:
        os.replace(tmp_path, hb_path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return hb_path


def clear_scheduler_heartbeat(db_path: Path) -> None:
    """Remove scheduler heartbeat file cleanly on shutdown."""
    try:
        heartbeat_path_for_db(db_path).unlink(missing_ok=True)
    except OSError:
        pass


def read_scheduler_heartbeat(
    db_path: Path,
    *,
    max_stale_sec: float | None = None,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Inspect scheduler liveness heartbeat and classify missing, http_only, stale, or ok."""
    hb_path = heartbeat_path_for_db(db_path)
    if not hb_path.is_file():
        return {
            "alive": False,
            "reason": "remote_scheduler_not_running",
            "age_sec": None,
            "heartbeat": None,
        }
    try:
        parsed = json.loads(hb_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {
            "alive": False,
            "reason": "remote_scheduler_not_running",
            "age_sec": None,
            "heartbeat": None,
        }
    if not isinstance(parsed, dict):
        return {
            "alive": False,
            "reason": "remote_scheduler_not_running",
            "age_sec": None,
            "heartbeat": None,
        }
    raw_ts = parsed.get("ts")
    if isinstance(raw_ts, bool) or not isinstance(raw_ts, (int, float)) or not math.isfinite(float(raw_ts)):
        return {
            "alive": False,
            "reason": "remote_scheduler_not_running",
            "age_sec": None,
            "heartbeat": None,
        }
    now = float(now_ts) if now_ts is not None else time.time()
    age_sec = max(0.0, round(now - float(raw_ts), 3))
    mode = str(parsed.get("mode") or "").strip()
    if mode not in ("serve", "daemon"):
        return {
            "alive": False,
            "reason": "remote_scheduler_http_only",
            "age_sec": age_sec,
            "heartbeat": parsed,
        }
    raw_poll = parsed.get("poll_sec")
    try:
        poll_val = float(raw_poll) if (raw_poll is not None and not isinstance(raw_poll, bool)) else 5.0
        if not math.isfinite(poll_val) or poll_val <= 0.0:
            poll_val = 5.0
    except (TypeError, ValueError):
        poll_val = 5.0
    eff_max = float(max_stale_sec) if max_stale_sec is not None else max(30.0, 3.0 * poll_val)
    if age_sec > eff_max:
        return {
            "alive": False,
            "reason": "remote_scheduler_stale",
            "age_sec": age_sec,
            "heartbeat": parsed,
        }
    return {
        "alive": True,
        "reason": "ok",
        "age_sec": age_sec,
        "heartbeat": parsed,
    }


def _safe_active_goals_count(store: KapiStore) -> int:
    try:
        return len(store.list_goals(phase="active"))
    except Exception:
        return 0


def is_daemon_lock_held(db_path: Path) -> bool:
    """Non-blocking probe returning True when another live scheduler holds DaemonLock for db_path."""
    lock_path = Path(db_path).resolve().parent / f"{Path(db_path).resolve().stem}.daemon.lock"
    if not lock_path.exists():
        return False
    fd = os.open(str(lock_path), os.O_RDWR)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


class SchedulerHeartbeat:
    """Background heartbeat refresher keeping scheduler liveness fresh during long synchronous worker runs."""

    def __init__(
        self,
        store: KapiStore,
        *,
        mode: str = "serve",
        poll_sec: float = 5.0,
    ) -> None:
        self.store = store
        self.mode = mode
        self.poll_sec = float(poll_sec)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def beat_once(self) -> None:
        try:
            write_scheduler_heartbeat(
                self.store.db_path,
                mode=self.mode,
                poll_sec=self.poll_sec,
                active_goals=_safe_active_goals_count(self.store),
            )
        except OSError:
            pass

    def __enter__(self) -> SchedulerHeartbeat:
        self.beat_once()
        interval = max(1.0, min(5.0, self.poll_sec))

        def _loop() -> None:
            while not self._stop.wait(interval):
                self.beat_once()

        self._thread = threading.Thread(target=_loop, name=f"kapi-hb-{self.mode}", daemon=True)
        self._thread.start()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self._stop.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        clear_scheduler_heartbeat(self.store.db_path)


def run_always_on_server(
    store: KapiStore,
    *,
    bind: str = "127.0.0.1",
    port: int = 8765,
    token: str,
    allow_unsafe_bind: bool = False,
    max_remote_budget_bump_usd: float = _control_plane.DEFAULT_MAX_REMOTE_BUDGET_BUMP_USD,
    run_scheduler: bool = True,
    http_only: bool | None = None,
    goal_id: str | None = None,
    poll_sec: float = 5.0,
    max_goal_workers: int = 4,
    use_async_scheduler: bool = True,
    notify_config: _notifications.NotifyConfig | None = None,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
    on_failure: Callable[[dict[str, Any]], None] | None = None,
    on_ready: Callable[[str, int], None] | None = None,
) -> None:
    """Run unified single-instance always-on Kapi daemon + authenticated mobile Control Plane."""
    effective_run_scheduler = run_scheduler if http_only is None else (not bool(http_only))
    if not effective_run_scheduler:
        server = _control_plane.make_control_plane_server(
            store,
            host=bind,
            port=port,
            token=token,
            allow_unsafe_bind=allow_unsafe_bind,
            max_remote_budget_bump_usd=max_remote_budget_bump_usd,
        )
        wrote_http_only_hb = False
        try:
            if not is_daemon_lock_held(store.db_path):
                write_scheduler_heartbeat(
                    store.db_path,
                    mode="http_only",
                    poll_sec=poll_sec,
                    active_goals=_safe_active_goals_count(store),
                )
                wrote_http_only_hb = True
            actual_host, actual_port = server.server_address[0], int(server.server_address[1])
            if on_ready is not None:
                on_ready(str(actual_host), actual_port)
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            if wrote_http_only_hb and not is_daemon_lock_held(store.db_path):
                clear_scheduler_heartbeat(store.db_path)
            server.server_close()
        return

    # Acquire DaemonLock BEFORE binding HTTP socket so duplicate daemons fail fast without leaking ports!
    with DaemonLock(store.db_path), SchedulerHeartbeat(store, mode="serve", poll_sec=poll_sec) as hb:
        def _wrapped_on_progress(event: dict[str, Any]) -> None:
            hb.beat_once()
            if on_progress is not None:
                on_progress(event)

        def _wrapped_sleep(sec: float) -> None:
            hb.beat_once()
            time.sleep(sec)

        server = None
        http_thread = None
        try:
            server = _control_plane.make_control_plane_server(
                store,
                host=bind,
                port=port,
                token=token,
                allow_unsafe_bind=allow_unsafe_bind,
                max_remote_budget_bump_usd=max_remote_budget_bump_usd,
            )
            http_thread = threading.Thread(target=server.serve_forever, name="kapi-control-plane", daemon=True)
            actual_host, actual_port = server.server_address[0], int(server.server_address[1])
            if on_ready is not None:
                on_ready(str(actual_host), actual_port)
            http_thread.start()
            _daemon.run_daemon(
                store,
                goal_id=goal_id,
                poll_sec=poll_sec,
                use_worktree=True,
                sleep_fn=_wrapped_sleep,
                on_failure=on_failure,
                on_progress=_wrapped_on_progress,
                notify_config=notify_config,
                use_async_scheduler=bool(use_async_scheduler),
                max_goal_workers=max(1, int(max_goal_workers)),
            )
        except KeyboardInterrupt:
            pass
        finally:
            if server is not None:
                if http_thread is not None and http_thread.is_alive():
                    server.shutdown()
                server.server_close()
                if http_thread is not None and http_thread.is_alive():
                    http_thread.join(timeout=3.0)
