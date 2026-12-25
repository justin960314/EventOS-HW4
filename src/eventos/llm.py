"""Tool selection through a locally hosted Ollama model."""

import json
import os
import re
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from .agent import Intent, select_intent, target_ids
from .roster import EventOSError, Roster

MODEL = "qwen3:4b"
MODEL_DIGEST = "359d7dd4bcdab3d86b87d73ac27966f4dbb9f5efdfcc75d34a8764a09474fae7"
MAX_RESPONSE_BYTES = 1024 * 1024
LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


TOOL_SELECTION = {
    "type": "object",
    "properties": {
        "tool": {"type": "string", "enum": ["inspect_roster", "find_replacements", "request_clarification"]},
        "staff_id": {"type": "string"},
        "position_id": {"type": "string"},
    },
    "required": ["tool"],
    "additionalProperties": False,
}


class OllamaRouter:
    def __init__(self, base_url: str, timeout: float = 180):
        try:
            url = urlsplit(base_url)
            if (url.scheme != "http" or url.hostname not in LOCAL_HOSTS or not url.port
                    or url.username is not None or url.path not in ("", "/") or url.query or url.fragment):
                raise ValueError("Expected local Ollama origin")
        except ValueError as exc:
            raise EventOSError("invalid_model_host", "Ollama 位址須使用本機迴路位址與連接埠。") from exc
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.http = build_opener(ProxyHandler({}), NoRedirect())
        self._model_info = None

    @classmethod
    def from_environment(cls):
        return cls(os.getenv("EVENTOS_OLLAMA_HOST", "http://127.0.0.1:11434").strip())

    def _request(self, path: str, payload: dict | None = None) -> dict:
        request = Request(f"{self.base_url}{path}", data=json.dumps(payload).encode() if payload is not None else None,
                          headers={"Content-Type": "application/json"})
        try:
            with self.http.open(request, timeout=self.timeout) as response:
                body = response.read(MAX_RESPONSE_BYTES + 1)
            if len(body) > MAX_RESPONSE_BYTES:
                raise ValueError("Response exceeds size limit")
            result = json.loads(body)
            if not isinstance(result, dict):
                raise ValueError("Expected response object")
            return result
        except HTTPError as exc:
            raise EventOSError("model_http_error", f"本機 Ollama 回傳 HTTP {exc.code}。") from exc
        except (URLError, TimeoutError, OSError, HTTPException) as exc:
            raise EventOSError("model_unavailable", "本機 Ollama 逾時或無法連線。") from exc
        except (ValueError, TypeError, RecursionError) as exc:
            raise EventOSError("model_invalid_response", "本機 Ollama 回覆格式有誤。") from exc

    def model_info(self) -> dict:
        if self._model_info is not None:
            return dict(self._model_info)
        try:
            version = self._request("/api/version")["version"]
            models = self._request("/api/tags")["models"]
            if not isinstance(version, str) or not isinstance(models, list):
                raise EventOSError("model_invalid_response", "本機模型資訊格式有誤。")
            for installed in models:
                if installed["name"] == MODEL:
                    if installed["digest"] != MODEL_DIGEST:
                        raise EventOSError("model_digest_mismatch", "本機模型摘要與已驗證的 Qwen3-4B 不一致，請重新下載指定權重。")
                    self._model_info = {
                        "name": MODEL, "ollama_version": version, "digest": installed["digest"],
                        "quantization": installed["details"]["quantization_level"],
                    }
                    return dict(self._model_info)
        except (KeyError, TypeError) as exc:
            raise EventOSError("model_invalid_response", "本機模型資訊格式有誤。") from exc
        raise EventOSError("model_not_installed", f"請先在本機 Ollama 下載 {MODEL}。")

    def __call__(self, request: str, roster: Roster) -> Intent:
        self.model_info()
        payload = {
            "model": MODEL,
            "messages": [
                {"role": "system", "content": "以 JSON 選擇一項排班工具。缺席、請假、無法出席或代班："
                 "find_replacements。檢查全表：inspect_roster。其他：request_clarification。"
                 "只在 find_replacements 可填 staff_id 和 position_id，且只填原文出現的代號。"
                 "缺少代號時省略欄位。例如「S03 下午兩點缺席」"
                 "輸出 {\"tool\":\"find_replacements\",\"staff_id\":\"S03\"}。"},
                {"role": "user", "content": request},
            ],
            "format": TOOL_SELECTION,
            "stream": False,
            "think": False,
            "options": {"temperature": 0, "num_ctx": 2048, "num_predict": 96, "num_thread": 4},
        }
        response = self._request("/api/chat", payload)
        try:
            if (response["model"] != MODEL or response["done"] is not True
                    or response.get("done_reason") != "stop"):
                raise ValueError("Unexpected model or incomplete output")
            selected = json.loads(response["message"]["content"])
            if not isinstance(selected, dict):
                raise ValueError("Expected tool selection object")
            name = selected.pop("tool")
            return self.parse_call(name, selected, request, roster)
        except (ValueError, KeyError, TypeError, RecursionError) as exc:
            raise EventOSError("model_invalid_response", "本機模型的工具選擇格式有誤。") from exc

    @staticmethod
    def parse_call(name: str, arguments: dict, request: str, roster: Roster) -> Intent:
        if not isinstance(arguments, dict):
            raise ValueError("Expected object")
        fields = {"staff_id", "position_id"}
        arguments = {field: value for field, value in arguments.items() if field not in fields or value != ""}
        explicit = select_intent(request, roster)
        expected = {"inspect": "inspect_roster", "replace": "find_replacements"}.get(explicit.action)
        if expected and name != expected:
            raise ValueError("Tool contradicts the explicit request")
        if name == "inspect_roster" and not arguments:
            return Intent("inspect")
        if name == "request_clarification" and not arguments:
            return Intent("clarify")
        if name != "find_replacements" or set(arguments) - fields:
            raise ValueError("Unexpected tool call")

        resolved = {}
        for field, ids in zip(("staff_id", "position_id"), target_ids(request, roster)):
            value = arguments.get(field)
            if value is not None:
                if not isinstance(value, str) or not re.search(
                    rf"(?<![A-Za-z0-9_-]){re.escape(value)}(?![A-Za-z0-9_-])", request, re.IGNORECASE
                ):
                    raise ValueError("Model provided an ungrounded ID")
                value = value.upper()
            if len(ids) > 1 or (ids and value and value != ids[0]):
                raise ValueError("Model did not identify a unique ID")
            resolved[field] = value or next(iter(ids), None)
        return Intent("replace", **resolved)
