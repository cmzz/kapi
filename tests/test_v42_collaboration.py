"""All hosts are local and controlled. No model or project access."""

import asyncio
import hashlib
import json
import sqlite3
import subprocess
from contextlib import closing
from dataclasses import replace
from types import SimpleNamespace

import pytest

from kapi.cli import main
from kapi.v3 import cli_events, collab_local as local, collaboration as collab, router
from kapi.v3.contracts import digest


def mandate(**overrides):
    return replace(
        collab.Mandate(
            "request",
            "inner",
            "parse",
            "stream",
            collab.ARMS,
            2,
            1,
            0,
            hashlib.sha256(local.DEFAULT).hexdigest(),
            local.PROFILE,
            local.JUDGE,
        ),
        **overrides,
    )


def run(plan, factory=local.LocalHost, *, judge=local.judge, cancelled=lambda: False):
    return asyncio.run(
        collab.execute(plan, digest(plan.preview()), local.DEFAULT, factory, judge, cancelled)
    )


def test_real_deliveries_and_raw_relay_match():
    report = run(mandate())
    assert report["state"] == "complete" and report["comparable"]
    assert report["quality_passes"] == 3 and not report["efficiency_proven"]
    assert not report["acceptance_granted"]
    solo, relay, direct = report["arms"]
    assert [r["observed"] for r in report["arms"]] == list(collab.ARMS)
    assert solo["events"] == []
    assert solo["candidate_sha256"] == relay["candidate_sha256"] == direct["candidate_sha256"]
    assert len({e["sha256"] for e in direct["events"][:4]}) == 4
    for route, arm in (("lead", relay), ("direct", direct)):
        assert len(arm["events"]) == 6
        assert [e["via"] for e in arm["events"][:4]] == [route] * 4
        assert [e["reply_to"] for e in arm["events"]] == [0, 1, 2, 3, 4, 4]
        assert arm["metered"] and arm["stopped"] and arm["cost_usd"] == 0
        assert arm["wall_sec"] > 0
    assert [e["sha256"] for e in direct["events"]] == [e["sha256"] for e in relay["events"]]


def test_one_shot_reports_do_not_establish_swarm_or_sign_off():
    r = run(mandate(level="outer", modes=("subagents",)), judge=lambda *_: False)
    assert r["arms"][0]["observed"] == "subagents"
    assert r["arms"][0]["quality_passed"] is False
    assert not r["acceptance_granted"]
    audit = collab.Audit(mandate(), "swarm", lambda: None)
    assert audit.observed() == "unknown"
    for role in ("reducer", "tracer"):
        audit.deliver(role, "lead", "report", b"ok", reply_to=0)
    assert audit.observed() == "subagents"


def test_chain_enforces_direction_limits_scope_and_forwarding():
    audit = collab.Audit(mandate(), "swarm", lambda: None)
    with pytest.raises(collab.Halt, match="scope"):
        audit.deliver("reviewer", "tracer", "sample", b"x", reply_to=0)
    with pytest.raises(collab.Halt, match="exchange"):
        audit.deliver("tracer", "reducer", "sample", b"x", reply_to=0)
    for idx, kind in enumerate(("sample", "trace", "correction", "recheck")):
        src, dst = ("tracer", "reducer") if idx % 2 else ("reducer", "tracer")
        audit.deliver(src, dst, kind, kind.encode(), reply_to=idx)
    with pytest.raises(collab.Halt, match="round_limit"):
        audit.deliver("reducer", "tracer", "correction", b"x", reply_to=4)
    relay = collab.Audit(mandate(), "relay", lambda: None)
    with pytest.raises(collab.Halt, match="channel"):
        relay.deliver("reducer", "tracer", "sample", b"x", reply_to=0, relayed=b"y")


@pytest.mark.parametrize(
    "invalid",
    [
        {"budget_usd": float("nan")},
        {"timeout_sec": 0},
        {"rounds": 1},
        {"rounds": 9},
        {"task": ""},
        {"scope": "../"},
        {"modes": ("solo", "solo")},
    ],
)
def test_invalid_authorizations(invalid):
    with pytest.raises(ValueError):
        mandate(**invalid).preview()


