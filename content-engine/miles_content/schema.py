"""Centralized, versioned Miles content schema (v1) and validator.

This module is the single source of truth. schema/miles-content.v1.schema.json
is generated from it (see json_schema()) and a test keeps the two in sync.
Standard library only, matching the existing premium/ tooling.
"""

import hashlib
import re

SCHEMA_VERSION = "1.0.0"  # major = breaking, minor = additive. Readers accept the same major.
LIBRARY_KIND = "miles.content.library"

EXPERIENCES = ("explore", "imagine", "create")
JOURNEY_KINDS = ("highway", "local", "walking")
PLACE_KINDS = ("marker", "area", "gate", "corridor")
LOCATED_KINDS = ("marker",)  # other kinds may be placeless until the app/engine resolves them
SOURCE_TYPES = ("curated", "wikipedia", "wikidata", "openstreetmap", "nrhp", "gnis", "nps",
                "state_encyclopedia", "historical_society", "generated", "user")
VALIDATION_STATUSES = ("unvalidated", "auto_passed", "flagged", "human_approved", "rejected")
PUBLICATION_STATUSES = ("draft", "staged", "published", "withdrawn")
AUDIO_STATUSES = ("planned", "queued", "generating", "ready", "failed", "retired")
AUDIO_TIERS = ("premium", "standard")
AUDIO_PROVIDERS = ("neural2", "gemini", "gemini-cloud")

# Publication gates. A record may only be published once validation allows it.
PUBLISHABLE_VALIDATION = ("auto_passed", "human_approved")

ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
SHA256 = re.compile(r"^[a-f0-9]{64}$")
CACHE_KEY = re.compile(r"^[a-f0-9]{20}$")


def text_sha256(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def narration_id(place_id, edition, depth, ordinal=0):
    """Stable slot id. ordinal > 0 distinguishes extra texts legacy data holds for one slot."""
    base = f"{place_id}:{edition}:{'any' if depth is None else depth}"
    return base if not ordinal else f"{base}~{ordinal}"


def _status(values):
    return {"type": "string", "enum": list(values)}


def json_schema():
    """Return the JSON Schema (draft 2020-12) describing a library document."""
    string, number, integer = {"type": "string"}, {"type": "number"}, {"type": "integer"}
    nullable_string = {"type": ["string", "null"]}
    validation = {"type": "object", "required": ["status"], "properties": {
        "status": _status(VALIDATION_STATUSES),
        "checkedAt": nullable_string,
        "checks": {"type": "array", "items": string},
        "notes": string}}
    publication = {"type": "object", "required": ["status"], "properties": {
        "status": _status(PUBLICATION_STATUSES),
        "revision": integer,
        "publishedAt": nullable_string}}
    source = {"type": "object", "required": ["type"], "properties": {
        "type": _status(SOURCE_TYPES), "ref": string, "url": string,
        "license": string, "attribution": string, "retrievedAt": nullable_string}}
    audio = {"type": "object",
             "required": ["id", "narrationId", "profileId", "tier", "cacheKey", "status"],
             "properties": {
                 "id": string, "narrationId": string, "profileId": string,
                 "tier": _status(AUDIO_TIERS), "cacheKey": string,
                 "status": _status(AUDIO_STATUSES), "file": string, "url": string,
                 "sha256": string, "bytes": integer,
                 "costMicroUsd": {"type": ["integer", "null"]},
                 "generatedAt": nullable_string}}
    narration = {"type": "object",
                 "required": ["id", "placeId", "experience", "text", "textSha256",
                              "validation", "publication"],
                 "properties": {
                     "id": string, "placeId": string, "experience": _status(EXPERIENCES),
                     "title": string, "text": string, "textSha256": string, "language": string,
                     "variant": {"type": "object", "properties": {
                         "edition": string, "depth": {"type": ["string", "integer", "null"]}}},
                     "sources": {"type": "array", "items": source},
                     "validation": validation, "publication": publication}}
    place = {"type": "object",
             "required": ["id", "kind", "name", "location", "validation", "publication"],
             "properties": {
                 "id": string, "kind": _status(PLACE_KINDS), "name": string,
                 "location": {"type": ["array", "null"], "items": number, "minItems": 2, "maxItems": 2,
                              "description": "[longitude, latitude]; null only for non-marker kinds"},
                 "legacyKeys": {"type": "array", "items": string},
                 "cell": string,
                 "attributes": {"type": "object"},
                 "media": {"type": "array", "items": {"type": "object"}},
                 "sources": {"type": "array", "items": source},
                 "validation": validation, "publication": publication}}
    route = {"type": "object", "required": ["id", "name", "journeyKind"], "properties": {
        "id": string, "name": string, "city": string, "journeyKind": _status(JOURNEY_KINDS),
        "geometry": {"type": "object"}, "stops": {"type": "array"}}}
    profile = {"type": "object", "required": ["id", "provider", "voice", "language", "encoding"],
               "properties": {"id": string, "provider": _status(AUDIO_PROVIDERS),
                              "model": string, "voice": string, "style": string,
                              "language": string, "speakingRate": number,
                              "encoding": string, "sampleRate": integer}}
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": "https://miles.example/schema/miles-content.v1.schema.json",
        "title": "Miles content library",
        "type": "object",
        "required": ["kind", "schemaVersion", "libraryRevision", "places", "narrations",
                     "audio", "audioProfiles", "routes"],
        "properties": {
            "kind": {"const": LIBRARY_KIND},
            "schemaVersion": {"type": "string", "pattern": r"^1\.\d+\.\d+$"},
            "libraryRevision": integer,
            "generatedAt": nullable_string,
            "places": {"type": "array", "items": place},
            "narrations": {"type": "array", "items": narration},
            "audio": {"type": "array", "items": audio},
            "audioProfiles": {"type": "array", "items": profile},
            "routes": {"type": "array", "items": route}}}


