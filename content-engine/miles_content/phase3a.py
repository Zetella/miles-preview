"""Phase 3A.1: qualification, factual research, and narration draft generation.

The workflow stays draft-only and keeps paid provider calls disabled by default.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, Protocol, Sequence

from . import schema, editorial
from .story_research import StoryResearchSource, RegionalStorySource, NPSStorySource
from .publish import atomic_write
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
SENSITIVE_TERMS = ("massacre", "lynching", "execution", "burial ground", "cemetery", "religion", "sacred")


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _word_count(text: str) -> int:
    return len([w for w in re.split(r"\s+", text.strip()) if w])


def _cap(value: float) -> float:
    return max(0.0, min(1.0, value))


def _normalize_claim_value(value: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9 ]+", " ", (value or "").lower()).split())


def _slugify(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")


def _source_reliability(source_type: str) -> float:
    if source_type in {"nrhp", "nps", "gnis", "state_encyclopedia", "historical_society"}:
        return 0.9
    if source_type in {"wikidata", "openstreetmap", "curated"}:
        return 0.85
    if source_type == "wikipedia":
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


def _supports_travel_context(place: dict) -> bool:
    discovery = (((place.get("attributes") or {}).get("discovery")) or {})
    return bool(place.get("location")) and discovery.get("targetMode") in {"highway_corridor", "walking_tour", "area"}


def _interesting_name_tokens(name: str) -> dict:
    lower = name.lower()
    return {
        "history": any(token in lower for token in ("fort", "battle", "historic", "museum", "courthouse", "district")),
        "engineering": any(token in lower for token in ("bridge", "dam", "mill", "tower", "rail")),
        "geography": any(token in lower for token in ("bluff", "falls", "spring", "river", "mountain", "forest", "creek")),
        "unusual": any(token in lower for token in ("mystery", "legend", "odd", "strange")),
    }


def _seed_value(value: str) -> float:
    digest = hashlib.sha256(value.encode("utf-8")).hexdigest()
    return int(digest[:6], 16) / float(0xFFFFFF)


def _research_depth(research: dict) -> dict:
    documented = [fact for fact in research.get("facts", []) if fact.get("evidenceType") == "documented"]
    folklore = [fact for fact in research.get("facts", []) if fact.get("evidenceType") == "folklore"]
    unique_doc_categories = sorted({fact.get("category") for fact in documented if fact.get("category")})
    reliable_doc = 0
    for fact in documented:
        for ref_index in fact.get("referenceIndexes", []):
            refs = research.get("references", [])
            if 0 <= ref_index < len(refs):
                if refs[ref_index].get("type") in RELIABLE_SOURCE_TYPES:
                    reliable_doc += 1
                    break
    if reliable_doc >= 4 and len(unique_doc_categories) >= 2:
        depth = "robust"
    elif reliable_doc >= 2:
        depth = "developing"
    else:
        depth = "thin"
    limitations = []
    if not documented:
        limitations.append("no_documented_facts")
    if reliable_doc < 2:
        limitations.append("few_reliable_documented_facts")
    if research.get("conflicts"):
        limitations.append("conflicting_documented_claims")
    return {
        "depth": depth,
        "documentedFacts": len(documented),
        "folkloreFacts": len(folklore),
        "reliableDocumentedFacts": reliable_doc,
        "documentedCategories": unique_doc_categories,
        "limitations": limitations,
    }


class ResearchSource(Protocol):
    source_name: str

    def collect(self, place: dict) -> dict:
        """Return {references:[...], facts:[...], errors:[...]}."""


class NarrationProvider(Protocol):
    provider_id: str
    paid: bool

    def generate(self, request: dict) -> dict:
        """Return {"text": ..., "claims": [...], "angle": ...}."""


class StoryAssessmentProvider(Protocol):
    provider_id: str
    paid: bool

    def assess_batch(self, requests: Sequence[dict]) -> list[dict]:
        """Return a structured assessment per request (same order)."""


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
                request = urllib.request.Request(url, headers={"User-Agent": "MilesContentEngine/3.1"})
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
                request = urllib.request.Request(summary_url, headers={"User-Agent": "MilesContentEngine/3.1"})
                with urllib.request.urlopen(request, timeout=self.timeout_seconds) as response:
                    payload = json.loads(response.read().decode("utf-8"))
                extract = (payload.get("extract") or "").strip()
                if extract:
                    sentence = extract.split(". ")[0].strip()
                    facts.append({
                        "claimId": f"{place['id']}:wikipedia:summary",
                        "claimKey": "wikipedia-summary",
                        "statement": sentence,
                        "normalizedValue": _normalize_claim_value(sentence),
                        "category": _fact_category_from_text(extract),
                        "evidenceType": "documented",
                        "confidence": 0.68,
                        "referenceIndexes": [len(refs) - 1],
                    })
            except Exception as error:  # noqa: BLE001
                errors.append(f"{title}: {error}")
        return {"references": refs, "facts": facts, "errors": errors}


class MockStoryAssessmentProvider:
    provider_id = "mock-story-assessment"
    paid = False

    def assess_batch(self, requests: Sequence[dict]) -> list[dict]:
        results = []
        for req in requests:
            place = req["place"]
            research = req["research"]
            depth = req["researchDepth"]
            discovery = ((place.get("attributes") or {}).get("discovery") or {})
            name_tokens = _interesting_name_tokens(place.get("name", ""))
            seed = _seed_value(place.get("id", place.get("name", "")))

            story_signals = 0.18 + (0.28 if name_tokens["history"] else 0.0) + (0.18 if name_tokens["engineering"] else 0.0)
            story_signals += 0.2 * (1 if "history" in depth["documentedCategories"] else 0.0)
            story_signals += 0.18 * (1 if "engineering" in depth["documentedCategories"] else 0.0)
            story_signals += 0.14 * (1 if "architecture" in depth["documentedCategories"] else 0.0)
            story_signals += 0.1 * (1 if _supports_travel_context(place) else 0.0)
            story_signals += (seed - 0.5) * 0.08

            strictness_penalty = 0.0
            if research.get("sufficiencyStatus") == "insufficient_evidence":
                strictness_penalty += 0.3
            if research.get("sufficiencyStatus") == "conflicting_evidence":
                strictness_penalty += 0.45
            explore_score = _cap(story_signals - strictness_penalty)

            creative_base = 0.22
            if name_tokens["geography"]:
                creative_base += 0.24
            if name_tokens["history"]:
                creative_base += 0.14
            if name_tokens["engineering"]:
                creative_base += 0.12
            if name_tokens["unusual"]:
                creative_base += 0.14
            if discovery.get("category") in {"natural_attraction", "geographic_feature", "distinctive_architecture", "engineering_achievement"}:
                creative_base += 0.18
            if _supports_travel_context(place):
                creative_base += 0.1
            if discovery.get("candidateKind") == "regional_narration":
                creative_base += 0.05
            imagine_score = _cap(creative_base + (seed - 0.5) * 0.06)

            if research.get("sufficiencyStatus") == "conflicting_evidence":
                explore_outcome = "needs_review"
                explore_reason = "Documented evidence conflicts; factual narration needs review."
            elif explore_score >= 0.62 and depth["reliableDocumentedFacts"] >= 2:
                explore_outcome = "accepted"
                explore_reason = "Evidence supports an engaging factual story for Explore."
            elif explore_score < 0.38:
                explore_outcome = "rejected"
                explore_reason = "Factual storytelling value is too weak for Explore."
            elif research.get("sufficiencyStatus") == "insufficient_evidence":
                explore_outcome = "rejected"
                explore_reason = "Promising signals exist, but documented evidence remains insufficient for factual Explore narration."
            else:
                explore_outcome = "needs_review"
                explore_reason = "Assessment confidence is moderate; requires targeted human review."

            if imagine_score >= 0.52:
                imagine_outcome = "accepted"
                imagine_reason = "Geography and setting support creative worldbuilding potential."
            elif imagine_score < 0.28:
                imagine_outcome = "rejected"
                imagine_reason = "Limited geographic or thematic material for Imagine."
            else:
                imagine_outcome = "needs_review"
                imagine_reason = "Imagine potential is unclear and benefits from curation."

            angles = []
            if name_tokens["history"] or "history" in depth["documentedCategories"]:
                angles.append("historical turning point")
            if name_tokens["engineering"] or "engineering" in depth["documentedCategories"]:
                angles.append("engineering challenge")
            if name_tokens["geography"] or discovery.get("category") in {"natural_attraction", "geographic_feature"}:
                angles.append("landscape character")
            if name_tokens["unusual"] or depth["folkloreFacts"] > 0:
                angles.append("mystery and folklore")
            if not angles:
                angles.append("local waypoint context")

            results.append({
                "placeId": place["id"],
                "method": "ai_assisted_structured_mock",
                "explore": {
                    "score": round(explore_score, 3),
                    "confidence": round(_cap(0.55 + depth["reliableDocumentedFacts"] * 0.08 - len(research.get("conflicts", [])) * 0.18), 3),
                    "outcome": explore_outcome,
                    "reason": explore_reason,
                },
                "imagine": {
                    "score": round(imagine_score, 3),
                    "confidence": round(_cap(0.6 + (0.12 if _supports_travel_context(place) else 0.0)), 3),
                    "outcome": imagine_outcome,
                    "reason": imagine_reason,
                },
                "angles": angles,
                "uncertainties": list(depth["limitations"]),
            })
        return results


class MockNarrationProvider:
    provider_id = "mock-narration"
    paid = False

    def generate(self, request: dict) -> dict:
        place = request["place"]
        duration = request["duration"]
        facts = request.get("selectedFacts", [])
        target_words = DURATION_PROFILES[duration]["words"]
        opener = f"As you pass {place['name']}, here is one story to watch for."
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
            body_bits.append("Evidence is still developing, so this draft stays conservative.")
        closer = "It is the kind of stop that can make a regular drive feel more connected to place."
        text = f"{opener} {' '.join(body_bits)} {closer}"
        words = _word_count(text)
        if words > target_words[1]:
            words_list = text.split()
            text = " ".join(words_list[:target_words[1]])
            if text[-1] not in ".!?":
                text += "."
        elif words < target_words[0]:
            text += " Keep an eye out for nearby clues that match this story."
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
        atomic_write(self.path, (json.dumps(queue, indent=2) + "\n").encode("utf-8"))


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


class ResearchCache(JsonCache):
    pass


class AssessmentCache(JsonCache):
    pass


def research_cache_key(place: dict, source_names: Sequence[str], *, depth: str = "base") -> str:
    source_refs = [(s.get("type"), s.get("ref"), s.get("url")) for s in place.get("sources", [])]
    blob = json.dumps({
        "id": place.get("id"),
        "name": place.get("name"),
        "depth": depth,
        "sources": sorted(source_names),
        "refs": source_refs,
    }, sort_keys=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:20]


def assessment_cache_key(request: dict, provider_id: str) -> str:
    blob = json.dumps({
        "provider": provider_id,
        "placeId": request["place"]["id"],
        "researchStatus": request["research"].get("sufficiencyStatus"),
        "researchDepth": request["researchDepth"]["depth"],
        **({"evidence": [(f.get("claimId"), f.get("statement"), f.get("referenceIndexes")) for f in request["research"].get("facts", [])]} if "3c2" in provider_id else {}),
        "name": request["place"].get("name"),
        "category": ((request["place"].get("attributes") or {}).get("discovery") or {}).get("category"),
    }, sort_keys=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:20]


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


def _merge_research_packets(base: dict, extra: dict) -> dict:
    merged = dict(base)
    references = list(base.get("references", []))
    facts = list(base.get("facts", []))
    errors = list(base.get("errors", []))
    existing_refs = {(r.get("type"), r.get("ref"), r.get("url")): i for i, r in enumerate(references)}
    remap = {}
    for i, ref in enumerate(extra.get("references", [])):
        key = (ref.get("type"), ref.get("ref"), ref.get("url"))
        if key not in existing_refs:
            existing_refs[key] = len(references)
            references.append(ref)
        remap[i] = existing_refs[key]
    existing_fact_ids = {f.get("claimId") for f in facts}
    for fact in extra.get("facts", []):
        if fact.get("claimId") in existing_fact_ids:
            continue
        facts.append({**fact, "referenceIndexes": [remap[i] for i in fact.get("referenceIndexes", []) if i in remap]})
        existing_fact_ids.add(fact.get("claimId"))
    errors.extend(extra.get("errors", []))
    merged["references"] = references
    merged["facts"] = facts
    merged["errors"] = errors
    return merged


def run_research(place: dict, sources: Sequence[ResearchSource], cache: ResearchCache, *,
                 jobs: Optional[JobStore] = None, depth: str = "base") -> dict:
    cache_key = research_cache_key(place, [s.source_name for s in sources], depth=depth)
    if jobs is not None:
        jobs.submit(
            f"research:{place['id']}:{depth}:{cache_key}",
            "research",
            {"placeId": place["id"], "cacheKey": cache_key, "depth": depth},
            estimate_micro=0,
            satisfied=cache.load(cache_key) is not None,
        )
    cached = cache.load(cache_key)
    if cached is not None and depth == editorial.VERSION and cached.get("errors"):
        try:
            age = (datetime.now(timezone.utc) - datetime.fromisoformat(cached["cachedAt"])).total_seconds()
        except (KeyError, ValueError, TypeError):
            age = 3601
        if age >= 3600:
            cached = None
    if cached is not None:
        cached["cacheHit"] = True
        return cached
    references, facts, errors = [], [], []
    retrieval = []
    for source in sources:
        try:
            packet = source.collect(place)
            retrieval.append({"source": source.source_name, "status": ("partial" if packet.get("facts") else "failed") if packet.get("errors") else "ok", "facts": len(packet.get("facts", []))})
        except Exception as error:  # noqa: BLE001
            packet = {"references": [], "facts": [], "errors": [str(error)]}
            retrieval.append({"source": source.source_name, "status": "failed", "error": str(error), "facts": 0})
        base_index = len(references)
        references.extend(packet.get("references", []))
        for fact in packet.get("facts", []):
            indexes = [base_index + i for i in fact.get("referenceIndexes", [])]
            facts.append({**fact, "referenceIndexes": indexes})
        errors.extend(packet.get("errors", []))
    conflicts = detect_conflicting_facts(facts)
    successful_sources = sum(1 for row in retrieval if row["status"] in ("ok", "partial"))
    failed_sources = sum(1 for row in retrieval if row["status"] in ("failed", "partial"))
    retrieval_status = "complete" if failed_sources == 0 else ("partial" if successful_sources else "failed")
    depth_stats = _research_depth({"references": references, "facts": facts, "conflicts": conflicts})
    sufficiency_status = "ok"
    if conflicts:
        sufficiency_status = "conflicting_evidence"
    elif depth_stats["reliableDocumentedFacts"] < 2:
        sufficiency_status = "insufficient_evidence"
    payload = {
        "placeId": place["id"],
        "cachedAt": _utc_now(),
        "cacheHit": False,
        "cacheKey": cache_key,
        "depthMode": depth,
        "retrievalStatus": retrieval_status,
        "sourceRetrieval": retrieval,
        "sufficiencyStatus": sufficiency_status,
        "references": references,
        "facts": facts,
        "conflicts": conflicts,
        "errors": errors,
        "documentedFacts": depth_stats["documentedFacts"],
        "folkloreFacts": depth_stats["folkloreFacts"],
        "researchDepth": depth_stats,
    }
    cache.save(cache_key, payload)
    return payload


def _is_promising_for_deeper_research(place: dict, research: dict) -> bool:
    discovery = ((place.get("attributes") or {}).get("discovery") or {})
    category = discovery.get("category")
    name_tokens = _interesting_name_tokens(place.get("name", ""))
    return (
        category in {"historic_site", "distinctive_architecture", "engineering_achievement", "natural_attraction", "geographic_feature"}
        or bool(name_tokens["history"] or name_tokens["engineering"] or name_tokens["geography"])
        or float(discovery.get("rankScore") or 0) >= 0.7
        or research.get("researchDepth", {}).get("depth") == "developing"
    )


def maybe_deepen_research(place: dict, research: dict, cache: ResearchCache, *,
                          jobs: Optional[JobStore] = None,
                          deep_sources: Optional[Sequence[ResearchSource]] = None) -> tuple[dict, str]:
    if research.get("sufficiencyStatus") != "insufficient_evidence":
        return research, "not_needed"
    if not _is_promising_for_deeper_research(place, research):
        return research, "not_promising"
    deep_sources = list(deep_sources or [PlaceMetadataResearchSource(), WikidataResearchSource(), WikipediaSummaryResearchSource()])
    deep = run_research(place, deep_sources, cache, jobs=jobs, depth="deep")
    merged = _merge_research_packets(research, deep)
    merged_conflicts = detect_conflicting_facts(merged["facts"])
    merged["conflicts"] = merged_conflicts
    merged_depth = _research_depth({"references": merged["references"], "facts": merged["facts"], "conflicts": merged_conflicts})
    merged["researchDepth"] = merged_depth
    merged["documentedFacts"] = merged_depth["documentedFacts"]
    merged["folkloreFacts"] = merged_depth["folkloreFacts"]
    merged["retrievalStatus"] = deep.get("retrievalStatus", research.get("retrievalStatus"))
    merged["sourceRetrieval"] = list(research.get("sourceRetrieval", [])) + list(deep.get("sourceRetrieval", []))
    merged["sufficiencyStatus"] = "conflicting_evidence" if merged_conflicts else (
        "insufficient_evidence" if merged_depth["reliableDocumentedFacts"] < 2 else "ok"
    )
    merged["deepeningAttempted"] = True
    merged["deepeningResult"] = "improved" if merged["sufficiencyStatus"] != "insufficient_evidence" else "still_insufficient"
    return merged, merged["deepeningResult"]


def _imagine_geo_suitability(place: dict) -> float:
    discovery = ((place.get("attributes") or {}).get("discovery") or {})
    category = discovery.get("category")
    value = 0.25
    if category in {"natural_attraction", "geographic_feature"}:
        value += 0.32
    elif category in {"distinctive_architecture", "historic_site", "engineering_achievement"}:
        value += 0.22
    elif category in {"roadside_stop", "civic_landmark", "landmark"}:
        value += 0.12
    if discovery.get("targetMode") in {"walking_tour", "highway_corridor"}:
        value += 0.1
    if discovery.get("candidateKind") == "regional_narration":
        value += 0.05
    name_tokens = _interesting_name_tokens(place.get("name", ""))
    if name_tokens["geography"]:
        value += 0.18
    if name_tokens["unusual"]:
        value += 0.14
    return _cap(value)


def evaluate_storytelling_batch(places: Sequence[dict], research_by_place: dict[str, dict], *,
                                provider: StoryAssessmentProvider,
                                cache: AssessmentCache,
                                config: dict,
                                jobs: Optional[JobStore] = None) -> dict[str, dict]:
    if provider.paid and not config["safety"]["allowPaidCalls"]:
        raise PermissionError("Paid assessment providers are disabled by safety.allowPaidCalls=false")
    batch_requests = []
    for place in places:
        research = research_by_place[place["id"]]
        req = {
            "place": place,
            "research": research,
            "researchDepth": research.get("researchDepth") or _research_depth(research),
            "geographicSuitabilityImagine": _imagine_geo_suitability(place),
        }
        batch_requests.append(req)
    output = {}
    to_assess = []
    to_assess_keys = []
    for req in batch_requests:
        key = assessment_cache_key(req, provider.provider_id)
        cached = cache.load(key)
        if jobs is not None:
            jobs.submit(
                f"assessment:{provider.provider_id}:{req['place']['id']}:{key}",
                "story_assessment",
                {"placeId": req["place"]["id"], "provider": provider.provider_id, "cacheKey": key},
                estimate_micro=0,
                satisfied=cached is not None,
            )
        if cached is None:
            to_assess.append(req)
            to_assess_keys.append(key)
        else:
            cached["cacheHit"] = True
            output[req["place"]["id"]] = cached
    if to_assess:
        assessed = provider.assess_batch(to_assess)
        for key, row in zip(to_assess_keys, assessed):
            row["cacheHit"] = False
            row["assessedAt"] = _utc_now()
            cache.save(key, row)
            output[row["placeId"]] = row
    return output


def qualify_place(place: dict, research: dict) -> dict:
    """Compatibility wrapper used by tests and focused call-sites."""
    provider = MockStoryAssessmentProvider()
    assessment = provider.assess_batch([{
        "place": place,
        "research": research,
        "researchDepth": research.get("researchDepth") or _research_depth(research),
        "geographicSuitabilityImagine": _imagine_geo_suitability(place),
    }])[0]
    return {
        "explore": {
            "outcome": assessment["explore"]["outcome"],
            "score": assessment["explore"]["score"],
            "reason": assessment["explore"]["reason"],
            "confidence": assessment["explore"]["confidence"],
        },
        "imagine": {
            "outcome": assessment["imagine"]["outcome"],
            "score": assessment["imagine"]["score"],
            "reason": assessment["imagine"]["reason"],
            "confidence": assessment["imagine"]["confidence"],
        },
        "angles": assessment["angles"],
        "assessmentMethod": assessment["method"],
        "uncertainties": assessment["uncertainties"],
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
    facts = list(research.get("facts", []))
    fact_keys = {fact.get("claimKey") for fact in facts}
    fact_ids = {fact.get("claimId") for fact in facts}
    for claim in draft.get("claims", []):
        if claim.get("claimKey") not in fact_keys:
            unsupported.append(claim)
        claim_id = claim.get("claimId")
        if claim_id and claim_id not in fact_ids:
            unsupported.append(claim)
    if research.get("conflicts"):
        checks.append("conflicting-evidence")
    if research.get("sufficiencyStatus") == "insufficient_evidence":
        checks.append("insufficient-evidence")
    if unsupported:
        checks.append("unsupported-claims")
    has_folklore_claim = any(claim.get("evidenceType") == "folklore" for claim in draft.get("claims", []))
    if has_folklore_claim and "legend" not in draft.get("text", "").lower() and "folklore" not in draft.get("text", "").lower():
        checks.append("folklore-not-labeled")
    status = "auto_passed" if not checks else "flagged"
    return {"status": status, "checks": checks or ["facts-supported"], "unsupportedClaims": unsupported}


def _narration_id(place_id: str, duration: str, generation_mode: str, ordinal: int = 0) -> str:
    base = f"{place_id}:phase3a:{duration}:{generation_mode}"
    return base if ordinal == 0 else f"{base}~{ordinal}"


def _needs_review(qualification: dict, research: dict, place: dict) -> tuple[bool, list[str]]:
    reasons = []
    if research.get("sufficiencyStatus") == "conflicting_evidence":
        reasons.append("conflicting_evidence")
    if research.get("retrievalStatus") == "failed":
        reasons.append("source_retrieval_failed")
    if qualification["explore"]["outcome"] == "needs_review" and qualification["explore"].get("confidence", 0) < 0.62:
        reasons.append("low_confidence_explore_assessment")
    text = (place.get("name") or "").lower()
    if any(token in text for token in SENSITIVE_TERMS):
        reasons.append("sensitive_subject_matter")
    if qualification["imagine"]["outcome"] == "needs_review" and qualification["imagine"].get("confidence", 0) < 0.55:
        reasons.append("low_confidence_imagine_assessment")
    return bool(reasons), reasons


@dataclass
class Phase3AResult:
    place_id: str
    qualification: dict
    research_status: str
    narrations: list[dict]
    queued_for_review: bool
    review_reasons: list[str]
    storytelling_angles: list[str]
    research_depth: dict
    assessment_method: str
    editorial_research: Optional[dict] = None


def coverage_research(place, research, cache, *, deepen=True, jobs=None):
    """Try short, local or regional angles with traceable evidence."""
    def story_facts(packet):
        attribution = r"\b(?:according to (?:local )?(?:legend|folklore)|legend has it|local legend|folk tradition)\b"
        annotated = [{**f, "evidenceType": "folklore"} if re.search(attribution, f["statement"], re.I) else f
                     for f in packet.get("facts", [])]
        return editorial.concrete_facts({**packet, "facts": annotated}, coverage=True)

    facts = story_facts(research)
    sensitive = editorial.CONSEQUENTIAL_EXPLORE
    sensitive_place = any(term in place.get("name", "").lower() for term in SENSITIVE_TERMS)
    if research.get("conflicts") or sensitive_place or sensitive.search(place.get("name", "")):
        return {**research, "facts": facts, "sufficiencyStatus": "manual_review", "storyScope": "place"}
    if deepen and sum(f["storyScope"] == "place" and f["evidenceType"] == "documented" for f in facts) < 2:
        extra = run_research(place, [RegionalStorySource()], cache, jobs=jobs, depth="coverage-regional-v1")
        research = _merge_research_packets(research, extra)
        facts = story_facts(research)
    # Consequential claims need a human check. A separate lower-risk angle may still qualify.
    safe_facts = [f for f in facts if not sensitive.search(f["statement"])]
    documented = [f for f in safe_facts if f["evidenceType"] == "documented"]
    if not documented:
        status = "manual_review" if len(safe_facts) != len(facts) else "insufficient_evidence"
    else:
        status = "ok"
    scope = "place" if any(f["storyScope"] == "place" for f in documented) else "regional_context"
    return {**research, "facts": safe_facts, "sufficiencyStatus": status, "storyScope": scope}


def run_phase3a_for_place(place: dict, *, config: dict, cache: ResearchCache, review_queue: ReviewQueue,
                          jobs: Optional[JobStore] = None, provider: Optional[NarrationProvider] = None,
                          sources: Optional[Sequence[ResearchSource]] = None, popularity_score: float = 0.0,
                          repeat_journey: bool = False, preferred_duration: Optional[str] = None,
                          assessment_provider: Optional[StoryAssessmentProvider] = None,
                          assessment_cache: Optional[AssessmentCache] = None, recent_narrations=None,
                          coverage=False, coverage_packet=None) -> Phase3AResult:
    assessment_provider = assessment_provider or MockStoryAssessmentProvider()
    assessment_cache = assessment_cache or AssessmentCache(cache.directory.parent / "assessment-cache")
    use_editorial = editorial.enabled(config)
    if sources is None:
        sources = [StoryResearchSource()] if use_editorial else [
            PlaceMetadataResearchSource(), WikidataResearchSource(), WikipediaSummaryResearchSource()]
        if use_editorial and os.environ.get("NPS_API_KEY"):
            sources.append(NPSStorySource(os.environ["NPS_API_KEY"]))
    sources = list(sources)
    research = coverage_packet if coverage_packet is not None else run_research(
        place, sources, cache, jobs=jobs, depth=editorial.VERSION if use_editorial else "base")
    if coverage and use_editorial:
        if coverage_packet is None:
            research = coverage_research(place, research, cache, jobs=jobs)
        story_facts = research["facts"]
        research["researchDepth"] = _research_depth(research)
        deepening = "targeted_regional_research"
    elif use_editorial:
        story_facts = editorial.concrete_facts(research)
        research = {**research, "facts": story_facts, "sufficiencyStatus":
                    "conflicting_evidence" if research.get("conflicts") else
                    "ok" if len(story_facts) >= 2 else "insufficient_evidence"}
        research["researchDepth"] = _research_depth(research)
        deepening = "bounded_identity_checked_research"
    else:
        research, deepening = maybe_deepen_research(place, research, cache, jobs=jobs)
    if coverage and use_editorial:
        status = research["sufficiencyStatus"]
        outcome = ("accepted" if status == "ok" else
                   "needs_review" if status == "manual_review" or research.get("errors") else "rejected")
        assessment = {"explore": {"outcome": outcome, "score": 0.8 if outcome == "accepted" else 0,
                                  "confidence": 0.8, "reason": status},
                      "imagine": {"outcome": "needs_review"}, "method": "coverage-evidence-gate"}
    elif use_editorial and research["sufficiencyStatus"] != "ok":
        assessment = MockStoryAssessmentProvider().assess_batch([{
            "place": place, "research": research, "researchDepth": research["researchDepth"],
            "geographicSuitabilityImagine": _imagine_geo_suitability(place)}])[0]
        assessment["explore"] = {"outcome": "needs_review" if research.get("errors") or research.get("conflicts") else "rejected",
                                 "score": 0.0, "confidence": 0.8,
                                 "reason": "Insufficient concrete, source-backed storytelling evidence; no paid narration requested."}
        assessment["method"] = "editorial-evidence-gate"
    else:
        assessments = evaluate_storytelling_batch(
            [place], {place["id"]: research}, provider=assessment_provider,
            cache=assessment_cache, config=config, jobs=jobs)
        assessment = assessments[place["id"]]
    qualification = {
        "explore": assessment["explore"],
        "imagine": assessment["imagine"],
        "angles": assessment.get("angles", []),
        "assessmentMethod": assessment.get("method"),
        "uncertainties": assessment.get("uncertainties", []),
        "deepening": deepening,
    }
    provider = provider or MockNarrationProvider()
    generation_mode = "live" if getattr(provider, "paid", False) else "mock"
    if provider.paid and not config["safety"]["allowPaidCalls"]:
        raise PermissionError("Paid narration providers are disabled by safety.allowPaidCalls=false")
    narrations = []
    if qualification["explore"]["outcome"] == "accepted":
        plan = [editorial.explore_duration(story_facts)] if use_editorial else build_generation_plan(
            popularity_score=popularity_score, repeat_journey=repeat_journey,
            preferred_duration=preferred_duration)
        for duration in plan:
            request = {
                "place": place,
                "duration": duration,
                "selectedFacts": story_facts if use_editorial else select_facts_for_narration(research),
                "travelContextAllowed": _supports_travel_context(place),
            }
            if use_editorial:
                request.update(editorial=True, editorialContext=editorial.recent_context(recent_narrations or []))
                if coverage:
                    request.update(coverage=True, storyScope=research["storyScope"])
            if jobs is not None:
                key = hashlib.sha256(json.dumps({
                    "provider": provider.provider_id,
                    "placeId": place["id"],
                    "duration": duration,
                    "facts": [fact.get("claimId") for fact in request["selectedFacts"]],
                }, sort_keys=True).encode("utf-8")).hexdigest()[:20]
                jobs.submit(
                    f"generation:{provider.provider_id}:{place['id']}:{duration}:{key}",
                    "narration_generation",
                    {"placeId": place["id"], "duration": duration, "provider": provider.provider_id},
                    estimate_micro=0,
                )
            if use_editorial:
                generated, quality = editorial.generate_reviewed(provider, request, "explore", config)
            else:
                generated, quality = provider.generate(request), None
            validation = validate_narration(generated, research)
            if quality and not quality["accepted"]:
                validation["status"] = "flagged"
                validation["checks"] = list(dict.fromkeys(validation["checks"] + quality["issues"]))
            narration = {
                "id": _narration_id(place["id"], duration, generation_mode, len(narrations)),
                "placeId": place["id"],
                "experience": "explore",
                "title": ("Regional stories near " + place["name"]
                          if coverage and research.get("storyScope") == "regional_context" else place["name"]),
                "text": generated["text"],
                "textSha256": schema.text_sha256(generated["text"]),
                "language": "en-US",
                "variant": {"edition": "phase3a", "depth": duration, "generationMode": generation_mode},
                "sources": [{
                    "type": "generated",
                    "ref": "phase3a",
                    "license": "N/A",
                    "attribution": "Miles Content Engine narration draft",
                    "retrievedAt": _utc_now(),
                }],
                "claims": generated.get("claims", []),
                "validation": {
                    "status": validation["status"],
                    "checkedAt": _utc_now(),
                    "checks": validation["checks"],
                    "notes": "",
                },
                "publication": {"status": "draft", "revision": None, "publishedAt": None},
            }
            if coverage:
                narration["storyScope"] = research["storyScope"]
            if use_editorial:
                narration["id"] += ":3c2"
                narration["variant"]["edition"] = editorial.VERSION
                narration["editorial"] = quality
                indexes = {i for f in story_facts for i in f.get("referenceIndexes", [])}
                for i in sorted(indexes):
                    ref = research["references"][i]
                    narration["sources"].append({k: ref[k] for k in ("type", "ref", "url", "license", "attribution", "retrievedAt") if ref.get(k) is not None})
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

    review_needed, review_reasons = _needs_review(qualification, research, place)
    if use_editorial:
        if research.get("errors") and research["sufficiencyStatus"] != "ok":
            review_reasons.append("story_research_incomplete")
        if any(n["validation"]["status"] == "flagged" for n in narrations):
            review_reasons.append("editorial_quality_gate")
        review_needed = bool(review_reasons)
    if review_needed:
        review_queue.enqueue({
            "id": f"review:place:{place['id']}",
            "dedupeKey": f"place:{place['id']}",
            "type": "qualification_or_research",
            "placeId": place["id"],
            "reason": ",".join(review_reasons),
            "createdAt": _utc_now(),
            "status": "open",
        })
    return Phase3AResult(
        place_id=place["id"],
        qualification=qualification,
        research_status=research.get("sufficiencyStatus", "insufficient_evidence"),
        narrations=narrations,
        queued_for_review=review_needed,
        review_reasons=review_reasons,
        storytelling_angles=qualification.get("angles", []),
        research_depth=research.get("researchDepth", {}),
        assessment_method=qualification.get("assessmentMethod", "unknown"),
        editorial_research={"facts": story_facts, "references": research["references"], "errors": research.get("errors", []),
                            "retrievalStatus": research.get("retrievalStatus"), "qualityPolicy": editorial.VERSION,
                            "reason": qualification["explore"].get("reason")} if use_editorial else None,
    )


def run_phase3a_batch(candidates: Sequence[dict], *, config: dict, research_cache: ResearchCache,
                      assessment_cache: AssessmentCache, review_queue: ReviewQueue,
                      jobs: Optional[JobStore] = None, narration_provider: Optional[NarrationProvider] = None,
                      assessment_provider: Optional[StoryAssessmentProvider] = None,
                      preferred_duration: Optional[str] = None, max_places: Optional[int] = None) -> dict:
    narration_provider = narration_provider or MockNarrationProvider()
    assessment_provider = assessment_provider or MockStoryAssessmentProvider()
    processed, skipped, deferred = [], [], []
    selected = list(candidates)
    if max_places is not None and len(selected) > max(0, int(max_places)):
        overflow = selected[max(0, int(max_places)):]
        selected = selected[:max(0, int(max_places))]
        for item in overflow:
            skipped.append({"placeId": item["id"], "reason": "max_places_limit"})

    low_priority_categories = {"ordinary_school", "administrative_organization", "radio_station", "utility_structure"}
    filtered = []
    for item in selected:
        discovery = ((item.get("attributes") or {}).get("discovery") or {})
        if discovery.get("category") in low_priority_categories and float(discovery.get("rankScore") or 0) < 0.58:
            deferred.append({"placeId": item["id"], "reason": "deterministic_prefilter_low_story_value"})
            continue
        filtered.append(item)

    sources = [PlaceMetadataResearchSource(), WikidataResearchSource(), WikipediaSummaryResearchSource()]
    research_by_place = {}
    for place in filtered:
        base_research = run_research(place, sources, research_cache, jobs=jobs, depth="base")
        deepened, deep_result = maybe_deepen_research(place, base_research, research_cache, jobs=jobs)
        deepened["deepeningResult"] = deep_result
        research_by_place[place["id"]] = deepened

    assessments = evaluate_storytelling_batch(
        filtered,
        research_by_place,
        provider=assessment_provider,
        cache=assessment_cache,
        config=config,
        jobs=jobs,
    )

    for place in filtered:
        assessment = assessments[place["id"]]
        research = research_by_place[place["id"]]
        result = run_phase3a_for_place(
            place,
            config=config,
            cache=research_cache,
            review_queue=review_queue,
            jobs=jobs,
            provider=narration_provider,
            sources=sources,
            preferred_duration=preferred_duration,
            assessment_provider=assessment_provider,
            assessment_cache=assessment_cache,
        )
        processed.append({
            "placeId": result.place_id,
            "research": {
                "retrievalStatus": research.get("retrievalStatus"),
                "sufficiencyStatus": research.get("sufficiencyStatus"),
                "depth": result.research_depth,
                "deepeningResult": research.get("deepeningResult"),
                "limitations": result.research_depth.get("limitations", []),
                "sourceRetrieval": research.get("sourceRetrieval", []),
            },
            "assessment": {
                "method": result.assessment_method,
                "cacheHit": bool(assessment.get("cacheHit")),
                "explore": result.qualification["explore"],
                "imagine": result.qualification["imagine"],
                "angles": result.storytelling_angles,
                "uncertainties": result.qualification.get("uncertainties", []),
            },
            "narrationDrafts": [n["id"] for n in result.narrations],
            "narrationRecords": result.narrations,
            "queuedForReview": result.queued_for_review,
            "reviewReasons": result.review_reasons,
        })
    return {"processed": processed, "skipped": skipped, "deferred": deferred}


def apply_phase3a_result_to_place(place: dict, result: Phase3AResult):
    attrs = place.setdefault("attributes", {})
    attrs["storyQualification"] = result.qualification
    attrs["phase3aResearchStatus"] = result.research_status
    attrs["phase3aAngles"] = list(result.storytelling_angles)
    attrs["phase3aResearchDepth"] = result.research_depth


