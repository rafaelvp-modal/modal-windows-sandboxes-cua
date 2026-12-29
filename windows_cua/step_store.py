"""A pydantic-ai-harness StepStore kept in a KV (a Modal Dict in production).

One agent process writes an attempt while the web server reads it, so:
- each event has its own key, and a count is written after it. A reader never sees a gap.
- a snapshot's payload is written before the index that names it, and removed after.

Only one process may write a given run id. `Store.add_attempt` gives each attempt its own.
"""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass, field, fields, is_dataclass, replace
from typing import Any

from pydantic import TypeAdapter
from pydantic_ai.messages import BinaryContent, ModelMessage, ModelMessagesTypeAdapter
from pydantic_ai_harness.step_persistence import (
    ContinuableSnapshot,
    RunRecord,
    StepEvent,
    ToolEffectRecord,
)

from windows_cua import config
from windows_cua.state import KV

log = logging.getLogger(__name__)

REMOVED_IMAGE = "[screenshot removed to save space]"
DETAIL = "detail"  # StepEvent.metadata key holding the text given to describe_call()

_events = TypeAdapter(StepEvent)
_runs = TypeAdapter(RunRecord)
_effects = TypeAdapter(ToolEffectRecord)


@dataclass
class _EventLog:
    count: int
    keys: set[str]


@dataclass
class _Writer:
    """What the writing process remembers about one run id."""

    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    events: _EventLog | None = None
    details: dict[str, str] = field(default_factory=dict)


class ModalDictStepStore:
    def __init__(
        self,
        kv: KV,
        *,
        max_snapshots: int = config.SNAPSHOTS_KEPT,
        max_snapshot_bytes: int = config.MAX_SNAPSHOT_BYTES,
    ) -> None:
        if max_snapshots < 1:
            raise ValueError("max_snapshots must be at least 1")
        self._kv = kv
        self._max_snapshots = max_snapshots
        self._max_snapshot_bytes = max_snapshot_bytes
        self._writers: defaultdict[str, _Writer] = defaultdict(_Writer)

    # Runs

    async def register_run(self, record: RunRecord) -> None:
        data = _runs.dump_python(record, mode="json")
        if not await self._kv.put(f"steps:{record.run_id}:run", data, skip_if_exists=True):
            raise ValueError(f"run id already registered: {record.run_id}")
        for kind, value in (
            ("conversation", record.conversation_id),
            ("parent", record.parent_run_id),
        ):
            if value is not None:
                key = f"steps-by-{kind}:{value}"
                await self._kv.put(key, [*await self._kv.get(key, []), record.run_id])

    async def get_run(self, *, run_id: str) -> RunRecord | None:
        data = await self._kv.get(f"steps:{run_id}:run")
        return _runs.validate_python(data) if data is not None else None

    async def list_runs(
        self, *, parent_run_id: str | None = None, conversation_id: str | None = None
    ) -> list[RunRecord]:
        if conversation_id is not None:
            key = f"steps-by-conversation:{conversation_id}"
        elif parent_run_id is not None:
            key = f"steps-by-parent:{parent_run_id}"
        else:
            # An index of every run would be written by all agents at once and lose entries.
            raise NotImplementedError("list_runs needs a conversation_id or a parent_run_id")
        ids = await self._kv.get(key, [])
        found = await asyncio.gather(*(self.get_run(run_id=run_id) for run_id in ids))
        matching = [
            r
            for r in found
            if r is not None
            and (parent_run_id is None or r.parent_run_id == parent_run_id)
            and (conversation_id is None or r.conversation_id == conversation_id)
        ]
        return sorted(matching, key=lambda r: r.started_at)

    # Events

    def describe_call(self, run_id: str, tool_call_id: str, text: str) -> None:
        """Set the text stored with this call's events, because a StepEvent has no arguments.

        Call it from a before_tool_execute hook that runs before StepPersistence's own.
        """
        self._writers[run_id].details[tool_call_id] = text

    async def append_event(self, event: StepEvent) -> None:
        run_id = event.run_id
        writer = self._writers[run_id]
        async with writer.lock:
            if writer.events is None:
                saved = await self.list_events(run_id=run_id)
                writer.events = _EventLog(
                    count=await self._kv.get(f"steps:{run_id}:event_count", 0),
                    keys={e.idempotency_key for e in saved if e.idempotency_key is not None},
                )
            if event.idempotency_key is not None and event.idempotency_key in writer.events.keys:
                return
            detail = writer.details.get(event.tool_call_id or "")
            if detail is not None:
                event = replace(event, metadata={**event.metadata, DETAIL: detail})
            index = writer.events.count
            data = _events.dump_python(event, mode="json")
            await self._kv.put(f"steps:{run_id}:event:{index}", data)
            await self._kv.put(f"steps:{run_id}:event_count", index + 1)
            writer.events.count = index + 1
            if event.idempotency_key is not None:
                writer.events.keys.add(event.idempotency_key)

    async def list_events(self, *, run_id: str) -> list[StepEvent]:
        events, _ = await self.events_since(run_id, 0)
        return events

    async def events_since(self, run_id: str, position: int) -> tuple[list[StepEvent], int]:
        """Return the events from `position` on, and the position to pass next time."""
        count = await self._kv.get(f"steps:{run_id}:event_count", 0)
        if count <= position:
            return [], position
        rows = await asyncio.gather(
            *(self._kv.get(f"steps:{run_id}:event:{i}") for i in range(position, count))
        )
        return [_events.validate_python(row) for row in rows if row is not None], count

    # Snapshots

    async def save_snapshot(self, snapshot: ContinuableSnapshot) -> None:
        run_id = snapshot.run_id
        async with self._writers[run_id].lock:
            index = await self._kv.get(f"steps:{run_id}:snapshots", [])
            if _already_saved(snapshot.idempotency_key, index):
                return
            messages = self._fit(snapshot.messages)
            if messages is None:
                log.warning("Skipped a snapshot of %s: too large even without images", run_id)
                return
            seq = index[-1]["seq"] + 1 if index else 0
            payload = {
                "step_index": snapshot.step_index,
                "conversation_id": snapshot.conversation_id,
                "parent_run_id": snapshot.parent_run_id,
                "agent_name": snapshot.agent_name,
                "timestamp": snapshot.timestamp,
                "state": snapshot.state,
                "idempotency_key": snapshot.idempotency_key,
                "messages": messages,
            }
            await self._kv.put(f"steps:{run_id}:snapshot:{seq}", payload)
            entry = {"seq": seq, "state": snapshot.state, "key": snapshot.idempotency_key}
            index = [*index, entry]
            kept = _retained(index, self._max_snapshots)
            await self._kv.put(f"steps:{run_id}:snapshots", kept)
            for old in index:
                if old not in kept:
                    await self._kv.pop(f"steps:{run_id}:snapshot:{old['seq']}")

    async def latest_snapshot(
        self, *, run_id: str, include_interrupted: bool = False
    ) -> ContinuableSnapshot | None:
        index = await self._kv.get(f"steps:{run_id}:snapshots", [])
        for entry in reversed(index):
            if entry["state"] != "complete" and not include_interrupted:
                continue
            payload = await self._kv.get(f"steps:{run_id}:snapshot:{entry['seq']}")
            if payload is not None:
                messages = ModelMessagesTypeAdapter.validate_json(payload.pop("messages"))
                return ContinuableSnapshot(run_id=run_id, messages=messages, **payload)
        return None

    def _fit(self, messages: list[ModelMessage]) -> bytes | None:
        """Serialise `messages`, dropping the oldest images first if they are over the limit."""
        data = ModelMessagesTypeAdapter.dump_json(messages)
        excess = len(data) - self._max_snapshot_bytes
        if excess <= 0:
            return data
        drop: set[int] = set()
        for image in _binaries(messages):
            if excess <= 0:
                break
            if id(image) not in drop:
                drop.add(id(image))
                excess -= len(image.data) * 4 // 3 - len(REMOVED_IMAGE)
        data = ModelMessagesTypeAdapter.dump_json(_without(messages, drop))
        if len(data) > self._max_snapshot_bytes:
            everything = {id(image) for image in _binaries(messages)}
            data = ModelMessagesTypeAdapter.dump_json(_without(messages, everything))
        return data if len(data) <= self._max_snapshot_bytes else None

    # Tool effects: one key per run id, because there are at most a few dozen small records

    async def record_tool_effect(self, record: ToolEffectRecord) -> None:
        key = f"steps:{record.run_id}:effects"
        async with self._writers[record.run_id].lock:
            effects = await self._kv.get(key, {})
            effects[record.tool_call_id] = _effects.dump_python(record, mode="json")
            await self._kv.put(key, effects)

    async def get_tool_effect(self, *, run_id: str, tool_call_id: str) -> ToolEffectRecord | None:
        data = (await self._kv.get(f"steps:{run_id}:effects", {})).get(tool_call_id)
        return _effects.validate_python(data) if data is not None else None

    async def list_unresolved_tool_effects(self, *, run_id: str) -> list[ToolEffectRecord]:
        effects = await self._kv.get(f"steps:{run_id}:effects", {})
        records = [_effects.validate_python(data) for data in effects.values()]
        return [r for r in records if r.status == "started"]


