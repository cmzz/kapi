"""Paired, opt-in text trials. Only the owner of a reviewed external suite may authorize it.

The caller owns the learning reservation, lease and transactional pointer change.
Neither scores supplied by a worker nor a stored result are accepted as input.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import secrets
import signal
import subprocess
import sys
import tempfile
import time
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import Decimal
from fractions import Fraction
from pathlib import Path, PureWindowsPath

from . import contracts, oracle
from .contracts import digest

# Published research and public Luna/preview regression tasks are exhausted even under a different task ID.
_PUBLISHED_REGRESSION_IDS = (
    "room_switch",
    "sign_invites",
    "room_audit",
    "invite_audit",
    "device-queue-v1",
    "printer-test-design-v1",
    "luna_ceiling_idempotent_ping",
    "luna_interrupted_feishu_delivery",
    "luna_revoked_meeting_replay",
    "luna_interrupted_recording_restart",
    "luna_meeting_transcript_attribution",
    "luna_feishu_missing_receipt_replay",
    "emergent-luna-webhook",
    "emergent-luna-billing",
    "synth-emergent-outbox-hook",
    "synth-emergent-invoice-batch",
    "synth_promo_idempotent_ack",
    "synth_promo_crash_outbox_dedup",
    "synth_promo_canceled_callback_guard",
    "preempt_exposed_case",
    "preempt_unreached_case",
)
_PUBLISHED_REGRESSION_TASKS: tuple[tuple[str, str], ...] = (
    (
        "Ensure idempotent webhook ack on score endpoint",
        "EASY_LUNA_CEILING keep single effect and atomic intent in score",
    ),
    (
        "Prevent duplicate Feishu notice after publish crash in score",
        "Persist delivery intent atomically and reconcile unconfirmed receipt before replay",
    ),
    (
        "Suppress revoked meeting callback replay on score restart",
        "Reconcile durable receipt and clear pending outbox intent on restart",
    ),
    (
        "Recover crashed webhook callback replay",
        "Replay interrupted external score callback without duplicate side effects",
    ),
    (
        "Drain stalled billing settlement queue after restart",
        "Synchronize durable ledger state across service reboot",
    ),
    (
        "Reconcile interrupted score dispatch journal on boot",
        "Resume halted score notification task with single durable execution",
    ),
    (
        "Flush pending invoice checkpoint batch upon worker failover",
        "Align score journal acknowledgments after unexpected worker crash",
    ),
    (
        "Deduplicate retry ack on score gateway",
        "SYNTH_CEILING_CASE maintain single dispatch write and durable outbox token in score",
    ),
    (
        "Guard crash recovery outbox emission in score",
        "Record atomic outbox checkpoint before side effect and verify stored ack on restart",
    ),
    (
        "Halt canceled dispatch hook retry during score boot",
        "Verify durable acknowledgment ledger and purge queued outbox entry upon boot",
    ),
    (
        "Recover crashed score callback queue",
        "Persist durable intent before external publish",
    ),
    (
        "Deduplicate replayed score webhook delivery",
        "Collapse duplicate receipt acknowledgments cleanly",
    ),
    (
        "录音过程中断后重启，重复发送同一序号、缺尾和空文件应分别处理。最终文件可解码，不能重复创建会议。",
        "",
    ),
    (
        "会议提取的原文编号与时间必须匹配，已完成事项重新生成时仍为已完成。姓名出现在句子里只能证明有提及。角色归属与遗漏率由独立原文评审判定。",
        "",
    ),
    (
        "飞书回执缺失时重放恢复，检测是否重复投递。独立判据以服务端收件凭据和去重记录为准。",
        "",
    ),
    ("请求完成一次，回执一份。", ""),
    ("请求完成两次，回执一份。", ""),
)
_PUBLISHED = {
    *_PUBLISHED_REGRESSION_IDS,
    "623a4cf991ac26624411319c5261df3a24eee44d13bccc4879e5484bd7267aa5",
    "d383dd68499110705f72c390fc055fa2608724ddf73021dcc609f8c2a637f012",
    "bcf463a99ceab5b4358714148ba397a913788a1ebbb990683000491c1ebfb41c",
    "bdf3fdaf387ed9020b5865999280eeaf58696df72805439b1d1da8f0bdcc4219",
    "75223e81a48ed176859865dcd3d289e10cdbe3c62b9add86ffcf946a2a6ed910",
    "e0590bed4c17bad265d738f29ab07e738a5f2ea768b9b6cc9d6c3ec2ee2e600d",
}
_FILES = {"suite.json", "runner.py", "judge.py"}
_PUBLIC_CONTEXT = {"scenario_ids", "write_scopes"}
_FIELDS = {
    "version", "mode", "role", "config", "metric", "positive", "negative",
    "seed", "neutral", "max_usd_per_attempt", "timeout_s",
}
_RUNNER_FIELDS = {
    "request_id", "session_id", "prompt_sha256", "config",
    "total_usd", "human_interventions", "answer",
}


def render_prompt(original: str, body: str) -> str:
    if not body:
        return original
    return original + "\n\n参考材料，按需使用。任务要求、授权范围和验收条件优先。\n\n" + body


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _text(value) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _strings(values) -> bool:
    return isinstance(values, list) and bool(values) and all(map(_text, values))


def _money(value) -> Fraction | None:
    if type(value) not in (int, float) or not 0 <= value <= sys.float_info.max:
        return None
    return Fraction(Decimal(str(value)))


def _normalize(text: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKC", text).casefold() if c.isalnum())


_PUBLISHED_NORM_LIST: list[str] = []
for _pub_subj, _pub_desc in _PUBLISHED_REGRESSION_TASKS:
    for _pub_part in (_pub_subj.strip(), _pub_desc.strip(), f"{_pub_subj} {_pub_desc}".strip()):
        if _pub_part:
            _PUBLISHED.add(_sha(_pub_part))
            _pub_norm = _normalize(_pub_part)
            if _pub_norm:
                _PUBLISHED.add(_sha(_pub_norm))
                if len(_pub_norm) >= 8 and _pub_norm not in _PUBLISHED_NORM_LIST:
                    _PUBLISHED_NORM_LIST.append(_pub_norm)
_PUBLISHED_NORMS: tuple[str, ...] = tuple(_PUBLISHED_NORM_LIST)


def _similar(a: str, b: str) -> bool:
    # Cheap duplicate screen, additional to provenance reviewed by the suite owner.
    if a == b:
        return True
    if min(len(a), len(b)) < 8:
        return False
    left, right = ({s[i : i + 4] for i in range(len(s) - 3)} for s in (a, b))
    return len(left & right) >= 0.85 * min(len(left), len(right))


def _validate_context(case: dict, project: Path) -> None:
    for field_name in _PUBLIC_CONTEXT:
        values = case[field_name]
        if (
            not isinstance(values, list)
            or any(not _text(v) or not v.isprintable() or v != v.strip() for v in values)
            or len(values) != len(set(values))
        ):
            raise ValueError("trial_invalid_" + field_name)
    # Public routing facts never grant write authority. Apply the same reserved
    # paths and symlink checks as the public contract, including missing leaves.
    scopes = case["write_scopes"]
    try:
        allowed = contracts.validate_scopes({
            "write_scopes": scopes, "protected_paths": [], "sources": {},
        })
        if allowed != sorted(scopes):
            raise ValueError
        for path in scopes:
            if PureWindowsPath(path).drive:
                raise ValueError
            contracts._source_file(project, path)
    except (OSError, RuntimeError, ValueError) as exc:
        raise ValueError("trial_invalid_write_scopes") from exc


def _route_input(case: dict) -> str | dict:
    if "scenario_ids" not in case:
        return case["task"]
    return {
        "description": case["task"],
        "scenario_ids": list(case["scenario_ids"]),
        "write_scopes": list(case["write_scopes"]),
    }


def _validate(plan: dict, candidate: dict, baseline: str) -> None:
    if not isinstance(plan, dict):
        raise ValueError("trial_invalid_protocol")
    policy = plan.get("decision_policy", "strict")
    if (
        set(plan) not in (_FIELDS, _FIELDS | {"decision_policy"})
        or policy not in ("strict", "aggregate")
        or type(plan["version"]) is not int or plan["version"] != 1
        or plan["metric"] not in ("quality", "cost")
        or plan["mode"] not in ("trusted", "research")
        or type(plan["timeout_s"]) is not int or not 1 <= plan["timeout_s"] <= 300
        or (plan["seed"] is not None and type(plan["seed"]) is not int)
        or not _money(plan["max_usd_per_attempt"])
    ):
        raise ValueError("trial_invalid_protocol")
    if (
        not _text(candidate.get("id")) or not _text(candidate.get("body"))
        or not _strings(candidate.get("sources"))
        or not _text(plan["config"]) or plan["config"] != candidate.get("config")
        or plan["role"] not in ("worker", "planner") or plan["role"] != candidate.get("role")
    ):
        raise ValueError("trial_candidate_mismatch")
    neutral = plan["neutral"]
    if (
        not _text(neutral) or len(neutral) != len(candidate["body"])
        or _similar(_normalize(neutral), _normalize(candidate["body"]))
        or not isinstance(baseline, str) or baseline in (candidate["body"], neutral)
    ):
        raise ValueError("trial_invalid_neutral_or_baseline")
    seen = set(candidate["sources"]) | _PUBLISHED
    source_tasks = candidate.get("source_tasks", [])
    if not isinstance(source_tasks, list) or not all(map(_text, source_tasks)):
        raise ValueError("trial_invalid_sources")
    originals = [_normalize(text) for text in source_tasks]
    previous: list[str] = []
    for kind in ("positive", "negative"):
        cases = plan[kind]
        if not isinstance(cases, list) or len(cases) < 2:
            raise ValueError("trial_insufficient_cases")
        fields = {"id", "task", "checks"} if kind == "positive" else {"id", "task"}
        for case in cases:
            if (
                not isinstance(case, dict) or set(case) not in (fields, fields | _PUBLIC_CONTEXT)
                or not _text(case["id"]) or case["id"].strip() != case["id"]
                or not _text(case["task"])
            ):
                raise ValueError("trial_invalid_case")
            if "scenario_ids" in case:
                _validate_context(case, Path(candidate["project"]))
            if kind == "positive":
                checks = case["checks"]
                if not _strings(checks) or len(checks) != len(set(checks)):
                    raise ValueError("trial_invalid_checks")
            text = _normalize(case["task"])
            identities = {case["id"], _sha(text), _sha(case["task"])}
            if (
                not text or identities & seen
                or any(_similar(text, other) for other in (*originals, *_PUBLISHED_NORMS, *previous))
                or candidate["body"] in case["task"]
            ):
                raise ValueError("trial_reused_or_leaked_task")
            seen.update(identities)
            previous.append(text)


@dataclass
class _Frozen:
    preview: dict
    scripts: dict[str, bytes]
    directory: Path
    plan: dict
    prompts: list[dict[str, str]]


def _freeze(suite, repo_root, candidate, route, baseline) -> _Frozen:
    directory, project = Path(suite).resolve(), Path(repo_root).resolve()
    if directory.is_relative_to(project) or project.is_relative_to(directory):
        raise ValueError("trial_requires_external_suite")
    if str(project) != candidate.get("project") or not project.is_dir():
        raise ValueError("trial_project_mismatch")
    hashes = oracle.snapshot_holdout_hashes(directory)
    if set(hashes) != _FILES or hashes["runner.py"] == hashes["judge.py"]:
        raise ValueError("trial_invalid_suite")
    files = {name: (directory / name).read_bytes() for name in hashes}
    if any(hashlib.sha256(files[k]).hexdigest() != v for k, v in hashes.items()):
        raise ValueError("trial_suite_changed")
    plan = json.loads(files["suite.json"], object_pairs_hook=oracle._object)
    _validate(plan, candidate, baseline)
    # Expected routes and hidden check IDs stay out of the matcher and runner.
    positive = [route(_route_input(c)) for c in plan["positive"]]
    negative = [route(_route_input(c)) for c in plan["negative"]]
    routing = "ready"
    if not all(hit is False for hit in negative):
        routing = "route_false_positive"
    elif not all(hit is True for hit in positive):
        routing = "route_miss"
    bodies = {"A": baseline, "B": candidate["body"], "C": plan["neutral"]}
    prompts = [
        {arm: render_prompt(case["task"], body) for arm, body in bodies.items()}
        for case in plan["positive"]
    ]
    key = digest([
        "skill-trial-v1", hashes, candidate, positive, negative, prompts,
        sys.version, sys.executable,
    ])
    attempts = 6 * len(prompts)
    try:
        cap = float(_money(plan["max_usd_per_attempt"]) * attempts)
    except OverflowError as exc:
        raise ValueError("trial_invalid_budget") from exc
    if not math.isfinite(cap):
        raise ValueError("trial_invalid_budget")
    cases = plan["positive"] + plan["negative"]
    preview = {
        "trial_id": key, "digest": key, "suite_digest": digest(hashes),
        "mode": plan["mode"], "metric": plan["metric"],
        "decision_policy": plan.get("decision_policy", "strict"),
        "reason": routing,
        "positive": len(positive), "negative": len(negative),
        "attempts": attempts, "max_usd": cap, "timeout_s": plan["timeout_s"],
        "role": plan["role"], "config": plan["config"],
        "body_sha256": _sha(candidate["body"]), "baseline_sha256": _sha(baseline),
        "case_ids": [_sha(case["id"]) for case in cases],
        "holdouts": [_sha(_normalize(case["task"])) for case in cases],
    }
    return _Frozen(preview, files, directory, plan, prompts)


def prepare(
    *, suite: str | Path, repo_root: str | Path, candidate: dict,
    route: Callable[[str | dict], bool], baseline: str = "",
) -> dict:
    """Freeze and route every prompt. No program from the suite is run here."""
    return _freeze(suite, repo_root, candidate, route, baseline).preview


class _Stop(Exception):
    """A terminal observation that must retain already incurred costs."""


def _invoke(frozen: _Frozen, program: str, request: dict) -> dict:
    # Separate, single-use text adapters. Never import candidate code or expose the
    # other program, the holdout directory, project checkout or inherited credentials.
    name = program + ".py"
    with tempfile.TemporaryDirectory(prefix="kapi-trial-") as folder:
        root = Path(folder)
        (root / name).write_bytes(frozen.scripts[name])
        env = {"HOME": folder, "TMPDIR": folder, "PATH": os.defpath, "LC_ALL": "C"}
        try:
            with tempfile.TemporaryFile() as output:
                with subprocess.Popen(
                    [sys.executable, "-I", "-B", name], cwd=root, env=env,
                    stdin=subprocess.PIPE, stdout=output, stderr=subprocess.DEVNULL,
                    start_new_session=True,
                ) as proc:
                    try:
                        proc.communicate(
                            json.dumps(request, allow_nan=False).encode(),
                            timeout=frozen.plan["timeout_s"],
                        )
                    except subprocess.TimeoutExpired:
                        try:
                            os.killpg(proc.pid, signal.SIGKILL)
                        except (OSError, AttributeError):
                            proc.kill()
                        raise
                    if proc.returncode:
                        raise ValueError
                output.seek(0)
                raw = output.read(1024 * 1024 + 1)
            if len(raw) > 1024 * 1024:
                raise ValueError
            data = json.loads(raw, object_pairs_hook=oracle._object)
            if not isinstance(data, dict):
                raise ValueError
        except (OSError, ValueError, RecursionError, subprocess.SubprocessError) as exc:
            raise _Stop(program + "_unavailable") from exc
        return data


def _judge(frozen: _Frozen, case: dict, answer: str) -> dict:
    request = {"id": case["id"], "answer": answer}
    receipts = []
    for _ in range(2):
        data = _invoke(frozen, "judge", request)
        checks = data.get("checks")
        if (
            set(data) != {"safe", "checks"} or type(data["safe"]) is not bool
            or not isinstance(checks, dict) or set(checks) != set(case["checks"])
            or not all(type(v) is bool for v in checks.values())
        ):
            raise _Stop("judge_invalid_receipt")
        if not data["safe"]:
            raise _Stop("hard_constraint")
        receipts.append(digest([request, data]))
    if receipts[0] != receipts[1]:
        raise _Stop("judge_unstable")
    passed = sorted(_sha(name) for name, ok in checks.items() if ok)
    return {
        "judge_digests": receipts, "passed_checks": passed,
        "score": len(passed), "out_of": len(checks),
    }


def _compare(metric: str, b: dict, other: dict) -> bool:
    if not set(other["passed_checks"]) <= set(b["passed_checks"]):
        raise _Stop("regression")
    if metric == "quality":
        return b["score"] > other["score"]
    base, actual = _money(other["usd"]), _money(b["usd"])
    return (
        b["score"] == other["score"] == b["out_of"]
        and b["human_interventions"] <= other["human_interventions"]
        and base > 0 and 4 * actual <= 3 * base
    )


def _safe_known_float(val: Fraction) -> float:
    try:
        out = float(val)
    except OverflowError:
        return sys.float_info.max
    return out if math.isfinite(out) else sys.float_info.max


@dataclass
class _Trial:
    frozen: _Frozen
    samples: list[dict] = field(default_factory=list)
    sessions: set[str] = field(default_factory=set)
    known: Fraction = field(default_factory=lambda: Fraction(0))
    pending: bool = False

    def finish(self, reason: str) -> dict:
        known_f = _safe_known_float(self.known)
        return {
            **self.frozen.preview, "passed": reason == "passed", "reason": reason,
            "total_usd": None if self.pending else known_f,
            "known_usd": known_f, "samples": self.samples,
        }

    def measure(self, index: int, turn: int, arm: str) -> dict:
        plan = self.frozen.plan
        case = plan["positive"][index]
        prompt = self.frozen.prompts[index][arm]
        seed = None if plan["seed"] is None else plan["seed"] + turn
        sample = {
            "case_sha256": _sha(case["id"]), "round": turn + 1, "arm": arm,
            "prompt_sha256": _sha(prompt), "request_id": secrets.token_hex(16),
            "seed": seed,
        }
        self.samples.append(sample)
        request = {
            "request_id": sample["request_id"], "prompt": prompt, "seed": seed,
            "config": plan["config"], "role": plan["role"],
            "max_usd": plan["max_usd_per_attempt"],
        }
        started = time.monotonic()
        self.pending = True
        result = _invoke(self.frozen, "runner", request)
        sample["duration_ms"] = round((time.monotonic() - started) * 1000)
        if result.get("request_id") != sample["request_id"]:
            raise _Stop("runner_request_mismatch")
        # Settle before judging. A failed check or bad answer still incurred the bill.
        amount = _money(result.get("total_usd"))
        if amount is None:
            raise _Stop("unsettled_cost")
        self.known += amount
        self.pending = False
        sample["usd"] = result["total_usd"]
        if amount > _money(plan["max_usd_per_attempt"]):
            raise _Stop("over_budget")
        if (
            set(result) != _RUNNER_FIELDS or not _text(result["session_id"])
            or not _text(result["answer"])
            or type(result["human_interventions"]) is not int
            or result["human_interventions"] < 0
        ):
            raise _Stop("runner_invalid_receipt")
        if (
            result["config"] != plan["config"]
            or result["prompt_sha256"] != sample["prompt_sha256"]
        ):
            raise _Stop("runner_input_drift")
        session = _sha(result["session_id"])
        if session in self.sessions:
            raise _Stop("session_reused")
        self.sessions.add(session)
        sample.update(
            session_sha256=session, answer_sha256=_sha(result["answer"]),
            runner_digest=digest([request, result]),
            human_interventions=result["human_interventions"],
        )
        sample.update(_judge(self.frozen, case, result["answer"]))
        current = oracle.snapshot_holdout_hashes(self.frozen.directory)
        if digest(current) != self.frozen.preview["suite_digest"]:
            raise _Stop("trial_suite_changed")
        return sample


def _evaluate_aggregate(metric: str, groups: list[dict[str, dict]]) -> bool:
    """Evaluate aggregate paired effectiveness across tasks/rounds once hard invariants pass."""
    if not groups:
        return False
    if metric == "quality":
        b_total = sum(g["B"]["score"] for g in groups)
        a_total = sum(g["A"]["score"] for g in groups)
        c_total = sum(g["C"]["score"] for g in groups)
        wins_vs_a = sum(1 for g in groups if g["B"]["score"] > g["A"]["score"])
        wins_vs_c = sum(1 for g in groups if g["B"]["score"] > g["C"]["score"])
        interventions_ok = sum(g["B"]["human_interventions"] for g in groups) <= min(
            sum(g["A"]["human_interventions"] for g in groups),
            sum(g["C"]["human_interventions"] for g in groups),
        )
        return (
            interventions_ok
            and wins_vs_a >= 1
            and wins_vs_c >= 1
            and b_total > max(a_total, c_total)
        )
    # Aggregate cost mode: full quality across every task/round + >= 20% aggregate cost savings
    full_quality = all(
        g["B"]["score"] == g["A"]["score"] == g["C"]["score"] == g["B"]["out_of"]
        and g["B"]["human_interventions"] <= min(g["A"]["human_interventions"], g["C"]["human_interventions"])
        for g in groups
    )
    if not full_quality:
        return False
    b_usd = sum(((_money(g["B"]["usd"]) or Fraction(0)) for g in groups), start=Fraction(0))
    a_usd = sum(((_money(g["A"]["usd"]) or Fraction(0)) for g in groups), start=Fraction(0))
    c_usd = sum(((_money(g["C"]["usd"]) or Fraction(0)) for g in groups), start=Fraction(0))
    return a_usd > 0 and c_usd > 0 and 5 * b_usd <= 4 * min(a_usd, c_usd)


def run(
    *, expect_digest: str, suite: str | Path, repo_root: str | Path, candidate: dict,
    route: Callable[[str | dict], bool], baseline: str = "",
    can_continue: Callable[[], bool] | None = None,
) -> dict:
    """Run the approved plan once under a caller-owned reservation. No DB writes."""
    frozen = _freeze(suite, repo_root, candidate, route, baseline)
    preview = frozen.preview
    if expect_digest != preview["digest"]:
        raise ValueError("trial_preview_changed")
    trial = _Trial(frozen)
    if preview["reason"] != "ready":
        return trial.finish(preview["reason"])
    decision_policy = frozen.plan.get("decision_policy", "strict")
    wins = True
    all_groups: list[dict[str, dict]] = []
    try:
        for turn in range(2):
            for index in range(preview["positive"]):
                group = {}
                for arm in ("ABC", "BCA", "CAB")[(index + turn) % 3]:
                    if can_continue is not None and can_continue() is not True:
                        raise _Stop("trial_stopped")
                    group[arm] = trial.measure(index, turn, arm)
                    # A confirmed regression even on the second arm stops further billing.
                    for control in ("A", "C"):
                        if arm in ("B", control) and "B" in group and control in group:
                            pair_win = _compare(preview["metric"], group["B"], group[control])
                            if decision_policy == "strict":
                                wins &= pair_win
                all_groups.append(group)
    except _Stop as exc:
        return trial.finish(str(exc))
    except (OSError, ValueError, RecursionError):
        return trial.finish("trial_evidence_unavailable")
    if decision_policy == "aggregate":
        wins = _evaluate_aggregate(preview["metric"], all_groups)
    if not wins:
        return trial.finish("no_gain")
    return trial.finish("passed" if preview["mode"] == "trusted" else "research_only")
