import asyncio
import uuid

import pytest

from windows_cua import config
from windows_cua.models import (
    DesktopRecord,
    InvalidTransition,
    RunRequest,
    RunResult,
    RunState,
)
from windows_cua.state import MemoryKV, SessionLimitReached, Store, UnknownRun


class Clock:
    now = 1000.0

    def __call__(self) -> float:
        return self.now


def request(session_id: str = "s1", run_id: str | None = None) -> RunRequest:
    return RunRequest(run_id=run_id or str(uuid.uuid4()), session_id=session_id, message="hi")


async def test_memory_kv_copies_and_puts_once() -> None:
    kv = MemoryKV()
    value = [1]
    assert await kv.put("k", value)
    value.append(2)
    (await kv.get("k")).append(3)
    assert await kv.get("k") == [1]
    assert not await kv.put("k", "other", skip_if_exists=True)
    assert await kv.pop("k") == [1]
    assert await kv.pop("k", "gone") == "gone"


async def test_session_limit_is_per_user_and_freed_by_delete() -> None:
    store = Store(MemoryKV(), max_sessions_per_user=2)
    first = await store.create_session("a")
    await store.create_session("a")
    with pytest.raises(SessionLimitReached):
        await store.create_session("a")
    await store.create_session("b")
    await store.delete_session("b", first)  # not theirs: ignored
    assert await store.owner(first) == "a"
    await store.delete_session("a", first)
    assert await store.owner(first) is None
    await store.create_session("a")


async def test_concurrent_creates_respect_the_limit() -> None:
    store = Store(MemoryKV(), max_sessions_per_user=2)
    results = await asyncio.gather(
        *(store.create_session("a") for _ in range(5)), return_exceptions=True
    )
    assert sum(isinstance(r, str) for r in results) == 2


async def test_expired_sessions_do_not_count() -> None:
    kv = MemoryKV()
    store = Store(kv, max_sessions_per_user=1)
    old = await store.create_session("a")
    await kv.pop(f"session:{old}:owner")
    assert await store.create_session("a") != old


async def test_desktop_slots_cap_all_users() -> None:
    store = Store(MemoryKV(), max_active_desktops=2)
    claims = await asyncio.gather(*(store.claim_desktop_slot(f"s{i}") for i in range(5)))
    assert sum(claims) == 2
    held = [f"s{i}" for i, ok in enumerate(claims) if ok]
    assert await store.claim_desktop_slot(held[0])  # renewing needs no second slot
    assert not await store.claim_desktop_slot("new")
    await store.release_desktop_slot(held[1])
    assert await store.claim_desktop_slot("new")


async def test_one_session_takes_one_slot() -> None:
    store = Store(MemoryKV(), max_active_desktops=2)
    assert all(await asyncio.gather(*(store.claim_desktop_slot("a") for _ in range(4))))
    assert await store.claim_desktop_slot("b")


async def test_expired_slot_goes_to_one_session() -> None:
    clock = Clock()
    store = Store(MemoryKV(), max_active_desktops=1, clock=clock)
    assert await store.claim_desktop_slot("old")
    clock.now += config.DESKTOP_TIMEOUT_S - 1
    assert not await store.claim_desktop_slot("new")
    await store.save_desktop("old", DesktopRecord(sandbox_id="sb-1"))  # restarts its lifetime
    clock.now += 2
    assert not await store.claim_desktop_slot("new")
    clock.now += config.DESKTOP_TIMEOUT_S
    claims = await asyncio.gather(*(store.claim_desktop_slot(f"n{i}") for i in range(3)))
    assert sum(claims) == 1


async def test_save_request_once_and_repairs_a_half_saved_one() -> None:
    kv = MemoryKV()
    store = Store(kv)
    req = request()
    assert await store.save_request(req)
    await store.transition(req.run_id, RunState.starting_desktop)
    assert not await store.save_request(req)
    status = await store.status(req.run_id)
    assert status and status.state == RunState.starting_desktop
    assert await store.run_ids("s1") == [req.run_id]

    await kv.pop(f"run:{req.run_id}:state")
    await kv.pop("session:s1:runs")
    assert not await store.save_request(req)
    status = await store.status(req.run_id)
    assert status and status.state == RunState.queued
    assert await store.run_ids("s1") == [req.run_id]

    assert not await store.save_request(request("s2", req.run_id))
    assert await store.run_ids("s2") == []


async def test_transition_is_checked_and_saved() -> None:
    store = Store(MemoryKV())
    req = request()
    await store.save_request(req)
    await store.transition(req.run_id, RunState.starting_desktop, "Starting Windows")
    with pytest.raises(InvalidTransition):
        await store.transition(req.run_id, RunState.done)
    status = await store.status(req.run_id)
    assert status and [c.state for c in status.history] == ["queued", "starting_desktop"]
    with pytest.raises(UnknownRun):
        await store.transition("missing", RunState.failed)


async def test_result_is_written_once() -> None:
    store = Store(MemoryKV())
    assert await store.result("r") is None
    assert await store.save_result("r", RunResult(outcome="done", summary="first"))
    assert not await store.save_result("r", RunResult(outcome="failed"))
    result = await store.result("r")
    assert result and result.summary == "first"


async def test_attempts_cancel_desktop_conversation() -> None:
    store = Store(MemoryKV())
    assert await store.attempts("r") == []
    ids = [await store.add_attempt("r"), await store.add_attempt("r")]
    assert await store.attempts("r") == ids
    assert len(set(ids)) == 2
    assert not await store.is_cancelled("r")
    await store.cancel("r")
    assert await store.is_cancelled("r")
    record = DesktopRecord(sandbox_id="sb-1")
    await store.save_desktop("s", record)
    assert await store.desktop("s") == record
    await store.clear_desktop("s")
    assert await store.desktop("s") is None
    await store.save_conversation("s", b"x")
    assert await store.conversation("s") == b"x"
