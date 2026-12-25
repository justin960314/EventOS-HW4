import json
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread

import pytest

from eventos.__main__ import DEMO_DIRECTORY
from eventos.agent import Agent
from eventos.llm import MODEL, MODEL_DIGEST, OllamaRouter
from eventos.roster import EventOSError, load_directory


@pytest.mark.parametrize(("arguments", "expected_mode"), [
    ({"staff_id": "S03", "position_id": "P05"}, "llm"),
    ({"staff_id": "S99", "position_id": "P05"}, "model_error"),
])
def test_ollama_tool_call_over_local_http(arguments, expected_mode):
    received = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            response = {"version": "test"} if self.path == "/api/version" else {"models": [
                {"name": MODEL, "digest": MODEL_DIGEST, "details": {"quantization_level": "Q4_K_M"}},
            ]}
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(response).encode())

        def do_POST(self):
            received.append((self.path, self.headers, json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
            response = {"model": MODEL, "done": True, "done_reason": "stop", "message": {
                "content": json.dumps({"tool": "find_replacements", **arguments}),
            }}
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(response).encode())

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            router = OllamaRouter(f"http://127.0.0.1:{server.server_port}")
            result = Agent(router).run("S03 在 P05 缺席，請代班", load_directory(DEMO_DIRECTORY))
        finally:
            server.shutdown()
            thread.join()

    assert len(received) == 1
    path, headers, payload = received[0]
    assert path == "/api/chat"
    assert headers.get("Authorization") is None
    assert payload["model"] == MODEL
    assert payload["stream"] is payload["think"] is False
    assert "find_replacements" in payload["format"]["properties"]["tool"]["enum"]
    assert "S04" not in json.dumps(payload)
    assert result["trace"][1]["mode"] == expected_mode
    if expected_mode == "llm":
        assert [item["replacement_id"] for item in result["proposals"]] == ["S04"]
    else:
        assert result["status"] == "model_error"
        assert "proposals" not in result


@pytest.mark.parametrize("host", [
    "https://api.openai.com:443",
    "http://127.0.0.1.example.com:11434",
    "http://localhost:11434/v1",
])
def test_declines_nonlocal_or_incompatible_model_host(host):
    with pytest.raises(EventOSError) as caught:
        OllamaRouter(host)
    assert caught.value.code == "invalid_model_host"


def test_inspection_accepts_empty_optional_model_fields():
    roster = load_directory(DEMO_DIRECTORY)
    intent = OllamaRouter.parse_call("inspect_roster", {"staff_id": "", "position_id": ""}, "檢查目前排班", roster)
    assert intent.action == "inspect"
