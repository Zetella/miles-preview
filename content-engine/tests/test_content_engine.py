import copy
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from miles_content import discovery, jobs, legacy, phase3a, phase3b, publish, schema
from miles_content.audio_keys import GEMINI_PROFILE, NEURAL2_PROFILE, cache_key
from miles_content.budget import Budget, BudgetError, MICRO, usd_to_micro
from miles_content.config import load_config
from miles_content.interfaces import AudioPreference, DisabledProvider, PlaceQuery
from miles_content.library import Library
from miles_content.phase3c_provider import (
    GeminiExploreNarrationProvider,
    GeminiImagineProvider,
    GeminiPaidGuard,
    GeminiStoryAssessmentProvider,
    StructuredResponseError,
)

ROOT = Path(__file__).resolve().parents[2]
LIB = legacy.import_legacy(ROOT)


class ImportExportTests(unittest.TestCase):
    def test_imported_library_is_valid_and_audio_files_verify(self):
        self.assertEqual(schema.validate_library(LIB), [])
        self.assertEqual(legacy.verify_audio_files(ROOT, LIB), [])

    def test_stable_ids_and_legacy_site_roundtrip(self):
        html = (ROOT / "index.html").read_text(encoding="utf-8").split("\n")
        catalog = json.loads(next(l for l in html if l.startswith("const D="))[8:].rstrip(";"))
        self.assertEqual(legacy.export_sites(LIB), catalog["sites"])
        ids = {p["id"] for p in LIB["places"]}
        self.assertLessEqual({s["key"] for s in catalog["sites"]}, ids)
        self.assertIn("ga-mary", ids)

    def test_legacy_audio_files_regenerate_byte_for_byte(self):
        for profile, stems in (("neural2-d-v1", "index"), ("gemini-algieba-v1", "gemini-index")):
            for name, data in legacy.export_audio_index_files(LIB, profile).items():
                self.assertEqual((ROOT / "premium" / name).read_bytes(), data, name)
        manifest = json.loads((ROOT / "premium/explore-cloud-manifest.json").read_text("utf-8"))
        self.assertEqual(legacy.export_cloud_manifest(LIB), manifest)

    def test_cache_keys_match_existing_filenames(self):
        for relative, profile in legacy.LEGACY_INDEXES:
            for item in json.loads((ROOT / relative).read_text("utf-8"))["recordings"]:
                self.assertIn(cache_key(profile, item["text"]), item["file"])


class ValidationTests(unittest.TestCase):
    def test_checked_in_json_schema_matches_code(self):
        path = ROOT / "content-engine/schema/miles-content.v1.schema.json"
        self.assertEqual(json.loads(path.read_text("utf-8")), schema.json_schema())

    def test_rejects_bad_records(self):
        lib = copy.deepcopy(LIB)
        lib["narrations"][0]["text"] += " edited"           # checksum now stale
        lib["places"][0]["validation"]["status"] = "flagged"  # but still published
        lib["audio"][0]["sha256"] = "x"
        errors = " ".join(schema.validate_library(lib))
        self.assertIn("textSha256", errors)
        self.assertIn("published without passing validation", errors)
        self.assertIn("ready audio needs sha256", errors)

    def test_unknown_major_version_refused(self):
        lib = copy.deepcopy(LIB)
        lib["schemaVersion"] = "2.0.0"
        self.assertIn("unsupported", schema.validate_library(lib)[0])


class PublishTests(unittest.TestCase):
    def test_publish_roundtrip_withholds_unpublished_and_detects_tampering(self):
        lib = copy.deepcopy(LIB)
        lib["places"][0]["publication"]["status"] = "draft"
        hidden = lib["places"][0]["id"]
        with tempfile.TemporaryDirectory() as tmp:
            manifest = publish.publish(lib, tmp)
            loaded = publish.load_published(tmp)
            self.assertNotIn(hidden, {p["id"] for p in loaded["places"]})
            self.assertEqual(len(loaded["places"]), len(lib["places"]) - 1)
            self.assertEqual(publish.publish(lib, tmp), manifest)  # idempotent
            (Path(tmp) / manifest["shards"][0]["path"]).write_bytes(b"{}")
            with self.assertRaises(ValueError):
                publish.load_published(tmp)

    def test_library_reads_published_only_and_prefers_audio(self):
        library = Library(LIB)
        place = library.get_place("sta-fort")
        self.assertEqual(place["id"], "sta-fort")
        near = library.query_places(PlaceQuery(bbox=(-81.4, 29.8, -81.2, 29.95)))
        self.assertIn("sta-fort", [p["id"] for p in near])
        nid = next(n["id"] for n in library.narrations_for("sta-fort")
                   if library.resolve_audio(n["id"], AudioPreference()))
        self.assertEqual(library.resolve_audio(nid)["status"], "ready")
        self.assertIsNone(library.resolve_audio("sta-lions:original:0", AudioPreference()))


class BudgetTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.config = load_config()
        self.now = datetime(2027, 1, 10, tzinfo=timezone.utc)
        self.budget = Budget(Path(self.tmp.name) / "budget.json", self.config, lambda: self.now)

    def test_cap_is_enforced_across_reservations(self):
        cents = usd_to_micro(0.5)
        taken = 0
        for n in range(100):
            try:
                self.budget.reserve(f"j{n}", cents)
                taken += 1
            except BudgetError:
                break
        # daily cap ($2) is the first limit hit; nothing beyond it is ever reserved
        self.assertEqual(taken, 4)
        status = self.budget.status()
        self.assertLessEqual(status["reservedMicroUsd"], usd_to_micro(2))

    def test_monthly_cap_reserve_and_rollover(self):
        for day in range(1, 11):
            self.now = datetime(2027, 1, day, tzinfo=timezone.utc)
            for n in range(4):
                try:
                    self.budget.reserve(f"d{day}-{n}", usd_to_micro(0.5))
                    self.budget.commit(f"d{day}-{n}", usd_to_micro(0.5))
                except BudgetError:
                    pass
        status = self.budget.status()
        self.assertLessEqual(status["spentMicroUsd"], usd_to_micro(17))  # 20 minus 15% on-demand reserve
        self.assertGreaterEqual(status["spentMicroUsd"], usd_to_micro(16.5))
        self.now = datetime(2027, 2, 1, tzinfo=timezone.utc)
        self.assertEqual(self.budget.status()["spentMicroUsd"], 0)

    def test_on_demand_may_use_reserve_and_overrun_pauses(self):
        self.config["budget"]["dailyCapUsd"] = 100
        self.config["budget"]["perJobCapUsd"] = 100
        self.budget.reserve("big", usd_to_micro(19), background=False)
        with self.assertRaises(BudgetError):
            self.budget.reserve("bg", usd_to_micro(2))
        self.budget.commit("big", usd_to_micro(20.5))  # provider charged more than estimated
        self.assertEqual(self.budget.status()["level"], "paused")
        with self.assertRaises(BudgetError):
            self.budget.reserve("after", 1, background=False)

    def test_release_and_double_settlement(self):
        self.budget.reserve("a", 1000)
        self.budget.release("a")
        with self.assertRaises(BudgetError):
            self.budget.commit("a", 1000)
        self.assertEqual(self.budget.status()["reservedMicroUsd"], 0)


class JobTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.config = load_config()
        self.store = jobs.JobStore(Path(self.tmp.name) / "jobs.json")
        self.budget = Budget(Path(self.tmp.name) / "budget.json", self.config)

    def test_plan_skips_existing_audio_and_never_duplicates(self):
        first = jobs.plan_audio(LIB, self.store, self.config, "gemini-algieba-v1")
        second = jobs.plan_audio(LIB, self.store, self.config, "gemini-algieba-v1")
        self.assertGreater(len(first["queued"]), 0)
        self.assertGreater(first["satisfied"], 0)
        self.assertEqual(second["queued"], [])
        self.assertEqual(len(self.store.all()), len(first["queued"]))
        self.assertEqual(len({j["dedupeKey"] for j in self.store.all()}), len(self.store.all()))

    def test_claim_respects_budget_and_parks_job(self):
        self.config["budget"]["perJobCapUsd"] = 0.000001
        self.store.submit("audio:x:1", "audio_tts", {}, usd_to_micro(0.01))
        self.assertIsNone(jobs.claim_next(self.store, self.budget, self.config))
        self.assertEqual(self.store.all()[0]["status"], "blocked_budget")
        self.assertEqual(self.budget.status()["reservedMicroUsd"], 0)

    def test_state_machine_and_retry_limit(self):
        job, _ = self.store.submit("audio:x:2", "audio_tts", {}, 10)
        with self.assertRaises(ValueError):
            self.store.transition(job["id"], "succeeded")
        for _ in range(jobs.MAX_ATTEMPTS):
            self.store.transition(job["id"], "reserved")
            self.store.transition(job["id"], "running")
            self.store.transition(job["id"], "failed")
            try:
                self.store.transition(job["id"], "queued")
            except ValueError:
                pass
        self.assertEqual(self.store.get(job["id"])["status"], "failed")

    def test_paid_synthesis_disabled(self):
        self.assertFalse(self.config["safety"]["allowPaidCalls"])
        self.assertFalse(self.config["safety"]["deviceNarrationFallback"])
        with self.assertRaises(PermissionError):
            DisabledProvider(self.config["pricing"]).synthesize(GEMINI_PROFILE, "hi")
        self.assertGreater(DisabledProvider(self.config["pricing"]).estimate_micro_usd(NEURAL2_PROFILE, "hello"), 0)