def new_library():
    return {"kind": LIBRARY_KIND, "schemaVersion": SCHEMA_VERSION, "libraryRevision": 1,
            "generatedAt": None, "places": [], "narrations": [], "audio": [],
            "audioProfiles": [], "routes": []}


def _check_status_block(errors, where, block, allowed, name):
    if not isinstance(block, dict) or block.get("status") not in allowed:
        errors.append(f"{where}: invalid {name} status")


def _check_sources(errors, where, sources):
    for source in sources or []:
        if not isinstance(source, dict) or source.get("type") not in SOURCE_TYPES:
            errors.append(f"{where}: invalid source type")


def validate_library(library):
    """Return a list of error strings; an empty list means the document is valid."""
    errors = []
    if not isinstance(library, dict) or library.get("kind") != LIBRARY_KIND:
        return ["not a Miles content library"]
    version = str(library.get("schemaVersion", ""))
    if version.split(".")[0] != SCHEMA_VERSION.split(".")[0]:
        return [f"unsupported schema version {version!r}"]
    for field in ("places", "narrations", "audio", "audioProfiles", "routes"):
        if not isinstance(library.get(field), list):
            errors.append(f"{field} must be a list")
    if errors:
        return errors

    place_ids, narration_ids, audio_ids, profile_ids = set(), set(), set(), set()
    for place in library["places"]:
        pid = place.get("id")
        where = f"place {pid!r}"
        if not isinstance(pid, str) or not ID_PATTERN.fullmatch(pid):
            errors.append(f"{where}: invalid id")
        elif pid in place_ids:
            errors.append(f"{where}: duplicate id")
        place_ids.add(pid)
        loc = place.get("location")
        if loc is None:
            if place.get("kind") in LOCATED_KINDS:
                errors.append(f"{where}: markers need a location")
        elif (not isinstance(loc, list) or len(loc) != 2 or
                not all(isinstance(v, (int, float)) for v in loc) or
                abs(loc[0]) > 180 or abs(loc[1]) > 90):
            errors.append(f"{where}: invalid location")
        if place.get("kind") not in PLACE_KINDS:
            errors.append(f"{where}: invalid kind")
        if not isinstance(place.get("name"), str) or not place["name"].strip():
            errors.append(f"{where}: missing name")
        _check_status_block(errors, where, place.get("validation"), VALIDATION_STATUSES, "validation")
        _check_status_block(errors, where, place.get("publication"), PUBLICATION_STATUSES, "publication")
        _check_sources(errors, where, place.get("sources"))
        _publication_gate(errors, where, place)

    for profile in library["audioProfiles"]:
        if profile.get("provider") not in AUDIO_PROVIDERS or not profile.get("id"):
            errors.append(f"audio profile {profile.get('id')!r}: invalid")
        profile_ids.add(profile.get("id"))

    for item in library["narrations"]:
        nid = item.get("id")
        where = f"narration {nid!r}"
        if nid in narration_ids:
            errors.append(f"{where}: duplicate id")
        narration_ids.add(nid)
        if item.get("placeId") not in place_ids:
            errors.append(f"{where}: unknown place")
        if item.get("experience") not in EXPERIENCES:
            errors.append(f"{where}: invalid experience")
        text = item.get("text")
        if not isinstance(text, str) or not text.strip():
            errors.append(f"{where}: missing text")
        elif item.get("textSha256") != text_sha256(text):
            errors.append(f"{where}: textSha256 does not match text")
        _check_status_block(errors, where, item.get("validation"), VALIDATION_STATUSES, "validation")
        _check_status_block(errors, where, item.get("publication"), PUBLICATION_STATUSES, "publication")
        _check_sources(errors, where, item.get("sources"))
        _publication_gate(errors, where, item)

    narrations = {n["id"]: n for n in library["narrations"] if "id" in n}
    seen_cache = set()
    for asset in library["audio"]:
        aid = asset.get("id")
        where = f"audio {aid!r}"
        if aid in audio_ids:
            errors.append(f"{where}: duplicate id")
        audio_ids.add(aid)
        if asset.get("narrationId") not in narrations:
            errors.append(f"{where}: unknown narration")
        if asset.get("profileId") not in profile_ids:
            errors.append(f"{where}: unknown profile")
        if asset.get("tier") not in AUDIO_TIERS or asset.get("status") not in AUDIO_STATUSES:
            errors.append(f"{where}: invalid tier or status")
        if not isinstance(asset.get("cacheKey"), str) or not CACHE_KEY.fullmatch(asset["cacheKey"]):
            errors.append(f"{where}: invalid cacheKey")
        # Duplicate prevention at the data level: one asset per (profile, cache key).
        pair = (asset.get("profileId"), asset.get("cacheKey"), asset.get("narrationId"))
        if pair in seen_cache:
            errors.append(f"{where}: duplicate audio for the same narration and settings")
        seen_cache.add(pair)
        if asset.get("status") == "ready":
            if not SHA256.fullmatch(str(asset.get("sha256", ""))) or not (asset.get("file") or asset.get("url")):
                errors.append(f"{where}: ready audio needs sha256 and file or url")
    return errors


def _publication_gate(errors, where, record):
    published = (record.get("publication") or {}).get("status") == "published"
    status = (record.get("validation") or {}).get("status")
    if published and status not in PUBLISHABLE_VALIDATION:
        errors.append(f"{where}: published without passing validation")
