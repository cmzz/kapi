"""Bounded offline host for reproducing errors in chunk-local delimiter counts.

Actors receive immutable samples and channels. They cannot request tools, open
files, select another model, spawn children, or write to a project. This host
does not accept executable input or call a model.
"""

from __future__ import annotations

import asyncio
import json

from .collaboration import CONTROLS, Audit, Halt, Profile, Receipt, members

PROFILE = Profile(
    "local-probe",
    "1",
    "deterministic-python",
    ("chunk-count", "boundary-trace"),
    CONTROLS,
    0,
    "controlled_offline",
)
DEFAULT = b'{"chunks":["first\\r","\\nsecond\\r\\n"],"delimiter":"\\r\\n"}'
JUDGE = "independent-boundary-scan-v1"


def parse(data: bytes) -> tuple[tuple[str, ...], str]:
    obj = json.loads(data)
    if not isinstance(obj, dict) or set(obj) != {"chunks", "delimiter"}:
        raise ValueError("expected chunks and delimiter")
    chunks, delimiter = obj["chunks"], obj["delimiter"]
    if (
        not isinstance(chunks, list)
        or not 2 <= len(chunks) <= 128
        or not all(isinstance(x, str) and x for x in chunks)
        or not isinstance(delimiter, str)
        or len(delimiter) != 2
        or delimiter[0] == delimiter[1]
    ):
        raise ValueError("use 2–128 nonempty chunks and two distinct delimiter characters")
    return tuple(chunks), delimiter


def judge(data: bytes, candidate: bytes) -> bool:
    """Score the single lead finding without running the participants' tools."""
    chunks, delimiter = parse(data)
    index = json.loads(candidate)["boundary"]
    if type(index) is not int or not 1 <= index < len(chunks):
        return False
    first, second = delimiter
    return chunks[index - 1].endswith(first) and chunks[index].startswith(second)


def _encode(value) -> bytes:
    return json.dumps(value, separators=(",", ":")).encode()


def _trace(chunks, delimiter):
    # This implementation measures the behaviour of the chunk-local parser.
    # The judge separately checks the proposed boundary using the source bytes.
    for i, (left, right) in enumerate(zip(chunks, chunks[1:]), 1):
        if (left + right).count(delimiter) != left.count(delimiter) + right.count(delimiter):
            return i
    raise Halt("no_reproduction")


def _reduce(chunks, index):
    return (chunks[index - 1][-1:], chunks[index][:1])


class LocalHost:
    profile = PROFILE

    def __init__(self):
        self.roles = ()
        self.finished = False

    async def investigate(self, mode: str, data: bytes, audit: Audit) -> bytes:
        self.roles = members(mode)
        chunks, delimiter = parse(data)
        if mode == "solo":
            index = _trace(chunks, delimiter)
            _trace(_reduce(chunks, index), delimiter)
        elif mode == "subagents":

            async def probe(role):
                await asyncio.sleep(0)
                found = _trace(chunks, delimiter)
                if role == "reducer":
                    _trace(_reduce(chunks, found), delimiter)
                audit.deliver(role, "lead", "report", _encode(found), reply_to=0)
                return found

            async with asyncio.TaskGroup() as group:
                left = group.create_task(probe("reducer"))
                right = group.create_task(probe("tracer"))
            index = left.result()
            if index != right.result():
                raise Halt("ambiguous")
        else:
            index = await self._exchange(chunks, delimiter, audit)
        self.finished = True
        return _encode({"boundary": index})

    async def _exchange(self, chunks, delimiter, audit):
        inbox = {role: asyncio.Queue(maxsize=1) for role in self.roles}

        async def send(src, dst, kind, data, parent):
            packet = (src, dst, kind, _encode(data), parent)
            if audit.mode == "relay":
                await inbox["lead"].put(packet)
                await inbox["lead"].join()
            else:
                await forward(packet, False)

        async def forward(packet, relay):
            src, dst, kind, body, parent = packet
            seq = audit.deliver(src, dst, kind, body, reply_to=parent, relayed=body if relay else None)
            await inbox[dst].put((seq, json.loads(body)))

        async def lead():
            for _ in range(4):
                await forward(await inbox["lead"].get(), True)
                inbox["lead"].task_done()

        async def reducer():
            await send("reducer", "tracer", "sample", chunks, 0)
            seq, index = await inbox["reducer"].get()
            await send("reducer", "tracer", "correction", _reduce(chunks, index), seq)
            seq, confirmed = await inbox["reducer"].get()
            if not confirmed:
                raise Halt("ambiguous")
            audit.deliver("reducer", "lead", "report", _encode(index), reply_to=seq)
            return index

        async def tracer():
            seq, sample = await inbox["tracer"].get()
            index = _trace(sample, delimiter)
            await send("tracer", "reducer", "trace", index, seq)
            seq, reduced = await inbox["tracer"].get()
            await send("tracer", "reducer", "recheck", _trace(reduced, delimiter) == 1, seq)
            audit.deliver("tracer", "lead", "report", _encode(index), reply_to=4)
            return index

        async with asyncio.TaskGroup() as group:
            if audit.mode == "relay":
                group.create_task(lead())
            left = group.create_task(reducer())
            right = group.create_task(tracer())
        if left.result() != right.result():
            raise Halt("ambiguous")
        return left.result()

    async def stop(self) -> dict[str, Receipt]:
        # TaskGroup.__aexit__ has joined both actors, including on cancellation.
        return {role: Receipt(self.profile.model, True, 0, self.finished) for role in self.roles}
