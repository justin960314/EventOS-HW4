from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from eventos.__main__ import DEMO_DIRECTORY
from eventos.llm import OllamaRouter
from eventos.roster import Assignment, load_directory
from eventos.state import RosterStore

APP = Path(__file__).resolve().parents[1] / "src" / "app.py"


@pytest.fixture
def state_path(tmp_path, monkeypatch):
    path = tmp_path / "state.sqlite3"
    monkeypatch.setenv("EVENTOS_STATE_DB", str(path))
    monkeypatch.setattr(OllamaRouter, "from_environment", lambda: None)
    return path


def click(app, label):
    next(button for button in app.button if button.label == label).click().run()
    assert not app.exception


def propose(app):
    click(app, "臨時缺席")
    click(app, "執行調度")


def test_browser_confirmation_uses_latest_roster_after_restart(state_path):
    app = AppTest.from_file(APP).run()
    assert not app.exception
    propose(app)
    store = RosterStore(state_path, load_directory(DEMO_DIRECTORY))
    assert store.snapshot().version == 0
    click(app, "確認並更新排班")
    assert store.snapshot().version == 1
    assert Assignment("P05", "S04") in store.snapshot().roster.assignments
    assert "已更新至 v1" in app.info[0].value
    assert "人力看板 · v1" in [heading.value for heading in app.subheader]
    timeline = app.dataframe[-1].value.set_index("崗位")
    assert timeline.loc["P05", "指派"] == "S04"
    assert timeline.loc["P05", "有效人數"] == 1
    assert not any(button.label == "確認並更新排班" for button in app.button)

    restarted = AppTest.from_file(APP).run()
    propose(restarted)
    assert restarted.session_state["review"]["result"]["error_code"] == "assignment_not_found"


def test_browser_cancellation_leaves_the_current_assignment(state_path):
    app = AppTest.from_file(APP).run()
    propose(app)
    click(app, "取消方案")
    assert not any(button.label == "確認並更新排班" for button in app.button)
    assert "已取消" in app.info[0].value
    assert RosterStore(state_path, load_directory(DEMO_DIRECTORY)).snapshot().version == 0


def test_browser_disables_a_proposal_from_an_older_version(state_path):
    first = AppTest.from_file(APP).run()
    second = AppTest.from_file(APP).run()
    propose(first)
    propose(second)
    click(first, "確認並更新排班")
    second.run()
    assert not second.exception
    assert next(button for button in second.button if button.label == "確認並更新排班").disabled
    assert any("排班已更新至 v1" in warning.value for warning in second.warning)


def test_editing_the_request_clears_the_previous_proposal(state_path):
    app = AppTest.from_file(APP).run()
    propose(app)
    app.text_area[0].set_value("檢查目前排班").run()
    assert not app.exception
    assert not any(button.label == "確認並更新排班" for button in app.button)
    assert RosterStore(state_path, load_directory(DEMO_DIRECTORY)).snapshot().version == 0


def test_invalid_model_configuration_keeps_the_dashboard_available(tmp_path, monkeypatch):
    path = tmp_path / "state.sqlite3"
    monkeypatch.setenv("EVENTOS_STATE_DB", str(path))
    monkeypatch.setenv("EVENTOS_OLLAMA_HOST", "http://127.0.0.1")
    app = AppTest.from_file(APP).run()
    assert not app.exception
    assert "人力看板 · v0" in [heading.value for heading in app.subheader]
    click(app, "檢查全表")
    click(app, "執行調度")
    assert app.session_state["review"]["result"]["error_code"] == "invalid_model_host"
    assert "人力看板 · v0" in [heading.value for heading in app.subheader]
    assert RosterStore(path, load_directory(DEMO_DIRECTORY)).snapshot().version == 0


def test_source_changed_during_confirmation_never_writes_old_dataset(state_path):
    app = AppTest.from_file(APP).run()
    propose(app)
    review = app.session_state["review"]
    app.session_state["pending_confirmation"] = (review, "S04")
    next(radio for radio in app.radio if radio.label == "資料來源").set_value("上傳 CSV").run()
    assert not app.exception
    assert RosterStore(state_path, load_directory(DEMO_DIRECTORY)).snapshot().version == 0


def test_state_path_changed_during_confirmation_never_writes_old_store(state_path, monkeypatch):
    app = AppTest.from_file(APP).run()
    propose(app)
    app.session_state["pending_confirmation"] = (app.session_state["review"], "S04")
    next_path = state_path.with_name("another.sqlite3")
    monkeypatch.setenv("EVENTOS_STATE_DB", str(next_path))
    app.run()
    assert not app.exception
    initial = load_directory(DEMO_DIRECTORY)
    assert RosterStore(state_path, initial).snapshot().version == 0
    assert RosterStore(next_path, initial).snapshot().version == 0