def test_reject_unverified_controls_and_model_drift_before_any_work():
    with pytest.raises(ValueError, match="unverified"):
        run(mandate(profile=replace(local.PROFILE, controls=("read_only",))), pytest.fail)
    with pytest.raises(ValueError, match="profile_changed"):
        run(mandate(profile=replace(local.PROFILE, model="different")))
    with pytest.raises(ValueError, match="unverified"):
        run(mandate(profile=replace(local.PROFILE, ceiling_usd=0.01)), pytest.fail)


@pytest.mark.parametrize("problem", ("stop", "bill", "drift", "overrun", "unseen"))
def test_uncertain_host_blocks_approval_and_preserves_cost(problem):
    class Host(local.LocalHost):
        profile = replace(local.PROFILE, ceiling_usd=1)

        async def stop(self):
            rows = await super().stop()
            if problem == "unseen":
                return {}
            rows["reducer"] = collab.Receipt(
                "other" if problem == "drift" else self.profile.model,
                problem != "stop",
                None if problem == "bill" else 2 if problem == "overrun" else 0.25,
                True,
            )
            return rows

    plan = mandate(modes=("swarm",), profile=Host.profile, budget_usd=1)
    report = run(plan, Host, judge=lambda *_: pytest.fail())
    arm = report["arms"][0]
    assert not arm["candidate_sha256"] and arm["quality_passed"] is None
    assert report["state"] == ("stopped" if problem == "drift" else "needs_review")
    if problem in ("bill", "unseen"):
        assert arm["cost_usd"] is None and arm["accounted_usd"] == 1
    if problem == "overrun":
        assert report["accounted_usd"] == 2


@pytest.mark.parametrize("cancel", (False, True))
def test_cancel_and_timeout_join_children_before_returning(cancel):
    done = []

    class Host(local.LocalHost):
        async def investigate(self, mode, data, audit):
            self.roles = collab.members(mode)
            try:
                await asyncio.sleep(20)
            finally:
                done.append("child")

        async def stop(self):
            done.append("stop")
            return await super().stop()

    def cancelled():
        return cancel and bool(host.roles)

    host = Host()
    r = run(mandate(timeout_sec=0.15), lambda: host, cancelled=cancelled)
    assert done == ["child", "stop"]
    assert len(r["arms"]) == 1
    assert r["arms"][0]["error"] == ("cancelled" if cancel else "timeout")
    assert r["arms"][0]["stopped"]


@pytest.mark.parametrize("cancel", (False, True))
def test_stop_releases_an_investigation_waiting_for_remote_shutdown(cancel):
    events = []
    released = asyncio.Event()

    class Host(local.LocalHost):
        async def investigate(self, mode, data, audit):
            self.roles = collab.members(mode)
            try:
                await asyncio.sleep(20)
            finally:
                # Joining first would deadlock until the remote request expires.
                await asyncio.wait_for(released.wait(), timeout=0.5)
                events.append("joined")

        async def stop(self):
            events.append("stop")
            released.set()
            return await super().stop()

    host = Host()
    report = run(
        mandate(timeout_sec=0.2),
        lambda: host,
        cancelled=lambda: cancel and bool(host.roles),
        judge=lambda *_: pytest.fail(),
    )
    assert events == ["stop", "joined"]
    (arm,) = report["arms"]
    assert arm["error"] == ("cancelled" if cancel else "timeout")
    assert arm["stopped"] and report["state"] == "stopped"


@pytest.mark.parametrize("stuck", ("investigation", "stop"))
def test_unconfirmed_shutdown_is_bounded_and_retains_the_ceiling(stuck):
    released = asyncio.Event()
    stops = []

    class Host(local.LocalHost):
        profile = replace(local.PROFILE, ceiling_usd=1)

        async def investigate(self, mode, data, audit):
            if stuck == "investigation":
                try:
                    await asyncio.sleep(20)
                finally:
                    await released.wait()
            return await super().investigate(mode, data, audit)

        async def stop(self):
            stops.append(True)
            if stuck == "stop":
                try:
                    await released.wait()
                except asyncio.CancelledError:
                    await released.wait()
            return {"lead": collab.Receipt(self.profile.model, True, 0.25, True)}

    async def exercise():
        plan = mandate(timeout_sec=0.15, profile=Host.profile, budget_usd=3)
        task = asyncio.create_task(
            collab.execute(
                plan, digest(plan.preview()), local.DEFAULT, Host, lambda *_: pytest.fail(), lambda: False,
            )
        )
        try:
            # The supervisor must publish the unresolved bill before the host recovers.
            done, _ = await asyncio.wait({task}, timeout=0.6)
            assert task in done
            return task.result()
        finally:
            released.set()
            await asyncio.gather(task, return_exceptions=True)

    report = asyncio.run(exercise())
    assert stops == [True]
    (arm,) = report["arms"]
    assert report["state"] == "needs_review" and report["accounted_usd"] == 1
    assert not arm["stopped"] and not arm["candidate_sha256"] and arm["quality_passed"] is None
    assert arm["member_usd"]["lead"] == (0.25 if stuck == "investigation" else None)


