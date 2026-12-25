"""Read the four EventOS CSV tables and validate their structure."""

import csv
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from io import StringIO
from pathlib import Path

TAIPEI = timezone(timedelta(hours=8))
ID_PATTERN = r"[A-Za-z][A-Za-z0-9_-]{0,31}"
FIELDS = {
    "staff.csv": ("staff_id", "skills"),
    "availability.csv": ("staff_id", "start_at", "end_at"),
    "positions.csv": ("position_id", "start_at", "end_at", "required_skill", "required_count"),
    "assignments.csv": ("position_id", "staff_id"),
}
MAX_CSV_BYTES = 2 * 1024 * 1024
MAX_ROWS = 5000


class EventOSError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class Interval:
    start: datetime
    end: datetime

    def overlaps(self, other: "Interval") -> bool:
        return self.start < other.end and other.start < self.end

    def contains(self, other: "Interval") -> bool:
        return self.start <= other.start and other.end <= self.end


@dataclass(frozen=True)
class Position:
    interval: Interval
    required_skill: str
    required_count: int


@dataclass(frozen=True, order=True)
class Assignment:
    position_id: str
    staff_id: str


@dataclass(frozen=True)
class Roster:
    staff: dict[str, frozenset[str]]
    availability: dict[str, tuple[Interval, ...]]
    positions: dict[str, Position]
    assignments: tuple[Assignment, ...]


def parse_datetime(value: str) -> datetime:
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d{1,6})?)?(?:Z|[+-]\d{2}:\d{2})?", value):
        raise ValueError("請使用 ISO 8601 日期與時間")
    parsed = datetime.fromisoformat(value)
    return parsed.replace(tzinfo=TAIPEI) if parsed.tzinfo is None else parsed.astimezone(TAIPEI)


def rows(filename: str, content: bytes):
    reader = None
    try:
        if len(content) > MAX_CSV_BYTES:
            raise EventOSError("csv_too_large", f"{filename} 超過 2 MiB，請縮小資料後重試。")
        reader = csv.DictReader(StringIO(content.decode("utf-8-sig"), newline=""), strict=True)
        header = [field.strip() for field in reader.fieldnames or []]
        missing = [field for field in FIELDS[filename] if field not in header]
        if missing:
            raise EventOSError("missing_columns", f"{filename} 缺少欄位：{', '.join(missing)}")
        if len(set(header)) != len(header) or "" in header:
            raise EventOSError("invalid_header", f"{filename} 有重複或空白欄名。")
        reader.fieldnames = header
        for number, row in enumerate(reader, 1):
            if number > MAX_ROWS:
                raise EventOSError("too_many_rows", f"{filename} 超過 5000 筆資料。")
            where = f"{filename} 第 {reader.line_num} 列"
            if None in row or any(value is None for value in row.values()):
                raise EventOSError("invalid_row", f"{where} 的欄位數和表頭不符。")
            yield where, {key: value.strip() for key, value in row.items()}
    except UnicodeDecodeError as exc:
        raise EventOSError("invalid_encoding", f"{filename} 請存為 UTF-8 CSV。") from exc
    except csv.Error as exc:
        raise EventOSError("invalid_csv", f"{filename} 第 {reader.line_num if reader else 1} 列的 CSV 格式有誤。") from exc


def read_id(value: str, field: str, where: str) -> str:
    if not re.fullmatch(ID_PATTERN, value):
        raise EventOSError("invalid_id", f"{where} 的 {field} 格式有誤。")
    return value.upper()


def read_interval(row: dict[str, str], where: str) -> Interval:
    try:
        start = parse_datetime(row["start_at"])
        end = parse_datetime(row["end_at"])
    except (ValueError, OverflowError) as exc:
        raise EventOSError("invalid_time", f"{where} 的起訖時間須為有效的 ISO 8601 日期與時間。") from exc
    if end <= start:
        raise EventOSError("invalid_interval", f"{where} 的結束時間必須晚於開始時間。")
    return Interval(start, end)


def merge_intervals(intervals: list[Interval]) -> tuple[Interval, ...]:
    merged: list[Interval] = []
    for interval in sorted(intervals, key=lambda item: item.start):
        if merged and interval.start <= merged[-1].end:
            previous = merged.pop()
            interval = Interval(previous.start, max(previous.end, interval.end))
        merged.append(interval)
    return tuple(merged)


def load_roster(files: dict[str, bytes]) -> Roster:
    missing = [filename for filename in FIELDS if filename not in files]
    if missing:
        raise EventOSError("missing_files", f"缺少檔案：{', '.join(missing)}")

    staff: dict[str, frozenset[str]] = {}
    for where, row in rows("staff.csv", files["staff.csv"]):
        staff_id = read_id(row["staff_id"], "staff_id", where)
        if staff_id in staff:
            raise EventOSError("duplicate_id", f"{where} 重複定義人員 {staff_id}。")
        staff[staff_id] = frozenset(skill.strip().casefold() for skill in row["skills"].split("|") if skill.strip())
    if not staff:
        raise EventOSError("empty_staff", "staff.csv 至少需有一位工作人員。")

    availability: dict[str, list[Interval]] = {staff_id: [] for staff_id in staff}
    for where, row in rows("availability.csv", files["availability.csv"]):
        staff_id = read_id(row["staff_id"], "staff_id", where)
        if staff_id not in staff:
            raise EventOSError("unknown_staff", f"{where} 的人員 {staff_id} 不在 staff.csv。")
        availability[staff_id].append(read_interval(row, where))

    positions: dict[str, Position] = {}
    for where, row in rows("positions.csv", files["positions.csv"]):
        position_id = read_id(row["position_id"], "position_id", where)
        if position_id in positions:
            raise EventOSError("duplicate_id", f"{where} 重複定義崗位 {position_id}。")
        try:
            if not re.fullmatch(r"[0-9]+", row["required_count"]):
                raise ValueError("Invalid integer spelling")
            count = int(row["required_count"])
        except ValueError as exc:
            raise EventOSError("invalid_count", f"{where} 的 required_count 必須是正整數。") from exc
        if count < 1:
            raise EventOSError("invalid_count", f"{where} 的 required_count 必須是正整數。")
        positions[position_id] = Position(read_interval(row, where), row["required_skill"].casefold(), count)
    if not positions:
        raise EventOSError("empty_positions", "positions.csv 至少需有一個崗位。")

    assignments: set[Assignment] = set()
    for where, row in rows("assignments.csv", files["assignments.csv"]):
        assignment = Assignment(read_id(row["position_id"], "position_id", where),
                                read_id(row["staff_id"], "staff_id", where))
        if assignment.position_id not in positions:
            raise EventOSError("unknown_position", f"{where} 的崗位 {assignment.position_id} 不在 positions.csv。")
        if assignment.staff_id not in staff:
            raise EventOSError("unknown_staff", f"{where} 的人員 {assignment.staff_id} 不在 staff.csv。")
        if assignment in assignments:
            raise EventOSError("duplicate_assignment", f"{where} 重複指派 {assignment.staff_id} 至 {assignment.position_id}。")
        assignments.add(assignment)

    return Roster(staff, {key: merge_intervals(value) for key, value in availability.items()},
                  positions, tuple(sorted(assignments)))


def load_directory(directory: Path) -> Roster:
    files = {}
    for filename in FIELDS:
        try:
            with (directory / filename).open("rb") as stream:
                files[filename] = stream.read(MAX_CSV_BYTES + 1)
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise EventOSError("unreadable_file", f"無法讀取 {filename}，請檢查目錄及檔案權限。") from exc
    return load_roster(files)
