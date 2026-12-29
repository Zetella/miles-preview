"""Command line: python3 -m miles_content <command>.

Default behavior is offline/mock. Paid provider calls require explicit runtime authorization.
"""

import argparse
import copy
import hashlib
import fcntl
import json
import os
import sys
from urllib.parse import urlsplit
from pathlib import Path

from . import discovery, jobs as jobs_module, legacy, phase3a, phase3b, publish as publish_module, schema, editorial
from .budget import Budget, BudgetError, MICRO
from .config import load_config
from .phase3c_provider import (
    GeminiExploreNarrationProvider,
    GeminiHTTPError,
    GeminiImagineProvider,
    GeminiPaidGuard,
    GeminiStoryAssessmentProvider,
    GeminiStructuredClient,
)

REPO = Path(__file__).resolve().parents[2]
STATE = Path(__file__).resolve().parents[1] / "state"


def _usd(micro):
    return f"${micro / MICRO:.4f}"


def _require_live_provider_args(args):
    if args.provider != "gemini":
        return
    if not os.environ.get("GEMINI_API_KEY"):
        raise ValueError("GEMINI_API_KEY is required for provider=gemini.")
    if not args.authorize_paid_generation:
        raise ValueError("provider=gemini requires --authorize-paid-generation.")


def _gemini_client(gemini_cfg):
    api_key = os.environ.get("GEMINI_API_KEY", "")
    if not api_key.strip():
        raise ValueError("Export GEMINI_API_KEY in this shell. GOOGLE_API_KEY is not used by Miles.")
    if any(not 33 <= ord(char) <= 126 for char in api_key) or any(char in api_key for char in ("'", '"')):
        raise ValueError("GEMINI_API_KEY contains whitespace, quotes or invalid characters. Re-export the key.")
    base_url = gemini_cfg.get("apiBaseUrl") or "https://generativelanguage.googleapis.com/v1beta"
    try:
        endpoint = urlsplit(base_url)
        timeout = int(gemini_cfg.get("timeoutSeconds") or 45)
        if (endpoint.scheme != "https" or not endpoint.hostname or endpoint.username is not None
                or endpoint.query or endpoint.fragment):
            raise ValueError
    except (TypeError, ValueError, AttributeError):
        raise ValueError("Check Gemini apiBaseUrl (HTTPS without credentials or query) and timeoutSeconds.") from None
    return GeminiStructuredClient(
        api_key=api_key,
        api_base_url=base_url,
        timeout_seconds=timeout,
        thinking_by_model=gemini_cfg.get("thinkingByModel"),
    )


def cmd_gemini_auth_check(args):
    gemini_cfg = (load_config().get("phase3c") or {}).get("gemini") or {}
    models = gemini_cfg.get("models") or {}
    assessment = models.get("assessment") or "gemini-2.5-flash"
    explore_narration = models.get("exploreNarration") or assessment
    world_consistency = models.get("worldConsistency") or assessment
    tasks = {
        "assessment": assessment,
        "exploreEditorialReview": models.get("assessment") or explore_narration,
        "imagineEditorialReview": models.get("assessment") or world_consistency,
        "exploreNarration": explore_narration,
        "imagineWorldbuilding": models.get("imagineWorldbuilding") or "gemini-2.5-pro",
        "imagineNarration": models.get("imagineNarration") or assessment,
        "worldConsistency": world_consistency,
    }
    try:
        client = _gemini_client(gemini_cfg)
        if not isinstance(client.model_metadata().get("models"), list):
            raise RuntimeError("Gemini returned an invalid model list.")
    except (ValueError, RuntimeError) as error:
        print(f"Gemini model list check failed: {error}", file=sys.stderr)
        return 1

    print("Gemini model list accessible using exported GEMINI_API_KEY.")
    available = True
    for model in dict.fromkeys(tasks.values()):
        labels = ", ".join(task for task, configured in tasks.items() if configured == model)
        try:
            methods = client.model_metadata(model).get("supportedGenerationMethods")
            if not isinstance(methods, list) or "generateContent" not in methods:
                raise RuntimeError("model metadata does not advertise generateContent")
        except RuntimeError as error:
            print(f"{labels}: {error}", file=sys.stderr)
            available = False
        else:
            print(f"{labels}: model available and advertises generateContent")
    print("Metadata only. Generation authorization, billing and structured output were not tested.")
    return 0 if available else 1


def _gemini_components(config: dict, *, stage_name: str, authorize_paid_generation: bool, request_scope=None, progress=None):
    gemini_cfg = ((config.get("phase3c") or {}).get("gemini") or {})
    models = gemini_cfg.get("models") or {}
    client = _gemini_client(gemini_cfg)
    budget = Budget(STATE / "budget.json", config)
    guard = GeminiPaidGuard(
        config=config,
        budget=budget,
        authorize_paid_generation=authorize_paid_generation,
        stage_name=stage_name, request_scope=request_scope, progress=progress,
    )
    return {
        "client": client,
        "guard": guard,
        "models": models,
        "budget": budget,
    }


