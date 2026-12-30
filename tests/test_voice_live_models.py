import io
import json
import unittest
from unittest import mock

from test_voice_token_dispatch_dedupe import server

GATEWAY = ["qwen38-27b-fp8", "bge-reranker-v2-m3", "nemotron-3-embed-8b", "qwen3-embedding-8b", "qwen4-35b-a3b", "whisper-large-v3"]


class LiveModelTests(unittest.TestCase):
    def setUp(self):
        self.asked = []
        self.down = False

        class Opener:
            def open(_self, request, timeout):
                self.asked.append(request)
                if self.down:
                    raise OSError("no route")
                return io.BytesIO(json.dumps({"data": [{"id": i} for i in GATEWAY]}).encode())

        for name, value in {"LIVE_MODELS": True, "LLM_BASE_URL": "https://gw.test/v1", "LLM_API_KEY": "secret", "DEFAULT_MODEL": "qwen4-35b-a3b",
                            "ALLOWED_MODELS": frozenset({"old"}), "_models_seen": [], "_models_until": 0.0}.items():
            patch = mock.patch.object(server, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        patch = mock.patch.object(server.urllib.request, "build_opener", lambda *_: Opener())
        patch.start()
        self.addCleanup(patch.stop)

    def test_offers_what_can_chat_with_the_default_first(self):
        self.assertEqual(server.available_models(), ["qwen4-35b-a3b", "qwen38-27b-fp8"])
        server.available_models()
        self.assertEqual(len(self.asked), 1)  # kept for a minute

    def test_a_model_that_is_gone_is_replaced(self):
        self.assertEqual(server.choose_model("qwen38-27b-fp8"), "qwen38-27b-fp8")
        self.assertEqual(server.choose_model("minimax-m27"), "qwen4-35b-a3b")

    def test_a_default_that_is_gone_too(self):
        with mock.patch.object(server, "DEFAULT_MODEL", "minimax-m27"):
            self.assertEqual(server.choose_model("minimax-m27"), "qwen38-27b-fp8")

    def test_gateway_down(self):
        self.down = True
        with self.assertLogs("voice-token", "ERROR"):
            self.assertEqual(server.available_models(), ["old"])  # nothing seen yet
        self.down = False
        server._models_until = 0.0
        server.available_models()
        self.down = True
        server._models_until = 0.0
        with self.assertLogs("voice-token", "ERROR"):
            self.assertEqual(server.choose_model("qwen38-27b-fp8"), "qwen38-27b-fp8")  # the last known list

    def test_static_list_as_before(self):
        with mock.patch.object(server, "LIVE_MODELS", False):
            self.assertEqual(server.choose_model("old"), "old")
            self.assertIsNone(server.choose_model("qwen38-27b-fp8"))
            self.assertEqual(self.asked, [])


if __name__ == "__main__":
    unittest.main()