class DiscoveryTests(unittest.TestCase):
    class _StaticSource(discovery.DiscoverySource):
        source_name = "static"

        def __init__(self, rows):
            self.rows = rows
            self.last_request_meta = {"attempts": 1, "cached": False}

        def discover(self, bbox, limit):
            return self.rows[:limit]

    class _FailingSource(discovery.DiscoverySource):
        source_name = "failing"

        def discover(self, bbox, limit):
            raise RuntimeError("offline")

    class _ZeroSource(discovery.DiscoverySource):
        source_name = "zero"

        def discover(self, bbox, limit):
            return []

    def _raw(self, source, source_id, name, lon, lat, category, significance=0.8, source_rel=0.9):
        return discovery.RawDiscovery(
            source=source,
            source_id=source_id,
            name=name,
            lon=lon,
            lat=lat,
            category=category,
            tags={},
            source_reliability=source_rel,
            significance_hint=significance,
            refs=[{
                "type": source if source in schema.SOURCE_TYPES else "generated",
                "ref": source_id,
                "url": f"https://example.test/{source}/{source_id}",
                "license": "test-license",
                "attribution": "test-source",
                "retrievedAt": "2026-01-01T00:00:00+00:00",
            }],
        )

    def test_discovery_dry_run_classifies_density_and_duplicates(self):
        config = {
            "name": "test",
            "apiPolicy": {"minIntervalSeconds": {"openstreetmap": 0, "wikidata": 0, "wikipedia": 0}},
            "classification": {
                "categoryWeights": discovery._default_category_weights(),
                "sourceReliability": {"openstreetmap": 0.9, "wikidata": 0.85, "wikipedia": 0.65},
                "regionalCategories": [],
            },
            "densityProfiles": discovery._default_density_profiles(),
            "limits": {"perSource": 20, "maxDiscoveriesPerTarget": 10, "duplicateDistanceMiles": 0.08, "minSignificance": 0.5},
            "targets": [{
                "id": "bbox-target",
                "mode": "area",
                "journeyKind": "local",
                "bbox": [-84.5, 32.7, -84.1, 33.0],
                "environment": "urban",
            }],
        }
        source = self._StaticSource([
            self._raw("openstreetmap", "n-1", "Known Fort", -84.30, 32.86, "historic_site"),
            self._raw("wikidata", "q-2", "New Museum", -84.32, 32.90, "cultural_attraction"),
            self._raw("openstreetmap", "n-3", "River Greenway", -84.21, 32.95, "natural_attraction"),
            self._raw("openstreetmap", "n-4", "Low Rank", -84.33, 32.91, "landmark", significance=0.2),
        ])
        lib = copy.deepcopy(LIB)
        lib["places"].append({
            "id": "legacy-known-fort",
            "kind": "marker",
            "name": "Known Fort",
            "location": [-84.3002, 32.8601],
            "validation": {"status": "human_approved"},
            "publication": {"status": "published"},
            "sources": [],
        })
        report = discovery.discover_candidates(lib, config, dry_run=True, providers=[source])
        self.assertTrue(report["dryRun"])
        self.assertEqual(len(report["results"]), 1)
        self.assertEqual(report["results"][0]["selected"], 2)
        self.assertEqual(report["results"][0]["duplicates"], 1)
        self.assertIn("duplicateOfName", report["duplicates"][0])
        kinds = {p["attributes"]["discovery"]["candidateKind"] for p in report["proposedPlaces"]}
        self.assertIn("collectible_marker", kinds)
        self.assertEqual(report["results"][0]["classificationDiagnostics"]["candidateKindCounts"]["regional_narration"], 0)
        self.assertTrue(all(p["publication"]["status"] == "draft" for p in report["proposedPlaces"]))
        self.assertGreater(len(report["results"][0]["evaluatedCandidates"]), 0)

    def test_discovery_supports_corridor_and_walking_boundary(self):
        config = {
            "name": "test-geometry",
            "apiPolicy": {"minIntervalSeconds": {"openstreetmap": 0, "wikidata": 0, "wikipedia": 0}},
            "classification": {
                "categoryWeights": discovery._default_category_weights(),
                "sourceReliability": {"openstreetmap": 0.9},
                "regionalCategories": [],
            },
            "densityProfiles": discovery._default_density_profiles(),
            "limits": {"perSource": 20, "maxDiscoveriesPerTarget": 20, "duplicateDistanceMiles": 0.05, "minSignificance": 0.4},
            "targets": [
                {
                    "id": "corridor",
                    "mode": "highway_corridor",
                    "journeyKind": "highway",
                    "bufferMiles": 1.0,
                    "polyline": [[-84.4, 32.8], [-84.2, 32.8]],
                },
                {
                    "id": "walk",
                    "mode": "walking_tour",
                    "journeyKind": "walking",
                    "polygon": [[-84.34, 32.88], [-84.32, 32.88], [-84.32, 32.90], [-84.34, 32.90]],
                },
            ],
        }
        source = self._StaticSource([
            self._raw("openstreetmap", "n-1", "Corridor Rest", -84.3, 32.805, "roadside_stop"),
            self._raw("openstreetmap", "n-2", "Outside Corridor", -84.3, 32.85, "roadside_stop"),
            self._raw("openstreetmap", "n-3", "Walk Museum", -84.33, 32.89, "cultural_attraction"),
            self._raw("openstreetmap", "n-4", "Outside Walk", -84.30, 32.91, "cultural_attraction"),
        ])
        report = discovery.discover_candidates(copy.deepcopy(LIB), config, dry_run=True, providers=[source])
        by_target = {row["targetId"]: row for row in report["results"]}
        self.assertEqual(by_target["corridor"]["selected"], 1)
        self.assertEqual(by_target["walk"]["selected"], 1)

    def test_merge_discoveries_preserves_existing_ids_and_coordinates(self):
        lib = copy.deepcopy(LIB)
        config = {
            "name": "merge",
            "apiPolicy": {"minIntervalSeconds": {"openstreetmap": 0, "wikidata": 0, "wikipedia": 0}},
            "classification": {
                "categoryWeights": discovery._default_category_weights(),
                "sourceReliability": {"openstreetmap": 0.9},
                "regionalCategories": [],
            },
            "densityProfiles": discovery._default_density_profiles(),
            "limits": {"perSource": 10, "maxDiscoveriesPerTarget": 10, "duplicateDistanceMiles": 0.05, "minSignificance": 0.4},
            "targets": [{
                "id": "merge-area",
                "mode": "area",
                "journeyKind": "local",
                "bbox": [-84.4, 32.8, -84.2, 33.0],
            }],
        }
        source = self._StaticSource([self._raw("openstreetmap", "n-500", "Merge Candidate", -84.24, 32.88, "historic_site")])
        report = discovery.discover_candidates(lib, config, dry_run=True, providers=[source])
        original_place = next(p for p in lib["places"] if p["id"] == "sta-fort")
        merged = discovery.merge_discoveries_as_drafts(lib, report)
        merged_place = next(p for p in merged["places"] if p["id"] == "sta-fort")
        self.assertEqual(original_place["location"], merged_place["location"])
        self.assertEqual(len(merged["places"]), len(lib["places"]) + 1)
        self.assertIn("openstreetmap-n-500", {p["id"] for p in merged["places"]})

    def test_discovery_source_failure_is_reported_not_crashing(self):
        config = {
            "name": "failure",
            "apiPolicy": {"minIntervalSeconds": {"openstreetmap": 0, "wikidata": 0, "wikipedia": 0}},
            "classification": {
                "categoryWeights": discovery._default_category_weights(),
                "sourceReliability": {"openstreetmap": 0.9},
                "regionalCategories": [],
            },
            "densityProfiles": discovery._default_density_profiles(),
            "limits": {"perSource": 10, "maxDiscoveriesPerTarget": 10, "duplicateDistanceMiles": 0.05, "minSignificance": 0.4},
            "targets": [{
                "id": "failure-area",
                "mode": "area",
                "journeyKind": "local",
                "bbox": [-84.4, 32.8, -84.2, 33.0],
            }],
        }
        source = self._StaticSource([self._raw("openstreetmap", "n-1", "Candidate", -84.24, 32.88, "historic_site")])
        report = discovery.discover_candidates(copy.deepcopy(LIB), config, dry_run=True,
                                               providers=[source, self._FailingSource()])
        self.assertEqual(len(report["proposedPlaces"]), 1)
        self.assertEqual(len(report["sourceErrors"]), 1)
        self.assertEqual(report["sourceErrors"][0]["source"], "failing")
        target = report["results"][0]
        self.assertEqual(target["coverage"]["status"], "incomplete_due_to_source_errors")
        self.assertEqual(target["bySource"]["failing"]["status"], "failed")

    def test_source_failure_is_distinct_from_zero_results(self):
        config = {
            "name": "zero-vs-failure",
            "classification": {
                "categoryWeights": discovery._default_category_weights(),
                "sourceReliability": {"openstreetmap": 0.9},
                "regionalCategories": [],
            },
            "densityProfiles": discovery._default_density_profiles(),
            "limits": {"perSource": 10, "maxDiscoveriesPerTarget": 10, "duplicateDistanceMiles": 0.05, "minSignificance": 0.4},
            "targets": [{
                "id": "test-area",
                "mode": "area",
                "journeyKind": "local",
                "bbox": [-84.4, 32.8, -84.2, 33.0],
            }],
        }
        source = self._StaticSource([self._raw("openstreetmap", "n-10", "Candidate", -84.24, 32.88, "historic_site")])
        report = discovery.discover_candidates(copy.deepcopy(LIB), config, dry_run=True,
                                               providers=[source, self._ZeroSource(), self._FailingSource()])
        target = report["results"][0]
        self.assertEqual(target["bySource"]["zero"]["status"], "ok")
        self.assertEqual(target["bySource"]["zero"]["count"], 0)
        self.assertEqual(target["bySource"]["failing"]["status"], "failed")
        self.assertEqual(report["coverage"]["status"], "incomplete_due_to_source_errors")

    def test_request_client_retries_and_uses_cache(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        client = discovery.RequestClient(
            source_name="test",
            min_interval_seconds=0,
            timeout_seconds=1,
            max_retries=2,
            retry_backoff_seconds=0,
            cache_dir=tmp.name,
            cache_ttl_seconds=60,
        )
        responses = [
            RuntimeError("temporary"),
            json.dumps({"ok": True}).encode("utf-8"),
        ]

        class _Resp:
            def __init__(self, data):
                self.data = data

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc_val, exc_tb):
                return False

            def read(self):
                return self.data

        def _fake_urlopen(request, timeout):
            item = responses.pop(0)
            if isinstance(item, Exception):
                raise item
            return _Resp(item)

        with mock.patch("urllib.request.urlopen", side_effect=_fake_urlopen) as patched:
            payload, attempts, cached = client.request_json("https://example.test/data")
            self.assertEqual(payload["ok"], True)
            self.assertEqual(attempts, 2)
            self.assertFalse(cached)
            payload2, attempts2, cached2 = client.request_json("https://example.test/data")
            self.assertEqual(payload2["ok"], True)
            self.assertEqual(attempts2, 0)
            self.assertTrue(cached2)
            self.assertEqual(patched.call_count, 2)

    def test_scoring_prioritizes_historic_and_nature_over_ordinary_entities(self):
        config = {
            "name": "priority-test",
            "classification": {
                "categoryWeights": discovery._default_category_weights(),
                "sourceReliability": {"openstreetmap": 0.9, "wikipedia": 0.7},
                "regionalCategories": [],
            },
            "densityProfiles": {
                "rural": {"perSqMile": 1.0, "minSpacingMiles": 0.0, "maxCount": 20},
                "urban": {"perSqMile": 1.0, "minSpacingMiles": 0.0, "maxCount": 20},
                "highway": {"perSqMile": 1.0, "minSpacingMiles": 0.0, "maxCount": 20},
                "pedestrian": {"perSqMile": 1.0, "minSpacingMiles": 0.0, "maxCount": 20},
            },
            "limits": {"perSource": 20, "maxDiscoveriesPerTarget": 20, "duplicateDistanceMiles": 0.01, "minSignificance": 0.3},
            "targets": [{
                "id": "priority-area",
                "mode": "area",
                "journeyKind": "local",
                "bbox": [-84.5, 32.7, -84.1, 33.0],
                "environment": "rural",
            }],
        }
        source = self._StaticSource([
            discovery.RawDiscovery(
                source="openstreetmap", source_id="h1", name="Historic Mill Ruins", lon=-84.3, lat=32.85,
                category="historic_site", tags={"historic": "ruins"}, source_reliability=0.9,
                significance_hint=0.8, refs=[]),
            discovery.RawDiscovery(
                source="openstreetmap", source_id="n1", name="Sprewell Bluff Park", lon=-84.31, lat=32.86,
                category="natural_attraction", tags={"natural": "yes", "tourism": "attraction"}, source_reliability=0.9,
                significance_hint=0.75, refs=[]),
            discovery.RawDiscovery(
                source="wikipedia", source_id="s1", name="County School District", lon=-84.29, lat=32.87,
                category="ordinary_school", tags={"amenity": "school"}, source_reliability=0.7,
                significance_hint=0.78, refs=[]),
            discovery.RawDiscovery(
                source="wikipedia", source_id="r1", name="Local FM Radio", lon=-84.28, lat=32.88,
                category="radio_station", tags={"communication:radio": "yes"}, source_reliability=0.7,
                significance_hint=0.78, refs=[]),
        ])
        report = discovery.discover_candidates(copy.deepcopy(LIB), config, dry_run=True, providers=[source])
        selected = report["results"][0]["evaluatedCandidates"]
        by_name = {row["name"]: row for row in selected}
        self.assertEqual(by_name["Historic Mill Ruins"]["decision"], "selected")
        self.assertEqual(by_name["Sprewell Bluff Park"]["decision"], "selected")
        self.assertEqual(by_name["County School District"]["candidateKind"], "regional_narration")
        self.assertLess(by_name["County School District"]["scores"]["storytellingPotential"],
                        by_name["Historic Mill Ruins"]["scores"]["storytellingPotential"])