def _estimate_phase3c_pilot_cost(config: dict, *, explore_count: int, imagine_count: int) -> dict:
    gemini_cfg = ((config.get("phase3c") or {}).get("gemini") or {})
    rates = gemini_cfg.get("pricingByModel") or {}
    models = gemini_cfg.get("models") or {}

    def rates_for(model_name: str):
        return rates.get(model_name) or rates.get("default") or {"inputUsdPerMillionTokens": 1.5, "outputUsdPerMillionTokens": 7.5}

    # Conservative planning assumptions for preview-only estimates.
    assumptions = {
        "assessment": {"in": 2200, "out": 320, "count": explore_count},
        "exploreNarration": {"in": 1400, "out": 280, "count": explore_count},
        "imagineWorldbuilding": {"in": 2400, "out": 700, "count": imagine_count},
        "worldConsistency": {"in": 1400, "out": 220, "count": imagine_count},
        "imagineNarration": {"in": 1700, "out": 360, "count": imagine_count},
    }
    if editorial.enabled(config):
        turns = min(1, max(0, int((config.get("editorial") or {}).get("maxRevisions", 1)))) + 1
        assumptions["assessment"]["in"] = 5000
        assumptions["exploreNarration"].update({"in": 4500, "count": explore_count * turns})
        assumptions["imagineNarration"].update({"in": 5000, "count": imagine_count * turns})
        assumptions["editorialReview"] = {"in": 7000, "out": 2048, "count": (explore_count + imagine_count) * turns}
    rows = []
    total_micro = 0
    output_defaults = {"assessment": 3072, "exploreNarration": 4096,
                       "imagineWorldbuilding": 4096, "worldConsistency": 2048, "imagineNarration": 3072, "editorialReview": 2048}
    for task_key, meta in assumptions.items():
        meta["out"] = int((gemini_cfg.get("outputTokensByTask") or {}).get(task_key, output_defaults[task_key]))
        model = models.get(task_key) or models.get("assessment") or "gemini-2.5-flash"
        r = rates_for(model)
        per_request_usd = ((meta["in"] / 1_000_000.0) * float(r["inputUsdPerMillionTokens"])) + (
            (meta["out"] / 1_000_000.0) * float(r["outputUsdPerMillionTokens"])
        )
        subtotal_micro = int(per_request_usd * MICRO * meta["count"])
        total_micro += subtotal_micro
        rows.append({
            "task": task_key,
            "model": model,
            "requestCount": meta["count"],
            "assumedInputTokensPerRequest": meta["in"],
            "assumedOutputTokensPerRequest": meta["out"],
            "estimatedSubtotalUsd": round(subtotal_micro / MICRO, 6),
        })
    return {
        "exploreCount": explore_count,
        "imagineCount": imagine_count,
        "lineItems": rows,
        "estimatedTotalUsd": round(total_micro / MICRO, 6),
        "notes": "Planning estimate using initial output ceilings; retries require fresh reservations and may cost more.",
    }


def cmd_validate(args):
    lib = legacy.import_legacy(args.root)
    errors = schema.validate_library(lib) + legacy.verify_audio_files(args.root, lib)
    print(f"places={len(lib['places'])} narrations={len(lib['narrations'])} audio={len(lib['audio'])}")
    for error in errors:
        print("ERROR", error)
    return 1 if errors else 0


def cmd_roundtrip(args):
    """Prove the legacy files can be regenerated exactly from the central library."""
    lib = legacy.import_legacy(args.root)
    root, bad = Path(args.root), []
    for profile in ("neural2-d-v1", "gemini-algieba-v1"):
        for name, data in legacy.export_audio_index_files(lib, profile).items():
            if (root / "premium" / name).read_bytes() != data:
                bad.append(name)
    manifest = json.loads((root / "premium/explore-cloud-manifest.json").read_text("utf-8"))
    if legacy.export_cloud_manifest(lib) != manifest:
        bad.append("explore-cloud-manifest.json")
    print("round trip OK" if not bad else "MISMATCH: " + ", ".join(bad))
    return 1 if bad else 0


def cmd_export(args):
    lib = legacy.import_legacy(args.root)
    out = Path(args.out)
    publish_module.atomic_write(out / "library.json", json.dumps(lib, ensure_ascii=True, indent=1).encode() + b"\n")
    print("wrote", out / "library.json")


def cmd_publish(args):
    lib = legacy.import_legacy(args.root)
    manifest = publish_module.publish(lib, args.out)
    print(f"published revision {manifest['libraryRevision']}: {len(manifest['shards'])} shards -> {args.out}")


def cmd_plan_audio(args):
    config = load_config()
    lib = legacy.import_legacy(args.root)
    store = jobs_module.JobStore(STATE / "jobs.json")
    plan = jobs_module.plan_audio(lib, store, config, args.profile)
    print(f"queued={len(plan['queued'])} already-audio={plan['satisfied']} duplicates={plan['duplicates']}")
    print(f"estimated cost if ever generated: {_usd(plan['estimateMicroUsd'])} (dry run; nothing was spent)")


