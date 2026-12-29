"""Phase 3A: qualification, factual research, and narration draft generation.

This module keeps paid calls disabled by default and is designed to work with
mock providers in tests. It can run as dry-run analysis or emit draft records
that still require validation/review before publication.
"""

from __future__ import annotations

import hashlib
import json
import re
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, Protocol, Sequence

from . import schema
from .jobs import JobStore

QUALIFICATION_OUTCOMES = ("accepted", "rejected", "needs_review")
DURATION_PROFILES = {
    "short": {"seconds": (10, 20), "words": (25, 50)},
    "standard": {"seconds": (30, 45), "words": (75, 120)},
    "extended": {"seconds": (60, 120), "words": (150, 280)},
}
RELIABLE_SOURCE_TYPES = {
    "wikidata", "openstreetmap", "nrhp", "gnis", "nps",
    "state_encyclopedia", "historical_society", "curated",
}


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _slugify(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")


def _word_count(text: str) -> int:
    return len([w for w in re.split(r"\s+", text.strip()) if w])


def _cap(value: float) -> float:
    return max(0.0, min(1.0, value))


def _source_reliability(source_type: str) -> float:
    if source_type in {"nrhp", "nps", "gnis", "state_encyclopedia", "historical_society"}:
        return 0.9
    if source_type in {"wikidata", "openstreetmap", "curated"}:
        return 0.85
    if source_type in {"wikipedia"}:
        return 0.7
    return 0.55


def _fact_category_from_text(text: str) -> str:
    lower = text.lower()
    if any(token in lower for token in ("legend", "folklore", "myth", "ghost story")):
        return "folklore"
    if any(token in lower for token in ("historic", "history", "founded", "battle", "civil war")):
        return "history"
    if any(token in lower for token in ("bridge", "dam", "mill", "railway", "engineer", "engineering")):
        return "engineering"
    if any(token in lower for token in ("church", "courthouse", "architecture", "architect", "gothic")):
        return "architecture"
    if any(token in lower for token in ("river", "bluff", "spring", "geology", "formation", "watershed")):
        return "geography"
    if any(token in lower for token in ("museum", "artist", "music", "festival", "culture")):
        return "culture"
    if any(token in lower for token in ("science", "laboratory", "astronomy", "ecology")):
        return "science"
    return "general"


def _normalize_claim_value(value: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9 ]+", " ", (value or "").lower()).split())


def _supports_travel_context(place: dict) -> bool:
    discovery = (((place.get("attributes") or {}).get("discovery")) or {})
    return bool(place.get("location")) and discovery.get("targetMode") in {"highway_corridor", "walking_tour", "area"}


class ResearchSource(Protocol):
    source_name: str

    def collect(self, place: dict) -> dict:
        """Return {references:[...], facts:[...], errors:[...]}."""


class NarrationProvider(Protocol):
    provider_id: str
    paid: bool

    def generate(self, request: dict) -> dict:
        """Return {"text": ..., "claims": [...], "angle": ...}."""


class PlaceMetadataResearchSource:
    source_name = "place-metadata"

    def collect(self, place: dict) -> dict:
        refs = []
        facts = []
        for source in place.get("sources", []):
            stype = source.get("type") if source.get("type") in schema.SOURCE_TYPES else "generated"
            refs.append({
                "type": stype,
                "ref": source.get("ref"),
                "url": source.get("url"),
                "license": source.get("license"),
                "attribution": source.get("attribution"),
                "retrievedAt": source.get("retrievedAt") or _utc_now(),
                "reliability": _source_reliability(stype),
            })
        attrs = place.get("attributes") or {}
        discovery = attrs.get("discovery") or {}
        if discovery.get("category"):
            facts.append({
                "claimId": f"{place['id']}:category",
                "claimKey": "category",
                "statement": f"Discovery category: {discovery['category']}",
                "normalizedValue": _normalize_claim_value(discovery["category"]),
                "category": "general",
                "evidenceType": "documented",
                "confidence": 0.7,
                "referenceIndexes": [0] if refs else [],
            })
        if attrs.get("date"):
            facts.append({
                "claimId": f"{place['id']}:date",
                "claimKey": "historic-date",
                "statement": f"Documented date: {attrs['date']}",
                "normalizedValue": _normalize_claim_value(str(attrs["date"])),
                "category": "history",
                "evidenceType": "documented",
                "confidence": 0.78,
                "referenceIndexes": [0] if refs else [],
            })
        tags = discovery.get("tags") or {}
        for key in ("historic", "natural", "tourism", "man_made", "amenity"):
            if tags.get(key):
                facts.append({
                    "claimId": f"{place['id']}:tag:{key}",
                    "claimKey": f"tag:{key}",
                    "statement": f"Tag {key}={tags[key]}",
                    "normalizedValue": _normalize_claim_value(str(tags[key])),
                    "category": _fact_category_from_text(f"{key} {tags[key]}"),
                    "evidenceType": "documented",
                    "confidence": 0.64,
                    "referenceIndexes": [0] if refs else [],
                })
        return {"references": refs, "facts": facts, "errors": []}


class WikidataResearchSource:
    source_name = "wikidata"

    def __init__(self, timeout_seconds: int = 20):
        self.timeout_seconds = max(1, int(timeout_seconds))

    def collect(self, place: dict) -> dict:
        refs, facts, errors = [], [], []
        for source in place.get("sources", []):
            if source.get("type") != "wikidata" or not source.get("ref"):
                continue
            qid = str(source["ref"]).upper()
            refs.append({
                "type": "wikidata",
                "ref": qid,
                "url": source.get("url") or f"https://www.wikidata.org/wiki/{qid}",
                "license": source.get("license") or "CC0-1.0",
                "attribution": source.get("attribution") or "Wikidata contributors",
                "retrievedAt": _utc_now(),
                "reliability": 0.85,
            })
            try:
                url = f"https://www.wikidata.org/wiki/Special:EntityData/{urllib.parse.quote(qid)}.json"
                request = urllib.request.Request(url, headers={"User-Agent": "MilesContentEngine/3.0"})
                with urllib.request.urlopen(request, timeout=self.timeout_seconds) as response:
                    payload = json.loads(response.read().decode("utf-8"))
                entity = (payload.get("entities") or {}).get(qid, {})
                label = (((entity.get("labels") or {}).get("en") or {}).get("value") or place.get("name"))
                description = (((entity.get("descriptions") or {}).get("en") or {}).get("value") or "")
                facts.append({
                    "claimId": f"{place['id']}:wikidata:label",
                    "claimKey": "wikidata-label",
                    "statement": f"Wikidata label: {label}",
                    "normalizedValue": _normalize_claim_value(label),
                    "category": _fact_category_from_text(description or label),
                    "evidenceType": "documented",
                    "confidence": 0.82,
                    "referenceIndexes": [len(refs) - 1],
                })
                if description:
                    facts.append({
                        "claimId": f"{place['id']}:wikidata:description",
                        "claimKey": "wikidata-description",
                        "statement": description,
                        "normalizedValue": _normalize_claim_value(description),
                        "category": _fact_category_from_text(description),
                        "evidenceType": "documented",
                        "confidence": 0.76,
                        "referenceIndexes": [len(refs) - 1],
                    })
            except Exception as error:  # noqa: BLE001
                errors.append(f"{qid}: {error}")
        return {"references": refs, "facts": facts, "errors": errors}


class WikipediaSummaryResearchSource:
    source_name = "wikipedia"

    def __init__(self, timeout_seconds: int = 20):
        self.timeout_seconds = max(1, int(timeout_seconds))

    def _title_from_source(self, source: dict) -> Optional[str]:
        url = source.get("url") or ""
        if "/wiki/" in url:
            title = url.split("/wiki/", 1)[1]
            return urllib.parse.unquote(title).replace("_", " ")
        return None

    def collect(self, place: dict) -> dict:
        refs, facts, errors = [], [], []
        for source in place.get("sources", []):
            if source.get("type") != "wikipedia":
                continue
            title = self._title_from_source(source) or place.get("name")
            refs.append({
                "type": "wikipedia",
                "ref": source.get("ref") or title,
                "url": source.get("url") or f"https://en.wikipedia.org/wiki/{urllib.parse.quote(title.replace(' ', '_'))}",
                "license": source.get("license") or "CC BY-SA 4.0",
                "attribution": source.get("attribution") or "Wikipedia contributors",
                "retrievedAt": _utc_now(),
                "reliability": 0.7,
            })
            try:
                summary_url = "https://en.wikipedia.org/api/rest_v1/page/summary/" + urllib.parse.quote(title.replace(" ", "_"))
                request = urllib.request.Request(summary_url, headers={"User-Agent": "MilesContentEngine/3.0"})
                with urllib.request.urlopen(request, timeout=self.timeout_seconds) as response:
                    payload = json.loads(response.read().decode("utf-8"))
                extract = (payload.get("extract") or "").strip()
                if extract:
                    facts.append({
                        "claimId": f"{place['id']}:wikipedia:summary",
                        "claimKey": "wikipedia-summary",
                        "statement": extract.split(". ")[0].strip(),
                        "normalizedValue": _normalize_claim_value(extract.split(". ")[0].strip()),
                        "category": _fact_category_from_text(extract),
                        "evidenceType": "documented",
                        "confidence": 0.68,
                        "referenceIndexes": [len(refs) - 1],
                    })
            except Exception as error:  # noqa: BLE001
                errors.append(f"{title}: {error}")
        return {"references": refs, "facts": facts, "errors": errors}


class MockNarrationProvider:
    provider_id = "mock-narration"
    paid = False

    def generate(self, request: dict) -> dict:
        place = request["place"]
        duration = request["duration"]
        facts = request.get("selectedFacts", [])
        target_words = DURATION_PROFILES[duration]["words"]
        opener = f"As you pass {place['name']}, here's a story worth your attention."
        body_bits = []
        claims = []
        for fact in facts[:3]:
            snippet = fact["statement"].rstrip(".")
            body_bits.append(snippet + ".")
            claims.append({
                "claimId": fact["claimId"],
                "claimKey": fact["claimKey"],
                "statement": fact["statement"],
                "evidenceType": fact["evidenceType"],
            })
        if not body_bits:
            body_bits.append("Local records point to meaningful context here, but evidence is still being reviewed.")
        closer = "It’s the kind of place that can turn an ordinary stretch of road into a memorable waypoint."
        text = f"{opener} {' '.join(body_bits)} {closer}"
        words = _word_count(text)
        if words > target_words[1]:
            words_list = text.split()
            text = " ".join(words_list[:target_words[1]])
            if text[-1] not in ".!?":
                text += "."
        elif words < target_words[0]:
            text += " Keep an eye out for the details that make this spot distinct."
        return {"text": text, "claims": claims, "angle": "factual-story"}


class ReviewQueue:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def _load(self) -> dict:
        if not self.path.exists():
            return {"version": 1, "items": []}
        return json.loads(self.path.read_text("utf-8"))

    def enqueue(self, item: dict):
        queue = self._load()
        key = item.get("dedupeKey")
        if key and any(existing.get("dedupeKey") == key for existing in queue["items"]):
            return
        queue["items"].append(item)
        self.path.write_text(json.dumps(queue, indent=2) + "\n", encoding="utf-8")


class ResearchCache:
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
        self._path(cache_key).write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def research_cache_key(place: dict, source_names: Sequence[str]) -> str:
    source_refs = [(s.get("type"), s.get("ref"), s.get("url")) for s in place.get("sources", [])]
    blob = json.dumps({
        "id": place.get("id"),
        "name": place.get("name"),
        "sources": sorted(source_names),
        "refs": source_refs,
    }, sort_keys=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:20]


def run_research(place: dict, sources: Sequence[ResearchSource], cache: ResearchCache, *,
                 jobs: Optional[JobStore] = None) -> dict:
    cache_key = research_cache_key(place, [s.source_name for s in sources])
    if jobs is not None:
        jobs.submit(
            f"research:{place['id']}:{cache_key}",
            "research",
            {"placeId": place["id"], "cacheKey": cache_key},
            estimate_micro=0,
            satisfied=cache.load(cache_key) is not None,
        )
    cached = cache.load(cache_key)
    if cached is not None:
        cached["cacheHit"] = True
        return cached
    references, facts, errors = [], [], []
    for source in sources:
        packet = source.collect(place)
        base_index = len(references)
        references.extend(packet.get("references", []))
        for fact in packet.get("facts", []):
            indexes = [base_index + i for i in fact.get("referenceIndexes", [])]
            facts.append({**fact, "referenceIndexes": indexes})
        errors.extend(packet.get("errors", []))
    conflicts = detect_conflicting_facts(facts)
    reliable_ref_count = sum(1 for ref in references if ref.get("type") in RELIABLE_SOURCE_TYPES)
    documented_count = sum(1 for fact in facts if fact.get("evidenceType") == "documented")
    status = "ok"
    if conflicts:
        status = "conflicting_evidence"
    elif documented_count < 2 or reliable_ref_count < 1:
        status = "insufficient_evidence"
    payload = {
        "placeId": place["id"],
        "cachedAt": _utc_now(),
        "cacheHit": False,
        "cacheKey": cache_key,
        "status": status,
        "references": references,
        "facts": facts,
        "conflicts": conflicts,
        "errors": errors,
        "documentedFacts": documented_count,
        "folkloreFacts": sum(1 for fact in facts if fact.get("evidenceType") == "folklore"),
    }
    cache.save(cache_key, payload)
    return payload


def detect_conflicting_facts(facts: Sequence[dict]) -> list[dict]:
    grouped = {}
    for fact in facts:
        if fact.get("evidenceType") != "documented":
            continue
        key = fact.get("claimKey")
        value = fact.get("normalizedValue")
        if not key or not value:
            continue
        grouped.setdefault(key, {}).setdefault(value, []).append(fact.get("claimId"))
    conflicts = []
    for claim_key, values in grouped.items():
        if len(values) > 1:
            conflicts.append({
                "claimKey": claim_key,
                "values": [{"value": value, "claimIds": ids} for value, ids in sorted(values.items())],
            })
    return conflicts


def qualify_place(place: dict, research: dict) -> dict:
    facts = research.get("facts", [])
    documented = [fact for fact in facts if fact.get("evidenceType") == "documented"]
    folklore = [fact for fact in facts if fact.get("evidenceType") == "folklore"]
    category_scores = {
        "history": 0.0, "events_people": 0.0, "architecture": 0.0,
        "science_geography": 0.0, "culture": 0.0, "engineering": 0.0,
        "unusual": 0.0, "traveler_relevance": 0.0,
    }
    for fact in documented:
        cat = fact.get("category")
        if cat == "history":
            category_scores["history"] += 0.3
            category_scores["events_people"] += 0.18
        elif cat == "architecture":
            category_scores["architecture"] += 0.24
        elif cat in {"science", "geography"}:
            category_scores["science_geography"] += 0.22
        elif cat == "culture":
            category_scores["culture"] += 0.22
        elif cat == "engineering":
            category_scores["engineering"] += 0.24
        elif cat == "general":
            category_scores["traveler_relevance"] += 0.08
    name = (place.get("name") or "").lower()
    if any(token in name for token in ("fort", "battle", "historic", "museum", "courthouse")):
        category_scores["history"] += 0.16
    if any(token in name for token in ("bridge", "dam", "mill", "tower")):
        category_scores["engineering"] += 0.14
    if any(token in name for token in ("bluff", "falls", "spring", "river", "mountain")):
        category_scores["science_geography"] += 0.14
    if any(token in name for token in ("strange", "mystery", "legend", "odd")):
        category_scores["unusual"] += 0.2
    if _supports_travel_context(place):
        category_scores["traveler_relevance"] += 0.14
    if folklore:
        category_scores["unusual"] += 0.08

    explore_score = _cap(sum(category_scores.values()) / 1.5)
    imagine_score = _cap(0.25 + 0.55 * category_scores["unusual"] +
                         0.25 * category_scores["science_geography"] +
                         0.2 * (1 if folklore else 0))
    if research.get("status") == "conflicting_evidence":
        explore_outcome = "needs_review"
        explore_reason = "Conflicting documented evidence needs human review before factual narration."
    elif not documented and folklore:
        explore_outcome = "needs_review"
        explore_reason = "Only folklore evidence is available; factual Explore narration requires review."
    elif research.get("status") == "insufficient_evidence" and explore_score >= 0.45:
        explore_outcome = "needs_review"
        explore_reason = "Potential story value detected, but documented evidence is currently insufficient."
    elif explore_score >= 0.62 and len(documented) >= 2:
        explore_outcome = "accepted"
        explore_reason = "Documented evidence supports strong storytelling potential for Explore."
    elif explore_score < 0.42:
        explore_outcome = "rejected"
        explore_reason = "Insufficient factual storytelling value for Explore at this time."
    else:
        explore_outcome = "needs_review"
        explore_reason = "Borderline signals require editorial review."

    if imagine_score >= 0.55:
        imagine_outcome = "accepted"
        imagine_reason = "Distinctive or unusual signals support creative Imagine storytelling."
    elif imagine_score < 0.3:
        imagine_outcome = "rejected"
        imagine_reason = "Insufficient imaginative hooks."
    else:
        imagine_outcome = "needs_review"
        imagine_reason = "Some imaginative potential exists but needs manual curation."
    return {
        "explore": {"outcome": explore_outcome, "score": round(explore_score, 3), "reason": explore_reason},
        "imagine": {"outcome": imagine_outcome, "score": round(imagine_score, 3), "reason": imagine_reason},
        "signals": {k: round(v, 3) for k, v in category_scores.items()},
    }


def select_facts_for_narration(research: dict, *, max_facts: int = 3) -> list[dict]:
    priorities = {"history": 0, "engineering": 1, "architecture": 2, "culture": 3, "science": 4, "geography": 4, "general": 5}
    documented = [fact for fact in research.get("facts", []) if fact.get("evidenceType") == "documented"]
    documented.sort(key=lambda fact: (priorities.get(fact.get("category"), 9), -fact.get("confidence", 0.0)))
    return documented[:max_facts]


def build_generation_plan(*, popularity_score: float = 0.0, repeat_journey: bool = False,
                          preferred_duration: Optional[str] = None) -> list[str]:
    plan = ["standard"]
    if preferred_duration in DURATION_PROFILES and preferred_duration not in plan:
        plan.append(preferred_duration)
    if popularity_score >= 0.75 and "extended" not in plan:
        plan.append("extended")
    if repeat_journey and "short" not in plan:
        plan.append("short")
    return plan


def validate_narration(draft: dict, research: dict) -> dict:
    checks = []
    unsupported = []
    fact_keys = {fact.get("claimKey") for fact in research.get("facts", [])}
    for claim in draft.get("claims", []):
        if claim.get("claimKey") not in fact_keys:
            unsupported.append(claim)
    if research.get("conflicts"):
        checks.append("conflicting-evidence")
    if research.get("status") == "insufficient_evidence":
        checks.append("insufficient-evidence")
    if unsupported:
        checks.append("unsupported-claims")
    has_folklore_claim = any(claim.get("evidenceType") == "folklore" for claim in draft.get("claims", []))
    if has_folklore_claim and "legend" not in draft.get("text", "").lower() and "folklore" not in draft.get("text", "").lower():
        checks.append("folklore-not-labeled")
    status = "auto_passed" if not checks else "flagged"
    return {
        "status": status,
        "checks": checks or ["facts-supported"],
        "unsupportedClaims": unsupported,
    }


def _narration_id(place_id: str, duration: str, ordinal: int = 0) -> str:
    base = f"{place_id}:phase3a:{duration}"
    return base if ordinal == 0 else f"{base}~{ordinal}"


@dataclass
class Phase3AResult:
    place_id: str
    qualification: dict
    research_status: str
    narrations: list[dict]
    queued_for_review: bool


def run_phase3a_for_place(place: dict, *, config: dict, cache: ResearchCache, review_queue: ReviewQueue,
                          jobs: Optional[JobStore] = None, provider: Optional[NarrationProvider] = None,
                          sources: Optional[Sequence[ResearchSource]] = None, popularity_score: float = 0.0,
                          repeat_journey: bool = False, preferred_duration: Optional[str] = None) -> Phase3AResult:
    provider = provider or MockNarrationProvider()
    if provider.paid and not config["safety"]["allowPaidCalls"]:
        raise PermissionError("Paid narration providers are disabled by safety.allowPaidCalls=false")
    sources = list(sources or [PlaceMetadataResearchSource(), WikidataResearchSource(), WikipediaSummaryResearchSource()])
    research = run_research(place, sources, cache, jobs=jobs)
    qualification = qualify_place(place, research)
    narrations = []
    should_generate_explore = qualification["explore"]["outcome"] == "accepted"
    if should_generate_explore:
        for duration in build_generation_plan(
            popularity_score=popularity_score,
            repeat_journey=repeat_journey,
            preferred_duration=preferred_duration,
        ):
            request = {
                "place": place,
                "duration": duration,
                "selectedFacts": select_facts_for_narration(research),
                "travelContextAllowed": _supports_travel_context(place),
            }
            if jobs is not None:
                job_key = hashlib.sha256(json.dumps(
                    {"provider": provider.provider_id, "placeId": place["id"], "duration": duration,
                     "facts": [fact.get("claimId") for fact in request["selectedFacts"]]},
                    sort_keys=True).encode("utf-8")).hexdigest()[:20]
                jobs.submit(
                    f"generation:{provider.provider_id}:{place['id']}:{duration}:{job_key}",
                    "narration_generation",
                    {"placeId": place["id"], "duration": duration, "provider": provider.provider_id},
                    estimate_micro=0,
                )
            generated = provider.generate(request)
            validation = validate_narration(generated, research)
            narration = {
                "id": _narration_id(place["id"], duration, len(narrations)),
                "placeId": place["id"],
                "experience": "explore",
                "title": place["name"],
                "text": generated["text"],
                "textSha256": schema.text_sha256(generated["text"]),
                "language": "en-US",
                "variant": {"edition": "phase3a", "depth": duration},
                "sources": [
                    {"type": "generated", "ref": "phase3a", "license": "N/A",
                     "attribution": "Miles Content Engine narration draft", "retrievedAt": _utc_now()}
                ],
                "claims": generated.get("claims", []),
                "validation": {
                    "status": validation["status"],
                    "checkedAt": _utc_now(),
                    "checks": validation["checks"],
                    "notes": "",
                },
                "publication": {"status": "draft", "revision": None, "publishedAt": None},
            }
            narrations.append(narration)
            if validation["status"] != "auto_passed":
                review_queue.enqueue({
                    "id": f"review:narration:{narration['id']}",
                    "dedupeKey": f"narration:{narration['id']}",
                    "type": "narration_validation",
                    "placeId": place["id"],
                    "reason": ",".join(validation["checks"]),
                    "createdAt": _utc_now(),
                    "status": "open",
                })
    queue_needed = (
        qualification["explore"]["outcome"] == "needs_review" or
        qualification["imagine"]["outcome"] == "needs_review" or
        research["status"] in {"conflicting_evidence", "insufficient_evidence"}
    )
    if queue_needed:
        review_queue.enqueue({
            "id": f"review:place:{place['id']}",
            "dedupeKey": f"place:{place['id']}",
            "type": "qualification_or_research",
            "placeId": place["id"],
            "reason": f"explore={qualification['explore']['outcome']};imagine={qualification['imagine']['outcome']};research={research['status']}",
            "createdAt": _utc_now(),
            "status": "open",
        })
    return Phase3AResult(
        place_id=place["id"],
        qualification=qualification,
        research_status=research["status"],
        narrations=narrations,
        queued_for_review=queue_needed,
    )


def apply_phase3a_result_to_place(place: dict, result: Phase3AResult):
    attrs = place.setdefault("attributes", {})
    attrs["storyQualification"] = result.qualification
    attrs["phase3aResearchStatus"] = result.research_status

