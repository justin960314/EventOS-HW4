"""Compare the original stateless Agent with the same Agent over persisted state."""

import argparse
import hashlib
import json
import platform
from collections import Counter
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory

from eventos.agent import Agent
from eventos.__main__ import DEMO_DIRECTORY
from eventos.llm import OllamaRouter
from eventos.roster import Assignment, EventOSError, load_directory
from eventos.state import Confirmation, RosterStore
from eventos.tools import inspect_roster
from hw2.agent import Agent as BaselineAgent
from hw2.roster import EventOSError as BaselineError, load_directory as load_baseline

ROOT = Path(__file__).resolve().parents[1]
DATASET = ROOT / "data" / "evaluation" / "sequences.json"
BASELINE_FILES = ("agent.py", "roster.py", "tools.py")


def observed(result: dict) -> dict:
    output = {"status": result["status"]}
    if result["status"] == "proposed":
        output["candidates"] = [item["replacement_id"] for item in result["proposals"]]
    if "error_code" in result:
        output["error_code"] = result["error_code"]
    if result["status"] == "inspected":
        for key in ("hard_issues", "shortages"):
            output[key] = result["inspection"][key]
    return output


def observed_route(result: dict) -> dict:
    entry = next((item for item in result["trace"] if "mode" in item), {"mode": "input_rejected"})
    return {name: entry[name] for name in ("mode", "action", "error_code") if name in entry}


def compare(database_dir: Path, scenarios: list[dict], agent: Agent) -> list[dict]:
    initial = load_directory(DEMO_DIRECTORY)
    original = load_baseline(DEMO_DIRECTORY)
    def baseline_router(request, roster):
        try:
            return agent.router(request, roster)
        except EventOSError as error:
            raise BaselineError(error.code, str(error)) from error
    baseline = BaselineAgent(baseline_router if agent.router else None)
    cases = []
    for case in scenarios:
        database = database_dir / f"{case['id']}.sqlite3"
        version = 0
        steps = []
        for number, step in enumerate(case["steps"], 1):
            request = step["request"]
            before = baseline.run(request, original)
            # Open the same file afresh before each request, as on an app restart.
            store = RosterStore(database, initial)
            snapshot = store.snapshot()
            assert snapshot.version == version
            after = agent.run(request, snapshot.roster)
            expected = {key: value for key, value in step.items()
                        if key in ("status", "candidates", "error_code", "hard_issues", "shortages")}
            record = {
                "step": number, "request": request, "expected": expected,
                "before": observed(before), "after": observed(after),
                "before_route": observed_route(before), "after_route": observed_route(after),
                "before_pass": observed(before) == expected, "after_pass": observed(after) == expected,
                "version_before_request": version,
            }
            replacement = step.get("confirm")
            if replacement and replacement in record["after"].get("candidates", []):
                target = after["target"]
                operation = Confirmation(store.dataset_id, snapshot.version, f"{case['id']}-{number}",
                                         target["position_id"], target["staff_id"], replacement)
                change = store.confirm(operation)
                version += 1
                reopened = RosterStore(database, initial).snapshot()
                report = inspect_roster(reopened.roster)
                expected_assignments = set(snapshot.roster.assignments)
                expected_assignments.remove(Assignment(change.position_id, change.absent_id))
                expected_assignments.add(Assignment(change.position_id, change.replacement_id))
                record["action"] = "confirm"
                record["confirmation"] = {
                    "change": asdict(change),
                    "persisted_exactly": (reopened.version == version and reopened.changes == (*snapshot.changes, change)
                                          and set(reopened.roster.assignments) == expected_assignments),
                    "hard_issues": report["hard_issues"],
                    "shortages": report["shortages"],
                }
            else:
                record["action"] = "confirmation_unavailable" if replacement else "cancel" if step.get("cancel") else "none"
                record["unchanged"] = store.snapshot() == snapshot
            record["version_after_step"] = version
            steps.append(record)
        cases.append({"id": case["id"], "focus": case["focus"], "steps": steps})
    return cases


