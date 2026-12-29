"""Prove the published image, live view and MCP transport on a real Sandbox, then end it.

uv run --with websockets --with pillow python scripts/check_desktop.py [--lifecycle] [--png out.png]
"""

import argparse
import asyncio
import base64
import statistics
import struct
import sys
import time
import uuid
from datetime import timedelta
from pathlib import Path

import modal
import websockets
from fastmcp import Client
from PIL import Image

sys.path.insert(0, str(Path(__file__).parents[1]))
from windows_cua import desktop
from windows_cua.models import DesktopRecord, utcnow
from windows_cua.transport import SandboxExecTransport

CURSOR = 'Add-Type -A System.Windows.Forms; $p=[Windows.Forms.Cursor]::Position; "$($p.X),$($p.Y)"'
EDGE_PID = "(Get-Process msedge | Where-Object MainWindowTitle | Select-Object -First 1).Id"
SHOT = {"format": "jpeg", "quality": 60, "max_width": 1280, "image_only": True}
failures: list[str] = []


def check(name: str, ok: bool, detail: object = "") -> None:
    print(f"{'PASS' if ok else 'FAIL'}  {name}  {detail}", flush=True)
    if not ok:
        failures.append(name)


class MemoryStore:
    def __init__(self) -> None:
        self.record: DesktopRecord | None = None
        self.saved_at = 0.0

    async def desktop(self, sid: str) -> DesktopRecord | None:
        return self.record

    async def save_desktop(self, sid: str, record: DesktopRecord) -> None:
        self.record, self.saved_at = record, time.monotonic()


async def powershell(sb: modal.Sandbox, command: str) -> str:
    process = await sb.exec.aio("powershell", "-NoProfile", "-Command", command, timeout=50)
    text = await process.stdout.read.aio()
    await process.wait.aio()
    return text.strip()


def is_whole_jpeg(result: object) -> bool:
    images = [base64.b64decode(c.data) for c in result.content if c.type == "image"]
    return bool(images) and all(i[:2] == b"\xff\xd8" and i[-2:] == b"\xff\xd9" for i in images)


class Vnc:
    """Just enough RFB 3.8 to read raw frames and send input."""

    def __init__(self, ws: websockets.ClientConnection) -> None:
        self.ws, self.buffer = ws, bytearray()

    async def read(self, n: int) -> bytes:
        while len(self.buffer) < n:
            self.buffer.extend(await asyncio.wait_for(self.ws.recv(), 15))
        data = bytes(self.buffer[:n])
        del self.buffer[:n]
        return data

    async def handshake(self) -> None:
        await self.read(12)
        await self.ws.send(b"RFB 003.008\n")
        await self.read((await self.read(1))[0])
        await self.ws.send(b"\x01")
        if await self.read(4) != b"\0\0\0\0":
            raise RuntimeError("VNC refused the connection")
        await self.ws.send(b"\x01")
        self.size = struct.unpack(">HH", await self.read(4))
        await self.read(16)
        await self.read(struct.unpack(">I", await self.read(4))[0])
        await self.ws.send(struct.pack(">BBHi", 2, 0, 1, 0))

    async def frame(self) -> Image.Image:
        await self.ws.send(struct.pack(">BBHHHH", 3, 0, 0, 0, *self.size))
        image = Image.new("RGB", self.size)
        await self.read(2)
        for _ in range(struct.unpack(">H", await self.read(2))[0]):
            x, y, w, h, _ = struct.unpack(">HHHHi", await self.read(12))
            raw = await self.read(w * h * 4)
            image.paste(Image.frombytes("RGB", (w, h), raw, "raw", "BGRX"), (x, y))
        return image


async def check_view(sb: modal.Sandbox, png: str | None) -> None:
    url = await desktop.live_view_url(sb.object_id)
    try:
        async with websockets.connect(url.split("?")[0], subprotocols=["binary"], open_timeout=10):
            check("view needs a token", False, "connected without one")
    except websockets.InvalidStatus as error:
        check("view needs a token", True, f"HTTP {error.response.status_code}")
    async with websockets.connect(url, subprotocols=["binary"], max_size=None) as ws:
        vnc = Vnc(ws)
        await vnc.handshake()
        for _ in range(4):  # the first frame can be black
            image = await vnc.frame()
            colours = len(image.resize((192, 108)).getcolors(99999) or [])
            if colours > 5:
                break
            await asyncio.sleep(0.5)
        check("view isn't black", colours > 5, f"{vnc.size} {colours} colours")
        if png:
            image.save(png)
        before = await powershell(sb, CURSOR)
        for x, y in ((111, 222), (333, 444)):
            for buttons in (0, 1, 0):
                await ws.send(struct.pack(">BBHH", 5, buttons, x, y))
        await asyncio.sleep(1)
        after = await powershell(sb, CURSOR)
        check(
            "view can't move the mouse", before == after and "," in before, f"{before} -> {after}"
        )


