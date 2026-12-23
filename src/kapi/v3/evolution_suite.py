"""Freeze external four-arm diagnostics. No model calls, trial credit or activation.

The evaluator owns the private directory and dispatches one blind ticket at a
time. A digest detects drift, not who collected an observation.
"""

import hashlib
import json
import re
import secrets
from pathlib import Path

from . import oracle
from .contracts import digest
from .evolution_metrics import ARMS, compare, validate_suite


def _freeze(directory, repo):
    root, project = Path(directory), Path(repo).resolve(strict=True)
    if root.is_symlink() or not project.is_dir():
        raise ValueError("external_suite_required")
    root = root.resolve(strict=True)
    if root.is_relative_to(project) or project.is_relative_to(root):
        raise ValueError("external_suite_required")
    files = {"suite.json", "tasks.json"}
    if not root.is_dir() or {p.name for p in root.iterdir()} != files:
        raise ValueError("unexpected_suite_files")
    data = {}
    for name in sorted(files):
        path = root / name
        if path.is_symlink() or not path.is_file() or path.stat().st_nlink != 1:
            raise ValueError("invalid_suite_file")
        with path.open("rb") as f:
            raw = f.read(1_048_577)
        if len(raw) > 1_048_576:
            raise ValueError("suite_too_large")
        data[name] = json.loads(raw, object_pairs_hook=oracle._object)
    suite, tasks = data["suite.json"], data["tasks.json"]
    plan = validate_suite(suite)
    if (type(tasks) is not dict or set(tasks) != set(plan["cases"])
            or not all(type(t) is str and t.strip() == t and t for t in tasks.values())
            or len(set(tasks.values())) != len(tasks)):
        raise ValueError("invalid_external_tasks")
    seal = digest(["external-evaluation-v1", str(project), plan, tasks])
    return seal, plan, tasks


def preview(directory, repo):
    """Give the evaluator a pin and cost ceiling without leaking the answer key."""
    pin, plan, tasks = _freeze(directory, repo)
    return {"seal": pin, "run": secrets.token_hex(16), "requests": len(tasks) * len(ARMS),
            "ceiling_micros": len(ARMS) * plan["max_micros"]}


def _pinned(directory, repo, pin):
    seal, plan, tasks = _freeze(directory, repo)
    if pin != seal:
        raise ValueError("external_suite_drift")
    return plan, tasks


def _assignments(tasks, pin, run):
    if type(run) is not str or not re.fullmatch(r"[a-f0-9]{32}", run):
        raise ValueError("invalid_run")
    # Rotate order to avoid systematically running the tool arm last.
    for i, case in enumerate(sorted(tasks)):
        for j in range(len(ARMS)):
            arm = ARMS[(i + j) % len(ARMS)]
            request = digest(["four-arm-request-v2", pin, run, arm, case])
            yield request, arm, case


def tickets(directory, repo, pin, run):
    """Evaluator-only dispatch plan. Never send a runner the suite or labels."""
    plan, tasks = _pinned(directory, repo, pin)
    return [
        {"request": request, "task": tasks[case], "config": plan["config"],
         "artifact": plan["artifacts"][arm], "timeout_ms": plan["timeout_ms"]}
        for request, arm, case in _assignments(tasks, pin, run)
    ]


def _answers(receipts, mapping):
    answers = {}
    for receipt in receipts:
        if (type(receipt) is not dict or set(receipt) != {"request", "answer"}
                or type(receipt["request"]) is not str or receipt["request"] not in mapping
                or receipt["request"] in answers
                or (receipt["answer"] is not None and type(receipt["answer"]) is not bool)):
            raise ValueError("invalid_receipt")
        answers[receipt["request"]] = receipt["answer"]
    return answers


def report(directory, repo, pin, run, receipts, *, measurements):
    """Pair answers to independent collector events. Neither source chooses a label.

    The caller owns the collector trust boundary. These checks cannot authenticate
    the collector, settle a charge or credit a repeated diagnostic as a new run.
    """
    plan, tasks = _pinned(directory, repo, pin)
    mapping = {req: (arm, case) for req, arm, case in _assignments(tasks, pin, run)}
    if any(type(batch) is not list or len(batch) != len(mapping)
           for batch in (receipts, measurements)):
        raise ValueError("incomplete_matrix")
    answers = _answers(receipts, mapping)

    recorded = set()
    fields = {"event", "request", "answer", "artifact", "config", "errors", "cost_micros", "ms"}
    rows = []
    for record in measurements:
        if type(record) is not dict or set(record) != fields:
            raise ValueError("invalid_measurement")
        request, event = record["request"], record["event"]
        if (type(event) is not str or not event or len(event) > 128 or event.strip() != event
                or event in recorded or type(request) is not str or request not in mapping
                or record["answer"] is not answers[request]):
            raise ValueError("unpaired_measurement")
        recorded.add(event)
        arm, case = mapping.pop(request)
        rows.append({**{k: record[k] for k in fields - {"event"}}, "arm": arm, "case": case})
    return {**compare(plan, digest(plan), rows), "seal": pin}


