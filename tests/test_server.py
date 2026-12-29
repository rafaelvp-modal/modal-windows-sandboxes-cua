import asyncio
import contextlib
import json
import socket
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path

import httpx
import pytest
import uvicorn
from fastapi import FastAPI
from pydantic_ai_harness.step_persistence import StepEvent

from windows_cua.models import DesktopRecord, Flight, RunResult, RunState
from windows_cua.server import COOKIE, create_app, get_or_create_access_key
from windows_cua.state import MemoryKV, Store
from windows_cua.step_store import ModalDictStepStore


@dataclass
class World:
    """The app plus fakes for what Modal would do."""

    kv: MemoryKV = field(default_factory=MemoryKV)
    spawned: list[tuple[str, str]] = field(default_factory=list)
    terminated: list[str] = field(default_factory=list)
    warmed: list[str] = field(default_factory=list)
    spawn_error: Exception | None = None
    live_view_error: Exception | None = None

    def __post_init__(self) -> None:
        self.store = Store(self.kv, max_active_desktops=2)
        self.steps = ModalDictStepStore(self.kv)

    async def spawn(self, session_id: str, run_id: str) -> None:
        await asyncio.sleep(0)
        if self.spawn_error:
            raise self.spawn_error
        self.spawned.append((session_id, run_id))

    async def warm_up(self, session_id: str) -> None:
        if self.spawn_error:
            raise self.spawn_error
        self.warmed.append(session_id)

    async def live_view_url(self, sandbox_id: str) -> str:
        if self.live_view_error:
            raise self.live_view_error
        return f"wss://{sandbox_id}.example/?_modal_connect_token=t"

    async def terminate(self, sandbox_id: str) -> None:
        self.terminated.append(sandbox_id)

    def app(self, **kwargs) -> FastAPI:
        options = {"secure_cookies": False, "poll_s": 0.01, "ping_s": 5, "max_s": 5} | kwargs
        return create_app(
            self.store,
            self.kv,
            spawn=self.spawn,
            live_view_url=self.live_view_url,
            terminate_desktop=self.terminate,
            warm_up=self.warm_up,
            **options,
        )

    async def step(self, attempt: str, n: int, kind: str = "tool_call_started", call="c") -> None:
        await self.steps.append_event(
            StepEvent(
                run_id=attempt,
                kind=kind,
                step_index=n,
                tool_call_id=call,
                tool_name="computer",
                idempotency_key=f"{n}:{kind}",
            )
        )


@pytest.fixture
def world() -> World:
    return World()


def client(app: FastAPI) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


async def sign_in(world: World, http: httpx.AsyncClient) -> httpx.AsyncClient:
    key = await get_or_create_access_key(world.kv)
    assert (await http.post("/api/auth", json={"key": key})).status_code == 204
    return http


async def start(http: httpx.AsyncClient, message: str = "flights") -> tuple[str, str]:
    sid = (await http.post("/api/sessions")).json()["session_id"]
    rid = str(uuid.uuid4())
    response = await http.post(
        f"/api/sessions/{sid}/runs", json={"run_id": rid, "message": message}
    )
    assert response.status_code == 202
    return sid, rid


@contextlib.asynccontextmanager
async def serve(app: FastAPI) -> AsyncIterator[str]:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
    task = asyncio.create_task(server.serve(sockets=[sock]))
    while not server.started:
        await asyncio.sleep(0.01)
    try:
        yield f"http://127.0.0.1:{sock.getsockname()[1]}"
    finally:
        server.should_exit = True
        await task


def parse(text: str) -> list[tuple[str, str, dict]]:
    events = []
    for block in text.split("\n\n"):
        lines = dict(line.split(": ", 1) for line in block.splitlines() if not line.startswith(":"))
        if "event" in lines:
            events.append((lines["id"], lines["event"], json.loads(lines["data"])))
    return events


def brief(events: list[tuple[str, str, dict]]) -> list[str]:
    return [d["state"] if kind == "state_changed" else d["status"] for _, kind, d in events]


# Auth


async def test_auth(world: World) -> None:
    key = await get_or_create_access_key(world.kv)
    assert key == await get_or_create_access_key(world.kv)
    async with client(world.app(secure_cookies=True)) as http:
        assert (await http.post("/api/sessions")).status_code == 401
        assert (await http.get("/api/me")).json() == {"authenticated": False}
        bad = await http.post("/api/auth", json={"key": "nope\u00e9"})
        assert bad.status_code == 401 and isinstance(bad.json()["detail"], str)
        good = await http.post("/api/auth", json={"key": key})
        cookie = good.headers["set-cookie"].lower()
        assert all(flag in cookie for flag in ("httponly", "secure", "samesite=lax"))


