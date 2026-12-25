from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier
import sqlite3

import pytest

from eventos.__main__ import DEMO_DIRECTORY
from eventos.agent import Agent
from eventos.roster import Assignment, load_directory
from eventos.state import Confirmation, RosterStore, StateError


@pytest.fixture
def initial():
    return load_directory(DEMO_DIRECTORY)


def confirmation(store, operation_id="plan-1", position="P05", absent="S03", replacement="S04"):
    return Confirmation(store.dataset_id, 0, operation_id, position, absent, replacement)


def test_confirmation_reopens_and_replays_once(tmp_path, initial):
    path = tmp_path / "state.sqlite3"
    store = RosterStore(path, initial)
    assert store.snapshot().roster == initial
    selection = confirmation(store)

    first = store.confirm(selection)
    reopened = RosterStore(path, initial)
    assert reopened.confirm(selection) == first
    snapshot = reopened.snapshot()
    assert snapshot.version == 1
    assert snapshot.changes == (first,)
    assert Assignment("P05", "S04") in snapshot.roster.assignments
    assert Assignment("P05", "S03") not in snapshot.roster.assignments
    assert Agent().run("S03 在 P05 缺席", snapshot.roster)["error_code"] == "assignment_not_found"


def test_stale_confirmation_keeps_the_first_change(tmp_path, initial):
    store = RosterStore(tmp_path / "state.sqlite3", initial)
    overlapping = confirmation(store, "plan-2", "P06", "S02", "S04")
    store.confirm(confirmation(store))

    with pytest.raises(StateError, match="v1") as caught:
        store.confirm(overlapping)
    assert caught.value.code == "stale_version"
    assert store.snapshot().version == 1
    assert Assignment("P06", "S02") in store.snapshot().roster.assignments


def test_commit_revalidates_and_rolls_back_rejected_plan(tmp_path, initial):
    store = RosterStore(tmp_path / "state.sqlite3", initial)
    with pytest.raises(StateError) as caught:
        store.confirm(confirmation(store, replacement="S02"))
    assert caught.value.code == "invalid_plan"
    assert store.snapshot().roster == initial
    assert store.snapshot().changes == ()


def test_committed_operation_cannot_be_reused_for_a_different_choice(tmp_path, initial):
    store = RosterStore(tmp_path / "state.sqlite3", initial)
    selection = confirmation(store, position="P06", absent="S02")
    store.confirm(selection)
    with pytest.raises(StateError) as caught:
        store.confirm(replace(selection, replacement_id="S09"))
    assert caught.value.code == "confirmation_mismatch"
    assert store.snapshot().version == 1


def test_activity_content_isolates_history_and_normalizes_order(tmp_path, initial):
    path = tmp_path / "state.sqlite3"
    store = RosterStore(path, initial)
    selection = confirmation(store)
    store.confirm(selection)
    reordered = replace(initial, assignments=initial.assignments[::-1])
    assert RosterStore(path, reordered).snapshot() == store.snapshot()

    modified = replace(initial, assignments=initial.assignments[:-1])
    other = RosterStore(path, modified)
    assert other.snapshot().version == 0
    with pytest.raises(StateError) as caught:
        other.confirm(selection)
    assert caught.value.code == "dataset_mismatch"


def test_two_concurrent_confirmations_cannot_commit_the_same_version(tmp_path, initial):
    path = tmp_path / "state.sqlite3"
    store = RosterStore(path, initial)
    start = Barrier(2)

    def submit(selection):
        client = RosterStore(path, initial)
        start.wait(timeout=5)
        try:
            client.confirm(selection)
        except StateError as error:
            return error.code
        return "committed"

    selections = [confirmation(store), confirmation(store, "plan-2", "P06", "S02", "S04")]
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(submit, selections))
    assert sorted(results) == ["committed", "stale_version"]
    assert store.snapshot().version == 1


def test_storage_failure_during_insert_rolls_back_everything(tmp_path, initial):
    path = tmp_path / "state.sqlite3"
    store = RosterStore(path, initial)
    with sqlite3.connect(path) as db:
        db.execute("CREATE TRIGGER reject_write BEFORE INSERT ON replacements BEGIN SELECT RAISE(ABORT, 'write failed'); END")
    with pytest.raises(StateError) as caught:
        store.confirm(confirmation(store))
    assert caught.value.code == "state_unavailable"
    assert store.snapshot().version == 0
    assert store.snapshot().roster == initial


def test_invalid_database_is_a_structured_state_error(tmp_path, initial):
    path = tmp_path / "state.sqlite3"
    path.write_bytes(b"corrupted SQLite data")
    with pytest.raises(StateError) as caught:
        RosterStore(path, initial)
    assert caught.value.code == "state_unavailable"
