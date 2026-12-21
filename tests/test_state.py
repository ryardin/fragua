import sqlite3
import threading
from datetime import timedelta
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from fragua.errors import FraguaError
from fragua.state.labels import (
    STYLES,
    TRANSITIONS,
    InvalidTransition,
    Status,
    check_transition,
)
from fragua.state.store import (
    Key,
    Lease,
    LeaseLost,
    StaleFencingToken,
    VersionConflict,
    WorkState,
    fenced,
)
from tests.fakes import FakeClock, MemoryTraceSink
from tests.helpers import make_run

TTL = timedelta(minutes=5)
KEY = Key.of("Org/A", 12)


@pytest.fixture
def state(tmp_path: Path) -> WorkState:
    return WorkState(tmp_path / "estado" / "trabajo.db")


@pytest.mark.scenario("STATE-001-S1")
def test_only_one_owner_per_issue(state: WorkState) -> None:
    clock = FakeClock()
    first = state.acquire(KEY, "corrida-a", TTL, clock.now)
    assert first is not None
    assert first.token == 1
    assert state.acquire(KEY, "corrida-b", TTL, clock.now) is None
    assert state.acquire(Key.of("org/a", 12), "corrida-b", TTL, clock.now) is None
    other = state.acquire(Key.of("org/a", 13), "corrida-b", TTL, clock.now)
    assert other is not None
    assert other.token == 1


