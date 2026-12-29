"""Durable state for sessions and runs. Keys are listed in docs/CONTRACT.md.

A Modal Dict has no compare-and-swap: the only atomic operations are "put if absent" and `pop`.
So each key has one writing side (the server or the agent), and keys written once use
`skip_if_exists`. Entries also expire after 7 days without a read or write, so any key can be
missing even when a related one is still there.
"""

from __future__ import annotations

import asyncio
import copy
import time
import uuid
from collections.abc import Callable
from typing import Any, Protocol
from weakref import WeakValueDictionary

from windows_cua import config
from windows_cua.models import (
    DesktopRecord,
    DesktopSnapshot,
    RunRequest,
    RunResult,
    RunState,
    RunStatus,
)


class KV(Protocol):
    async def get(self, key: str, default: Any = None) -> Any: ...

    async def put(self, key: str, value: Any, *, skip_if_exists: bool = False) -> bool:
        """Return False only when `skip_if_exists` is set and the key was already there."""
        ...

    async def pop(self, key: str, default: Any = None) -> Any: ...


class ModalKV:
    def __init__(self, modal_dict: Any) -> None:
        self._dict = modal_dict

    async def get(self, key: str, default: Any = None) -> Any:
        return await self._dict.get.aio(key, default)

    async def put(self, key: str, value: Any, *, skip_if_exists: bool = False) -> bool:
        created = await self._dict.put.aio(key, value, skip_if_exists=skip_if_exists)
        return created if skip_if_exists else True

    async def pop(self, key: str, default: Any = None) -> Any:
        return await self._dict.pop.aio(key, default)


class MemoryKV:
    """In-process KV for tests and local use. Copies values, as a real Dict would."""

    def __init__(self) -> None:
        self.data: dict[str, Any] = {}

    async def get(self, key: str, default: Any = None) -> Any:
        return copy.deepcopy(self.data[key]) if key in self.data else default

    async def put(self, key: str, value: Any, *, skip_if_exists: bool = False) -> bool:
        if skip_if_exists and key in self.data:
            return False
        self.data[key] = copy.deepcopy(value)
        return True

    async def pop(self, key: str, default: Any = None) -> Any:
        return self.data.pop(key, default)


class SessionLimitReached(Exception):
    pass


class UnknownRun(LookupError):
    pass


