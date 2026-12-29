# Windows Sandboxes and computer use on Modal

Ask for flights in a chat, watch an agent search for them in Edge on a live Windows desktop, and get a table
of results. The page, the agent, the model and the desktop all run on Modal.

```
browser ── chat, SSE ──▶ web server (FastAPI) ──▶ SessionAgent (one per chat) ──▶ model endpoint
   │                              │                        │
   │                              └──── modal.Dict ────────┤  runs, steps, results
   │                                                       │  Cua Driver over sandbox.exec (MCP)
   └────────── view-only live desktop (VNC over WebSocket) ─── Windows Sandbox
```

The API, stored keys and design notes are in [docs/CONTRACT.md](docs/CONTRACT.md). There is no heartbeat, so
an agent that hangs without crashing is only stopped by the 15-minute limit.

## Set up

You need [uv](https://docs.astral.sh/uv/), Node, and a Modal environment that can run Windows Sandboxes.
Commands use your default Modal environment; set `MODAL_ENVIRONMENT` to use another.

```bash
uv sync
npm --prefix frontend ci
uv run python scripts/build_image.py     # publishes the Windows image, windows-cua:v1
```

### The model

By default the agent is scripted: it needs no model and searches a mock flight site. For real searches,
create an endpoint and a proxy token:

```bash
modal endpoint create --shared --name windows-cua-deepseek --model deepseek-ai/DeepSeek-V4.1-Flash-1214-Fast
modal workspace proxy-tokens create --name windows-cua-demo
```

If your environment is restricted, allow the token in it with `modal workspace proxy-tokens allow`. Then store
the values in a Secret named `windows-cua-model`, with the keys `MODAL_PROXY_TOKEN_ID`,
`MODAL_PROXY_TOKEN_SECRET` and `CUA_MODEL_BASE_URL` (`modal endpoint info windows-cua-deepseek` shows the URL).

## Deploy

```bash
npm --prefix frontend run build                    # always first: the deploy uploads frontend/dist
CUA_MODEL_MODE=llm uv run modal deploy app.py      # real searches
uv run modal deploy app.py                         # or: scripted, on the mock site
uv run modal run app.py::refresh_desktop_snapshot  # after the first deploy, or a new Windows image
uv run modal run app.py::invite                    # prints the invite link
```

New desktops are restored from a memory snapshot of a booted one, in about 2.5 seconds instead of 12. Modal
deletes these after 7 days, so the app takes a new one every day at 05:00 UTC. Without a usable snapshot,
desktops boot normally. Memory snapshots are an experimental Modal feature. The page also starts the agent's
container when it opens, so that it is ready by the time someone presses send.

Anyone with the invite link can start desktops, which cost money. The link and logins live in a Modal Dict,
whose entries expire after 7 days without use. After that, run `invite` again for a new link.

## Develop

```bash
uv run python -m scripts.dev_server      # http://localhost:8000/#key=local-dev, with real desktops
npm --prefix frontend run mock           # or: a mock API, no Modal needed…
npm --prefix frontend run dev            # …with the page on http://localhost:5173
```

The dev server serves the built page and uses the deployed agents, so changes to the agent need a deploy.

## Test

```bash
uv run pytest
uv run ruff check .
npm --prefix frontend test
```

These run against the deployed app and start real desktops:

```bash
PYTHONPATH=. uv run --with httpx python -u scripts/e2e.py search "London to Lisbon on 14 March, one way"
```

Replace `search "…"` with `stop`, `lost`, `kill-agent`, `kill-server`, `queue`, `parallel` or `reconnect` to
test a failure. `kill-agent` and `kill-server` stop containers that other people may be using.

## Limits

Set in [windows_cua/config.py](windows_cua/config.py): 2 chats per user, 6 desktops at once, 70 steps and
15 minutes per search. A desktop ends 15 minutes after its last use, or after an hour; an open page counts as use.

Check a site's terms on automated access before you show this publicly. Real searches use Kayak.
