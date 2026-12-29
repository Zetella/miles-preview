"""Phase 3C providers: Gemini integration with strict authorization and budget gates."""

from __future__ import annotations

import hashlib
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Optional

from .budget import MICRO, Budget


class ProviderAuthorizationError(PermissionError):
    """Raised when a paid provider is selected without explicit authorization."""


class StructuredResponseError(ValueError):
    """Raised when a provider response is malformed or fails schema checks."""


def _slugify(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (value or "").lower()).strip("-")


def _count_tokens_rough(text: str) -> int:
    # Conservative fallback when usage metadata is unavailable.
    return max(1, int(len(text or "") / 3.2))


def _estimate_from_rates(rates: dict, input_tokens: int, output_tokens: int) -> int:
    in_rate = float(rates.get("inputUsdPerMillionTokens", 0.0))
    out_rate = float(rates.get("outputUsdPerMillionTokens", 0.0))
    raw_usd = (input_tokens / 1_000_000.0) * in_rate + (output_tokens / 1_000_000.0) * out_rate
    return max(1, int(raw_usd * MICRO))


def _required(mapping: dict, key: str):
    if key not in mapping:
        raise StructuredResponseError(f"Missing required field {key!r}")
    return mapping[key]


def _validate_type(value, expected, field: str):
    if not isinstance(value, expected):
        raise StructuredResponseError(f"Field {field!r} has invalid type {type(value).__name__}")
    return value


def validate_text_quality(text: str):
    lower = (text or "").lower()
    if any(token in lower for token in ("as an ai", "json schema", "response format", "programmatically", "object field")):
        raise StructuredResponseError("Narration contains exposed implementation metadata.")
    if re.search(r"\b(\w+)\s+\1\s+\1\b", lower):
        raise StructuredResponseError("Narration contains repeated words.")
    if re.search(r"\b(as the crow flies|straight[- ]line)\b", lower):
        raise StructuredResponseError("Narration presents straight-line distance wording.")
    if re.search(r"\b(turn left|turn right|take (the )?exit|merge onto|head north|continue for)\b", lower):
        raise StructuredResponseError("Narration includes driving-instruction language.")
    if re.search(r"\b\d+(\.\d+)?\s+miles?\b", lower) and re.search(r"\b(road|drive|route|toward)\b", lower):
        raise StructuredResponseError("Narration may imply verified road-distance guidance.")


@dataclass
class GeminiUsage:
    input_tokens: int
    output_tokens: int


class GeminiStructuredClient:
    def __init__(self, *, api_key: str, api_base_url: str, timeout_seconds: int = 45):
        self.api_key = api_key
        self.api_base_url = api_base_url.rstrip("/")
        self.timeout_seconds = max(1, int(timeout_seconds))

    def generate_json(self, *, model: str, prompt: str, schema: dict, temperature: float = 0.3,
                      max_output_tokens: int = 1024) -> tuple[dict, GeminiUsage]:
        endpoint = f"{self.api_base_url}/models/{urllib.parse.quote(model)}:generateContent?key={urllib.parse.quote(self.api_key)}"
        request_payload = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {
                "temperature": float(temperature),
                "maxOutputTokens": int(max_output_tokens),
                "responseMimeType": "application/json",
                "responseSchema": schema,
            },
        }
        data = json.dumps(request_payload).encode("utf-8")
        request = urllib.request.Request(
            endpoint,
            method="POST",
            data=data,
            headers={"Content-Type": "application/json", "User-Agent": "MilesContentEngine/3.3"},
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout_seconds) as response:
                body = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            detail = ""
            try:
                detail = error.read().decode("utf-8")
            except Exception:  # noqa: BLE001
                detail = ""
            raise RuntimeError(f"Gemini API HTTP {error.code}: {detail or error.reason}") from error
        except urllib.error.URLError as error:
            raise RuntimeError(f"Gemini API connection failed: {error}") from error

        candidates = _validate_type(_required(body, "candidates"), list, "candidates")
        if not candidates:
            raise StructuredResponseError("Gemini returned no candidates.")
        first = _validate_type(candidates[0], dict, "candidates[0]")
        content = _validate_type(_required(first, "content"), dict, "content")
        parts = _validate_type(_required(content, "parts"), list, "parts")
        if not parts or not isinstance(parts[0], dict) or "text" not in parts[0]:
            raise StructuredResponseError("Gemini candidate is missing text content.")
        text = str(parts[0]["text"]).strip()
        try:
            payload = json.loads(text)
        except json.JSONDecodeError as error:
            raise StructuredResponseError(f"Gemini response is not valid JSON: {error}") from error

        usage = body.get("usageMetadata") or {}
        prompt_tokens = int(usage.get("promptTokenCount") or _count_tokens_rough(prompt))
        candidate_tokens = int(usage.get("candidatesTokenCount") or _count_tokens_rough(text))
        return payload, GeminiUsage(input_tokens=prompt_tokens, output_tokens=candidate_tokens)


