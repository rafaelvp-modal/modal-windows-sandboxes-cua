"""`run_search` end to end, with a fake desktop and pydantic-ai's FunctionModel."""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import pytest
from fastmcp.exceptions import McpError
from pydantic_ai.conversation import ConversationTypeAdapter
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import (
    BinaryContent,
    ModelMessage,
    ModelMessagesTypeAdapter,
    ModelRequest,
    ModelResponse,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai_harness.step_persistence import is_provider_valid
from test_scripted import JPEG, SITE, FakeDesktop

from windows_cua import agent, config, scripted
from windows_cua.desktop import DesktopGone
from windows_cua.models import DesktopRecord, RunRequest, RunResult, RunState
from windows_cua.scripted import FROM, SEARCH
from windows_cua.state import MemoryKV, Store
from windows_cua.step_store import ModalDictStepStore

MESSAGE = "Find flights from London to Lisbon on 2027-02-10"
ANSWER = {
    "summary": "Found one.",
    "flights": [
        {
            "airline": "A", "departure": "07:45", "arrival": "10:30", "stops": 0,
            "price": "£84", "link": "javascript:alert(1)",
        }
    ],
}  # fmt: skip


class Env:
    """A store, plus the desktops that ensure_desktop hands out one after another."""

    def __init__(self) -> None:
        self.kv = MemoryKV()
        self.store = Store(self.kv)
        self.desktops = [FakeDesktop("sb-1"), FakeDesktop("sb-2"), FakeDesktop("sb-3")]
        self.stopped_drivers: list[str] = []

    async def new_run(self, message: str = MESSAGE, session_id: str = "s1") -> str:
        run_id = str(uuid.uuid4())
        request = RunRequest(run_id=run_id, session_id=session_id, message=message)
        await self.kv.put(f"session:{session_id}:owner", "user-1")
        await self.store.save_request(request)
        return run_id

    async def search(self, run_id: str) -> RunResult:
        await agent.run_search(run_id, store=self.store, kv=self.kv, app=None)
        result = await self.store.result(run_id)
        assert result is not None
        assert await self.state(run_id) == RunState(result.outcome)
        return result

    async def state(self, run_id: str) -> RunState:
        status = await self.store.status(run_id)
        assert status is not None
        return status.state

    async def states(self, run_id: str) -> list[str]:
        status = await self.store.status(run_id)
        assert status is not None
        return [change.state.value for change in status.history]


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> Env:
    env = Env()

    async def ensure_desktop(app: Any, session_id: str, store: Store) -> FakeDesktop:
        found = next((d for d in env.desktops if d.alive), None)
        if found is None:
            raise DesktopGone("no desktop")
        await store.save_desktop(session_id, DesktopRecord(sandbox_id=found.object_id))
        return found

    async def stop_drivers(sandbox: FakeDesktop) -> None:
        env.stopped_drivers.append(sandbox.object_id)
        sandbox.selected = False

    async def open_url(sandbox: FakeDesktop, url: str) -> None:
        sandbox.open(url)

    async def is_alive(sandbox: FakeDesktop) -> bool:
        return sandbox.alive

    async def recorded_is_alive(record: DesktopRecord) -> bool:
        return any(d.alive for d in env.desktops if d.object_id == record.sandbox_id)

    fake = SimpleNamespace(
        ensure_desktop=ensure_desktop, stop_drivers=stop_drivers, open_url=open_url,
        is_alive=is_alive,
    )  # fmt: skip
    monkeypatch.setattr(agent, "desktop", fake)
    monkeypatch.setattr(agent, "recorded_desktop_is_alive", recorded_is_alive)
    monkeypatch.setattr(agent, "make_transport", lambda sandbox: sandbox.server())
    monkeypatch.setattr(agent, "CANCEL_POLL_S", 0.02)
    monkeypatch.setattr(scripted, "PACE_S", 0)
    monkeypatch.setattr(config, "MODEL_MODE", "scripted")
    monkeypatch.setenv("CUA_MOCK_SITE_URL", SITE)
    return env


def use_model(
    monkeypatch: pytest.MonkeyPatch, respond: Callable[[list[ModelMessage], AgentInfo], Any]
) -> None:
    monkeypatch.setattr(agent, "build_model", lambda: FunctionModel(respond))


def tool(name: str, args: dict[str, Any] | None = None) -> ModelResponse:
    return ModelResponse(parts=[ToolCallPart(name, args or {})])


def returns(messages: list[ModelMessage]) -> list[ToolReturnPart]:
    return [p for m in messages for p in m.parts if isinstance(p, ToolReturnPart)]


def die_on(count: int) -> Any:
    """A hook that ends the desktop on its `count`-th driver call."""

    async def hook(desktop: FakeDesktop, name: str, args: dict[str, Any]) -> None:
        if len(desktop.calls) >= count:
            desktop.alive = False
            raise McpError(-32000, "Connection closed")

    return hook


# Happy path


async def test_scripted_search_finishes(env: Env) -> None:
    run_id = await env.new_run()
    result = await env.search(run_id)
    assert result.outcome == "done", result.error
    assert [f.price for f in result.flights] == ["£78", "£111", "£124"]
    assert await env.states(run_id) == ["queued", "starting_desktop", "searching", "done"]
    shots = [args for name, args in env.desktops[0].calls if name == "computer"]
    assert all(a["format"] == "jpeg" and a["max_width"] == 1280 for a in shots)

    [attempt] = await env.store.attempts(run_id)
    events = await ModalDictStepStore(env.kv).list_events(run_id=attempt)
    details = [e.metadata.get("detail") for e in events if e.kind == "tool_call_started"]
    assert f"Clicking “{SEARCH}”" in details


async def test_only_wanted_tools_and_safe_links(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[ToolReturnPart] = []

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        assert {t.name for t in info.function_tools} == {"apps", "computer", "open_url"}
        assert "untrusted" in (info.instructions or "")
        done = returns(messages)
        seen[:] = done
        script = [
            tool("open_url", {"url": "file:///C:/secret"}),
            tool("apps", {"launch": "powershell"}),
            tool("computer"),  # fails: nothing is selected yet
            tool("final_result", ANSWER),
        ]
        return script[len(done)]

    use_model(monkeypatch, respond)
    result = await env.search(await env.new_run())
    assert result.outcome == "done", result.error
    assert result.flights[0].link is None
    assert [part.outcome for part in seen] == ["failed"] * 3
    assert "Use apps to select an app" in str(seen[2].content)
    assert env.desktops[0].opened == []


async def test_model_can_fix_arguments_the_driver_rejects(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def reject(desktop: FakeDesktop, name: str, args: dict[str, Any]) -> None:
        raise McpError(-32602, "unknown field")

    env.desktops[0].before_call = reject

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        if not (done := returns(messages)):
            return tool("apps")
        assert "unknown field" in str(done[0].content)
        return tool("final_result", ANSWER)

    use_model(monkeypatch, respond)
    run_id = await env.new_run()
    assert (await env.search(run_id)).outcome == "done"
    assert len(await env.store.attempts(run_id)) == 1


# Stop


def test_refusal_keeps_the_reason_and_view_but_not_the_screenshot() -> None:
    reply = ["No actions sent.", "stale", "Current view 4 · window 7", {"data": "x" * 9000}]
    text = agent._refusal_text(json.dumps(reply))
    assert text == "No actions sent.\nstale\nCurrent view 4 · window 7"
    assert agent._refusal_text("plain reason") == "plain reason"


async def test_cancelled_before_it_starts(env: Env) -> None:
    run_id = await env.new_run()
    await env.store.cancel(run_id)
    result = await env.search(run_id)
    assert result.outcome == "cancelled"
    assert await env.states(run_id) == ["queued", "cancelled"]
    assert env.stopped_drivers == []


async def test_stop_during_a_model_call(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    run_id = await env.new_run()

    async def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        if not returns(messages):
            return tool("apps", {"select": 42})
        await env.store.cancel(run_id)
        await asyncio.sleep(30)
        return tool("computer")

    use_model(monkeypatch, respond)
    result = await asyncio.wait_for(env.search(run_id), 5)
    assert result.outcome == "cancelled"
    assert [name for name, _ in env.desktops[0].calls] == ["apps"]


async def test_chat_deleted_during_boot_ends_the_desktop(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id = await env.new_run()
    request = await env.store.get_request(run_id)
    assert request is not None
    ended: list[str] = []

    async def boot(app: Any, session_id: str, store: Store) -> FakeDesktop:
        # The server finds no desktop to end, because it isn't saved yet.
        await store.cancel(run_id)
        await store.kv.pop(f"session:{session_id}:owner")
        await store.save_desktop(session_id, DesktopRecord(sandbox_id="sb-late"))
        return env.desktops[0]

    async def terminate(sandbox_id: str) -> None:
        ended.append(sandbox_id)

    monkeypatch.setattr(agent.desktop, "ensure_desktop", boot)
    monkeypatch.setattr(agent.desktop, "terminate_desktop", terminate, raising=False)
    result = await env.search(run_id)
    assert result.outcome == "cancelled"
    assert ended == ["sb-late"]
    assert await env.store.desktop(request.session_id) is None


async def test_stop_is_checked_before_each_action(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Even if the poll hasn't noticed yet, the next action doesn't run."""
    monkeypatch.setattr(agent, "CANCEL_POLL_S", 60)
    run_id = await env.new_run()

    async def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        await env.store.cancel(run_id)
        return tool("apps")

    use_model(monkeypatch, respond)
    assert (await env.search(run_id)).outcome == "cancelled"
    assert env.desktops[0].calls == []


# Resume


async def test_resume_after_a_kill_does_not_replay(env: Env) -> None:
    run_id = await env.new_run()
    desktop = env.desktops[0]
    reached = asyncio.Event()

    async def freeze(desktop: FakeDesktop, name: str, args: dict[str, Any]) -> None:
        if desktop.fields[FROM] and args.get("actions"):
            reached.set()
            await asyncio.sleep(60)

    desktop.before_call = freeze
    first = asyncio.create_task(agent.run_search(run_id, store=env.store, kv=env.kv, app=None))
    await asyncio.wait_for(reached.wait(), 5)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert await env.state(run_id) == RunState.searching
    desktop.before_call = None
    before = len(desktop.calls)

    result = await env.search(run_id)
    assert result.outcome == "done", result.error
    assert desktop.opened == [SITE], "the page must not be opened again"
    resumed = desktop.calls[before:]
    assert [name for name, _ in resumed[:3]] == ["apps", "apps", "computer"]
    assert "actions" not in resumed[2][1], "it must look before it acts"
    typed = [a["set"]["value"] for _, args in desktop.calls for a in args.get("actions", [])
             if "set" in a]  # fmt: skip
    assert typed.count("London") == 1
    assert desktop.clicks.count(SEARCH) == 1
    assert env.stopped_drivers == ["sb-1", "sb-1"]
    assert await env.states(run_id) == ["queued", "starting_desktop", "searching", "done"]
    assert len(await env.store.attempts(run_id)) == 2


async def test_finished_run_is_left_alone(env: Env) -> None:
    run_id = await env.new_run()
    await env.search(run_id)
    calls = len(env.desktops[0].calls)
    await env.search(run_id)
    assert len(env.desktops[0].calls) == calls
    assert len(await env.store.attempts(run_id)) == 1


@pytest.mark.parametrize("outcome", ["done", "failed", "cancelled"])
@pytest.mark.parametrize("state", ["queued", "starting_desktop", "searching"])
async def test_saved_result_without_a_final_state(env: Env, outcome: Any, state: str) -> None:
    run_id = await env.new_run()
    for step in ["starting_desktop", "searching"]:
        if state != "queued" and await env.state(run_id) != state:
            await env.store.transition(run_id, RunState(step))
    await env.store.save_result(run_id, RunResult(outcome=outcome))
    assert (await env.search(run_id)).outcome == outcome
    assert env.desktops[0].calls == []


# Lost desktops


async def test_lost_desktop_restarts_on_a_new_one(env: Env) -> None:
    env.desktops[0].before_call = die_on(5)
    run_id = await env.new_run()
    result = await env.search(run_id)
    assert result.outcome == "done", result.error
    assert await env.states(run_id) == [
        "queued", "starting_desktop", "searching", "starting_desktop", "searching", "done",
    ]  # fmt: skip
    status = await env.store.status(run_id)
    assert status is not None
    assert "new one" in (status.history[3].message or "")
    assert env.desktops[1].opened == [SITE], "a new desktop starts from the beginning"


async def test_three_lost_desktops_fail_the_run(env: Env) -> None:
    for desktop in env.desktops:
        desktop.before_call = die_on(2)
    run_id = await env.new_run()
    result = await env.search(run_id)
    assert result.outcome == "failed"
    assert "3 times" in (result.error or "")
    assert len(await env.store.attempts(run_id)) == 3


async def test_lost_driver_resumes_on_the_same_desktop(env: Env) -> None:
    desktop = env.desktops[0]
    real_transport = agent.make_transport
    broken: list[int] = []

    def transport(sandbox: FakeDesktop) -> Any:
        if not broken:
            broken.append(1)
            raise ConnectionError("exec failed")
        return real_transport(sandbox)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(agent, "make_transport", transport)
        run_id = await env.new_run()
        result = await env.search(run_id)
    assert result.outcome == "done", result.error
    assert env.stopped_drivers == ["sb-1", "sb-1"]
    assert desktop.opened == [SITE]


# Limits and setup errors


async def test_step_limit(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config, "MAX_STEPS", 3)
    use_model(monkeypatch, lambda messages, info: tool("apps"))
    result = await env.search(await env.new_run())
    assert result.outcome == "failed"
    assert "3 steps" in (result.error or "")


async def test_time_limit(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(agent, "TIMEOUT_MARGIN_S", config.AGENT_TIMEOUT_S - 0.2)

    async def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        await asyncio.sleep(30)
        return tool("apps")

    use_model(monkeypatch, respond)
    result = await asyncio.wait_for(env.search(await env.new_run()), 5)
    assert result.outcome == "failed"
    assert "15 minutes" in (result.error or "")


async def test_model_error_is_friendly(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        raise ModelHTTPError(503, "m", {"detail": "secret detail"})

    use_model(monkeypatch, respond)
    result = await env.search(await env.new_run())
    assert result.outcome == "failed"
    assert "isn't available" in (result.error or "")
    assert "secret" not in (result.error or "")


async def test_llm_mode_without_settings_fails_before_the_desktop(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config, "MODEL_MODE", "llm")
    monkeypatch.delenv("MODAL_PROXY_TOKEN_ID", raising=False)
    result = await env.search(await env.new_run())
    assert result.outcome == "failed"
    assert "isn't set up" in (result.error or "")
    assert env.stopped_drivers == []


def test_llm_mode_builds_an_openai_compatible_model(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config, "MODEL_MODE", "llm")
    monkeypatch.setattr(config, "MODEL_BASE_URL", "https://llm.example/v1")
    monkeypatch.setenv("MODAL_PROXY_TOKEN_ID", "id")
    monkeypatch.setenv("MODAL_PROXY_TOKEN_SECRET", "fake")
    model = agent.build_model()
    assert model.model_name == config.MODEL_NAME
    assert model.client.api_key == "id.fake"  # type: ignore[attr-defined]


def test_errors_are_logged_without_urls_or_tokens(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("MODAL_PROXY_TOKEN_SECRET", "fake-secret")
    agent._log_error("failed", ValueError("wss://host/?_modal_connect_token=abc and fake-secret"))
    assert "abc" not in caplog.text
    assert "fake-secret" not in caplog.text


# History


def screenshots(count: int) -> list[ModelMessage]:
    messages: list[ModelMessage] = [ModelRequest(parts=[UserPromptPart(MESSAGE)])]
    for i in range(count):
        call = ToolCallPart("computer", {}, tool_call_id=f"c{i}")
        content = [f"Current view {i} " + "x" * 5000, BinaryContent(JPEG, media_type="image/jpeg")]
        part = ToolReturnPart("computer", content, tool_call_id=f"c{i}")
        messages += [ModelResponse(parts=[call]), ModelRequest(parts=[part])]
    return messages


def count_images(messages: list[ModelMessage]) -> int:
    return sum(
        isinstance(item, BinaryContent)
        for part in returns(messages)
        for item in (part.content if isinstance(part.content, list) else [part.content])
    )


@pytest.mark.parametrize("keep", [0, 3])
def test_trimmed_history_stays_valid(keep: int) -> None:
    messages = screenshots(6)
    trimmed = agent.trim_history(messages, keep=keep)
    assert count_images(messages) == 6, "the original must not change"
    assert count_images(trimmed) == keep
    assert is_provider_valid(trimmed)
    assert agent.trim_history(trimmed, keep=keep) == trimmed
    texts = [part.content[0] for part in returns(trimmed)]
    assert [len(t) > 5000 for t in texts] == [False] * (6 - keep) + [True] * keep
    data = ModelMessagesTypeAdapter.dump_json(trimmed)
    assert count_images(ModelMessagesTypeAdapter.validate_json(data)) == keep


async def test_model_sees_only_the_latest_screenshots(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[int] = []

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        seen.append(count_images(messages))
        if len(seen) == 1:
            return tool("apps", {"select": 42})
        return tool("computer") if len(seen) < 8 else tool("final_result", ANSWER)

    use_model(monkeypatch, respond)
    assert (await env.search(await env.new_run())).outcome == "done"
    assert seen == [0, 0, 1, 2, 3, 3, 3, 3]


async def test_follow_up_continues_the_conversation(env: Env) -> None:
    await env.search(await env.new_run())
    data = await env.store.conversation("s1")
    assert data is not None
    saved = ConversationTypeAdapter.validate_json(data)
    assert saved.conversation_id == "s1"
    assert count_images(saved.messages) == 0
    assert is_provider_valid(saved.messages)

    second = await env.new_run("What about the day after?")
    result = await env.search(second)
    assert result.outcome == "done", result.error
    assert "London to Lisbon on 11 February 2027" in result.summary
    assert env.desktops[0].opened == [SITE, SITE]
    status = await env.store.status(second)
    assert status is not None and status.history[1].message == "Using the open desktop"


async def test_failed_search_keeps_the_old_conversation(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    await env.search(await env.new_run())
    before = await env.store.conversation("s1")
    monkeypatch.setattr(config, "MAX_STEPS", 2)
    assert (await env.search(await env.new_run())).outcome == "failed"
    assert await env.store.conversation("s1") == before