@pytest.mark.parametrize("cancel_task", (True, False))
def test_cancellation_during_stop_keeps_receipts_and_skips_judgement(cancel_task):
    stopping = asyncio.Event()
    released = asyncio.Event()

    class Host(local.LocalHost):
        async def stop(self):
            stopping.set()
            await released.wait()
            return await super().stop()

    async def exercise():
        plan = mandate()
        task = asyncio.create_task(
            collab.execute(
                plan, digest(plan.preview()), local.DEFAULT, Host, lambda *_: pytest.fail(),
                lambda: not cancel_task and stopping.is_set(),
            )
        )
        await asyncio.wait_for(stopping.wait(), timeout=1)
        if cancel_task:
            task.cancel()
        released.set()
        return await task

    report = asyncio.run(exercise())
    (arm,) = report["arms"]
    assert arm["error"] == "cancelled" and arm["stopped"] and arm["metered"]
    assert arm["quality_passed"] is None and not arm["candidate_sha256"]


def test_elapsed_deadline_still_requests_stop_and_rejects_late_deliveries(monkeypatch):
    now = 0
    stops = []
    monkeypatch.setattr(collab, "time", SimpleNamespace(monotonic=lambda: now))

    class Host(local.LocalHost):
        async def investigate(self, mode, data, audit):
            nonlocal now
            self.audit = audit
            self.roles = collab.members(mode)
            now = 2  # Simulate a delayed wakeup beyond the entire arm deadline.
            return b"late"

        async def stop(self):
            stops.append(True)
            return await super().stop()

    host = Host()
    report = run(mandate(modes=("subagents",)), lambda: host, judge=lambda *_: pytest.fail())
    (arm,) = report["arms"]
    assert stops == [True] and arm["error"] == "timeout"
    with pytest.raises(collab.Halt, match="closed"):
        host.audit.deliver("reducer", "lead", "report", b"late", reply_to=0)
    assert not arm["events"]


@pytest.fixture
def cli(tmp_path, capsys):
    db = tmp_path / "trials.db"

    def invoke(*args, error=False):
        command = ["collaboration", "--db", str(db), *args]
        if error:
            with pytest.raises(SystemExit):
                main(command)
        else:
            main(command)
        result = json.loads(capsys.readouterr().out)
        assert result["ok"] != error
        return result

    return invoke, db


ARGS = ["--request-id", "r1", "--level", "inner", "--task", "stream-1", "--scope", "parser"]


def test_cli_preview_content_binding_replay_and_no_raw_samples(cli, tmp_path, monkeypatch):
    call, db = cli
    sample = tmp_path / "case.json"
    data = '{"chunks":["first","secret-tagx","yrest"],"delimiter":"xy"}'
    sample.write_text(data)
    args = ["compare", *ARGS, "--worker", "local-probe", "--input", str(sample)]
    token = call(*args, "--preview")["digest"]
    assert not db.exists()
    sample.write_text(data + " ")
    call(*args, "--expect-digest", token, error=True)
    call(*args, "--timeout-sec", "10", "--expect-digest", token, error=True)
    assert not db.exists()
    sample.write_text(data)
    result = call(*args, "--expect-digest", token)
    assert result["report"]["quality_passes"] == 3
    assert "secret-tag" not in json.dumps(result) and b"secret-tag" not in db.read_bytes()
    monkeypatch.setattr(local.LocalHost, "investigate", lambda *_: pytest.fail())
    assert call(*args, "--expect-digest", token)["replayed"]
    assert call("show", "--request-id", "r1") == result
    assert call("cancel", "--request-id", "r1") == result
    args += ["--timeout-sec", "10"]
    new = call(*args, "--preview")["digest"]
    assert "conflict" in call(*args, "--expect-digest", new, error=True)["message"]
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("UPDATE collaboration_trials SET report=NULL")
    assert call("cancel", "--request-id", "r1")["report"]["state"] == "cancel_requested"
    assert call(*args[:-2], "--expect-digest", token)["replayed"]


