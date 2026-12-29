"""The web server: auth, sessions, runs, progress over SSE, and the built chat page.

It keeps nothing important in memory and never waits for Windows. Routes are listed in
docs/CONTRACT.md. Modal is injected, so this module and its tests don't need it.
"""

# No `from __future__ import annotations` here: FastAPI couldn't resolve the dependency aliases
# defined inside create_app().
import asyncio
import hashlib
import hmac
import logging
import re
import secrets
import time
import uuid
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from pathlib import Path
from typing import Annotated, Any

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import UUID4, BaseModel, Field, StringConstraints
from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Receive, Scope, Send

from windows_cua import config
from windows_cua.models import (
    FINAL_STATES,
    RunRequest,
    RunResult,
    RunState,
    RunStatus,
    StateChangedEvent,
    StepProgressEvent,
)
from windows_cua.progress import AttemptProgress
from windows_cua.state import KV, SessionLimitReached, Store
from windows_cua.step_store import ModalDictStepStore

log = logging.getLogger(__name__)

COOKIE = "windows_cua_user"
COOKIE_MAX_AGE_S = 7 * 24 * 60 * 60
PING_S = 15
NOT_FOUND = "Not found"
START_FAILED = "The search couldn't be started. Please try again."
# Sandbox connect tokens are served from this domain.
LIVE_VIEW_SOURCES = ("https://*.modal.host", "wss://*.modal.host")

Message = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=config.MAX_MESSAGE_CHARS)
]


class AuthBody(BaseModel):
    key: str = Field(max_length=200)


class RunBody(BaseModel):
    run_id: UUID4
    message: Message


async def get_or_create_access_key(kv: KV) -> str:
    """The key people type to open the demo. Created on first use."""
    return await _get_or_create_secret(kv, "config:access_key")


async def _get_or_create_secret(kv: KV, key: str) -> str:
    value = await kv.get(key)
    if value is None:
        value = secrets.token_urlsafe(32)
        if not await kv.put(key, value, skip_if_exists=True):
            value = await kv.get(key)  # another container created it first
    return value


