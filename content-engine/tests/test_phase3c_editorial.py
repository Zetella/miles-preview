"""Offline editorial pilot tests; no external API calls or paid generation."""
import copy
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from miles_content import editorial, phase3a, phase3b, jobs
from miles_content.config import load_config
from miles_content.story_research import StoryResearchSource, NPSStorySource, WIKI


PLACE = {"id": "example-district", "name": "Example Historic District",
         "location": [-84.0, 33.0], "attributes": {}, "sources": []}


def source_fixture(endpoint, **params):
    if params.get("list") == "geosearch":
        return {"query": {"geosearch": [
            {"title": "Example, Georgia", "dist": 100},
            {"title": "Different Place", "dist": 50}]}}
    if params.get("titles") == "Example Historic District":
        return {"query": {"pages": [{"missing": True}]}}
    if params.get("titles") == "Example, Georgia":
        return {"query": {"pages": [{"title": "Example, Georgia", "pageid": 123, "lastrevid": 456,
            "coordinates": [{"lat": 33.0, "lon": -84.001}],
            "extract": ("The town was founded in 1840 by several families who established a mill. "
                        "The railroad opened in 1880 and supported the growth of local trade.")}]}}
    raise AssertionError(f"Unexpected research query: {params}")


def research_packet():
    return StoryResearchSource(fetch=source_fixture).collect(PLACE)


