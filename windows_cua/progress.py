"""Turns StepPersistence events into the short progress rows shown in the chat."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic_ai_harness.step_persistence import StepEvent

from windows_cua.models import StepProgressEvent
from windows_cua.step_store import DETAIL

_GENERIC = {
    "apps": "Checking the open windows",
    "computer": "Working in the browser",
    "open_url": "Opening the website",
    "final_result": "Preparing the results",
}
_STATUS: dict[str, Literal["running", "done", "failed"]] = {
    "tool_call_started": "running",
    "tool_call_completed": "done",
    "tool_call_failed": "failed",
}


def describe_tool_call(tool_name: str, args: Mapping[str, Any]) -> str:
    """Friendly text for a call. Give it to ModalDictStepStore.describe_call()."""
    if tool_name == "apps" and isinstance(args.get("launch"), str):
        return f"Opening {_short(args['launch'])}"
    if tool_name == "apps" and args.get("select") is not None:
        return "Switching to the browser"
    if tool_name == "open_url" and isinstance(args.get("url"), str):
        host = _host(args["url"])
        return f"Opening {_short(host)}" if host else _GENERIC["open_url"]
    if tool_name == "computer":
        actions = args.get("actions")
        if not isinstance(actions, list) or not actions:
            return "Looking at the screen"
        texts = [text for action in actions if (text := _describe_action(action))]
        # A batch is one row, so describe its most telling action: typing, then clicking.
        for verb in ("Typing", "Clicking"):
            for text in texts:
                if text.startswith(verb):
                    return text
        return texts[0] if texts else _GENERIC["computer"]
    return _GENERIC.get(tool_name, "Working on the desktop")


def _describe_action(action: Any) -> str | None:
    if not isinstance(action, dict):
        return None
    for name in ("set", "type"):
        if isinstance(target := action.get(name), dict) and target.get("value"):
            return f"Typing “{_short(target['value'])}”"
    if action.get("insert"):
        return f"Typing “{_short(action['insert'])}”"
    for name in ("click", "double_click", "right_click"):
        if isinstance(target := action.get(name), dict):
            label = target.get("name")
            return f"Clicking “{_short(label)}”" if label else "Clicking on the page"
    if "scroll" in action:
        return "Scrolling the page"
    if "key" in action or "shortcut" in action:
        return "Pressing a key"
    if "expect" in action:
        return "Waiting for the page"
    return None


def _host(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").removeprefix("www.")
    except ValueError:
        return ""


def _short(value: Any, limit: int = 40) -> str:
    text = " ".join(str(value).split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


class AttemptProgress:
    """Converts one attempt's events, in order.

    The same events always give the same rows, because an SSE position counts rows.
    Model requests make no row: there is one between every two actions.
    """

    def __init__(self, attempt: int) -> None:
        self._attempt = attempt  # from 0
        self._running: dict[str, StepProgressEvent] = {}

    def convert(self, events: Iterable[StepEvent]) -> list[StepProgressEvent]:
        return [row for event in events if (row := self._row(event)) is not None]

    def finish(self) -> list[StepProgressEvent]:
        """Close rows whose tool never reported back, once the attempt is known to be over."""
        rows = [row.model_copy(update={"status": "failed"}) for row in self._running.values()]
        self._running.clear()
        return rows

    def _row(self, event: StepEvent) -> StepProgressEvent | None:
        if event.kind == "run_started" and self._attempt > 0:
            return StepProgressEvent(
                at=event.timestamp, text="Picking the search up again", status="done"
            )
        status = _STATUS.get(event.kind)
        if status is None or event.tool_call_id is None:
            return None
        row = StepProgressEvent(
            at=event.timestamp,
            text=event.metadata.get(DETAIL) or describe_tool_call(event.tool_name or "", {}),
            status=status,
            # A model may reuse call ids in the next attempt, which must not update old rows.
            tool_call_id=f"{self._attempt}-{event.tool_call_id}",
        )
        if status == "running":
            self._running[event.tool_call_id] = row
        else:
            self._running.pop(event.tool_call_id, None)
        return row
