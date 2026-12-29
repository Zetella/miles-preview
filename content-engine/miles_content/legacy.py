"""Backward-compatible import from, and export to, the existing Miles formats.

Reads (never writes) index.html's embedded catalog, photos/credits.tsv and the
premium/ indexes and manifests. Exports reproduce the legacy shapes so the
current app keeps working unchanged. No network access.
"""

import csv
import hashlib
import json
import math
import re
from pathlib import Path

from . import schema
from .audio_keys import GEMINI_PROFILE, NEURAL2_PROFILE, PROFILES, cache_key

LEGACY_NOTE = "legacy: shipped in the application before the Content Engine"
LEGACY_INDEXES = (("premium/index.json", NEURAL2_PROFILE), ("premium/gemini-index.json", GEMINI_PROFILE))
FILE_PATTERN = re.compile(r"^premium/[a-z0-9._-]+\.mp3$")


def _slug(text):
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def _state(validation="human_approved", publication="published"):
    return ({"status": validation, "checkedAt": None, "checks": ["legacy-baseline"], "notes": LEGACY_NOTE},
            {"status": publication, "revision": 1, "publishedAt": None})


def cell_for(lon, lat):
    """1-degree cell used to shard published content (about 69 miles tall)."""
    return "{}{:02d}{}{:03d}".format("n" if lat >= 0 else "s", abs(math.floor(lat)),
                                     "e" if lon >= 0 else "w", abs(math.floor(lon)))


def _meters(a, b):
    r = 6371000
    p1, p2 = math.radians(a[1]), math.radians(b[1])
    h = (math.sin((p2 - p1) / 2) ** 2 +
         math.cos(p1) * math.cos(p2) * math.sin(math.radians(b[0] - a[0]) / 2) ** 2)
    return 2 * r * math.asin(math.sqrt(h))


def _json_after(html_lines, prefix):
    for line in html_lines:
        if line.startswith(prefix):
            return json.loads(line[len(prefix):].rstrip().rstrip(";"))
    raise ValueError(f"{prefix!r} not found in index.html")


def _imported_place_id(raw_id):
    return "ga-mary" if raw_id == "mary" else "sta-pack-" + raw_id


def import_legacy(root):
    root = Path(root)
    lines = (root / "index.html").read_text(encoding="utf-8").split("\n")
    catalog = _json_after(lines, "const D=")
    imported = _json_after(lines, "const imported=")
    lib = schema.new_library()
    lib["audioProfiles"] = [dict(p) for p in (NEURAL2_PROFILE, GEMINI_PROFILE)]
    places = {}

    def add_place(place):
        places[place["id"]] = place
        lib["places"].append(place)

    for index, site in enumerate(catalog["sites"]):
        validation, publication = _state()
        attrs = {"cat": site["cat"], "grade": site["grade"], "raw": site["raw"],
                 "parts": site["parts"], "legacyIndex": index}
        if site["key"] in catalog["features"]:
            attrs["feature"] = catalog["features"][site["key"]]
        add_place({"id": site["key"], "kind": "marker", "name": site["name"],
                   "location": site["p"], "legacyKeys": [site["key"]],
                   "cell": cell_for(*site["p"]), "attributes": attrs, "media": [],
                   "sources": [{"type": "curated", "url": site["url"]}],
                   "validation": validation, "publication": publication})

    curated = [p for p in lib["places"]]
    for index, row in enumerate(imported):
        raw_id, name, lon, lat, date, slug = row[:6]
        pid = _imported_place_id(raw_id)
        if pid in places:
            raise ValueError("duplicate legacy id " + pid)
        attrs = {"date": date, "legacyIndex": index}
        if len(row) > 6:
            attrs["history"], attrs["curious"] = row[6], row[7]
        for other in curated:
            if other["name"] == name and _meters(other["location"], [lon, lat]) < 50:
                attrs["suspectedDuplicateOf"] = other["id"]  # the app suppresses these at runtime
        validation, publication = _state("auto_passed")
        add_place({"id": pid, "kind": "marker", "name": name, "location": [lon, lat],
                   "legacyKeys": [pid], "cell": cell_for(lon, lat), "attributes": attrs,
                   "media": [], "sources": [{"type": "nrhp" if date else "wikipedia",
                                             "url": "https://en.wikipedia.org/wiki/" + slug}],
                   "validation": validation, "publication": publication})

    _import_photos(root, catalog, places)
    _import_narrations(root, catalog, lib, places)
    _import_audio(root, lib)
    _import_routes(catalog, lib)
    lib["legacy"] = {"exploreCloudManifestSites":
                     json.loads((root / "premium/explore-cloud-manifest.json").read_text("utf-8"))["sites"]}
    return lib


