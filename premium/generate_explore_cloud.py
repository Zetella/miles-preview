#!/usr/bin/env python3
"""Generate and publish only the approved standard Explore narration library.
Run from Cloud Shell. No credentials or private stories are uploaded.
"""
import argparse
import json
import re
import subprocess
import tempfile
from pathlib import Path

from generate_gemini import MODEL, VOICE, STYLE, sha, synthesize, gcloud, filename

ROOT = Path(__file__).resolve().parent
BUCKET = "gs://miles-audio-90aeff5c/explore/"
INDEX = BUCKET + "index.json"
CACHE = ROOT / "gemini-build"


def storage(*args, capture=False):
    cmd = ["gcloud", "storage", *args]
    return subprocess.run(cmd, check=True, text=True, stdout=subprocess.PIPE if capture else None).stdout


def load_index(path):
    storage("cp", INDEX, str(path))
    data = json.loads(path.read_text())
    if (data.get("model"), data.get("voice"), data.get("style"), data.get("language"),
            data.get("audioEncoding"), data.get("version")) != (MODEL, VOICE, STYLE, "en-US", "MP3", 1):
        raise ValueError("Cloud index settings do not match the approved narrator.")
    if not isinstance(data.get("recordings"), list):
        raise ValueError("Invalid index")
    return data


def verified_audio(path):
    audio = path.read_bytes()
    if len(audio) < 1000 or not (audio.startswith(b"ID3") or audio[0] == 255 and audio[1] & 224 == 224):
        raise ValueError("Invalid MP3: " + path.name)
    return audio


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=25, choices=range(1, 51), metavar="1-50",
                        help="Maximum new recordings per batch (default 25).")
    args = parser.parse_args()
    manifest = json.loads((ROOT / "explore-cloud-manifest.json").read_text())
    items = manifest["recordings"]
    if len(items) != 199 or any(r.get("mode") != "explore" or
            not re.fullmatch(r"[A-Za-z0-9-]+", r["id"]) or
            not isinstance(r.get("text"), str) or not 0 < len(r["text"]) <= 5000 for r in items):
        raise ValueError("Unexpected manifest; refusing generation.")
    # Prioritize the alternate Fort story, then St Augustine default stories.
    items = sorted(items, key=lambda r: (0 if r["edition"] != "original" else
        1 if r["depth"] == 2 and r["id"].startswith("sta-") else
        2 if r["depth"] == 2 else 3 if r["id"].startswith("sta-") else 4))
    CACHE.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        index_path = Path(tmp) / "index.json"
        index = load_index(index_path)
        entries = index["recordings"]
        known = {(r["id"], r["text"]) for r in entries}
        remote = set(storage("ls", BUCKET, capture=True).splitlines())
        pending = [r for r in items if (r["id"], r["text"]) not in known]
        batch = pending[:args.limit]
        # Only estimate files not already present remotely or locally with a valid checksum.
        def local_ok(path):
            check = path.with_suffix(".sha256")
            return path.is_file() and check.is_file() and sha(verified_audio(path)) == check.read_text().strip()
        def file_for(r):
            return CACHE / filename(r).lower()
        needs_tts = [r for r in batch if BUCKET+file_for(r).name not in remote and not local_ok(file_for(r))]
        words = sum(len(r["text"].split()) for r in needs_tts)
        estimate = words / 100 * 60 * 25 * 18 / 1e6
        print(f"Published: {len(items)-len(pending)}/{len(items)}. Remaining: {len(pending)}.")
        print(f"This batch: {len(batch)} records, up to {len(needs_tts)} new synthesis requests.")
        print(f"Conservative typical audio estimate at Jan 2027 rates: ${estimate:.2f} plus input/storage; not a hard cap.")
        if not batch:
            print("All standard Explore variants are published.")
            return
        if input("Type GENERATE to authorize this batch (including billable synthesis and uploads): ").strip() != "GENERATE":
            print("Cancelled; no synthesis or uploads made.")
            return
        project = gcloud("config", "get-value", "project")
        if project != "project-90aeff5c-ae37-49cf-878":
            raise ValueError("Select the Miles Google Cloud project first.")
        for item in batch:
            path = file_for(item)
            remote_path = BUCKET + path.name
            if remote_path in remote:
                print("Reusing cloud object", item["id"], flush=True)
                storage("cp", remote_path, str(path))
                audio = verified_audio(path)
            else:
                if local_ok(path):
                    print("Reusing local recording", item["id"], flush=True)
                    audio = verified_audio(path)
                else:
                    print("Generating", item["id"], item["edition"], item["depth"], flush=True)
                    audio = synthesize(item, project, gcloud("auth", "print-access-token"))
                    path.write_bytes(audio)
                    path.with_suffix(".sha256").write_text(sha(audio))
                storage("cp", "--no-clobber", "--content-type=audio/mpeg",
                        "--cache-control=public,max-age=31536000,immutable", str(path), remote_path)
                remote.add(remote_path)
            path.with_suffix(".sha256").write_text(sha(audio))
            entries.append({"id": item["id"], "text": item["text"], "file": "premium/"+path.name,
                            "audioSha256": sha(audio)})
            # Publish only after the corresponding object is uploaded. Run one generator at a time.
            index_path.write_text(json.dumps(index, ensure_ascii=True, indent=2)+"\n")
            storage("cp", "--content-type=application/json", "--cache-control=no-cache", str(index_path), INDEX)
        print(f"Batch complete. {len(pending)-len(batch)} standard Explore variants remain.")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as exc:
        raise SystemExit("Stopped: " + str(exc))
