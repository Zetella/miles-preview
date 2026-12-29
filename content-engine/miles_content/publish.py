"""Static publication layout: content that can be updated without rebuilding the app.

manifest.json is the only mutable file (served no-cache). Everything it points to is
content-addressed (name contains a hash) and can be cached forever. The app fetches the
manifest, then only the shards for the cells it needs.
"""

import hashlib
import json
import os
import tempfile
from pathlib import Path

from . import schema

MANIFEST_KIND = "miles.content.manifest"


def atomic_write(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(data)
        os.replace(temporary, path)
    finally:
        if temporary is not None and temporary.exists():
            temporary.unlink()


def _encode(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _content_name(stem, data):
    return f"{stem}.{hashlib.sha256(data).hexdigest()[:12]}.json"


def _published(records):
    return [r for r in records if r["publication"]["status"] == "published"]


def publish(library, out_dir, generated_at=None):
    """Write only published records. Returns the manifest dict. Idempotent."""
    out = Path(out_dir)
    places = {p["id"]: p for p in _published(library["places"])}
    narrations = [n for n in _published(library["narrations"]) if n["placeId"] in places]
    narration_ids = {n["id"] for n in narrations}
    audio = [a for a in library["audio"] if a["status"] == "ready" and a["narrationId"] in narration_ids]
    shards, by_cell = [], {}
    for place in places.values():
        by_cell.setdefault(place.get("cell") or "unlocated", []).append(place)
    for cell, cell_places in sorted(by_cell.items()):
        ids = {p["id"] for p in cell_places}
        mine = [n for n in narrations if n["placeId"] in ids]
        nids = {n["id"] for n in mine}
        data = _encode({"cell": cell, "places": cell_places, "narrations": mine,
                        "audio": [a for a in audio if a["narrationId"] in nids]})
        path = "places/" + _content_name(cell, data)
        atomic_write(out / path, data)
        shards.append({"cell": cell, "path": path, "places": len(cell_places),
                       "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)})
    routes = _encode(library["routes"])
    routes_path = "routes/" + _content_name("routes", routes)
    atomic_write(out / routes_path, routes)
    manifest = {"kind": MANIFEST_KIND, "schemaVersion": schema.SCHEMA_VERSION,
                "libraryRevision": library["libraryRevision"], "generatedAt": generated_at,
                "audioProfiles": library["audioProfiles"], "shards": shards,
                "routes": {"path": routes_path, "sha256": hashlib.sha256(routes).hexdigest()}}
    atomic_write(out / "manifest.json", json.dumps(manifest, indent=2, sort_keys=True).encode() + b"\n")
    return manifest


def load_published(directory):
    """Rebuild an in-memory library from a published directory, verifying every checksum."""
    base = Path(directory)
    manifest = json.loads((base / "manifest.json").read_text("utf-8"))
    if manifest.get("kind") != MANIFEST_KIND or \
            manifest["schemaVersion"].split(".")[0] != schema.SCHEMA_VERSION.split(".")[0]:
        raise ValueError("unsupported manifest")
    lib = schema.new_library()
    lib["libraryRevision"] = manifest["libraryRevision"]
    lib["audioProfiles"] = manifest["audioProfiles"]
    for shard in manifest["shards"]:
        data = (base / shard["path"]).read_bytes()
        if hashlib.sha256(data).hexdigest() != shard["sha256"]:
            raise ValueError("checksum mismatch: " + shard["path"])
        part = json.loads(data)
        for field in ("places", "narrations", "audio"):
            lib[field].extend(part[field])
    routes = (base / manifest["routes"]["path"]).read_bytes()
    if hashlib.sha256(routes).hexdigest() != manifest["routes"]["sha256"]:
        raise ValueError("checksum mismatch: routes")
    lib["routes"] = json.loads(routes)
    return lib