def _import_photos(root, catalog, places):
    path = root / "photos/credits.tsv"
    if not path.exists():
        return
    with path.open(encoding="utf-8", newline="") as handle:
        for row in csv.DictReader(handle, delimiter="\t"):
            key = catalog["sites"][int(row["Marker ID"])]["key"]  # numeric id is the catalog index
            places[key]["media"].append({
                "file": "photos/" + row["WebP file"], "author": row["Author"],
                "license": row["License"], "licenseUrl": row["License URL"],
                "source": row["Source"], "changes": row["Changes"]})


def _import_narrations(root, catalog, lib, places):
    manifest = json.loads((root / "premium/explore-cloud-manifest.json").read_text("utf-8"))
    slots = {}
    # Highway gates, regional areas and corridors are derived by the app at runtime, so the
    # catalog holds no coordinates for them. Register them as placeless records.
    for item in manifest["recordings"]:
        if item["id"] not in places:
            prefix = item["id"].split("-")[0]
            validation, publication = _state()
            place = {"id": item["id"], "kind": {"gate": "gate", "area": "area"}.get(prefix, "corridor"),
                     "name": item["title"], "location": None, "legacyKeys": [item["id"]],
                     "cell": "unlocated", "attributes": {"runtimeDerived": True}, "media": [],
                     "sources": [{"type": "curated"}], "validation": validation, "publication": publication}
            places[item["id"]] = place
            lib["places"].append(place)

    def add(place_id, experience, title, text, edition, depth, source_type="curated"):
        slot = (place_id, edition, depth)
        ordinal = slots.get(slot, 0)  # legacy data holds a few slots with two texts
        slots[slot] = ordinal + 1
        nid = schema.narration_id(place_id, edition, depth, ordinal)
        validation, publication = _state()
        lib["narrations"].append({
            "id": nid, "placeId": place_id, "experience": experience, "title": title,
            "text": text, "textSha256": schema.text_sha256(text), "language": "en-US",
            "variant": {"edition": edition, "depth": depth},
            "sources": [{"type": source_type}], "validation": validation, "publication": publication})

    for item in manifest["recordings"]:
        add(item["id"], item["mode"], item["title"], item["text"], item["edition"], item["depth"])
    for key, spoken in catalog["spoken"].items():
        if key in places:
            add(key, "explore", places[key]["name"], "\n\n".join(spoken.split("|")), "spoken", None)


def _import_audio(root, lib):
    by_text = {}
    for n in lib["narrations"]:
        by_text.setdefault((n["placeId"], n["text"]), []).append(n)
    order = 0
    for relative, profile in LEGACY_INDEXES:
        path = root / relative
        if not path.exists():
            continue
        for item in json.loads(path.read_text("utf-8"))["recordings"]:
            matches = by_text.get((item["id"], item["text"]))
            if not matches:
                raise ValueError(f"{relative}: audio for {item['id']} matches no narration")
            audio = root / item["file"]
            for narration in matches:
                lib["audio"].append({
                    "id": f"{profile['id']}/{narration['id']}", "narrationId": narration["id"],
                    "profileId": profile["id"], "tier": "premium",
                    "cacheKey": cache_key(profile, item["text"]), "status": "ready",
                    "file": item["file"], "sha256": item["audioSha256"],
                    "bytes": audio.stat().st_size if audio.exists() else 0,
                    "costMicroUsd": None, "generatedAt": None, "legacyOrder": order})
            order += 1


