import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from miles_content import playable_pilot as p
from miles_content.budget import Budget
from miles_content.config import load_config


def fixture():
    text = "An invented story in the Glasswater Marches."
    n = {"placeId": "wikidata-q1", "experience": "imagine", "title": "Glassford", "text": text,
         "textSha256": p.sha(text.encode()), "validation": {"status": "auto_passed"},
         "editorial": {"accepted": True}, "variant": {"edition": "3c.2", "generationMode": "live",
                                                        "worldId": "glasswater-marches"}}
    report = {"phase": "3c.2", "mode": "live", "provider": "gemini", "live": {"explore": [],
              "imagine": {"results": [{"placeId": "wikidata-q1", "narrationRecord": n}]}}}
    discover = {"proposedPlaces": [{"id": "wikidata-q1", "name": "Creek", "location": [-84.3, 32.9]}]}
    return report, discover, n


class PlayablePilotTests(unittest.TestCase):
    def test_accept_and_keep_coordinates(self):
        r, d, _ = fixture()
        rows = p.approved_stories(r, d)
        self.assertEqual(rows[0]["location"], [-84.3, 32.9])
        self.assertEqual(rows[0]["id"], "wikidata-q1")

    def test_block_flagged_mock_and_wrong_text(self):
        for change in ("flagged", "mock", "no_editorial", "checksum"):
            r, d, n = fixture()
            if change == "flagged": n["validation"]["status"] = "flagged"
            if change == "mock": n["variant"]["generationMode"] = "mock"
            if change == "no_editorial": n["editorial"]["accepted"] = False
            if change == "checksum": n["text"] += " changed"
            with self.assertRaises(ValueError):
                p.approved_stories(r, d)

    def test_reject_preview_or_wrong_world(self):
        r, d, n = fixture()
        r["mode"] = "preview"
        with self.assertRaises(ValueError):
            p.approved_stories(r, d)
        r["mode"] = "live"
        n["variant"]["worldId"] = "other"
        with self.assertRaises(ValueError):
            p.approved_stories(r, d)

    def test_render_real_app_preserves_original_and_escapes_payload(self):
        r, d, _ = fixture()
        rows = p.approved_stories(r, d)
        rows[0]["text"] = "</script><script>injected</script>"
        source = (p.ROOT / "index.html").read_text()
        output = p.render(source, rows)
        self.assertIn("miles.pilot.4a", output)
        self.assertIn("Test new ", output)
        self.assertIn("playPremiumChoices(matches,after,null)", output)
        self.assertIn("contentPilot:true", output)
        self.assertNotIn("</script><script>injected</script>", output)
        self.assertEqual(source, (p.ROOT / "index.html").read_text())
        with self.assertRaises(ValueError):
            p.render("<html></html>", rows)

    def test_audio_gate_and_cache_no_repeat_calls(self):
        r, d, _ = fixture()
        row = p.approved_stories(r, d)[0]
        config = load_config()
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            budget = Budget(state / "budget.json", config)
            class Fake:
                calls = 0
                def gcloud(self, *args):
                    return "project-90aeff5c-ae37-49cf-878" if args[0] == "config" else "test-token"
                def synthesize(self, *args):
                    self.calls += 1
                    return b"ID3" + b"x" * 1000
            provider = Fake()
            with self.assertRaises(PermissionError):
                p.generate_audio([row], config, budget, state, provider)
            config["safety"]["allowPaidCalls"] = True
            with patch("builtins.input", return_value="GENERATE"):
                p.generate_audio([row], config, budget, state, provider)
                p.generate_audio([row], config, budget, state, provider)
            self.assertEqual(provider.calls, 1)
            self.assertTrue(p.checked_audio(row, budget, state))
            self.assertGreater(budget.status()["spentMicroUsd"], 0)

    def test_audio_failure_retains_reservation_estimate_and_blocks_retry(self):
        r, d, _ = fixture()
        row = p.approved_stories(r, d)[0]
        config = load_config()
        config["safety"]["allowPaidCalls"] = True
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            budget = Budget(state / "budget.json", config)
            class Fake:
                calls = 0
                def gcloud(self, *args):
                    return "project-90aeff5c-ae37-49cf-878" if args[0] == "config" else "test-token"
                def synthesize(self, *args):
                    self.calls += 1
                    raise TimeoutError()
            provider = Fake()
            with patch("builtins.input", return_value="GENERATE"):
                with self.assertRaises(RuntimeError):
                    p.generate_audio([row], config, budget, state, provider)
                with self.assertRaises(Exception):
                    p.generate_audio([row], config, budget, state, provider)
            self.assertEqual(provider.calls, 1)
            self.assertGreater(budget.status()["spentMicroUsd"], 0)

if __name__ == "__main__":
    unittest.main()