def _already_saved(key: str | None, index: list[dict[str, Any]]) -> bool:
    if key is None:
        return False
    if any(entry["key"] == key for entry in index):
        return True
    # StepPersistence keys start with a growing number, so a lower one is a replay whose
    # snapshot has since been pruned.
    number = _sequence(key)
    newest = _sequence(index[-1]["key"]) if index else None
    return number is not None and newest is not None and number < newest


def _sequence(key: str | None) -> int | None:
    prefix, separator, _ = (key or "").partition(":")
    return int(prefix) if separator and prefix.isdecimal() else None


def _retained(index: list[dict[str, Any]], keep: int) -> list[dict[str, Any]]:
    """The newest `keep`, plus the newest complete one: resuming needs it."""
    kept = index[-keep:]
    if not any(entry["state"] == "complete" for entry in kept):
        kept = [e for e in index if e["state"] == "complete"][-1:] + kept
    return kept


def _binaries(value: Any) -> Iterator[BinaryContent]:
    """Every BinaryContent inside `value`, oldest first."""
    if isinstance(value, BinaryContent):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _binaries(item)
    elif isinstance(value, list | tuple):
        for item in value:
            yield from _binaries(item)
    elif is_dataclass(value) and not isinstance(value, type):
        for name in ("parts", "content"):
            yield from _binaries(getattr(value, name, None))


def _without(value: Any, drop: set[int]) -> Any:
    """A copy of `value` with the BinaryContent objects in `drop` replaced by a short note."""
    if isinstance(value, BinaryContent):
        return REMOVED_IMAGE if id(value) in drop else value
    if isinstance(value, dict):
        return {key: _without(item, drop) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_without(item, drop) for item in value]
    if is_dataclass(value) and not isinstance(value, type):
        names = {f.name for f in fields(value) if f.init} & {"parts", "content"}
        return replace(value, **{name: _without(getattr(value, name), drop) for name in names})
    return value
