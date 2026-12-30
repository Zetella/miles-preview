"""Phase 3B: persistent Imagine worldbuilding and world-specific narration drafts."""

from __future__ import annotations

import copy
import hashlib
import json
import math
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, Protocol, Sequence

from . import schema, editorial
from .publish import atomic_write
from .jobs import JobStore

DEFAULT_WORLD_ID = "glasswater-marches"
DEFAULT_WORLD_NAME = "Glasswater Marches"
WORLD_ARCHETYPES = (
    "medieval_kingdoms",
    "enchanted_realms",
    "steam_and_sorcery",
    "ancient_realms",
    "custom",
)
NARRATION_VARIANTS = ("short", "standard", "extended", "regional")
PERSPECTIVES = ("traveler", "chronicler", "local_guide")


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _slugify(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (value or "").lower()).strip("-")


def _seed_int(*parts: str) -> int:
    digest = hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()
    return int(digest[:16], 16)


def _pick(seed: int, choices: Sequence[str]) -> str:
    if not choices:
        return ""
    return choices[seed % len(choices)]


def _distance_miles(a: Sequence[float], b: Sequence[float]) -> float:
    lon1, lat1 = math.radians(a[0]), math.radians(a[1])
    lon2, lat2 = math.radians(b[0]), math.radians(b[1])
    dlon, dlat = lon2 - lon1, lat2 - lat1
    h = (math.sin(dlat / 2) ** 2) + math.cos(lat1) * math.cos(lat2) * (math.sin(dlon / 2) ** 2)
    return 3958.8 * (2 * math.atan2(math.sqrt(h), math.sqrt(1 - h)))


def _world_template(archetype: str, *, world_id: str, name: str, version: int = 1) -> dict:
    base = {
        "id": world_id,
        "name": name,
        "archetype": archetype if archetype in WORLD_ARCHETYPES else "custom",
        "version": max(1, int(version)),
        "createdAt": _utc_now(),
        "updatedAt": _utc_now(),
        "config": {
            "narrationDefaults": {"variant": "standard", "perspective": "traveler"},
            "vocabulary": [],
            "creativePreferences": {},
            "namingConventions": {"prefixes": [], "suffixes": [], "styles": []},
            "classificationMap": {},
            "regionalAffiliationRules": {},
            "extra": {},
        },
        "bible": {
            "kingdomsAndTerritories": [],
            "factionsAndOrganizations": [],
            "historicalEvents": [],
            "importantCharacters": [],
            "creatures": [],
            "magicSystems": [],
            "technologyLevels": [],
            "currency": [],
            "culturalTraditions": [],
            "namingConventions": [],
            "geographicRelationships": [],
            "userVocabulary": [],
            "creativePreferences": [],
            "extra": {},
        },
        "memory": {
            "places": {},
            "characters": {},
            "factions": {},
            "territories": {},
            "canon": {"places": {}, "characters": {}, "factions": {}, "territories": {}, "eventTimeline": []},
            "namespaces": {
                "mock": {"places": {}, "characters": {}, "factions": {}, "territories": {}, "eventTimeline": []},
                "live": {"places": {}, "characters": {}, "factions": {}, "territories": {}, "eventTimeline": []},
            },
            "eventTimeline": [],
        },
    }
    if archetype == "medieval_kingdoms":
        base["config"]["vocabulary"] = ["keep", "barony", "vassal road", "crown watch"]
        base["bible"]["technologyLevels"] = ["late medieval metalwork"]
        base["bible"]["currency"] = ["silver crowns", "copper marks"]
    elif archetype == "enchanted_realms":
        base["config"]["vocabulary"] = ["leyline", "moonwater", "warding bell", "glimmer road"]
        base["bible"]["magicSystems"] = ["ambient leylines and oath-bound charms"]
        base["bible"]["currency"] = ["river glass beads", "stamped moon silver"]
    elif archetype == "steam_and_sorcery":
        base["config"]["vocabulary"] = ["aether boiler", "clockwork courier", "spellforge"]
        base["bible"]["technologyLevels"] = ["steam-era mechanical industry with ritual augmentation"]
        base["bible"]["currency"] = ["brass warrants", "guild notes"]
    elif archetype == "ancient_realms":
        base["config"]["vocabulary"] = ["stone archive", "sun court", "ancestral road"]
        base["bible"]["historicalEvents"] = ["age of city-states unification"]
        base["bible"]["currency"] = ["obsidian seals", "grain tallies"]
    return base


