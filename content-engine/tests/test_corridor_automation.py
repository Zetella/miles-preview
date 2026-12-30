"""Exercise the corridor runner, real ledger and cache with offline provider doubles."""
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from miles_content import __main__ as engine
from miles_content import corridor_automation as automation, corridor_pilot as corridor, playable_pilot as pilot
from miles_content.budget import Budget, BudgetError
from miles_content.config import load_config
from miles_content.schema import text_sha256
from tests.test_corridor_pilot import candidate


class CorridorAutomationTests(unittest.TestCase):
    def setUp(self):
        stack = self.enterContext(contextlib.ExitStack())
        root = self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.folder = root / "state" / "corridor-i75"
        self.state = self.folder.parent
        self.route = {"city": "Test", "name": "Test", "points": [[-84, 32], [-84, 33]]}
        self.config = load_config()
        self.config["safety"]["allowPaidCalls"] = True
        places = [candidate(f"candidate-{n}", -84, 32 + n / 10) for n in range(1, 5)]
        for row in places:
            row["attributes"]["corridor"] = {"mile": corridor.locate(row["location"], self.route["points"])["mile"]}
        report = {"corridor": {"routeSha256": corridor.route_digest(self.route),
                               "distanceMiles": corridor.mileage(self.route["points"])[-1]},
                  "proposedPlaces": places}
        self.plan = corridor.make_plan(report)
        corridor.dump(self.folder / "discovery.json", report)
        corridor.dump(self.folder / "plan.json", self.plan)
        (root / "index.html").write_text("static")
        stack.enter_context(patch.object(corridor, "ROOT", root))
        stack.enter_context(patch.object(engine, "STATE", self.state))
        stack.enter_context(patch.object(automation, "load_config", return_value=self.config))
        stack.enter_context(patch.object(engine.legacy, "import_legacy", return_value={"places": []}))
        self.network = stack.enter_context(patch("urllib.request.urlopen", side_effect=AssertionError("offline tests")))
        stack.enter_context(patch.dict("os.environ", {"GEMINI_API_KEY": "local-only-key"}))
        self.confirm = stack.enter_context(patch("builtins.input", return_value="RUN"))
        self.output = stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        # Keep the real local writer and audio verification. The production HTML anchors have separate tests.
        stack.enter_context(patch.object(corridor, "render_corridor",
                                         side_effect=lambda source, rows, route: json.dumps(rows)))
        self.provider = Mock()
        self.provider.gcloud.side_effect = ["project-90aeff5c-ae37-49cf-878", "fake-token"] * 15
        self.provider.synthesize.return_value = b"ID3" + bytes(1300)
        self.load_audio = stack.enter_context(patch.object(pilot, "load_synthesizer", return_value=self.provider))
        self.text_calls = []
        self.component = stack.enter_context(patch.object(engine, "_gemini_components",
                                                           side_effect=self.components))
        self.fail_on = None
        self.imagine_contexts = []
        stack.enter_context(patch.object(engine.phase3a, "run_phase3a_for_place", side_effect=self.explore))
        stack.enter_context(patch.object(engine.phase3b, "run_phase3b_batch", side_effect=self.imagine))

    def components(self, config, *, request_scope, budget, **kwargs):
        self.scope, self.budget = request_scope, budget
        guard = SimpleNamespace(request_count=0, cache_hits=0, retries=0, recorded_micro=0)
        return {"client": None, "guard": guard, "models": {}, "budget": budget}

    def draft(self, pid, mode, accepted):
        self.text_calls.append((mode, pid))
        if self.fail_on == (mode, pid):
            raise RuntimeError("provider authentication failed")
        logical = f"fake:{mode}:{pid}"
        self.budget.reserve(logical, 5_000, background=False, logical_id=logical, scope=self.scope)
        self.budget.commit(logical, 5_000, checkpoint={"completed": True})
        text = f"A story for {mode} at {pid}."
        return {"id": logical, "placeId": pid, "title": pid, "experience": mode, "text": text,
                "textSha256": text_sha256(text), "publication": {"status": "draft"},
                "variant": {"worldId": "glasswater-marches", "generationMode": "live", "edition": "3c.2"},
                "editorial": {"accepted": accepted}, "validation": {"status": "auto_passed" if accepted else "flagged"}}

    def explore(self, place, config, **kwargs):
        self.assertTrue(config["editorial"]["active"])
        draft = self.draft(place["id"], "explore", place["id"] != "candidate-2")
        return SimpleNamespace(qualification={"explore": {"outcome": "accepted"}, "imagine": {"outcome": "accepted"}},
                               narrations=[draft], review_reasons=[], editorial_research={})

    def imagine(self, *, phase3a_report, world, resume_results, on_result, config, work_limit=None, **kwargs):
        self.assertTrue(config["editorial"]["active"])
        results = list(resume_results)
        planned = phase3a_report["results"]
        context = [row["placeId"] for row in planned]
        for row in planned[len(results):work_limit]:
            pid = row["placeId"]
            self.imagine_contexts.append((pid, context))
            draft = self.draft(pid, "imagine", pid != "candidate-2")
            world.setdefault("automationTestLore", {})[pid] = f"Lore for {pid}"
            results.append({"placeId": pid, "placeName": pid, "narrationRecord": draft, "resolution": "accepted"})
            on_result(results, world)
        return {"results": results}

    def run_corridor(self, *, live=True, cap="1", limit=None, batch=1):
        return automation.automate(self.folder, self.route, live=live, batch=batch,
                                   limit_per_mode=limit, max_spend_usd=cap)

    def test_free_preview_and_cancel_spend_nothing(self):
        self.config["safety"]["allowPaidCalls"] = False
        with patch.object(corridor, "FOLDER", self.folder), patch.object(corridor, "extract_route", return_value=self.route):
            self.assertEqual(corridor.main(["automate", "--limit-per-mode", "2", "--max-spend-usd", "1.50"]), 0)
        self.assertEqual(sorted(p.name for p in self.folder.iterdir()), ["discovery.json", "plan.json"])
        self.assertFalse((self.state / "budget.json").exists())
        self.assertIn('"newCandidatesSelected"', self.output.getvalue())
        with self.assertRaisesRegex(PermissionError, "disabled"):
            self.run_corridor()
        self.config["safety"]["allowPaidCalls"] = True
        self.confirm.return_value = "NO"
        with self.assertRaisesRegex(PermissionError, "Cancelled"):
            self.run_corridor()
        self.component.assert_not_called()
        self.load_audio.assert_not_called()
        self.network.assert_not_called()

    def test_existing_manual_batch_is_reused_and_approved_audio_runs_under_one_cap(self):
        with patch.object(engine, "load_config", return_value=self.config):
            args = corridor.corridor_args(self.folder, self.route, True, 1)
            prior_budget = Budget(self.state / "budget.json", self.config)
            engine._run_phase3c_pilot(args, budget=prior_budget)
        first = list(self.text_calls)
        prior_report = (self.folder / "live.json").read_bytes()
        prior_row = corridor.playable_rows(self.folder, self.route, allow_empty=True)[0]
        with patch.object(pilot, "load_synthesizer", return_value=self.provider), patch("builtins.input", return_value="GENERATE"):
            pilot.generate_audio([prior_row], self.config, prior_budget, self.state, self.provider, scope=corridor.AUDIO_SCOPE)
        self.provider.synthesize.reset_mock()
        self.confirm.reset_mock()

        self.assertEqual(self.run_corridor(limit=1), 0)
        self.assertEqual(len(self.text_calls), 4)
        self.assertEqual(self.text_calls[:2], first)
        self.assertTrue((self.folder / "reports" / (pilot.sha(prior_report) + ".json")).is_file())
        self.confirm.assert_called_once()
        self.assertEqual(self.run_corridor(), 0)
        self.assertEqual(len(self.text_calls), len(set(self.text_calls)))
        self.assertEqual(len(self.text_calls), 8)
        built = json.loads((self.root / "miles-i75-pilot.html").read_text())
        self.assertEqual(len(built), 6)
        self.assertEqual(self.provider.synthesize.call_count, 5)
        self.assertFalse(any(r["id"] == "candidate-2" for r in built))
        self.assertEqual(len(list((self.folder / "automation-runs").glob("*.json"))), 2)
        self.network.assert_not_called()

    def test_audio_shares_text_budget_and_resume_does_not_repeat_text(self):
        # One candidate per mode uses $0.010000 of the cap before either recording.
        self.assertEqual(self.run_corridor(cap="0.010000", limit=1), 1)
        self.assertEqual(len(self.text_calls), 2)
        self.provider.synthesize.assert_not_called()
        self.assertFalse((self.root / "miles-i75-pilot.html").exists())
        summary = pilot.read_json(next((self.folder / "automation-runs").glob("*.json")))
        self.assertEqual(summary["recordedMicroUsd"], 10_000)
        self.assertIn("run spending limit", summary["stopReason"])
        self.assertEqual(self.run_corridor(limit=0), 0)
        self.assertEqual(len(self.text_calls), 2)
        self.assertEqual(self.provider.synthesize.call_count, 2)
        self.assertTrue((self.root / "miles-i75-pilot.html").exists())

    def test_serious_error_stops_and_earlier_work_resumes_from_checkpoint(self):
        self.fail_on = ("imagine", self.plan["candidateOrder"]["imagine"][1])
        self.assertEqual(self.run_corridor(batch=3), 1)
        self.provider.synthesize.assert_not_called()
        self.assertEqual(len(self.text_calls), 5)
        failed_context = self.imagine_contexts[-1]
        self.fail_on = None
        self.assertEqual(self.run_corridor(), 0)
        self.assertEqual(self.text_calls.count(self.text_calls[0]), 1)
        self.assertEqual(self.imagine_contexts[2], failed_context)
        report = pilot.read_json(self.folder / "live.json")
        self.assertEqual(report["corridorProgress"]["imagineCompleted"], 4)
        checkpoint = pilot.read_json(next((self.state / "phase3c-pilots").glob("*.json")))
        self.assertEqual(len(checkpoint["world"]["automationTestLore"]), 4)

    def test_audio_authentication_error_releases_reservation_and_stops(self):
        self.provider.synthesize.side_effect = HTTPError("https://example.invalid", 403, "denied", {}, None)
        self.assertEqual(self.run_corridor(limit=1), 1)
        self.provider.synthesize.assert_called_once()
        summary = pilot.read_json(next((self.folder / "automation-runs").glob("*.json")))
        self.assertIn("HTTP 403", summary["stopReason"])
        self.assertEqual(summary["recordedMicroUsd"], 10_000)
        self.provider.synthesize.side_effect = None
        self.assertEqual(self.run_corridor(limit=0), 0)
        self.assertEqual(len(self.text_calls), 2)

    def test_unknown_audio_billing_blocks_resume(self):
        self.provider.synthesize.side_effect = TimeoutError()
        self.assertEqual(self.run_corridor(limit=1), 1)
        self.provider.synthesize.assert_called_once()
        with self.assertRaisesRegex(BudgetError, "uncertain"):
            self.run_corridor(limit=0)
        self.provider.synthesize.assert_called_once()

    def test_run_reservations_also_enforce_daily_and_monthly_caps(self):
        budget = Budget(self.state / "budget.json", self.config, run_id="example", run_cap_micro=20_000_000)
        for n in range(4):
            budget.reserve(str(n), 500_000, background=False, scope="text")
            budget.commit(str(n), 500_000)
        with self.assertRaisesRegex(BudgetError, "daily"):
            budget.reserve("extra", 1, background=False)
        self.assertEqual(budget.run_totals(), (2_000_000, 0))
        budget.reserve("in-flight", 0, scope="text")
        with self.assertRaisesRegex(BudgetError, "unsettled"):
            budget.require_settled(["text"])
        budget.commit("in-flight", 0, uncertain=True)
        with self.assertRaisesRegex(BudgetError, "uncertain"):
            budget.require_settled(["text"])
        self.config["budget"]["monthlyCapUsd"] = 2
        with self.assertRaises(BudgetError):
            budget.reserve("next", 1, background=False)

    def test_large_preview_references_only_verified_exported_audio(self):
        with patch.object(corridor, "MAX_EMBEDDED_BYTES", 100):
            self.assertEqual(self.run_corridor(limit=1), 0)
        rows = json.loads((self.root / "miles-i75-pilot.html").read_text())
        for row in rows:
            self.assertTrue(row["audio"].startswith(corridor.AUDIO_ASSETS + "/"))
            self.assertEqual((self.root / row["audio"]).read_bytes(), self.provider.synthesize.return_value)