def cmd_status(args):
    config = load_config()
    status = Budget(STATE / "budget.json", config).status()
    counts = {}
    for job in jobs_module.JobStore(STATE / "jobs.json").all():
        counts[job["status"]] = counts.get(job["status"], 0) + 1
    print(json.dumps({"budget": status, "jobs": counts,
                      "deviceNarrationFallback": config["safety"]["deviceNarrationFallback"]}, indent=2))


def cmd_schema(args):
    text = json.dumps(schema.json_schema(), indent=2) + "\n"
    target = Path(__file__).resolve().parents[1] / "schema/miles-content.v1.schema.json"
    target.write_text(text, encoding="utf-8")
    print("wrote", target)


def cmd_discover(args):
    config = discovery.load_discovery_config(args.config)
    lib = legacy.import_legacy(args.root)
    report = discovery.discover_candidates(lib, config, dry_run=(not args.apply))
    if args.out:
        publish_module.atomic_write(Path(args.out), (json.dumps(report, indent=2) + "\n").encode("utf-8"))
    if args.apply and report.get("sourceErrors") and not args.allow_partial_sources:
        print("refusing --apply because one or more sources failed; rerun when sources are healthy or pass --allow-partial-sources")
        for error in report["sourceErrors"]:
            print(f"  source-failure target={error['targetId']} source={error['source']}: {error['error']}")
        return 2
    if args.apply:
        merged = discovery.merge_discoveries_as_drafts(lib, report)
        out = Path(args.apply_out or (STATE / "discovery-library.json"))
        publish_module.atomic_write(out, (json.dumps(merged, ensure_ascii=True, indent=1) + "\n").encode("utf-8"))
        print(f"applied {len(report['proposedPlaces'])} draft discoveries -> {out}")
    print(f"dry-run={report['dryRun']} targets={len(report['results'])} proposed={len(report['proposedPlaces'])} duplicates={len(report['duplicates'])} coverage={report.get('coverage', {}).get('status')}")
    for row in report["results"]:
        print(f"- {row['targetId']} mode={row['mode']} env={row['environment']} selected={row['selected']} duplicates={row['duplicates']} coverage={row.get('coverage', {}).get('status')}")
    if args.out:
        print("report", args.out)


def cmd_phase3a(args):
    config = load_config()
    _require_live_provider_args(args)
    lib = legacy.import_legacy(args.root)
    if args.discovery_report:
        report = json.loads(Path(args.discovery_report).read_text("utf-8"))
    else:
        if not args.discovery_config:
            raise ValueError("phase3a needs --discovery-report or --discovery-config")
        discover_config = discovery.load_discovery_config(args.discovery_config)
        report = discovery.discover_candidates(lib, discover_config, dry_run=True)
    proposed_places = report.get("proposedPlaces", [])
    research_cache = phase3a.ResearchCache(STATE / "research-cache")
    assessment_cache = phase3a.AssessmentCache(STATE / "assessment-cache")
    review_queue = phase3a.ReviewQueue(STATE / "review-queue.json")
    store = jobs_module.JobStore(STATE / "jobs.json")
    base_places = {p["id"]: p for p in lib["places"]}
    candidates = [base_places.get(candidate["id"], candidate) for candidate in proposed_places]
    narration_provider = None
    assessment_provider = None
    if args.provider == "gemini":
        gemini = _gemini_components(
            config,
            stage_name="phase3a",
            authorize_paid_generation=args.authorize_paid_generation,
        )
        models = gemini["models"]
        narration_provider = GeminiExploreNarrationProvider(
            client=gemini["client"],
            guard=gemini["guard"],
            model=models.get("exploreNarration") or models.get("assessment") or "gemini-2.5-flash",
        )
        assessment_provider = GeminiStoryAssessmentProvider(
            client=gemini["client"],
            guard=gemini["guard"],
            model=models.get("assessment") or "gemini-2.5-flash",
        )
    workflow = phase3a.run_phase3a_batch(
        candidates,
        config=config,
        research_cache=research_cache,
        assessment_cache=assessment_cache,
        review_queue=review_queue,
        jobs=store,
        narration_provider=narration_provider,
        assessment_provider=assessment_provider,
        preferred_duration=args.preferred_duration,
        max_places=args.max_places,
    )
    results = workflow["processed"]
    skipped = workflow["skipped"]
    deferred = workflow["deferred"]
    draft_narrations = []
    for row in results:
        place = next((p for p in candidates if p["id"] == row["placeId"]), None)
        if place is None:
            continue
        pseudo_result = phase3a.Phase3AResult(
            place_id=row["placeId"],
            qualification={
                "explore": row["assessment"]["explore"],
                "imagine": row["assessment"]["imagine"],
                "angles": row["assessment"]["angles"],
                "assessmentMethod": row["assessment"]["method"],
                "uncertainties": row["assessment"]["uncertainties"],
            },
            research_status=row["research"]["sufficiencyStatus"],
            narrations=[],
            queued_for_review=row["queuedForReview"],
            review_reasons=row["reviewReasons"],
            storytelling_angles=row["assessment"]["angles"],
            research_depth=row["research"]["depth"],
            assessment_method=row["assessment"]["method"],
        )
        phase3a.apply_phase3a_result_to_place(place, pseudo_result)
        draft_narrations.extend(row.get("narrationRecords", []))
    output = {
        "createdAt": phase3a._utc_now(),
        "phase": "3a.1",
        "assessmentLayer": "gemini-structured" if args.provider == "gemini" else "provider-independent-batch",
        "provider": args.provider,
        "placesProcessed": len(results),
        "placesSkipped": len(skipped),
        "placesDeferred": len(deferred),
        "narrationDrafts": sum(len(row["narrationDrafts"]) for row in results),
        "skipped": skipped,
        "deferred": deferred,
        "results": results,
    }
    if args.out:
        publish_module.atomic_write(Path(args.out), (json.dumps(output, indent=2) + "\n").encode("utf-8"))
    if args.apply:
        merged = copy.deepcopy(lib)
        by_id = {p["id"]: p for p in merged["places"]}
        for candidate in proposed_places:
            pid = candidate["id"]
            if pid not in by_id:
                merged["places"].append(candidate)
                by_id[pid] = merged["places"][-1]
        for item in results:
            pid = item["placeId"]
            place = by_id.get(pid)
            if place is None:
                continue
            attrs = place.setdefault("attributes", {})
            attrs["storyQualification"] = item["qualification"]
            attrs["phase3aResearchStatus"] = item["researchStatus"]
        existing_narration_ids = {n["id"] for n in merged["narrations"]}
        for narration in draft_narrations:
            if narration["id"] not in existing_narration_ids:
                merged["narrations"].append(narration)
                existing_narration_ids.add(narration["id"])
        target = Path(args.apply_out or (STATE / "phase3a-library.json"))
        publish_module.atomic_write(target, (json.dumps(merged, ensure_ascii=True, indent=1) + "\n").encode("utf-8"))
        print(f"applied phase3a drafts -> {target}")
    accepted_explore = sum(1 for row in results if row["assessment"]["explore"]["outcome"] == "accepted")
    accepted_imagine = sum(1 for row in results if row["assessment"]["imagine"]["outcome"] == "accepted")
    needs_review = sum(1 for row in results if row["queuedForReview"])
    print(f"phase3a.1 processed={len(results)} skipped={len(skipped)} deferred={len(deferred)} explore_accepted={accepted_explore} imagine_accepted={accepted_imagine} review_queue={needs_review} drafts={output['narrationDrafts']}")
    if args.out:
        print("report", args.out)


