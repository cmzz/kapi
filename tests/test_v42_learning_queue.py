"""A future recipe can be authorized once without approving an untested result."""

from concurrent.futures import ThreadPoolExecutor
import pytest
from kapi.v3 import learn_queue as queue, learning, remember
from test_v3_contracts import repo as repo
from test_v42_learning import source, suite_for


def plan(repo, budget=1):
    st, gid, prof, key = source(repo, budget)
    c = learning.describe(st, str(repo), key)
    suite = suite_for(repo, c)
    args = (st, str(repo), c["method"], c["actions"], suite)
    preview = queue.enroll(*args)
    assert not learning.status(st, str(repo))["queue"]
    with pytest.raises(ValueError):
        queue.enroll(*args, "wrong")
    result = queue.enroll(*args, preview["consent"])
    assert result["state"] == "waiting"
    assert not (repo.parent / "calls").exists()
    return args, prof, key


def test_pending_cost_then_claim_once_under_competition(repo):
    args, prof, key = plan(repo, budget=0)
    st, root = args[:2]
    assert queue.run(st, root)["state"] == "deferred"
    assert not learning.status(st, root)["trials"]
    learning.configure(st, repo, profile=prof, total=1)
    with ThreadPoolExecutor(max_workers=2) as pool:
        reports = list(pool.map(lambda _: queue.run(st, root), range(2)))
    assert sorted(r["state"] for r in reports) == ["attempted", "idle"]
    state = learning.status(st, root)
    assert len(state["trials"]) == 1 and state["trials"][0]["passed"]
    assert state["queue"][0]["trial"] == state["trials"][0]["digest"]
    assert state["queue"][0]["state"] == "claimed"
    assert learning.describe(st, root, key)["state"] == "active"
    assert queue.work(st, root)["state"] == "idle"


@pytest.mark.parametrize("kind", ["stop", "drift", "expiry", "tampered"])
def test_queue_requires_current_authority_and_frozen_bytes(repo, kind):
    args, prof, key = plan(repo)
    st, root = args[:2]
    if kind == "stop":
        learning.stop(st, root)
        assert queue.run(st, root, watch=True) == {"state": "disabled"}
        learning.configure(st, repo, profile=prof, total=1)
    if kind == "drift":
        path = args[-1] / "runner.py"
        path.write_text(path.read_text() + "\nraise AssertionError\n")
    if kind == "expiry":
        with st._tx() as conn:
            conn.execute("UPDATE learn_queue SET expires=0")
    if kind == "tampered":
        with st._tx() as conn:
            conn.execute(
                "UPDATE learn_skills SET payload=json_set(payload,'$.body','override')"
            )
    assert queue.run(st, root)["state"] == "idle"
    assert not learning.status(st, root)["trials"]
    assert not (repo.parent / "calls").exists()
    if kind == "tampered":
        assert learning.status(st, root)["candidates"][0]["state"] == "disabled"


def test_new_evidence_batch_after_source_retraction_is_private(repo, monkeypatch):
    st, _, prof, key = source(repo)
    root = str(repo)
    with st._ro() as conn:
        original = remember.sources(conn, root)
    items = original + [dict(original[0], source_id="alt", evidence_digest="other")]
    monkeypatch.setattr(remember, "sources", lambda *_: items)
    assert not learning.drain(st)["created"]
    items.pop(0)
    (new,) = learning.drain(st)["created"]
    assert new != key
    old = learning.describe(st, root, key)
    updated = learning.describe(st, root, new)
    assert updated["state"] == "candidate" and old["state"] == "disabled"
    assert old["body"] == updated["body"]
    assert updated["evidence"] != old["evidence"]
    learning.stop(st, root, new)
    items.append(original[0])
    assert not learning.drain(st)["created"]


def test_recovery_and_read_only_requests_use_same_router():
    for task in ["请恢复断点，查询接口返回归属已改变。", "请恢复订单。平台查询超时。"]:
        assert remember.method_for({"description": task}) == "recovery"
    for task in [
        "请查询恢复状态",
        "只读查看恢复步骤",
        "无需恢复，列出中断原因",
        "恢复并回归测试",
    ]:
        assert remember.method_for({"description": task}) is None
