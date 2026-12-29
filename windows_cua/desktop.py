"""Find, start and stop the Windows desktop that belongs to a chat session."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any, Protocol
from urllib.parse import quote, urlsplit, urlunsplit

import modal
from modal.exception import (
    AlreadyExistsError,
    ConflictError,
    ExecTimeoutError,
    NotFoundError,
    SandboxTerminatedError,
    SandboxTimeoutError,
)

from windows_cua import config
from windows_cua.models import DesktopRecord, DesktopSnapshot, utcnow

logger = logging.getLogger(__name__)

CUA_DRIVER = r"C:\Users\Administrator\AppData\Local\Programs\Cua\cua-driver\bin\cua-driver.exe"
EDGE = r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"

CREATED_TAG = "created_at"
READY_TIMEOUT_S = 90
NAME_FREE_TIMEOUT_S = 60
SNAPSHOT_SETTLE_S = 10  # Edge and Windows are still busy just after they appear
SNAPSHOT_SPEC = f"{config.DESKTOP_IMAGE} {config.DESKTOP_CPU} {config.DESKTOP_MEMORY_MIB}"

# scripts/setup_desktop.ps1 registers both tasks. Starting one that already runs does nothing.
_START_VIEW = f"""
$end = (Get-Date).AddSeconds({READY_TIMEOUT_S - 10})
Start-ScheduledTask desktop-view, desktop-edge
while ((Get-Date) -lt $end) {{
  $ports = (Get-NetTCPConnection -State Listen -ErrorAction SilentlyContinue).LocalPort
  if (($ports -contains {config.VNC_PORT}) -and ($ports -contains 5900)) {{ exit 0 }}
  Start-Sleep -Milliseconds 250
}}
exit 1
"""
# Any window counts, with a title or not: after a search, Windows may report one of Edge's untitled
# popups as its main window. If Edge has none for 10 seconds, it is restarted, not the desktop.
_START_EDGE = """
$start = Get-Date
$restarted = $false
while (((Get-Date) - $start).TotalSeconds -lt 45) {
  $edge = Get-Process msedge -ErrorAction SilentlyContinue
  if ($edge | Where-Object MainWindowHandle) { exit 0 }
  if ($edge -and -not $restarted -and ((Get-Date) - $start).TotalSeconds -gt 10) {
    $edge | Stop-Process -Force -ErrorAction SilentlyContinue
    Stop-ScheduledTask desktop-edge
    $restarted = $true
  }
  Start-ScheduledTask desktop-edge
  Start-Sleep -Milliseconds 250
}
exit 1
"""


class DesktopGone(Exception):
    """The Sandbox has ended or can't be found: the search must start again on a new one."""


class DesktopStore(Protocol):
    async def desktop(self, sid: str) -> DesktopRecord | None: ...
    async def save_desktop(self, sid: str, record: DesktopRecord) -> None: ...
    async def desktop_snapshot(self) -> DesktopSnapshot | None: ...


async def ensure_desktop(app: modal.App, session_id: str, store: DesktopStore) -> modal.Sandbox:
    """Return a ready desktop for the session, reusing `win-{session_id}` if it has time left.

    The record is saved once the live view is up, before Edge is, so the browser can watch it start.
    """
    name = f"win-{session_id}"
    sb, created_at = await _find(app, name, await store.desktop(session_id))
    if sb is not None:
        try:
            await _start(sb, _START_VIEW, "the live view")
        except DesktopGone:
            await _terminate(sb)
            sb = None
    if sb is None:
        sb, created_at = await _restore(app, name, store)
    if sb is None:
        sb, created_at = await _create(app, name)
        try:
            await _start(sb, _START_VIEW, "the live view")
        except BaseException:
            await asyncio.shield(_terminate(sb))  # nobody else knows this VM exists
            raise
    await store.save_desktop(
        session_id, DesktopRecord(sandbox_id=sb.object_id, created_at=created_at)
    )
    try:
        await _start(sb, _START_EDGE, "Edge")
    except DesktopGone:
        await _terminate(sb)  # so the next attempt gets a new one, not this one again
        raise
    return sb


async def take_snapshot(app: modal.App) -> DesktopSnapshot:
    """Boot a desktop, wait until it is idle, and save its memory. No user has ever touched it.

    A restored Sandbox belongs to the app of the one it was made from, so pass the deployed app.
    """
    created_at = utcnow()
    sb = await modal.Sandbox.create.aio(
        app=app, _experimental_enable_snapshot=True, **_desktop_options()
    )
    try:
        await _start(sb, _START_VIEW, "the live view")
        await _start(sb, _START_EDGE, "Edge")
        await asyncio.sleep(SNAPSHOT_SETTLE_S)
        snapshot = await sb._experimental_snapshot.aio()
    finally:
        await asyncio.shield(_terminate(sb))
    return DesktopSnapshot(
        snapshot_id=snapshot.object_id, spec=SNAPSHOT_SPEC, created_at=created_at
    )


async def stop_drivers(sb: modal.Sandbox) -> None:
    """Kill every Cua Driver process, and nothing they started: Edge must survive."""
    await _run(sb, "taskkill", "/F", "/FI", "IMAGENAME eq cua-driver*")


async def open_url(sb: modal.Sandbox, url: str) -> None:
    """Open an http(s) URL in a new Edge tab."""
    if urlsplit(url).scheme not in ("http", "https"):  # also stops "--flags"
        raise ValueError("only http and https URLs can be opened")
    await _start(sb, _START_EDGE, "Edge")
    # Edge is running, so this process hands the URL over and exits.
    await _run(sb, EDGE, url)