class WorldStore:
    def __init__(self, directory: Path):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)

    def _path(self, world_id: str) -> Path:
        return self.directory / f"{_slugify(world_id)}.json"

    def list_worlds(self) -> list[dict]:
        rows = []
        for path in sorted(self.directory.glob("*.json")):
            rows.append(json.loads(path.read_text("utf-8")))
        return rows

    def load(self, world_id: str) -> Optional[dict]:
        path = self._path(world_id)
        if not path.exists():
            return None
        return json.loads(path.read_text("utf-8"))

    def save(self, world: dict):
        world = copy.deepcopy(world)
        world["updatedAt"] = _utc_now()
        atomic_write(self._path(world["id"]), (json.dumps(world, indent=2) + "\n").encode("utf-8"))

    def ensure_default_world(self) -> dict:
        world = self.load(DEFAULT_WORLD_ID)
        if world is not None:
            return world
        world = _world_template(
            "enchanted_realms",
            world_id=DEFAULT_WORLD_ID,
            name=DEFAULT_WORLD_NAME,
            version=1,
        )
        self.save(world)
        return world

    def get_or_create(self, world_id: str, *, archetype: str = "custom", name: Optional[str] = None,
                      version: int = 1, config_overrides: Optional[dict] = None,
                      bible_overrides: Optional[dict] = None) -> dict:
        if world_id == DEFAULT_WORLD_ID:
            self.ensure_default_world()
        world = self.load(world_id)
        if world is None:
            world = _world_template(
                archetype if archetype in WORLD_ARCHETYPES else "custom",
                world_id=world_id,
                name=name or world_id.replace("-", " ").title(),
                version=version,
            )
        if config_overrides:
            world["config"] = _deep_merge(world.get("config") or {}, config_overrides)
        if bible_overrides:
            world["bible"] = _deep_merge(world.get("bible") or {}, bible_overrides)
        world["version"] = max(1, int(world.get("version") or version))
        world.setdefault("memory", {"places": {}, "characters": {}, "factions": {}, "territories": {}, "eventTimeline": []})
        self.save(world)
        return self.load(world_id) or world


class JsonCache:
    def __init__(self, directory: Path):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)

    def _path(self, cache_key: str) -> Path:
        return self.directory / f"{cache_key}.json"

    def load(self, cache_key: str) -> Optional[dict]:
        path = self._path(cache_key)
        if not path.exists():
            return None
        return json.loads(path.read_text("utf-8"))

    def save(self, cache_key: str, payload: dict):
        atomic_write(self._path(cache_key), (json.dumps(payload, indent=2) + "\n").encode("utf-8"))


class FictionInterpretationCache(JsonCache):
    pass


class ImagineNarrationCache(JsonCache):
    pass


class ImagineNarrationProvider(Protocol):
    provider_id: str
    paid: bool

    def generate(self, request: dict) -> dict:
        """Return {"text": ..., "style": ..., "variant": ...}."""


