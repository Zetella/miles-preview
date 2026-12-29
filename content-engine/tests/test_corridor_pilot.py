"""Unpaid regression tests for the isolated corridor simulator."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from miles_content import corridor_pilot as c
from miles_content import __main__ as cli


def candidate(pid, longitude, latitude, target="A", category="historic_site",
              kind="collectible_marker"):
    return {"id": pid, "name": pid, "location": [longitude, latitude], "sources": [],
            "attributes": {"discovery": {"targetId": target, "category": category,
                "candidateKind": kind, "rankScore": .8}}}


class CorridorTests(unittest.TestCase):
    def test_exact_route_and_contiguous_sections(self):
        route = c.extract_route((c.ROOT/"index.html").read_text())
        self.assertGreater(len(route["points"]), 3000)
        self.assertGreater(c.mileage(route["points"])[-1], 350)
        sections = c.route_segments(route["points"])
        self.assertGreater(len(sections), 10)
        self.assertEqual(sections[0][0], route["points"][0])
        self.assertEqual(sections[-1][-1], route["points"][-1])
        for a, b in zip(sections, sections[1:]):
            self.assertEqual(a[-1], b[0])
        self.assertEqual(sections[0] + [p for s in sections[1:] for p in s[1:]], route["points"])

    def test_filter_coverage_and_keep_real_location(self):
        route = {"city":"test", "name":"test", "points":[[-84,32],[-84,33]]}
        a = candidate("nearby", -83.98, 32.5)
        b = candidate("physical", -84, 32.8)
        report = {"coverage":{"status":"incomplete_due_to_source_errors"}, "results":[
            {"targetId":"A","coverage":{"status":"complete","successfulSources":3}},
            {"targetId":"B","coverage":{"status":"incomplete_due_to_source_errors","successfulSources":1}},
            {"targetId":"C","coverage":{"status":"incomplete_due_to_source_errors","successfulSources":0}}],
            "proposedPlaces":[a,b,candidate("partial",-84,32.2,"B"),
                candidate("failed",-84,32.3,"C"), candidate("school",-84,32.1,category="ordinary_school"),
                candidate("far",-83.5,32.5)]}
        enriched = c.enrich_report(report,route)
        self.assertEqual([p["id"] for p in enriched["proposedPlaces"]],["nearby","physical"])
        p,q = enriched["proposedPlaces"]
        self.assertEqual(p["location"],a["location"])
        self.assertEqual(p["attributes"]["corridor"]["listenPoint"],[-84,32.5])
        self.assertTrue(p["attributes"]["corridor"]["regional"])
        self.assertFalse(q["attributes"]["corridor"]["regional"])
        self.assertEqual(enriched["coverage"],report["coverage"])
        partial = c.enrich_report(report,route,allow_partial=True)
        self.assertEqual([p["id"] for p in partial["proposedPlaces"]],["nearby","physical","partial"])
        self.assertNotIn("corridor",a["attributes"])

    def test_plan_round_robin_budget_preview(self):
        places=[]
        for i in range(25):
            p=candidate(f"place-{i}",-84,32)
            p["attributes"]["corridor"]={"mile":i*10+5}
            places.append(p)
        report={"corridor":{"distanceMiles":250},"proposedPlaces":places}
        plan=c.make_plan(report)
        for mode in ("explore","imagine"):
            order=plan["candidateOrder"][mode]
            self.assertEqual(len(order),len(set(order)))
            self.assertEqual({int(pid.split("-")[1])//5 for pid in order[:5]},set(range(5)))
        with tempfile.TemporaryDirectory() as temp:
            folder=Path(temp)
            c.dump(folder/"plan.json",plan)
            c.dump(folder/"discovery.json",report)
            with patch.object(cli, "_estimate_phase3c_pilot_cost", wraps=cli._estimate_phase3c_pilot_cost) as estimate:
                cli.main(["phase3c-pilot","--editorial","--corridor-batch","5","--max-explore","60",
                          "--max-imagine","60","--provider","gemini","--phase3a-report",str(folder/"plan.json"),
                          "--discovery-report",str(folder/"discovery.json"),"--out",str(folder/"preview.json")])
            self.assertEqual(estimate.call_args.kwargs["explore_count"],5)
            self.assertEqual(estimate.call_args.kwargs["imagine_count"],5)
            preview=json.loads((folder/"preview.json").read_text())
            self.assertEqual(preview["mode"],"preview")
            self.assertEqual(preview["selectedExplorePlaceIds"],plan["candidateOrder"]["explore"])

    def test_render_real_route_and_regional_passage(self):
        source=(c.ROOT/"index.html").read_text()
        route=c.extract_route(source)
        loc=route["points"][10]
        row={"id":"corridor-test-unique","name":"Test site","title":"Test story",
             "experience":"imagine","location":loc,"listenPoint":loc,"regional":True,
             "text":"Fiction test only.","categories":["nature"],"url":"","audio":"data:audio/mpeg;base64,AA=="}
        html=c.render_corridor(source,[row],route)
        self.assertIn("miles.pilot.4b",html)
        self.assertIn("marker:!pilot.regional",html)
        self.assertIn("!liveJourney&&!!route?.contentPilot",html)
        self.assertIn("const points="+json.dumps(route["points"],separators=(",",":")),html)
        self.assertIn("pilotCategories:r.categories",html)
        self.assertNotIn("miles.pilot.4b",source)
