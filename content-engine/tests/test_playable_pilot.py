import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from miles_content import corridor_editorial as recovery, playable_pilot as p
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

    def test_approved_immersion_preview_and_audio_reuse(self):
        report, discovery, draft = fixture()
        body = "\n\nThe guild kept the road open."
        revised = "The lantern marked the ford." + body
        draft.update(id="creek-imagine", text="In this fictional version, the lantern marked the ford." + body)
        draft["textSha256"] = p.sha(draft["text"].encode())
        row = report["live"]["imagine"]["results"][0]
        row.update(placeName="Creek", fictionalInterpretation={"historyAndLore": "A guild built the ford."})
        clean = copy.deepcopy(row)
        clean["placeId"] = "wikidata-q2"
        clean["narrationRecord"].update(id="clean-imagine", placeId="wikidata-q2",
                                         text=revised, textSha256=p.sha(revised.encode()))
        report["live"]["imagine"]["results"].append(clean)
        discovery["proposedPlaces"].append({"id": "wikidata-q2", "name": "Ford", "location": [-85, 33]})
        original_rows = p.approved_stories(report, discovery)

        with tempfile.TemporaryDirectory() as tmp, patch("urllib.request.urlopen") as network:
            folder = Path(tmp)
            path = folder / "live.json"
            original = json.dumps(report)
            path.write_text(original)
            (folder / "checkpoint.json").write_text("checkpoint")
            budget = Budget(folder / "budget.json", load_config())
            audio = b"ID3" + bytes(1200)
            cache = p.cache_path(original_rows[0], folder)
            cache.parent.mkdir()
            for original_row in original_rows:
                p.cache_path(original_row, folder).write_bytes(audio)
                logical = p.logical_id(original_row)
                budget.reserve(logical, 1, background=False, logical_id=logical)
                budget.commit(logical, 1, checkpoint={"sha256": p.sha(audio)})
            ledger = (folder / "budget.json").read_bytes()

            action, = recovery.immersion_preview(report, path)["actions"]
            self.assertEqual(action["proposedOpening"], "The lantern marked the ford.")
            self.assertFalse(recovery.immersion_approval_path(path, draft["id"]).exists())
            with self.assertRaisesRegex(ValueError, "Preview checksum"):
                recovery.approve_immersion(report, path, draft["id"], None, "stale")
            for _ in range(2):
                recovery.approve_immersion(report, path, draft["id"], None, action["proposedTextSha256"])
            overlay = recovery.apply_immersion(p.read_json(path), path)
            corrected_rows = p.approved_stories(overlay, discovery)
            self.assertEqual(corrected_rows[0], {**original_rows[0], "text": revised})
            self.assertEqual(corrected_rows[1], original_rows[1])
            self.assertEqual(overlay["live"]["imagine"]["results"][0]["fictionalInterpretation"],
                             row["fictionalInterpretation"])
            self.assertNotEqual(p.logical_id(corrected_rows[0]), p.logical_id(original_rows[0]))
            self.assertEqual(p.checked_audio(original_rows[0], budget, folder), audio)
            self.assertEqual(p.checked_audio(corrected_rows[0], budget, folder), audio)  # exact corrected text was cached
            self.assertEqual(p.checked_audio(corrected_rows[1], budget, folder), audio)
            self.assertEqual((folder / "budget.json").read_bytes(), ledger)
            self.assertEqual((folder / "checkpoint.json").read_text(), "checkpoint")
            self.assertEqual(path.read_text(), original)
            network.assert_not_called()
            stale = p.read_json(path)
            stale_draft = stale["live"]["imagine"]["results"][0]["narrationRecord"]
            stale_draft["text"] += " Safely."
            stale_draft["textSha256"] = p.sha(stale_draft["text"].encode())
            with self.assertRaisesRegex(ValueError, "source narration"):
                recovery.apply_immersion(stale, path)

    def test_immersion_refuses_to_rewrite_the_story_body(self):
        report, _, draft = fixture()
        row = report["live"]["imagine"]["results"][0]
        draft["text"] = "The ferryman took his lantern. Here we reimagine the ford."
        draft["textSha256"] = p.sha(draft["text"].encode())
        with self.assertRaisesRegex(ValueError, "after the opening"):
            recovery.immersion_candidate(row, draft, "The ferryman lit his lantern.")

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