def _import_routes(catalog, lib):
    for route in catalog["routes"]:
        kind = "walking" if "on foot" in route["name"].lower() else "local"
        lib["routes"].append({
            "id": f"{_slug(route['city'])}-{_slug(route['name'])}", "name": route["name"],
            "city": route["city"], "journeyKind": kind,
            "geometry": {"type": "LineString", "coordinates": route["points"]},
            "stops": route["stops"]})


def verify_audio_files(root, lib):
    """Return problems for ready audio whose local file is missing or altered."""
    problems = []
    for asset in lib["audio"]:
        if asset["status"] != "ready" or not asset.get("file"):
            continue
        path = Path(root) / asset["file"]
        if not path.exists():
            problems.append(f"{asset['id']}: missing {asset['file']}")
        elif hashlib.sha256(path.read_bytes()).hexdigest() != asset["sha256"]:
            problems.append(f"{asset['id']}: checksum mismatch for {asset['file']}")
    return problems


# ---- Legacy exports -------------------------------------------------------

def export_sites(lib):
    """Rebuild the D.sites entries for the curated catalog, in original order."""
    rows = []
    for place in lib["places"]:
        attrs = place.get("attributes", {})
        if "parts" in attrs:
            rows.append((attrs["legacyIndex"], {
                "key": place["id"], "name": place["name"], "p": place["location"],
                "cat": attrs["cat"], "grade": attrs["grade"], "url": place["sources"][0]["url"],
                "raw": attrs["raw"], "parts": attrs["parts"]}))
    return [row for _, row in sorted(rows, key=lambda r: r[0])]


def export_audio_index(lib, profile_id):
    """Rebuild premium/index.json or premium/gemini-index.json content."""
    profile = PROFILES[profile_id]
    narrations = {n["id"]: n for n in lib["narrations"]}
    seen, records = set(), []
    for asset in sorted((a for a in lib["audio"] if a["profileId"] == profile_id and a["status"] == "ready"),
                        key=lambda a: a.get("legacyOrder", 0)):
        narration = narrations[asset["narrationId"]]
        identity = (narration["placeId"], narration["text"])
        if identity in seen:
            continue
        seen.add(identity)
        records.append({"id": narration["placeId"], "text": narration["text"],
                        "file": asset["file"], "audioSha256": asset["sha256"]})
    if profile["provider"] == "gemini":
        header = {"version": 1, "model": profile["model"], "voice": profile["voice"],
                  "language": profile["language"], "style": profile["style"],
                  "audioEncoding": profile["encoding"]}
    else:
        header = {"version": 1, "voice": profile["voice"], "language": profile["language"],
                  "speakingRate": profile["speakingRate"], "audioEncoding": profile["encoding"]}
    return {**header, "recordings": records}


def export_audio_index_files(lib, profile_id):
    """Return {filename: bytes} matching the legacy .json/.js pair byte for byte."""
    encoded = json.dumps(export_audio_index(lib, profile_id), ensure_ascii=True, indent=2).encode("utf-8")
    prefix = "window.MilesGeminiIndex = " if profile_id == GEMINI_PROFILE["id"] else "window.MilesPremiumIndex = "
    stem = "gemini-index" if profile_id == GEMINI_PROFILE["id"] else "index"
    return {stem + ".json": encoded + b"\n", stem + ".js": prefix.encode() + encoded + b";\n"}


def export_cloud_manifest(lib):
    """Rebuild premium/explore-cloud-manifest.json (the approved Explore narration list)."""
    recordings = []
    for n in lib["narrations"]:
        variant = n.get("variant", {})
        if n["experience"] == "explore" and variant.get("edition") != "spoken":
            recordings.append({"id": n["placeId"], "title": n["title"], "text": n["text"],
                               "mode": n["experience"], "edition": variant["edition"],
                               "depth": variant["depth"]})
    return {"sites": lib.get("legacy", {}).get("exploreCloudManifestSites", 0), "recordings": recordings}
