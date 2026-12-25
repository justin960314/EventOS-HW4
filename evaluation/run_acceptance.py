"""Run the final acceptance cases and save expected and observed values."""

import argparse
import json
import os
import platform
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter

from streamlit.testing.v1 import AppTest

from eventos.__main__ import DEMO_DIRECTORY
from eventos.agent import Agent
from eventos.dashboard import dashboard_data
from eventos.llm import OllamaRouter
from eventos.roster import Assignment, EventOSError, Interval, load_directory, load_roster, parse_datetime
from eventos.state import Confirmation, RosterStore
from eventos.tools import inspect_roster

APP = Path(__file__).resolve().parents[1] / "src/app.py"


def run_cases(path, router):
    records = []

    def record(case, requirement, scenario, expected, actual):
        records.append({"id": case, "requirement": requirement, "input": scenario,
                        "expected": expected, "actual": actual, "pass": expected == actual})

    def click(app, label):
        next(button for button in app.button if button.label == label).click().run()
        if app.exception:
            raise RuntimeError(str(app.exception))

    def route(result):
        return next((item["mode"] for item in result["trace"] if "mode" in item), None)

    demo = load_directory(DEMO_DIRECTORY)
    store = RosterStore(path, demo)
    app = AppTest.from_file(APP, default_timeout=200).run()
    if app.exception:
        raise RuntimeError(str(app.exception))
    metrics = {item.label: item.value for item in app.metric}
    record("F01", "FR-01 / FR-08", "讀取網頁示範資料並渲染 v0 看板",
           {"工作人員": "12", "崗位": "15", "已滿足的最低人力": "16 / 16", "缺員人次": "0", "時段列": 15},
           {**{key: metrics[key] for key in ("工作人員", "崗位", "已滿足的最低人力", "缺員人次")},
            "時段列": len(app.dataframe[-1].value)})

    def with_assignments(removed=(), added=()):
        return replace(demo, assignments=tuple(item for item in demo.assignments if item not in removed) + added)

    def dashboard_position(roster, position_id):
        rows, _ = dashboard_data(roster)
        return next(row for row in rows if row["崗位"] == position_id)

    partial = with_assignments(removed=(Assignment("P13", "S08"),))
    row = dashboard_position(partial, "P13")
    record("F02", "FR-02 / FR-08", "P13 需求 2 人，移除 S08 指派", [1, 2, 1, "缺員"],
           [row["有效人數"], row["需求"], row["缺員"], row["狀態"]])

    overstaffed = with_assignments(added=(Assignment("P12", "S07"),))
    overlapping = with_assignments(added=(Assignment("P06", "S04"), Assignment("P05", "S04")))
    conflicts = [item["position_ids"] for item in inspect_roster(overlapping)["hard_issues"]
                 if item["staff_id"] == "S04" and item["code"] == "time_conflict"]
    record("F03", "FR-02", "同時指派 S04 到 14:00–15:00 的 P05 與 P06", [["P05", "P06"]], conflicts)

    checks = inspect_roster(with_assignments(added=(Assignment("P01", "S01"), Assignment("P05", "S05"))))
    detected = sorted((issue["staff_id"], issue["code"]) for issue in checks["hard_issues"])
    record("F04", "FR-02 / FR-08", "S01 缺 P01 報到技能；S05 只能值勤到 14:30，P05 到 15:00",
           [("S01", "skill_mismatch"), ("S05", "unavailable")], detected)

    row = dashboard_position(overstaffed, "P12")
    record("F05", "FR-08", "新增合格 S07 到 P12，P12 多派 1 人", [2, 1, 0],
           [row["有效人數"], row["需求"], row["缺員"]])

    overnight = Interval(parse_datetime("2026-11-21T15:30Z"), parse_datetime("2026-11-21T16:30Z"))
    positions = {**demo.positions, "P05": replace(demo.positions["P05"], interval=overnight)}
    row = dashboard_position(replace(demo, positions=positions), "P05")
    record("F06", "FR-08", "P05 上傳 UTC 時間，換算後跨午夜",
           ["2026-11-21 23:30:00+08:00", "2026-11-22 00:30:00+08:00", 3600000],
           [row["開始"], row["結束"], int(row["end_ms"] - row["start_ms"])])

    csvs = {file.name: file.read_bytes() for file in DEMO_DIRECTORY.glob("*.csv")}
    csvs["staff.csv"] = b"staff_id\nS01\n"
    error_code = None
    try:
        load_roster(csvs)
    except EventOSError as error:
        error_code = error.code
    record("F07", "FR-01", "staff.csv 缺少 skills 欄", "missing_columns", error_code)

    click(app, "臨時缺席")
    started = perf_counter()
    click(app, "執行調度")
    first_web_ms = round((perf_counter() - started) * 1000, 2)
    result = app.session_state["review"]["result"]
    candidates = [item["replacement_id"] for item in result.get("proposals", [])]
    record("F08", "FR-03 / FR-04", "S03 下午兩點報到工作缺席，網頁執行調度",
           ["llm", "proposed", ["S04"]], [route(result), result["status"], candidates])
    tools = [item["tool"] for item in result["trace"] if item["stage"] == "Observation"]
    record("F09", "FR-05 / FR-06", "同一調度的執行追蹤與方案驗證",
           [["inspect_roster", "find_replacements", "validate_plan"], [True], True],
           [tools, [item["valid"] for item in result.get("proposals", [])],
            len(app.get("download_button")) == 1])
    record("F10", "FR-07", "顯示替補建議後尚未確認", [0, "S03"],
           [store.snapshot().version, app.dataframe[-1].value.set_index("崗位").loc["P05", "指派"]])
    click(app, "取消方案")
    record("F11", "FR-07", "取消替補方案", [0, 0],
           [store.snapshot().version, len(store.snapshot().changes)])
    click(app, "執行調度")
    click(app, "確認並更新排班")
    saved = store.snapshot()
    record("F12", "FR-07 / FR-08", "確認 S04 接替並檢查同頁看板", [1, "S04", 1, True],
           [saved.version, app.dataframe[-1].value.set_index("崗位").loc["P05", "指派"],
            len(saved.changes), any(item.value == "人力看板 · v1" for item in app.subheader)])

    change = saved.changes[0]
    selection = Confirmation(store.dataset_id, 0, change.operation_id, "P05", "S03", "S04")
    replayed = store.confirm(selection)
    record("F13", "FR-07", "重送相同 operation_id", [1, 1], [replayed.version, len(store.snapshot().changes)])
    code = None
    try:
        store.confirm(replace(selection, operation_id="another-operation"))
    except EventOSError as error:
        code = error.code
    record("F14", "FR-07", "舊版 v0 換新 operation_id 再送出", ["stale_version", 1],
           [code, store.snapshot().version])

    reopened = RosterStore(path, demo)
    agent = Agent(router)
    timings = []

    def run(request):
        started = perf_counter()
        result = agent.run(request, reopened.snapshot().roster)
        timings.append(round((perf_counter() - started) * 1000, 2))
        return result

    next_result = run("S04 P05 缺席，請找替補")
    record("F15", "FR-03 / FR-07", "重開 SQLite 後調度 P05 新指派人員 S04",
           [1, "llm", "proposed", ["S03"]],
           [reopened.snapshot().version, route(next_result), next_result["status"],
            [item["replacement_id"] for item in next_result.get("proposals", [])]])
    no_replacement = run("S06 P09 缺席，請找替補")
    record("F16", "FR-04", "P09 導播 S06 缺席，其他人均無導播技能", ["llm", "no_replacement", []],
           [route(no_replacement), no_replacement["status"], no_replacement.get("proposals", [])])
    ambiguous = run("S03 缺席，請找人代班")
    record("F17", "FR-03", "S03 有兩班，需求未給時段或崗位", ["clarification", []],
           [ambiguous["status"], ambiguous.get("proposals", [])])
    unavailable = Agent(OllamaRouter("http://127.0.0.1:1", timeout=2)).run("檢查目前排班", demo)
    record("F18", "FR-07 / 錯誤處理", "以未開啟的本機連接埠模擬 Ollama 離線",
           ["model_error", 1], [unavailable["status"], reopened.snapshot().version])

    scan_times = []
    for _ in range(100):
        started = perf_counter()
        inspect_roster(demo)
        scan_times.append((perf_counter() - started) * 1000)
    return records, {"first_web_ms": first_web_ms, "followup_agent_ms": timings,
                     "rule_demo_100_median_ms": round(median(scan_times), 3), "model_web_trace": result["trace"]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    router = OllamaRouter.from_environment()
    model = router.model_info()
    with TemporaryDirectory() as temporary:
        path = Path(temporary) / "state.sqlite3"
        os.environ["EVENTOS_STATE_DB"] = str(path)
        records, figures = run_cases(path, router)
    passed = sum(case["pass"] for case in records)
    report = {"runtime": {"system": platform.system(), "python": platform.python_version(), "model": model,
                          "recorded_at": datetime.now(timezone.utc).isoformat()},
              "summary": {"passed": passed, "total": len(records)}, "measurements": figures, "cases": records}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report["summary"]))
    return 0 if passed == len(records) else 1


if __name__ == "__main__":
    raise SystemExit(main())