async def test_cookie_cannot_be_forged_and_signing_in_again_keeps_the_user(world: World) -> None:
    app = world.app()
    async with client(app) as http:
        await sign_in(world, http)
        sid, _ = await start(http)
        await sign_in(world, http)
        assert (await http.get(f"/api/sessions/{sid}")).status_code == 200
        user, expires, sig = http.cookies[COOKIE].split(".")
    for forged in (f"x{user}.{expires}.{sig}", f"{user}.{int(expires) + 1}.{sig}", "..", "a.1.é"):
        async with client(app) as http:
            response = await http.get("/api/me", headers={"cookie": f"{COOKIE}={forged}".encode()})
            assert response.json() == {"authenticated": False}


async def test_cross_site_writes_are_refused(world: World) -> None:
    async with client(world.app()) as http:
        await sign_in(world, http)
        for site, status in (("same-site", 403), ("cross-site", 403), ("same-origin", 201)):
            response = await http.post("/api/sessions", headers={"sec-fetch-site": site})
            assert response.status_code == status


# Ownership


async def test_second_user_gets_404_everywhere(world: World) -> None:
    app = world.app()
    async with client(app) as alice, client(app) as bob:
        await sign_in(world, alice)
        await sign_in(world, bob)
        sid, rid = await start(alice)
        await world.store.save_desktop(sid, DesktopRecord(sandbox_id="sb-1"))
        run = {"run_id": str(uuid.uuid4()), "message": "hi"}
        for method, path, body in (
            ("GET", f"/api/sessions/{sid}", None),
            ("DELETE", f"/api/sessions/{sid}", None),
            ("POST", f"/api/sessions/{sid}/runs", run),
            ("GET", f"/api/sessions/{sid}/desktop", None),
            ("GET", f"/api/runs/{rid}/events", None),
            ("POST", f"/api/runs/{rid}/cancel", None),
        ):
            assert (await bob.request(method, path, json=body)).status_code == 404, path
        assert not await world.store.is_cancelled(rid)
        assert world.terminated == []
        assert (await alice.get(f"/api/sessions/{sid}")).status_code == 200


# Sessions


async def test_session_limit_and_delete(world: World) -> None:
    async with client(world.app()) as http:
        await sign_in(world, http)
        sid, rid = await start(http)
        await world.store.save_desktop(sid, DesktopRecord(sandbox_id="sb-1"))
        assert (await http.post("/api/sessions")).status_code == 201
        assert (await http.post("/api/sessions")).status_code == 429
        assert (await http.delete(f"/api/sessions/{sid}")).status_code == 204
        assert world.terminated == ["sb-1"]
        assert await world.store.is_cancelled(rid)
        assert (await http.get(f"/api/sessions/{sid}")).status_code == 404
        assert (await http.get(f"/api/runs/{rid}/events")).status_code == 404
        assert (await http.post("/api/sessions")).status_code == 201


async def test_desktop_link(world: World) -> None:
    async with client(world.app()) as http:
        await sign_in(world, http)
        sid, _ = await start(http)
        path = f"/api/sessions/{sid}/desktop"
        assert (await http.get(path)).json() == {"status": "none"}
        await world.store.save_desktop(sid, DesktopRecord(sandbox_id="sb-1"))
        ready = await http.get(path)
        assert ready.headers["cache-control"] == "no-store"
        assert ready.json() == {
            "status": "ready",
            "ws_url": "wss://sb-1.example/?_modal_connect_token=t",
            "sandbox_id": "sb-1",
        }
        world.live_view_error = RuntimeError("gone")
        assert (await http.get(path)).json() == {"status": "none"}


# Runs


async def test_run_is_idempotent(world: World) -> None:
    async with client(world.app()) as http:
        await sign_in(world, http)
        sid = (await http.post("/api/sessions")).json()["session_id"]
        body = {"run_id": str(uuid.uuid4()), "message": " flights "}
        path = f"/api/sessions/{sid}/runs"
        responses = await asyncio.gather(*(http.post(path, json=body) for _ in range(4)))
        assert {r.status_code for r in responses} == {202}
        assert responses[0].json() == {"run_id": body["run_id"], "state": "queued"}
        assert world.spawned == [(sid, body["run_id"])]
        (run,) = (await http.get(f"/api/sessions/{sid}")).json()["runs"]
        assert (run["message"], run["state"], run["result"]) == ("flights", "queued", None)

        other = (await http.post("/api/sessions")).json()["session_id"]
        assert (await http.post(f"/api/sessions/{other}/runs", json=body)).status_code == 409
        assert len(world.spawned) == 1