async def check_agent(sb: modal.Sandbox) -> None:
    edge = await powershell(sb, EDGE_PID)
    started = time.monotonic()
    async with Client(SandboxExecTransport(sb)) as old:
        connected = time.monotonic() - started
        tools = {tool.name for tool in await old.list_tools()}
        check("MCP lists apps and computer", {"apps", "computer"} <= tools, f"{connected:.1f}s")
        await old.call_tool("apps", {"select": int(edge)})
        times, whole = [], 0
        for _ in range(10):
            started = time.monotonic()
            result = await old.call_tool("computer", SHOT)
            times.append(time.monotonic() - started)
            whole += is_whole_jpeg(result)
        check(
            "10 whole screenshots",
            whole == 10,
            f"{whole}/10, median {statistics.median(times):.2f}s",
        )

        await desktop.stop_drivers(sb)
        started = time.monotonic()
        try:
            await asyncio.wait_for(old.call_tool("computer", SHOT), 20)
            check("the old agent is cut off", False)
        except TimeoutError:
            check("the old agent is cut off", False, "hung")
        except Exception as error:  # noqa: BLE001
            detail = f"{type(error).__name__}: {error} in {time.monotonic() - started:.1f}s"
            check("the old agent is cut off", True, detail)
        async with Client(SandboxExecTransport(sb)) as new:
            await new.call_tool("apps", {"select": int(edge)})
            result = await new.call_tool("computer", SHOT)
            check("a second agent takes over", is_whole_jpeg(result))
            started = time.monotonic()
            await desktop.open_url(sb, "https://example.com")
            await asyncio.sleep(3)
            text = str((await new.call_tool("apps", {})).content)
            check(
                "open_url works", "Example Domain" in text, f"{time.monotonic() - started - 3:.1f}s"
            )
        started = time.monotonic()
    check("clean exit", True, f"{time.monotonic() - started:.1f}s")
    left = await powershell(sb, "@(Get-Process cua-driver* -EA SilentlyContinue).Count")
    check("no driver left behind", left == "0", left)
    check("Edge survived", edge == await powershell(sb, EDGE_PID) != "", f"pid {edge}")


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--app", default="windows-cua-build", help="a deployed app")
    parser.add_argument("--png", help="save the live view here")
    parser.add_argument("--lifecycle", action="store_true", help="also test replacing desktops")
    args = parser.parse_args()
    app = await modal.App.lookup.aio(args.app)
    store, sid, made = MemoryStore(), f"check-{uuid.uuid4().hex[:8]}", []

    async def ensure() -> tuple[modal.Sandbox, str]:
        started = time.monotonic()
        sb = await desktop.ensure_desktop(app, sid, store)
        made.append(sb.object_id)
        view, total = store.saved_at - started, time.monotonic() - started
        return sb, f"{sb.object_id} view {view:.1f}s, Edge {total:.1f}s"

    try:
        sb, detail = await ensure()
        check("fresh desktop", True, detail)
        await check_view(sb, args.png)
        await check_agent(sb)
        again, detail = await ensure()
        check("healthy desktop is reused", again.object_id == sb.object_id, detail)
        store.record = None
        again, detail = await ensure()
        check("reused without a record", again.object_id == sb.object_id, detail)
        if args.lifecycle:
            store.record.created_at = utcnow() - timedelta(minutes=50)
            newer, detail = await ensure()
            check("old desktop is replaced", newer.object_id != sb.object_id, detail)
            check("the old one has ended", not await desktop.is_alive(sb))
            async with Client(SandboxExecTransport(newer)) as client:
                await desktop.terminate_desktop(newer.object_id)
                try:
                    await asyncio.wait_for(client.call_tool("computer", SHOT), 40)
                    check("agent sees the desktop die", False)
                except TimeoutError:
                    check("agent sees the desktop die", False, "hung")
                except Exception as error:  # noqa: BLE001
                    check("agent sees the desktop die", True, f"{type(error).__name__}: {error}")
            for name, call in (
                ("live_view_url", lambda: desktop.live_view_url(newer.object_id)),
                ("stop_drivers", lambda: desktop.stop_drivers(newer)),
            ):
                try:
                    await call()
                    check(f"{name} on a dead desktop", False, "no error")
                except desktop.DesktopGone as error:
                    check(f"{name} on a dead desktop", True, error)
            last, detail = await ensure()
            check("dead desktop is replaced", last.object_id != newer.object_id, detail)
    finally:
        for sandbox_id in set(made):
            await desktop.terminate_desktop(sandbox_id)
        print(f"terminated {len(set(made))} sandboxes")
    if failures:
        sys.exit(f"{len(failures)} failed: {', '.join(failures)}")


if __name__ == "__main__":
    asyncio.run(main())