class Phase3ATests(unittest.TestCase):
    class _StaticResearchSource:
        source_name = "static-research"

        def __init__(self, facts=None, refs=None):
            self._facts = facts or []
            self._refs = refs or []

        def collect(self, place):
            return {"references": list(self._refs), "facts": list(self._facts), "errors": []}

    class _UnsupportedClaimProvider(phase3a.MockNarrationProvider):
        provider_id = "mock-unsupported"

        def generate(self, request):
            return {
                "text": "Legend says this dam was built in 1801 by moonlight.",
                "claims": [{
                    "claimId": "x",
                    "claimKey": "unsupported-claim",
                    "statement": "Built in 1801",
                    "evidenceType": "documented",
                }],
                "angle": "unsupported",
            }

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cache = phase3a.ResearchCache(Path(self.tmp.name) / "research-cache")
        self.review_queue = phase3a.ReviewQueue(Path(self.tmp.name) / "review-queue.json")
        self.jobs = jobs.JobStore(Path(self.tmp.name) / "jobs.json")
        self.config = load_config()

    def _place(self, pid, name):
        return {
            "id": pid,
            "kind": "marker",
            "name": name,
            "location": [-84.31, 32.89],
            "attributes": {"discovery": {"targetMode": "highway_corridor"}},
            "sources": [{"type": "wikidata", "ref": "Q123", "url": "https://example.test/Q123"}],
            "validation": {"status": "unvalidated"},
            "publication": {"status": "draft"},
        }

    def test_ordinary_infrastructure_not_auto_accepted(self):
        place = self._place("test-utility", "County Utilities Mast")
        source = self._StaticResearchSource(
            refs=[{"type": "openstreetmap", "ref": "node/1", "url": "https://osm.test/node/1", "reliability": 0.85}],
            facts=[{
                "claimId": "f1",
                "claimKey": "tag:man_made",
                "statement": "Tag man_made=mast",
                "normalizedValue": "mast",
                "category": "general",
                "evidenceType": "documented",
                "confidence": 0.55,
                "referenceIndexes": [0],
            }],
        )
        result = phase3a.run_phase3a_for_place(
            place, config=self.config, cache=self.cache, review_queue=self.review_queue,
            jobs=self.jobs, sources=[source], provider=phase3a.MockNarrationProvider(),
        )
        self.assertIn(result.qualification["explore"]["outcome"], {"rejected", "needs_review"})

    def test_historically_significant_location_gets_consideration(self):
        place = self._place("test-fort", "Old Fort Thomaston")
        source = self._StaticResearchSource(
            refs=[{"type": "nrhp", "ref": "123", "url": "https://nrhp.test/123", "reliability": 0.9}],
            facts=[
                {
                    "claimId": "f1",
                    "claimKey": "historic-date",
                    "statement": "Built in 1830 and used during the Civil War.",
                    "normalizedValue": "1830 civil war",
                    "category": "history",
                    "evidenceType": "documented",
                    "confidence": 0.9,
                    "referenceIndexes": [0],
                },
                {
                    "claimId": "f2",
                    "claimKey": "architecture-style",
                    "statement": "Stone bastion architecture remains visible.",
                    "normalizedValue": "stone bastion",
                    "category": "architecture",
                    "evidenceType": "documented",
                    "confidence": 0.8,
                    "referenceIndexes": [0],
                },
            ],
        )
        result = phase3a.run_phase3a_for_place(
            place, config=self.config, cache=self.cache, review_queue=self.review_queue,
            jobs=self.jobs, sources=[source], provider=phase3a.MockNarrationProvider(),
        )
        self.assertEqual(result.qualification["explore"]["outcome"], "accepted")
        self.assertGreaterEqual(len(result.narrations), 1)

    def test_unsupported_claims_cannot_pass_validation(self):
        place = self._place("test-claims", "River Dam")
        source = self._StaticResearchSource(
            refs=[{"type": "wikidata", "ref": "Q321", "url": "https://wikidata.test/Q321", "reliability": 0.85}],
            facts=[{
                "claimId": "f1",
                "claimKey": "dam-name",
                "statement": "This dam controls regional flooding.",
                "normalizedValue": "controls flooding",
                "category": "engineering",
                "evidenceType": "documented",
                "confidence": 0.8,
                "referenceIndexes": [0],
            }, {
                "claimId": "f2",
                "claimKey": "dam-era",
                "statement": "Construction began in the 20th century.",
                "normalizedValue": "20th century",
                "category": "history",
                "evidenceType": "documented",
                "confidence": 0.75,
                "referenceIndexes": [0],
            }],
        )
        research = phase3a.run_research(place, [source], self.cache, jobs=self.jobs)
        invalid = phase3a.validate_narration({
            "text": "Legend says this dam was built in 1801 by moonlight.",
            "claims": [{"claimKey": "unsupported-claim", "evidenceType": "documented"}],
        }, research)
        self.assertEqual(invalid["status"], "flagged")
        self.assertIn("unsupported-claims", invalid["checks"])

    def test_folklore_is_distinguished_from_documented_history(self):
        facts = [
            {
                "claimId": "f1",
                "claimKey": "historic-event",
                "statement": "Documented courthouse records date to 1872.",
                "normalizedValue": "1872 courthouse",
                "category": "history",
                "evidenceType": "documented",
                "confidence": 0.85,
                "referenceIndexes": [0],
            },
            {
                "claimId": "f2",
                "claimKey": "local-legend",
                "statement": "Folklore says a lantern ghost appears at dusk.",
                "normalizedValue": "lantern ghost",
                "category": "folklore",
                "evidenceType": "folklore",
                "confidence": 0.5,
                "referenceIndexes": [1],
            },
        ]
        research = {
            "facts": facts,
            "conflicts": [],
            "status": "ok",
        }
        good = phase3a.validate_narration({
            "text": "Local legend says a lantern ghost appears at dusk.",
            "claims": [{"claimKey": "local-legend", "evidenceType": "folklore"}],
        }, research)
        bad = phase3a.validate_narration({
            "text": "A lantern ghost appears at dusk.",
            "claims": [{"claimKey": "local-legend", "evidenceType": "folklore"}],
        }, research)
        self.assertEqual(good["status"], "auto_passed")
        self.assertEqual(bad["status"], "flagged")
        self.assertIn("folklore-not-labeled", bad["checks"])

    def test_explore_and_imagine_eligibility_can_differ(self):
        place = self._place("test-legend", "Mystery Bluff")
        source = self._StaticResearchSource(
            refs=[{"type": "historical_society", "ref": "hs-1", "url": "https://hs.test/1", "reliability": 0.9}],
            facts=[{
                "claimId": "f1",
                "claimKey": "local-legend",
                "statement": "Folklore describes lights along the bluff.",
                "normalizedValue": "bluff lights",
                "category": "folklore",
                "evidenceType": "folklore",
                "confidence": 0.55,
                "referenceIndexes": [0],
            }],
        )
        research = phase3a.run_research(place, [source], self.cache, jobs=self.jobs)
        qualification = phase3a.qualify_place(place, research)
        self.assertIn(qualification["explore"]["outcome"], {"rejected", "needs_review"})
        self.assertEqual(qualification["imagine"]["outcome"], "accepted")

    def test_existing_ids_coordinates_and_content_unchanged(self):
        base = copy.deepcopy(LIB)
        place = self._place("test-historic", "Historic Bridge")
        source = self._StaticResearchSource(
            refs=[{"type": "wikidata", "ref": "Q44", "url": "https://wikidata.test/Q44", "reliability": 0.85}],
            facts=[
                {
                    "claimId": "f1",
                    "claimKey": "bridge-era",
                    "statement": "Bridge opened in 1910.",
                    "normalizedValue": "1910",
                    "category": "history",
                    "evidenceType": "documented",
                    "confidence": 0.8,
                    "referenceIndexes": [0],
                },
                {
                    "claimId": "f2",
                    "claimKey": "bridge-engineering",
                    "statement": "Steel truss engineering remains intact.",
                    "normalizedValue": "steel truss",
                    "category": "engineering",
                    "evidenceType": "documented",
                    "confidence": 0.82,
                    "referenceIndexes": [0],
                },
            ],
        )
        result = phase3a.run_phase3a_for_place(
            place, config=self.config, cache=self.cache, review_queue=self.review_queue,
            jobs=self.jobs, sources=[source], provider=phase3a.MockNarrationProvider(),
        )
        merged = copy.deepcopy(base)
        merged["places"].append(copy.deepcopy(place))
        phase3a.apply_phase3a_result_to_place(merged["places"][-1], result)
        merged["narrations"].extend(result.narrations)
        self.assertEqual(next(p for p in base["places"] if p["id"] == "sta-fort")["location"],
                         next(p for p in merged["places"] if p["id"] == "sta-fort")["location"])
        self.assertEqual(len({p["id"] for p in base["places"]}), len(base["places"]))
        self.assertEqual(len(base["places"]), len(LIB["places"]))

    def test_assessment_not_identical_for_same_category(self):
        source = self._StaticResearchSource(
            refs=[{"type": "nrhp", "ref": "z1", "url": "https://nrhp.test/z1", "reliability": 0.9}],
            facts=[{
                "claimId": "f1",
                "claimKey": "historic-date",
                "statement": "Documented in regional records.",
                "normalizedValue": "regional records",
                "category": "history",
                "evidenceType": "documented",
                "confidence": 0.8,
                "referenceIndexes": [0],
            }, {
                "claimId": "f2",
                "claimKey": "engineering-detail",
                "statement": "Masonry construction still visible.",
                "normalizedValue": "masonry visible",
                "category": "engineering",
                "evidenceType": "documented",
                "confidence": 0.78,
                "referenceIndexes": [0],
            }],
        )
        a = self._place("test-a", "Old Bridge District")
        b = self._place("test-b", "Heritage Courthouse Block")
        for place in (a, b):
            place["attributes"]["discovery"]["category"] = "historic_site"
            place["attributes"]["discovery"]["rankScore"] = 0.71
        ra = phase3a.run_research(a, [source], self.cache, jobs=self.jobs)
        rb = phase3a.run_research(b, [source], self.cache, jobs=self.jobs)
        qa = phase3a.qualify_place(a, ra)
        qb = phase3a.qualify_place(b, rb)
        self.assertNotEqual(qa["explore"]["score"], qb["explore"]["score"])

    def test_research_retrieval_and_sufficiency_are_distinct(self):
        place = self._place("test-research-depth", "County Marker")
        source = self._StaticResearchSource(
            refs=[{"type": "wikipedia", "ref": "w1", "url": "https://wiki.test/w1", "reliability": 0.7}],
            facts=[{
                "claimId": "f1",
                "claimKey": "wikipedia-summary",
                "statement": "A local civic marker near the county seat.",
                "normalizedValue": "local civic marker",
                "category": "general",
                "evidenceType": "documented",
                "confidence": 0.6,
                "referenceIndexes": [0],
            }],
        )
        research = phase3a.run_research(place, [source], self.cache, jobs=self.jobs)
        self.assertEqual(research["retrievalStatus"], "complete")
        self.assertEqual(research["sufficiencyStatus"], "insufficient_evidence")

    def test_batch_reports_skipped_and_deferred_candidates(self):
        c1 = self._place("batch-1", "Historic Bridge")
        c1["attributes"]["discovery"].update({"category": "historic_site", "rankScore": 0.8})
        c2 = self._place("batch-2", "Utility Mast")
        c2["attributes"]["discovery"].update({"category": "utility_structure", "rankScore": 0.3})
        c3 = self._place("batch-3", "River Bluff")
        c3["attributes"]["discovery"].update({"category": "geographic_feature", "rankScore": 0.7})
        c4 = self._place("batch-4", "Museum Row")
        c4["attributes"]["discovery"].update({"category": "cultural_attraction", "rankScore": 0.72})
        result = phase3a.run_phase3a_batch(
            [c1, c2, c3, c4],
            config=self.config,
            research_cache=self.cache,
            assessment_cache=phase3a.AssessmentCache(Path(self.tmp.name) / "assessment-cache"),
            review_queue=self.review_queue,
            jobs=self.jobs,
            max_places=3,
        )
        self.assertEqual(len(result["skipped"]), 1)
        self.assertEqual(result["skipped"][0]["placeId"], "batch-4")
        self.assertEqual(len(result["deferred"]), 1)
        self.assertEqual(result["deferred"][0]["placeId"], "batch-2")


