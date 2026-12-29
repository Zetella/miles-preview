"""Review saved corridor drafts without changing the pilot or its checkpoints."""
import json
from pathlib import Path

from . import editorial, phase3a, phase3b
from .config import load_config
from .phase3c_provider import GeminiExploreNarrationProvider, GeminiImagineProvider
from .schema import text_sha256


def drafts(report):
    for row in report["live"]["explore"]:
        for draft in row.get("narrationRecords", []):
            yield row, draft
    for row in report["live"]["imagine"]["results"]:
        if row.get("narrationRecord"):
            yield row, row["narrationRecord"]


def is_flagged(draft):
    return draft["validation"]["status"] == "flagged" and draft["publication"]["status"] == "draft"


def review_request(row, draft):
    place = {"id": row["placeId"], "name": row["placeName"], "location": row.get("location")}
    variant = draft["variant"]
    if draft["experience"] == "explore":
        return {"place": place, "editorial": True, "duration": variant["depth"],
                "selectedFacts": (row.get("editorialResearch") or {}).get("facts", [])}
    return {"place": place, "editorial": True, "variant": variant["depth"],
            "perspective": variant["perspective"], "interpretation": row["fictionalInterpretation"]}


def reassess(report):
    results = []
    for row, draft in drafts(report):
        if not is_flagged(draft):
            continue
        quality = editorial.check_draft(draft, review_request(row, draft), draft["experience"])
        results.append({
            "narrationId": draft["id"], "placeName": row["placeName"], "experience": draft["experience"],
            "previousEditorialIssues": draft.get("editorial", {}).get("issues", []),
            "offlineEditorialCheck": quality,
            "requiresReview": True,
        })
    return {"mode": "offline-editorial-reassessment", "results": results}


def regenerate(report, narration_id, *, authorized=False):
    """Return an isolated replacement proposal. Only the paid guard updates billing."""
    matches = [(row, draft) for row, draft in drafts(report) if draft["id"] == narration_id]
    if len(matches) != 1 or not is_flagged(matches[0][1]):
        raise ValueError("Select exactly one flagged, unpublished narration by its ID.")
    if not authorized:
        raise PermissionError("Targeted regeneration requires --authorize-paid-generation.")
    config = load_config()
    if not config["safety"]["allowPaidCalls"]:
        raise PermissionError("Paid generation is disabled in engine.config.json.")
    row, draft = matches[0]
    mode = draft["experience"]
    request = review_request(row, draft)
    request["editorialFeedback"] = editorial.check_draft(draft, request, mode)["issues"]
    if mode == "explore":
        research = row.get("editorialResearch") or {}
        request["selectedFacts"] = editorial.concrete_facts(research)
        if len(request["selectedFacts"]) < 2:
            raise ValueError("The saved research has fewer than two complete source-backed facts.")
        request["duration"] = editorial.explore_duration(request["selectedFacts"])
    else:
        imagine = report["live"]["imagine"]
        world = dict(imagine["world"])
        variant = draft["variant"]
        if (world["id"], world["version"]) != (variant["worldId"], variant["worldVersion"]):
            raise ValueError("The draft and report refer to different fictional world versions.")
        for prior in imagine["results"]:
            previous = prior.get("narrationRecord")
            if previous and previous["validation"]["status"] in ("auto_passed", "human_approved"):
                phase3b._update_world_memory(world, prior["fictionalInterpretation"], generation_mode="live")
        interpretation = request["interpretation"]
        canon = world.get("memory", {}).get("canon", {}).get("places", {})
        name = interpretation["fictionalPlaceName"].strip().casefold()
        if (row.get("consistencyContradictions")
                or phase3b.detect_lore_contradictions(world, interpretation, generation_mode="live")
                or any(pid != row["placeId"] and old["fictionalPlaceName"].strip().casefold() == name
                       for pid, old in canon.items() if name)):
            raise ValueError("Resolve the saved lore conflict before regenerating this narration.")
        request["world"] = world

    from .__main__ import _gemini_components
    parts = _gemini_components(
        config, stage_name="corridor-editorial-replacement",
        authorize_paid_generation=authorized, request_scope=f"replacement:{narration_id}",
    )
    models = parts["models"]
    assessment = models.get("assessment") or "gemini-2.5-flash"
    if mode == "explore":
        provider = GeminiExploreNarrationProvider(
            client=parts["client"], guard=parts["guard"], model=models.get("exploreNarration") or assessment,
        )
    else:
        provider = GeminiImagineProvider(
            client=parts["client"], guard=parts["guard"],
            world_model=models.get("imagineWorldbuilding") or "gemini-2.5-pro",
            narration_model=models.get("imagineNarration") or assessment,
            consistency_model=models.get("worldConsistency") or assessment,
        )
    payload, quality = editorial.generate_reviewed(provider, request, mode, config)
    checks = phase3a.validate_narration(payload, {"facts": request["selectedFacts"]}) if mode == "explore" else None
    return {
        "replacesNarrationId": narration_id, "originalTextSha256": draft["textSha256"],
        "placeId": row["placeId"], "experience": mode, "text": payload["text"],
        "textSha256": text_sha256(payload["text"]), "claims": payload.get("claims", []),
        "editorial": quality, "evidenceValidation": checks,
        "publicationStatus": "draft", "requiresReview": True,
    }


def main(args, report_path: Path):
    report = json.loads(report_path.read_text(encoding="utf-8"))
    if (report.get("mode"), report.get("provider")) != ("live", "gemini"):
        raise ValueError("Use a live Gemini corridor report.")
    result = (reassess(report) if args.command == "reassess" else
              regenerate(report, args.narration_id, authorized=args.authorize_paid_generation))
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0
