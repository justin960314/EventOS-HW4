from dataclasses import replace

import pytest

from eventos.__main__ import DEMO_DIRECTORY
from eventos.agent import Agent
from eventos.roster import Assignment, EventOSError, FIELDS, load_directory, load_roster
from eventos.tools import find_replacements, inspect_roster, validate_plan


@pytest.fixture
def roster():
    return load_directory(DEMO_DIRECTORY)


@pytest.fixture
def files():
    return {name: (DEMO_DIRECTORY / name).read_bytes() for name in FIELDS}


@pytest.mark.parametrize(("request_text", "position", "candidates"), [
    ("S03 下午兩點的報到工作無法出席，請幫我找人代班。", "P05", ["S04"]),
    ("S03 在 P05 缺席，請找替補", "P05", ["S04"]),
    ("s03 2026-11-20 16:00 缺席，請代班", "P14", ["S02", "S04"]),
    ("S10 在 P10 無法到場，請代班", "P10", ["S11"]),
])
def test_successful_substitution(roster, request_text, position, candidates):
    original = roster.assignments
    result = Agent().run(request_text, roster)
    assert result["status"] == "proposed"
    assert result["target"]["position_id"] == position
    assert [item["replacement_id"] for item in result["proposals"]] == candidates
    assert all(item["valid"] and not item["new_hard_issues"] for item in result["proposals"])
    tools = [entry["tool"] for entry in result["trace"] if entry["stage"] == "Tool Call"]
    assert tools == ["inspect_roster", "find_replacements"] + ["validate_plan"] * len(candidates)
    assert roster.assignments == original


@pytest.mark.parametrize(("request_text", "code"), [
    ("S03 缺席，請代班", "missing_time"),
    ("P05 缺席，請代班", "missing_staff"),
    ("S99 在 P05 缺席，請代班", "unknown_staff"),
    ("S03 在 P99 缺席，請代班", "unknown_position"),
    ("S03 在 P10 缺席，請代班", "assignment_not_found"),
    ("S03 2026-11-21 14:00 缺席，請代班", "assignment_not_found"),
    ("S03 11/21 14:00 缺席，請代班", "invalid_request_time"),
    ("S03 在 P05 24:00–15:00 缺席，請代班", "invalid_request_time"),
    ("S03 在 P05 14:00–14:00 缺席，請代班", "invalid_request_time"),
    ("S03 和 S06 缺席，請代班", "ambiguous_request"),
    ("S03 14:00–17:00 缺席，請代班", "ambiguous_position"),
    ("S03 在 P05 14:00–17:00 缺席，請代班", "multiple_positions"),
    ("", "invalid_request"),
])
def test_clarification_does_not_run_tools(roster, request_text, code):
    result = Agent().run(request_text, roster)
    assert result["status"] == "clarification"
    assert result["error_code"] == code
    assert all(step["stage"] != "Tool Call" for step in result["trace"])


@pytest.mark.parametrize(("request_text", "position"), [
    ("S06 在 P09 缺席，請找替補", "P09"),
    ("S07 在 P15 缺席，請找替補", "P15"),
])
def test_no_candidates(roster, request_text, position):
    result = Agent().run(request_text, roster)
    assert result["status"] == "no_replacement"
    assert result["search"]["position_id"] == position
    assert result["proposals"] == []
    assert any("skill_mismatch" in item["codes"] for item in result["search"]["excluded"])


def test_candidate_may_be_qualified_but_proposal_remains_understaffed(roster):
    original = roster.positions["P05"]
    roster = replace(roster, positions={**roster.positions, "P05": replace(original, required_count=2)})
    result = Agent().run("S03 在 P05 缺席，請代班", roster)
    assert result["status"] == "no_replacement"
    assert result["search"]["candidates"] == ["S04"]
    assert result["proposals"] == []
    assert result["rejected"][0]["codes"] == ["position_understaffed"]


def test_clean_schedule_and_touching_shifts(roster):
    result = Agent().run("檢查目前排班", roster)
    assert result["status"] == "inspected"
    assert result["inspection"] == {
        "staff_count": 12, "position_count": 15, "assignment_count": 16,
        "hard_issues": [], "shortages": [],
    }


