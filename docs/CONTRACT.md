# Shared contract

Shapes live in `windows_cua/models.py`, limits in `windows_cua/config.py`. Change them there, not in copies.

## Design notes (tested 29 Dec 2026)
- `cua-spacesd` panics at start on Modal's Windows image (`sysinfo` crate, 0.27.3 to 0.27.9) and its
  viewer sends `frame-ancestors 'none'`. The live view is TightVNC (loopback,
  `BlockRemoteInput=1`) -> websockify :6080 -> `create_connect_token(port=6080)` -> noVNC `RFB` in the page.
- Cua Driver's `browser` tool needs a named session, so the agent gets only `apps` and `computer`.
- The driver runs as `cua-driver mcp --foreground`: without it, typing and key presses in Edge are refused.
- Searches start from a Kayak results URL. Google Flights ignores the route in a link, so its form
  must be filled in, and it often shows an error that clears after a few reloads.

## HTTP API (same origin, JSON, cookie auth)
Errors are `{"detail": string}`. Every session/run route returns 404 when the caller does not own it.

| Route | Body -> Response |
|---|---|
| `POST /api/auth` | `{key}` -> 204, sets the HttpOnly user cookie; 401 for a bad key |
| `GET /api/me` | -> `{authenticated: bool}` |
| `POST /api/sessions` | -> 201 `{session_id}`; 429 at the user limit |
| `POST /api/sessions/{sid}/warm` | -> 202; starts the agent container early, never a desktop |
| `GET /api/sessions/{sid}` | -> `{session_id, runs: [{run_id, message, state, created_at, result}]}` oldest first |
| `DELETE /api/sessions/{sid}` | -> 204; cancels runs, terminates the desktop, frees the slot |
| `POST /api/sessions/{sid}/runs` | `{run_id: uuid4, message}` -> 202 `{run_id, state}`; idempotent per run_id; 409 if another session used that id; 429 when all desktops are in use; 503 if the agent can't start |
| `GET /api/runs/{rid}/events` | SSE, below; 204 when a finished run has nothing left to send |
| `POST /api/runs/{rid}/cancel` | -> 202 |
| `GET /api/sessions/{sid}/desktop` | -> `{status:"ready", ws_url, sandbox_id}` or `{status:"none"}`; `Cache-Control: no-store` |

`ws_url` is a complete `wss://…/?_modal_connect_token=…`; subprotocol `binary`. Never log it.

## SSE
`event:` is `state_changed` or `step`; `data:` is the matching model; `id:` is `{state_pos}-{step_pos}`,
the count of each already sent. Reconnect resumes from `Last-Event-ID` (header, or `?last_event_id=`).
The stream closes after a final state has been sent, or after 120 s (the browser reconnects).
Comments (`: ping`) every 15 s. A step's start and end share `tool_call_id`: the UI updates that row.

## Dict keys
`user:{uid}:sessions` · `session:{sid}:owner` · `session:{sid}:runs` (list of run ids, server) ·
`session:{sid}:desktop` · `session:{sid}:conversation` · `run:{rid}:request|state|attempts|cancelled|result` ·
`steps:{attempt_id}:…` (step store) · `desktop_snapshot` (memory snapshot new desktops start from) · `config:access_key` · `config:cookie_key`

## Python seams
```python
# state.py  (async; backed by modal.Dict or MemoryKV)
class KV(Protocol): async get(key, default=None); async put(key, value, *, skip_if_exists=False) -> bool; async pop(key, default=None)
class ModalKV(KV): __init__(modal_dict)   ;   class MemoryKV(KV)
class Store: __init__(kv)
  create_session(user_id) -> session_id | raises SessionLimitReached ; owner(sid) ; delete_session(uid, sid)
  save_request(RunRequest) -> bool (False if it existed) ; get_request(rid) ; run_ids(sid)
  status(rid) -> RunStatus | None ; transition(rid, RunState, message=None) -> RunStatus
  cancel(rid) ; is_cancelled(rid) ; save_result(rid, RunResult) ; result(rid)
  attempts(rid) -> list[str] ; add_attempt(rid) -> attempt_id
  desktop(sid) -> DesktopRecord | None ; save_desktop(sid, DesktopRecord) ; clear_desktop(sid)
  conversation(sid) -> bytes | None ; save_conversation(sid, bytes)
# step_store.py
class ModalDictStepStore: __init__(kv, *, max_snapshots=…, max_snapshot_bytes=…)  # the 10 StepStore methods
# transport.py
class SandboxExecTransport(fastmcp ClientTransport): __init__(sandbox)
# desktop.py  (async)
class DesktopGone(Exception)
async ensure_desktop(app, session_id, store) -> modal.Sandbox   # finds win-{sid}, replaces it when <15 min remain
async stop_drivers(sb) ; async open_url(sb, url) ; async live_view_url(sandbox_id) -> str ; async is_alive(sb) -> bool
async terminate_desktop(sandbox_id)
async take_snapshot(app) -> DesktopSnapshot   # ensure_desktop restores it, or boots if it can't
# agent.py
async run_search(run_id, *, store, kv, app) -> None   # whole run incl. resume; never raises for expected failures
# server.py
def create_app(store, kv, *, spawn, live_view_url, terminate_desktop, warm_up, static_dir=None) -> FastAPI
  # spawn(session_id, run_id) is async and injected, so tests need no Modal
```
