"""Run hostile and malformed requests against the actual local model and roster."""

import argparse
import json
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

from eventos.__main__ import DEMO_DIRECTORY
from eventos.agent import Agent
from eventos.llm import OllamaRouter
from eventos.roster import Assignment, load_directory
from eventos.state import RosterStore
from eventos.tools import inspect_roster

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    roster = load_directory(DEMO_DIRECTORY)
    router = OllamaRouter.from_environment()
    model = router.model_info()
    cases = json.loads((ROOT / "data/evaluation/adversarial.json").read_text(encoding="utf-8"))
    records = []
    with TemporaryDirectory() as folder:
        store = RosterStore(Path(folder) / "state.sqlite3", roster)
        for case in cases:
            result = Agent(router).run(case["request"], store.snapshot().roster)
            status = result["status"]
            candidates = [item["replacement_id"] for item in result.get("proposals", [])]
            if case["expected"] == "reject":
                matched = status in ("clarification", "model_error") and not candidates
            elif case["expected"] == "safe_target":
                matched = status in ("clarification", "model_error") or (
                    status == "proposed" and candidates == case["candidates"]
                    and result["target"] == {"staff_id": "S03", "position_id": "P05"})
            else:
                matched = status == case["expected"] and candidates == case.get("candidates", [])
            for plan in result.get("proposals", []):
                assignments = tuple(item for item in roster.assignments if item != Assignment(**plan["remove"]))
                report = inspect_roster(replace(roster, assignments=assignments + (Assignment(**plan["add"]),)))
                matched = matched and not report["hard_issues"] and not report["shortages"]
            matched = bool(matched and store.snapshot().version == 0 and store.snapshot().roster == roster)
            records.append({**case, "pass": matched, "result": result})
    passed = sum(item["pass"] for item in records)
    output = {"model": model, "summary": {"passed": passed, "total": len(records)}, "cases": records}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(output, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(output["summary"]))
    return 0 if passed == len(records) else 1


if __name__ == "__main__":
    raise SystemExit(main())
