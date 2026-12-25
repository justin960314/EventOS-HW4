"""Command-line interface for demonstrations and trace capture."""

import argparse
import json
from pathlib import Path

from .agent import Agent
from .llm import OllamaRouter
from .roster import EventOSError, load_directory
from .state import RosterStore, StateError

DEMO_DIRECTORY = Path(__file__).resolve().parents[2] / "data" / "demo"


def main() -> int:
    parser = argparse.ArgumentParser(description="EventOS 活動人力協調與動態調度")
    parser.add_argument("request", help="排班檢查或缺席代班需求")
    parser.add_argument("--data", type=Path, default=DEMO_DIRECTORY, help="四份 CSV 所在目錄")
    parser.add_argument("--rules", action="store_true", help="使用本機規則解析")
    parser.add_argument("--state-db", type=Path, help="依指定的 SQLite 紀錄讀取最新排班")
    args = parser.parse_args()

    try:
        roster = load_directory(args.data)
        router = None if args.rules else OllamaRouter.from_environment()
        if args.state_db is None:
            result = Agent(router).run(args.request, roster)
        else:
            snapshot = RosterStore(args.state_db, roster).snapshot()
            result = {**Agent(router).run(args.request, snapshot.roster), "roster_version": snapshot.version}
    except StateError as error:
        result = {"status": "state_error", "error_code": error.code, "message": str(error)}
    except EventOSError as error:
        result = {"status": "invalid_data", "error_code": error.code, "message": str(error)}
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return {"invalid_data": 2, "clarification": 3, "no_replacement": 4, "state_error": 5,
            "model_error": 6}.get(result["status"], 0)


if __name__ == "__main__":
    raise SystemExit(main())
