"""The scripted demo search, against a fake desktop that replies in Cua Driver's text format."""

from __future__ import annotations

import base64
import json
import re
import shutil
import subprocess
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import ImageContent, TextContent

from windows_cua import scripted
from windows_cua.models import FlightResults
from windows_cua.scripted import (
    DATE,
    FROM,
    QUERY,
    SEARCH,
    SORT,
    TO,
    Call,
    ScriptedSearchError,
    Trip,
    find_edge_pid,
    next_step,
    parse_flights,
    parse_rows,
    parse_trip,
    view_id,
)

SITE = "https://demo.example/mock/"
MOCK_SITE = Path(__file__).parent.parent / "windows_cua" / "mock_site"
TODAY = date(2026, 12, 29)
JPEG = b"\xff\xd8fake\xff\xd9"
FLIGHTS = [
    "Skylark Air, departs 07:35, arrives 10:01, non-stop, £124",
    "Nimbus Airways, departs 09:45, arrives 12:11, non-stop, £78",
    "Aurora Jet, departs 22:25, arrives 01:41+1, 1 stop, £111",
]


class FakeDesktop:
    """The mock site in Edge, as `apps` and `computer` would show it. Also an MCP server."""

    def __init__(self, sandbox_id: str = "sb-1") -> None:
        self.object_id = sandbox_id
        self.alive = True
        self.opened: list[str] = []
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.clicks: list[str] = []
        self.fields = {FROM: "", TO: "", DATE: ""}
        self.results: str | None = None
        self.sorted = False
        self.selected = False
        self.view = 0
        self.ignore_set = False
        self.before_call: Any = None  # async hook(desktop, name, args)

    def open(self, url: str) -> None:
        self.opened.append(url)
        self.fields = dict.fromkeys(self.fields, "")
        self.results, self.sorted = None, False

    def apps(self, args: dict[str, Any]) -> str:
        if args.get("select"):
            self.selected = True
            return f"Selected msedge.exe (PID {args['select']})."
        listed = [
            {"pid": 11, "app": "explorer.exe", "windows": []},
            {"pid": 42, "app": "msedge.exe", "windows": [{"window_id": 7, "title": "Skylark"}]},
        ]
        return f"Apps with visible windows, frontmost first: {json.dumps(listed)}. Selected: none."

    def computer(self, args: dict[str, Any]) -> str:
        if not self.selected:
            raise ValueError("No app selected. Use apps to select an app.")
        log = []
        if args.get("actions"):
            if args.get("view") != self.view:
                raise ValueError("That view was already used.")
            log = [self._act(action) for action in args["actions"]]
        self.view += 1
        return "\n".join([*log, f"Current view {self.view} · window 7", *self._tree()])

    def _act(self, action: dict[str, Any]) -> str:
        [(kind, target)] = action.items()
        if isinstance(target, dict):
            rows = dict(re.findall(r'\[(\d+)\] \w+ "([^"]+)"', "\n".join(self._tree())))
            if "row" not in target:
                raise ValueError("Ambiguous name. No input sent for this action.")
            target = {**target, "name": rows[str(target["row"])]}
        if kind == "set" and not self.ignore_set:
            self.fields[target["name"]] = target["value"]
        elif kind == "insert":
            self.fields[self.clicks[-1]] = target
        elif kind == "click":
            self.clicks.append(target["name"])
            if target["name"] == SEARCH:
                self.results = "Results for {} to {} on {}".format(*self.fields.values())
            elif target["name"] == SORT:
                self.sorted = True
        return f"1. {kind} ok"

    def _tree(self) -> list[str]:
        if not self.opened:
            return [' - [0] Document "New tab"']
        tree = [' - [3] Document "Skylark Demo - flight search with made-up data"']
        for i, (name, value) in enumerate(self.fields.items()):
            shown = f'value="{value}" ' if value else ""
            tree.append(f'  - [{10 + 2 * i}] Text "{name}"')
            tree.append(
                f'  - [{11 + 2 * i}] Edit "{name}" [{shown}id=f{i} actions=[set_value,text]]'
            )
        tree.append(f'  - [18] Button "{SEARCH}"')
        if self.results:
            tree += [f'  - Text "{self.results}"', f'  - [20] Button "{SORT}"']
            flights = FLIGHTS
            if self.sorted:
                flights = sorted(FLIGHTS, key=lambda f: int(f.rpartition("£")[2]))
            for i, flight in enumerate(flights, 1):
                tree.append(f'   - [{30 + i}] DataItem "Flight {i}: {flight}"')
                tree.append(f'    - [{50 + i}] Button "Details of Flight {i}: {flight}"')
        return tree

    def server(self) -> MCPServer:
        server = MCPServer("fake-cua-driver")

        async def reply(name: str, args: dict[str, Any]) -> str:
            args = {key: value for key, value in args.items() if value is not None}
            self.calls.append((name, args))
            if self.before_call:
                await self.before_call(self, name, args)
            try:
                return self.apps(args) if name == "apps" else self.computer(args)
            except ValueError as error:
                raise ToolError(str(error)) from error

        @server.tool(structured_output=False)
        async def apps(select: int | None = None, launch: str | None = None) -> list[TextContent]:
            return [TextContent(text=await reply("apps", {"select": select, "launch": launch}))]

        @server.tool(structured_output=False)
        async def computer(
            view: int | None = None,
            actions: list[dict[str, Any]] | None = None,
            query: str | None = None,
            format: str | None = None,
            max_width: int | None = None,
            quality: int | None = None,
            wait_for: str | None = None,
            wait_ms: int | None = None,
        ) -> list[TextContent | ImageContent]:
            text = await reply(
                "computer",
                {
                    "view": view,
                    "actions": actions,
                    "query": query,
                    "format": format,
                    "max_width": max_width,
                },
            )
            image = base64.b64encode(JPEG).decode()
            return [TextContent(text=text), ImageContent(data=image, mime_type="image/jpeg")]

        @server.tool(structured_output=False)
        async def browser() -> str:
            raise AssertionError("the agent must not see this tool")

        return server


