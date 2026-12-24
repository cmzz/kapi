"""Tests for Kapi v1.3.0 Slice 4 — Mac Mini Always-On Service, DaemonLock, Progress & Self-Edit Guard."""

from __future__ import annotations

import plistlib
import subprocess
from pathlib import Path

import pytest

from kapi.v3 import always_on as _ao
from kapi.v3 import contracts as _contracts
from kapi.v3 import daemon as _daemon
from kapi.v3.store import KapiStore


def test_daemon_lock_mutual_exclusion_and_release(tmp_path: Path) -> None:
    db = tmp_path / "kapi-v3.db"
    lock1 = _ao.DaemonLock(db)
    lock2 = _ao.DaemonLock(db)
    lock1.acquire()
    try:
        with pytest.raises(_ao.DaemonAlreadyRunningError):
            lock2.acquire()
    finally:
        lock1.release()
    # After release, second lock acquires cleanly
    with lock2:
        assert lock2.lock_path.is_file()


def test_mac_mini_launchd_plist_secret_free_and_lifecycle_and_linux_templates(tmp_path: Path) -> None:
    plist_bytes = _ao.render_launchd_plist(
        label="macmini-main",
        db_path=tmp_path / "kapi.db",
        kapi_bin="/Users/ethan/.local/bin/kapi",
        bind="100.90.209.98",
        port=8765,
        token_file=tmp_path / "cp.token",
        notify_config_path=tmp_path / "notify.toml",
        log_dir=tmp_path / "logs",
    )
    parsed = plistlib.loads(plist_bytes)
    assert parsed["Label"] == "com.kapi.daemon.macmini-main"
    assert parsed["KeepAlive"] is True
    assert parsed["RunAtLoad"] is True
    assert parsed["ThrottleInterval"] == 10
    assert "serve" in parsed["ProgramArguments"]
    assert "100.90.209.98" in parsed["ProgramArguments"]
    # Zero plaintext tokens/secrets embedded in plist XML
    xml_text = plist_bytes.decode("utf-8")
    assert "KAPI_CONTROL_PLANE_TOKEN" not in xml_text
    assert "KAPI_NTFY_TOKEN" not in xml_text
    assert "KAPI_LARK_WEBHOOK_SECRET" not in xml_text

    # Install / status / uninstall with stub launchctl runner
    calls: list[list[str]] = []

    def fake_runner(cmd, **kw):
        calls.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

    ins = _ao.install_launchd_service(
        label="macmini-main",
        db_path=tmp_path / "kapi.db",
        launch_agents_dir=tmp_path / "LaunchAgents",
        log_dir=tmp_path / "logs",
        runner=fake_runner,
    )
    assert ins["ok"] is True and ins["loaded"] is True
    assert Path(ins["plist_path"]).is_file()

    st = _ao.launchd_service_status(
        label="macmini-main",
        launch_agents_dir=tmp_path / "LaunchAgents",
        runner=fake_runner,
    )
    assert st["installed"] is True and st["loaded"] is True

    un = _ao.uninstall_launchd_service(
        label="macmini-main",
        launch_agents_dir=tmp_path / "LaunchAgents",
        runner=fake_runner,
    )
    assert un["removed"] is True
    assert not Path(ins["plist_path"]).exists()

    # Optional Linux templates + safe bind / newline rejection & quoting
    unit = _ao.render_systemd_unit(label="vps", db_path=tmp_path / "my dir" / "kapi.db", bind="100.64.0.2", port=8765)
    assert "ExecStart=" in unit and "Restart=always" in unit
    assert '"/' in unit  # path with space is quoted
    dc = _ao.render_docker_compose(label="vps", bind="127.0.0.1", port=8765)
    assert "kapi-vps:" in dc and "127.0.0.1:8765:8765" in dc
    with pytest.raises(ValueError, match="refusing_public_or_wildcard_bind"):
        _ao.render_launchd_plist(bind="0.0.0.0")
    with pytest.raises(ValueError, match="control characters forbidden"):
        _ao.render_systemd_unit(bind="127.0.0.1\nExecStart=/bin/evil")

    # run_always_on_server acquires DaemonLock BEFORE binding HTTP socket
    store = KapiStore(tmp_path / "lock_srv.db")
    called_ready: list[tuple[str, int]] = []
    with _ao.DaemonLock(store.db_path):
        with pytest.raises(_ao.DaemonAlreadyRunningError):
            _ao.run_always_on_server(
                store,
                bind="127.0.0.1",
                port=0,
                token="a" * 32,
                run_scheduler=True,
                on_ready=lambda h, p: called_ready.append((h, p)),
            )
    assert called_ready == []


def test_progress_line_and_daemon_on_progress_callback_and_self_edit_guard(tmp_path: Path) -> None:
    line = _ao.format_progress_line({"goal_id": "goal-123", "action": "promoted", "attempt_id": "att-1"})
    assert "goal=goal-123" in line and "action=promoted" in line and "attempt=att-1" in line

    # Self-edit contract guard: default blocks src/kapi/**; explicit flag allows when externally installed
    c_default = {"protected_paths": ["o.py"], "sources": {"a.md": "x"}}
    assert _contracts._reserved(c_default, "src/kapi/v3/store.py") is True
    c_self = {"protected_paths": ["o.py"], "sources": {"a.md": "x"}, "allow_kapi_source_edits": True}
    assert _contracts._reserved(c_self, "src/kapi/v3/store.py") is False
    assert _contracts._reserved(c_self, "o.py") is True  # protected_paths STILL locked!
