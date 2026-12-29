"""Run states, events and results. Pure Python: no Modal, no Windows."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, Field


def utcnow() -> datetime:
    return datetime.now(UTC)


class RunState(StrEnum):
    queued = "queued"
    starting_desktop = "starting_desktop"
    searching = "searching"
    done = "done"
    failed = "failed"
    cancelled = "cancelled"


FINAL_STATES = frozenset({RunState.done, RunState.failed, RunState.cancelled})

TRANSITIONS: dict[RunState, frozenset[RunState]] = {
    RunState.queued: frozenset({RunState.starting_desktop, RunState.cancelled, RunState.failed}),
    RunState.starting_desktop: frozenset({RunState.searching, RunState.cancelled, RunState.failed}),
    RunState.searching: frozenset(
        {RunState.done, RunState.cancelled, RunState.failed, RunState.starting_desktop}
    ),
    RunState.done: frozenset(),
    RunState.failed: frozenset(),
    RunState.cancelled: frozenset(),
}


class InvalidTransition(ValueError):
    pass


class StateChange(BaseModel):
    state: RunState
    at: datetime = Field(default_factory=utcnow)
    message: str | None = None


class RunStatus(BaseModel):
    """Stored whole under run:{id}:state, so a move and its history are one write."""

    state: RunState = RunState.queued
    history: list[StateChange] = Field(default_factory=lambda: [StateChange(state=RunState.queued)])

    def moved_to(self, new: RunState, message: str | None = None) -> RunStatus:
        if new not in TRANSITIONS[self.state]:
            raise InvalidTransition(f"{self.state} -> {new}")
        change = StateChange(state=new, message=message)
        return RunStatus(state=new, history=[*self.history, change])


class Flight(BaseModel):
    airline: str
    departure: str = Field(description="Local departure time, e.g. 07:45")
    arrival: str = Field(description="Local arrival time, e.g. 10:30 or 10:30+1")
    stops: int = Field(ge=0)
    price: str = Field(description="Price with currency, exactly as shown, e.g. £84")
    link: str | None = Field(default=None, description="http(s) URL, only if visible")


class FlightResults(BaseModel):
    summary: str = Field(description="One or two sentences answering the user")
    flights: list[Flight] = Field(default_factory=list)


class RunResult(BaseModel):
    outcome: Literal["done", "failed", "cancelled"]
    summary: str = ""
    flights: list[Flight] = Field(default_factory=list)
    error: str | None = None


class RunRequest(BaseModel):
    run_id: str
    session_id: str
    message: str
    created_at: datetime = Field(default_factory=utcnow)


class DesktopRecord(BaseModel):
    sandbox_id: str
    created_at: datetime = Field(default_factory=utcnow)


class DesktopSnapshot(BaseModel):
    snapshot_id: str
    spec: str  # what it was made from: a snapshot of anything else is not used
    created_at: datetime = Field(default_factory=utcnow)


class StateChangedEvent(BaseModel):
    type: Literal["state_changed"] = "state_changed"
    state: RunState
    at: datetime
    message: str | None = None
    result: RunResult | None = None  # set only on a final state


class StepProgressEvent(BaseModel):
    type: Literal["step"] = "step"
    at: datetime
    text: str
    status: Literal["running", "done", "failed"]
    tool_call_id: str | None = None
