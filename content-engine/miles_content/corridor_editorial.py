"""Review saved corridor drafts without changing the pilot or its checkpoints."""
import fcntl
import json
import re
from pathlib import Path

from . import editorial, phase3a, phase3b
from .audio_keys import GEMINI_PROFILE
from .budget import MICRO, estimate_micro_usd
from .config import load_config
from .publish import atomic_write
from .phase3c_provider import GeminiExploreNarrationProvider, GeminiImagineProvider
from .schema import text_sha256


APPROVED_IMAGINE = "wikidata-q7083972:phase3b:glasswater-marches:v1:standard:traveler:live:3c2"
OPENING_ONLY = {
    f"{place}:phase3b:glasswater-marches:v1:standard:traveler:live:3c2"
    for place in ("openstreetmap-way-223974775", "wikidata-q141804787", "openstreetmap-node-154330562")
}
FACTUAL_HOLD = "wikidata-q49480165:phase3a:short:live:3c2"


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
    if narration_id in OPENING_ONLY or narration_id in (APPROVED_IMAGINE, FACTUAL_HOLD):
        raise ValueError("This draft has a specific recovery action. Run recovery-preview.")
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


def opening_parts(text):
    match = re.search(r"(?<!\b[A-Z]\.)(?<!\bMr\.)(?<!\bDr\.)(?<!\bMrs\.)"
                      r"(?<=[.!?])\s+(?=\S)", text)
    if not match:
        raise ValueError("Could not isolate an opening sentence from the story body.")
    return text[:match.start()], text[match.start():]


def approved_with_framing(draft):
    return (draft["experience"] == "imagine"
            and draft["validation"]["status"] in ("auto_passed", "human_approved")
            and bool(editorial.IMAGINE_FRAMING.search(draft["text"])))


def recovery_candidate(row, draft, opening=None):
    narration_id = draft["id"]
    original = draft["text"]
    approved = approved_with_framing(draft)
    if draft["experience"] != "imagine" or not (is_flagged(draft) or approved):
        raise ValueError("Recovery requires a flagged Imagine draft or an approved Imagine story with fictional framing.")
    if text_sha256(original) != draft["textSha256"]:
        raise ValueError("The saved narration text does not match its checksum.")
    if row.get("consistencyContradictions"):
        raise ValueError("Resolve the saved lore contradictions before approving this draft.")
    if narration_id == APPROVED_IMAGINE and opening is None and not approved:
        revised = original
    elif narration_id in OPENING_ONLY or approved:
        if opening is None:
            revised = editorial.trim_imagine_opening(original)
            if revised == original:
                raise ValueError("No safe automatic edit. If the framing is confined to the first sentence, supply --opening.")
        else:
            old_opening, body = opening_parts(original)
            new_opening = opening.strip()
            if new_opening == old_opening:
                raise ValueError("The replacement opening matches the original.")
            if approved and not editorial.IMAGINE_FRAMING.search(old_opening):
                raise ValueError("The framing is outside the opening. Preserve the existing approved story for manual review.")
            if "\n" in new_opening or editorial.incomplete_sentence(new_opening):
                raise ValueError("Provide a complete opening sentence on one line.")
            revised = new_opening + body
    else:
        raise ValueError("This narration is not eligible for Imagine recovery.")
    quality = editorial.check_draft({**draft, "text": revised}, review_request(row, draft), "imagine")
    if not quality["accepted"]:
        raise ValueError("Proposed narration still has flags: " + ", ".join(quality["issues"]))
    return revised


def approval_path(folder, narration_id):
    return folder / "editorial-recovery" / (text_sha256(narration_id) + ".json")


def apply_recovery(report, folder):
    """Overlay reviewed decisions on the in-memory report used by the builder."""
    for row, draft in drafts(report):
        if not (is_flagged(draft) or approved_with_framing(draft)):
            continue
        path = approval_path(folder, draft["id"])
        if not path.is_file():
            continue
        saved = json.loads(path.read_text(encoding="utf-8"))
        if saved["narrationId"] != draft["id"] or saved["originalTextSha256"] != draft["textSha256"]:
            raise ValueError("Recovery approval no longer matches the source draft.")
        revised = recovery_candidate(row, draft, saved["opening"])
        if saved.get("correctedTextSha256", text_sha256(revised)) != text_sha256(revised):
            raise ValueError("Recovery text no longer matches the approved correction.")
        draft.update(text=revised, textSha256=text_sha256(revised))
        draft["validation"] = {**draft["validation"], "status": "human_approved",
                               "notes": "Approved through corridor editorial recovery."}
    return report


