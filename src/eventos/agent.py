"""Route a request, run the necessary tools, and return an auditable decision."""

import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from time import perf_counter
from typing import Protocol

from .roster import ID_PATTERN, TAIPEI, EventOSError, Interval, Roster
from .tools import find_replacements, inspect_roster, validate_plan

CLOCK = r"(?<![\d:])([0-9]{1,2}):([0-9]{2})(?![\d:])"
CHINESE_CLOCK = r"(上午|早上|中午|下午|晚上)?\s*([零一二兩三四五六七八九十]{1,3}|\d{1,3})\s*[點時](半|[零一二兩三四五六七八九十\d]{1,3}分)?"
DIGITS = {"零": 0, "一": 1, "二": 2, "兩": 2, "三": 3, "四": 4, "五": 5,
          "六": 6, "七": 7, "八": 8, "九": 9}


@dataclass(frozen=True)
class Intent:
    action: str
    staff_id: str | None = None
    position_id: str | None = None


class IntentRouter(Protocol):
    def __call__(self, request: str, roster: Roster) -> Intent: ...


def mentioned_ids(request: str, known: dict) -> list[str]:
    tokens = re.findall(rf"(?<![A-Za-z0-9_-]){ID_PATTERN}(?![A-Za-z0-9_-])", request)
    return list(dict.fromkeys(token.upper() for token in tokens if token.upper() in known))


def select_intent(request: str, roster: Roster) -> Intent:
    staff_ids = mentioned_ids(request, roster.staff)
    position_ids = mentioned_ids(request, roster.positions)
    if any(word in request for word in ("缺席", "代班", "替補", "無法出席", "無法到場", "不能到", "不能來", "請假", "不克", "不在場")):
        if len(staff_ids) > 1 or len(position_ids) > 1:
            raise EventOSError("ambiguous_request", "一次請提供一位缺席人員與一個崗位或時段。")
        unknown = re.search(r"(?<![A-Za-z0-9_-])S\d+(?![A-Za-z0-9_-])", request, re.IGNORECASE)
        position = re.search(r"(?<![A-Za-z0-9_-])P\d+(?![A-Za-z0-9_-])", request, re.IGNORECASE)
        return Intent("replace", next(iter(staff_ids), unknown.group().upper() if unknown else None),
                      next(iter(position_ids), position.group().upper() if position else None))
    if any(word in request for word in ("檢查", "檢視", "缺員", "衝突", "查班")):
        return Intent("inspect")
    return Intent("clarify")


def target_ids(request: str, roster: Roster) -> tuple[list[str], list[str]]:
    """Include unknown conventional IDs so mixed valid/invalid requests stay ambiguous."""
    def ids(known, prefix):
        conventional = re.findall(rf"(?<![A-Za-z0-9_-]){prefix}\d+(?![A-Za-z0-9_-])", request, re.IGNORECASE)
        return list(dict.fromkeys([*mentioned_ids(request, known), *(value.upper() for value in conventional)]))
    return ids(roster.staff, "S"), ids(roster.positions, "P")


def parse_chinese_clock(match: re.Match) -> time:
    period, number, minute = match.groups()
    def numeric(value):
        if value.isdecimal():
            return int(value)
        if not re.fullmatch(r"[零一二兩三四五六七八九]|[一二三四五]?十[一二三四五六七八九]?", value):
            raise ValueError("Invalid Chinese numeral")
        if "十" in value:
            tens, ones = value.split("十")
            return 10 * DIGITS.get(tens, 1) + DIGITS.get(ones, 0)
        return DIGITS[value]
    hour = numeric(number)
    if period and not 1 <= hour <= 12:
        raise ValueError("Invalid 12-hour clock")
    if period in ("中午", "下午", "晚上") and 1 <= hour < 12:
        hour += 12
    if period in ("上午", "早上") and hour == 12:
        hour = 0
    return time(hour, 30 if minute == "半" else numeric(minute[:-1]) if minute else 0)