@pytest.mark.parametrize(("added", "removed", "expected_codes", "expected_gaps"), [
    (Assignment("P05", "S02"), Assignment("P05", "S03"), {"time_conflict"}, {"P05", "P06"}),
    (Assignment("P05", "S05"), Assignment("P05", "S03"), {"unavailable"}, {"P05"}),
    (Assignment("P05", "S01"), Assignment("P05", "S03"), {"skill_mismatch"}, {"P05"}),
    (None, Assignment("P05", "S03"), set(), {"P05"}),
])
def test_roster_inspection_identifies_invalid_and_missing_assignments(roster, added, removed, expected_codes, expected_gaps):
    assignments = tuple(item for item in roster.assignments if item != removed)
    if added:
        assignments += (added,)
    report = inspect_roster(replace(roster, assignments=assignments))
    assert {item["code"] for item in report["hard_issues"]} == expected_codes
    assert {item["position_id"] for item in report["shortages"]} == expected_gaps
    if expected_codes:
        assert all(item["staff_id"] == added.staff_id and "P05" in item["position_ids"]
                   for item in report["hard_issues"])


def test_partial_absence_requires_full_shift_and_validation_is_independent(roster):
    target = roster.positions["P05"].interval
    result = find_replacements(roster, "S03", "P05", target)
    exclusions = {item["staff_id"]: item["codes"] for item in result["excluded"]}
    assert result["candidates"] == ["S04"]
    assert "time_conflict" in exclusions["S02"]
    assert "unavailable" in exclusions["S05"]
    assert validate_plan(roster, "S03", "P05", "S02")["valid"] is False
    assert validate_plan(roster, "S03", "P05", "S05")["valid"] is False


def test_prior_unrelated_violation_does_not_prevent_safe_replacement(roster):
    roster = replace(roster, assignments=roster.assignments + (Assignment("P15", "S10"),))
    result = validate_plan(roster, "S03", "P05", "S04")
    assert result["valid"] is True
    assert result["remaining_hard_issue_count"] == 1
    assert result["remaining_shortage_count"] == 0


@pytest.mark.parametrize(("filename", "payload", "code"), [
    ("staff.csv", None, "missing_files"),
    ("staff.csv", b"staff_id\nS01\n", "missing_columns"),
    ("staff.csv", b"staff_id,skills\nS01,\xff\n", "invalid_encoding"),
    ("staff.csv", b"staff_id,skills\nS01,a\nS01,b\n", "duplicate_id"),
    ("assignments.csv", b"position_id,staff_id\nP05,S99\n", "unknown_staff"),
    ("assignments.csv", b"position_id,staff_id\nP99,S03\n", "unknown_position"),
    ("assignments.csv", b"position_id,staff_id\nP05,S03\nP05,S03\n", "duplicate_assignment"),
    ("availability.csv", b"staff_id,start_at,end_at\nS01,14:00,15:00\n", "invalid_time"),
    ("availability.csv", b"staff_id,start_at,end_at\nS01,2026-11-20T15:00,2026-11-20T14:00\n", "invalid_interval"),
    ("positions.csv", b"position_id,start_at,end_at,required_skill,required_count\nP05,2026-11-20T14:00,2026-11-20T15:00,,0\n", "invalid_count"),
])
def test_invalid_csv_is_rejected(files, filename, payload, code):
    if payload is None:
        del files[filename]
    else:
        files[filename] = payload
    with pytest.raises(EventOSError) as exc:
        load_roster(files)
    assert exc.value.code == code


def test_utf8_bom_and_adjacent_availability(files):
    files["staff.csv"] = b"\xef\xbb\xbf" + files["staff.csv"]
    old = b"S04,2026-11-20T13:00+08:00,2026-11-20T17:00+08:00"
    new = b"S04,2026-11-20T05:00Z,2026-11-20T06:30Z\nS04,2026-11-20T14:30,2026-11-20T17:00"
    files["availability.csv"] = files["availability.csv"].replace(old, new)
    result = Agent().run("S03 在 P05 缺席，請代班", load_roster(files))
    assert [item["replacement_id"] for item in result["proposals"]] == ["S04"]
