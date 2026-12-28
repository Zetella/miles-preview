#!/usr/bin/env python3
"""Generate the optional Miles premium audio pack from this folder's manifest."""

import base64
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
import zipfile


ROOT = Path(__file__).resolve().parent
VOICE = "en-US-Neural2-D"
LANGUAGE = "en-US"
RATE = 0.95
ENCODING = "MP3"
MAX_NEW = 10
MAX_CHARACTERS = 20_000
PRICE_PER_MILLION = 16
FILENAME = re.compile(r"^[a-z0-9][a-z0-9._-]*\.mp3$")
IDENTIFIER = re.compile(r"^[a-z0-9][a-z0-9-]*$")


def digest(data):
    return hashlib.sha256(data).hexdigest()


def expected_filename(item):
    identity = f"{VOICE}\n{LANGUAGE}\n0.95\n{ENCODING}\n{item['text']}"
    return f"{item['id']}-{digest(identity.encode('utf-8'))[:20]}.mp3"


def atomic_write(path, data):
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as output:
            temporary = Path(output.name)
            output.write(data)
        os.replace(temporary, path)
    finally:
        if temporary is not None and temporary.exists():
            temporary.unlink()


def read_manifest():
    manifest = json.loads((ROOT / "manifest.json").read_text(encoding="utf-8"))
    if not isinstance(manifest, dict):
        raise ValueError("Manifest must be an object.")
    if (manifest.get("voice"), manifest.get("language"), manifest.get("speakingRate"),
            manifest.get("audioEncoding")) != (VOICE, LANGUAGE, RATE, ENCODING):
        raise ValueError("Manifest voice settings do not match the generator.")
    records = manifest.get("recordings")
    if not isinstance(records, list):
        raise ValueError("Manifest recordings must be a list.")
    identifiers = set()
    for item in records:
        if not isinstance(item, dict):
            raise ValueError("Invalid manifest recording.")
        name, text, filename = item.get("id"), item.get("text"), item.get("filename")
        if not isinstance(name, str) or not IDENTIFIER.fullmatch(name) or name in identifiers:
            raise ValueError(f"Invalid or duplicate recording identifier: {name!r}")
        if not isinstance(text, str) or not text.strip():
            raise ValueError(f"Missing narration text for {name}.")
        if len(text.encode("utf-8")) > 5000:
            raise ValueError(f"{name} exceeds Google's 5,000-byte request limit.")
        if not isinstance(filename, str) or not FILENAME.fullmatch(filename) or filename != expected_filename(item):
            raise ValueError(f"Filename for {name} must match its exact text and settings.")
        identifiers.add(name)
    return records


def load_index():
    path = ROOT / "index.json"
    if not path.exists():
        return []
    index = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(index, dict):
        raise ValueError("Existing index must be an object.")
    if (index.get("version"), index.get("voice"), index.get("language"),
            index.get("speakingRate"), index.get("audioEncoding")) != (1, VOICE, LANGUAGE, RATE, ENCODING):
        raise ValueError("Existing index has incompatible settings; preserve it and use a separate folder.")
    if not isinstance(index.get("recordings"), list):
        raise ValueError("Existing index has invalid recordings.")
    valid = []
    for item in index["recordings"]:
        if not isinstance(item, dict):
            raise ValueError("Existing index has an invalid recording.")
        name, text, file, checksum = (item.get(k) for k in ("id", "text", "file", "audioSha256"))
        if (not isinstance(name, str) or not IDENTIFIER.fullmatch(name) or
                not isinstance(text, str) or not isinstance(file, str) or
                not file.startswith("premium/") or
                not FILENAME.fullmatch(file[8:]) or
                file[8:] != expected_filename({"id": name, "text": text}) or
                not isinstance(checksum, str) or not re.fullmatch(r"[a-f0-9]{64}", checksum)):
            raise ValueError("Existing index has an invalid recording entry.")
        audio = ROOT / file[8:]
        if not audio.exists():
            print(f"Missing cached audio: {audio.name}; it will not be indexed.")
        elif digest(audio.read_bytes()) != checksum:
            raise ValueError(f"Cached audio differs from its index: {audio.name}. Preserve or move it before retrying.")
        else:
            valid.append(item)
    return valid


def save_index(records):
    index = {"version": 1, "voice": VOICE, "language": LANGUAGE,
             "speakingRate": RATE, "audioEncoding": ENCODING, "recordings": records}
    encoded = json.dumps(index, ensure_ascii=True, indent=2).encode("utf-8")
    atomic_write(ROOT / "index.json", encoded + b"\n")
    atomic_write(ROOT / "index.js", b"window.MilesPremiumIndex = " + encoded + b";\n")