def record_diagnostic(store, directory, repo, pin, run, receipts, *, measurements):
    """Atomically register a complete offline matrix in the evaluator's store.

    Event IDs must be stable across rounds and unique within this store. Only
    digests are retained. No identity attestation, budget debit or trial credit.
    """
    # Validate and fingerprint the same snapshot. report() checks that each
    # answer matches exactly one event, so the events bind both input streams.
    if type(measurements) is not list:
        raise ValueError("incomplete_matrix")
    events = [m.copy() if type(m) is dict else m for m in measurements]
    result = report(directory, repo, pin, run, receipts, measurements=events)
    return _register(store, pin, run, events, result)


def _check_material(ticket, event, sample):
    """Compare immutable snapshots observed for this event, including repeated arms."""
    if (type(sample) is not dict or set(sample) != {"request", "event", "config", "artifact"}
            or sample["request"] != ticket["request"] or sample["event"] != event):
        raise ValueError("invalid_material")
    for field in ("config", "artifact"):
        data = sample[field]
        if (type(data) is not bytes or not data
                or "sha256:" + hashlib.sha256(data).hexdigest() != ticket[field]):
            raise ValueError("invalid_material")


def record_metered_diagnostic(store, directory, repo, pin, run, receipts, *,
                               read_execution, read_charge, read_material=None):
    """Evaluator only. Read separate final records by planned request, never by runner input.

    The embedding evaluator must authenticate all readers. Optional read_material
    returns the loaded config and artifact bytes for one request and event. A charge is the
    final aggregate for one request including retries, in integer micro-USD.
    A timeout still needs a finalized charge. This grants no trial credit.
    """
    planned = tickets(directory, repo, pin, run)
    if type(receipts) is not list or len(receipts) != len(planned):
        raise ValueError("incomplete_matrix")
    replies = [r.copy() if type(r) is dict else r for r in receipts]
    _answers(replies, {t["request"] for t in planned})
    if read_material is not None and any(
            not re.fullmatch(r"sha256:[0-9a-f]{64}", ticket[field])
            for ticket in planned for field in ("config", "artifact")):
        raise ValueError("invalid_material_pin")
    events, charges = [], {}
    for ticket in planned:
        request = ticket["request"]
        row = read_execution(request)
        if (type(row) is not dict
                or set(row) != {"request", "event", "config", "artifact", "answer", "errors", "ms"}
                or any(row[k] != ticket[k] for k in ("request", "config", "artifact"))):
            raise ValueError("invalid_execution_record")
        event = row.copy()
        if read_material is not None:
            _check_material(ticket, event["event"], read_material(request))
        invoice = read_charge(request)
        if (type(invoice) is not dict
                or set(invoice) != {"request", "event", "charge_id", "currency", "final", "cost_micros"}
                or invoice["request"] != request or invoice["event"] != event["event"]
                or invoice["currency"] != "USD" or invoice["final"] is not True):
            raise ValueError("invalid_charge_record")
        charge = invoice["charge_id"]
        if (type(charge) is not str or not charge or len(charge) > 128
                or charge.strip() != charge or charge in charges):
            raise ValueError("invalid_charge_id")
        charges[charge] = request
        events.append({**event, "cost_micros": invoice["cost_micros"]})
    # Re-check pinned files after all external reads. The existing scorer
    # validates types, event uniqueness, answers, timeouts and cost bounds.
    result = report(directory, repo, pin, run, replies, measurements=events)
    return _register(store, pin, run, events, result, charges=charges,
                     checked_material=read_material is not None)


def _register(store, pin, run, events, result, *, charges=None, checked_material=False):
    round_id = digest(["diagnostic-round-v1", run])
    fingerprint = digest(["diagnostic-record-v1", pin, run,
                          sorted(events, key=lambda e: e["request"]), result])
    if charges is not None:
        fingerprint = digest(["metered-diagnostic-v1", fingerprint, sorted(charges.items())])
    if checked_material:
        fingerprint = digest(["material-checked-v1", fingerprint])
    with store._tx() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS diagnostic_rounds (
            round_id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL)""")
        conn.execute("""CREATE TABLE IF NOT EXISTS diagnostic_events (
            event_id TEXT PRIMARY KEY, round_id TEXT NOT NULL REFERENCES diagnostic_rounds(round_id))""")
        prior = conn.execute("SELECT fingerprint FROM diagnostic_rounds WHERE round_id=?",
                             (round_id,)).fetchone()
        if prior is not None:
            if prior["fingerprint"] != fingerprint:
                raise ValueError("conflicting_diagnostic_round")
            return {**result, "recorded_now": False}
        conn.execute("INSERT INTO diagnostic_rounds VALUES (?,?)", (round_id, fingerprint))
        for event in events:
            token = digest(["diagnostic-event-v1", event["event"]])
            added = conn.execute(
                "INSERT INTO diagnostic_events VALUES (?,?) ON CONFLICT(event_id) DO NOTHING",
                (token, round_id))
            if added.rowcount != 1:
                raise ValueError("diagnostic_event_reused")
        if charges is not None:
            conn.execute("""CREATE TABLE IF NOT EXISTS diagnostic_charges (
                charge_id TEXT PRIMARY KEY, round_id TEXT NOT NULL REFERENCES diagnostic_rounds(round_id))""")
            for charge in sorted(charges):
                token = digest(["diagnostic-charge-v1", charge])
                added = conn.execute(
                    "INSERT INTO diagnostic_charges VALUES (?,?) ON CONFLICT(charge_id) DO NOTHING",
                    (token, round_id))
                if added.rowcount != 1:
                    raise ValueError("diagnostic_charge_reused")
    return {**result, "recorded_now": True}
