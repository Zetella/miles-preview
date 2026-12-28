import contextlib
import importlib.util
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock
import zipfile


SPEC = importlib.util.spec_from_file_location("miles_premium_generator", Path(__file__).with_name("generate.py"))
generator = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(generator)


class GeneratorTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.root = Path(self.folder.name)
        self.root_patch = mock.patch.object(generator, "ROOT", self.root)
        self.root_patch.start()
        self.addCleanup(self.root_patch.stop)

    def manifest(self, lengths):
        records = []
        for number, length in enumerate(lengths):
            item = {"id": f"site-{number}", "text": str(number).zfill(4)[:length] + "x" * max(0, length - 4)}
            item["filename"] = generator.expected_filename(item)
            records.append(item)
        (self.root / "manifest.json").write_text(json.dumps({
            "voice": generator.VOICE, "language": generator.LANGUAGE,
            "speakingRate": generator.RATE, "audioEncoding": generator.ENCODING,
            "recordings": records,
        }), encoding="utf-8")
        return records

    def test_confirmation_cache_and_package(self):
        records = self.manifest([100, 120])
        with mock.patch("builtins.input", return_value="no"), \
                mock.patch.object(generator, "synthesize") as request, \
                contextlib.redirect_stdout(io.StringIO()):
            generator.main()
            request.assert_not_called()
        self.assertFalse((self.root / "index.json").exists())

        with mock.patch("builtins.input", return_value="GENERATE"), \
                mock.patch.object(generator, "gcloud", return_value="mock"), \
                mock.patch.object(generator, "synthesize", return_value=b"fake mp3") as request, \
                contextlib.redirect_stdout(io.StringIO()):
            generator.main()
            self.assertEqual(request.call_count, 2)
        index = json.loads((self.root / "index.json").read_text(encoding="utf-8"))
        self.assertEqual([item["text"] for item in index["recordings"]], [item["text"] for item in records])
        with zipfile.ZipFile(self.root / "miles-premium-audio.zip") as archive:
            self.assertIn("premium/index.js", archive.namelist())
            self.assertIn("premium/" + records[0]["filename"], archive.namelist())

        with mock.patch("builtins.input") as confirmation, \
                mock.patch.object(generator, "synthesize") as request, \
                mock.patch.object(generator, "gcloud") as auth, \
                contextlib.redirect_stdout(io.StringIO()):
            generator.main()
            confirmation.assert_not_called()
            request.assert_not_called()
            auth.assert_not_called()
        (self.root / records[0]["filename"]).write_bytes(b"corrupt")
        with self.assertRaisesRegex(ValueError, "differs from its index"):
            generator.main()

    def test_both_per_run_limits(self):
        for lengths, expected in (([100] * 12, 10), ([3000] * 10, 6)):
            with self.subTest(lengths=lengths):
                with tempfile.TemporaryDirectory() as folder, mock.patch.object(generator, "ROOT", Path(folder)):
                    original = self.root
                    self.root = Path(folder)
                    self.manifest(lengths)
                    self.root = original
                    with mock.patch("builtins.input", return_value="GENERATE"), \
                            mock.patch.object(generator, "gcloud", return_value="mock"), \
                            mock.patch.object(generator, "synthesize", return_value=b"fake mp3") as request, \
                            contextlib.redirect_stdout(io.StringIO()):
                        generator.main()
                        self.assertEqual(request.call_count, expected)

    def test_filename_and_request_size_validation(self):
        self.manifest([1])
        path = self.root / "manifest.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        data["recordings"][0]["text"] = "changed"
        path.write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Filename"):
            generator.read_manifest()
        self.manifest([5001])
        with self.assertRaisesRegex(ValueError, "5,000-byte"):
            generator.read_manifest()

    def test_identical_text_reuses_audio_across_identifiers(self):
        self.manifest([100, 100])
        path = self.root / "manifest.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        data["recordings"][1]["text"] = data["recordings"][0]["text"]
        data["recordings"][1]["filename"] = generator.expected_filename(data["recordings"][1])
        path.write_text(json.dumps(data), encoding="utf-8")
        with mock.patch("builtins.input", return_value="GENERATE"), \
                mock.patch.object(generator, "gcloud", return_value="mock"), \
                mock.patch.object(generator, "synthesize", return_value=b"fake mp3") as request, \
                contextlib.redirect_stdout(io.StringIO()):
            generator.main()
            self.assertEqual(request.call_count, 1)
        index = json.loads((self.root / "index.json").read_text(encoding="utf-8"))
        self.assertEqual(len(index["recordings"]), 2)
        self.assertEqual((self.root / data["recordings"][0]["filename"]).read_bytes(),
                         (self.root / data["recordings"][1]["filename"]).read_bytes())


if __name__ == "__main__":
    unittest.main()
