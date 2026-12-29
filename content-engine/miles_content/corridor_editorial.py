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


def recovery_candidate(row, draft, opening=None, *, recorded=False):
    narration_id = draft["id"]
    original = draft["text"]
    if draft["experience"] != "imagine" or not is_flagged(draft):
        raise ValueError("Recovery requires a flagged, unpublished Imagine draft.")
    if text_sha256(original) != draft["textSha256"]:
        raise ValueError("The saved narration text does not match its checksum.")
    if row.get("consistencyContradictions"):
        raise ValueError("Resolve the saved lore contradictions before approving this draft.")
    if narration_id == APPROVED_IMAGINE and opening is None:
        revised = original
    elif narration_id in OPENING_ONLY:
        old_opening, body = opening_parts(original)
        new_opening = opening.strip() if opening else editorial.trim_imagine_opening(old_opening)
        if new_opening == old_opening:
            raise ValueError("Supply a replacement first sentence with --opening.")
        if "\n" in new_opening or editorial.incomplete_sentence(new_opening):
            raise ValueError("Provide a complete opening sentence on one line.")
        revised = new_opening + body
    else:
        raise ValueError("This narration is not eligible for Imagine recovery.")
    quality = editorial.check_draft({**draft, "text": revised}, review_request(row, draft), "imagine")
    issues = quality["issues"]
    if recorded or narration_id == APPROVED_IMAGINE:
        # Keep historical decisions readable so the immersion workflow can review them.
        issues = [issue for issue in issues if issue != "fictional_framing"]
    if issues:
        raise ValueError("Proposed narration still has flags: " + ", ".join(issues))
    return revised


def approval_path(folder, narration_id):
    return folder / "editorial-recovery" / (text_sha256(narration_id) + ".json")


def apply_recovery(report, folder):
    """Overlay reviewed decisions on the in-memory report used by the builder."""
    for row, draft in drafts(report):
        if not is_flagged(draft):
            continue
        path = approval_path(folder, draft["id"])
        if not path.is_file():
            continue
        saved = json.loads(path.read_text(encoding="utf-8"))
        if saved["narrationId"] != draft["id"] or saved["originalTextSha256"] != draft["textSha256"]:
            raise ValueError("Recovery approval no longer matches the source draft.")
        revised = recovery_candidate(row, draft, saved["opening"], recorded=True)
        draft.update(text=revised, textSha256=text_sha256(revised))
        draft["validation"] = {**draft["validation"], "status": "human_approved",
                               "notes": "Approved through corridor editorial recovery."}
    return report


def recovery_preview(report, folder, config, narration_id=None, opening=None):
    actions = []
    for row, draft in drafts(report):
        if not is_flagged(draft) or (narration_id and narration_id != draft["id"]):
            continue
        item = {"narrationId": draft["id"], "placeName": row["placeName"], "textEstimateUsd": 0}
        actions.append(item)
        if draft["id"] == FACTUAL_HOLD:
            item.update(action="hold_for_factual_verification")
            continue
        if draft["id"] not in OPENING_ONLY and draft["id"] != APPROVED_IMAGINE:
            item.update(action="manual_review")
            continue
        path = approval_path(folder, draft["id"])
        saved = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None
        if saved and saved["originalTextSha256"] != draft["textSha256"]:
            raise ValueError("Recovery approval no longer matches the source draft.")
        chosen_opening = opening if opening is not None else saved["opening"] if saved else None
        item.update(action="approve_unchanged" if draft["id"] == APPROVED_IMAGINE else "revise_opening_only",
                    approvalRecorded=bool(saved))
        try:
            if draft["id"] in OPENING_ONLY:
                item["originalOpening"] = opening_parts(draft["text"])[0]
            text = recovery_candidate(row, draft, chosen_opening)
        except ValueError as exc:
            item["blocker"] = str(exc)
            continue
        if draft["id"] in OPENING_ONLY:
            item["proposedOpening"] = opening_parts(text)[0]
        item["audioEstimateUsdIfCacheMiss"] = estimate_micro_usd(config["pricing"], GEMINI_PROFILE, text) / MICRO
    if narration_id and not actions:
        raise ValueError("No matching flagged narration.")
    return {"mode": "free-recovery-preview", "actions": actions,
            "audioEstimateUsdIfAllProposedRecordingsMissing": round(sum(
                item.get("audioEstimateUsdIfCacheMiss", 0) for item in actions
            ), 6)}


def approve_recovery(report, folder, narration_id, opening):
    for row, draft in drafts(report):
        if draft["id"] != narration_id:
            continue
        recovery_candidate(row, draft, opening)
        path = approval_path(folder, narration_id)
        decision = {"narrationId": narration_id, "originalTextSha256": draft["textSha256"], "opening": opening}
        return record_approval(path, decision)
    raise ValueError("No matching narration.")


def record_approval(path, decision):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if path.exists():
            if json.loads(path.read_text(encoding="utf-8")) != decision:
                raise ValueError("A different recovery decision is already recorded for this narration.")
        else:
            atomic_write(path, json.dumps(decision, indent=2).encode("utf-8"))
    return {"approvalRecorded": decision["narrationId"], "path": str(path)}


def approved_imagine(report):
    for row in report["live"]["imagine"]["results"]:
        draft = row.get("narrationRecord")
        if not draft or draft.get("experience") != "imagine":
            continue
        status = draft["validation"]["status"]
        if status == "human_approved" or (status == "auto_passed" and draft.get("editorial", {}).get("accepted")):
            yield row, draft


