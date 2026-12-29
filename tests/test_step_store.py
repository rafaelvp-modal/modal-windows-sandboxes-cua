import dataclasses
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from pydantic_ai import Agent, BinaryContent, ModelRetry
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.models.test import TestModel
from pydantic_ai_harness.step_persistence import (
    ContinuableSnapshot,
    RunRecord,
    StepEvent,
    StepPersistence,
    StepStore,
    ToolEffectRecord,
    continue_run,
)

from windows_cua.progress import AttemptProgress, describe_tool_call
from windows_cua.state import MemoryKV
from windows_cua.step_store import REMOVED_IMAGE, ModalDictStepStore

R = "run-1"


def event(n: int, **kwargs: Any) -> StepEvent:
    return StepEvent(
        **{"run_id": R, "kind": "tool_call_started", "step_index": n, "idempotency_key": f"{n}:k"}
        | kwargs
    )


def snapshot(n: int, messages: list[ModelMessage] | None = None, **kwargs: Any):
    return ContinuableSnapshot(
        run_id=R,
        step_index=n,
        messages=messages or [ModelRequest(parts=[UserPromptPart(f"m{n}")])],
        idempotency_key=f"{n}:{n}:x",
        **kwargs,
    )


def images(count: int, size: int) -> list[ModelMessage]:
    messages: list[ModelMessage] = []
    for i in range(count):
        shot = BinaryContent(bytes([i]) * size, media_type="image/png")
        messages += [
            ModelResponse(parts=[ToolCallPart("computer", {}, tool_call_id=str(i))]),
            ModelRequest(parts=[ToolReturnPart("computer", ["shot", shot], tool_call_id=str(i))]),
        ]
    return messages


def test_matches_the_protocol() -> None:
    assert isinstance(ModalDictStepStore(MemoryKV()), StepStore)


async def test_events_keep_order_drop_duplicates_and_read_incrementally() -> None:
    kv = MemoryKV()
    writer, reader = ModalDictStepStore(kv), ModalDictStepStore(kv)
    for n in (2, 0, 1):
        await writer.append_event(event(n, metadata={"a": "b"}))
    await writer.append_event(event(0))
    assert [e.step_index for e in await reader.list_events(run_id=R)] == [2, 0, 1]
    seen, position = await reader.events_since(R, 1)
    assert [e.step_index for e in seen] == [0, 1]
    assert await reader.events_since(R, position) == ([], position)

    restarted = ModalDictStepStore(kv)
    await restarted.append_event(event(1))
    await restarted.append_event(event(3))
    seen, _ = await reader.events_since(R, position)
    assert [e.step_index for e in seen] == [3]
    first = (await reader.list_events(run_id=R))[0]
    assert first.metadata == {"a": "b"} and first.timestamp.tzinfo is not None


async def test_events_without_a_key_are_all_kept() -> None:
    store = ModalDictStepStore(MemoryKV())
    for _ in range(2):
        await store.append_event(event(1, idempotency_key=None))
    assert len(await store.list_events(run_id=R)) == 2


async def test_snapshots_are_pruned_but_a_complete_one_survives() -> None:
    kv = MemoryKV()
    store = ModalDictStepStore(kv, max_snapshots=2)
    await store.save_snapshot(snapshot(0))
    await store.save_snapshot(snapshot(1))
    for n in (2, 3, 4):
        await store.save_snapshot(snapshot(n, state="interrupted"))
    latest = await store.latest_snapshot(run_id=R)
    newest = await store.latest_snapshot(run_id=R, include_interrupted=True)
    assert latest and latest.step_index == 1
    assert newest and newest.step_index == 4
    assert sum(":snapshot:" in key for key in kv.data) == 3

    await store.save_snapshot(snapshot(0))  # replay of a pruned one
    await store.save_snapshot(snapshot(4))  # replay of the newest
    assert sum(":snapshot:" in key for key in kv.data) == 3
    assert await store.latest_snapshot(run_id="other") is None


async def test_oversized_snapshot_loses_its_oldest_images_only() -> None:
    store = ModalDictStepStore(MemoryKV(), max_snapshot_bytes=30_000)
    messages = images(4, 9_000)
    before = repr(messages)
    await store.save_snapshot(snapshot(0, messages))
    assert repr(messages) == before
    saved = await store.latest_snapshot(run_id=R)
    assert saved
    contents = [m.parts[0].content for m in saved.messages if isinstance(m, ModelRequest)]
    kept = [any(isinstance(c, BinaryContent) for c in content) for content in contents]
    assert kept == [False, False, True, True]
    assert contents[0] == ["shot", REMOVED_IMAGE]


async def test_snapshot_too_large_without_images_keeps_the_previous_one() -> None:
    store = ModalDictStepStore(MemoryKV(), max_snapshot_bytes=2_000)
    await store.save_snapshot(snapshot(0))
    await store.save_snapshot(snapshot(1, [ModelRequest(parts=[UserPromptPart("x" * 5_000)])]))
    latest = await store.latest_snapshot(run_id=R)
    assert latest and latest.step_index == 0


