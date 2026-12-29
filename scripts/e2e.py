"""End-to-end checks against the deployed app, through its public API.

uv run --with httpx python scripts/e2e.py search "Flights from London to Lisbon on 10 February"
uv run --with httpx python scripts/e2e.py stop | lost | kill-agent | kill-server | queue | parallel | reconnect
"""

import asyncio
import json
import subprocess
import sys
import time
import uuid

import httpx
import modal

from windows_cua import config
from windows_cua.server import get_or_create_access_key
from windows_cua.state import ModalKV

MESSAGE = "Flights from London to Lisbon on 10 February 2027, one way"
state = modal.Dict.from_name(config.DICT_NAME, create_if_missing=True)


class User:
    def __init__(self, base: str) -> None:
        self.http = httpx.AsyncClient(base_url=base, timeout=httpx.Timeout(30, read=160))

    async def login(self) -> None:
        key = await get_or_create_access_key(ModalKV(state))
        (await self.http.post("/api/auth", json={"key": key})).raise_for_status()

    async def session(self) -> str:
        r = await self.http.post("/api/sessions")
        r.raise_for_status()
        return r.json()["session_id"]

    async def post(self, sid: str, message: str) -> str:
        rid, started = str(uuid.uuid4()), time.time()
        r = await self.http.post(
            f"/api/sessions/{sid}/runs", json={"run_id": rid, "message": message}
        )
        r.raise_for_status()
        print(f"POST run: {r.status_code} in {time.time() - started:.2f}s")
        return rid

    async def follow(self, rid: str, on_event=None, tag: str = "", last: str = "") -> dict:
        """Read the stream to its end, reconnecting like a browser. Returns the final event."""
        started, seen = time.time(), set()
        while True:
            try:
                final = await self._read(rid, last, seen, started, on_event, tag)
            except httpx.TransportError as error:
                print(f"{tag}(stream broke: {type(error).__name__})")
                await asyncio.sleep(1)
                final = None
            if final:
                return final
            last = max(seen, key=lambda i: [int(n) for n in i.split("-")], default="")
            print(f"{tag}{time.time() - started:6.1f}s (reconnecting after {last or 'nothing'})")

    async def _read(self, rid, last, seen, started, on_event, tag) -> dict | None:
        headers = {"Last-Event-ID": last} if last else {}
        async with self.http.stream("GET", f"/api/runs/{rid}/events", headers=headers) as r:
            if r.status_code >= 500:
                return None
            r.raise_for_status()
            async for line in r.aiter_lines():
                if line.startswith("id:"):
                    last = line[3:].strip()
                    assert last not in seen, f"duplicate event {last}"
                    seen.add(last)
                if not line.startswith("data:"):
                    continue
                e = json.loads(line[5:])
                what = e.get("state") or f"  {e['status']:<7} {e['text']}"
                print(f"{tag}{time.time() - started:6.1f}s {what} {e.get('message') or ''}")
                if on_event:
                    await on_event(e)
                if e.get("state") in ("done", "failed", "cancelled"):
                    return e
        return None

    async def close(self, sid: str) -> None:
        await self.http.delete(f"/api/sessions/{sid}")
        await self.http.aclose()


def show(final: dict) -> None:
    result = final["result"]
    print(result["outcome"], "|", result["summary"], "|", result["error"] or "")
    for f in result["flights"]:
        print("  ", f["airline"], f["departure"], f["arrival"], f["stops"], f["price"])


def containers() -> set[str]:
    """Running containers of the deployed app. Run the kill tests on their own: they stop these."""
    cli = ["modal", "container", "list", "--json"]
    rows = json.loads(subprocess.run(cli, capture_output=True, text=True, check=True).stdout)
    return {row["container_id"] for row in rows if row["app_name"] == config.APP_NAME}


def once(match, action):
    """Run `action` the first time an event matches."""
    done = False

    async def on_event(e):
        nonlocal done
        if not done and match(e):
            done = True
            await action()

    return on_event


def acted(e) -> bool:
    return e["type"] == "step" and e["status"] == "done" and "open" not in e["text"].lower()


async def main(test: str, message: str) -> None:
    base = await modal.Function.from_name(config.APP_NAME, "web").get_web_url.aio()
    user = User(base)
    await user.login()
    sid = await user.session()
    try:
        if test == "search":
            show(await user.follow(await user.post(sid, message)))
        elif test == "stop":
            rid = await user.post(sid, message)

            async def stop():
                print("-> cancel", (await user.http.post(f"/api/runs/{rid}/cancel")).status_code)

            show(await user.follow(rid, once(acted, stop)))
        elif test == "lost":
            rid = await user.post(sid, message)

            async def lose():
                record = await state.get.aio(f"session:{sid}:desktop")
                sandbox_id = getattr(record, "sandbox_id", None) or record["sandbox_id"]
                await modal.Sandbox.from_id(sandbox_id).terminate.aio()
                print("-> terminated the Windows Sandbox")

            show(await user.follow(rid, once(acted, lose)))
        elif test in ("kill-agent", "kill-server"):
            before = containers()  # the web server only
            rid = await user.post(sid, message)

            async def kill():
                victims = before if test == "kill-server" else containers() - before
                for victim in victims:
                    stop = ["modal", "container", "stop", "-y", victim]
                    await asyncio.to_thread(subprocess.run, stop, check=False)
                print(f"-> stopped {len(victims)} container(s)")

            show(await user.follow(rid, once(acted, kill)))
        elif test == "queue":
            first = await user.post(sid, message)
            second = await user.post(sid, "What about the day after?")
            a, b = await asyncio.gather(user.follow(first, tag="A "), user.follow(second, tag="B "))
            show(a), show(b)
        elif test == "parallel":
            other = await user.session()
            runs = [await user.post(s, message) for s in (sid, other)]
            for final in await asyncio.gather(
                *(user.follow(r, tag=t) for r, t in zip(runs, ("A ", "B "), strict=True))
            ):
                show(final)
            await user.http.delete(f"/api/sessions/{other}")
        elif test == "reconnect":
            rid = await user.post(sid, message)
            await asyncio.sleep(25)  # nobody watching
            show(await user.follow(rid))
            stranger = User(base)
            await stranger.login()
            for path in (f"/api/sessions/{sid}", f"/api/sessions/{sid}/desktop"):
                print(
                    "stranger", path.split("/")[-1][:8], (await stranger.http.get(path)).status_code
                )
        else:
            sys.exit(__doc__)
    finally:
        await user.close(sid)


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else MESSAGE))
