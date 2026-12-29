"""Starting a desktop from a snapshot, and booting one when that fails. No Modal, no Windows."""

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from modal.exception import NotFoundError

from windows_cua import config, desktop
from windows_cua.models import DesktopSnapshot, utcnow
from windows_cua.state import MemoryKV, Store

APP: Any = SimpleNamespace(name="app")


def aio(function: Any) -> SimpleNamespace:
    return SimpleNamespace(aio=function)


class Cloud:
    """The few Modal calls that desktop.py makes."""

    def __init__(self) -> None:
        self.running: dict[str, Any] = {}
        self.ended: list[str] = []
        self.tags: dict[str, dict[str, str]] = {}
        self.restore_error: Exception | None = None
        self.restore_hangs = False
        self.broken: set[str] = set()  # kinds of desktop whose live view never starts

    def _new(self, kind: str, name: str) -> Any:
        async def terminate(wait: bool = False) -> None:
            self.ended.append(kind)
            self.running.pop(name, None)

        async def set_tags(tags: dict[str, str]) -> None:
            self.tags[kind] = tags

        self.running[name] = SimpleNamespace(
            object_id=kind, terminate=aio(terminate), set_tags=aio(set_tags)
        )
        return self.running[name]

    async def create(self, *, name: str, **_: Any) -> Any:
        return self._new("booted", name)

    async def restore(self, snapshot: str, *, name: str) -> Any:
        if self.restore_error:
            raise self.restore_error
        sandbox = self._new("restored", name)
        if self.restore_hangs:  # it exists, but the call never returns
            await asyncio.sleep(60)
        return sandbox

    async def from_name(self, app: str, name: str) -> Any:
        if name not in self.running:
            raise NotFoundError("no such sandbox")
        return self.running[name]


@pytest.fixture
def cloud(monkeypatch: pytest.MonkeyPatch) -> Cloud:
    cloud = Cloud()
    monkeypatch.setattr(
        desktop,
        "modal",
        SimpleNamespace(
            Sandbox=SimpleNamespace(
                create=aio(cloud.create),
                from_name=aio(cloud.from_name),
                _experimental_from_snapshot=aio(cloud.restore),
            ),
            SandboxSnapshot=SimpleNamespace(from_id=lambda snapshot_id: snapshot_id),
            Image=SimpleNamespace(from_name=lambda name: name),
        ),
    )

    async def start(sandbox: Any, script: str, what: str) -> None:
        if sandbox.object_id in cloud.broken:
            raise desktop.DesktopGone(what)

    monkeypatch.setattr(desktop, "_start", start)
    return cloud


async def store_with(**changes: Any) -> Store:
    store = Store(MemoryKV())
    fields = {"snapshot_id": "sn-1", "spec": desktop.SNAPSHOT_SPEC} | changes
    await store.save_desktop_snapshot(DesktopSnapshot(**fields))
    return store


async def test_starts_from_the_snapshot(cloud: Cloud) -> None:
    store = await store_with()
    sandbox = await desktop.ensure_desktop(APP, "s", store)
    assert sandbox.object_id == "restored" and cloud.ended == []
    # Without the tag, an agent that crashed here would throw the desktop away.
    assert desktop.CREATED_TAG in cloud.tags["restored"]
    record = await store.desktop("s")
    assert record is not None and record.sandbox_id == "restored"


async def test_boots_without_a_usable_snapshot(cloud: Cloud) -> None:
    old = utcnow() - timedelta(seconds=config.SNAPSHOT_MAX_AGE_S + 60)
    stores = [
        Store(MemoryKV()),
        await store_with(created_at=old),
        await store_with(spec="another image"),
    ]
    for store in stores:
        cloud.running.clear()
        assert (await desktop.ensure_desktop(APP, "s", store)).object_id == "booted"
    assert cloud.ended == []


async def test_boots_when_modal_has_deleted_the_snapshot(cloud: Cloud) -> None:
    cloud.restore_error = NotFoundError("no such snapshot")
    assert (await desktop.ensure_desktop(APP, "s", await store_with())).object_id == "booted"


async def test_boots_and_cleans_up_when_a_restored_desktop_is_broken(cloud: Cloud) -> None:
    cloud.broken = {"restored"}
    assert (await desktop.ensure_desktop(APP, "s", await store_with())).object_id == "booted"
    assert cloud.ended == ["restored"]


async def test_boots_and_cleans_up_when_restoring_hangs(
    cloud: Cloud, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config, "RESTORE_TIMEOUT_S", 0.05)
    cloud.restore_hangs = True
    assert (await desktop.ensure_desktop(APP, "s", await store_with())).object_id == "booted"
    assert cloud.ended == ["restored"]


async def test_stopping_during_a_restore_leaves_no_desktop(cloud: Cloud) -> None:
    cloud.restore_hangs = True
    task = asyncio.create_task(desktop.ensure_desktop(APP, "s", await store_with()))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert cloud.running == {} and cloud.ended == ["restored"]