def summarize(cases: list[dict]) -> dict:
    all_steps = [step for case in cases for step in case["steps"]]
    followups = [step for step in all_steps if step["step"] > 1]
    confirmations = [step["confirmation"] for step in all_steps if "confirmation" in step]
    no_commit = [step for step in all_steps if step["action"] != "confirm"]
    return {
        "scenario_count": len(cases),
        "routing": {side: dict(Counter(step[f"{side}_route"]["mode"] for step in all_steps))
                    for side in ("before", "after")},
        "all_events": {"total": len(all_steps), "before_pass": sum(step["before_pass"] for step in all_steps),
                       "after_pass": sum(step["after_pass"] for step in all_steps)},
        "followup_events": {"total": len(followups), "before_pass": sum(step["before_pass"] for step in followups),
                            "after_pass": sum(step["after_pass"] for step in followups)},
        "followup_sequences": {
            "total": len(cases),
            "before_pass": sum(all(step["before_pass"] for step in case["steps"][1:]) for case in cases),
            "after_pass": sum(all(step["after_pass"] for step in case["steps"][1:]) for case in cases),
        },
        "confirmed_changes": {
            "total": len(confirmations),
            "persisted_exactly": sum(item["persisted_exactly"] for item in confirmations),
            "without_hard_issues": sum(not item["hard_issues"] for item in confirmations),
            "without_shortages": sum(not item["shortages"] for item in confirmations),
        },
        "unconfirmed_steps": {"total": len(no_commit), "unchanged": sum(step["unchanged"] for step in no_commit)},
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, help="write full experimental results as JSON")
    parser.add_argument("--hw2-source", type=Path, help="verify baseline modules against the HW2 src/eventos directory")
    parser.add_argument("--rules", action="store_true", help="run rule-only diagnostics without a model")
    args = parser.parse_args()
    dataset_bytes = DATASET.read_bytes()
    scenarios = json.loads(dataset_bytes)
    baseline_source = ROOT / "evaluation" / "hw2"
    baseline_hashes = {name: hashlib.sha256((baseline_source / name).read_bytes()).hexdigest()
                       for name in BASELINE_FILES}
    if args.hw2_source:
        for name, expected_hash in baseline_hashes.items():
            if hashlib.sha256((args.hw2_source / name).read_bytes()).hexdigest() != expected_hash:
                parser.error(f"{name} differs from the HW2 baseline")

    router = None
    runtime = {"python": platform.python_version(), "system": platform.system(), "router": "rules"}
    if not args.rules:
        try:
            router = OllamaRouter.from_environment()
            runtime.update({"router": "ollama", "model": router.model_info(),
                            "model_output": "structured_tool_selection"})
        except EventOSError as exc:
            parser.error(str(exc))

    with TemporaryDirectory() as directory:
        cases = compare(Path(directory), scenarios, Agent(router))
    summary = summarize(cases)
    report = {
        "runtime": runtime,
        "dataset_sha256": hashlib.sha256(dataset_bytes).hexdigest(),
        "baseline_sha256": baseline_hashes,
        "baseline_verified_against_hw2": args.hw2_source is not None,
        "after_sha256": {path.relative_to(ROOT).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
                         for path in sorted((ROOT / "src").rglob("*.py"))},
        "summary": summary,
        "cases": cases,
    }
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(summary, indent=2))
    changes = summary["confirmed_changes"]
    all_passed = (
        summary["all_events"]["after_pass"] == summary["all_events"]["total"]
        and changes["persisted_exactly"] == changes["without_hard_issues"] == changes["without_shortages"] == changes["total"]
        and summary["unconfirmed_steps"]["unchanged"] == summary["unconfirmed_steps"]["total"]
        and (args.rules or all(modes == {"llm": summary["all_events"]["total"]}
                               for modes in summary["routing"].values()))
    )
    return 0 if all_passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