def drive(desktop: FakeDesktop, trip: Trip, *, resumed: bool = False) -> tuple[FlightResults, int]:
    calls: list[Call] = []
    while True:
        step = next_step(calls, trip, SITE, resumed)
        if isinstance(step, FlightResults):
            return step, len(calls)
        text, ok = "", True
        try:
            if step.tool == "open_url":
                desktop.open(step.args["url"])
            else:
                text = getattr(desktop, step.tool)(step.args)
        except ValueError as error:
            text, ok = str(error), False
        calls.append(Call(step.tool, step.args, text, ok))


@pytest.mark.parametrize(
    ("message", "origin", "destination", "day"),
    [
        ("Find flights from London to Lisbon on 2027-02-10", "London", "Lisbon", "2027-02-10"),
        ("I want to fly to New York from san francisco tomorrow", "San Francisco", "New York",
         "2026-12-30"),
        ("cheapest Paris to Rome, 3rd of March", "Paris", "Rome", "2027-03-03"),
        ("flights from Berlin to Oslo on Feb 9, 2028 please", "Berlin", "Oslo", "2028-02-09"),
        ("from São Paulo to Lima next week", "São Paulo", "Lima", "2027-01-05"),
        ("from Madrid to Porto on Friday", "Madrid", "Porto", "2027-01-01"),
        ("somewhere sunny", "London", "Lisbon", "2027-01-28"),
    ],
)  # fmt: skip
def test_parse_trip(message: str, origin: str, destination: str, day: str) -> None:
    trip = parse_trip([message], TODAY)
    assert (trip.origin, trip.destination, trip.day.isoformat()) == (origin, destination, day)


def test_follow_up_changes_only_what_it_mentions() -> None:
    first = "from London to Lisbon on 2027-02-10"
    trip = parse_trip([first, "what about the day after, direct only?"], TODAY)
    assert (trip.origin, trip.destination) == ("London", "Lisbon")
    assert trip.day == date(2027, 2, 11)
    assert trip.nonstop_only
    assert parse_trip([first, "and to Porto?"], TODAY).destination == "Porto"


def test_same_city_twice_is_refused() -> None:
    with pytest.raises(ScriptedSearchError):
        parse_trip(["from Rome to Rome"], TODAY)


