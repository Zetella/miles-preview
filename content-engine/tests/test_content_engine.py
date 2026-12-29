import copy
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from miles_content import jobs, legacy, publish, schema
from miles_content.audio_keys import GEMINI_PROFILE, NEURAL2_PROFILE, cache_key
from miles_content.budget import Budget, BudgetError, usd_to_micro
from miles_content.config import load_config
from miles_content.interfaces import AudioPreference, DisabledProvider, PlaceQuery
from miles_content.library import Library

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


if __name__ == "__main__":
    unittest.main()
