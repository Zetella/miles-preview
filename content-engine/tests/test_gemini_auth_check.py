import io
import json
import os
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch
from urllib.error import HTTPError

from miles_content.__main__ import main


class GeminiAuthCheckTests(unittest.TestCase):
    def setUp(self):
        self.key = "fake-primary-key"
        self.config = {"phase3c": {"gemini": {
            "apiBaseUrl": "https://example.invalid/v1beta/",
            "models": {"assessment": "test-flash"},
        }}}
        self.output = io.StringIO()
        self.addCleanup(patch.stopall)
        patch("miles_content.__main__.load_config", return_value=self.config).start()
        self.budget = patch("miles_content.__main__.Budget").start()
        self.network = patch("urllib.request.urlopen").start()

    def run_check(self, **env):
        with patch.dict(os.environ, env, clear=True), redirect_stdout(self.output), redirect_stderr(self.output):
            result = main(["gemini-auth-check"])
        self.assertNotIn(self.key, self.output.getvalue())
        self.budget.assert_not_called()
        return result

    def test_metadata_only_with_engine_key_and_endpoint(self):
        def metadata(request, **kwargs):
            self.assertEqual(request.get_method(), "GET")
            self.assertIsNone(request.data)
            self.assertEqual(request.get_header("X-goog-api-key"), self.key)
            self.assertNotIn(self.key, request.full_url)
            response = {"models": []} if request.full_url.endswith("/models") else {
                "supportedGenerationMethods": ["generateContent"],
            }
            return io.BytesIO(json.dumps(response).encode())

        self.network.side_effect = metadata
        self.assertEqual(self.run_check(GEMINI_API_KEY=self.key, GOOGLE_API_KEY="other-key"), 0)
        urls = [call.args[0].full_url for call in self.network.call_args_list]
        self.assertEqual(urls, [
            "https://example.invalid/v1beta/models",
            "https://example.invalid/v1beta/models/test-flash",
            "https://example.invalid/v1beta/models/gemini-2.5-pro",
        ])

    def test_missing_or_malformed_engine_key(self):
        self.assertEqual(self.run_check(GOOGLE_API_KEY="other-key"), 1)
        self.assertEqual(self.run_check(GEMINI_API_KEY=self.key + "\n"), 1)
        self.network.assert_not_called()

    def test_http_401_does_not_echo_details_or_retry(self):
        self.network.side_effect = HTTPError(self.key, 401, self.key, {}, None)
        self.assertEqual(self.run_check(GEMINI_API_KEY=self.key), 1)
        self.assertIn("HTTP 401", self.output.getvalue())
        self.network.assert_called_once()

    def test_model_without_generation_support_fails(self):
        self.network.side_effect = [
            io.BytesIO(b'{"models": []}'),
            io.BytesIO(b'{"supportedGenerationMethods": ["countTokens"]}'),
            io.BytesIO(b'{"supportedGenerationMethods": ["generateContent"]}'),
        ]
        self.assertEqual(self.run_check(GEMINI_API_KEY=self.key), 1)
        self.assertIn("does not advertise generateContent", self.output.getvalue())