def create_app(
    store: Store,
    kv: KV,
    *,
    spawn: Callable[[str, str], Awaitable[Any]],
    live_view_url: Callable[[str], Awaitable[str]],
    terminate_desktop: Callable[[str], Awaitable[Any]],
    warm_up: Callable[[str], Awaitable[Any]],
    static_dir: str | Path | None = None,
    secure_cookies: bool = True,
    live_view_sources: Sequence[str] = LIVE_VIEW_SOURCES,
    poll_s: float = config.SSE_POLL_S,
    ping_s: float = PING_S,
    max_s: float = config.SSE_MAX_S,
) -> FastAPI:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    steps = ModalDictStepStore(kv)
    cookie_key: str | None = None

    csp = "; ".join(
        [
            "default-src 'self'",
            "script-src 'self'",
            "style-src 'self' 'unsafe-inline'",  # noVNC and React set inline styles
            "img-src 'self' data: blob:",
            "font-src 'self' data:",
            f"connect-src 'self' {' '.join(live_view_sources)}",
            "object-src 'none'",
            "base-uri 'none'",
            "form-action 'self'",
            "frame-ancestors 'none'",
        ]
    )

    app.add_middleware(
        _Protect,
        headers={
            "Content-Security-Policy": csp,
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
            "X-Frame-Options": "DENY",
        },
    )

    @app.exception_handler(RequestValidationError)
    async def invalid_body(_: Request, exc: RequestValidationError) -> Response:
        error = exc.errors()[0]
        name = error["loc"][-1] if error["loc"] else "body"
        return _error(422, f"Invalid {name}: {error['msg']}")

    # Who is asking

    async def signature(payload: str) -> str:
        nonlocal cookie_key
        if cookie_key is None:
            cookie_key = await _get_or_create_secret(kv, "config:cookie_key")
        return hmac.new(cookie_key.encode(), payload.encode(), hashlib.sha256).hexdigest()

    async def current_user(request: Request) -> str | None:
        payload, _, given = request.cookies.get(COOKIE, "").rpartition(".")
        user_id, _, expires = payload.partition(".")
        if not user_id or not expires.isdecimal() or int(expires) < time.time():
            return None
        expected = await signature(payload)
        return user_id if hmac.compare_digest(given.encode(), expected.encode()) else None

    async def signed_in(user_id: Annotated[str | None, Depends(current_user)]) -> str:
        if user_id is None:
            raise HTTPException(401, "Enter the access key to continue")
        return user_id

    User = Annotated[str, Depends(signed_in)]

    async def own_session(sid: str, user_id: User) -> str:
        if await store.owner(sid) != user_id:
            raise HTTPException(404, NOT_FOUND)
        return sid

    async def own_run(rid: str, user_id: User) -> str:
        request = await store.get_request(rid)
        if request is None or await store.owner(request.session_id) != user_id:
            raise HTTPException(404, NOT_FOUND)
        return rid

    OwnSession = Annotated[str, Depends(own_session)]
    OwnRun = Annotated[str, Depends(own_run)]

    @app.post("/api/auth", status_code=204)
    async def auth(
        body: AuthBody, user_id: Annotated[str | None, Depends(current_user)]
    ) -> Response:
        expected = await get_or_create_access_key(kv)
        if not hmac.compare_digest(body.key.strip().encode(), expected.encode()):
            raise HTTPException(401, "That access key isn't right")
        # Signing in again keeps the same user, and so their sessions.
        payload = f"{user_id or uuid.uuid4().hex}.{int(time.time()) + COOKIE_MAX_AGE_S}"
        response = Response(status_code=204)
        response.set_cookie(
            COOKIE,
            f"{payload}.{await signature(payload)}",
            max_age=COOKIE_MAX_AGE_S,
            httponly=True,
            secure=secure_cookies,
            samesite="lax",
        )
        return response

    @app.get("/api/me")
    async def me(user_id: Annotated[str | None, Depends(current_user)]) -> dict[str, bool]:
        return {"authenticated": user_id is not None}

    # Sessions

    @app.post("/api/sessions", status_code=201)
    async def create_session(user_id: User) -> dict[str, str]:
        try:
            return {"session_id": await store.create_session(user_id)}
        except SessionLimitReached:
            raise HTTPException(
                429, "You've reached the limit of open chats. Close one to start another."
            ) from None

    @app.post("/api/sessions/{sid}/warm", status_code=202)
    async def warm(sid: OwnSession) -> dict[str, str]:
        """Start the agent's container early. It starts no desktop, and a failure costs only time."""
        try:
            await warm_up(sid)
        except Exception as error:  # noqa: BLE001
            log.warning("Could not warm up session %s (%s)", sid, type(error).__name__)
        return {"session_id": sid}

    @app.get("/api/sessions/{sid}")
    async def get_session(sid: OwnSession) -> dict[str, Any]:
        async def summary(run_id: str) -> dict[str, Any] | None:
            request, status, result = await asyncio.gather(
                store.get_request(run_id), store.status(run_id), store.result(run_id)
            )
            if request is None or status is None:
                return None
            final = status.state in FINAL_STATES
            return {
                "run_id": run_id,
                "message": request.message,
                "state": status.state,
                "created_at": request.created_at,
                # Saved just before the final state, so hold it back until they agree.
                "result": result if final else None,
            }

        runs = await asyncio.gather(*(summary(r) for r in await store.run_ids(sid)))
        return {"session_id": sid, "runs": [run for run in runs if run is not None]}

    @app.delete("/api/sessions/{sid}", status_code=204)
    async def delete_session(sid: OwnSession, user_id: User) -> Response:
        await asyncio.gather(*(store.cancel(r) for r in await store.run_ids(sid)))
        desktop = await store.desktop(sid)
        if desktop is not None:
            try:
                await terminate_desktop(desktop.sandbox_id)
            except Exception as exc:  # noqa: BLE001
                # It still stops by itself at its idle timeout, so let the user move on.
                log.warning("Could not terminate %s: %s", desktop.sandbox_id, type(exc).__name__)
        await store.delete_session(user_id, sid)
        return Response(status_code=204)

    @app.get("/api/sessions/{sid}/desktop")
    async def desktop(sid: OwnSession) -> dict[str, str]:
        record = await store.desktop(sid)
        if record is None:
            return {"status": "none"}
        try:
            url = await live_view_url(record.sandbox_id)
        except Exception as exc:  # noqa: BLE001
            # The type only: the message could hold the tokenised URL.
            log.info("No live view for %s: %s", record.sandbox_id, type(exc).__name__)
            return {"status": "none"}
        return {"status": "ready", "ws_url": url, "sandbox_id": record.sandbox_id}

    # Runs

    @app.post("/api/sessions/{sid}/runs", status_code=202)
    async def start_run(sid: OwnSession, body: RunBody) -> dict[str, str]:
        run_id = str(body.run_id)
        if await store.get_request(run_id) is None and not await store.claim_desktop_slot(sid):
            raise HTTPException(429, "All demo desktops are in use. Try again in a few minutes.")
        request = RunRequest(run_id=run_id, session_id=sid, message=body.message)
        if await store.save_request(request):
            try:
                await spawn(sid, run_id)
            except Exception:
                log.exception("Could not spawn run %s", run_id)
                status = await store.status(run_id)
                # Unless the agent did start and only the reply was lost.
                if status is None or status.state == RunState.queued:
                    await store.save_result(run_id, RunResult(outcome="failed", error=START_FAILED))
                    await store.transition(run_id, RunState.failed, START_FAILED)
                    if await store.run_ids(sid) == [run_id]:
                        await store.release_desktop_slot(sid)
                    raise HTTPException(503, START_FAILED) from None
            return {"run_id": run_id, "state": RunState.queued}
        else:
            saved = await store.get_request(run_id)
            if saved is None or saved.session_id != sid:
                raise HTTPException(409, "This run id is already in use")
        status = await store.status(run_id)
        return {"run_id": run_id, "state": status.state if status else RunState.queued}

    @app.post("/api/runs/{rid}/cancel", status_code=202)
    async def cancel_run(rid: OwnRun) -> dict[str, str]:
        await store.cancel(rid)
        return {"run_id": rid}

    @app.get("/api/runs/{rid}/events")
    async def run_events(
        rid: OwnRun,
        request: Request,
        last_event_id: Annotated[str | None, Query()] = None,
    ) -> Response:
        states_sent, steps_sent = _parse_event_id(
            request.headers.get("last-event-id") or last_event_id
        )
        status = await store.status(rid)
        if status is None:
            raise HTTPException(404, NOT_FOUND)
        if states_sent > len(status.history):
            states_sent = steps_sent = 0
        if status.state in FINAL_STATES and states_sent == len(status.history):
            return Response(status_code=204)  # tells EventSource to stop reconnecting
        return StreamingResponse(
            stream(request, rid, states_sent, steps_sent),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    async def stream(
        request: Request, run_id: str, states_sent: int, steps_sent: int
    ) -> AsyncIterator[str]:
        started = last_sent = time.monotonic()
        reader = _StepReader(store, steps, run_id, skip=steps_sent)
        yield "retry: 1000\n\n"
        while not await request.is_disconnected():
            # The order matters. A final state is saved after the run's last step, so steps read
            # after the state are sure to include every step that belongs before it.
            status = await store.status(run_id)
            if status is None:
                return
            final = status.state in FINAL_STATES
            rows = deque(await reader.read(finished=final))
            changes = deque(_state_events(status)[states_sent:])
            if final and changes:
                changes[-1].result = await store.result(run_id)

            while rows or changes:
                ends_run = len(changes) == 1 and final
                if changes and (not rows or (not ends_run and changes[0].at <= rows[0].at)):
                    event: StateChangedEvent | StepProgressEvent = changes.popleft()
                    states_sent += 1
                else:
                    event = rows.popleft()
                    steps_sent += 1
                yield (
                    f"id: {states_sent}-{steps_sent}\n"
                    f"event: {event.type}\ndata: {event.model_dump_json()}\n\n"
                )
                last_sent = time.monotonic()
            now = time.monotonic()
            if final or now - started >= max_s:
                return
            if now - last_sent >= ping_s:
                yield ": ping\n\n"
                last_sent = now
            await asyncio.sleep(poll_s)

    @app.api_route("/api/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
    async def unknown_api(path: str) -> Response:
        return _error(404, NOT_FOUND)

    if static_dir is not None:
        root = Path(static_dir).resolve()

        @app.get("/{path:path}")
        async def page(path: str) -> Response:
            file = _static_file(root, path)
            if file is not None and file != root / "index.html":
                # Vite puts a content hash in the names of everything under assets/.
                hashed = path.startswith("assets/")
                cache = "public, max-age=31536000, immutable" if hashed else "no-cache"
                return FileResponse(file, headers={"Cache-Control": cache})
            index = root / "index.html"
            if path == "api" or path.startswith("assets/") or not index.is_file():
                return _error(404, NOT_FOUND)
            return FileResponse(index, headers={"Cache-Control": "no-cache"})

    return app


class _Protect:
    """Security headers on every response, and no writes from other sites.

    Plain ASGI rather than `@app.middleware`, which puts a buffer between SSE and the client.
    """

    def __init__(self, app: ASGIApp, headers: dict[str, str]) -> None:
        self._app = app
        self._headers = headers

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return

        async def send_with_headers(message: Any) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for name, value in self._headers.items():
                    headers[name] = value
                if scope["path"].startswith("/api/"):
                    headers.setdefault("Cache-Control", "no-store")
            await send(message)

        # SameSite=Lax already covers most of this. The browser sets this header itself.
        site = Headers(scope=scope).get("sec-fetch-site")
        app: ASGIApp = self._app
        if scope["method"] not in ("GET", "HEAD") and site in ("cross-site", "same-site"):
            app = _error(403, "Cross-site requests are not allowed")
        await app(scope, receive, send_with_headers)


class _StepReader:
    """Reads a run's progress rows across its attempts, fetching each event once."""

    def __init__(self, store: Store, steps: ModalDictStepStore, run_id: str, *, skip: int) -> None:
        self._store = store
        self._steps = steps
        self._run_id = run_id
        self._skip = skip  # rows the browser already has
        self._attempt = 0
        self._position = 0
        self._progress = AttemptProgress(0)

    async def read(self, *, finished: bool) -> list[StepProgressEvent]:
        rows: list[StepProgressEvent] = []
        attempts = await self._store.attempts(self._run_id)
        while self._attempt < len(attempts):
            events, self._position = await self._steps.events_since(
                attempts[self._attempt], self._position
            )
            rows += self._progress.convert(events)
            is_last = self._attempt == len(attempts) - 1
            if not is_last or finished:
                rows += self._progress.finish()
            if is_last:
                break
            self._attempt += 1
            self._position = 0
            self._progress = AttemptProgress(self._attempt)
        skipped = min(self._skip, len(rows))
        self._skip -= skipped
        return rows[skipped:]


def _state_events(status: RunStatus) -> list[StateChangedEvent]:
    return [
        StateChangedEvent(state=change.state, at=change.at, message=change.message)
        for change in status.history
    ]


def _parse_event_id(value: str | None) -> tuple[int, int]:
    match = re.fullmatch(r"([0-9]{1,6})-([0-9]{1,6})", value or "")
    return (int(match[1]), int(match[2])) if match else (0, 0)


def _static_file(root: Path, path: str) -> Path | None:
    try:
        file = (root / path).resolve()
        return file if file.is_relative_to(root) and file.is_file() else None
    except (OSError, ValueError):  # a name too long, or with a null byte
        return None


def _error(status: int, detail: str) -> JSONResponse:
    return JSONResponse({"detail": detail}, status_code=status)
