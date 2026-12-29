"""The web server on localhost, using the deployed app's agents, desktops and state.

uv run python -m scripts.dev_server   # then open http://localhost:8000/#key=local-dev
"""

from pathlib import Path

import modal
import uvicorn

from windows_cua import config
from windows_cua.desktop import live_view_url, terminate_desktop
from windows_cua.server import create_app
from windows_cua.state import ModalKV, Store


class LocalKV(ModalKV):
    """The deployed state, with a fixed access key. Only for a server bound to loopback."""

    async def get(self, key, default=None):
        return "local-dev" if key == "config:access_key" else await super().get(key, default)


async def spawn(session_id: str, run_id: str) -> None:
    agent = modal.Cls.from_name(config.APP_NAME, "SessionAgent")
    await agent(session_id=session_id).search.spawn.aio(run_id)


async def warm_up(session_id: str) -> None:
    agent = modal.Cls.from_name(config.APP_NAME, "SessionAgent")
    await agent(session_id=session_id).warm.spawn.aio()


kv = LocalKV(modal.Dict.from_name(config.DICT_NAME, create_if_missing=True))
app = create_app(
    Store(kv),
    kv,
    spawn=spawn,
    live_view_url=live_view_url,
    terminate_desktop=terminate_desktop,
    warm_up=warm_up,
    static_dir=str(Path(__file__).parent.parent / "frontend" / "dist"),
    secure_cookies=False,
)

if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=8000, log_level="warning")