def cmd_phase3b(args):
    config = load_config()
    _require_live_provider_args(args)
    lib = legacy.import_legacy(args.root)
    phase3a_report = json.loads(Path(args.phase3a_report).read_text("utf-8"))
    discovery_places = {}
    if args.discovery_report:
        discovery_report = json.loads(Path(args.discovery_report).read_text("utf-8"))
        for place in discovery_report.get("proposedPlaces", []):
            discovery_places[place["id"]] = place

    state_dir = STATE
    world_store = phase3b.WorldStore(state_dir / "worlds")
    config_overrides = json.loads(Path(args.world_config).read_text("utf-8")) if args.world_config else None
    bible_overrides = json.loads(Path(args.world_bible).read_text("utf-8")) if args.world_bible else None
    world = world_store.get_or_create(
        args.world_id,
        archetype=args.world_archetype,
        name=args.world_name,
        version=args.world_version,
        config_overrides=config_overrides,
        bible_overrides=bible_overrides,
    )

    interpretation_cache = phase3b.FictionInterpretationCache(state_dir / "imagine-interp-cache")
    narration_cache = phase3b.ImagineNarrationCache(state_dir / "imagine-narration-cache")
    store = jobs_module.JobStore(state_dir / "jobs.json")
    provider = phase3b.MockImagineNarrationProvider()
    if args.provider == "gemini":
        gemini = _gemini_components(
            config,
            stage_name="phase3b",
            authorize_paid_generation=args.authorize_paid_generation,
        )
        models = gemini["models"]
        provider = GeminiImagineProvider(
            client=gemini["client"],
            guard=gemini["guard"],
            world_model=models.get("imagineWorldbuilding") or "gemini-2.5-pro",
            narration_model=models.get("imagineNarration") or models.get("assessment") or "gemini-2.5-flash",
            consistency_model=models.get("worldConsistency") or models.get("assessment") or "gemini-2.5-flash",
        )
    base_places = {p["id"]: p for p in lib["places"]}
    base_places.update(discovery_places)
    report = phase3b.run_phase3b_batch(
        phase3a_report=phase3a_report,
        world=world,
        base_places=base_places,
        interpretation_cache=interpretation_cache,
        narration_cache=narration_cache,
        provider=provider,
        config=config,
        jobs=store,
        variant=args.variant,
        perspective=args.perspective,
        narrative_mode=args.narrative_mode,
    )
    world_store.save(world)
    if args.out:
        publish_module.atomic_write(Path(args.out), (json.dumps(report, indent=2) + "\n").encode("utf-8"))
        print("report", args.out)

    if args.apply:
        merged = copy.deepcopy(lib)
        by_id = {p["id"]: p for p in merged["places"]}
        for place in discovery_places.values():
            if place["id"] not in by_id:
                merged["places"].append(place)
                by_id[place["id"]] = merged["places"][-1]
        existing_narration_ids = {n["id"] for n in merged["narrations"]}
        for row in report.get("results", []):
            interpretation = row.get("fictionalInterpretation")
            place = by_id.get(row.get("placeId"))
            if place is not None and interpretation:
                attrs = place.setdefault("attributes", {})
                imagine_by_world = attrs.setdefault("imagineWorlds", {})
                imagine_by_world[world["id"]] = {
                    "worldVersion": world.get("version"),
                    "generationMode": report.get("generationMode", "mock"),
                    "fictionalPlaceName": interpretation.get("fictionalPlaceName"),
                    "locationClassification": interpretation.get("locationClassification"),
                    "regionalAffiliations": interpretation.get("regionalAffiliations", []),
                    "storytellingAngles": interpretation.get("storytellingAngles", []),
                }
            narration = row.get("narrationRecord")
            if narration and narration["id"] not in existing_narration_ids:
                merged["narrations"].append(narration)
                existing_narration_ids.add(narration["id"])
        target = Path(args.apply_out or (STATE / "phase3b-library.json"))
        publish_module.atomic_write(target, (json.dumps(merged, ensure_ascii=True, indent=1) + "\n").encode("utf-8"))
        print(f"applied phase3b drafts -> {target}")

    counts = report["counts"]
    review = report["reviewReporting"]
    print(
        "phase3b world={world} v{version} processed={processed} accepted={accepted} rejected={rejected} "
        "deferred_auto={deferred} manual_review={manual} drafts={drafts} cache_hits={cache}".format(
            world=report["world"]["id"],
            version=report["world"]["version"],
            processed=len(report.get("results", [])),
            accepted=review["accepted"],
            rejected=review["rejected"],
            deferred=review["deferred_for_automatic_reassessment"],
            manual=review["requires_manual_review"],
            drafts=counts["generatedNarrations"],
            cache=counts["cacheHits"],
        )
    )


