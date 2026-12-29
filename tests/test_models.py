from itertools import product

import pytest

from windows_cua.models import FINAL_STATES, InvalidTransition, RunState, RunStatus

S = RunState
ALLOWED = {
    (S.queued, S.starting_desktop),
    (S.queued, S.cancelled),
    (S.queued, S.failed),
    (S.starting_desktop, S.searching),
    (S.starting_desktop, S.cancelled),
    (S.starting_desktop, S.failed),
    (S.searching, S.done),
    (S.searching, S.cancelled),
    (S.searching, S.failed),
    (S.searching, S.starting_desktop),
}


@pytest.mark.parametrize(("old", "new"), list(product(RunState, RunState)))
def test_every_transition(old: RunState, new: RunState) -> None:
    status = RunStatus(state=old)
    if (old, new) in ALLOWED:
        moved = status.moved_to(new, "why")
        assert moved.state == new
        assert moved.history[-1].message == "why"
        assert len(moved.history) == len(status.history) + 1
        assert status.state == old
    else:
        with pytest.raises(InvalidTransition):
            status.moved_to(new)


def test_final_states_are_the_dead_ends() -> None:
    assert {s for s in RunState if not any(old == s for old, _ in ALLOWED)} == FINAL_STATES
