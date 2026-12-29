"""SandboxExecTransport against a fake Sandbox: no Modal, no Windows."""

import asyncio
import json
from types import SimpleNamespace

import pytest
from fastmcp import Client

from windows_cua import desktop
from windows_cua.config import AGENT_TIMEOUT_S
from windows_cua.transport import SandboxExecTransport

BIG = "x" * 50_000


class Aio:
    """Modal's `method.aio(...)` shape."""

    def __init__(self, function):
        self.aio = function


class FakeDriver:
    """A tiny MCP server behind Modal's process interface, sending stdout in odd-sized chunks."""

    def __init__(self, chunk=7, ignores_eof=False):
        self.chunk, self.ignores_eof = chunk, ignores_eof
        self.output: asyncio.Queue[bytes | Exception | None] = asyncio.Queue()
        self.buffer, self.eof, self.drained_to_end = b"", False, False
        self.stdin = SimpleNamespace(
            write=self._write, write_eof=self._write_eof, drain=Aio(self._drain)
        )
        self.stdout = self._stdout()

    def end(self, error=None):
        self.output.put_nowait(error)

    async def _stdout(self):
        while (item := await self.output.get()) is not None:
            if isinstance(item, Exception):
                raise item
            yield item
        self.drained_to_end = True

    def _write(self, data):
        self.buffer += data.encode()

    def _write_eof(self):
        self.eof = True

    async def _drain(self):
        lines, self.buffer = self.buffer.splitlines(), b""
        for line in lines:
            self._handle(json.loads(line))
        if self.eof and not self.ignores_eof:
            self.end()

    def _handle(self, message):
        method, params = message["method"], message.get("params", {})
        if method == "initialize":
            result = {
                "protocolVersion": params["protocolVersion"],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "fake", "version": "1"},
            }
        elif method == "tools/list":
            result = {"tools": [{"name": "computer", "inputSchema": {"type": "object"}}]}
        elif method == "tools/call" and params["arguments"].get("hang"):
            return
        elif method == "tools/call":
            result = {"content": [{"type": "text", "text": BIG + "é"}]}
        else:
            return
        reply = {"jsonrpc": "2.0", "id": message["id"], "result": result}
        data = json.dumps(reply, ensure_ascii=False).encode() + b"\r\n"
        for start in range(0, len(data), self.chunk):
            self.output.put_nowait(data[start : start + self.chunk])


class FakeSandbox:
    def __init__(self, driver):
        self.driver, self.commands = driver, []
        self.exec = Aio(self._exec)

    async def _exec(self, *command, **options):
        self.commands.append((command, options))
        if command[0] == "taskkill":
            self.driver.end()

            async def wait():
                return 0

            return SimpleNamespace(wait=Aio(wait))
        return self.driver


async def test_partial_chunks_become_whole_messages():
    driver = FakeDriver()
    sandbox = FakeSandbox(driver)
    async with Client(SandboxExecTransport(sandbox)) as client:
        assert [tool.name for tool in await client.list_tools()] == ["computer"]
        result = await client.call_tool("computer", {})
        assert result.content[0].text == BIG + "é"
    command, options = sandbox.commands[0]
    assert command == (desktop.CUA_DRIVER, "mcp", "--foreground")
    assert options["timeout"] > AGENT_TIMEOUT_S
    assert options["env"]["CUA_DRIVER_RS_TELEMETRY_ENABLED"] == "false"


async def test_many_messages_in_one_chunk_and_noise_between_them():
    driver = FakeDriver(chunk=10**9)
    driver.output.put_nowait(b"not json\n\n")
    async with Client(SandboxExecTransport(FakeSandbox(driver))) as client:
        results = await asyncio.gather(*(client.call_tool("computer", {}) for _ in range(5)))
        assert len(results) == 5


@pytest.mark.parametrize("error", [None, OSError("stream broke")])
async def test_a_dead_driver_fails_the_call_and_is_not_restarted(error):
    driver = FakeDriver()
    sandbox = FakeSandbox(driver)
    async with Client(SandboxExecTransport(sandbox)) as client:
        call = asyncio.create_task(client.call_tool("computer", {"hang": True}))
        await asyncio.sleep(0.05)
        driver.end(error)
        with pytest.raises(Exception, match="[Cc]losed"):
            await asyncio.wait_for(call, 2)
        with pytest.raises(Exception, match="[Cc]losed|not connected"):
            await asyncio.wait_for(client.call_tool("computer", {}), 2)
    assert [c[0][1] for c in sandbox.commands].count("mcp") == 1


async def test_exit_asks_the_driver_to_stop_and_reads_to_the_end():
    driver = FakeDriver()
    sandbox = FakeSandbox(driver)
    async with Client(SandboxExecTransport(sandbox)):
        pass
    assert driver.eof and driver.drained_to_end
    assert len(sandbox.commands) == 1  # it left by itself, so nothing was killed


async def test_a_driver_that_ignores_eof_is_killed(monkeypatch):
    monkeypatch.setattr("windows_cua.transport.EXIT_GRACE_S", 0.05)
    sandbox = FakeSandbox(FakeDriver(ignores_eof=True))
    async with Client(SandboxExecTransport(sandbox)):
        pass
    assert sandbox.commands[-1][0][0] == "taskkill"


async def test_a_transport_connects_only_once():
    transport = SandboxExecTransport(FakeSandbox(FakeDriver()))
    async with Client(transport):
        pass
    with pytest.raises(RuntimeError, match="never reconnects"):
        async with Client(transport):
            pass


@pytest.mark.parametrize("url", ["--headless", "file:///C:/x", "javascript:1", "edge://settings"])
async def test_open_url_takes_only_web_addresses(url):
    sandbox = FakeSandbox(FakeDriver())
    with pytest.raises(ValueError):
        await desktop.open_url(sandbox, url)
    assert not sandbox.commands