class EditorialTests(unittest.TestCase):
    def test_locality_evidence_is_explicit_and_provenanced(self):
        result = research_packet()
        self.assertFalse(result["errors"])
        self.assertEqual(len(result["facts"]), 2)
        self.assertTrue(all(f["storyScope"] == "locality_context" for f in result["facts"]))
        self.assertEqual(result["references"][0]["url"], "https://en.wikipedia.org/w/index.php?oldid=456")
        self.assertEqual(len(editorial.concrete_facts(result)), 2)

    def test_wrong_geography_rejected(self):
        def wrong(endpoint, **params):
            result = source_fixture(endpoint, **params)
            if params.get("titles") == "Example, Georgia":
                result["query"]["pages"][0]["coordinates"] = [{"lat": 42, "lon": -84}]
            return result
        self.assertFalse(StoryResearchSource(fetch=wrong).collect(PLACE)["facts"])

    def test_qid_sitelink_and_referenced_structured_facts(self):
        place = copy.deepcopy(PLACE)
        place["sources"] = [{"type": "wikidata", "ref": "Q123"}]
        def fetch(endpoint, **params):
            if params.get("props") == "claims|sitelinks":
                return {"entities": {"Q123": {
                    "sitelinks": {"enwiki": {"title": "Example, Georgia"}},
                    "claims": {"P84": [{"id": "Q123$abc", "rank": "normal", "references": [{}],
                        "mainsnak": {"datavalue": {"value": {"id": "Q999"}}}}],
                        "P112": [{"rank": "normal", "mainsnak": {"datavalue": {"value": {"id": "Q888"}}}}]}}}}
            if params.get("props") == "labels":
                self.assertEqual(params["ids"], "Q999")
                return {"entities": {"Q999": {"labels": {"en": {"value": "A. Architect"}}}}}
            return source_fixture(endpoint, **params)
        pack = StoryResearchSource(fetch=fetch).collect(place)
        wd = [f for f in pack["facts"] if f["claimKey"].startswith("wikidata:")]
        self.assertEqual(len(wd), 1)
        self.assertIn("A. Architect", wd[0]["statement"])
        self.assertEqual(pack["references"][wd[0]["referenceIndexes"][0]]["type"], "wikidata")

    def test_registry_metadata_and_unreferenced_facts_cannot_qualify(self):
        pack = research_packet()
        bad = [{**pack["facts"][0], "statement": "Discovery category: historic site"},
               {**pack["facts"][0], "statement": "The district was listed on the National Register in 1980."},
               {**pack["facts"][0], "referenceIndexes": []},
               {**pack["facts"][0], "storyScope": None}]
        self.assertFalse(editorial.concrete_facts({**pack, "facts": bad}))

    def test_source_merge_remaps_reference_indexes(self):
        base = {"references": [{"type": "wikipedia", "ref": "a", "url": "a"}], "facts": []}
        extra = {"references": [{"type": "wikipedia", "ref": "b", "url": "b"}],
                 "facts": [{"claimId": "test", "referenceIndexes": [0]}]}
        merged = phase3a._merge_research_packets(base, extra)
        self.assertEqual(merged["facts"][0]["referenceIndexes"], [1])

    def test_nps_identity_match_and_no_secret_in_error(self):
        park = {"id":"park", "name":"Example National Park", "location":[-84,33]}
        row = {"fullName": park["name"], "longitude":"-84", "latitude":"33",
               "url":"https://www.nps.gov/test/index.htm", "parkCode":"test",
               "description":"The park preserves a mill that was built by early settlers in 1840."}
        packet = NPSStorySource("mock-only", fetch=lambda n: {"data":[row]}).collect(park)
        self.assertEqual(packet["references"][0]["type"], "nps")
        self.assertTrue(editorial.concrete_facts(packet))
        row["latitude"]="40"
        self.assertFalse(NPSStorySource("mock-only", fetch=lambda n: {"data":[row]}).collect(park)["facts"])
        def fail(name):
            raise RuntimeError("mock-only")
        self.assertNotIn("mock-only", str(NPSStorySource("mock-only", fetch=fail).collect(park)))

    def test_quality_retries_once_and_keeps_feedback(self):
        config = load_config()
        facts = research_packet()["facts"]
        claims = [{"claimId": f["claimId"], "claimKey": f["claimKey"], "evidenceType": "documented"} for f in facts]
        weak = {"text": "Passing through Example brings you into a designated historic district.", "claims": claims}
        good = {"text": "A mill gave this town its early purpose. Several families founded the community in 1840, and local trade grew when the railroad opened in 1880.", "claims": claims}
        provider = mock.Mock()
        provider.generate.side_effect = [weak, good]
        provider.review_draft.return_value = {"accepted": True, "issues": []}
        result, quality = editorial.generate_reviewed(provider, {"duration": "short", "selectedFacts": facts}, "explore", config)
        self.assertEqual(result, good)
        self.assertTrue(quality["accepted"])
        self.assertEqual(provider.generate.call_count, 2)
        self.assertIn("formulaic_opening", provider.generate.call_args.args[0]["editorialFeedback"])
        provider.review_draft.assert_called_once()

    def test_independent_reviewer_can_reject_both_attempts(self):
        config = load_config()
        facts = research_packet()["facts"]
        payload = {"text": "A mill gave this town its early purpose. Several families founded the community in 1840, and local trade grew when the railroad opened in 1880.",
                   "claims": [{"claimId": f["claimId"], "claimKey": f["claimKey"], "evidenceType": "documented"} for f in facts]}
        provider = mock.Mock()
        provider.generate.return_value = payload
        provider.review_draft.return_value = {"accepted": False, "issues": ["unsupported implication"]}
        _, quality = editorial.generate_reviewed(provider, {"duration": "short", "selectedFacts": facts}, "explore", config)
        self.assertFalse(quality["accepted"])
        self.assertEqual(provider.review_draft.call_count, 2)
        self.assertEqual(provider.generate.call_count, 2)

    def test_unsupported_numbers_and_ids_are_rejected(self):
        facts = research_packet()["facts"]
        result = editorial.check_draft({"text":"A mill began this town in 9999, and a railroad eventually changed it forever with a market and a station at every street.",
                                        "claims":[{"claimId":"fake"}]}, {"duration":"short","selectedFacts":facts}, "explore")
        self.assertIn("unsupported_numeric_detail", result["issues"])
        self.assertIn("unsupported_claim_reference", result["issues"])

    def test_imagine_repetition_and_instructions(self):
        prior = ["In the realm the warding bells ring over the glimmer road",
                 "In other tales the warding bells mark the glimmer road"]
        result = editorial.check_draft({"text":"Keep your eyes on the warding bells near the glimmer road. You can hear them, and you should toss your coins into the waters."},
                                        {"variant":"standard", "editorialContext":editorial.recent_context(prior)}, "imagine")
        self.assertIn("unverified_sensory_or_real_world_instruction", result["issues"])
        self.assertIn("repetitive_regional_vocabulary", result["issues"])
        self.assertNotEqual(editorial.theme_for(0), editorial.theme_for(1))

    def test_imagine_accepts_immersive_opening_and_flags_formulaic_framing(self):
        scene = (
            "The bridge keeper found a silver key under the last plank. By dusk she knew "
            "which lock it fit and why the river guild had been waiting."
        )
        request = {"variant": "short"}
        self.assertTrue(editorial.check_draft({"text": scene}, request, "imagine")["accepted"])
        for prefix in ("In our story", "In this imagined world", "Imagine a place"):
            with self.subTest(prefix=prefix):
                result = editorial.check_draft({"text": prefix + ". " + scene}, request, "imagine")
                self.assertIn("formulaic_opening", result["issues"])

    def test_thin_evidence_skips_all_paid_generation(self):
        config = load_config()
        config["editorial"]["active"] = True
        config["editorial"]["maxRevisions"] = 1
        source = mock.Mock(source_name="empty-story")
        source.collect.return_value = {"references":[], "facts":[], "errors":[]}
        provider = mock.Mock(paid=False)
        assessor = mock.Mock(paid=False)
        with tempfile.TemporaryDirectory() as tmp:
            result = phase3a.run_phase3a_for_place(PLACE, config=config, cache=phase3a.ResearchCache(Path(tmp)/"cache"),
                review_queue=phase3a.ReviewQueue(Path(tmp)/"queue.json"), provider=provider,
                assessment_provider=assessor, sources=[source])
        self.assertEqual(result.qualification["explore"]["outcome"], "rejected")
        self.assertFalse(result.narrations)
        provider.generate.assert_not_called()
        assessor.assess_batch.assert_not_called()

    def test_flagged_draft_cannot_queue_audio(self):
        config = load_config()
        lib = {"narrations":[{"id":"flagged", "text":"Not good", "variant":{"edition":"3c.2"},
                                "publication":{"status":"draft"}, "validation":{"status":"flagged"},
                                "editorial":{"accepted":False}}], "audio":[]}
        with tempfile.TemporaryDirectory() as tmp:
            store = jobs.JobStore(Path(tmp)/"jobs.json")
            result = jobs.plan_audio(lib, store, config, "gemini-algieba-v1")
            self.assertEqual(result["blockedEditorial"], 1)
            self.assertFalse(store.all())

    def test_imagine_rejected_consistency_does_not_update_canon(self):
        config = load_config()
        config["editorial"]["active"] = True
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            world = phase3b.WorldStore(root/"worlds").get_or_create("test-editorial")
            provider = phase3b.MockImagineNarrationProvider()
            provider.assess_consistency = mock.Mock(return_value={"isConsistent":False,"issues":[]})
            with mock.patch.object(provider, "generate") as generate:
                report = phase3b.run_phase3b_batch(phase3a_report={"results":[{"placeId":PLACE["id"],
                    "assessment":{"imagine":{"outcome":"accepted"}}}]}, world=world,
                    base_places={PLACE["id"]:PLACE}, interpretation_cache=phase3b.FictionInterpretationCache(root/"i"),
                    narration_cache=phase3b.ImagineNarrationCache(root/"n"), provider=provider, config=config)
            generate.assert_not_called()
            self.assertEqual(report["results"][0]["resolution"], "requires_manual_review")
            self.assertNotIn(PLACE["id"], world["memory"]["places"])

    def test_successful_explore_draft_retains_provenance(self):
        config = load_config()
        config["editorial"]["active"] = True
        source = StoryResearchSource(fetch=source_fixture)
        facts = research_packet()["facts"]
        provider = mock.Mock(paid=False, provider_id="fake-editor")
        provider.generate.return_value = {
            "text":"A mill gave this town its early purpose. Several families founded the community in 1840, and local trade grew when the railroad opened in 1880.",
            "claims":[{"claimId": f["claimId"], "claimKey": f["claimKey"], "evidenceType": "documented"}
                      for f in facts]}
        provider.review_draft.return_value = {"accepted": True, "issues": []}
        assessor = mock.Mock(paid=False, provider_id="fake-assess-3c2")
        assessor.assess_batch.return_value = [{"placeId":PLACE["id"],
            "explore":{"outcome":"accepted","confidence":0.9}, "imagine":{"outcome":"accepted","confidence":0.9}}]
        with tempfile.TemporaryDirectory() as tmp:
            result = phase3a.run_phase3a_for_place(PLACE, config=config, cache=phase3a.ResearchCache(Path(tmp)/"cache"),
                review_queue=phase3a.ReviewQueue(Path(tmp)/"queue.json"), provider=provider,
                assessment_provider=assessor, sources=[source])
        self.assertEqual(len(result.narrations), 1)
        narration = result.narrations[0]
        self.assertEqual(narration["variant"]["depth"], "short")
        self.assertEqual(narration["validation"]["status"], "auto_passed")
        self.assertEqual(narration["publication"]["status"], "draft")
        self.assertTrue(narration["editorial"]["accepted"])
        self.assertTrue(any(s.get("url","").endswith("oldid=456") for s in narration["sources"]))

    def test_editorial_preview_is_free_and_estimates_revision(self):
        import json
        from miles_content import __main__ as cli
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            a, d, out = root/"assessment.json", root/"discovery.json", root/"preview.json"
            a.write_text(json.dumps({"results":[{"placeId":PLACE["id"],"assessment":{
                "explore":{"outcome":"accepted"}, "imagine":{"outcome":"accepted"}}}]}))
            d.write_text(json.dumps({"proposedPlaces":[PLACE]}))
            with mock.patch("urllib.request.urlopen") as network, mock.patch("builtins.print"):
                self.assertEqual(cli.main(["phase3c-pilot", "--editorial", "--provider", "gemini",
                    "--phase3a-report",str(a),"--discovery-report",str(d),"--out",str(out)]), 0)
                network.assert_not_called()
            report=json.loads(out.read_text())
            self.assertEqual(report["phase"], "3c.2")
            self.assertEqual(report["mode"], "preview")
            self.assertIn("editorialReview", [r["task"] for r in report["costEstimate"]["lineItems"]])