def cmd_phase3c_pilot(args):
    if not args.run_live:
        return _run_phase3c_pilot(args)
    STATE.mkdir(parents=True, exist_ok=True)
    with (STATE / "phase3c-pilot.lock").open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("Another live pilot is running; wait for it to finish") from None
        try:
            return _run_phase3c_pilot(args)
        except (BudgetError, PermissionError, ValueError, RuntimeError) as error:
            message = str(error)
            key = os.environ.get("GEMINI_API_KEY")
            if key:
                message = message.replace(key, "[redacted]")
            print(f"Pilot stopped: {message}. Completed checkpoints retained; review any billing warning before retrying.", file=sys.stderr)
            return 1


def _run_phase3c_pilot(args):
    config = load_config()
    if getattr(args, "editorial", False):
        config = copy.deepcopy(config)
        config.setdefault("editorial", {})["active"] = True
    use_editorial = editorial.enabled(config)
    corridor_batch = getattr(args, "corridor_batch", None)
    if corridor_batch is not None:
        if not use_editorial or not 1 <= corridor_batch <= 5:
            raise ValueError("Corridor generation requires editorial mode and a 1–5 location batch per mode.")
        config = copy.deepcopy(config)
        # Distinct opt-in corridor scope; legacy 5+5 pilots keep their original caps.
        config.setdefault("phase3c", {}).setdefault("strictPilotLimits", {}).update(
            maxExploreDiscoveries=60, maxImagineDiscoveries=60, maxTotalPaidRequests=1500)
    phase3a_report = json.loads(Path(args.phase3a_report).read_text("utf-8"))
    discovery_report = json.loads(Path(args.discovery_report).read_text("utf-8"))
    results = list(phase3a_report.get("results", []))
    limits = (config.get("phase3c") or {}).get("strictPilotLimits") or {}
    explore_limit = min(int(limits.get("maxExploreDiscoveries", 5)), int(args.max_explore))
    imagine_limit = min(int(limits.get("maxImagineDiscoveries", 5)), int(args.max_imagine))

    explore_rows = [r for r in results if (((r.get("assessment") or {}).get("explore") or {}).get("outcome") == "accepted")][:explore_limit]
    imagine_rows = [r for r in results if (((r.get("assessment") or {}).get("imagine") or {}).get("outcome") == "accepted")][:imagine_limit]
    if corridor_batch is not None:
        if phase3a_report.get("phase") != "4b-candidate-plan":
            raise ValueError("Corridor batches require a fixed Phase 4B candidate plan.")
        def in_order(rows, mode):
            lookup = {r["placeId"]: r for r in rows}
            order = phase3a_report["candidateOrder"][mode]
            return [lookup[pid] for pid in order if pid in lookup]
        explore_rows = in_order(explore_rows, "explore")
        imagine_rows = in_order(imagine_rows, "imagine")
    estimate = _estimate_phase3c_pilot_cost(config,
        explore_count=min(len(explore_rows), corridor_batch) if corridor_batch else len(explore_rows),
        imagine_count=min(len(imagine_rows), corridor_batch) if corridor_batch else len(imagine_rows))
    pilot = {
        "createdAt": phase3a._utc_now(),
        "phase": editorial.VERSION if use_editorial else "3c",
        "mode": "preview" if not args.run_live else "live",
        "provider": args.provider,
        "selectedExplorePlaceIds": [r["placeId"] for r in explore_rows],
        "selectedImaginePlaceIds": [r["placeId"] for r in imagine_rows],
        "costEstimate": estimate,
    }

    if args.run_live:
        _require_live_provider_args(args)
        if args.provider != "gemini":
            raise ValueError("--run-live currently supports --provider gemini only.")
        if not config["safety"]["allowPaidCalls"]:
            raise PermissionError("Paid calls are disabled in engine.config.json")
        # Stable identity excludes transient timestamps and authorization flags.
        identity = {"phase3a": results, "discovery": discovery_report.get("proposedPlaces", []),
                    "explore": pilot["selectedExplorePlaceIds"], "imagine": pilot["selectedImaginePlaceIds"],
                    "world": [args.world_id, args.world_name, args.world_archetype, args.world_version],
                    "mode": args.narrative_mode, "gemini": config["phase3c"]["gemini"], "version": editorial.VERSION if use_editorial else "3c.1"}
        if corridor_batch is not None:
            identity["corridor"] = "4b"
            identity["candidateOrder"] = phase3a_report["candidateOrder"]
        if use_editorial:
            identity["editorial"] = config["editorial"]
            identity["npsResearchEnabled"] = bool(os.environ.get("NPS_API_KEY"))
        digest = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
        checkpoint_path = STATE / "phase3c-pilots" / (digest + ".json")
        checkpoint = (json.loads(checkpoint_path.read_text("utf-8")) if checkpoint_path.exists()
                      else {"explore": [], "imagine": [], "world": None})
        def save_checkpoint():
            publish_module.atomic_write(checkpoint_path, (json.dumps(checkpoint, indent=2) + "\n").encode())
        def progress(message):
            print(message, flush=True)
        progress(f"Pilot checkpoint: {checkpoint_path}")
        lib = legacy.import_legacy(args.root)
        places = {p["id"]: p for p in lib["places"]}
        for place in discovery_report.get("proposedPlaces", []):
            places.setdefault(place["id"], place)
        gemini = _gemini_components(
            config,
            stage_name="phase3c2-pilot" if use_editorial else "phase3c-pilot",
            authorize_paid_generation=args.authorize_paid_generation, request_scope=digest, progress=progress,
        )
        models = gemini["models"]
        narration_provider = GeminiExploreNarrationProvider(
            client=gemini["client"],
            guard=gemini["guard"],
            model=models.get("exploreNarration") or models.get("assessment") or "gemini-2.5-flash",
        )
        assessment_provider = GeminiStoryAssessmentProvider(
            client=gemini["client"],
            guard=gemini["guard"],
            model=models.get("assessment") or "gemini-2.5-flash",
        )
        if use_editorial:
            narration_provider.provider_id += ":3c2"
            assessment_provider.provider_id += ":3c2:" + digest[:16]
        explore_out = checkpoint["explore"]
        completed = {r["placeId"] for r in explore_out}
        research_cache = phase3a.ResearchCache(STATE / "research-cache")
        review_queue = phase3a.ReviewQueue(STATE / "review-queue.json")
        jobs = jobs_module.JobStore(STATE / "jobs.json")
        explore_work = explore_rows
        if corridor_batch is not None:
            explore_work = [r for r in explore_rows if r["placeId"] not in completed][:corridor_batch]
        for row in explore_work:
            pid = row["placeId"]
            place = places.get(pid)
            if not place:
                continue
            progress(f"Explore {len(explore_out)}/{len(explore_rows)} completed; {place.get('name', pid)}" +
                     (" (checkpoint hit)" if pid in completed else ""))
            if pid in completed:
                continue
            result = phase3a.run_phase3a_for_place(
                place,
                config=config,
                cache=research_cache,
                review_queue=review_queue,
                jobs=jobs,
                provider=narration_provider,
                preferred_duration="standard",
                assessment_provider=assessment_provider,
                assessment_cache=phase3a.AssessmentCache(STATE / "assessment-cache"),
                **({"recent_narrations": [n["text"] for prev in explore_out for n in prev.get("narrationRecords", [])]} if use_editorial else {}),
            )
            explore_out.append({
                "placeId": pid,
                "placeName": place.get("name", pid),
                "exploreOutcome": result.qualification["explore"]["outcome"],
                "imagineOutcome": result.qualification["imagine"]["outcome"],
                "narrationDraftIds": [n["id"] for n in result.narrations],
                "reviewReasons": result.review_reasons,
                "narrationRecords": result.narrations,
                **({"editorialResearch": result.editorial_research} if use_editorial else {}),
            })
            save_checkpoint()

        world_store = phase3b.WorldStore(STATE / "worlds")
        world = checkpoint["world"] or world_store.get_or_create(args.world_id, archetype=args.world_archetype, name=args.world_name, version=args.world_version)
        if checkpoint["world"] is None:
            checkpoint["world"] = copy.deepcopy(world)
            save_checkpoint()
        def save_imagine(rows, snapshot):
            checkpoint["imagine"] = copy.deepcopy(rows)
            checkpoint["world"] = copy.deepcopy(snapshot)
            save_checkpoint()
        def imagine_progress(place, done, total, cached):
            progress(f"Imagine {done}/{total} completed; {place.get('name', place['id'])}" +
                     (" (checkpoint hit)" if cached else ""))
        imagine_provider = GeminiImagineProvider(
            client=gemini["client"],
            guard=gemini["guard"],
            world_model=models.get("imagineWorldbuilding") or "gemini-2.5-pro",
            narration_model=models.get("imagineNarration") or models.get("assessment") or "gemini-2.5-flash",
            consistency_model=models.get("worldConsistency") or models.get("assessment") or "gemini-2.5-flash",
        )
        imagine_provider.provider_id += (":3c2" if use_editorial else "") + ":" + digest[:16]
        imagine_work = imagine_rows
        if corridor_batch is not None:
            # Include completed results to preserve recent editorial context and world memory.
            imagine_work = imagine_rows[:len(checkpoint["imagine"]) + corridor_batch]
        subset_report = {"results": imagine_work}
        imagine_result = phase3b.run_phase3b_batch(
            phase3a_report=subset_report,
            world=world,
            base_places=places,
            interpretation_cache=phase3b.FictionInterpretationCache(STATE / "imagine-interp-cache"),
            narration_cache=phase3b.ImagineNarrationCache(STATE / "imagine-narration-cache"),
            provider=imagine_provider,
            config=config,
            jobs=jobs,
            variant="standard",
            perspective="traveler",
            narrative_mode=args.narrative_mode, resume_results=checkpoint["imagine"],
            on_result=save_imagine, on_place=imagine_progress,
        )
        # Keep pilot lore in its own draft checkpoint; do not overwrite shared world canon.
        progress(f"Completed Explore {len(explore_out)}/{len(explore_rows)}, Imagine {len(imagine_result['results'])}/{len(imagine_rows)}")
        pilot["live"] = {
            "explore": explore_out,
            "imagine": imagine_result,
            "operationStats": {"attemptsThisRun": gemini["guard"].request_count,
                               "paidCheckpointHitsThisRun": gemini["guard"].cache_hits,
                               "retriesThisRun": gemini["guard"].retries,
                               "recordedMicroUsdThisRun": gemini["guard"].recorded_micro,
                               "ledgerStatus": gemini["budget"].status()},
        }

    if use_editorial and args.run_live:
        all_drafts = [n for row in pilot["live"]["explore"] for n in row.get("narrationRecords", [])]
        all_drafts += [row["narrationRecord"] for row in pilot["live"]["imagine"]["results"] if row.get("narrationRecord")]
        pilot["editorialSummary"] = {"drafts": len(all_drafts),
            "passed": sum(n["validation"]["status"] == "auto_passed" for n in all_drafts),
            "flagged": sum(n["validation"]["status"] == "flagged" for n in all_drafts),
            "revisions": sum(max(0, len((n.get("editorial") or {}).get("attempts", []))-1) for n in all_drafts),
            "noExploreDraft": sum(not row.get("narrationRecords") for row in pilot["live"]["explore"]),
            "noImagineDraft": sum(not row.get("narrationRecord") for row in pilot["live"]["imagine"]["results"])}
        print("Editorial summary:", json.dumps(pilot["editorialSummary"]), flush=True)
    if corridor_batch is not None:
        pilot["corridorProgress"] = {
            "exploreTotal": len(explore_rows), "imagineTotal": len(imagine_rows),
            "exploreCompleted": len(pilot.get("live", {}).get("explore", [])),
            "imagineCompleted": len(pilot.get("live", {}).get("imagine", {}).get("results", [])),
            "maxNewPerMode": corridor_batch}
        print("Corridor progress:", json.dumps(pilot["corridorProgress"]), flush=True)
    if args.out:
        publish_module.atomic_write(Path(args.out), (json.dumps(pilot, indent=2) + "\n").encode("utf-8"))
        print("report", args.out)

    print(
        "phase3c-pilot mode={mode} provider={provider} explore={explore} imagine={imagine} estimated_usd={usd}".format(
            mode=pilot["mode"],
            provider=pilot["provider"],
            explore=len(pilot["selectedExplorePlaceIds"]),
            imagine=len(pilot["selectedImaginePlaceIds"]),
            usd=pilot["costEstimate"]["estimatedTotalUsd"],
        )
    )


