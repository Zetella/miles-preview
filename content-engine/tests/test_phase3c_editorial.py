"""Offline editorial pilot tests; no external API calls or paid generation."""
import copy
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from miles_content import corridor_editorial, editorial, phase3a, phase3b, jobs
from miles_content.phase3c_provider import GeminiImagineProvider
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

    def test_quality_repairs_imagine_opening_without_paid_regeneration(self):
        expected = ("The ferryman delivered a letter before supper. "
                    "The baker read it aloud, and by midnight everyone knew about the missing pear tree.")
        provider = mock.Mock()
        provider.generate.return_value = {"text": "In our story, " + expected[0].lower() + expected[1:]}
        provider.review_draft.return_value = {"accepted": True, "issues": []}
        result, quality = editorial.generate_reviewed(provider, {"variant": "short"}, "imagine", load_config())
        self.assertEqual(result["text"], expected)
        self.assertTrue(quality["accepted"])
        self.assertEqual(quality["revision"], "removed_stock_opening")
        self.assertIn("formulaic_opening", quality["attempts"][0]["issues"])
        provider.generate.assert_called_once()
        provider.review_draft.assert_called_once()

    def test_independent_reviewer_flags_uncertainty_without_regenerating(self):
        config = load_config()
        facts = research_packet()["facts"]
        payload = {"text": "A mill gave this town its early purpose. Several families founded the community in 1840, and local trade grew when the railroad opened in 1880.",
                   "claims": [{"claimId": f["claimId"], "claimKey": f["claimKey"], "evidenceType": "documented"} for f in facts]}
        provider = mock.Mock()
        provider.generate.return_value = payload
        provider.review_draft.return_value = {"accepted": False, "issues": ["unsupported implication"]}
        _, quality = editorial.generate_reviewed(provider, {"duration": "short", "selectedFacts": facts}, "explore", config)
        self.assertFalse(quality["accepted"])
        provider.review_draft.assert_called_once()
        provider.generate.assert_called_once()

    def test_unsupported_numbers_and_ids_are_rejected(self):
        facts = research_packet()["facts"]
        result = editorial.check_draft({"text":"A mill began this town in 9999, and a railroad eventually changed it forever with a market and a station at every street.",
                                        "claims":[{"claimId":"fake"}]}, {"duration":"short","selectedFacts":facts}, "explore")
        self.assertIn("unsupported_numeric_detail", result["issues"])
        self.assertIn("unsupported_claim_reference", result["issues"])

    def test_imagine_repetition_framing_and_instructions(self):
        prior = ["In the realm the warding bells ring over the glimmer road",
                 "In other tales the warding bells mark the glimmer road"]
        result = editorial.check_draft({"text":"Keep your eyes on the warding bells near the glimmer road. You can hear them, and you should toss your coins into the waters."},
                                        {"variant":"standard", "editorialContext":editorial.recent_context(prior)}, "imagine")
        self.assertNotIn("fictional_framing_missing", result["issues"])
        self.assertIn("unverified_sensory_or_real_world_instruction", result["issues"])
        self.assertIn("repetitive_regional_vocabulary", result["issues"])
        self.assertNotEqual(editorial.theme_for(0), editorial.theme_for(1))

    def test_immersive_imagine_passes_deterministic_and_provider_review(self):
        scene = (
            "Mara found a brass key under the oldest bridge plank. She took it to the baker, "
            "who laughed and opened the cupboard where the village had hidden its festival recipes."
        )
        guard = mock.Mock(gemini={"models": {"assessment": "mock"}})
        guard.run_paid_json.side_effect = [{"text": scene}, {"accepted": True, "issues": []}]
        provider = GeminiImagineProvider(client=None, guard=guard, world_model="mock",
                                         narration_model="mock", consistency_model="mock")
        request = {"editorial": True, "variant": "short", "place": PLACE,
                   "world": {"id": "example-world"}, "interpretation": {}}
        draft, quality = editorial.generate_reviewed(provider, request, "imagine", load_config())
        self.assertEqual(draft["text"], scene)
        self.assertTrue(quality["accepted"])
        self.assertEqual(guard.run_paid_json.call_count, 2)
        self.assertIn("without disclaimers", guard.run_paid_json.call_args.kwargs["prompt"])
        for lead in ("In our story", "In this imagined world", "According to the lore here"):
            quality = editorial.check_draft({"text": lead + ", " + scene}, request, "imagine")
            self.assertIn("formulaic_opening", quality["issues"])

    def test_explore_flags_cutoffs_and_unsupported_calendar_dates(self):
        facts = research_packet()["facts"]
        claims = [dict(fact) for fact in facts]
        facts[0]["statement"] = "The mill was founded by Henry A."
        request = {"duration": "standard", "selectedFacts": facts}
        text = ("The mill was founded by Henry A. The railroad opened on May 18, 1880. "
                "With the railroad came a new market, and")
        issues = editorial.check_draft({"text": text, "claims": claims}, request, "explore")["issues"]
        self.assertTrue({"incomplete_person_name", "truncated_evidence", "unsupported_date",
                         "unfinished_sentence"}.issubset(issues))

    def test_reassessment_preserves_reports_and_paid_retry_requires_authorization(self):
        draft = {"id": "test:imagine", "experience": "imagine",
                 "variant": {"depth": "short", "perspective": "traveler"},
                 "validation": {"status": "flagged"}, "publication": {"status": "draft"},
                 "text": ("Mara rang the supper bell and set a place for the ferryman. "
                          "He brought the village its first letter in a month, along with a bag of pears."),
                 "editorial": {"issues": ["fictional_framing_missing"]}}
        row = {"placeId": "test", "placeName": "Test", "fictionalInterpretation": {}, "narrationRecord": draft}
        report = {"live": {"explore": [], "imagine": {"results": [row]}}}
        original = copy.deepcopy(report)
        result = corridor_editorial.reassess(report)["results"][0]
        self.assertTrue(result["offlineEditorialCheck"]["accepted"])
        self.assertTrue(result["requiresReview"])
        self.assertEqual(report, original)
        with self.assertRaises(PermissionError):
            corridor_editorial.regenerate(report, draft["id"])
        draft["validation"]["status"] = "auto_passed"
        with self.assertRaises(ValueError):
            corridor_editorial.regenerate(report, draft["id"], authorized=True)

    def test_targeted_regeneration_only_requests_the_selected_draft(self):
        research = research_packet()
        draft = {"id": "test:explore", "experience": "explore", "textSha256": "original",
                 "variant": {"depth": "short"}, "validation": {"status": "flagged"},
                 "publication": {"status": "draft"}, "text": "An interrupted draft"}
        row = {"placeId": PLACE["id"], "placeName": PLACE["name"], "editorialResearch": research,
               "narrationRecords": [draft, {**draft, "id": "another:explore"}]}
        report = {"live": {"explore": [row], "imagine": {"results": []}}}
        snapshot = copy.deepcopy(report)
        config = load_config()
        config["safety"]["allowPaidCalls"] = True
        replacement = {"text": "A completed replacement.", "claims": []}
        with mock.patch.object(corridor_editorial, "load_config", return_value=config), \
             mock.patch("miles_content.__main__._gemini_components",
                        return_value={"client": None, "guard": mock.Mock(), "models": {}}), \
             mock.patch.object(editorial, "generate_reviewed", return_value=(replacement, {"accepted": True})) as generate:
            result = corridor_editorial.regenerate(report, draft["id"], authorized=True)
        generate.assert_called_once()
        self.assertEqual(result["replacesNarrationId"], draft["id"])
        self.assertTrue(result["requiresReview"])
        self.assertEqual(report, snapshot)

    def test_corridor_recovery_overlay_preserves_originals(self):
        from miles_content.schema import text_sha256

        scene = ("The ferryman delivered a letter before supper. "
                 "The baker read it aloud, and by midnight everyone knew about the missing pear tree.")
        def row(narration_id, text):
            return {"placeId": PLACE["id"], "placeName": PLACE["name"], "fictionalInterpretation": {},
                    "narrationRecord": {"id": narration_id, "experience": "imagine", "text": text,
                        "textSha256": text_sha256(text), "variant": {"depth": "short", "perspective": "traveler"},
                        "validation": {"status": "flagged"}, "publication": {"status": "draft"}}}

        approved_id = corridor_editorial.APPROVED_IMAGINE
        revised_id = sorted(corridor_editorial.OPENING_ONLY)[0]
        wrapped = "In our story, " + scene[0].lower() + scene[1:]
        report = {"live": {"explore": [], "imagine": {"results": [row(approved_id, scene), row(revised_id, wrapped)]}}}
        original = copy.deepcopy(report)
        with tempfile.TemporaryDirectory() as tmp, mock.patch("urllib.request.urlopen") as network:
            folder = Path(tmp)
            preview = corridor_editorial.recovery_preview(report, folder, load_config())
            self.assertEqual(len(preview["actions"]), 2)
            self.assertTrue(all(item["textEstimateUsd"] == 0 for item in preview["actions"]))
            self.assertEqual(list(folder.iterdir()), [])
            corridor_editorial.approve_recovery(report, folder, approved_id, None)
            corridor_editorial.approve_recovery(report, folder, revised_id, None)
            overlay = corridor_editorial.apply_recovery(copy.deepcopy(report), folder)
            network.assert_not_called()
        self.assertEqual(report, original)
        records = [draft for _, draft in corridor_editorial.drafts(overlay)]
        self.assertEqual([draft["text"] for draft in records], [scene, scene])
        self.assertTrue(all(draft["validation"]["status"] == "human_approved" for draft in records))
        self.assertEqual(records[0]["textSha256"], text_sha256(scene))

    def test_immersion_phrases_are_detected_and_only_detachable_openings_are_removed(self):
        body = "The ferryman knows every bend in the river. The bakers send him a pear tart every autumn."
        request = {"variant": "short"}
        for prefix in ("In this imagined world", "In our story", "In this fantasy setting",
                       "In this fictional version", "Here we reimagine", "Imagine a place"):
            with self.subTest(prefix=prefix):
                wrapped = prefix + ", " + body
                self.assertIn("formulaic_opening", editorial.check_draft({"text": wrapped}, request, "imagine")["issues"])
                if prefix in ("Here we reimagine", "Imagine a place"):
                    self.assertEqual(editorial.trim_imagine_opening(wrapped), wrapped)
                else:
                    self.assertEqual(editorial.trim_imagine_opening(wrapped), body)
                self.assertIn("immersion_breaking_framing", editorial.check_draft(
                    {"text": body + " " + wrapped}, request, "imagine")["issues"])

    def test_approved_imagine_immersion_overlay_only_changes_targeted_audio_key(self):
        from miles_content.playable_pilot import logical_id
        from miles_content.schema import text_sha256

        scene = ("The ferryman delivered a letter before supper. "
                 "The baker read it aloud, and by midnight everyone knew about the missing pear tree.")
        wrapped = "In this fantasy setting, " + scene
        def row(narration_id, text, mode):
            return {"placeId": PLACE["id"], "placeName": PLACE["name"], "location": PLACE["location"],
                    "fictionalInterpretation": {"historyAndLore": "The village keeps a pear orchard."},
                    "narrationRecord": {"id": narration_id, "experience": mode, "text": text,
                        "textSha256": text_sha256(text), "variant": {"depth": "short", "perspective": "traveler"},
                        "validation": {"status": "auto_passed"}, "publication": {"status": "draft"}}}

        target = row("prior-imagine", wrapped, "imagine")
        clean = row("clean-imagine", scene, "imagine")
        explore = row("explore", wrapped, "explore")
        explore["narrationRecords"] = [explore.pop("narrationRecord")]
        report = {"live": {"explore": [explore], "imagine": {"results": [target, clean]}}}
        snapshot = copy.deepcopy(report)
        with tempfile.TemporaryDirectory() as tmp, mock.patch("urllib.request.urlopen") as network:
            folder = Path(tmp)
            preview = corridor_editorial.recovery_preview(report, folder, load_config())
            self.assertEqual([item["narrationId"] for item in preview["actions"]], ["prior-imagine"])
            self.assertTrue(preview["actions"][0]["audioCacheKeyChanges"])
            self.assertEqual(list(folder.iterdir()), [])
            corridor_editorial.approve_recovery(report, folder, "prior-imagine", None)
            updated = corridor_editorial.apply_recovery(copy.deepcopy(report), folder)
            network.assert_not_called()
        recovered, untouched = updated["live"]["imagine"]["results"]
        self.assertEqual(report, snapshot)
        self.assertEqual(recovered["location"], target["location"])
        self.assertEqual(recovered["placeId"], target["placeId"])
        self.assertEqual(recovered["fictionalInterpretation"], target["fictionalInterpretation"])
        self.assertEqual(recovered["narrationRecord"]["text"], scene)
        self.assertNotEqual(logical_id(recovered["narrationRecord"]), logical_id(target["narrationRecord"]))
        self.assertEqual(untouched, clean)
        self.assertEqual(updated["live"]["explore"], [explore])

    def test_cordele_recovery_preview_holds_factual_draft(self):
        draft = {"id": corridor_editorial.FACTUAL_HOLD, "experience": "explore",
                 "validation": {"status": "flagged"}, "publication": {"status": "draft"}}
        report = {"live": {"explore": [{"placeName": "Cordele", "narrationRecords": [draft]}],
                           "imagine": {"results": []}}}
        with tempfile.TemporaryDirectory() as tmp:
            preview = corridor_editorial.recovery_preview(report, Path(tmp), load_config())
        self.assertEqual(preview["actions"][0]["action"], "hold_for_factual_verification")
        self.assertEqual(preview["audioEstimateUsdIfAllProposedRecordingsMissing"], 0)
        with self.assertRaisesRegex(ValueError, "specific recovery action"):
            corridor_editorial.regenerate(report, draft["id"], authorized=True)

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