def test_reads_cua_driver_text() -> None:
    text = (
        'Windows: {}\nCurrent view 2 · window 197002\nHeadings [5] "Results"\n'
        ' - [12] Edit "Flying from" value="London" @(1,2) 3x4\n'
        ' - [13] Edit "Flying to" = "Lisbon" [id=to]\n'
        ' - [14] Edit "Departure date" [id=date actions=[set_value]]\n'
        ' - Text "£84"\n'
    )
    assert view_id(text) == 2
    rows = parse_rows(text)
    assert [(r.index, r.role, r.label, r.value) for r in rows] == [
        (12, "edit", "Flying from", "London"),
        (13, "edit", "Flying to", "Lisbon"),
        (14, "edit", "Departure date", None),
        (None, "text", "£84", None),
    ]
    assert view_id("Stopped.") is None
    assert find_edge_pid(FakeDesktop().apps({})) == 42
    assert find_edge_pid("Apps: []") is None


def test_search_reads_what_the_page_shows() -> None:
    desktop = FakeDesktop()
    trip = Trip("London", "Lisbon", date(2027, 2, 10))
    results, steps = drive(desktop, trip)
    assert 8 <= steps <= 12
    assert desktop.clicks == [SEARCH, SORT]
    assert [f.price for f in results.flights] == ["£78", "£111", "£124"]
    assert results.flights[1].stops == 1
    assert results.flights[1].arrival == "01:41+1"
    assert "mock site" in results.summary


def test_types_when_set_does_not_stick() -> None:
    desktop = FakeDesktop()
    desktop.ignore_set = True
    results, _ = drive(desktop, Trip("London", "Lisbon", date(2027, 2, 10)))
    assert results.flights
    assert desktop.fields[FROM] == "London"


def test_resume_keeps_the_half_filled_form() -> None:
    desktop = FakeDesktop()
    desktop.open(SITE)
    desktop.fields[FROM] = "London"
    results, _ = drive(desktop, Trip("London", "Lisbon", date(2027, 2, 10)), resumed=True)
    assert results.flights
    assert desktop.opened == [SITE]


def test_resume_opens_the_site_if_it_never_opened() -> None:
    desktop = FakeDesktop()
    results, _ = drive(desktop, Trip("London", "Lisbon", date(2027, 2, 10)), resumed=True)
    assert results.flights
    assert desktop.opened == [SITE]


def test_gives_up_when_the_site_never_loads(monkeypatch: pytest.MonkeyPatch) -> None:
    desktop = FakeDesktop()
    monkeypatch.setattr(desktop, "_tree", list)
    with pytest.raises(ScriptedSearchError, match="didn't load"):
        drive(desktop, Trip(day=TODAY))


def test_site_url_is_needed() -> None:
    with pytest.raises(ScriptedSearchError):
        scripted.build_scripted_model("", "[x]")


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node")
def test_mock_site_labels_can_be_read_back() -> None:
    code = (
        f"const m = require({json.dumps(str(MOCK_SITE / 'app.js'))});"
        "const f = m.flightsFor('London', 'Lisbon', '2027-02-10');"
        "console.log(JSON.stringify(f.map((x, i) => m.describe(x, i + 1))))"
    )
    outputs = {
        subprocess.run(["node", "-e", code], capture_output=True, text=True, check=True).stdout
        for _ in range(2)
    }
    assert len(outputs) == 1, "the same search must give the same flights"
    labels = json.loads(outputs.pop())
    flights = parse_flights(parse_rows("\n".join(f' - [1] Button "{label}"' for label in labels)))
    assert len(flights) == len(labels) == 6


def test_mock_site_matches_the_script_and_stays_offline() -> None:
    html = (MOCK_SITE / "index.html").read_text()
    source = html + (MOCK_SITE / "app.js").read_text() + (MOCK_SITE / "style.css").read_text()
    for name in (FROM, TO, DATE):
        assert f">{name}</label>" in html
    for name in (SEARCH, SORT):
        assert f">{name}</button>" in html
    assert "Results for ${from} to ${to} on ${date}" in source
    assert "made up" in html
    assert "://" not in source
    assert "fetch(" not in source
    assert len(QUERY) <= 256
