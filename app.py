"""Modal app: the web server, one agent per chat session, and the mock flight site.

modal deploy app.py
modal run app.py::invite      # prints the invite link
"""

import os
from pathlib import Path

import modal

from windows_cua import config

ROOT = Path(__file__).parent
MODEL_MODE = os.environ.get("CUA_MODEL_MODE", "scripted")
MODEL_SECRET = "windows-cua-model"  # MODAL_PROXY_TOKEN_ID/SECRET, CUA_MODEL_BASE_URL

app = modal.App(config.APP_NAME)

image = (
    modal.Image.debian_slim(python_version="3.12")
    .uv_pip_install(
        "modal>=1.7.1",
        "fastapi>=0.115",
        "pydantic>=2.10",
        "pydantic-ai-slim[openai,mcp]==2.85.0",
        "pydantic-ai-harness==1.1.0",
    )
    .env(
        {
            "CUA_MODEL_MODE": MODEL_MODE,
            "PYDANTIC_AI_NO_BANNER": "1",
            "PYDANTIC_AI_NO_VERSION_CHECK": "1",
        }
    )
    .add_local_python_source("windows_cua")
    .add_local_dir(ROOT / "windows_cua" / "mock_site", "/assets/mock_site")
)
web_image = image.add_local_dir(ROOT / "frontend" / "dist", "/assets/web")

state = modal.Dict.from_name(config.DICT_NAME, create_if_missing=True)
model_secrets = [modal.Secret.from_name(MODEL_SECRET)] if MODEL_MODE == "llm" else []


@app.function(image=image)
@modal.concurrent(max_inputs=100)
@modal.asgi_app(label="windows-cua-mock-flights")
def mock_flights():
    from fastapi import FastAPI
    from fastapi.staticfiles import StaticFiles

    site = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    site.mount("/", StaticFiles(directory="/assets/mock_site", html=True))
    return site


# Modal gives each session_id its own container pool, so max_containers=1 means one
# search at a time per session, while different sessions run side by side.
@app.cls(
    image=image,
    secrets=model_secrets,
    max_containers=1,
    timeout=config.AGENT_TIMEOUT_S + 120,
    scaledown_window=300,  # matches how often the page asks for a warm-up
    nonpreemptible=True,
)
class SessionAgent:
    session_id: str = modal.parameter()

    @modal.enter()
    async def prepare(self) -> None:
        """Everything slow that isn't about one run, so that `warm` can get it done early."""
        import logging

        import windows_cua.agent  # noqa: F401 - takes over 2 seconds

        logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s %(message)s")
        logging.getLogger("windows_cua").setLevel(logging.INFO)
        url = await mock_flights.get_web_url.aio()
        os.environ["CUA_MOCK_SITE_URL"] = url.rstrip("/") + "/"
        # Named Sandboxes belong to a deployed App.
        self.deployed = await modal.App.lookup.aio(config.APP_NAME)

    @modal.method()
    async def warm(self) -> None:
        """Called when the page opens: by the time someone has typed, the container is up."""

    @modal.method()
    async def search(self, run_id: str) -> None:
        from windows_cua.agent import run_search
        from windows_cua.state import ModalKV, Store

        kv = ModalKV(state)
        store = Store(kv)
        request = await store.get_request(run_id)
        if request is None or request.session_id != self.session_id:
            print(f"run {run_id}: no matching request, skipping")
            return
        await run_search(run_id, store=store, kv=kv, app=self.deployed)


# Until the first run of this, or if it stops working, desktops just boot the slow way.
@app.function(image=image, schedule=modal.Cron("0 5 * * *"), timeout=300, retries=2)
async def refresh_desktop_snapshot() -> None:
    """Save a booted desktop for new sessions to start from."""
    from windows_cua.desktop import take_snapshot
    from windows_cua.state import ModalKV, Store

    snapshot = await take_snapshot(await modal.App.lookup.aio(config.APP_NAME))
    await Store(ModalKV(state)).save_desktop_snapshot(snapshot)
    print(f"desktops now start from {snapshot.snapshot_id}")


# One container: session and run lists are read-then-write, guarded by in-process locks.
@app.function(image=web_image, scaledown_window=300, max_containers=1)
@modal.concurrent(max_inputs=100)
@modal.asgi_app(label="windows-cua")
def web():
    from windows_cua.desktop import live_view_url, terminate_desktop
    from windows_cua.server import create_app
    from windows_cua.state import ModalKV, Store

    async def spawn(session_id: str, run_id: str) -> None:
        await SessionAgent(session_id=session_id).search.spawn.aio(run_id)

    async def warm_up(session_id: str) -> None:
        await SessionAgent(session_id=session_id).warm.spawn.aio()

    kv = ModalKV(state)
    return create_app(
        Store(kv),
        kv,
        spawn=spawn,
        live_view_url=live_view_url,
        terminate_desktop=terminate_desktop,
        warm_up=warm_up,
        static_dir="/assets/web",
    )


@app.local_entrypoint()
async def invite():
    """Print the link that lets someone in. Anyone holding it can start desktops."""
    from windows_cua.server import get_or_create_access_key
    from windows_cua.state import ModalKV

    key = await get_or_create_access_key(ModalKV(state))
    url = await modal.Function.from_name(config.APP_NAME, "web").get_web_url.aio()
    # Alone and unwrapped, so it copies in one piece from a narrow terminal.
    print(f"\n{url}/#key={key}\n")