class MockImagineNarrationProvider:
    provider_id = "mock-imagine-narration"
    paid = False

    def generate(self, request: dict) -> dict:
        interp = request["interpretation"]
        place = request["place"]
        world = request["world"]
        variant = request["variant"]
        perspective = request["perspective"]
        place_name = interp["fictionalPlaceName"]
        tone = _pick(_seed_int(world["id"], place["id"], perspective), [
            "The residents still tell that story over supper",
            "The details change with each telling",
            "Locals still debate how much of the tale to believe",
        ])
        nearby = ""
        if interp.get("nearbyGeographicRelationships"):
            rel = interp["nearbyGeographicRelationships"][0]
            nearby = f" Nearby, {rel['relation']} toward {rel['toFictionalName']}."
        lead = {
            "traveler": f"At {place_name},",
            "chronicler": f"The road ledger calls this place {place_name},",
            "local_guide": f"Locals around here still call it {place_name},",
        }.get(perspective, f"At {place_name},")
        words = {
            "short": f"{lead} {interp['storytellingAngles'][0]} shapes the stop. {tone}.{nearby}",
            "standard": (
                f"{lead} this is part of {interp['regionalAffiliations'][0]} where {interp['historyAndLore']}. "
                f"You'll hear about {interp['importantCharacters'][0]} and {interp['factionsAndOrganizations'][0]}. "
                f"{tone}.{nearby}"
            ),
            "extended": (
                f"{lead} old routes, weather, and travelers all left marks on this district. "
                f"{interp['historyAndLore']}. The living stories here track {interp['creatures'][0]} sightings and the "
                f"customs of {interp['culturalTraditions'][0]}. People trade in {interp['currency'][0]} and talk in terms from "
                f"the {world['name']} lexicon. {tone}.{nearby}"
            ),
            "regional": (
                f"Between stops, this corridor belongs to {interp['regionalAffiliations'][0]}. "
                f"{interp['technologyLevel']} and {interp['magicSystems'][0]} shape daily life here.{nearby}"
            ),
        }[variant]
        text = " ".join(words.split())
        return {"text": text, "style": perspective, "variant": variant}


def _deep_merge(base: dict, patch: dict) -> dict:
    merged = copy.deepcopy(base)
    for key, value in (patch or {}).items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = copy.deepcopy(value)
    return merged


def _world_config_digest(world: dict) -> str:
    payload = json.dumps({
        "id": world.get("id"),
        "version": world.get("version"),
        "config": world.get("config", {}),
        "bible": world.get("bible", {}),
    }, sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:20]


def interpretation_cache_key(*, place: dict, world: dict, variant: str, perspective: str,
                             provider_id: str, generation_mode: str) -> str:
    payload = json.dumps({
        "placeId": place.get("id"),
        "placeLocation": place.get("location"),
        "worldId": world.get("id"),
        "worldVersion": world.get("version"),
        "variant": variant,
        "perspective": perspective,
        "providerId": provider_id,
        "generationMode": generation_mode,
        "worldDigest": _world_config_digest(world),
    }, sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:20]


def narration_cache_key(*, place: dict, world: dict, variant: str, perspective: str,
                        provider_id: str, generation_mode: str) -> str:
    payload = json.dumps({
        "placeId": place.get("id"),
        "worldId": world.get("id"),
        "worldVersion": world.get("version"),
        "variant": variant,
        "perspective": perspective,
        "providerId": provider_id,
        "generationMode": generation_mode,
        "worldDigest": _world_config_digest(world),
    }, sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:20]


def _fictional_name(place: dict, world: dict) -> str:
    seed = _seed_int(world["id"], str(world["version"]), place["id"])
    config = world.get("config") or {}
    naming = config.get("namingConventions") or {}
    prefixes = list(naming.get("prefixes") or [])
    suffixes = list(naming.get("suffixes") or [])
    styles = list(naming.get("styles") or [])
    if not prefixes:
        prefixes = ["High", "Silver", "Moon", "Ash", "River", "Stone"]
    if not suffixes:
        suffixes = ["March", "Hold", "Crossing", "Gate", "Vale", "Reach"]
    if not styles:
        styles = ["prefix_place", "place_suffix"]
    style = _pick(seed, styles)
    base = place.get("name") or place.get("id", "Unknown Place").replace("-", " ").title()
    if style == "prefix_place":
        return f"{_pick(seed // 3, prefixes)} {base}"
    if style == "place_suffix":
        return f"{base} {_pick(seed // 5, suffixes)}"
    return f"{_pick(seed // 7, prefixes)} {base} {_pick(seed // 11, suffixes)}"