@pytest.mark.scenario("STATE-001-S1")
def test_concurrent_processes_get_one_lease(state: WorkState) -> None:
    clock = FakeClock()
    winners: list[str] = []
    errors: list[BaseException] = []
    start = threading.Barrier(8)
    store = WorkState(state.path)

    def contend(owner: str) -> None:
        start.wait()
        try:
            if store.acquire(KEY, owner, TTL, clock.now) is not None:
                winners.append(owner)
        except BaseException as exc:  # noqa: BLE001 - se revisa abajo
            errors.append(exc)

    threads = [threading.Thread(target=contend, args=(f"c{n}",)) for n in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    assert len(winners) == 1


@pytest.mark.scenario("STATE-002-S1")
def test_a_run_that_lost_its_lease_cannot_write(state: WorkState) -> None:
    clock = FakeClock()
    sink = MemoryTraceSink()
    run = make_run(sink, clock)
    old = state.acquire(KEY, "corrida-a", TTL, clock.now)
    assert old is not None
    clock.advance(TTL + timedelta(seconds=1))
    new = state.acquire(KEY, "corrida-b", TTL, clock.now)
    assert new is not None
    assert new.token == old.token + 1

    pushed: list[str] = []
    with pytest.raises(StaleFencingToken, match="otra corrida"):
        fenced(state, old, run, clock.now, lambda: pushed.append("a"))
    assert pushed == []
    assert sink.events[-1].event == "stale_fencing_token"
    assert sink.events[-1].data == {"token": old.token, "newest": new.token}

    assert fenced(state, new, run, clock.now, lambda: "hecho") == "hecho"


def test_expired_lease_cannot_write_even_if_nobody_took_it(state: WorkState) -> None:
    clock = FakeClock()
    sink = MemoryTraceSink()
    lease = state.acquire(KEY, "corrida-a", TTL, clock.now)
    assert lease is not None
    clock.advance(TTL)
    with pytest.raises(LeaseLost, match="venció"):
        fenced(state, lease, make_run(sink, clock), clock.now, lambda: None)
    assert sink.events[-1].event == "lease_lost"


@pytest.mark.scenario("STATE-003-S1")
def test_lease_expires_unless_renewed(state: WorkState) -> None:
    clock = FakeClock()
    lease = state.acquire(KEY, "corrida-a", TTL, clock.now)
    assert lease is not None
    clock.advance(TTL - timedelta(seconds=1))
    lease = state.renew(lease, TTL, clock.now)
    clock.advance(TTL - timedelta(seconds=1))
    assert state.acquire(KEY, "corrida-b", TTL, clock.now) is None
    state.check(lease, clock.now)

    clock.advance(timedelta(seconds=2))
    with pytest.raises(LeaseLost):
        state.renew(lease, TTL, clock.now)
    assert state.acquire(KEY, "corrida-b", TTL, clock.now) is not None


def test_release_frees_only_its_own_lease(state: WorkState) -> None:
    clock = FakeClock()
    old = state.acquire(KEY, "corrida-a", TTL, clock.now)
    assert old is not None
    state.release(old)
    new = state.acquire(KEY, "corrida-b", TTL, clock.now)
    assert new is not None
    state.release(old)
    assert state.acquire(KEY, "corrida-c", TTL, clock.now) is None
    state.check(new, clock.now)


@settings(max_examples=40, deadline=None)
@given(
    st.lists(
        st.tuples(st.sampled_from(["tomar", "liberar", "esperar"]), st.integers(1, 3)),
        max_size=25,
    )
)
def test_fencing_token_never_goes_down(steps: list[tuple[str, int]]) -> None:
    import tempfile

    with tempfile.TemporaryDirectory() as folder:
        state = WorkState(Path(folder) / "trabajo.db")
        clock = FakeClock()
        tokens: list[int] = []
        leases: dict[int, Lease] = {}
        for action, issue in steps:
            key = Key.of("org/a", issue)
            if action == "tomar":
                lease = state.acquire(key, "c", TTL, clock.now)
                if lease is not None:
                    tokens.append(lease.token)
                    previous = leases.get(issue)
                    assert previous is None or lease.token > previous.token
                    leases[issue] = lease
            elif action == "liberar" and issue in leases:
                state.release(leases[issue])
            else:
                clock.advance(TTL)
        for issue, lease in leases.items():
            newest = state.acquire(Key.of("org/a", issue), "último", TTL, clock.now + TTL * 2)
            assert newest is not None
            assert newest.token > lease.token


@pytest.mark.scenario("STATE-005-S1")
def test_state_updates_detect_concurrent_writes(state: WorkState) -> None:
    clock = FakeClock()
    lease = state.acquire(KEY, "corrida-a", TTL, clock.now)
    assert lease is not None
    assert state.item(KEY) is None
    first = state.save(lease, "in-progress", {"pr": None}, 0, clock.now)
    assert first.version == 1
    with pytest.raises(VersionConflict):
        state.save(lease, "in-progress", {}, 0, clock.now)

    read = state.item(KEY)
    assert read is not None
    assert read.version == 1
    assert read.data == {"pr": None}
    state.save(lease, "paused", {"pr": 3}, read.version, clock.now)
    with pytest.raises(VersionConflict, match="versión 1"):
        state.save(lease, "done", {}, read.version, clock.now)
    final = state.item(KEY)
    assert final is not None
    assert (final.state, final.version, final.data) == ("paused", 2, {"pr": 3})


def test_state_writes_need_the_lease(state: WorkState) -> None:
    clock = FakeClock()
    old = state.acquire(KEY, "corrida-a", TTL, clock.now)
    assert old is not None
    clock.advance(TTL * 2)
    assert state.acquire(KEY, "corrida-b", TTL, clock.now) is not None
    with pytest.raises(StaleFencingToken):
        state.save(old, "done", {}, 0, clock.now)
    assert state.item(KEY) is None


@pytest.mark.scenario("GH-002-S1")
def test_each_event_is_processed_once(state: WorkState) -> None:
    clock = FakeClock()
    assert not state.seen("labeled:1")
    assert state.first_time("labeled:1", clock.now)
    assert not state.first_time("labeled:1", clock.now)
    assert state.seen("labeled:1")
    assert WorkState(state.path).seen("labeled:1")
    assert state.first_time("labeled:2", clock.now)


def test_newer_database_is_not_touched(state: WorkState) -> None:
    with sqlite3.connect(state.path) as db:
        db.execute("PRAGMA user_version = 99")
    with pytest.raises(FraguaError, match="Actualizá Fragua"):
        WorkState(state.path)


@pytest.mark.scenario("GH-005-S1")
def test_only_listed_label_changes_are_valid() -> None:
    with pytest.raises(InvalidTransition, match="`ready-for-spec` a `done`"):
        check_transition(Status.READY_FOR_SPEC, Status.DONE)
    check_transition(Status.READY_FOR_DEV, Status.IN_PROGRESS)
    with pytest.raises(InvalidTransition):
        check_transition(Status.READY_FOR_DEV, Status.DONE)
    with pytest.raises(InvalidTransition):
        check_transition(Status.DONE, Status.IN_PROGRESS)
    for status in Status:
        with pytest.raises(InvalidTransition):
            check_transition(status, status)


def test_every_status_has_transitions_and_a_style() -> None:
    assert set(TRANSITIONS) == set(Status)
    assert set(STYLES) == set(Status)
    for style in STYLES.values():
        assert len(style.color) == 6
        assert len(style.description) <= 100
