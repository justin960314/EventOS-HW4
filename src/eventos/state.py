"""Persist confirmed replacements and rebuild the latest roster from the journal."""

import hashlib
import json
import os
import sqlite3
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path

from .roster import Assignment, EventOSError, Roster, TAIPEI, parse_datetime
from .tools import validate_plan

DEFAULT_STATE_DB = Path(__file__).resolve().parents[2] / "state" / "eventos.sqlite3"
SCHEMA = """
CREATE TABLE IF NOT EXISTS replacements (
    dataset_id TEXT NOT NULL,
    version INTEGER NOT NULL CHECK (version > 0),
    operation_id TEXT NOT NULL,
    position_id TEXT NOT NULL,
    absent_id TEXT NOT NULL,
    replacement_id TEXT NOT NULL,
    confirmed_at TEXT NOT NULL,
    PRIMARY KEY (dataset_id, version),
    UNIQUE (dataset_id, operation_id)
)
"""


class StateError(EventOSError):
    """The state could not be read or the confirmation could not be committed."""


def state_db_path() -> Path:
    return Path(os.environ.get("EVENTOS_STATE_DB") or DEFAULT_STATE_DB)


def dataset_id(roster: Roster) -> str:
    """Identify the parsed starting roster independently of CSV row order and encoding."""
    canonical = {
        "staff": [(staff_id, sorted(skills)) for staff_id, skills in sorted(roster.staff.items())],
        "availability": [
            (staff_id, [(slot.start.isoformat(), slot.end.isoformat()) for slot in slots])
            for staff_id, slots in sorted(roster.availability.items())
        ],
        "positions": [
            (position_id, pos.interval.start.isoformat(), pos.interval.end.isoformat(),
             pos.required_skill, pos.required_count)
            for position_id, pos in sorted(roster.positions.items())
        ],
        "assignments": [(item.position_id, item.staff_id) for item in sorted(roster.assignments)],
    }
    encoded = json.dumps(canonical, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


@dataclass(frozen=True)
class Confirmation:
    dataset_id: str
    expected_version: int
    operation_id: str
    position_id: str
    absent_id: str
    replacement_id: str


@dataclass(frozen=True)
class Change:
    version: int
    operation_id: str
    position_id: str
    absent_id: str
    replacement_id: str
    confirmed_at: str


@dataclass(frozen=True)
class Snapshot:
    roster: Roster
    changes: tuple[Change, ...]

    @property
    def version(self) -> int:
        return len(self.changes)


class RosterStore:
    def __init__(self, path: Path, initial: Roster):
        self.path = path
        self.initial = initial
        self.dataset_id = dataset_id(initial)
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with closing(sqlite3.connect(self.path)) as db:
                db.execute(SCHEMA)
        except (OSError, sqlite3.Error) as exc:
            raise StateError("state_unavailable", "無法開啟排班紀錄。請檢查狀態目錄的權限後重試。") from exc

    def snapshot(self) -> Snapshot:
        try:
            with closing(sqlite3.connect(self.path)) as db:
                return self._read(db)
        except sqlite3.Error as exc:
            raise StateError("state_unavailable", "無法讀取排班紀錄，請稍後重試。") from exc

    def _read(self, db: sqlite3.Connection) -> Snapshot:
        rows = db.execute(
            """SELECT version, operation_id, position_id, absent_id, replacement_id, confirmed_at
               FROM replacements WHERE dataset_id = ? ORDER BY version""",
            (self.dataset_id,),
        )
        changes = tuple(Change(*row) for row in rows)
        assignments = set(self.initial.assignments)
        for expected_version, change in enumerate(changes, start=1):
            old = Assignment(change.position_id, change.absent_id)
            new = Assignment(change.position_id, change.replacement_id)
            if change.version != expected_version or old not in assignments or new in assignments:
                raise StateError("invalid_history", "排班變更紀錄不完整，請檢查資料庫。")
            try:
                parse_datetime(change.confirmed_at)
                verified = validate_plan(replace(self.initial, assignments=tuple(sorted(assignments))),
                                         change.absent_id, change.position_id, change.replacement_id)
            except (EventOSError, ValueError, TypeError, OverflowError) as exc:
                raise StateError("invalid_history", "排班變更紀錄含有無效代號或確認時間。") from exc
            if not change.operation_id or not verified["valid"]:
                raise StateError("invalid_history", "排班變更紀錄未通過方案驗證。")
            assignments.remove(old)
            assignments.add(new)
        return Snapshot(replace(self.initial, assignments=tuple(sorted(assignments))), changes)

    def confirm(self, selection: Confirmation) -> Change:
        if (type(selection.expected_version) is not int or selection.expected_version < 0
                or not isinstance(selection.operation_id, str) or not selection.operation_id.strip()
                or len(selection.operation_id) > 128
                or not all(isinstance(value, str) and value for value in
                           (selection.dataset_id, selection.position_id, selection.absent_id, selection.replacement_id))):
            raise StateError("invalid_confirmation", "確認代號或排班版本有誤。")
        if selection.dataset_id != self.dataset_id:
            raise StateError("dataset_mismatch", "排班資料已切換，請重新執行調度。")
        try:
            with closing(sqlite3.connect(self.path)) as db, db:
                db.execute("BEGIN IMMEDIATE")
                current = self._read(db)
                previous = next((item for item in current.changes
                                 if item.operation_id == selection.operation_id), None)
                if previous is not None:
                    if (previous.version, previous.position_id, previous.absent_id, previous.replacement_id) == (
                        selection.expected_version + 1, selection.position_id, selection.absent_id,
                        selection.replacement_id,
                    ):
                        return previous
                    raise StateError("confirmation_mismatch", "這次提案已確認其他方案，請重新執行調度。")
                if selection.expected_version != current.version:
                    raise StateError(
                        "stale_version",
                        f"排班已更新至 v{current.version}。請重新執行調度並確認新的方案。",
                    )
                try:
                    check = validate_plan(current.roster, selection.absent_id,
                                          selection.position_id, selection.replacement_id)
                except EventOSError as exc:
                    raise StateError("invalid_plan", str(exc)) from exc
                if not check["valid"]:
                    raise StateError("invalid_plan", check["message"])

                change = Change(
                    current.version + 1, selection.operation_id, selection.position_id,
                    selection.absent_id, selection.replacement_id, datetime.now(TAIPEI).isoformat(timespec="seconds"),
                )
                db.execute(
                    """INSERT INTO replacements
                       (dataset_id, version, operation_id, position_id, absent_id, replacement_id, confirmed_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (self.dataset_id, change.version, change.operation_id, change.position_id,
                     change.absent_id, change.replacement_id, change.confirmed_at),
                )
                return change
        except sqlite3.Error as exc:
            raise StateError("state_unavailable", "無法儲存排班變更，請稍後重試。") from exc
