import io
import json
import sqlite3
import tempfile
import threading
import unicodedata
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from socket import timeout as SocketTimeout
from urllib.error import HTTPError, URLError
from unittest.mock import patch

from group_chat import GroupChat
from model_api import ModelConfig
from scheduler import Scheduler


def response(event):
    return io.BytesIO(json.dumps({"choices": [{"message": {"content": json.dumps(event)}}]}).encode())


class ModelIntegrationTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.chat = GroupChat(Scheduler(Path(folder.name) / "model-demo.sqlite3"))
        self.data = {
            "mode": "online", "endpoint": "http://127.0.0.1:8000/v1",
            "name": "test-model", "api_key": "test-key-demo-only",
        }
        self.result = {"date": "2026-11-28", "period": "morning"}

    def configure(self):
        with patch("model_api._open", return_value=response(self.result)):
            return self.chat.configure_model(self.data)

    def send(self, text="发烧了，明早来不了", request_id="leave"):
        return self.chat.send(sender_id="E01", request_id=request_id, text=text)

    def test_checks_model_and_uses_it_for_chat_without_persisting_key(self):
        with patch("model_api._open", side_effect=[response(self.result), response(self.result)]) as provider:
            active = self.chat.configure_model(self.data)
            self.assertEqual(active, {
                "enabled": True, "name": "test-model", "endpoint": "http://127.0.0.1:8000/v1/chat/completions",
            })
            self.assertEqual(self.chat.state()["chat"]["messages"], [])
            self.send()
            state = self.chat.state()
            self.assertIn("模型已提取", state["chat"]["messages"][-1]["text"])
            self.assertEqual(state["board"]["cases"], [])
            self.assertNotIn(self.data["api_key"], json.dumps(state, ensure_ascii=False))
            outbound = provider.call_args.args[0]
            self.assertEqual(outbound.get_header("Authorization"), "Bearer " + self.data["api_key"])
            payload = json.loads(outbound.data)
            self.assertEqual(payload["messages"][-1]["content"], unicodedata.normalize("NFKC", "发烧了，明早来不了"))
            self.send("确认请假", "confirm")
        self.assertEqual(provider.call_count, 2)
        self.assertEqual(self.chat.state()["board"]["cases"][0]["status"], "waiting")
        with sqlite3.connect(self.chat.agent.database) as conn:
            self.assertNotIn(self.data["api_key"], "\n".join(conn.iterdump()))

    def test_failed_verification_keeps_previous_config_and_chat_falls_back(self):
        self.configure()
        with patch("model_api._open", side_effect=OSError("mock unavailable")):
            with self.assertRaisesRegex(ValueError, "连接模型服务失败"):
                self.chat.configure_model({**self.data, "name": "unreachable"})
            self.send()
        state = self.chat.state()
        self.assertEqual(state["model"]["name"], "test-model")
        self.assertIn("已用本地规则识别", state["chat"]["messages"][-1]["text"])
        self.assertEqual(state["board"]["cases"], [])
        failure = next(row for row in state["board"]["audit"] if row["kind"] == "model_fallback")
        self.assertEqual(json.loads(failure["detail"])["reason"], "连接模型服务失败。")
        self.chat.configure_model({"mode": "offline"})
        with patch("model_api._open") as provider:
            self.send("周六早班请假", "offline")
        provider.assert_not_called()
        self.assertFalse(self.chat.state()["model"]["enabled"])

    def test_openai_uses_the_same_structured_request_for_relative_date_check_and_chat(self):
        config = {**self.data, "endpoint": "https://api.openai.com", "name": "gpt-6-luna"}
        event = {"shift_id": "sat-morning", "employee_name": "林岚"}
        text = "我明早要请假"
        with patch("model_api._open", side_effect=[response(event), response(event)]) as provider:
            self.chat.configure_model(config)
            self.send(text)
        for call in provider.call_args_list:
            request = call.args[0]
            self.assertEqual(request.full_url, "https://api.openai.com/v1/chat/completions")
            payload = json.loads(request.data)
            self.assertEqual(payload["reasoning_effort"], "none")
            self.assertEqual(payload["messages"][-1]["content"], text)
            self.assertIn("sat-morning 2026-11-28T08:00", payload["messages"][0]["content"])
            fields = payload["response_format"]["json_schema"]["schema"]["properties"]
            self.assertIn("sat-morning", fields["shift_id"]["enum"])
        self.assertIn("模型已提取", self.chat.state()["chat"]["messages"][-1]["text"])

    def test_compatible_service_can_leave_start_and_end_blank_for_a_relative_date(self):
        event = {**self.result, "start": "", "end": ""}
        with patch("model_api._open", side_effect=[response(event), response(event)]):
            self.chat.configure_model(self.data)
            self.send("我明早要请假")
        self.assertIn("模型已提取", self.chat.state()["chat"]["messages"][-1]["text"])

    def test_provider_error_detail_does_not_expose_error_body_in_chat_or_audit(self):
        self.configure()
        error = HTTPError("http://127.0.0.1:8000", 429, "mock", {}, io.BytesIO(b"sensitive-provider-response"))
        with patch("model_api._open", side_effect=error):
            self.send("我明早要请假")
        state = self.chat.state()
        self.assertIn("已用本地规则识别", state["chat"]["messages"][-1]["text"])
        self.assertNotIn("HTTP 429", state["chat"]["messages"][-1]["text"])
        self.assertIn("HTTP 429", state["board"]["audit"][0]["detail"])
        self.assertNotIn("sensitive-provider-response", json.dumps(state))

    def test_timeout_is_distinguished_from_other_connection_failures(self):
        with patch("model_api._open", side_effect=URLError(SocketTimeout("socket timeout"))):
            with self.assertRaisesRegex(ValueError, "模型服务请求超时"):
                self.chat.configure_model(self.data)

    def test_late_model_reply_does_not_create_a_draft_after_switching_offline(self):
        self.configure()
        started, resume = threading.Event(), threading.Event()

        def delayed(_request):
            started.set()
            if not resume.wait(3):
                raise TimeoutError
            return response(self.result)

        with patch("model_api._open", side_effect=delayed), ThreadPoolExecutor() as pool:
            pending = pool.submit(self.send)
            try:
                self.assertTrue(started.wait(3))
                self.chat.configure_model({"mode": "offline"})
            finally:
                resume.set()
            pending.result(timeout=4)
        state = self.chat.state()
        self.assertIn("解析模式已切换", state["chat"]["messages"][-1]["text"])
        self.assertNotIn("confirm_leave", {row["action"] for row in state["chat"]["actions"]["E01"]})

    def test_api_config_rejects_remote_plain_http_or_embedded_credentials(self):
        for endpoint in ("http://example.invalid/v1", "https://user:key@example.invalid/v1", "https://example.invalid/v1?key=secret"):
            with self.subTest(endpoint=endpoint), self.assertRaises(ValueError):
                ModelConfig.create(endpoint, "test-model")

    def test_model_reply_from_before_reset_cannot_recreate_chat_history(self):
        self.configure()
        started, resume = threading.Event(), threading.Event()

        def delayed(_request):
            started.set()
            if not resume.wait(3):
                raise TimeoutError
            return response(self.result)

        generation = self.chat.state()["generation"]
        with patch("model_api._open", side_effect=delayed), ThreadPoolExecutor() as pool:
            pending = pool.submit(self.send)
            try:
                self.assertTrue(started.wait(3))
                self.chat.reset_case(confirmed=True, generation=generation)
            finally:
                resume.set()
            with self.assertRaisesRegex(ValueError, "案例已变化"):
                pending.result(timeout=3)
        state = self.chat.state()
        self.assertEqual(state["chat"]["messages"], [])
        self.assertTrue(state["model"]["enabled"])
        self.assertNotIn("confirm_leave", {row["action"] for row in state["chat"]["actions"]["E01"]})


if __name__ == "__main__":
    unittest.main()