def main(argv=None):
    parser = argparse.ArgumentParser(prog="miles_content")
    parser.add_argument("--root", default=str(REPO), help="Miles repository root")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("validate").set_defaults(run=cmd_validate)
    sub.add_parser("roundtrip").set_defaults(run=cmd_roundtrip)
    sub.add_parser("status").set_defaults(run=cmd_status)
    sub.add_parser("schema").set_defaults(run=cmd_schema)
    sub.add_parser("gemini-auth-check", help="Check Gemini credentials and model metadata without generation.").set_defaults(run=cmd_gemini_auth_check)
    for name, fn in (("export", cmd_export), ("publish", cmd_publish)):
        p = sub.add_parser(name)
        p.add_argument("out")
        p.set_defaults(run=fn)
    p = sub.add_parser("plan-audio")
    p.add_argument("--profile", default="gemini-algieba-v1", choices=("gemini-algieba-v1", "neural2-d-v1"))
    p.set_defaults(run=cmd_plan_audio)
    p = sub.add_parser("discover")
    p.add_argument("--config", required=True, help="Path to discovery pipeline configuration JSON.")
    p.add_argument("--out", help="Where to write a discovery report JSON.")
    p.add_argument("--apply", action="store_true",
                   help="Merge discoveries into a local draft library file (never publishes).")
    p.add_argument("--allow-partial-sources", action="store_true",
                   help="Allow --apply even if one or more sources fail. Default is safe refusal.")
    p.add_argument("--apply-out", help="Output file path for --apply; default content-engine/state/discovery-library.json.")
    p.set_defaults(run=cmd_discover)
    p = sub.add_parser("phase3a")
    p.add_argument("--discovery-config", help="Discovery config path (used when --discovery-report is omitted).")
    p.add_argument("--discovery-report", help="Existing discovery report JSON.")
    p.add_argument("--out", help="Where to write the Phase 3A workflow report.")
    p.add_argument("--apply", action="store_true",
                   help="Merge qualification and narration drafts into a local state file.")
    p.add_argument("--apply-out", help="Output file path for --apply; default content-engine/state/phase3a-library.json.")
    p.add_argument("--max-places", type=int, default=40, help="Maximum proposed places to process.")
    p.add_argument("--preferred-duration", choices=("short", "standard", "extended"))
    p.add_argument("--provider", choices=("mock", "gemini"), default="mock",
                   help="Narration/assessment provider. Default is mock.")
    p.add_argument("--authorize-paid-generation", action="store_true",
                   help="Required for paid live Gemini generation.")
    p.set_defaults(run=cmd_phase3a)
    p = sub.add_parser("phase3b")
    p.add_argument("--phase3a-report", required=True, help="Existing Phase 3A.1 report JSON.")
    p.add_argument("--discovery-report", help="Optional discovery report for place coordinates/details.")
    p.add_argument("--out", help="Where to write the Phase 3B worldbuilding report.")
    p.add_argument("--world-id", default=phase3b.DEFAULT_WORLD_ID)
    p.add_argument("--world-name", help="Optional display name when creating a new world.")
    p.add_argument("--world-version", type=int, default=1)
    p.add_argument("--world-archetype", default="custom",
                   choices=("medieval_kingdoms", "enchanted_realms", "steam_and_sorcery", "ancient_realms", "custom"))
    p.add_argument("--world-config", help="Optional JSON file merged into world config.")
    p.add_argument("--world-bible", help="Optional JSON file merged into world bible.")
    p.add_argument("--variant", default="standard", choices=phase3b.NARRATION_VARIANTS)
    p.add_argument("--perspective", default="traveler", choices=phase3b.PERSPECTIVES)
    p.add_argument("--narrative-mode", default="standalone", choices=("standalone", "curated_tour"))
    p.add_argument("--provider", choices=("mock", "gemini"), default="mock",
                   help="Imagine provider. Default is mock.")
    p.add_argument("--authorize-paid-generation", action="store_true",
                   help="Required for paid live Gemini generation.")
    p.add_argument("--apply", action="store_true",
                   help="Merge Imagine drafts into a local state library file (never publishes).")
    p.add_argument("--apply-out", help="Output file path for --apply; default content-engine/state/phase3b-library.json.")
    p.set_defaults(run=cmd_phase3b)
    p = sub.add_parser("phase3c-pilot")
    p.add_argument("--phase3a-report", required=True, help="Phase 3A.1 report JSON.")
    p.add_argument("--discovery-report", required=True, help="Discovery report JSON with place metadata.")
    p.add_argument("--out", help="Where to write the pilot report JSON.")
    p.add_argument("--provider", choices=("mock", "gemini"), default="mock")
    p.add_argument("--editorial", action="store_true", help="Opt into Phase 3C.2 research and quality gates with a separate draft checkpoint.")
    p.add_argument("--run-live", action="store_true",
                   help="Execute live paid provider calls for selected pilot places.")
    p.add_argument("--authorize-paid-generation", action="store_true",
                   help="Required when running live paid provider calls.")
    p.add_argument("--corridor-batch", type=int, choices=range(1, 6), help="Opt-in resumable corridor batch; requires --editorial.")
    p.add_argument("--max-explore", type=int, default=5)
    p.add_argument("--max-imagine", type=int, default=5)
    p.add_argument("--world-id", default=phase3b.DEFAULT_WORLD_ID)
    p.add_argument("--world-name")
    p.add_argument("--world-version", type=int, default=1)
    p.add_argument("--world-archetype", default="custom",
                   choices=("medieval_kingdoms", "enchanted_realms", "steam_and_sorcery", "ancient_realms", "custom"))
    p.add_argument("--narrative-mode", default="standalone", choices=("standalone", "curated_tour"))
    p.set_defaults(run=cmd_phase3c_pilot)
    args = parser.parse_args(argv)
    return args.run(args) or 0


if __name__ == "__main__":
    sys.exit(main())