class GeminiPaidGuard:
    """Shared paid-call guard with budget reserve/commit/release."""

    def __init__(self, *, config: dict, budget: Budget, authorize_paid_generation: bool, stage_name: str):
        self.config = config
        self.budget = budget
        self.authorize_paid_generation = bool(authorize_paid_generation)
        self.stage_name = stage_name
        self.request_count = 0
        self.max_requests = int(((config.get("phase3c") or {}).get("strictPilotLimits") or {}).get("maxTotalPaidRequests", 200))
        self.pricing = (((config.get("phase3c") or {}).get("gemini") or {}).get("pricingByModel") or {})

    @property
    def paid(self) -> bool:
        return True

    def _model_rates(self, model: str) -> dict:
        rates = self.pricing.get(model) or self.pricing.get("default")
        if not rates:
            raise ValueError(f"No pricing configured for Gemini model {model!r}")
        return rates

    def estimate_micro(self, *, model: str, prompt_text: str, max_output_tokens: int) -> int:
        in_tokens = _count_tokens_rough(prompt_text)
        out_tokens = max(1, int(max_output_tokens))
        return _estimate_from_rates(self._model_rates(model), in_tokens, out_tokens)

    def usage_micro(self, *, model: str, usage: GeminiUsage) -> int:
        return _estimate_from_rates(self._model_rates(model), usage.input_tokens, usage.output_tokens)

    def _assert_authorized(self):
        if not self.config["safety"]["allowPaidCalls"]:
            raise ProviderAuthorizationError("safety.allowPaidCalls is false; live paid generation is disabled.")
        if not self.authorize_paid_generation:
            raise ProviderAuthorizationError(
                "Live paid generation requires explicit authorization. Re-run with --authorize-paid-generation."
            )
        if self.request_count >= self.max_requests:
            raise ProviderAuthorizationError("strict pilot request limit reached before this call.")

    def run_paid_json(self, *, client: GeminiStructuredClient, model: str, prompt: str, schema: dict,
                      temperature: float, max_output_tokens: int, request_key: str) -> dict:
        self._assert_authorized()
        estimate = self.estimate_micro(model=model, prompt_text=prompt, max_output_tokens=max_output_tokens)
        job_id = f"phase3c:{self.stage_name}:{_slugify(model)}:{request_key}"
        self.budget.reserve(job_id, estimate, background=False)
        try:
            payload, usage = client.generate_json(
                model=model,
                prompt=prompt,
                schema=schema,
                temperature=temperature,
                max_output_tokens=max_output_tokens,
            )
            actual = self.usage_micro(model=model, usage=usage)
            self.budget.commit(job_id, actual)
            self.request_count += 1
            return payload
        except Exception:
            self.budget.release(job_id)
            raise