def requested_time(request: str) -> tuple[list[date], list[time]]:
    dates = re.findall(r"(?<!\d)\d{4}-\d{2}-\d{2}(?!\d)", request)
    if re.search(r"(?<!\d)\d{1,4}/\d{1,2}(?:/\d{1,2})?(?!\d)|\d{1,2}月\d{1,2}[日號]", request):
        raise EventOSError("invalid_request_time", "請將日期寫成 YYYY-MM-DD，例如 2026-11-20。")
    if re.search(r"\d{2}:\d{2}:\d{2}|[T ]\d{2}:\d{2}(?:Z|[+-]\d{2}:\d{2})", request):
        raise EventOSError("invalid_request_time", "缺席時間請填活動當地時間，例如 2026-11-20 14:00。")
    if any(term in request for term in ("明天", "今天", "後天", "下週", "明早")):
        raise EventOSError("invalid_request_time", "請以 YYYY-MM-DD 指定日期，或只提供崗位代號。")
    try:
        days = [datetime.strptime(day, "%Y-%m-%d").date() for day in dates]
        clocks = [(match.start(), time(int(match[1]), int(match[2]))) for match in re.finditer(CLOCK, request)]
        clocks.extend((match.start(), parse_chinese_clock(match)) for match in re.finditer(CHINESE_CLOCK, request))
        ordered = [clock for _, clock in sorted(clocks)]
        valid_spans = [match.span() for match in re.finditer(CLOCK, request)]
        for token in re.finditer(r"\d+:\d+", request):
            if token.span() not in valid_spans:
                raise ValueError("Incomplete clock")
    except (ValueError, OverflowError) as exc:
        raise EventOSError("invalid_request_time", "缺席時間有誤。請用 24 小時格式，例如 14:00。") from exc

    if len(ordered) > 2 or len(days) > max(1, len(ordered)):
        raise EventOSError("ambiguous_request", "請提供一個缺席時間或一段起訖時間。")
    if not ordered and (re.search(r"\d{1,2}:\d{1,2}|\d{1,2}\s*[點時]", request)
                        or any(term in request for term in ("上午", "下午", "晚上"))):
        raise EventOSError("invalid_request_time", "請補上明確日期與時間（例如 2026-11-20 14:00），或提供崗位代號。")
    return days, ordered


def resolve_target(roster: Roster, request: str, intent: Intent) -> tuple[str, str, Interval]:
    staff_id, position_id = intent.staff_id, intent.position_id
    staff_ids, position_ids = target_ids(request, roster)
    if len(staff_ids) > 1 or len(position_ids) > 1:
        raise EventOSError("ambiguous_request", "一次請提供一位缺席人員與一個崗位或時段。")
    if ((staff_ids and staff_id != staff_ids[0]) or (position_ids and position_id != position_ids[0])
            or (staff_id and staff_id not in staff_ids) or (position_id and position_id not in position_ids)):
        raise EventOSError("ungrounded_target", "請求中的代號與解析結果不一致，請重新輸入人員與崗位。")
    if staff_id is None:
        raise EventOSError("missing_staff", "請補上缺席人員代號，例如 S03。")
    if staff_id not in roster.staff:
        raise EventOSError("unknown_staff", f"名冊中找不到 {staff_id}。請核對人員代號。")
    if position_id is not None and position_id not in roster.positions:
        raise EventOSError("unknown_position", f"找不到崗位 {position_id}。請核對崗位代號。")

    assigned = [item.position_id for item in roster.assignments if item.staff_id == staff_id]
    if position_id and position_id not in assigned:
        raise EventOSError("assignment_not_found", f"{staff_id} 沒有被指派到 {position_id}。")

    days, clocks = requested_time(request)
    if not position_id and not clocks:
        raise EventOSError("missing_time", "請補上缺席時段（例如 14:00–15:00）或崗位代號。")

    matches = []
    for assigned_id in assigned:
        slot = roster.positions[assigned_id].interval
        if not clocks:
            if not days or slot.start.date() <= days[0] <= slot.end.date():
                matches.append((assigned_id, slot))
            continue
        # Include the end date of an overnight shift when matching a time without a date.
        start_days = set(days[:1]) or {slot.start.date(), slot.end.date()}
        for day in sorted(start_days):
            start = datetime.combine(day, clocks[0], TAIPEI)
            end = min(start + timedelta(seconds=1), slot.end) if start < slot.end else start
            if len(clocks) == 2:
                end = datetime.combine(days[-1] if len(days) == 2 else day, clocks[1], TAIPEI)
                if end < start and len(days) < 2 and slot.end.date() > slot.start.date():
                    end += timedelta(days=1)
                if end <= start:
                    raise EventOSError("invalid_request_time", "缺席結束時間必須晚於開始時間。")
            absence = Interval(start, end)
            matches_slot = slot.start <= start < slot.end if len(clocks) == 1 else slot.overlaps(absence)
            if matches_slot:
                matches.append((assigned_id, absence))
                break
    if position_id:
        matches = [match for match in matches if match[0] == position_id]
    if not matches:
        raise EventOSError("assignment_not_found", f"找不到 {staff_id} 在指定時間的排班。請核對日期、時段或崗位。")
    if len(matches) > 1:
        options = "、".join(assigned_id for assigned_id, _ in matches)
        raise EventOSError("ambiguous_position", f"時段對應多個崗位（{options}）。請指定本次要處理的崗位。")
    target, absence = matches[0]
    overlapping = [assigned_id for assigned_id in assigned if assigned_id != target
                   and roster.positions[assigned_id].interval.overlaps(absence)]
    if clocks and len(clocks) == 2 and overlapping:
        raise EventOSError("multiple_positions", f"這段缺席也影響 {'、'.join(overlapping)}。請改用單一崗位代號，逐一處理。")
    return staff_id, target, absence


