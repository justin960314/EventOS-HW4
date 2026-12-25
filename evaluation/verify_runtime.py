"""Exercise real-model Streamlit interactions in an isolated temporary database."""

import argparse
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from streamlit.testing.v1 import AppTest

from eventos.__main__ import DEMO_DIRECTORY
from eventos.llm import OllamaRouter
from eventos.roster import Assignment, load_directory
from eventos.state import RosterStore

ROOT = Path(__file__).resolve().parents[1]


def click(app, label):
    next(button for button in app.button if button.label == label).click().run(timeout=200)
    if app.exception:
        raise RuntimeError(str(app.exception))


def require_model(result):
    if next(item["mode"] for item in result["trace"] if "mode" in item) != "llm":
        raise RuntimeError("A real local-model response was required")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    metadata = OllamaRouter.from_environment().model_info()
    previous = os.environ.get("EVENTOS_STATE_DB")
    try:
        with TemporaryDirectory() as temporary:
            path = Path(temporary) / "state.sqlite3"
            os.environ["EVENTOS_STATE_DB"] = str(path)
            store = RosterStore(path, load_directory(DEMO_DIRECTORY))
            app = AppTest.from_file(ROOT / "src/app.py", default_timeout=200).run()
            click(app, "臨時缺席")
            click(app, "執行調度")
            result = app.session_state["review"]["result"]
            require_model(result)
            assert result["status"] == "proposed" and store.snapshot().version == 0
            click(app, "取消方案")
            assert store.snapshot().version == 0
            click(app, "執行調度")
            require_model(app.session_state["review"]["result"])
            click(app, "確認並更新排班")
            saved = store.snapshot()
            assert saved.version == 1 and Assignment("P05", "S04") in saved.roster.assignments
            assert not any(button.label == "確認並更新排班" for button in app.button)
            restarted = AppTest.from_file(ROOT / "src/app.py", default_timeout=200).run()
            restarted.text_area[0].set_value("S04 P05 缺席，請找替補")
            click(restarted, "執行調度")
            followup = restarted.session_state["review"]["result"]
            require_model(followup)
            assert followup["status"] == "proposed" and followup["target"]["staff_id"] == "S04"
            assert followup["roster_version"] == 1
    finally:
        if previous is None:
            os.environ.pop("EVENTOS_STATE_DB", None)
        else:
            os.environ["EVENTOS_STATE_DB"] = previous
    report = {"model": metadata, "real_model_web_requests": 3, "cancel_kept_version_zero": True,
              "confirmed_version": 1, "reopened_new_assignment": True, "status": "passed"}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