class GeminiStoryAssessmentProvider:
    provider_id = "gemini-story-assessment"
    paid = True

    def __init__(self, *, client: GeminiStructuredClient, guard: GeminiPaidGuard, model: str):
        self.client = client
        self.guard = guard
        self.model = model

    def assess_batch(self, requests):
        schema_obj = {
            "type": "ARRAY",
            "minItems": len(requests),
            "maxItems": len(requests),
            "items": {
                "type": "OBJECT",
                "properties": {
                    "placeId": {"type": "STRING"},
                    "method": {"type": "STRING"},
                    "explore": {
                        "type": "OBJECT",
                        "properties": {
                            "score": {"type": "NUMBER"},
                            "confidence": {"type": "NUMBER"},
                            "outcome": {"type": "STRING", "enum": ["accepted", "rejected", "needs_review"]},
                            "reason": {"type": "STRING"},
                        },
                        "required": ["score", "confidence", "outcome", "reason"],
                    },
                    "imagine": {
                        "type": "OBJECT",
                        "properties": {
                            "score": {"type": "NUMBER"},
                            "confidence": {"type": "NUMBER"},
                            "outcome": {"type": "STRING", "enum": ["accepted", "rejected", "needs_review"]},
                            "reason": {"type": "STRING"},
                        },
                        "required": ["score", "confidence", "outcome", "reason"],
                    },
                    "angles": {"type": "ARRAY", "items": {"type": "STRING"}, "minItems": 1, "maxItems": 5},
                    "uncertainties": {"type": "ARRAY", "items": {"type": "STRING"}, "maxItems": 8},
                },
                "required": ["placeId", "method", "explore", "imagine", "angles", "uncertainties"],
            },
        }
        compact_requests = []
        for req in requests:
            research = req.get("research") or {}
            facts = []
            for fact in (research.get("facts") or [])[:6]:
                facts.append({
                    "claimId": fact.get("claimId"),
                    "claimKey": fact.get("claimKey"),
                    "statement": fact.get("statement"),
                    "category": fact.get("category"),
                    "evidenceType": fact.get("evidenceType"),
                })
            compact_requests.append({
                "placeId": req["place"]["id"],
                "placeName": req["place"].get("name"),
                "discovery": (req["place"].get("attributes") or {}).get("discovery", {}),
                "researchStatus": research.get("sufficiencyStatus"),
                "facts": facts,
                "conflicts": research.get("conflicts", []),
            })
        prompt = (
            "Assess Miles travel storytelling candidates.\n"
            "Rules: output ONLY valid JSON matching schema; never invent citations; "
            "Explore requires factual grounding; Imagine can be creative but should respect geography.\n"
            "Return one result per input in the same order.\n\n"
            f"INPUT:\n{json.dumps(compact_requests, ensure_ascii=True)}"
        )
        request_key = hashlib.sha256(prompt.encode("utf-8")).hexdigest()[:20]
        payload = self.guard.run_paid_json(
            client=self.client,
            model=self.model,
            prompt=prompt,
            schema=schema_obj,
            temperature=0.2,
            max_output_tokens=1400,
            request_key=request_key,
        )
        if not isinstance(payload, list):
            raise StructuredResponseError("Assessment response must be an array.")
        return payload


class GeminiExploreNarrationProvider:
    provider_id = "gemini-explore-narration"
    paid = True

    def __init__(self, *, client: GeminiStructuredClient, guard: GeminiPaidGuard, model: str):
        self.client = client
        self.guard = guard
        self.model = model

    def generate(self, request: dict) -> dict:
        selected = request.get("selectedFacts") or []
        evidence = []
        allowed_claim_ids = set()
        allowed_keys = {}
        for fact in selected:
            cid = str(fact.get("claimId") or "")
            if cid:
                allowed_claim_ids.add(cid)
                allowed_keys[cid] = str(fact.get("claimKey") or "")
            evidence.append({
                "claimId": cid,
                "claimKey": fact.get("claimKey"),
                "statement": fact.get("statement"),
                "category": fact.get("category"),
                "evidenceType": fact.get("evidenceType"),
            })
        schema_obj = {
            "type": "OBJECT",
            "properties": {
                "text": {"type": "STRING"},
                "claims": {
                    "type": "ARRAY",
                    "minItems": 1,
                    "maxItems": max(1, min(5, len(evidence))),
                    "items": {
                        "type": "OBJECT",
                        "properties": {
                            "claimId": {"type": "STRING"},
                            "claimKey": {"type": "STRING"},
                            "statement": {"type": "STRING"},
                            "evidenceType": {"type": "STRING", "enum": ["documented", "folklore"]},
                        },
                        "required": ["claimId", "claimKey", "statement", "evidenceType"],
                    },
                },
                "angle": {"type": "STRING"},
            },
            "required": ["text", "claims", "angle"],
        }
        prompt = (
            "Generate a factual Explore narration draft for a moving traveler.\n"
            "Constraints:\n"
            "- Use only supported factual evidence; do not invent facts.\n"
            "- Keep language conversational, vivid, and concise.\n"
            "- Avoid repetitive openings, filler, implementation metadata, and repeated words.\n"
            "- Do not give driving directions or claim road distances.\n"
            "- If distance is mentioned, make no road-accuracy claim.\n"
            "- Return ONLY JSON per schema.\n\n"
            f"PLACE:\n{json.dumps({'id': request['place']['id'], 'name': request['place'].get('name'), 'duration': request.get('duration')}, ensure_ascii=True)}\n"
            f"EVIDENCE:\n{json.dumps(evidence, ensure_ascii=True)}"
        )
        request_key = hashlib.sha256(prompt.encode("utf-8")).hexdigest()[:20]
        payload = self.guard.run_paid_json(
            client=self.client,
            model=self.model,
            prompt=prompt,
            schema=schema_obj,
            temperature=0.45,
            max_output_tokens=500,
            request_key=request_key,
        )
        text = str(payload.get("text") or "").strip()
        claims = payload.get("claims") or []
        if not text:
            raise StructuredResponseError("Explore narration text is empty.")
        validate_text_quality(text)
        for claim in claims:
            cid = str(claim.get("claimId") or "")
            if cid not in allowed_claim_ids:
                raise StructuredResponseError(f"Narration claimId {cid!r} is not grounded in retained evidence.")
            if allowed_keys.get(cid) and claim.get("claimKey") != allowed_keys[cid]:
                raise StructuredResponseError("Narration claimKey does not match retained evidence.")
        return payload


