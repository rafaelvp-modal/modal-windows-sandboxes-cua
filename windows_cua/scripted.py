"""A stand-in for the LLM that searches the mock flight site with real clicks.

It follows simple rules, not a recording: every action is chosen from what the desktop's last reply
showed, so the results are what the page displayed. Cua Driver's text looks like this:

    Current view 3 · window 197002
     - [12] Edit "Flying from" = "London"
     - [18] Button "Search flights"
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Iterator
from dataclasses import dataclass, replace
from datetime import date, timedelta
from typing import Any

from pydantic_ai.messages import (
    BinaryContent,
    ModelMessage,
    ModelRequest,
    ModelResponse,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models.function import AgentInfo, FunctionModel

from windows_cua.models import Flight, FlightResults

PACE_S = 1.2  # pause before each action, so people can follow the live view
MAX_CALLS = 30
MAX_BLIND_LOOKS = 8  # looks in a row without finding the form
MAX_EDITS = 3  # per field
MAX_SEARCHES = 3

FROM, TO, DATE = "Flying from", "Flying to", "Departure date"
SEARCH, SORT, RESULTS = "Search flights", "Sort by price", "Results for"
# Leaves out Edge's own controls, which could otherwise push the page out of a cut-off reply.
QUERY = f"Flying|{DATE}|{SEARCH}|{SORT}|{RESULTS}|departs"


class ScriptedSearchError(RuntimeError):
    """The search can't go on. The message is fit for users."""


# What the user asked for


@dataclass(frozen=True)
class Trip:
    origin: str = "London"
    destination: str = "Lisbon"
    day: date = date.min
    nonstop_only: bool = False

    @property
    def title(self) -> str:
        return f"{RESULTS} {self.origin} to {self.destination} on {self.day.isoformat()}"


_MONTHS = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]
_WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
_MONTH = r"(?P<month>jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?"
_DAY = r"(?P<day>\d{1,2})(?:st|nd|rd|th)?"
_YEAR = r"(?:,?\s+(?P<year>\d{4}))?\b"
_CITY_END = (
    r"(?=\s+(?:to|from|on|for|in|at|by|via|next|this|the|tomorrow|today|under|below|leaving|"
    r"departing|returning|and|with|around|before|after|between|please|cheapest|direct|non-?stop|"
    rf"{'|'.join(_WEEKDAYS)})\b|\s*[,.;:!?()]|\s+\d|\s*$)"
)
_CITY = r"(?P<city>[^\W\d_][^\d,.;:!?()]{1,38}?)"
_NOT_A_CITY = re.compile(
    r"(?:find|fly|go|book|see|get|know|travel|search|look|be|show|compare|visit|buy|leave|"
    r"arrive|depart|return|check|the|a|an|my|me)\b",
    re.IGNORECASE,
)


def parse_trip(messages: list[str], today: date | None = None) -> Trip:
    """Read the route and date. A later message changes only what it mentions."""
    today = today or date.today()
    trip = Trip(day=today + timedelta(days=30))
    for text in messages:
        origin, destination = _city("from", text), _city("to", text)
        if not origin and (pair := re.search(r"\b([A-Z][\w'-]+(?: [A-Z][\w'-]+)?) to [A-Z]", text)):
            origin = pair[1]
        trip = Trip(
            origin=origin or trip.origin,
            destination=destination or trip.destination,
            day=_day(text, trip.day, today) or trip.day,
            nonstop_only=trip.nonstop_only
            or bool(re.search(r"\b(direct|non-?stop)\b", text, re.IGNORECASE)),
        )
    if trip.origin.lower() == trip.destination.lower():
        raise ScriptedSearchError(
            "The origin and destination look the same. Try “flights from London to Lisbon”."
        )
    return trip


def _city(word: str, text: str) -> str | None:
    for match in re.finditer(rf"\b{word}\s+{_CITY}{_CITY_END}", text, re.IGNORECASE):
        name = " ".join(match["city"].split())
        if not _NOT_A_CITY.match(name) and name.lower() not in _WEEKDAYS:
            return name if any(c.isupper() for c in name) else name.title()
    return None