async def test_runs() -> None:
    store = ModalDictStepStore(MemoryKV())
    now = datetime.now(UTC)
    late = RunRecord(run_id="b", conversation_id="c", parent_run_id="p", started_at=now)
    early = RunRecord(run_id="a", conversation_id="c", started_at=now - timedelta(seconds=9))
    await store.register_run(late)
    await store.register_run(early)
    assert await store.get_run(run_id="b") == late
    assert await store.get_run(run_id="zzz") is None
    assert await store.list_runs(conversation_id="c") == [early, late]
    assert await store.list_runs(parent_run_id="p") == [late]
    assert await store.list_runs(parent_run_id="p", conversation_id="other") == []
    with pytest.raises(ValueError, match="already registered"):
        await store.register_run(late)


async def test_tool_effects() -> None:
    store = ModalDictStepStore(MemoryKV())
    started = ToolEffectRecord(tool_call_id="1", tool_name="t", run_id=R, status="started")
    other = dataclasses.replace(started, tool_call_id="2")
    await store.record_tool_effect(started)
    await store.record_tool_effect(other)
    await store.record_tool_effect(dataclasses.replace(started, status="completed"))
    assert await store.list_unresolved_tool_effects(run_id=R) == [other]
    effect = await store.get_tool_effect(run_id=R, tool_call_id="1")
    assert effect and effect.status == "completed"
    assert await store.get_tool_effect(run_id=R, tool_call_id="3") is None


@dataclasses.dataclass
class Describe(AbstractCapability[Any]):
    """What the agent needs to do for detailed progress text."""

    store: ModalDictStepStore

    async def before_tool_execute(self, ctx, *, call, tool_def, args):
        self.store.describe_call(R, call.tool_call_id, describe_tool_call(tool_def.name, args))
        return args


async def test_real_agent_run_with_progress_and_continue_run() -> None:
    store = ModalDictStepStore(MemoryKV())
    calls = 0

    async def model(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        nonlocal calls
        calls += 1
        if calls == 1:
            return ModelResponse(parts=[ToolCallPart("open_url", {"url": "https://www.f.com/x"})])
        if calls == 2:
            return ModelResponse(parts=[ToolCallPart("computer", {"actions": []})])
        raise RuntimeError("secret detail")

    agent = Agent(
        FunctionModel(model),
        capabilities=[Describe(store), StepPersistence(store=store, run_id=R)],
    )

    @agent.tool_plain
    def open_url(url: str) -> str:
        return "opened"

    @agent.tool_plain
    def computer(actions: list[dict]) -> BinaryContent:
        raise ModelRetry("secret detail")

    with pytest.raises(RuntimeError):
        await agent.run("find flights", conversation_id="chat")

    rows = AttemptProgress(0).convert(await store.list_events(run_id=R))
    assert [(r.text, r.status) for r in rows] == [
        ("Opening f.com", "running"),
        ("Opening f.com", "done"),
        ("Looking at the screen", "running"),
        ("Looking at the screen", "failed"),
    ]
    assert rows[0].tool_call_id == rows[1].tool_call_id
    assert "secret" not in "".join(r.model_dump_json() for r in rows)

    history = await continue_run(store, run_id=R)
    resumed = Agent(
        TestModel(call_tools=[], custom_output_text="ok"),
        capabilities=[StepPersistence(store=store, run_id="run-2")],
    )
    result = await resumed.run("You were interrupted", message_history=history)
    assert result.output == "ok"
    assert len(await store.list_runs(conversation_id="chat")) >= 1
    final = await continue_run(store, run_id="run-2")
    assert isinstance(final[-1], ModelResponse) and final[-1].parts == [TextPart("ok")]


def test_attempt_progress_closes_lost_rows_and_marks_a_resume() -> None:
    progress = AttemptProgress(1)
    rows = progress.convert(
        [
            event(0, kind="run_started"),
            event(1, tool_call_id="c", tool_name="apps"),
            event(2, kind="model_request_started"),
        ]
    )
    assert [r.text for r in rows] == ["Picking the search up again", "Checking the open windows"]
    (closed,) = progress.finish()
    assert (closed.status, closed.tool_call_id) == ("failed", rows[1].tool_call_id)
    assert progress.finish() == []


@pytest.mark.parametrize(
    ("tool", "args", "text"),
    [
        ("computer", {}, "Looking at the screen"),
        ("computer", {"actions": [{"click": {"name": "Search"}}]}, "Clicking “Search”"),
        ("computer", {"actions": [{"click": {"point": [1, 2]}}]}, "Clicking on the page"),
        (
            "computer",
            {"actions": [{"click": {"row": 1}}, {"type": {"value": "London " * 20}}]},
            "Typing “London London London London London Lond…”",
        ),
        ("computer", {"actions": [{"scroll": {}}]}, "Scrolling the page"),
        ("computer", {"actions": ["junk"]}, "Working in the browser"),
        ("apps", {"launch": "Microsoft Edge"}, "Opening Microsoft Edge"),
        ("open_url", {"url": "http://[bad"}, "Opening the website"),
        ("something_else", {}, "Working on the desktop"),
    ],
)
def test_describe_tool_call(tool: str, args: dict[str, Any], text: str) -> None:
    assert describe_tool_call(tool, args) == text