class Agent:
    def __init__(self, router: IntentRouter | None = None):
        self.router = router

    def run(self, request: str, roster: Roster) -> dict:
        if not isinstance(request, str):
            request = ""
        trace = [{"stage": "User Input", "request": request.strip()}]
        started = perf_counter()
        result = self.execute(request.strip(), roster, trace)
        trace.append({"stage": "Final", "status": result["status"], "message": result["message"]})
        return {**result, "trace": trace, "elapsed_ms": round((perf_counter() - started) * 1000, 2)}

    def execute(self, request: str, roster: Roster, trace: list) -> dict:
        def decide(message: str, **details):
            trace.append({"stage": "Decision", "message": message, **details})

        def call(tool, args: dict, **parameters):
            trace.append({"stage": "Tool Call", "tool": tool.__name__, "input": args})
            started = perf_counter()
            try:
                result = tool(roster, **parameters)
            except EventOSError as error:
                trace.append({"stage": "Observation", "tool": tool.__name__,
                              "error": {"code": error.code, "message": str(error)},
                              "elapsed_ms": round((perf_counter() - started) * 1000, 2)})
                raise
            trace.append({"stage": "Observation", "tool": tool.__name__, "result": result,
                          "elapsed_ms": round((perf_counter() - started) * 1000, 2)})
            return result

        try:
            if not request or len(request) > 1000:
                raise EventOSError("invalid_request", "請輸入 1 至 1000 字的排班需求。")

            if re.search(r"沒有缺席|未缺席|不需要.*(?:替補|代班)|取消.*(?:調度|代班|替補)", request):
                raise EventOSError("negated_request", "請提供一個確定要處理的缺席事件。")
            if self.router is None:
                intent = select_intent(request, roster)
                decide("依請求選擇排班檢查或替補流程。", mode="rules", action=intent.action)
            else:
                try:
                    intent = self.router(request, roster)
                    decide("收到模型的工具選擇，交由本機流程檢核。", mode="llm", action=intent.action)
                except EventOSError as error:
                    decide(str(error), mode="model_error", error_code=error.code)
                    return {"status": "model_error", "error_code": error.code, "message": str(error)}

            if intent.action == "clarify":
                raise EventOSError("unsupported_request", "請輸入「檢查目前排班」，或提供缺席人員與崗位／時段。")
            if intent.action == "inspect":
                report = call(inspect_roster, {"dataset": "本次載入的四份 CSV"})
                decide("依檢查結果彙整違規與缺員。")
                return {"status": "inspected",
                        "message": f"排班檢查完成，發現 {len(report['hard_issues'])} 項硬性違規及 {len(report['shortages'])} 個缺員崗位。",
                        "inspection": report}

            absent, position, absence = resolve_target(roster, request, intent)
            decide("已定位既有指派，先檢查排班，再依崗位完整時段篩選替補。",
                   staff_id=absent, position_id=position)
            report = call(inspect_roster, {"dataset": "本次載入的四份 CSV"})
            args = {"absent_id": absent, "position_id": position}
            search = call(find_replacements, {**args, "affected_at": [absence.start.isoformat(), absence.end.isoformat()]},
                          **args, affected=absence)
            candidates = search["candidates"]
            decide("逐一驗證候選方案。" if candidates else "篩選後無人符合條件，回報排除原因。",
                   candidate_count=len(candidates))
            checks = [call(validate_plan, {**args, "replacement_id": person}, **args, replacement_id=person)
                      for person in candidates]
            proposals = [check for check in checks if check["valid"]]
            rejected = [check for check in checks if not check["valid"]]
            decide("依驗證結果產生調度建議。", valid_count=len(proposals), rejected_count=len(rejected))
            if proposals:
                status = "proposed"
                message = f"{position} 有 {len(proposals)} 個通過驗證的替補方案，各方案擇一採用。"
            else:
                status = "no_replacement"
                message = f"{position} 無可行的單人替補方案，請查看篩選或驗證結果。"
            return {"status": status, "message": message, "target": {"staff_id": absent, "position_id": position},
                    "inspection": report, "search": search, "proposals": proposals, "rejected": rejected}
        except (OverflowError, ValueError) as error:
            if not isinstance(error, EventOSError):
                error = EventOSError("invalid_request_time", "日期或時段超出可處理範圍，請核對輸入。")
            decide(str(error), error_code=error.code)
            return {"status": "clarification", "error_code": error.code, "message": str(error)}