async def live_view_url(sandbox_id: str) -> str:
    """A new wss:// URL for the view-only desktop. It holds a token: never log it."""
    async with _gone_if_ended():
        sb = modal.Sandbox.from_id(sandbox_id)
        if await sb.poll.aio() is not None:
            raise DesktopGone("the desktop has ended")
        creds = await sb.create_connect_token.aio(port=config.VNC_PORT)
    host = urlsplit(creds.url).netloc
    return urlunsplit(("wss", host, "/", f"_modal_connect_token={quote(creds.token)}", ""))


async def is_alive(sb: modal.Sandbox) -> bool:
    try:
        async with _gone_if_ended():
            return await sb.poll.aio() is None
    except DesktopGone:
        return False


async def terminate_desktop(sandbox_id: str) -> None:
    """End the Sandbox. Fine to call for one that has already ended."""
    await _terminate(modal.Sandbox.from_id(sandbox_id))


async def _find(
    app: modal.App, name: str, record: DesktopRecord | None
) -> tuple[modal.Sandbox | None, datetime]:
    """The running Sandbox with this name, unless it is too old, in which case it is ended."""
    try:
        sb = await modal.Sandbox.from_name.aio(app.name, name)
        if record is not None and record.sandbox_id == sb.object_id:
            created_at = record.created_at
        else:  # an earlier attempt stopped before it saved the record
            created_at = _parse_time((await sb.get_tags.aio()).get(CREATED_TAG))
    except NotFoundError:
        return None, utcnow()
    age = (utcnow() - created_at).total_seconds() if created_at else float("inf")
    if config.DESKTOP_TIMEOUT_S - age >= config.DESKTOP_MIN_REMAINING_S and await is_alive(sb):
        return sb, created_at
    logger.info("replacing desktop %s", sb.object_id)
    await _terminate(sb)
    return None, utcnow()


async def _restore(
    app: modal.App, name: str, store: DesktopStore
) -> tuple[modal.Sandbox | None, datetime]:
    """A desktop from the latest snapshot, with its live view up. None means: boot one instead."""
    created_at = utcnow()
    sb: modal.Sandbox | None = None
    try:
        saved = await store.desktop_snapshot()
        if saved is None or saved.spec != SNAPSHOT_SPEC:
            return None, created_at
        if (created_at - saved.created_at).total_seconds() > config.SNAPSHOT_MAX_AGE_S:
            return None, created_at
        async with asyncio.timeout(config.RESTORE_TIMEOUT_S):
            snapshot = modal.SandboxSnapshot.from_id(saved.snapshot_id)
            sb = await modal.Sandbox._experimental_from_snapshot.aio(snapshot, name=name)
            # Tags don't come with the snapshot.
            await asyncio.gather(
                sb.set_tags.aio({CREATED_TAG: created_at.isoformat()}),
                _start(sb, _START_VIEW, "the live view"),
            )
        return sb, created_at
    except AlreadyExistsError:  # the old one is still shutting down: _create waits for the name
        return None, created_at
    except Exception as error:  # noqa: BLE001 - a normal boot still works
        logger.warning("could not restore a desktop (%s), booting one", type(error).__name__)
        await _terminate_named(app, name, sb)
        return None, created_at
    except BaseException:
        await asyncio.shield(_terminate_named(app, name, sb))
        raise


async def _terminate_named(app: modal.App, name: str, sb: modal.Sandbox | None) -> None:
    """End a half-restored desktop, even if the call that made it never returned."""
    try:
        await _terminate(sb or await modal.Sandbox.from_name.aio(app.name, name))
    except NotFoundError:
        pass


def _desktop_options() -> dict[str, Any]:
    return {
        "image": modal.Image.from_name(config.DESKTOP_IMAGE),
        "cpu": config.DESKTOP_CPU,
        "memory": config.DESKTOP_MEMORY_MIB,
        "timeout": config.DESKTOP_TIMEOUT_S,
        "idle_timeout": config.DESKTOP_IDLE_TIMEOUT_S,
    }


async def _create(app: modal.App, name: str) -> tuple[modal.Sandbox, datetime]:
    deadline = time.monotonic() + NAME_FREE_TIMEOUT_S
    while True:
        created_at = utcnow()
        try:
            sb = await modal.Sandbox.create.aio(
                app=app,
                name=name,
                tags={CREATED_TAG: created_at.isoformat()},
                **_desktop_options(),
            )
            return sb, created_at
        except AlreadyExistsError:  # the old one is still shutting down
            if time.monotonic() > deadline:
                raise
            await asyncio.sleep(1)


async def _start(sb: modal.Sandbox, script: str, what: str) -> None:
    code = await _run(sb, "powershell", "-NoProfile", "-Command", script, timeout=READY_TIMEOUT_S)
    if code != 0:
        raise DesktopGone(f"{what} did not start")


async def _run(sb: modal.Sandbox, *command: str, timeout: int = 30) -> int:
    async with _gone_if_ended():
        process = await sb.exec.aio(*command, timeout=timeout)
        return await process.wait.aio()


async def _terminate(sb: modal.Sandbox) -> None:
    try:
        await sb.terminate.aio(wait=True)
    except (NotFoundError, SandboxTerminatedError, SandboxTimeoutError):
        pass


@asynccontextmanager
async def _gone_if_ended() -> AsyncGenerator[None, None]:
    try:
        yield
    except (
        NotFoundError,
        ConflictError,
        ExecTimeoutError,
        SandboxTerminatedError,
        SandboxTimeoutError,
    ) as error:
        raise DesktopGone(f"the desktop has ended ({type(error).__name__})") from error


def _parse_time(text: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(text) if text else None
    except ValueError:
        return None