def gcloud(*args):
    try:
        result = subprocess.run(["gcloud", *args], check=True, text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except (OSError, subprocess.CalledProcessError) as error:
        raise RuntimeError(f"gcloud {' '.join(args)} failed; check Cloud Shell authentication and project settings.") from error
    value = result.stdout.strip()
    if not value or value == "(unset)":
        raise RuntimeError(f"gcloud {' '.join(args)} returned no value; configure the active account and project.")
    return value


def synthesize(text, token, project):
    payload = json.dumps({
        "input": {"text": text},
        "voice": {"languageCode": LANGUAGE, "name": VOICE},
        "audioConfig": {"audioEncoding": ENCODING, "speakingRate": RATE},
    }).encode("utf-8")
    request = urllib.request.Request(
        "https://texttospeech.googleapis.com/v1/text:synthesize", data=payload,
        headers={"Authorization": "Bearer " + token, "Content-Type": "application/json",
                 "X-Goog-User-Project": project}, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            result = json.load(response)
    except urllib.error.HTTPError as error:
        raise RuntimeError(f"Text-to-Speech returned HTTP {error.code}; check API enablement, billing and account permissions.") from error
    audio = base64.b64decode(result["audioContent"], validate=True)
    if not audio:
        raise ValueError("Text-to-Speech returned empty audio.")
    return audio


def package(records):
    target = ROOT / "miles-premium-audio.zip"
    with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name in ("index.js", "index.json"):
            archive.write(ROOT / name, "premium/" + name)
        for item in records:
            archive.write(ROOT / item["file"][8:], item["file"])
    print(f"Download: {target}")


def main():
    manifest = read_manifest()
    cached = load_index()
    existing = {(item["id"], item["text"], item["file"]) for item in cached}
    by_text = {item["text"]: item for item in cached}
    pending = []
    pending_texts = set()
    copies = []
    matched = 0
    deferred = 0
    total = 0
    for item in manifest:
        if (item["id"], item["text"], "premium/" + item["filename"]) in existing:
            matched += 1
            continue
        if (ROOT / item["filename"]).exists():
            raise ValueError(f"Unverified audio exists: {item['filename']}. Preserve or move it before retrying.")
        if item["text"] in by_text or item["text"] in pending_texts:
            copies.append(item)
            continue
        count = len(item["text"])
        if len(pending) >= MAX_NEW or total + count > MAX_CHARACTERS:
            print(f"Deferred by this run's limit: {item['id']}")
            deferred += 1
            continue
        pending.append(item)
        pending_texts.add(item["text"])
        total += count
    print(f"Cached: {matched}; reused by text: {len(copies)}; new recordings: {len(pending)}; deferred: {deferred}.")
    print(f"New input: {total:,} characters (maximum {MAX_CHARACTERS:,} per run).")
    print(f"Estimated cost at ${PRICE_PER_MILLION}/million: ${total * PRICE_PER_MILLION / 1_000_000:.6f} USD, before taxes.")
    print("This assumes no free quota. Actual charges depend on your account and current Google pricing.")
    if pending:
        if input("Type GENERATE to authorize these paid API requests: ").strip() != "GENERATE":
            print("Cancelled; no API requests made.")
            return
        project = gcloud("config", "get-value", "project")
        token = gcloud("auth", "print-access-token")
        for item in pending:
            print(f"Generating {item['id']} ({len(item['text']):,} characters)...", flush=True)
            audio = synthesize(item["text"], token, project)
            atomic_write(ROOT / item["filename"], audio)
            entry = {"id": item["id"], "text": item["text"],
                     "file": "premium/" + item["filename"], "audioSha256": digest(audio)}
            cached.append(entry)
            by_text[item["text"]] = entry
            save_index(cached)
    else:
        print("No new recordings requested.")
    for item in copies:
        source = by_text[item["text"]]
        audio = (ROOT / source["file"][8:]).read_bytes()
        if digest(audio) != source["audioSha256"]:
            raise ValueError(f"Cached audio changed during generation: {source['file']}.")
        if (ROOT / item["filename"]).exists():
            raise ValueError(f"Unverified audio exists: {item['filename']}. Preserve or move it before retrying.")
        atomic_write(ROOT / item["filename"], audio)
        cached.append({"id": item["id"], "text": item["text"],
                       "file": "premium/" + item["filename"], "audioSha256": source["audioSha256"]})
        save_index(cached)
    save_index(cached)
    package(cached)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as error:
        print(f"Generation stopped: {error}", file=sys.stderr)
        sys.exit(1)