def immersion_candidate(row, draft, opening=None):
    original = draft["text"]
    if text_sha256(original) != draft["textSha256"]:
        raise ValueError("The saved narration text does not match its checksum.")
    if row.get("consistencyContradictions"):
        raise ValueError("Resolve the saved lore contradictions before approving this narration.")
    if not editorial.has_imagine_framing(original):
        raise ValueError("This narration has no recognized fictional framing.")
    try:
        old_opening, body = opening_parts(original)
    except ValueError:
        old_opening, body = original, ""
    if editorial.has_imagine_framing(body):
        raise ValueError("Fictional framing after the opening requires separate editorial review.")
    revised = editorial.trim_imagine_opening(old_opening) if opening is None else opening.strip()
    if revised == old_opening or editorial.has_imagine_framing(revised):
        raise ValueError("Supply a reviewed first sentence with --opening.")
    if "\n" in revised or "\r" in revised or editorial.incomplete_sentence(revised):
        raise ValueError("Provide a complete opening sentence on one line.")
    if opening is not None:
        try:
            opening_parts(revised)
        except ValueError:
            pass
        else:
            raise ValueError("Provide only the first sentence.")
    return old_opening, revised, revised + body


def immersion_approval_path(report_path, narration_id):
    return report_path.parent / (report_path.name + ".immersion-approvals") / (text_sha256(narration_id) + ".json")


def immersion_preview(report, report_path, narration_id=None, opening=None):
    actions = []
    config = load_config()
    for row, draft in approved_imagine(report):
        if narration_id and narration_id != draft["id"]:
            continue
        if not editorial.has_imagine_framing(draft["text"]):
            if narration_id:
                raise ValueError("This narration has no recognized fictional framing.")
            continue
        item = {"narrationId": draft["id"], "placeName": row["placeName"], "textEstimateUsd": 0,
                "originalTextSha256": draft["textSha256"], "originalText": draft["text"]}
        actions.append(item)
        path = immersion_approval_path(report_path, draft["id"])
        saved = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None
        try:
            old, new, text = immersion_candidate(row, draft, saved["opening"] if saved and opening is None else opening)
        except ValueError as exc:
            item["blocker"] = str(exc)
            continue
        item.update(originalOpening=old, proposedOpening=new, proposedTextSha256=text_sha256(text),
                    audioEstimateUsdIfCacheMiss=estimate_micro_usd(config["pricing"], GEMINI_PROFILE, text) / MICRO)
        item["approvalRecorded"] = bool(saved and saved["originalTextSha256"] == draft["textSha256"]
                                        and saved["proposedTextSha256"] == item["proposedTextSha256"])
    if narration_id and not actions:
        raise ValueError("No matching approved Imagine narration.")
    return {"mode": "free-immersion-preview", "actions": actions}


def approve_immersion(report, report_path, narration_id, opening, expected_sha):
    for row, draft in approved_imagine(report):
        if draft["id"] != narration_id:
            continue
        _, _, text = immersion_candidate(row, draft, opening)
        if text_sha256(text) != expected_sha:
            raise ValueError("Preview checksum no longer matches the correction. Run immersion-preview again.")
        decision = {"narrationId": narration_id, "originalTextSha256": draft["textSha256"],
                    "proposedTextSha256": expected_sha, "opening": opening}
        return record_approval(immersion_approval_path(report_path, narration_id), decision)
    raise ValueError("No matching approved Imagine narration.")


def apply_immersion(report, report_path):
    for row, draft in approved_imagine(report):
        path = immersion_approval_path(report_path, draft["id"])
        if not path.is_file():
            continue
        saved = json.loads(path.read_text(encoding="utf-8"))
        if saved["narrationId"] != draft["id"] or saved["originalTextSha256"] != draft["textSha256"]:
            raise ValueError("Immersion approval no longer matches the source narration.")
        _, _, text = immersion_candidate(row, draft, saved["opening"])
        if text_sha256(text) != saved["proposedTextSha256"]:
            raise ValueError("Immersion approval no longer matches the proposed correction.")
        draft.update(text=text, textSha256=saved["proposedTextSha256"])
        draft["validation"] = {**draft["validation"], "status": "human_approved",
                               "notes": "Opening approved through Imagine immersion review."}
    return report


def main(args, report_path: Path):
    report = json.loads(report_path.read_text(encoding="utf-8"))
    if (report.get("mode"), report.get("provider")) != ("live", "gemini"):
        raise ValueError("Use a live Gemini corridor report.")
    if args.command.startswith("immersion-"):
        apply_recovery(report, report_path.parent)
        if args.command == "immersion-preview":
            result = immersion_preview(report, report_path, args.narration_id, args.opening)
        else:
            result = approve_immersion(report, report_path, args.narration_id, args.opening, args.expect_text_sha256)
    elif args.command == "reassess":
        result = reassess(report)
    elif args.command == "recovery-preview":
        result = recovery_preview(report, report_path.parent, load_config(), args.narration_id, args.opening)
    elif args.command == "recovery-approve":
        result = approve_recovery(report, report_path.parent, args.narration_id, args.opening)
    else:
        result = regenerate(report, args.narration_id, authorized=args.authorize_paid_generation)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0