def recovery_preview(report, folder, config, narration_id=None, opening=None):
    actions = []
    for row, draft in drafts(report):
        approved = approved_with_framing(draft)
        if not (is_flagged(draft) or approved) or (narration_id and narration_id != draft["id"]):
            continue
        item = {"narrationId": draft["id"], "placeName": row["placeName"], "textEstimateUsd": 0}
        actions.append(item)
        if draft["id"] == FACTUAL_HOLD:
            item.update(action="hold_for_factual_verification")
            continue
        if not approved and draft["id"] not in OPENING_ONLY and draft["id"] != APPROVED_IMAGINE:
            item.update(action="manual_review")
            continue
        path = approval_path(folder, draft["id"])
        saved = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None
        if saved and saved["originalTextSha256"] != draft["textSha256"]:
            raise ValueError("Recovery approval no longer matches the source draft.")
        chosen_opening = opening if opening is not None else saved["opening"] if saved else None
        item.update(action="approve_unchanged" if draft["id"] == APPROVED_IMAGINE and not approved else "revise_opening_only",
                    approvalRecorded=bool(saved))
        if draft["id"] in OPENING_ONLY or approved:
            try:
                item["originalOpening"] = opening_parts(draft["text"])[0]
            except ValueError:
                item["originalOpening"] = draft["text"]
        try:
            text = recovery_candidate(row, draft, chosen_opening)
        except ValueError as exc:
            item["blocker"] = str(exc)
            continue
        changed = text != draft["text"]
        item["textChanged"] = changed
        item["audioCacheKeyChanges"] = changed
        if changed:
            try:
                item["proposedOpening"] = opening_parts(text)[0]
            except ValueError:
                item["proposedOpening"] = text
        item["audioEstimateUsdIfCacheMiss"] = estimate_micro_usd(config["pricing"], GEMINI_PROFILE, text) / MICRO
    if narration_id and not actions:
        raise ValueError("No matching narration eligible for recovery.")
    return {"mode": "free-recovery-preview", "actions": actions,
            "audioEstimateUsdIfAllProposedRecordingsMissing": round(sum(
                item.get("audioEstimateUsdIfCacheMiss", 0) for item in actions
            ), 6)}


def approve_recovery(report, folder, narration_id, opening):
    for row, draft in drafts(report):
        if draft["id"] != narration_id:
            continue
        corrected = recovery_candidate(row, draft, opening)
        path = approval_path(folder, narration_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        decision = {"narrationId": narration_id, "originalTextSha256": draft["textSha256"], "opening": opening,
                    "correctedTextSha256": text_sha256(corrected)}
        with path.with_suffix(".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if path.exists():
                existing = json.loads(path.read_text(encoding="utf-8"))
                expected = decision if "correctedTextSha256" in existing else {
                    key: value for key, value in decision.items() if key != "correctedTextSha256"
                }
                if existing != expected:
                    raise ValueError("A different recovery decision is already recorded for this draft.")
            else:
                atomic_write(path, json.dumps(decision, indent=2).encode("utf-8"))
        return {"approvalRecorded": narration_id, "path": str(path)}
    raise ValueError("No matching narration.")


def main(args, report_path: Path):
    report = json.loads(report_path.read_text(encoding="utf-8"))
    if (report.get("mode"), report.get("provider")) != ("live", "gemini"):
        raise ValueError("Use a live Gemini corridor report.")
    if args.command == "reassess":
        result = reassess(report)
    elif args.command == "recovery-preview":
        result = recovery_preview(report, report_path.parent, load_config(), args.narration_id, args.opening)
    elif args.command == "recovery-approve":
        result = approve_recovery(report, report_path.parent, args.narration_id, args.opening)
    else:
        result = regenerate(report, args.narration_id, authorized=args.authorize_paid_generation)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0
