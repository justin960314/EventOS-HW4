"""Deterministic roster tools. All proposals operate on a temporary copy."""

from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, replace
from itertools import combinations

from .roster import Assignment, EventOSError, Interval, Roster


@dataclass(frozen=True, order=True)
class Issue:
    code: str
    staff_id: str
    positions: tuple[str, ...]

    def record(self) -> dict:
        return {
            "code": self.code,
            "staff_id": self.staff_id,
            "position_ids": list(self.positions),
            "message": ISSUE_MESSAGES[self.code],
        }


ISSUE_MESSAGES = {
    "time_conflict": "同一人有重疊排班。",
    "unavailable": "可出席時段未涵蓋整個崗位。",
    "skill_mismatch": "人員缺少崗位要求的技能。",
}
REJECTION_MESSAGES = {
    **ISSUE_MESSAGES,
    "absent_person": "此人為本次缺席人員。",
    "already_assigned": "此人已在同一崗位。",
    "position_understaffed": "單人替補後，崗位仍未達最低人數。",
}


def qualification(roster: Roster, staff_id: str, position_id: str) -> list[str]:
    position = roster.positions[position_id]
    reasons = []
    if position.required_skill and position.required_skill not in roster.staff[staff_id]:
        reasons.append("skill_mismatch")
    if not any(slot.contains(position.interval) for slot in roster.availability[staff_id]):
        reasons.append("unavailable")
    return reasons


def inspect_roster(roster: Roster) -> dict:
    """Report hard violations and gaps in valid staffing."""
    issues = []
    staff_positions = defaultdict(list)
    for assignment in roster.assignments:
        staff_id, position_id = assignment.staff_id, assignment.position_id
        staff_positions[staff_id].append(position_id)
        issues.extend(Issue(code, staff_id, (position_id,)) for code in qualification(roster, staff_id, position_id))

    for staff_id, position_ids in staff_positions.items():
        for first, second in combinations(sorted(position_ids), 2):
            if roster.positions[first].interval.overlaps(roster.positions[second].interval):
                issues.append(Issue("time_conflict", staff_id, (first, second)))

    invalid = {Assignment(position_id, issue.staff_id) for issue in issues for position_id in issue.positions}
    valid_counts = Counter(item.position_id for item in roster.assignments if item not in invalid)
    gaps = []
    for position_id, position in sorted(roster.positions.items()):
        valid_count = valid_counts[position_id]
        if valid_count < position.required_count:
            gaps.append({
                "position_id": position_id,
                "required_count": position.required_count,
                "valid_count": valid_count,
                "missing_count": position.required_count - valid_count,
            })
    return {
        "staff_count": len(roster.staff),
        "position_count": len(roster.positions),
        "assignment_count": len(roster.assignments),
        "hard_issues": [issue.record() for issue in sorted(issues)],
        "shortages": gaps,
    }


def check_target(roster: Roster, absent_id: str, position_id: str) -> None:
    if absent_id not in roster.staff:
        raise EventOSError("unknown_staff", f"名冊中找不到 {absent_id}。請核對人員代號。")
    if position_id not in roster.positions:
        raise EventOSError("unknown_position", f"找不到崗位 {position_id}。請核對崗位代號。")
    if Assignment(position_id, absent_id) not in roster.assignments:
        raise EventOSError("assignment_not_found", f"{absent_id} 沒有被指派到 {position_id}。")


def find_replacements(roster: Roster, absent_id: str, position_id: str, affected: Interval) -> dict:
    """List people eligible to cover the entire target position."""
    check_target(roster, absent_id, position_id)
    position = roster.positions[position_id]
    if not position.interval.overlaps(affected):
        raise EventOSError("time_mismatch", "提供的缺席時段和原崗位沒有重疊。")

    assignments = defaultdict(list)
    for assignment in roster.assignments:
        assignments[assignment.staff_id].append(assignment.position_id)

    candidates = []
    excluded = []
    for staff_id in sorted(roster.staff):
        if staff_id == absent_id:
            reasons = ["absent_person"]
        elif position_id in assignments[staff_id]:
            reasons = ["already_assigned"]
        else:
            reasons = qualification(roster, staff_id, position_id)
            if any(position.interval.overlaps(roster.positions[other].interval) for other in assignments[staff_id]):
                reasons.append("time_conflict")
        if reasons:
            excluded.append({"staff_id": staff_id, "codes": reasons,
                             "reasons": [REJECTION_MESSAGES[code] for code in reasons]})
        else:
            candidates.append(staff_id)
    return {
        "position_id": position_id,
        "start_at": position.interval.start.isoformat(),
        "end_at": position.interval.end.isoformat(),
        "required_skill": position.required_skill,
        "candidates": candidates,
        "excluded": excluded,
        "message": "已找到初步候選人。" if candidates else "沒有可完整代班的人員，請查看排除原因。",
    }


def validate_plan(roster: Roster, absent_id: str, position_id: str, replacement_id: str) -> dict:
    """Verify a one-person substitution against the complete original roster."""
    check_target(roster, absent_id, position_id)
    if replacement_id not in roster.staff:
        raise EventOSError("unknown_staff", f"候選人 {replacement_id} 不在名冊。")
    old = Assignment(position_id, absent_id)
    new = Assignment(position_id, replacement_id)
    if old == new or new in roster.assignments:
        code = "absent_person" if old == new else "already_assigned"
        return {"replacement_id": replacement_id, "valid": False, "codes": [code],
                "message": REJECTION_MESSAGES[code]}

    proposed = replace(roster, assignments=tuple(sorted(new if item == old else item for item in roster.assignments)))
    before = inspect_roster(roster)
    after = inspect_roster(proposed)
    introduced = [issue for issue in after["hard_issues"] if issue not in before["hard_issues"]]
    target_gap = next((gap for gap in after["shortages"] if gap["position_id"] == position_id), None)
    codes = list(dict.fromkeys(issue["code"] for issue in introduced))
    if target_gap:
        codes.append("position_understaffed")
    return {
        "replacement_id": replacement_id,
        "valid": not codes,
        "codes": codes,
        "new_hard_issues": introduced,
        "target_shortage": target_gap,
        "remaining_hard_issue_count": len(after["hard_issues"]),
        "remaining_shortage_count": len(after["shortages"]),
        "remove": asdict(old),
        "add": asdict(new),
        "message": "通過方案驗證。" if not codes else " ".join(REJECTION_MESSAGES[code] for code in codes),
    }