class Phase3BTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.config = load_config()
        self.world_store = phase3b.WorldStore(Path(self.tmp.name) / "worlds")
        self.interp_cache = phase3b.FictionInterpretationCache(Path(self.tmp.name) / "interp-cache")
        self.narr_cache = phase3b.ImagineNarrationCache(Path(self.tmp.name) / "narr-cache")
        self.jobs = jobs.JobStore(Path(self.tmp.name) / "jobs.json")

    def _place(self, pid, name, lon=-84.31, lat=32.89):
        return {
            "id": pid,
            "kind": "marker",
            "name": name,
            "location": [lon, lat],
            "attributes": {"discovery": {"category": "historic_site", "targetMode": "highway_corridor"}},
            "sources": [{"type": "wikidata", "ref": "Q1", "url": "https://example.test/Q1"}],
            "validation": {"status": "unvalidated"},
            "publication": {"status": "draft"},
        }

    def _phase3a_row(self, pid, *, imagine="accepted", explore="accepted", sufficiency="ok", queued=False):
        return {
            "placeId": pid,
            "research": {"sufficiencyStatus": sufficiency},
            "assessment": {"explore": {"outcome": explore}, "imagine": {"outcome": imagine}},
            "queuedForReview": queued,
            "reviewReasons": [],
        }

    def test_multiple_worlds_can_interpret_same_place_differently(self):
        place = self._place("same-place", "Stone Bridge")
        base = {"same-place": place}
        world_a = self.world_store.get_or_create("glasswater-marches", archetype="enchanted_realms")
        world_b = self.world_store.get_or_create("iron-crown", archetype="medieval_kingdoms")
        report = {"results": [self._phase3a_row("same-place")]}
        a = phase3b.run_phase3b_batch(
            phase3a_report=report,
            world=world_a,
            base_places=base,
            interpretation_cache=self.interp_cache,
            narration_cache=self.narr_cache,
            provider=phase3b.MockImagineNarrationProvider(),
            config=self.config,
            jobs=self.jobs,
        )
        b = phase3b.run_phase3b_batch(
            phase3a_report=report,
            world=world_b,
            base_places=base,
            interpretation_cache=self.interp_cache,
            narration_cache=self.narr_cache,
            provider=phase3b.MockImagineNarrationProvider(),
            config=self.config,
            jobs=self.jobs,
        )
        self.assertNotEqual(
            a["results"][0]["fictionalInterpretation"]["fictionalPlaceName"],
            b["results"][0]["fictionalInterpretation"]["fictionalPlaceName"],
        )

    def test_world_memory_persists_across_runs(self):
        place = self._place("memory-place", "River Mill")
        world = self.world_store.get_or_create("memory-world", archetype="enchanted_realms")
        report = {"results": [self._phase3a_row("memory-place")]}
        first = phase3b.run_phase3b_batch(
            phase3a_report=report,
            world=world,
            base_places={"memory-place": place},
            interpretation_cache=self.interp_cache,
            narration_cache=self.narr_cache,
            provider=phase3b.MockImagineNarrationProvider(),
            config=self.config,
            jobs=self.jobs,
        )
        self.world_store.save(world)
        loaded = self.world_store.load("memory-world")
        self.assertIn("memory-place", loaded["memory"]["places"])
        second = phase3b.run_phase3b_batch(
            phase3a_report=report,
            world=loaded,
            base_places={"memory-place": place},
            interpretation_cache=self.interp_cache,
            narration_cache=self.narr_cache,
            provider=phase3b.MockImagineNarrationProvider(),
            config=self.config,
            jobs=self.jobs,
        )
        self.assertEqual(first["results"][0]["fictionalInterpretation"]["fictionalPlaceName"],
                         second["results"][0]["fictionalInterpretation"]["fictionalPlaceName"])

    def test_consistent_recurring_terms_and_characters(self):
        place = self._place("term-place", "North Gate")
        world = self.world_store.get_or_create(
            "vocab-world",
            archetype="custom",
            config_overrides={"vocabulary": ["stormglass", "windward sigil"]},
        )
        report = {"results": [self._phase3a_row("term-place")]}
        out = phase3b.run_phase3b_batch(
            phase3a_report=report,
            world=world,
            base_places={"term-place": place},
            interpretation_cache=self.interp_cache,
            narration_cache=self.narr_cache,
            provider=phase3b.MockImagineNarrationProvider(),
            config=self.config,
            jobs=self.jobs,
        )
        interp = out["results"][0]["fictionalInterpretation"]
        self.assertIn("stormglass", " ".join(interp["worldVocabulary"]).lower())
        self.assertEqual(len(interp["importantCharacters"]), 1)

    def test_detects_contradictory_lore(self):
        world = self.world_store.get_or_create("conflict-world", archetype="custom")
        world["memory"]["characters"]["Captain Ilyra"] = {"faction": "River Lantern Guild"}
        interpretation = {
            "placeId": "x",
            "fictionalPlaceName": "X",
            "locationClassification": "waypoint",
            "regionalAffiliations": ["A"],
            "importantCharacters": [{"name": "Captain Ilyra", "faction": "March Wardens"}],
        }
        issues = phase3b.detect_lore_contradictions(world, interpretation)
        self.assertEqual(issues[0]["type"], "character_faction_conflict")

    def test_explore_and_imagine_remain_independent(self):
        place = self._place("independent", "Split Outcome")
        world = self.world_store.get_or_create("independent-world", archetype="custom")
        out = phase3b.run_phase3b_batch(
            phase3a_report={"results": [self._phase3a_row("independent", imagine="accepted", explore="rejected")]},
            world=world,
            base_places={"independent": place},
            interpretation_cache=self.interp_cache,
            narration_cache=self.narr_cache,
            provider=phase3b.MockImagineNarrationProvider(),
            config=self.config,
            jobs=self.jobs,
        )
        row = out["results"][0]
        self.assertEqual(row["phase3aExploreOutcome"], "rejected")
        self.assertEqual(row["phase3aImagineOutcome"], "accepted")
        self.assertIsNotNone(row["narrationRecord"])

    def test_geographic_id_and_coordinate_preservation(self):
        place = self._place("geo-id", "Coordinate Keep", lon=-84.2, lat=32.91)
        world = self.world_store.get_or_create("geo-world", archetype="custom")
        out = phase3b.run_phase3b_batch(
            phase3a_report={"results": [self._phase3a_row("geo-id")]},
            world=world,
            base_places={"geo-id": place},
            interpretation_cache=self.interp_cache,
            narration_cache=self.narr_cache,
            provider=phase3b.MockImagineNarrationProvider(),
            config=self.config,
            jobs=self.jobs,
        )
        self.assertEqual(out["results"][0]["placeId"], "geo-id")
        self.assertEqual(out["results"][0]["location"], [-84.2, 32.91])

    def test_cache_reuse_prevents_duplicate_generation(self):
        place = self._place("cache-place", "Cache Crossing")
        world = self.world_store.get_or_create("cache-world", archetype="custom")
        report = {"results": [self._phase3a_row("cache-place")]}
        first = phase3b.run_phase3b_batch(
            phase3a_report=report,
            world=world,
            base_places={"cache-place": place},
            interpretation_cache=self.interp_cache,
            narration_cache=self.narr_cache,
            provider=phase3b.MockImagineNarrationProvider(),
            config=self.config,
            jobs=self.jobs,
        )
        second = phase3b.run_phase3b_batch(
            phase3a_report=report,
            world=world,
            base_places={"cache-place": place},
            interpretation_cache=self.interp_cache,
            narration_cache=self.narr_cache,
            provider=phase3b.MockImagineNarrationProvider(),
            config=self.config,
            jobs=self.jobs,
        )
        self.assertEqual(first["counts"]["generatedNarrations"], 1)
        self.assertGreaterEqual(second["counts"]["cacheHits"], 2)

    def test_review_and_defer_reporting_distinctions(self):
        places = {
            "a": self._place("a", "Accepted"),
            "b": self._place("b", "Rejected"),
            "c": self._place("c", "Deferred"),
            "d": self._place("d", "Needs Review"),
        }
        report = {
            "results": [
                self._phase3a_row("a", imagine="accepted"),
                self._phase3a_row("b", imagine="rejected"),
                self._phase3a_row("c", imagine="needs_review", sufficiency="insufficient_evidence"),
                self._phase3a_row("d", imagine="needs_review", sufficiency="ok"),
            ]
        }
        world = self.world_store.get_or_create("review-world", archetype="custom")
        out = phase3b.run_phase3b_batch(
            phase3a_report=report,
            world=world,
            base_places=places,
            interpretation_cache=self.interp_cache,
            narration_cache=self.narr_cache,
            provider=phase3b.MockImagineNarrationProvider(),
            config=self.config,
            jobs=self.jobs,
        )
        self.assertEqual(out["reviewReporting"]["accepted"], 1)
        self.assertEqual(out["reviewReporting"]["rejected"], 1)
        self.assertEqual(out["reviewReporting"]["deferred_for_automatic_reassessment"], 1)
        self.assertEqual(out["reviewReporting"]["requires_manual_review"], 1)

    def test_custom_world_configuration_and_vocabulary(self):
        place = self._place("custom-world-place", "Custom Place")
        world = self.world_store.get_or_create(
            "custom-world",
            archetype="custom",
            config_overrides={
                "namingConventions": {"styles": ["prefix_place"], "prefixes": ["Aureate"]},
                "vocabulary": ["sunthread"],
            },
            bible_overrides={"userVocabulary": ["lumenforge"]},
        )
        out = phase3b.run_phase3b_batch(
            phase3a_report={"results": [self._phase3a_row("custom-world-place")]},
            world=world,
            base_places={"custom-world-place": place},
            interpretation_cache=self.interp_cache,
            narration_cache=self.narr_cache,
            provider=phase3b.MockImagineNarrationProvider(),
            config=self.config,
            jobs=self.jobs,
        )
        interp = out["results"][0]["fictionalInterpretation"]
        self.assertTrue(interp["fictionalPlaceName"].startswith("Aureate "))
        self.assertIn("lumenforge", " ".join(interp["worldVocabulary"]).lower())

    def test_discovery_order_changes_do_not_create_narrative_conflicts(self):
        p1 = self._place("order-1", "First Keep", lon=-84.3, lat=32.88)
        p2 = self._place("order-2", "Second Keep", lon=-84.28, lat=32.89)
        report_a = {"results": [self._phase3a_row("order-1"), self._phase3a_row("order-2")]}
        report_b = {"results": [self._phase3a_row("order-2"), self._phase3a_row("order-1")]}
        world = self.world_store.get_or_create("order-world", archetype="custom")
        a = phase3b.run_phase3b_batch(
            phase3a_report=report_a,
            world=world,
            base_places={"order-1": p1, "order-2": p2},
            interpretation_cache=self.interp_cache,
            narration_cache=self.narr_cache,
            provider=phase3b.MockImagineNarrationProvider(),
            config=self.config,
            jobs=self.jobs,
        )
        b = phase3b.run_phase3b_batch(
            phase3a_report=report_b,
            world=world,
            base_places={"order-1": p1, "order-2": p2},
            interpretation_cache=self.interp_cache,
            narration_cache=self.narr_cache,
            provider=phase3b.MockImagineNarrationProvider(),
            config=self.config,
            jobs=self.jobs,
        )
        by_a = {row["placeId"]: row["fictionalInterpretation"]["fictionalPlaceName"] for row in a["results"]}
        by_b = {row["placeId"]: row["fictionalInterpretation"]["fictionalPlaceName"] for row in b["results"]}
        self.assertEqual(by_a, by_b)

    def test_existing_content_is_preserved_when_applying_phase3b(self):
        lib = copy.deepcopy(LIB)
        before_places = len(lib["places"])
        before_explore = len([n for n in lib["narrations"] if n.get("experience") == "explore"])
        place = self._place("preserve-place", "Preserve Point")
        lib["places"].append(copy.deepcopy(place))
        world = self.world_store.get_or_create("preserve-world", archetype="custom")
        out = phase3b.run_phase3b_batch(
            phase3a_report={"results": [self._phase3a_row("preserve-place")]},
            world=world,
            base_places={p["id"]: p for p in lib["places"]},
            interpretation_cache=self.interp_cache,
            narration_cache=self.narr_cache,
            provider=phase3b.MockImagineNarrationProvider(),
            config=self.config,
            jobs=self.jobs,
        )
        lib["narrations"].append(out["results"][0]["narrationRecord"])
        self.assertEqual(len([n for n in lib["narrations"] if n.get("experience") == "explore"]), before_explore)
        self.assertEqual(len(lib["places"]), before_places + 1)