@pytest.mark.parametrize(
    ("run_id", "message"),
    [
        ("not-a-uuid", "hi"),
        ("6ba7b810-9dad-11d1-80b4-00c04fd430c8", "hi"),  # version 1
        (str(uuid.uuid4()), "   "),
        (str(uuid.uuid4()), "x" * 2001),
    ],
)
async def test_bad_runs_are_refused(world: World, run_id: str, message: str) -> None:
    async with client(world.app()) as http:
        await sign_in(world, http)
        sid = (await http.post("/api/sessions")).json()["session_id"]
        body = {"run_id": run_id, "message": message}
        response = await http.post(f"/api/sessions/{sid}/runs", json=body)
        assert response.status_code == 422 and isinstance(response.json()["detail"], str)
    assert world.spawned == []


async def test_warming_up_is_for_the_owner_and_never_fails(world: World) -> None:
    app = world.app()
    async with client(app) as http, client(app) as other:
        await sign_in(world, http)
        await sign_in(world, other)
        sid = (await http.post("/api/sessions")).json()["session_id"]
        assert (await http.post(f"/api/sessions/{sid}/warm")).status_code == 202
        assert (await other.post(f"/api/sessions/{sid}/warm")).status_code == 404
        assert world.warmed == [sid]
        world.spawn_error = RuntimeError("modal is down")
        assert (await http.post(f"/api/sessions/{sid}/warm")).status_code == 202
    assert not any(key.startswith("desktop_slot:") for key in world.kv.data)


async def test_failed_spawn_fails_the_run_and_frees_the_slot(world: World) -> None:
    world.spawn_error = RuntimeError("modal is down")
    async with client(world.app()) as http:
        await sign_in(world, http)
        sid = (await http.post("/api/sessions")).json()["session_id"]
        body = {"run_id": str(uuid.uuid4()), "message": "hi"}
        response = await http.post(f"/api/sessions/{sid}/runs", json=body)
        assert response.status_code == 503 and "modal is down" not in response.text
        (run,) = (await http.get(f"/api/sessions/{sid}")).json()["runs"]
        assert run["state"] == "failed" and run["result"]["outcome"] == "failed"
        world.spawn_error = None
        again = await http.post(f"/api/sessions/{sid}/runs", json=body)
        assert again.json()["state"] == "failed" and world.spawned == []
    assert not any(key.startswith("desktop_slot:") for key in world.kv.data)


async def test_desktop_cap_across_users(world: World) -> None:
    app = world.app()
    async with client(app) as alice, client(app) as bob:
        await sign_in(world, alice)
        await sign_in(world, bob)
        sid, _ = await start(alice)
        await start(alice)
        bobs = (await bob.post("/api/sessions")).json()["session_id"]
        body = {"run_id": str(uuid.uuid4()), "message": "hi"}
        assert (await bob.post(f"/api/sessions/{bobs}/runs", json=body)).status_code == 429
        assert (await bob.get(f"/api/sessions/{bobs}")).json()["runs"] == []
        again = {"run_id": str(uuid.uuid4()), "message": "more"}
        assert (await alice.post(f"/api/sessions/{sid}/runs", json=again)).status_code == 202
        await alice.delete(f"/api/sessions/{sid}")
        assert (await bob.post(f"/api/sessions/{bobs}/runs", json=body)).status_code == 202


# SSE


async def finished_run(world: World, http: httpx.AsyncClient) -> str:
    """Two attempts: the first is killed during its second action."""
    _, rid = await start(http)
    await world.store.transition(rid, RunState.starting_desktop, "Starting Windows")
    await world.store.transition(rid, RunState.searching)
    first = await world.store.add_attempt(rid)
    await world.step(first, 1, call="a")
    await world.step(first, 1, "tool_call_completed", call="a")
    await world.step(first, 2, call="b")
    second = await world.store.add_attempt(rid)
    await world.step(second, 0, "run_started")
    await world.step(second, 1, call="a")
    await world.step(second, 1, "tool_call_completed", call="a")
    flight = Flight(airline="BA", departure="07:45", arrival="10:30", stops=0, price="£84")
    await world.store.save_result(rid, RunResult(outcome="done", flights=[flight]))
    await world.store.transition(rid, RunState.done)
    return rid


