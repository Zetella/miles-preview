#!/usr/bin/env python3
"""Opt-in, resumable Gemini audio pilot for the six existing Explore stories.

Run in Cloud Shell with an active Google Cloud project. Does not modify
the live Neural2 index or upload anything to GitHub.
"""
import base64
import hashlib
import json
import re
import subprocess
import sys
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
OUTPUT = ROOT / "gemini-build"
MODEL = "gemini-3.8-flash-tts"
VOICE = "Algieba"
STYLE = ("Friendly, confident local tour guide. Conversational, enthusiastic, "
         "knowledgeable, with clear projection and natural pacing. "
         "No whispering or exaggerated drama.")
IDS = ("sta-fort", "sta-cemetery", "sta-school", "sta-house", "sta-alcazar", "sta-ponce")


def sha(data):
    return hashlib.sha256(data).hexdigest()


def filename(item):
    settings = json.dumps([MODEL, VOICE, STYLE, "MP3", 44100, item["text"]],
                          ensure_ascii=False).encode("utf-8")
    return f"gemini-{item['id']}-{sha(settings)[:20]}.mp3"


def gcloud(*args):
    value = subprocess.check_output(["gcloud", *args], text=True).strip()
    if not value or value == "(unset)":
        raise RuntimeError("Set your Google Cloud project/account first.")
    return value


def synthesize(item, project, token):
    body = {"contents": [{"role": "user", "parts": [
        {"text": item["text"], "speechMetadata": {"style": STYLE}}]}],
        "generationConfig": {"responseModalities": ["AUDIO"],
            "speechConfig": {"voiceConfig": {"voice": VOICE}},
            "responseFormat": [{"audio": {"mimeType": "AUDIO_MP3", "sampleRate": 44100}}]}}
    url = (f"https://aiplatform.googleapis.com/v1/projects/{project}/locations/global/"
           f"publishers/google/models/{MODEL}:generateContent")
    request = urllib.request.Request(url, data=json.dumps(body).encode(),
        headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=180) as response:
            result = json.load(response)
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"Google HTTP {exc.code}: {exc.read().decode(errors='replace')[:500]}") from exc
    candidate = result["candidates"][0]
    if candidate.get("finishReason") not in (None, "STOP"):
        raise RuntimeError("Narration incomplete: " + str(candidate.get("finishReason")))
    part = next(p["inlineData"] for p in candidate["content"]["parts"] if "inlineData" in p)
    if part.get("mimeType", "").split(";")[0] not in ("audio/mp3", "audio/mpeg"):
        raise RuntimeError("Expected MP3, got " + str(part.get("mimeType")))
    audio = base64.b64decode(part["data"], validate=True)
    if len(audio) < 1000 or not (audio.startswith(b"ID3") or audio[0] == 255 and audio[1] & 224 == 224):
        raise RuntimeError("Invalid or empty MP3")
    return audio


def main():
    source = json.loads((ROOT / "manifest.json").read_text())
    items = [r for r in source["recordings"] if r["id"] in IDS]
    if len(items) != len(IDS) or {r["id"] for r in items} != set(IDS):
        raise RuntimeError("Expected exactly six pilot stories.")
    if sum(len(r["text"]) for r in items) > 20000:
        raise RuntimeError("Pilot text limit exceeded.")
    OUTPUT.mkdir(exist_ok=True)
    pending = []
    records = []
    for item in items:
        path = OUTPUT / filename(item)
        checksum = path.with_suffix(".sha256")
        if path.exists() and checksum.exists() and sha(path.read_bytes()) == checksum.read_text().strip():
            records.append((item, path))
        else:
            pending.append(item)
    words = sum(len(r["text"].split()) for r in pending)
    # Conservative 100-150 words/min, 25 audio tokens/sec; rates $9/$18 per million.
    estimate = words / 100 * 60 * 25 * 18 / 1000000
    print(f"Pilot: {len(pending)} new, {len(records)} cached.")
    print(f"Estimated upper typical audio cost at Jan 2027 rates: ${estimate:.2f}, plus small text cost; not a hard cap.")
    if pending:
        if input("Type GENERATE to authorize these paid requests: ").strip() != "GENERATE":
            print("Cancelled; no synthesis requests made.")
            return
        project = gcloud("config", "get-value", "project")
        if not re.fullmatch(r"[a-zA-Z0-9_-]+", project):
            raise RuntimeError("Unexpected project identifier.")
        token = gcloud("auth", "print-access-token")
        for item in pending:
            print("Generating", item["id"], flush=True)
            audio = synthesize(item, project, token)
            path = OUTPUT / filename(item)
            path.write_bytes(audio)
            path.with_suffix(".sha256").write_text(sha(audio))
            records.append((item, path))
    entries = [{"id": item["id"], "text": item["text"], "file": "premium/" + path.name,
                "audioSha256": sha(path.read_bytes())} for item, path in records]
    index = {"version": 1, "model": MODEL, "voice": VOICE, "language": "en-US",
             "style": STYLE, "audioEncoding": "MP3", "recordings": entries}
    encoded = json.dumps(index, ensure_ascii=True, indent=2).encode()
    target = ROOT / "miles-gemini-pilot.zip"
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("premium/gemini-index.json", encoded + b"\n")
        archive.writestr("premium/gemini-index.js", b"window.MilesGeminiIndex = " + encoded + b";\n")
        for item, path in records:
            archive.write(path, "premium/" + path.name)
    print("Download:", target)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError, KeyError, StopIteration, subprocess.SubprocessError) as exc:
        print("Stopped:", exc, file=sys.stderr)
        sys.exit(1)