def _day(text: str, current: date, today: date) -> date | None:
    lower = text.lower()
    if match := re.search(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b", lower):
        return _make_date(int(match[1]), int(match[2]), int(match[3]))
    for pattern in (rf"\b{_DAY}\s+(?:of\s+)?{_MONTH}{_YEAR}", rf"\b{_MONTH}\s+{_DAY}{_YEAR}"):
        if match := re.search(pattern, lower):
            month, day = _MONTHS.index(match["month"]) + 1, int(match["day"])
            if match["year"]:
                return _make_date(int(match["year"]), month, day)
            found = _make_date(today.year, month, day)
            return (
                found if found is None or found >= today else _make_date(today.year + 1, month, day)
            )
    if re.search(r"\b(day after|next day|a day later)\b", lower):
        return current + timedelta(days=1)
    if "day before" in lower:
        return current - timedelta(days=1)
    if "tomorrow" in lower:
        return today + timedelta(days=1)
    if "today" in lower:
        return today
    if match := re.search(r"\bin (\d{1,2}) (day|week)s?\b", lower):
        return today + timedelta(days=int(match[1]) * (7 if match[2] == "week" else 1))
    if "next week" in lower:
        return today + timedelta(days=7)
    for index, name in enumerate(_WEEKDAYS):
        if name in lower:
            return today + timedelta(days=(index - today.weekday() - 1) % 7 + 1)
    return None


def _make_date(year: int, month: int, day: int) -> date | None:
    try:
        return date(year, month, day)
    except ValueError:
        return None


# What the desktop showed


@dataclass(frozen=True)
class Row:
    index: int | None  # None for plain text, which can't be clicked
    role: str
    label: str
    value: str | None


_TEXT = r'"(?:[^"\\]|\\.)*"'
_ROW = re.compile(
    r"^\s*-\s+(?:\[(?P<index>\d+)\]\s+)?(?P<role>[A-Za-z][A-Za-z ]*?)(?=\s*(?:[\"=\[@(]|$))"
    rf"\s*(?P<label>{_TEXT})?(?:.*?[\s\[](?:value)?\s*=\s*(?P<value>{_TEXT}))?"
)
_FLIGHT = re.compile(
    r"Flight (?P<number>\d+): (?P<airline>.+?), departs (?P<departure>\d\d:\d\d(?:\+\d)?), "
    r"arrives (?P<arrival>\d\d:\d\d(?:\+\d)?), (?P<stops>non-stop|\d+ stops?), (?P<price>\S*\d)"
)


def result_text(content: Any) -> str:
    """The text of a tool result, which may be JSON or a list that also holds an image."""
    if isinstance(content, str):
        return content
    if isinstance(content, BinaryContent):
        return ""
    if isinstance(content, list | tuple):
        return "\n".join(filter(None, map(result_text, content)))
    return json.dumps(content, ensure_ascii=False, default=str)


def view_id(text: str) -> int | None:
    found = re.findall(r"^Current view (\d+)\b", text, re.MULTILINE)
    return int(found[-1]) if found else None


def parse_rows(text: str) -> list[Row]:
    start = max(text.rfind("Current view "), 0)
    rows = []
    for line in text[start:].splitlines():
        if match := _ROW.match(line):
            index = match["index"]
            label, value = _unquote(match["label"]), _unquote(match["value"])
            rows.append(
                Row(
                    index=int(index) if index else None,
                    role=match["role"].lower(),
                    label=label or value or "",
                    value=value,
                )
            )
    return rows


def _unquote(text: str | None) -> str | None:
    return text[1:-1].replace('\\"', '"') if text is not None else None


def parse_flights(rows: list[Row]) -> list[Flight]:
    """Each flight appears twice, as a table row and as its button, hence the dict."""
    found = {}
    for row in rows:
        if match := _FLIGHT.search(row.label):
            stops = match["stops"]
            found[int(match["number"])] = Flight(
                airline=match["airline"],
                departure=match["departure"],
                arrival=match["arrival"],
                stops=0 if stops == "non-stop" else int(stops.split()[0]),
                price=match["price"],
            )
    return [found[number] for number in sorted(found)]


def find_edge_pid(text: str) -> int | None:
    """`apps` replies with a sentence that holds a JSON list, frontmost app first."""
    start = text.find("[")
    if start >= 0:
        try:
            apps, _ = json.JSONDecoder().raw_decode(text[start:])
        except ValueError:
            apps = []
        for app in apps:
            if isinstance(app, dict) and re.search(r"edge", str(app.get("app")), re.IGNORECASE):
                return int(app["pid"])
    return None


# Choosing the next action


@dataclass(frozen=True)
class Call:
    tool: str
    args: dict[str, Any]
    text: str = ""
    ok: bool = True


def next_step(calls: list[Call], trip: Trip, site_url: str, resumed: bool) -> Call | FlightResults:
    """Pick one action from what has happened since the latest user message."""
    if len(calls) >= MAX_CALLS:
        raise ScriptedSearchError("The demo search took too many steps, so it was stopped.")
    if not calls:
        # After an interruption the page may be half filled in, so look before touching anything.
        return Call("apps", {}) if resumed else Call("open_url", {"url": site_url})
    last = calls[-1]
    if last.tool == "open_url":
        return Call("apps", {})
    if last.tool == "apps":
        if "select" in last.args and last.ok:
            return Call("computer", {})
        pid = find_edge_pid(last.text) if last.ok else None
        if pid is not None:
            return Call("apps", {"select": pid})
        if sum(call.tool == "apps" for call in calls) >= MAX_BLIND_LOOKS:
            raise ScriptedSearchError("Edge didn't open on the desktop. Please try again.")
        return Call("apps", {})

    view, rows = view_id(last.text), parse_rows(last.text)
    if view is None and not last.ok and "apps" in last.text:
        return Call("apps", {})  # the driver lost track of the selected app
    shown = {row.label.lower() for row in rows}
    clicked = _targets(calls)

    if view is not None and trip.title.lower() in shown and (flights := parse_flights(rows)):
        sort = _control(rows, SORT)
        if sort is not None and SORT not in clicked:
            return _act(view, {"click": {"row": sort.index}})
        return _answer(trip, flights)

    fields = [_control(rows, name, editable=True) for name in (FROM, TO, DATE)]
    search = _control(rows, SEARCH)
    if view is None or search is None or None in fields:
        blind = _trailing_looks(calls)
        if blind >= MAX_BLIND_LOOKS:
            raise ScriptedSearchError("The demo flight site didn't load. Please try again.")
        if resumed and blind == 2 and not any(call.tool == "open_url" for call in calls):
            return Call("open_url", {"url": site_url})
        return _look()

    wanted = {FROM: trip.origin, TO: trip.destination, DATE: trip.day.isoformat()}
    for field in filter(None, fields):
        value, edits = wanted[field.label], clicked.count(field.label)
        # Some controls don't report their value: trust the edit then, and let the results decide.
        if field.value == value or (field.value is None and edits >= 2):
            continue
        if edits >= MAX_EDITS:
            raise ScriptedSearchError(f"The demo site didn't accept a value for “{field.label}”.")
        if edits == 0:
            return _act(view, {"set": {"row": field.index, "value": value}})
        return _act(
            view,
            {"click": {"row": field.index}},
            {"shortcut": "select_all"},
            {"insert": value},
        )

    if clicked[-1] == SEARCH:
        return _look()  # the results may still be on their way
    if clicked.count(SEARCH) >= MAX_SEARCHES:
        raise ScriptedSearchError("The demo flight site didn't show any results.")
    return _act(view, {"click": {"row": search.index}})


def _look() -> Call:
    return Call("computer", {"query": QUERY})


def _act(view: int, *actions: dict[str, Any]) -> Call:
    """Controls go by row number: a field and its caption share a name, which the driver rejects."""
    return Call(
        "computer",
        {
            "view": view,
            "actions": list(actions),
            "query": QUERY,
            "wait_for": "change",
            "wait_ms": 1500,
        },
    )


def _targets(calls: list[Call]) -> list[str | None]:
    """The control each call acted on: its row number, looked up in the screen before it."""
    targets: list[str | None] = []
    screen: dict[int | None, str] = {}
    for call in calls:
        rows = [
            details["row"]
            for action in call.args.get("actions") or []
            for details in action.values()
            if isinstance(details, dict) and "row" in details
        ]
        targets.append(_known_name(screen.get(rows[0])) if rows else None)
        screen = {row.index: row.label for row in parse_rows(call.text)}
    return targets


def _known_name(label: str | None) -> str | None:
    names = (FROM, TO, DATE, SEARCH, SORT)
    return next((name for name in names if label and name.lower() == label.lower()), label)


def _control(rows: list[Row], label: str, *, editable: bool = False) -> Row | None:
    for row in rows:
        if row.index is None or row.label.lower() != label.lower():
            continue
        if not editable or "edit" in row.role or "combo" in row.role:
            return replace(row, label=label)
    return None


def _trailing_looks(calls: list[Call]) -> int:
    count = 0
    for call in reversed(calls):
        if call.tool != "computer" or "actions" in call.args:
            break
        count += 1
    return count


def _answer(trip: Trip, flights: list[Flight]) -> FlightResults:
    shown = [f for f in flights if f.stops == 0] if trip.nonstop_only else flights
    route = f"{trip.origin} to {trip.destination} on {trip.day.day} {trip.day:%B %Y}"
    kind = "non-stop flight" if trip.nonstop_only else "flight"
    note = "These come from the Skylark Demo mock site, so they aren't real flights."
    if not shown:
        return FlightResults(summary=f"I found no {kind}s from {route}. {note}")
    cheapest = min(shown, key=lambda f: float(re.sub(r"[^\d.]", "", f.price)))
    count = f"{len(shown)} {kind}{'s' if len(shown) != 1 else ''}"
    return FlightResults(
        summary=f"I found {count} from {route}. The cheapest is {cheapest.price} with "
        f"{cheapest.airline}, leaving at {cheapest.departure}. {note}",
        flights=shown,
    )


# The pydantic-ai model


def build_scripted_model(site_url: str, resume_marker: str) -> FunctionModel:
    """`resume_marker` starts the prompts the agent adds itself after an interruption."""
    if not site_url.startswith(("http://", "https://")):
        raise ScriptedSearchError("The demo flight site isn't set up yet.")

    async def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        prompts = list(_prompts(messages))
        asked = [text for text in prompts if not text.startswith(resume_marker)]
        resumed = bool(prompts) and prompts[-1].startswith(resume_marker)
        step = next_step(_calls(messages), parse_trip(asked), site_url, resumed)
        await asyncio.sleep(PACE_S)
        if isinstance(step, FlightResults):
            part = ToolCallPart(info.output_tools[0].name, step.model_dump(mode="json"))
        else:
            part = ToolCallPart(step.tool, step.args)
        return ModelResponse(parts=[part])

    return FunctionModel(respond, model_name="scripted-demo")


def _prompts(messages: list[ModelMessage]) -> Iterator[str]:
    for message in messages:
        for part in message.parts:
            if isinstance(part, UserPromptPart):
                yield (
                    part.content
                    if isinstance(part.content, str)
                    else result_text([item for item in part.content if isinstance(item, str)])
                )


def _calls(messages: list[ModelMessage]) -> list[Call]:
    """The desktop calls made since the latest user message, with their results."""
    pending: dict[str, ToolCallPart] = {}
    calls: list[Call] = []
    for message in messages:
        if isinstance(message, ModelRequest) and any(
            isinstance(part, UserPromptPart) for part in message.parts
        ):
            calls, pending = [], {}
        for part in message.parts:
            if isinstance(part, ToolCallPart):
                pending[part.tool_call_id] = part
            elif isinstance(part, ToolReturnPart) and part.tool_call_id in pending:
                call = pending.pop(part.tool_call_id)
                calls.append(
                    Call(
                        call.tool_name,
                        call.args_as_dict(),
                        result_text(part.content),
                        part.outcome == "success",
                    )
                )
    return calls