class Store:
    def __init__(
        self,
        kv: KV,
        *,
        max_sessions_per_user: int = config.MAX_SESSIONS_PER_USER,
        max_active_desktops: int = config.MAX_ACTIVE_DESKTOPS,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.kv = kv
        self._max_sessions = max_sessions_per_user
        self._max_desktops = max_active_desktops
        self._clock = clock
        # Guards read-then-write steps that only the server does. It covers one process, so the
        # web server should run as a single container.
        self._locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()

    def _lock(self, key: str) -> asyncio.Lock:
        lock = self._locks.get(key)
        if lock is None:
            lock = self._locks[key] = asyncio.Lock()
        return lock

    # Sessions (server)

    async def create_session(self, user_id: str) -> str:
        key = f"user:{user_id}:sessions"
        async with self._lock(key):
            # Skip sessions whose owner key has expired, or they would count against the user forever.
            active = [s for s in await self.kv.get(key, []) if await self.owner(s) == user_id]
            if len(active) >= self._max_sessions:
                raise SessionLimitReached(user_id)
            session_id = str(uuid.uuid4())
            await self.kv.put(f"session:{session_id}:owner", user_id, skip_if_exists=True)
            await self.kv.put(key, [*active, session_id])
        return session_id

    async def owner(self, session_id: str) -> str | None:
        return await self.kv.get(f"session:{session_id}:owner")

    async def delete_session(self, user_id: str, session_id: str) -> None:
        """Forget the session and free its slots. Does nothing if `user_id` doesn't own it.

        Run keys stay, so an agent that is still stopping can read its cancelled flag.
        """
        if await self.owner(session_id) != user_id:
            return
        key = f"user:{user_id}:sessions"
        async with self._lock(key):
            sessions = await self.kv.get(key, [])
            await self.kv.put(key, [s for s in sessions if s != session_id])
        for name in ("owner", "runs", "desktop", "conversation"):
            await self.kv.pop(f"session:{session_id}:{name}")
        await self.release_desktop_slot(session_id)

    # Desktop slots: the cap across all users

    async def claim_desktop_slot(self, session_id: str) -> bool:
        """Claim (or renew) one of MAX_ACTIVE_DESKTOPS slots. False when all are taken.

        There is one key per slot, so "put if absent" makes the cap hold across containers. A
        claim lasts as long as a desktop can live, so a crash can't leak a slot for good.
        """
        async with self._lock(f"slot:{session_id}"):  # or two requests could take two slots
            return await self._claim_desktop_slot(session_id)

    async def _claim_desktop_slot(self, session_id: str) -> bool:
        if await self._renew_desktop_slot(session_id):
            return True
        for index in range(self._max_desktops):
            key = f"desktop_slot:{index}"
            claim = self._new_claim(session_id)
            if await self.kv.put(key, claim, skip_if_exists=True):
                return True
            held = await self.kv.get(key)
            if held is None or held["expires_at"] > self._clock():
                continue
            # Expired. The marker names this exact claim, so only one session can take it over.
            marker = f"{key}:taken:{held['claim_id']}"
            if await self.kv.put(marker, session_id, skip_if_exists=True):
                await self.kv.put(key, claim)
                return True
        return False

    async def release_desktop_slot(self, session_id: str) -> None:
        for key, held in await self._held_slots():
            if held["session_id"] == session_id:
                await self.kv.pop(key)

    async def _renew_desktop_slot(self, session_id: str) -> bool:
        for key, held in await self._held_slots():
            if held["session_id"] == session_id and held["expires_at"] > self._clock():
                await self.kv.put(key, self._new_claim(session_id))
                return True
        return False

    async def _held_slots(self) -> list[tuple[str, dict[str, Any]]]:
        keys = [f"desktop_slot:{index}" for index in range(self._max_desktops)]
        values = await asyncio.gather(*(self.kv.get(key) for key in keys))
        return [(key, held) for key, held in zip(keys, values, strict=True) if held]

    def _new_claim(self, session_id: str) -> dict[str, Any]:
        return {
            "session_id": session_id,
            "claim_id": uuid.uuid4().hex,
            "expires_at": self._clock() + config.DESKTOP_TIMEOUT_S,
        }

    # Runs

    async def save_request(self, request: RunRequest) -> bool:
        """Save a new run as queued. Returns False if the run id was already used."""
        created = await self.kv.put(
            f"run:{request.run_id}:request", request.model_dump(mode="json"), skip_if_exists=True
        )
        if not created:
            saved = await self.get_request(request.run_id)
            if saved is None or saved.session_id != request.session_id:
                return False
        # Also done for a repeat, in case the server died between these writes the first time.
        await asyncio.gather(
            self.kv.put(
                f"run:{request.run_id}:state",
                RunStatus().model_dump(mode="json"),
                skip_if_exists=True,
            ),
            self._add_to_session(request),
        )
        return created

    async def _add_to_session(self, request: RunRequest) -> None:
        key = f"session:{request.session_id}:runs"
        async with self._lock(key):
            runs = await self.kv.get(key, [])
            if request.run_id not in runs:
                await self.kv.put(key, [*runs, request.run_id])

    async def get_request(self, run_id: str) -> RunRequest | None:
        raw = await self.kv.get(f"run:{run_id}:request")
        return RunRequest.model_validate(raw) if raw is not None else None

    async def run_ids(self, session_id: str) -> list[str]:
        return await self.kv.get(f"session:{session_id}:runs", [])

    async def status(self, run_id: str) -> RunStatus | None:
        raw = await self.kv.get(f"run:{run_id}:state")
        return RunStatus.model_validate(raw) if raw is not None else None

    async def transition(
        self, run_id: str, state: RunState, message: str | None = None
    ) -> RunStatus:
        """Check a move and save it. After `queued`, only the agent calls this."""
        status = await self.status(run_id)
        if status is None:
            raise UnknownRun(run_id)
        moved = status.moved_to(state, message)
        await self.kv.put(f"run:{run_id}:state", moved.model_dump(mode="json"))
        return moved

    async def cancel(self, run_id: str) -> None:
        await self.kv.put(f"run:{run_id}:cancelled", True)

    async def is_cancelled(self, run_id: str) -> bool:
        return bool(await self.kv.get(f"run:{run_id}:cancelled", False))

    async def save_result(self, run_id: str, result: RunResult) -> bool:
        """Save the result once. Returns False, and keeps the first one, if there was one."""
        return await self.kv.put(
            f"run:{run_id}:result", result.model_dump(mode="json"), skip_if_exists=True
        )

    async def result(self, run_id: str) -> RunResult | None:
        raw = await self.kv.get(f"run:{run_id}:result")
        return RunResult.model_validate(raw) if raw is not None else None

    async def attempts(self, run_id: str) -> list[str]:
        return await self.kv.get(f"run:{run_id}:attempts", [])

    async def add_attempt(self, run_id: str) -> str:
        """Record a new attempt and return its id, which is also its StepPersistence run id."""
        attempts = await self.attempts(run_id)
        attempt_id = f"{run_id}-{len(attempts) + 1}-{uuid.uuid4().hex[:6]}"
        await self.kv.put(f"run:{run_id}:attempts", [*attempts, attempt_id])
        return attempt_id

    # Desktop and conversation (agent)

    async def desktop(self, session_id: str) -> DesktopRecord | None:
        raw = await self.kv.get(f"session:{session_id}:desktop")
        return DesktopRecord.model_validate(raw) if raw is not None else None

    async def save_desktop(self, session_id: str, record: DesktopRecord) -> None:
        await self.kv.put(f"session:{session_id}:desktop", record.model_dump(mode="json"))
        # The desktop starts its full lifetime now, perhaps long after the slot was claimed.
        await self._renew_desktop_slot(session_id)

    async def clear_desktop(self, session_id: str) -> None:
        """Forget a dead desktop. The slot stays, because the agent usually starts another."""
        await self.kv.pop(f"session:{session_id}:desktop")

    async def desktop_snapshot(self) -> DesktopSnapshot | None:
        raw = await self.kv.get("desktop_snapshot")
        return DesktopSnapshot.model_validate(raw) if raw is not None else None

    async def save_desktop_snapshot(self, snapshot: DesktopSnapshot) -> None:
        await self.kv.put("desktop_snapshot", snapshot.model_dump(mode="json"))

    async def conversation(self, session_id: str) -> bytes | None:
        return await self.kv.get(f"session:{session_id}:conversation")

    async def save_conversation(self, session_id: str, data: bytes) -> None:
        await self.kv.put(f"session:{session_id}:conversation", data)
