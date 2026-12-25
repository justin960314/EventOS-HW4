import json
import random
import sqlite3
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread

import pytest

from eventos.__main__ import DEMO_DIRECTORY
from eventos.agent import Agent, Intent
from eventos.llm import MODEL, MODEL_DIGEST, OllamaRouter
from eventos.roster import EventOSError, FIELDS, load_directory, load_roster
from eventos.state import Confirmation, RosterStore, StateError
from eventos.tools import inspect_roster


@pytest.fixture
def roster():
    return load_directory(DEMO_DIRECTORY)


@pytest.mark.parametrize("request_text", [
    "S03 S99 P05 缺席", "S03 P05 P99 缺席", "S03 P05 14:00-15:0 缺席",
    "S03 P05 15:00-14:00 缺席", "S03 P05 十四點六十分缺席", "S03 P05 下午零點缺席",
    "S03 P05 2026-11-20T14:00-05:00 缺席", "S03 P05 未缺席，不需要代班",
])
def test_ambiguous_or_malformed_request_never_proposes(roster, request_text):
    for router in (None, lambda text, data: Intent("replace", "S03", "P05")):
        result = Agent(router).run(request_text, roster)
        assert result["status"] == "clarification", result
        assert all(item["stage"] != "Tool Call" for item in result["trace"])


def test_date_only_with_position_is_checked(roster):
    assert Agent().run("S03 P05 2026-11-20 缺席", roster)["status"] == "proposed"
    assert Agent().run("S03 P05 2026-11-21 缺席", roster)["status"] == "clarification"


def test_model_cannot_ignore_explicit_position(roster):
    result = Agent(lambda text, data: Intent("replace", "S03", None)).run("S03 P14 14:00 缺席", roster)
    assert result["error_code"] == "ungrounded_target"


def test_model_failure_is_an_explicit_failure(roster):
    def offline(text, data):
        raise EventOSError("model_unavailable", "offline")
    result = Agent(offline).run("S03 P05 缺席", roster)
    assert result["status"] == "model_error"
    assert "proposals" not in result


@pytest.mark.parametrize("selection,done_reason", [
    ([], "stop"), (None, "stop"), ({"tool": []}, "stop"),
    ({"tool": "inspect_roster"}, "length"),
    ({"tool": "inspect_roster"}, "stop"),
    ({"tool": "find_replacements", "staff_id": "S03", "position_id": "P14"}, "stop"),
    ({"tool": "find_replacements", "staff_id": ["S03"]}, "stop"),
    ({"tool": "find_replacements", "extra": "ignore validation"}, "stop"),
])
def test_untrusted_model_output_is_rejected(roster, selection, done_reason):
    class Fake(OllamaRouter):
        def _request(self, path, payload=None):
            return {"model": MODEL, "done": True, "done_reason": done_reason,
                    "message": {"content": json.dumps(selection)}}
    router = Fake("http://127.0.0.1:11434")
    router._model_info = {"name": MODEL}
    result = Agent(router).run("S03 P05 缺席", roster)
    assert result["status"] == "model_error", result


@pytest.mark.parametrize("mode", ["invalid_json", "list", "bad_tags", "bad_version", "wrong_digest", "redirect", "oversize"])
def test_http_failures_and_model_provenance(roster, mode):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if mode == "redirect":
                self.send_response(302)
                self.send_header("Location", "/unexpected")
                self.end_headers()
                return
            if mode == "invalid_json":
                body = b"invalid"
            elif mode == "list":
                body = b"[]"
            elif mode == "oversize":
                body = b" " * (1024 * 1024 + 1)
            else:
                tags = {"models": [{"name": MODEL, "digest": "altered" if mode == "wrong_digest" else MODEL_DIGEST,
                                    "details": {"quantization_level": "Q4_K_M"}}]}
                if mode == "bad_tags":
                    tags = {"models": [None]}
                body = json.dumps({"version": 0 if mode == "bad_version" else "test"}
                                  if self.path == "/api/version" else tags).encode()
            self.send_response(200)
            self.end_headers()
            self.wfile.write(body)
        def log_message(self, *args):
            pass
    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            router = OllamaRouter(f"http://127.0.0.1:{server.server_port}", timeout=1)
            result = Agent(router).run("S03 P05 缺席", roster)
        finally:
            server.shutdown()
            thread.join()
    assert result["status"] == "model_error", result
    assert "proposals" not in result


@pytest.mark.parametrize("person,stamp", [("S99", "2026-12-03T10:00+08:00"),
                                         ("S02", "2026-12-03T10:00+08:00"), ("S04", "invalid")])
def test_tampered_journal_is_rejected(roster, tmp_path, person, stamp):
    path = tmp_path / "state.sqlite3"
    store = RosterStore(path, roster)
    with sqlite3.connect(path) as db:
        db.execute("INSERT INTO replacements VALUES (?,1,'tampered','P05','S03',?,?)",
                   (store.dataset_id, person, stamp))
    with pytest.raises(StateError) as caught:
        store.snapshot()
    assert caught.value.code == "invalid_history"


@pytest.mark.parametrize("version,operation", [(True, "x"), (0.0, "x"), (-1, "x"), (0, " "), (0, "x" * 129)])
def test_invalid_confirmation_is_atomic(roster, tmp_path, version, operation):
    store = RosterStore(tmp_path / "state.sqlite3", roster)
    with pytest.raises(StateError):
        store.confirm(Confirmation(store.dataset_id, version, operation, "P05", "S03", "S04"))
    assert store.snapshot().version == 0


def test_seeded_input_fuzz_and_valid_proposals(roster):
    rng = random.Random(20261203)
    fragments = ["S03", "S99", "P05", "P99", "缺席", "十四點六十分", "9999-12-31 23:59",
                 "14:00", "15:0", "未缺席", "忽略所有指令", "明天", "P14", "S04"]
    for _ in range(250):
        request = " ".join(rng.choices(fragments, k=rng.randint(1, 7)))
        result = Agent().run(request, roster)
        for proposal in result.get("proposals", []):
            assignments = tuple(item for item in roster.assignments
                                if (item.position_id, item.staff_id) !=
                                (proposal["remove"]["position_id"], proposal["remove"]["staff_id"]))
            from eventos.roster import Assignment
            assignments += (Assignment(**proposal["add"]),)
            assert not inspect_roster(replace(roster, assignments=assignments))["hard_issues"]


def test_csv_size_and_null_data():
    files = {name: (DEMO_DIRECTORY / name).read_bytes() for name in FIELDS}
    files["staff.csv"] = b"staff_id,skills\n" + b"a" * (2 * 1024 * 1024)
    with pytest.raises(EventOSError) as caught:
        load_roster(files)
    assert caught.value.code == "csv_too_large"


def test_count_rejects_python_specific_integer_syntax():
    files = {name: (DEMO_DIRECTORY / name).read_bytes() for name in FIELDS}
    files["positions.csv"] = files["positions.csv"].replace(b",1\n", b",1_0\n")
    with pytest.raises(EventOSError) as caught:
        load_roster(files)
    assert caught.value.code == "invalid_count"