async def test_sse_replays_everything_and_resumes_from_any_id(world: World) -> None:
    async with client(world.app()) as http:
        await sign_in(world, http)
        rid = await finished_run(world, http)
        path = f"/api/runs/{rid}/events"
        response = await http.get(path)
        assert response.headers["content-type"].startswith("text/event-stream")
        assert response.headers["cache-control"] == "no-cache"
        assert response.headers["x-accel-buffering"] == "no"
        events = parse(response.text)
        # a, b, b closed as lost, then the second attempt
        assert [s for s in brief(events) if s in ("running", "done", "failed")][:-1] == (
            ["running", "done", "running", "failed", "done", "running", "done"]
        )
        assert events[-1][0] == "4-7"
        assert events[-1][2]["state"] == "done"
        assert events[-1][2]["result"]["flights"][0]["price"] == "£84"
        assert all(d.get("result") is None for _, _, d in events[:-1])
        ids = {d["tool_call_id"] for _, kind, d in events if kind == "step"}
        assert ids == {"0-a", "0-b", None, "1-a"}

        for i, (event_id, _, _) in enumerate(events[:-1]):
            rest = await http.get(path, headers={"last-event-id": event_id})
            assert parse(rest.text) == events[i + 1 :], event_id
        by_query = await http.get(path, params={"last_event_id": events[2][0]})
        assert parse(by_query.text) == events[3:]
        done = await http.get(path, headers={"last-event-id": events[-1][0]})
        assert done.status_code == 204
        for junk in ("junk", "99-99", "-1-0"):
            replay = await http.get(path, headers={"last-event-id": junk})
            assert parse(replay.text) == events


async def test_sse_live_with_reconnects_sees_each_event_once(world: World) -> None:
    """A run is written while a browser reads it over a real server, reconnecting all the time."""
    async with serve(world.app(max_s=0.05)) as url, httpx.AsyncClient(base_url=url) as http:
        await sign_in(world, http)
        _, rid = await start(http)

        async def agent() -> None:
            await world.store.transition(rid, RunState.starting_desktop)
            await world.store.transition(rid, RunState.searching)
            for _ in range(2):
                attempt = await world.store.add_attempt(rid)
                for n in range(20):
                    await world.step(attempt, n, call=f"{n}")
                    await asyncio.sleep(0.005)
                    await world.step(attempt, n, "tool_call_completed", call=f"{n}")
            await world.store.save_result(rid, RunResult(outcome="done"))
            await world.store.transition(rid, RunState.done)

        writing = asyncio.create_task(agent())
        events, connections = [], 0
        while not events or events[-1][2].get("state") != "done":
            headers = {"last-event-id": events[-1][0]} if events else {}
            response = await http.get(f"/api/runs/{rid}/events", headers=headers)
            events += parse(response.text)
            connections += 1
        await writing

    assert connections > 1
    states = [d["state"] for _, kind, d in events if kind == "state_changed"]
    assert states == ["queued", "starting_desktop", "searching", "done"]
    rows = [(d["tool_call_id"], d["status"]) for _, kind, d in events if kind == "step"]
    assert rows == [
        (f"{a}-{n}", status) for a in range(2) for n in range(20) for status in ("running", "done")
    ]


async def test_sse_pings_and_stops_when_the_browser_leaves(world: World) -> None:
    reads = 0
    status = world.store.status

    async def counted(run_id: str):
        nonlocal reads
        reads += 1
        return await status(run_id)

    world.store.status = counted
    app = world.app(ping_s=0.03, max_s=60)
    async with serve(app) as url, httpx.AsyncClient(base_url=url) as http:
        await sign_in(world, http)
        _, rid = await start(http)
        async with http.stream("GET", f"/api/runs/{rid}/events") as response:
            lines = response.aiter_lines()
            async with asyncio.timeout(3):
                async for line in lines:
                    if line == ": ping":
                        break
        await asyncio.sleep(0.1)
        after = reads
        await asyncio.sleep(0.2)
        assert reads == after


# Static files


async def test_static_files(world: World, tmp_path: Path) -> None:
    (tmp_path / "secret.txt").write_text("secret")
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<p>app</p>")
    (dist / "assets" / "a.js").write_text("js")
    (dist / "link.txt").symlink_to(tmp_path / "secret.txt")
    async with client(world.app(static_dir=dist)) as http:
        for path in ("/", "/chat/123", "/index.html"):
            page = await http.get(path)
            assert page.text == "<p>app</p>" and page.headers["cache-control"] == "no-cache"
            assert "wss://*.modal.host" in page.headers["content-security-policy"]
        asset = await http.get("/assets/a.js")
        assert asset.text == "js" and "immutable" in asset.headers["cache-control"]
        for path in ("/api", "/api/", "/api/nope", "/assets/missing.js"):
            missing = await http.get(path)
            assert missing.status_code == 404 and missing.json() == {"detail": "Not found"}, path
        for path in (
            "/../secret.txt",
            "/%2e%2e/secret.txt",
            "/..%2fsecret.txt",
            "/link.txt",
            "/%00",
            "/" + "a" * 5000,
            f"/{tmp_path}/secret.txt",
        ):
            assert "secret" not in (await http.get(path)).text, path