class Phase3CProviderTests(unittest.TestCase):
    class _FakeClient:
        def __init__(self, payloads=None, error=None):
            self.payloads = list(payloads or [])
            self.error = error

        def generate_json(self, **kwargs):
            if self.error is not None:
                raise self.error
            if not self.payloads:
                raise RuntimeError("no payload queued")
            return self.payloads.pop(0)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.config = load_config()
        self.config["safety"]["allowPaidCalls"] = True
        self.config["phase3c"]["strictPilotLimits"]["maxTotalPaidRequests"] = 20
        self.budget = Budget(Path(self.tmp.name) / "budget.json", self.config)

    def _guard(self, stage="t"):
        return GeminiPaidGuard(
            config=self.config,
            budget=self.budget,
            authorize_paid_generation=True,
            stage_name=stage,
        )

    def test_paid_provider_requires_explicit_authorization(self):
        guard = GeminiPaidGuard(
            config=self.config,
            budget=self.budget,
            authorize_paid_generation=False,
            stage_name="x",
        )
        provider = GeminiStoryAssessmentProvider(
            client=self._FakeClient(),
            guard=guard,
            model="gemini-2.5-flash",
        )
        with self.assertRaises(PermissionError):
            provider.assess_batch([{
                "place": {"id": "p1", "name": "X", "attributes": {"discovery": {}}},
                "research": {"sufficiencyStatus": "ok", "facts": [], "conflicts": []},
                "researchDepth": {"depth": "thin"},
            }])

    def test_provider_failure_releases_budget_reservation(self):
        provider = GeminiStoryAssessmentProvider(
            client=self._FakeClient(error=RuntimeError("boom")),
            guard=self._guard("failure"),
            model="gemini-2.5-flash",
        )
        with self.assertRaises(RuntimeError):
            provider.assess_batch([{
                "place": {"id": "p1", "name": "X", "attributes": {"discovery": {}}},
                "research": {"sufficiencyStatus": "ok", "facts": [], "conflicts": []},
                "researchDepth": {"depth": "thin"},
            }])
        self.assertEqual(self.budget.status()["reservedMicroUsd"], 0)

    def test_malformed_explore_response_is_rejected(self):
        fake_payload = ({
            "text": "As an AI, here is JSON schema metadata.",
            "claims": [{"claimId": "f1", "claimKey": "k1", "statement": "x", "evidenceType": "documented"}],
            "angle": "a",
        }, type("U", (), {"input_tokens": 10, "output_tokens": 10})())
        provider = GeminiExploreNarrationProvider(
            client=self._FakeClient(payloads=[fake_payload]),
            guard=self._guard("malformed"),
            model="gemini-2.5-flash",
        )
        with self.assertRaises(StructuredResponseError):
            provider.generate({
                "place": {"id": "p1", "name": "Place"},
                "duration": "standard",
                "selectedFacts": [{"claimId": "f1", "claimKey": "k1", "statement": "ok", "category": "history", "evidenceType": "documented"}],
            })

    def test_budget_enforcement_blocks_over_cap_requests(self):
        self.config["budget"]["perJobCapUsd"] = 0.000001
        provider = GeminiStoryAssessmentProvider(
            client=self._FakeClient(payloads=[([], type("U", (), {"input_tokens": 1, "output_tokens": 1})())]),
            guard=GeminiPaidGuard(
                config=self.config,
                budget=Budget(Path(self.tmp.name) / "budget-tight.json", self.config),
                authorize_paid_generation=True,
                stage_name="tight",
            ),
            model="gemini-2.5-pro",
        )
        with self.assertRaises(BudgetError):
            provider.assess_batch([{
                "place": {"id": "p1", "name": "X", "attributes": {"discovery": {}}},
                "research": {"sufficiencyStatus": "ok", "facts": [], "conflicts": []},
                "researchDepth": {"depth": "thin"},
            }])

    def test_cache_keys_are_isolated_between_mock_and_live(self):
        place = {"id": "p1", "location": [-84.3, 32.8]}
        world = {"id": "w1", "version": 1, "config": {}, "bible": {}}
        a = phase3b.interpretation_cache_key(
            place=place, world=world, variant="standard", perspective="traveler",
            provider_id="mock-imagine-narration", generation_mode="mock",
        )
        b = phase3b.interpretation_cache_key(
            place=place, world=world, variant="standard", perspective="traveler",
            provider_id="gemini-imagine", generation_mode="live",
        )
        self.assertNotEqual(a, b)

    def test_imagine_consistency_provider_flags_conflicts(self):
        interpretation_payload = ({
            "fictionalPlaceName": "North Bastion",
            "locationClassification": "ancient stronghold",
            "historyAndLore": "old story",
            "importantCharacters": [{"name": "Captain Ilyra", "title": "keeper", "faction": "River Lantern Guild"}],
            "factionsAndOrganizations": ["River Lantern Guild"],
            "creatures": ["mist fox"],
            "magicSystems": ["ley charm"],
            "technologyLevel": "late iron",
            "currency": ["silver mark"],
            "culturalTraditions": ["vigil"],
            "regionalAffiliations": ["North March"],
            "pointsOfInterest": ["watchtower"],
            "storytellingAngles": ["regional tension"],
            "worldVocabulary": ["moonwater"],
        }, type("U", (), {"input_tokens": 100, "output_tokens": 120})())
        consistency_payload = ({
            "isConsistent": False,
            "issues": [{"type": "character_faction_conflict", "detail": "Captain Ilyra mismatch"}],
        }, type("U", (), {"input_tokens": 80, "output_tokens": 40})())
        narration_payload = ({
            "text": "Locals call this North Bastion, and the old watch still draws travelers.",
            "style": "traveler",
            "variant": "standard",
        }, type("U", (), {"input_tokens": 90, "output_tokens": 120})())
        provider = GeminiImagineProvider(
            client=self._FakeClient(payloads=[interpretation_payload, consistency_payload, narration_payload]),
            guard=self._guard("imagine"),
            world_model="gemini-2.5-pro",
            narration_model="gemini-2.5-flash",
            consistency_model="gemini-2.5-flash",
        )
        world = {"id": "w1", "name": "W", "version": 1, "config": {"vocabulary": []}, "bible": {}, "memory": {"canon": {"characters": {}}}}
        interpretation = provider.generate_interpretation(world=world, place={"id": "p1", "name": "Place", "location": [-84.3, 32.8]}, nearby=[], narrative_mode="standalone")
        consistency = provider.assess_consistency(world=world, interpretation=interpretation)
        self.assertFalse(consistency["isConsistent"])
        self.assertEqual(consistency["issues"][0]["type"], "character_faction_conflict")
        narration = provider.generate({
            "world": world,
            "place": {"id": "p1", "name": "Place"},
            "interpretation": interpretation,
            "variant": "standard",
            "perspective": "traveler",
            "narrativeMode": "standalone",
        })
        self.assertIn("North Bastion", narration["text"])
        self.assertGreater(self.budget.status()["spentMicroUsd"], 0)
        self.assertLess(self.budget.status()["spentMicroUsd"], 1 * MICRO)


if __name__ == "__main__":
    unittest.main()