def _classification(place: dict, world: dict) -> str:
    discovery = ((place.get("attributes") or {}).get("discovery") or {})
    category = discovery.get("category") or "landmark"
    mapping = ((world.get("config") or {}).get("classificationMap") or {})
    if category in mapping:
        return str(mapping[category])
    defaults = {
        "historic_site": "ancient stronghold",
        "distinctive_architecture": "civic wonder",
        "engineering_achievement": "crafted marvel",
        "natural_attraction": "wild landmark",
        "geographic_feature": "boundary feature",
        "roadside_stop": "waypoint",
    }
    return defaults.get(category, "waypoint")


def _standard_vocabulary(world: dict) -> list[str]:
    vocab = list((world.get("config") or {}).get("vocabulary") or [])
    vocab.extend((world.get("bible") or {}).get("userVocabulary") or [])
    deduped = []
    seen = set()
    for token in vocab:
        key = str(token).strip().lower()
        if key and key not in seen:
            seen.add(key)
            deduped.append(str(token))
    return deduped


def detect_lore_contradictions(world: dict, interpretation: dict, *, generation_mode: str = "mock") -> list[dict]:
    memory = world.get("memory") or {}
    namespaces = memory.get("namespaces") or {}
    memory_scope = namespaces.get(generation_mode) or memory
    contradictions = []
    if generation_mode == "live":
        # Never fall back to mock canon when the live namespace is empty.
        live = namespaces.get("live") or memory.get("canon") or {}
        place_space = live.get("places") or {}
        char_memory = live.get("characters") or {}
    else:
        place_space = memory_scope.get("places") or memory.get("places") or {}
        char_memory = memory_scope.get("characters") or memory.get("characters") or {}
    place_memory = place_space.get(interpretation["placeId"])
    if place_memory:
        for field in ("fictionalPlaceName", "locationClassification"):
            prev = place_memory.get(field)
            curr = interpretation.get(field)
            if prev and curr and prev != curr:
                contradictions.append({
                    "type": "place_field_conflict",
                    "field": field,
                    "previous": prev,
                    "current": curr,
                })
    for char in interpretation.get("importantCharacters", []):
        old = char_memory.get(char["name"])
        if not old:
            continue
        if old.get("faction") and char.get("faction") and old["faction"] != char["faction"]:
            contradictions.append({
                "type": "character_faction_conflict",
                "character": char["name"],
                "previous": old["faction"],
                "current": char["faction"],
            })
    return contradictions


def _update_world_memory(world: dict, interpretation: dict, *, generation_mode: str = "mock"):
    memory = world.setdefault("memory", {})
    namespaces = memory.setdefault("namespaces", {})
    scoped = namespaces.setdefault(generation_mode, {"places": {}, "characters": {}, "factions": {}, "territories": {}, "eventTimeline": []})
    places = scoped.setdefault("places", {})
    characters = scoped.setdefault("characters", {})
    factions = scoped.setdefault("factions", {})
    territories = scoped.setdefault("territories", {})
    places[interpretation["placeId"]] = {
        "fictionalPlaceName": interpretation["fictionalPlaceName"],
        "locationClassification": interpretation["locationClassification"],
        "regionalAffiliations": list(interpretation["regionalAffiliations"]),
        "updatedAt": _utc_now(),
    }
    for char in interpretation.get("importantCharacters", []):
        characters[char["name"]] = {"faction": char.get("faction"), "title": char.get("title"), "updatedAt": _utc_now()}
    for faction in interpretation.get("factionsAndOrganizations", []):
        factions[faction] = {"updatedAt": _utc_now()}
    for territory in interpretation.get("regionalAffiliations", []):
        territories[territory] = {"updatedAt": _utc_now()}
    if generation_mode == "live":
        memory["canon"] = copy.deepcopy(scoped)
    if generation_mode == "mock":
        memory["places"] = copy.deepcopy(places)
        memory["characters"] = copy.deepcopy(characters)
        memory["factions"] = copy.deepcopy(factions)
        memory["territories"] = copy.deepcopy(territories)


