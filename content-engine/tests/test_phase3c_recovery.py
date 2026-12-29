"""Offline Gemini reliability tests. No network calls or paid generation."""
import io
import json
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from miles_content.budget import Budget, BudgetError
from miles_content.config import load_config
from miles_content.phase3c_provider import (
    GeminiStructuredClient, GeminiPaidGuard, GeminiResponseError, GeminiHTTPError, GeminiUsage,
)


class Response(io.BytesIO):
    def __enter__(self):
        return self
    def __exit__(self, *args):
        self.close()


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.config = load_config()
        self.config["safety"]["allowPaidCalls"] = True
        self.budget = Budget(Path(tmp.name) / "ledger.json", self.config)
        self.client = GeminiStructuredClient(api_key="test-only-key", api_base_url="https://example.invalid")
        self.schema = {"type": "OBJECT", "properties": {"text": {"type": "STRING"}}, "required": ["text"]}

    def guard(self):
        return GeminiPaidGuard(config=self.config, budget=self.budget,
                               authorize_paid_generation=True, stage_name="test")

    def call(self, guard=None):
        return (guard or self.guard()).run_paid_json(client=self.client, model="gemini-2.5-flash",
            prompt="draft", schema=self.schema, temperature=0.1, max_output_tokens=1000, request_key="test")

    def response(self, text='{"text":"hello"}', reason="STOP", usage=True):
        data = {"candidates": [{"finishReason": reason, "content": {"parts": [
            {"thought": True, "text": "not output"}, {"text": text}]}}]}
        if usage:
            data["usageMetadata"] = {"promptTokenCount": 20, "candidatesTokenCount": 10, "thoughtsTokenCount": 30}
        return Response(json.dumps(data).encode())

    def test_truncation_is_billed_and_retried_with_larger_limit(self):
        with mock.patch("urllib.request.urlopen", side_effect=[
            self.response('{"text":"incomplete', "MAX_TOKENS"), self.response()]) as request, mock.patch("time.sleep"):
            guard = self.guard()
            self.assertEqual(self.call(guard), {"text": "hello"})
            self.assertEqual(guard.retries, 1)
            first, second = [json.loads(c.args[0].data)["generationConfig"]["maxOutputTokens"] for c in request.call_args_list]
            self.assertEqual(second, 2 * first)
            self.assertNotIn("test-only-key", request.call_args.args[0].full_url)
        self.assertEqual(self.budget.status()["reservedMicroUsd"], 0)
        self.assertEqual(self.budget.status()["spentMicroUsd"], 2 * (20 * 1.5 + 40 * 7.5))
        with mock.patch("urllib.request.urlopen") as request:
            self.assertEqual(self.call(), {"text": "hello"})
            request.assert_not_called()

    def test_invalid_json_and_schema_never_checkpoint(self):
        with mock.patch("urllib.request.urlopen", side_effect=[self.response('{"text":'), self.response('{}')]), mock.patch("time.sleep"):
            with self.assertRaises(GeminiResponseError):
                self.call()
        entries = self.budget._read()["entries"]
        self.assertEqual(sum(e["type"] == "commit" for e in entries), 2)
        self.assertFalse(any("checkpoint" in e for e in entries))
        self.assertGreater(self.budget.status()["spentMicroUsd"], 0)

    def test_402_released_retry_after_funding(self):
        with mock.patch("urllib.request.urlopen", side_effect=urllib.error.HTTPError("url", 402, "billing", {}, None)):
            with self.assertRaises(GeminiHTTPError):
                self.call()
        self.assertEqual(self.budget.status()["spentMicroUsd"], 0)
        self.assertEqual(self.budget.status()["reservedMicroUsd"], 0)
        with mock.patch("urllib.request.urlopen", return_value=self.response()):
            self.assertEqual(self.call(), {"text": "hello"})
        entries = self.budget._read()["entries"]
        self.assertEqual(len({e["jobId"] for e in entries if e["type"] == "reserve"}), 2)
        self.assertEqual(len({e["logicalId"] for e in entries}), 1)

    def test_429_bounded_retry(self):
        error = urllib.error.HTTPError("url", 429, "rate", {}, None)
        with mock.patch("urllib.request.urlopen", side_effect=[error, self.response()]) as req, mock.patch("time.sleep"):
            self.call()
            self.assertEqual(req.call_count, 2)
        self.assertEqual(sum(e["type"] == "release" for e in self.budget._read()["entries"]), 1)

    def test_timeout_accounts_estimate_and_blocks_unsafe_retry(self):
        with mock.patch("urllib.request.urlopen", side_effect=TimeoutError):
            with self.assertRaises(RuntimeError):
                self.call()
        self.assertGreater(self.budget.status()["spentMicroUsd"], 0)
        self.assertTrue(self.budget._read()["entries"][-1]["uncertain"])
        with mock.patch("urllib.request.urlopen") as req:
            with self.assertRaisesRegex(BudgetError, "uncertain"):
                self.call()
            req.assert_not_called()

    def test_no_usage_records_estimate(self):
        with mock.patch("urllib.request.urlopen", return_value=self.response(usage=False)):
            self.call()
        self.assertTrue(self.budget._read()["entries"][-1]["estimated"])
        self.assertGreater(self.budget.status()["spentMicroUsd"], 0)

    def test_attempt_limit_persists_across_restart(self):
        self.config["phase3c"]["strictPilotLimits"]["maxTotalPaidRequests"] = 1
        with mock.patch("urllib.request.urlopen", side_effect=urllib.error.HTTPError("url", 402, "billing", {}, None)):
            with self.assertRaises(GeminiHTTPError):
                self.call()
        with mock.patch("urllib.request.urlopen") as req:
            with self.assertRaisesRegex(BudgetError, "request limit"):
                self.call()
            req.assert_not_called()

    def test_unsettled_attempt_blocks_duplicate(self):
        self.budget.reserve("a", 10, logical_id="logical", scope="test", max_requests=10)
        with self.assertRaisesRegex(BudgetError, "Unsettled"):
            self.budget.reserve("b", 10, logical_id="logical", scope="test", max_requests=10)
        self.assertEqual(self.budget.status()["reservedMicroUsd"], 10)

    def test_thinking_configuration_is_model_specific(self):
        client = GeminiStructuredClient(api_key="local-test", api_base_url="https://example.invalid",
                                       thinking_by_model={"gemini-3.8-flash": {"thinkingLevel": "LOW"}})
        with mock.patch("urllib.request.urlopen", return_value=self.response()) as req:
            client.generate_json(model="gemini-3.8-flash", prompt="draft", schema=self.schema)
            config = json.loads(req.call_args.args[0].data)["generationConfig"]
            self.assertEqual(config["thinkingConfig"], {"thinkingLevel": "LOW"})

    def test_imagine_resume_preserves_completed_result_and_world(self):
        from miles_content import phase3b
        import copy
        root = self.budget.path.parent
        world = phase3b.WorldStore(root / "worlds").get_or_create("resume-world")
        places = {p: {"id": p, "name": p, "location": [-84.1, 32.9], "attributes": {}}
                  for p in ("first", "second")}
        rows = [{"placeId": p, "assessment": {"explore": {"outcome": "accepted"},
                                              "imagine": {"outcome": "accepted"}}} for p in places]
        saved = {}
        def checkpoint(results, snapshot):
            saved.update(results=copy.deepcopy(results), world=copy.deepcopy(snapshot))
        provider = phase3b.MockImagineNarrationProvider()
        original = provider.generate
        def fail_second(req):
            if req["place"]["id"] == "second":
                raise RuntimeError("interrupted")
            return original(req)
        args = dict(phase3a_report={"results": rows}, base_places=places,
                    interpretation_cache=phase3b.FictionInterpretationCache(root / "interpretations"),
                    narration_cache=phase3b.ImagineNarrationCache(root / "narrations"),
                    provider=provider, config=self.config, on_result=checkpoint)
        with mock.patch.object(provider, "generate", side_effect=fail_second):
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                phase3b.run_phase3b_batch(world=world, **args)
        self.assertEqual(len(saved["results"]), 1)
        first = copy.deepcopy(saved["results"][0])
        with mock.patch.object(provider, "generate", wraps=original) as gen:
            report = phase3b.run_phase3b_batch(world=saved["world"], resume_results=saved["results"], **args)
            self.assertEqual(gen.call_count, 1)
            self.assertEqual(gen.call_args.args[0]["place"]["id"], "second")
        self.assertEqual(report["results"][0], first)
        self.assertEqual(len(report["results"]), 2)

    def test_pilot_resumes_completed_explore_places_without_paid_calls(self):
        from types import SimpleNamespace
        from miles_content import __main__ as cli
        root = self.budget.path.parent
        records = [{"id": p, "name": p} for p in ("first", "second")]
        rows = [{"placeId": p["id"], "assessment": {"explore": {"outcome": "accepted"},
                 "imagine": {"outcome": "rejected"}}} for p in records]
        a, d, output = root / "assessment.json", root / "discovery.json", root / "output.json"
        a.write_text(json.dumps({"results": rows}))
        d.write_text(json.dumps({"proposedPlaces": records}))
        args = SimpleNamespace(run_live=True, provider="gemini", authorize_paid_generation=True,
            phase3a_report=str(a), discovery_report=str(d), max_explore=5, max_imagine=5,
            world_id="pilot", world_name=None, world_archetype="custom", world_version=1,
            narrative_mode="standalone", root=root, out=str(output))
        result = SimpleNamespace(qualification={"explore":{"outcome":"accepted"}, "imagine":{"outcome":"rejected"}},
                                 narrations=[{"id": "example", "publication": {"status": "draft"}}], review_reasons=[])
        calls = []
        def fail_second(place, **kwargs):
            calls.append(place["id"])
            if place["id"] == "second":
                raise RuntimeError("interrupted")
            return result
        with mock.patch.object(cli, "STATE", root / "state"), mock.patch.object(cli, "load_config", return_value=self.config), \
             mock.patch.object(cli.legacy, "import_legacy", return_value={"places": []}), \
             mock.patch.dict("os.environ", {"GEMINI_API_KEY": "local-fake-only"}), \
             mock.patch("urllib.request.urlopen") as network, mock.patch("builtins.print"):
            with mock.patch.object(cli.phase3a, "run_phase3a_for_place", side_effect=fail_second):
                self.assertEqual(cli.cmd_phase3c_pilot(args), 1)
            self.assertEqual(calls, ["first", "second"])
            with mock.patch.object(cli.phase3a, "run_phase3a_for_place", return_value=result) as runner:
                self.assertIsNone(cli.cmd_phase3c_pilot(args))
                self.assertEqual(runner.call_count, 1)
                self.assertEqual(runner.call_args.args[0]["id"], "second")
            network.assert_not_called()
        self.assertEqual(len(json.loads(output.read_text())["live"]["explore"]), 2)
