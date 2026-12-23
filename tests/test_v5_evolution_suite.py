import json

import pytest

from kapi.v3 import evolution_suite as suite
from kapi.v3.evolution_metrics import ARMS


@pytest.fixture
def frozen(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    root = tmp_path / "private"
    root.mkdir()
    spec = dict(config="detector-v1", max_micros=20, timeout_ms=50,
                artifacts={a: f"revision-{i}" for i, a in enumerate(ARMS)},
                cases={"case-redacted": True, "case-hidden": False})
    (root / "suite.json").write_text(json.dumps(spec))
    (root / "tasks.json").write_text(json.dumps({
        "case-redacted": "example one", "case-hidden": "example two"}))
    plan = suite.preview(root, project)
    return root, project, plan["seal"], plan["run"]


def observations(frozen):
    return [dict(event=f"private-{i}", request=t["request"], artifact=t["artifact"], config=t["config"],
                 answer=t["task"] == "example one", errors=0, cost_micros=3, ms=12)
            for i,t in enumerate(suite.tickets(*frozen))]


def answers(rows):
    return [dict(request=row["request"], answer=row["answer"]) for row in rows]


def test_external_arms_bind_tickets_without_disclosing_labels(frozen):
    root, project, pin, run = frozen
    another = suite.preview(root, project)
    assert another.pop("run") != run
    assert another == dict(seal=pin, requests=8, ceiling_micros=80)
    items = suite.tickets(*frozen)
    assert len({t["request"] for t in items}) == 8
    assert all(set(t) == {"request", "task", "artifact", "config", "timeout_ms"} for t in items)
    assert items[1]["artifact"] == items[4]["artifact"]
    assert "case-hidden" not in json.dumps(items)
    rows = observations(frozen)
    rows[-1].update(answer=None, cost_micros=18)
    report = suite.report(*frozen, answers(rows), measurements=rows[::-1])
    assert report["mode"] == "diagnostic" and report["seal"] == pin
    assert report["arms"]["previous"]["correct"] == 2
    assert report["arms"]["none"]["regressions"] == 1
    assert report["arms"]["none"]["over_budget"]
    assert all(s not in json.dumps(report) for s in
               ("case-hidden", "example one", "revision-0", rows[0]["request"], run, "private-0"))


@pytest.mark.parametrize("field", ["request", "config", "artifact", "arm", "case"])
def test_no_relabelling_or_replay(frozen, field):
    rows = observations(frozen)
    rows[0][field] = rows[1]["request"] if field == "request" else "substitution"
    with pytest.raises(ValueError):
        suite.report(*frozen, answers(rows), measurements=rows)


@pytest.mark.parametrize("name", ["tasks.json", "suite.json"])
def test_recheck_drift_before_dispatch_and_scoring(frozen, name):
    root, project, pin, run = frozen
    rows = observations(frozen)
    file = root / name
    file.write_text(file.read_text().replace("one", "other").replace("detector-v1", "detector-v2"))
    with pytest.raises(ValueError):
        suite.tickets(*frozen)
    with pytest.raises(ValueError):
        suite.report(*frozen, answers(rows), measurements=rows)
    with pytest.raises(ValueError):
        suite.report(root, project, suite.preview(root, project)["seal"], run, answers(rows), measurements=rows)


def test_reject_nested_aliased_or_duplicate_input(frozen):
    root, project, pin, run = frozen
    with pytest.raises(ValueError):
        suite.preview(root, root)
    alias = project / "alias"
    alias.symlink_to(root, target_is_directory=True)
    with pytest.raises(ValueError):
        suite.preview(alias, project)
    file = root / "tasks.json"
    file.write_text('{"dup":"a", "dup":"b"}')
    with pytest.raises(ValueError, match="duplicate"):
        suite.preview(root, project)
    file.rename(project / "tasks.json")
    file.symlink_to(project / "tasks.json")
    with pytest.raises(ValueError, match="invalid_suite_file"):
        suite.preview(root, project)


def test_same_suite_distinct_runs_and_offline_replay(frozen):
    root, project, pin, _ = frozen
    fresh = (root, project, pin, suite.preview(root, project)["run"])
    a, b = observations(frozen), observations(fresh)
    assert observations(frozen) == a
    assert not {r["request"] for r in a} & {r["request"] for r in b}
    for replies, meter in [(a, a), (a, b), (b, a)]:
        with pytest.raises(ValueError):
            suite.report(*fresh, answers(replies), measurements=meter)
    assert suite.report(*fresh, answers(b), measurements=b) == suite.report(
        *frozen, answers(a), measurements=a)


@pytest.mark.parametrize("bad", [None, "", "0"*31, "x"*32, True])
def test_requires_valid_run(frozen, bad):
    with pytest.raises(ValueError, match="invalid_run"):
        suite.tickets(*frozen[:-1], bad)


@pytest.mark.parametrize("field", ["cost_micros", "ms", "artifact", "case", "config", "event"])
def test_worker_cannot_self_report_measurements(frozen, field):
    rows = observations(frozen)
    replies = answers(rows)
    replies[0][field] = rows[0].get(field, "a")
    with pytest.raises(ValueError, match="invalid_receipt"):
        suite.report(*frozen, replies, measurements=rows)


@pytest.mark.parametrize("bad", ["missing", "event", "request", "answer", "numeric", "extra", "cost"])
def test_unpaired_collector_evidence_is_incomplete(frozen, bad):
    rows = observations(frozen)
    replies = answers(rows)
    if bad == "missing":
        rows.pop()
    elif bad in ("event", "request"):
        rows[0][bad] = rows[1][bad]
    elif bad == "answer":
        rows[0]["answer"] = not replies[0]["answer"]
    elif bad == "numeric":
        rows[0]["answer"] = int(replies[0]["answer"])
    elif bad == "extra":
        rows[0]["case"] = "forced"
    else:
        del rows[0]["cost_micros"]
    with pytest.raises(ValueError):
        suite.report(*frozen, replies, measurements=rows)


def _record_at(db, frozen, rows):
    from kapi.v3.store import KapiStore
    return suite.record_diagnostic(KapiStore(db), *frozen, answers(rows), measurements=rows)


def test_record_is_atomic_across_processes_and_retains_no_raw_records(frozen, tmp_path):
    import multiprocessing
    import sqlite3
    from concurrent.futures import ProcessPoolExecutor

    db = tmp_path / "diagnostics.db"
    rows = observations(frozen)
    with ProcessPoolExecutor(max_workers=2, mp_context=multiprocessing.get_context("spawn")) as pool:
        left = pool.submit(_record_at, db, frozen, rows)
        right = pool.submit(_record_at, db, frozen, rows[::-1])
        results = [job.result(timeout=30) for job in (left, right)]
    assert sorted(r.pop("recorded_now") for r in results) == [False, True]
    assert results[0] == results[1] == suite.report(*frozen, answers(rows), measurements=rows)
    assert not _record_at(db, frozen, rows)["recorded_now"]
    conn = sqlite3.connect(db)
    try:
        rounds = conn.execute("SELECT * FROM diagnostic_rounds").fetchall()
        events = conn.execute("SELECT * FROM diagnostic_events").fetchall()
    finally:
        conn.close()
    assert len(rounds) == 1 and len(events) == 8
    assert all(len(k) == 64 for pair in rounds + events for k in pair)
    assert all(event[1] == rounds[0][0] for event in events)
    assert all(item not in str(rounds + events) for item in
               (rows[0]["event"], rows[0]["request"], frozen[3], "example one"))


@pytest.mark.parametrize("field,change", [("ms", 18), ("cost_micros", 10), ("event","rebound"),
                                           ("errors", 2), ("answer", None)])
def test_same_round_cannot_be_rewritten(frozen, tmp_path, field, change):
    db = tmp_path / "evaluator.db"
    rows = observations(frozen)
    assert _record_at(db, frozen, rows)["recorded_now"]
    modified = [dict(rows[0], **{field: change}), *rows[1:]]
    with pytest.raises(ValueError, match="conflicting_diagnostic_round"):
        _record_at(db, frozen, modified)
    assert not _record_at(db, frozen, rows)["recorded_now"]


def test_cross_round_event_conflict_rolls_back_every_insert(frozen, tmp_path):
    db = tmp_path / "evaluator.db"
    rows = observations(frozen)
    with pytest.raises(ValueError, match="incomplete_matrix"):
        _record_at(db, frozen, rows[:-1])
    assert _record_at(db, frozen, rows)["recorded_now"]
    second = (*frozen[:3], suite.preview(*frozen[:2])["run"])
    fresh = [dict(row, event="fresh-" + row["event"]) for row in observations(second)]
    bad = [*fresh[:-1], dict(fresh[-1], event=rows[0]["event"])]
    with pytest.raises(ValueError, match="diagnostic_event_reused"):
        _record_at(db, second, bad)
    assert _record_at(db, second, fresh)["recorded_now"]
    assert not _record_at(db, frozen, rows)["recorded_now"]


def _sources(rows):
    records, charges = {}, {}
    for i, row in enumerate(rows):
        record = row.copy()
        cost = record.pop("cost_micros")
        records[row["request"]] = record
        charges[row["request"]] = dict(
            request=row["request"], event=row["event"], final=True, currency="USD",
            charge_id=f"invoice-private-{i}", cost_micros=cost)
    return records, charges


def _meter(db, frozen, rows, records, charges):
    from kapi.v3.store import KapiStore
    return suite.record_metered_diagnostic(
        KapiStore(db), *frozen, answers(rows), read_execution=records.get, read_charge=charges.get)


def test_independent_final_charge_and_timeout_replay(frozen, tmp_path):
    db = tmp_path / "meter.db"
    rows = observations(frozen)
    rows[0].update(answer=None, cost_micros=0)
    records, charges = _sources(rows)
    charges[rows[0]["request"]]["cost_micros"] = 29
    first = _meter(db, frozen, rows, records, charges)
    assert first["mode"] == "diagnostic" and first["recorded_now"]
    assert sum(a["cost_micros"] for a in first["arms"].values()) == 50
    assert sum(a["timeouts"] for a in first["arms"].values()) == 1
    assert not _meter(db, frozen, rows[::-1], records, charges)["recorded_now"]
    assert b"invoice-private" not in db.read_bytes()
    assert "invoice-private" not in json.dumps(first)
    rows[0]["cost_micros"] = 29
    with pytest.raises(ValueError, match="conflicting_diagnostic_round"):
        _record_at(db, frozen, rows)
    charges[rows[0]["request"]]["charge_id"] = "substitute"
    with pytest.raises(ValueError, match="conflicting_diagnostic_round"):
        _meter(db, frozen, rows, records, charges)


@pytest.mark.parametrize("field,value", [
    ("request", "other"), ("event", "other"), ("currency", "EUR"), ("final", 1),
    ("final", False), ("cost_micros", True), ("cost_micros", None), ("cost_micros", -1),
    ("charge_id", ""), ("charge_id", "invoice-private-1"), ("extra", True),
])
def test_unconfirmed_or_mismatched_charge_never_counts(frozen, tmp_path, field, value):
    rows = observations(frozen)
    records, charges = _sources(rows)
    charges[rows[0]["request"]][field] = value
    with pytest.raises(ValueError):
        _meter(tmp_path/"db", frozen, rows, records, charges)
    assert _meter(tmp_path/"db", frozen, rows, *_sources(rows))["recorded_now"]


@pytest.mark.parametrize("field", ["config", "artifact", "request", "cost_micros"])
def test_execution_cannot_choose_billing_or_relabel(frozen, tmp_path, field):
    rows = observations(frozen)
    records, charges = _sources(rows)
    records[rows[0]["request"]][field] = "other"
    with pytest.raises(ValueError, match="invalid_execution_record"):
        _meter(tmp_path/"db", frozen, rows, records, charges)


def test_unplanned_receipts_cannot_direct_lookups(frozen, tmp_path):
    from kapi.v3.store import KapiStore
    calls = []
    rows = observations(frozen)
    rows[0]["request"] = "other"
    with pytest.raises(ValueError, match="invalid_receipt"):
        suite.record_metered_diagnostic(KapiStore(tmp_path/"db"), *frozen, answers(rows),
                                         read_execution=calls.append, read_charge=calls.append)
    assert calls == []


def test_reusing_one_charge_rolls_back_new_events_and_charges(frozen, tmp_path):
    db = tmp_path / "db"
    rows = observations(frozen)
    assert _meter(db, frozen, rows, *_sources(rows))["recorded_now"]
    second = (*frozen[:3], suite.preview(*frozen[:2])["run"])
    fresh = [dict(row, event="fresh-" + row["event"]) for row in observations(second)]
    records, charges = _sources(fresh)
    for v in charges.values():
        v["charge_id"] = "new-" + v["charge_id"]
    last = charges[fresh[-1]["request"]]
    last["charge_id"] = "invoice-private-0"
    with pytest.raises(ValueError, match="diagnostic_charge_reused"):
        _meter(db, second, fresh, records, charges)
    last["charge_id"] = "corrected"
    assert _meter(db, second, fresh, records, charges)["recorded_now"]


@pytest.fixture
def materials(frozen):
    from hashlib import sha256

    def key(data):
        return "sha256:" + sha256(data).hexdigest()

    root, project, _, run = frozen
    p = root / "suite.json"
    raw = json.loads(p.read_text())
    config = b"internal-config\x00"
    bundles = {a: b"internal-package-" + a.encode() for a in ARMS}
    raw.update(config=key(config), artifacts={a: key(v) for a, v in bundles.items()})
    p.write_text(json.dumps(raw))
    params = root, project, suite.preview(root, project)["seal"], run
    rows = observations(params)
    blobs = {key(v): v for v in bundles.values()}
    evidence = {r["request"]: dict(request=r["request"], event=r["event"],
                                   config=config, artifact=blobs[r["artifact"]]) for r in rows}
    return params, rows, evidence


def _checked(db, params, rows, evidence):
    from kapi.v3.store import KapiStore
    records, charges = _sources(rows)
    return suite.record_metered_diagnostic(
        KapiStore(db), *params, answers(rows), read_execution=records.get,
        read_charge=charges.get, read_material=evidence.get)


def test_material_replay_is_private_and_idempotent(materials, tmp_path):
    params, rows, evidence = materials
    db = tmp_path / "db"
    report = _checked(db, params, rows, evidence)
    assert report["recorded_now"] and report["mode"] == "diagnostic"
    assert not _checked(db, params, rows, evidence)["recorded_now"]
    assert "internal-" not in json.dumps(report)
    assert all(b"internal-" not in f.read_bytes() for f in tmp_path.glob("db*") if f.is_file())


@pytest.mark.parametrize("field,bad", [
    ("request", "different"), ("event", "different"), ("artifact", b"old-version"),
    ("config", b"old-config"), ("config", None), ("config", bytearray(b"internal-config\x00")),
    ("artifact", "not bytes"), ("extra", True),
])
def test_material_drift_on_last_request_does_not_register(materials, tmp_path, field, bad):
    params, rows, evidence = materials
    original = evidence[rows[-1]["request"]]
    evidence[rows[-1]["request"]] = {**original, field: bad}
    db = tmp_path / "db"
    with pytest.raises(ValueError, match="invalid_material"):
        _checked(db, params, rows, evidence)
    evidence[rows[-1]["request"]] = original
    assert _checked(db, params, rows, evidence)["recorded_now"]


def test_material_cannot_upgrade_an_existing_round(materials, tmp_path):
    params, rows, evidence = materials
    db = tmp_path / "db"
    assert _meter(db, params, rows, *_sources(rows))["recorded_now"]
    with pytest.raises(ValueError, match="conflicting_diagnostic_round"):
        _checked(db, params, rows, evidence)


def test_missing_material_and_label_only_plan_are_rejected(frozen, materials, tmp_path):
    db = tmp_path / "db"
    # The materials fixture replaced the original suite, so create a label-only plan last.
    params, rows, _ = materials
    with pytest.raises(ValueError, match="invalid_material"):
        _checked(db, params, rows, {})
    root, project, _, run = frozen
    path = root / "suite.json"
    plan = json.loads(path.read_text())
    plan["artifacts"]["previous"] = "same-version"
    path.write_text(json.dumps(plan))
    params = root, project, suite.preview(root, project)["seal"], run
    with pytest.raises(ValueError, match="invalid_material_pin"):
        _checked(db, params, observations(params), {})