def _regional_affiliation(place: dict, world: dict) -> str:
    seed = _seed_int(world["id"], place["id"], "region")
    territory_names = list((world.get("bible") or {}).get("kingdomsAndTerritories") or [])
    if territory_names:
        return _pick(seed, territory_names)
    return _pick(seed, ["Marrow Crownlands", "Glasswater Frontier", "Ashwind Territory", "Moonford Reach"])


def build_interpretation(place: dict, world: dict, *, nearby: Optional[list[dict]] = None) -> dict:
    seed = _seed_int(world["id"], place.get("id", "unknown"))
    vocab = _standard_vocabulary(world)
    vocab_token = _pick(seed, vocab) if vocab else "wayfarer's mark"
    region = _regional_affiliation(place, world)
    character_name = _pick(seed // 17, ["Captain Ilyra", "Archivist Torren", "Scout Merrow", "Warden Cal"])
    character_factions = {
        "Captain Ilyra": "March Wardens",
        "Archivist Torren": "Order of Waystones",
        "Scout Merrow": "River Lantern Guild",
        "Warden Cal": "Copper Aster Circle",
    }
    faction = character_factions.get(character_name, "March Wardens")
    creature = _pick(seed // 19, ["marsh drake", "glass heron", "ember stag", "mist fox"])
    tradition = _pick(seed // 23, ["lantern oath", "first-rain vigil", "market bell rite", "bridgeward pledge"])
    interpretation = {
        "placeId": place.get("id"),
        "placeName": place.get("name") or place.get("id"),
        "location": place.get("location"),
        "fictionalPlaceName": _fictional_name(place, world),
        "locationClassification": _classification(place, world),
        "historyAndLore": f"{vocab_token} chronicles describe this stop as a boundary where caravans traded stories and supplies",
        "importantCharacters": [{"name": character_name, "title": "route keeper", "faction": faction}],
        "factionsAndOrganizations": [faction],
        "creatures": [creature],
        "magicSystems": list((world.get("bible") or {}).get("magicSystems") or ["localized charms bound to travel routes"]),
        "technologyLevel": _pick(seed // 29, (world.get("bible") or {}).get("technologyLevels") or ["mixed pre-industrial craft"]),
        "currency": list((world.get("bible") or {}).get("currency") or ["traveler's scrip"]),
        "culturalTraditions": [tradition],
        "regionalAffiliations": [region],
        "pointsOfInterest": [f"{_classification(place, world)} overlook", f"{region} exchange post"],
        "storytellingAngles": ["regional tension", "traveler legend", "landmark memory"],
        "worldVocabulary": vocab[:8],
        "nearbyGeographicRelationships": nearby or [],
    }
    return interpretation


def build_nearby_relationships(places: Sequence[dict], world: dict, *, max_neighbors: int = 2) -> dict[str, list[dict]]:
    locs = [p for p in places if isinstance(p.get("location"), list) and len(p["location"]) == 2]
    output = {p["id"]: [] for p in places}
    for place in locs:
        pairs = []
        for other in locs:
            if other["id"] == place["id"]:
                continue
            miles = _distance_miles(place["location"], other["location"])
            pairs.append((miles, other))
        pairs.sort(key=lambda row: row[0])
        rows = []
        for miles, other in pairs[:max_neighbors]:
            rows.append({
                "toPlaceId": other["id"],
                "toFictionalName": _fictional_name(other, world),
                "distanceMiles": round(miles, 3),
                "relation": "the road bends toward",
            })
        output[place["id"]] = rows
    return output


def _narration_id(place_id: str, world_id: str, world_version: int, variant: str, perspective: str,
                  generation_mode: str) -> str:
    wid = _slugify(world_id)
    return f"{place_id}:phase3b:{wid}:v{world_version}:{variant}:{perspective}:{generation_mode}"


def _as_narration_record(place: dict, world: dict, variant: str, perspective: str, payload: dict, interpretation: dict,
                         generation_mode: str) -> dict:
    text = payload["text"]
    return {
        "id": _narration_id(place["id"], world["id"], int(world["version"]), variant, perspective, generation_mode),
        "placeId": place["id"],
        "experience": "imagine",
        "title": interpretation["fictionalPlaceName"],
        "text": text,
        "textSha256": schema.text_sha256(text),
        "language": "en-US",
        "variant": {
            "edition": "phase3b",
            "depth": variant,
            "worldId": world["id"],
            "worldVersion": world["version"],
            "perspective": perspective,
            "generationMode": generation_mode,
        },
        "sources": [{
            "type": "generated",
            "ref": "phase3b-worldbuilding",
            "license": "N/A",
            "attribution": "Miles Content Engine imagine draft",
            "retrievedAt": _utc_now(),
        }],
        "validation": {"status": "auto_passed", "checkedAt": _utc_now(), "checks": ["fictional-separation"], "notes": ""},
        "publication": {"status": "draft", "revision": None, "publishedAt": None},
    }


def _resolve_review_status(phase3a_row: dict, *, contradictions: list[dict]) -> str:
    imagine_outcome = (((phase3a_row.get("assessment") or {}).get("imagine") or {}).get("outcome") or "needs_review")
    research_status = ((phase3a_row.get("research") or {}).get("sufficiencyStatus") or "")
    queued = bool(phase3a_row.get("queuedForReview"))
    if imagine_outcome == "accepted":
        return "accepted"
    if imagine_outcome == "rejected":
        return "rejected"
    if contradictions:
        return "requires_manual_review"
    if queued:
        return "requires_manual_review"
    if research_status == "insufficient_evidence":
        return "deferred_for_automatic_reassessment"
    return "requires_manual_review"


def run_phase3b_batch(*, phase3a_report: dict, world: dict, base_places: dict[str, dict],
                      interpretation_cache: FictionInterpretationCache,
                      narration_cache: ImagineNarrationCache,
                      provider: ImagineNarrationProvider,
                      config: dict, jobs: Optional[JobStore] = None,
                      variant: str = "standard", perspective: str = "traveler",
                      narrative_mode: str = "standalone", resume_results=None, on_result=None, on_place=None,
                      work_limit=None) -> dict:
    if variant not in NARRATION_VARIANTS:
        raise ValueError(f"Unknown variant {variant!r}")
    if perspective not in PERSPECTIVES:
        raise ValueError(f"Unknown perspective {perspective!r}")
    if provider.paid and not config["safety"]["allowPaidCalls"]:
        raise PermissionError("Paid narration providers are disabled by safety.allowPaidCalls=false")
    generation_mode = "live" if getattr(provider, "paid", False) else "mock"
    use_editorial = editorial.enabled(config)

    rows = list(phase3a_report.get("results", []))
    enriched_places = []
    by_id = {}
    for row in rows:
        pid = row.get("placeId")
        place = copy.deepcopy(row.get("place") or row.get("placeSnapshot") or base_places.get(pid) or {})
        if "id" not in place:
            place["id"] = pid
        place.setdefault("name", pid.replace("-", " ").title() if isinstance(pid, str) else "Unknown Place")
        place.setdefault("location", None)
        place.setdefault("attributes", {})
        by_id[pid] = place
        enriched_places.append(place)

    nearby = build_nearby_relationships(enriched_places, world)
    result_rows = []
    counts = {
        "accepted": 0,
        "rejected": 0,
        "deferred_for_automatic_reassessment": 0,
        "requires_manual_review": 0,
        "generatedNarrations": 0,
        "cacheHits": 0,
        "contradictions": 0,
    }

    completed = {row["placeId"]: row for row in (resume_results or [])}
    work = rows[:work_limit]
    for row in work:
        pid = row["placeId"]
        place = by_id[pid]
        if on_place:
            on_place(place, len(result_rows), len(work), pid in completed)
        if pid in completed:
            previous = completed[pid]
            counts[previous["resolution"]] += 1
            counts["generatedNarrations"] += int(previous["narrationRecord"] is not None)
            counts["contradictions"] += len(previous["consistencyContradictions"])
            counts["cacheHits"] += 1
            result_rows.append(previous)
            continue
        if use_editorial:
            previous_texts = [r["narrationRecord"]["text"] for r in result_rows if r.get("narrationRecord")]
            place["editorialTheme"] = editorial.theme_for(len(result_rows))
            place["editorialContext"] = editorial.recent_context(previous_texts)
            established = ((world.get("memory") or {}).get("canon") or {}).get("places", {})
            local_neighbors = []
            for neighbor in nearby.get(pid, []):
                known = established.get(neighbor["toPlaceId"], {})
                related = {"toPlaceId": neighbor["toPlaceId"], "relation": "nearby geography (not a verified route)"}
                if known.get("fictionalPlaceName"):
                    related["toFictionalName"] = known["fictionalPlaceName"]
                local_neighbors.append(related)
        else:
            local_neighbors = nearby.get(pid, [])
        interp_key = interpretation_cache_key(
            place=place,
            world=world,
            variant=variant,
            perspective=perspective,
            provider_id=provider.provider_id,
            generation_mode=generation_mode,
        )
        cached_interp = interpretation_cache.load(interp_key)
        if cached_interp is None:
            if hasattr(provider, "generate_interpretation"):
                interpretation = provider.generate_interpretation(
                    world=world,
                    place=place,
                    nearby=local_neighbors,
                    narrative_mode=narrative_mode,
                )
                interpretation.setdefault("placeId", place["id"])
                interpretation.setdefault("placeName", place.get("name"))
                interpretation.setdefault("location", place.get("location"))
                interpretation.setdefault("nearbyGeographicRelationships", local_neighbors)
            else:
                interpretation = build_interpretation(place, world, nearby=nearby.get(pid, []))
            interpretation_cache.save(interp_key, interpretation)
            interp_cache_hit = False
        else:
            interpretation = cached_interp
            interp_cache_hit = True
            counts["cacheHits"] += 1

        contradictions = detect_lore_contradictions(world, interpretation, generation_mode=generation_mode)
        if hasattr(provider, "assess_consistency"):
            consistency = provider.assess_consistency(world=world, interpretation=interpretation)
            if use_editorial and not consistency.get("isConsistent") and not consistency.get("issues"):
                contradictions.append({"type": "provider_consistency_issue", "detail": "Provider rejected consistency without details"})
            for issue in consistency.get("issues", []):
                contradictions.append({
                    "type": issue.get("type") or "provider_consistency_issue",
                    "detail": issue.get("detail") or "",
                })
        status = _resolve_review_status(row, contradictions=contradictions)
        if use_editorial:
            established = ((world.get("memory") or {}).get("canon") or {}).get("places", {})
            current_name = interpretation.get("fictionalPlaceName", "").strip().casefold()
            if any(other != pid and current_name == old.get("fictionalPlaceName", "").strip().casefold()
                   for other, old in established.items() if current_name):
                contradictions.append({"type": "duplicate_fictional_name", "detail": current_name})
            if contradictions and status == "accepted":
                status = "requires_manual_review"
        counts[status] += 1
        if contradictions:
            counts["contradictions"] += len(contradictions)

        narration_record = None
        narration_cache_hit = False
        if status == "accepted":
            nkey = narration_cache_key(
                place=place,
                world=world,
                variant=variant,
                perspective=perspective,
                provider_id=provider.provider_id,
                generation_mode=generation_mode,
            )
            cached_narration = narration_cache.load(nkey)
            if jobs is not None:
                jobs.submit(
                    f"phase3b-imagine:{provider.provider_id}:{place['id']}:{nkey}",
                    "imagine_narration_generation",
                    {"placeId": place["id"], "worldId": world["id"], "variant": variant, "perspective": perspective},
                    estimate_micro=0,
                    satisfied=cached_narration is not None,
                )
            if cached_narration is not None:
                payload = cached_narration
                narration_cache_hit = True
                counts["cacheHits"] += 1
            else:
                request = {
                    "world": world,
                    "place": place,
                    "interpretation": interpretation,
                    "variant": variant,
                    "perspective": perspective,
                    "narrativeMode": narrative_mode,
                }
                if use_editorial:
                    request.update(editorial=True, editorialContext=place["editorialContext"],
                                   theme=place["editorialTheme"])
                    payload, quality = editorial.generate_reviewed(provider, request, "imagine", config)
                    payload = {**payload, "editorial": quality}
                else:
                    payload = provider.generate(request)
                narration_cache.save(nkey, payload)
            narration_record = _as_narration_record(
                place, world, variant, perspective, payload, interpretation, generation_mode
            )
            quality = None
            if use_editorial:
                quality = payload.get("editorial") or {"accepted": False, "issues": ["missing_editorial_result"]}
                narration_record["id"] += ":3c2"
                narration_record["variant"]["edition"] = editorial.VERSION
            if editorial.has_imagine_framing(payload["text"]) and (quality is None or quality["accepted"]):
                quality = {**(quality or {}), "accepted": False, "issues": ["fictional_framing"]}
            if quality is not None:
                if use_editorial:
                    narration_record["editorial"] = quality
                if not quality["accepted"]:
                    narration_record["validation"]["status"] = "flagged"
                    narration_record["validation"]["checks"] += quality["issues"]
                    counts[status] -= 1
                    status = "requires_manual_review"
                    counts[status] += 1
            counts["generatedNarrations"] += 1

        if status == "accepted" or (not use_editorial and narration_record is None):
            _update_world_memory(world, interpretation, generation_mode=generation_mode)
        result_rows.append({
            "placeId": pid,
            "placeName": place.get("name"),
            "location": place.get("location"),
            "phase3aExploreOutcome": (((row.get("assessment") or {}).get("explore") or {}).get("outcome")),
            "phase3aImagineOutcome": (((row.get("assessment") or {}).get("imagine") or {}).get("outcome")),
            "resolution": status,
            "manualReviewRequired": status == "requires_manual_review",
            "deferredForAutoReassessment": status == "deferred_for_automatic_reassessment",
            "interpretationCacheHit": interp_cache_hit,
            "narrationCacheHit": narration_cache_hit,
            "consistencyContradictions": contradictions,
            "generationMode": generation_mode,
            "fictionalInterpretation": interpretation,
            "narrationRecord": narration_record,
        })
        if on_result:
            on_result(result_rows, world)

    return {
        "createdAt": _utc_now(),
        "phase": "3b",
        "world": {"id": world["id"], "name": world.get("name"), "version": world.get("version"), "archetype": world.get("archetype")},
        "variant": variant,
        "perspective": perspective,
        "narrativeMode": narrative_mode,
        "generationMode": generation_mode,
        "counts": counts,
        "reviewReporting": {
            "accepted": counts["accepted"],
            "rejected": counts["rejected"],
            "deferred_for_automatic_reassessment": counts["deferred_for_automatic_reassessment"],
            "requires_manual_review": counts["requires_manual_review"],
        },
        "results": result_rows,
    }

