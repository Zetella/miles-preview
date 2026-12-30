"""Offline evidence, geographic registry, retry and coverage regressions."""
import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from miles_content import corridor_coverage as coverage, corridor_pilot as corridor, editorial, phase3a
from miles_content.story_research import RegionalStorySource, _fact
from tests.test_corridor_pilot import candidate


PLACE = candidate("bridge", -83.7, 32.5)
REFERENCE = {"type": "wikipedia", "url": "https://en.wikipedia.org/w/index.php?oldid=123",
             "attribution": "Wikipedia contributors", "ref": "Mills@123", "license": "CC BY-SA 4.0"}


def packet(*statements, scope="place"):
    return {"references": [REFERENCE], "facts": [_fact(PLACE, 0, text, f"fact:{i}", scope)
                                                for i, text in enumerate(statements)], "errors": []}


class CoverageTests(unittest.TestCase):
    def test_one_credible_detail_qualifies_but_still_requires_a_supported_claim(self):
        evidence = packet("The mill race supplied several workshops along the bank.")
        refined = phase3a.coverage_research(PLACE, evidence, None, deepen=False)
        self.assertEqual(refined["sufficiencyStatus"], "ok")
        fact = refined["facts"][0]
        draft = {"text": ("The mill race supplied several workshops along the bank. "
                          "A narrow channel, then, was part of what made the work of those shops possible."),
                 "claims": [fact]}
        request = {"duration": "short", "coverage": True, "selectedFacts": [fact]}
        self.assertTrue(editorial.check_draft(draft, request, "explore")["accepted"])
        self.assertIn("unsupported_claim_reference", editorial.check_draft(
            {**draft, "claims": [{**fact, "claimId": "invented"}]}, request, "explore")["issues"])
        risky = {**draft, "text": draft["text"] + " The water was safe to drink."}
        self.assertIn("consequential_claim_requires_review", editorial.check_draft(risky, request, "explore")["issues"])
        untrusted = {**evidence, "references": [{**REFERENCE, "url": "http://example.invalid"}]}
        self.assertEqual(phase3a.coverage_research(PLACE, untrusted, None, deepen=False)["sufficiencyStatus"],
                         "insufficient_evidence")

    def test_consequential_claims_are_withheld_and_legend_is_labeled(self):
        evidence = packet("The local spring is safe to drink because the water contains no bacteria.")
        self.assertEqual(phase3a.coverage_research(PLACE, evidence, None, deepen=False)["sufficiencyStatus"],
                         "manual_review")
        evidence = packet("According to local legend, a whistle foretells heavy rain in the valley.",
                          "A narrow mill race once supplied several workshops along the bank.")
        facts = phase3a.coverage_research(PLACE, evidence, None, deepen=False)["facts"]
        self.assertEqual({f["evidenceType"] for f in facts}, {"documented", "folklore"})
        result = phase3a.validate_narration({"text": "A whistle tells when it rains.", "claims": facts},
                                           {"facts": facts})
        self.assertIn("folklore-not-labeled", result["checks"])

    def test_deeper_research_stays_regional_and_requires_coordinate_identity(self):
        def fetch(endpoint, **query):
            if query.get("list") == "geosearch":
                return {"query": {"geosearch": [{"title": "River Basin", "dist": 500},
                                                {"title": "Wrong Forest", "dist": 800}]}}
            title = query["titles"]
            return {"query": {"pages": [{"title": title, "lastrevid": 123,
                                         "coordinates": [{"lon": -83.7 if title == "River Basin" else -90,
                                                          "lat": 32.5}],
                                         "extract": "The river feeds several wetlands across the coastal plain."}]}}
        research = RegionalStorySource(fetch=fetch).collect(PLACE)
        self.assertEqual(len(research["references"]), 1)
        self.assertEqual(research["facts"][0]["storyScope"], "regional_context")
        with patch.object(phase3a, "run_research", return_value=research) as deeper:
            refined = phase3a.coverage_research(PLACE, packet(), None)
        deeper.assert_called_once()
        self.assertEqual((refined["sufficiencyStatus"], refined["storyScope"]), ("ok", "regional_context"))

    def test_shared_plan_and_renderer_preserve_canonical_coordinates(self):
        route = {"city": "Test", "name": "Test", "points": [[-83.7, 32], [-83.7, 33]]}
        place = copy.deepcopy(PLACE)
        place["attributes"]["corridor"] = {"mile": 34}
        plan = corridor.make_plan({"corridor": {"distanceMiles": 68}, "proposedPlaces": [place]})
        self.assertEqual(plan["candidateOrder"], {"explore": ["bridge"], "imagine": ["bridge"]})
        row = dict(id=place["id"], location=place["location"], experience="explore")
        source = (corridor.ROOT / "index.html").read_text()
        with self.assertRaisesRegex(ValueError, "Conflicting coordinates"):
            corridor.render_corridor(source, [row, {**row, "experience": "imagine", "location": [-83.8, 32.5]}], route)

    def test_retry_is_a_source_bound_overlay_for_rejected_rows_only(self):
        row = {"placeId": "bridge", "placeName": "Bridge", "exploreOutcome": "rejected", "narrationRecords": []}
        original = {"live": {"explore": [row], "imagine": {"results": []}}}
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            corridor.dump(folder / "live.json", original)
            path = folder / "explore-retries" / (coverage.row_key(row) + ".json")
            draft = {"editorial": {"accepted": True}, "validation": {"status": "auto_passed"},
                     "storyScope": "regional_context"}
            corridor.dump(path, {"placeId": "bridge", "originalRowSha256": coverage.row_key(row),
                                 "narrationRecords": [draft]})
            overlay = coverage.apply_retries(copy.deepcopy(original), folder)
            self.assertEqual(overlay["live"]["explore"][0]["narrationRecords"], [draft])
            self.assertEqual(json.loads((folder / "live.json").read_text()), original)
            approved = {**row, "exploreOutcome": "accepted", "narrationRecords": [draft]}
            self.assertFalse(coverage.eligible(approved))

    def test_regional_library_adds_no_collectible_and_preserves_premium_reuse(self):
        source = (corridor.ROOT / "index.html").read_text()
        library = coverage.library_rows(source, 385)
        self.assertGreaterEqual(len(library), 40)
        self.assertTrue(all(r["regional"] and "location" not in r for r in library))
        self.assertTrue(all(not editorial.has_imagine_framing(r["text"]) for r in library))
        mock_route = {"points": [[-83.7, 32], [-83.7, 33]]}
        report = corridor.coverage(mock_route, coverage.library_rows(source, 69))
        self.assertEqual(report["imagine"]["physicalMarkers"], 0)
        self.assertGreater(report["imagine"]["regionalStories"], 0)
