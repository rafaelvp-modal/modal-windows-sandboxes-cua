"""MCP over `sandbox.exec()`: Cua Driver used as if it were a local stdio server."""

from __future__ import annotations

import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, suppress
from typing import Any, Unpack

import anyio
import modal
from fastmcp.client.transports.base import ClientTransport, SessionKwargs, TransportOptions
from mcp import ClientSession
from mcp.shared.message import SessionMessage
from mcp_types import jsonrpc_message_adapter

from windows_cua.config import AGENT_TIMEOUT_S
from windows_cua.desktop import CUA_DRIVER, stop_drivers

logger = logging.getLogger(__name__)

# The exec must outlive the agent call, or the driver would vanish mid-search.
EXEC_TIMEOUT_S = AGENT_TIMEOUT_S + 120
EXIT_GRACE_S = 5
DRIVER_ENV: dict[str, str | None] = {
    "CUA_DRIVER_RS_TELEMETRY_ENABLED": "false",
    "CUA_TELEMETRY_ENABLED": "false",
    "DO_NOT_TRACK": "1",
}


class SandboxExecTransport(ClientTransport):
    """Starts `cua-driver mcp` in the Sandbox, one JSON message per line each way.

    Single use: it opens one connection and never reconnects. If the driver ends, open requests
    fail with an MCP "connection closed" error and so does everything after. Each attempt needs a
    new transport, because a silent restart could let an old agent click again.
    """

    # Cua Driver speaks the handshake protocol, so skip fastmcp's probe for the newer one.
    legacy_only = True

    def __init__(self, sandbox: modal.Sandbox) -> None:
        self._sandbox = sandbox
        self._used = False

    @asynccontextmanager
    async def connect_session(
        self,
        *,
        transport_options: TransportOptions | None = None,
        **session_kwargs: Unpack[SessionKwargs],
    ) -> AsyncGenerator[ClientSession, None]:
        if self._used:
            raise RuntimeError("SandboxExecTransport never reconnects; make a new one per attempt")
        self._used = True
        options = transport_options or TransportOptions()
        async with (
            _driver_streams(self._sandbox) as (read, write),
            options.session_class(read, write, **session_kwargs) as session,
        ):
            yield session


@asynccontextmanager
async def _driver_streams(sandbox: modal.Sandbox) -> AsyncGenerator[tuple[Any, Any], None]:
    # By default the driver refuses keys and typing in Edge, so as not to disturb a person at
    # the desk. Nobody else uses this desktop.
    process = await sandbox.exec.aio(
        CUA_DRIVER, "mcp", "--foreground", timeout=EXEC_TIMEOUT_S, env=DRIVER_ENV, text=False
    )
    to_session, read_stream = anyio.create_memory_object_stream[SessionMessage | Exception](0)
    write_stream, from_session = anyio.create_memory_object_stream[SessionMessage](0)
    stdout_done = anyio.Event()
    closing = False

    async def read_stdout() -> None:
        """Pass on each line. After the session has gone, keep draining to the natural end:
        Modal's stream generators log tracebacks when they are abandoned half way."""
        pending: list[bytes] = []
        try:
            async with to_session:
                async for chunk in process.stdout:
                    if closing:
                        continue
                    # Chunks don't line up with messages, and a screenshot spans many of them.
                    pending.append(chunk)
                    if b"\n" not in chunk:
                        continue
                    *lines, rest = b"".join(pending).split(b"\n")
                    pending = [rest]
                    for line in filter(None, map(bytes.strip, lines)):
                        with suppress(anyio.BrokenResourceError, anyio.ClosedResourceError):
                            await to_session.send(_parse(line))
        except Exception as error:  # noqa: BLE001 - any failure ends the session
            if not closing:
                logger.warning("lost cua-driver's output: %s", type(error).__name__)
        finally:
            stdout_done.set()

    async def write_stdin() -> None:
        try:
            async with from_session:
                async for item in from_session:
                    text = item.message.model_dump_json(by_alias=True, exclude_unset=True)
                    process.stdin.write(text + "\n")
                    await process.stdin.drain.aio()
        except Exception as error:  # noqa: BLE001 - any failure ends the session
            if not closing and not stdout_done.is_set():
                logger.warning("lost cua-driver's input: %s", type(error).__name__)
            # The driver may still be alive, but it can't hear us: end the session, don't hang.
            await to_session.aclose()

    async with anyio.create_task_group() as tasks:
        tasks.start_soon(read_stdout)
        tasks.start_soon(write_stdin)
        try:
            yield read_stream, write_stream
        finally:
            closing = True
            with anyio.CancelScope(shield=True):
                read_stream.close()
                write_stream.close()
                await _stop(sandbox, process, stdout_done)
            tasks.cancel_scope.cancel()


async def _stop(sandbox: modal.Sandbox, process: Any, stdout_done: anyio.Event) -> None:
    """End of input asks the driver to exit; kill it if it doesn't. Every wait is bounded."""
    with suppress(Exception), anyio.move_on_after(EXIT_GRACE_S):
        process.stdin.write_eof()
        await process.stdin.drain.aio()
        await stdout_done.wait()
    if stdout_done.is_set():
        return
    # Ours is still running, so no newer attempt has taken over: it would have killed ours first.
    with suppress(Exception), anyio.move_on_after(EXIT_GRACE_S * 3):
        await stop_drivers(sandbox)
        await stdout_done.wait()


def _parse(line: bytes) -> SessionMessage | Exception:
    try:
        return SessionMessage(jsonrpc_message_adapter.validate_json(line, by_name=False))
    except ValueError as error:
        # Never log the line: it can hold a screenshot or page text.
        logger.warning("cua-driver sent a line that is not JSON-RPC (%d bytes)", len(line))
        return error
