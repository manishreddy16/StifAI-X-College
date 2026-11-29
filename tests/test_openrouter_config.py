from __future__ import annotations

import os
import unittest
from unittest import mock

from api import main, retrieval


class OpenRouterConfigurationTests(unittest.TestCase):
    def test_health_uses_valid_server_side_openrouter_configuration(self):
        configured = {
            "OPENROUTER_API_KEY": "test-key-not-real",
            "OPENROUTER_MODEL": "",
            "OPENROUTER_BASE_URL": "",
        }
        with mock.patch.dict(os.environ, configured, clear=False), \
             mock.patch.object(main, "get_index_status", return_value={
                 "index_ready": False,
                 "chunks_loaded": 0,
             }):
            health = main.health()
        self.assertTrue(health["llm_configured"])
        self.assertFalse(health["index_ready"])
        self.assertEqual(health["chunks_loaded"], 0)

    def test_missing_or_example_key_is_not_reported_as_configured(self):
        for key in ("", "your-openrouter-api-key"):
            with self.subTest(key_present=bool(key)), \
                 mock.patch.dict(os.environ, {
                     "OPENROUTER_API_KEY": key,
                     "OPENROUTER_MODEL": retrieval.DEFAULT_OPENROUTER_MODEL,
                     "OPENROUTER_BASE_URL": retrieval.DEFAULT_OPENROUTER_BASE_URL,
                 }, clear=False):
                self.assertFalse(retrieval.openrouter_is_configured())

    def test_invalid_non_https_base_url_is_not_configured(self):
        with mock.patch.dict(os.environ, {
            "OPENROUTER_API_KEY": "test-key-not-real",
            "OPENROUTER_BASE_URL": "http://api.example.test/v1",
        }, clear=False):
            self.assertFalse(retrieval.openrouter_is_configured())

    def test_chat_completions_uses_configured_openai_compatible_endpoint(self):
        response = mock.Mock()
        response.status_code = 200
        response.json.return_value = {
            "choices": [{
                "message": {"content": "The library source says this. [Source 1]"},
                "finish_reason": "stop",
            }],
        }
        response.raise_for_status.return_value = None
        evidence = [{
            "title": "Library",
            "url": "https://svce.edu.in/library",
            "text": "Library hours are published on this official page.",
            "verification_status": "VERIFIED",
        }]
        with mock.patch.dict(os.environ, {
            "OPENROUTER_API_KEY": "test-key-not-real",
            "OPENROUTER_MODEL": "test-compatible-model",
            "OPENROUTER_BASE_URL": "https://gateway.example.test/openai/v1/",
        }, clear=False), \
             mock.patch.object(retrieval.requests, "post", return_value=response) as post:
            answer = retrieval._generate_with_llm(
                "What does the library page say?",
                evidence,
            )

        self.assertEqual(answer, "The library source says this. [Source 1]")
        post.assert_called_once()
        args, kwargs = post.call_args
        self.assertEqual(args[0], "https://gateway.example.test/openai/v1/chat/completions")
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer test-key-not-real")
        self.assertEqual(kwargs["json"]["model"], "test-compatible-model")
        self.assertEqual(kwargs["json"]["max_tokens"], retrieval.LLM_MAX_OUTPUT_TOKENS)
        self.assertEqual(kwargs["timeout"], 45)

    def test_invalid_endpoint_fails_safely_without_network_request(self):
        evidence = [{
            "title": "Library",
            "url": "https://svce.edu.in/library",
            "text": "Library hours are published on this official page.",
            "verification_status": "VERIFIED",
        }]
        with mock.patch.dict(os.environ, {
            "OPENROUTER_API_KEY": "test-key-not-real",
            "OPENROUTER_BASE_URL": "http://api.example.test/v1",
        }, clear=False), \
             mock.patch.object(retrieval.requests, "post") as post:
            answer = retrieval._generate_with_llm("What are the library hours?", evidence)
        self.assertIsNone(answer)
        post.assert_not_called()


if __name__ == "__main__":
    unittest.main()