@pytest.mark.parametrize("worker", ("codex", "agy"))
def test_native_readiness_cannot_authorize_a_team(cli, worker, monkeypatch):
    call, db = cli
    monkeypatch.setattr(router, "_probe", lambda *_: pytest.fail())
    args = ["run", *ARGS, "--worker", worker, "--mode", "swarm"]
    preview = call(*args, "--preview")
    assert not preview["preview"]["eligible"]
    assert "stop_all" in preview["preview"]["missing"]
    call(*args, "--expect-digest", preview["digest"], error=True)
    assert not db.exists()


def test_codex_children_do_not_establish_billing_or_swarm(cli, tmp_path):
    stream = [
        {
            "type": "item.completed",
            "item": {
                "type": "collab_tool_call",
                "tool": "spawn_agent",
                "status": "completed",
                "receiver_thread_ids": ["a", "b"],
            },
        },
        {"type": "turn.completed", "total_cost_usd": 0.06},
    ]
    raw = json.dumps(stream)
    file = tmp_path / "events.json"
    file.write_text(raw)
    result = cli[0]("capabilities", "--worker", "codex", "--events", str(file))
    assert result["observed"] == "subagents" and result["children"] == 2
    assert not result["complete_metering"] and result["stopped"] is None

    def runner(cmd, **_):
        return subprocess.CompletedProcess(cmd, 0, raw)

    def dispatch(cap):
        return router.dispatch_profile(
            router.resolve_profile("codex"), prompt="x", cwd=tmp_path, runner=runner, max_budget_usd=cap
        )

    assert dispatch(1).actual_usd is None
    over = dispatch(0.05)
    assert not over.ok and over.actual_usd == 0.06


def test_agy_board_and_nested_result_preserve_output_but_not_swarm():
    usage = {"input_tokens": 19, "output_tokens": 5}
    logs = [
        {"type": "tool_call", "name": "read_board", "usage": {"input_tokens": 9999}},
        {"type": "result", "result": {"status": "SUCCESS", "response": "ok", "usage": usage}},
    ]
    reply = cli_events.decode("agy", json.dumps(logs))
    assert reply.board_seen and reply.delegation_seen and reply.output == "ok"
    assert len(reply.billing) == 1 and reply.billing[0]["usage"] == usage
    logs[-1]["result"]["status"] = "CANCELLED"
    assert cli_events.decode("agy", json.dumps(logs)).failure


def test_binding_covers_ledger_and_total_ceiling(cli, tmp_path, capsys):
    call, _ = cli
    args = ["compare", *ARGS, "--worker", "local-probe"]
    token = call(*args, "--preview")["digest"]
    other = tmp_path / "other.db"
    with pytest.raises(SystemExit):
        main(["collaboration", "--db", str(other), *args, "--expect-digest", token])
    assert "authorization_changed" in capsys.readouterr().out
    assert not other.exists()
    preview = mandate(profile=replace(local.PROFILE, ceiling_usd=1), budget_usd=2).preview()
    assert preview["total_ceiling_usd"] == 3 and not preview["eligible"]


def test_scope_ambiguity_and_failed_reproduction_do_not_issue_diagnoses(cli, tmp_path):
    call, _ = cli
    file = tmp_path / "no-bug.json"
    file.write_text('{"chunks":["xyz","xyz"],"delimiter":"xy"}')
    args = ["run", *ARGS, "--input", str(file), "--worker", "local-probe", "--mode", "swarm"]
    result = call(*args, "--expect-digest", call(*args, "--preview")["digest"])
    arm = result["report"]["arms"][0]
    assert arm["error"] == "no_reproduction" and arm["quality_passed"] is None
    assert arm["stopped"] and "boundary" not in arm


def test_cancellation_during_judge_fences_result(cli, monkeypatch):
    call, db = cli
    args = ["run", *ARGS, "--worker", "local-probe", "--mode", "swarm"]
    key = call(*args, "--preview")["digest"]

    def revoke(*_):
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute("UPDATE collaboration_trials SET cancel=1")
        return True

    monkeypatch.setattr(local, "judge", revoke)
    result = call(*args, "--expect-digest", key)
    arm = result["report"]["arms"][0]
    assert arm["error"] == "cancelled" and arm["quality_passed"] is None
    assert "boundary" not in arm and not arm["candidate_sha256"]