class GeminiImagineProvider:
    provider_id = "gemini-imagine"
    paid = True

    def __init__(self, *, client: GeminiStructuredClient, guard: GeminiPaidGuard, world_model: str,
                 narration_model: str, consistency_model: str):
        self.client = client
        self.guard = guard
        self.world_model = world_model
        self.narration_model = narration_model
        self.consistency_model = consistency_model

    def generate_interpretation(self, *, world: dict, place: dict, nearby: list[dict], narrative_mode: str) -> dict:
        schema_obj = {
            "type": "OBJECT",
            "properties": {
                "fictionalPlaceName": {"type": "STRING"},
                "locationClassification": {"type": "STRING"},
                "historyAndLore": {"type": "STRING"},
                "importantCharacters": {
                    "type": "ARRAY", "minItems": 1, "maxItems": 3,
                    "items": {
                        "type": "OBJECT",
                        "properties": {"name": {"type": "STRING"}, "title": {"type": "STRING"}, "faction": {"type": "STRING"}},
                        "required": ["name", "title", "faction"],
                    },
                },
                "factionsAndOrganizations": {"type": "ARRAY", "minItems": 1, "maxItems": 4, "items": {"type": "STRING"}},
                "creatures": {"type": "ARRAY", "minItems": 1, "maxItems": 3, "items": {"type": "STRING"}},
                "magicSystems": {"type": "ARRAY", "minItems": 1, "maxItems": 3, "items": {"type": "STRING"}},
                "technologyLevel": {"type": "STRING"},
                "currency": {"type": "ARRAY", "minItems": 1, "maxItems": 3, "items": {"type": "STRING"}},
                "culturalTraditions": {"type": "ARRAY", "minItems": 1, "maxItems": 3, "items": {"type": "STRING"}},
                "regionalAffiliations": {"type": "ARRAY", "minItems": 1, "maxItems": 3, "items": {"type": "STRING"}},
                "pointsOfInterest": {"type": "ARRAY", "minItems": 1, "maxItems": 4, "items": {"type": "STRING"}},
                "storytellingAngles": {"type": "ARRAY", "minItems": 1, "maxItems": 4, "items": {"type": "STRING"}},
                "worldVocabulary": {"type": "ARRAY", "maxItems": 12, "items": {"type": "STRING"}},
            },
            "required": [
                "fictionalPlaceName", "locationClassification", "historyAndLore", "importantCharacters",
                "factionsAndOrganizations", "creatures", "magicSystems", "technologyLevel", "currency",
                "culturalTraditions", "regionalAffiliations", "pointsOfInterest", "storytellingAngles", "worldVocabulary",
            ],
        }
        canon = ((world.get("memory") or {}).get("canon") or {})
        prompt = (
            "Create a fictional world interpretation for a real location in Miles Imagine mode.\n"
            "Requirements: original naming, distinctive mythology, consistency with provided world bible and canon.\n"
            "No coding metadata; output JSON only.\n\n"
            f"WORLD:\n{json.dumps({'id': world.get('id'), 'name': world.get('name'), 'version': world.get('version'), 'config': world.get('config'), 'bible': world.get('bible')}, ensure_ascii=True)}\n"
            f"CANON:\n{json.dumps(canon, ensure_ascii=True)}\n"
            f"PLACE:\n{json.dumps({'id': place.get('id'), 'name': place.get('name'), 'location': place.get('location')}, ensure_ascii=True)}\n"
            f"NEARBY:\n{json.dumps(nearby, ensure_ascii=True)}\n"
            f"NARRATIVE_MODE:{narrative_mode}"
        )
        request_key = hashlib.sha256(("interp|" + prompt).encode("utf-8")).hexdigest()[:20]
        payload = self.guard.run_paid_json(
            client=self.client,
            model=self.world_model,
            prompt=prompt,
            schema=schema_obj,
            temperature=0.7,
            max_output_tokens=900,
            request_key=request_key,
        )
        return payload

    def assess_consistency(self, *, world: dict, interpretation: dict) -> dict:
        schema_obj = {
            "type": "OBJECT",
            "properties": {
                "isConsistent": {"type": "BOOLEAN"},
                "issues": {
                    "type": "ARRAY",
                    "maxItems": 8,
                    "items": {
                        "type": "OBJECT",
                        "properties": {"type": {"type": "STRING"}, "detail": {"type": "STRING"}},
                        "required": ["type", "detail"],
                    },
                },
            },
            "required": ["isConsistent", "issues"],
        }
        canon = ((world.get("memory") or {}).get("canon") or {})
        prompt = (
            "Check world-lore consistency. Return JSON only.\n"
            "Flag contradictions in names, factions, territories, characters, and world rules.\n\n"
            f"CANON:\n{json.dumps(canon, ensure_ascii=True)}\n"
            f"CANDIDATE:\n{json.dumps(interpretation, ensure_ascii=True)}"
        )
        request_key = hashlib.sha256(("consistency|" + prompt).encode("utf-8")).hexdigest()[:20]
        return self.guard.run_paid_json(
            client=self.client,
            model=self.consistency_model,
            prompt=prompt,
            schema=schema_obj,
            temperature=0.1,
            max_output_tokens=400,
            request_key=request_key,
        )

    def generate(self, request: dict) -> dict:
        interpretation = request["interpretation"]
        world = request["world"]
        place = request["place"]
        schema_obj = {
            "type": "OBJECT",
            "properties": {
                "text": {"type": "STRING"},
                "style": {"type": "STRING"},
                "variant": {"type": "STRING"},
            },
            "required": ["text", "style", "variant"],
        }
        prompt = (
            "Generate Miles Imagine narration for a traveler.\n"
            "Constraints:\n"
            "- Natural conversational companion voice.\n"
            "- Distinctive world-specific terminology.\n"
            "- Avoid repetitive openings, generic filler, implementation metadata, repeated words.\n"
            "- Do not give driving instructions.\n"
            "- Do not present straight-line distances as verified road distances.\n"
            "- Return JSON only.\n\n"
            f"WORLD:\n{json.dumps({'id': world.get('id'), 'name': world.get('name'), 'vocabulary': (world.get('config') or {}).get('vocabulary', [])}, ensure_ascii=True)}\n"
            f"PLACE:\n{json.dumps({'id': place.get('id'), 'name': place.get('name')}, ensure_ascii=True)}\n"
            f"INTERPRETATION:\n{json.dumps(interpretation, ensure_ascii=True)}\n"
            f"MODE:\n{json.dumps({'variant': request.get('variant'), 'perspective': request.get('perspective'), 'narrativeMode': request.get('narrativeMode', 'standalone')}, ensure_ascii=True)}"
        )
        request_key = hashlib.sha256(("imagine|" + prompt).encode("utf-8")).hexdigest()[:20]
        payload = self.guard.run_paid_json(
            client=self.client,
            model=self.narration_model,
            prompt=prompt,
            schema=schema_obj,
            temperature=0.65,
            max_output_tokens=700,
            request_key=request_key,
        )
        text = str(payload.get("text") or "").strip()
        if not text:
            raise StructuredResponseError("Imagine narration text is empty.")
        validate_text_quality(text)
        return payload
