"""Run the existing I-75 text and audio stages under one authorization."""
import copy
import json
import os
import uuid
from decimal import Decimal, InvalidOperation
from subprocess import SubprocessError

from . import __main__ as engine
from . import corridor_pilot as corridor
from . import playable_pilot as pilot
from .audio_keys import GEMINI_PROFILE
from .budget import Budget, BudgetError, MICRO, estimate_micro_usd, usd_to_micro
from .config import load_config
from .publish import atomic_write


MODES = ("explore", "imagine")


def spending_cap(value, config):
    amount = value if value is not None else config.get("corridorAutomation", {}).get("maxSpendUsd", 2)
    try:
        usd = Decimal(str(amount))
        if not usd.is_finite() or not 0 < usd <= Decimal(str(config["budget"]["monthlyCapUsd"])):
            raise ValueError
        micros = usd * MICRO
        if micros < 1 or micros != micros.to_integral_value():
            raise ValueError
    except (InvalidOperation, ValueError):
        raise ValueError("Use a positive USD cap with up to six decimals, within the monthly limit.") from None
    return int(micros)


def report_records(report):
    live = report["live"]
    return {"explore": live["explore"], "imagine": live["imagine"]["results"]}


def checkpoint_report(checkpoint):
    return {"phase": "3c.2", "mode": "live", "provider": "gemini",
            "live": {"explore": copy.deepcopy(checkpoint["explore"]),
                     "imagine": {"results": copy.deepcopy(checkpoint["imagine"])}}}


def completed_counts(folder, checkpoint, plans):
    counts = {}
    for mode in MODES:
        actual = [r["placeId"] for r in checkpoint[mode]]
        expected = [r["placeId"] for r in plans[mode]]
        if actual != expected[:len(actual)]:
            raise ValueError(f"Saved {mode} checkpoint does not match the frozen candidate order.")
        counts[mode] = len(actual)
    path = folder / "live.json"
    if path.exists():
        published = report_records(pilot.read_json(path))
        if any(published[m] != checkpoint[m][:len(published[m])] for m in MODES):
            raise ValueError("The live report does not match the checkpoint. Restore the original plan, provider "
                             "settings and checkpoint before continuing.")
    if counts["imagine"] and not checkpoint["world"]:
        raise ValueError("The saved Imagine world checkpoint is missing.")
    return counts


def audio_inventory(rows, budget, state, *, strict=True):
    ready, pending, errors = [], {}, []
    for row in rows:
        try:
            recording = pilot.checked_audio(row, budget, state)
        except ValueError as exc:
            if strict:
                raise
            errors.append({"placeId": row["id"], "experience": row["experience"], "error": str(exc)})
        else:
            if recording is None:
                pending[pilot.logical_id(row)] = row
            else:
                ready.append(row)
    return ready, list(pending.values()), errors


def summarize(folder, route, checkpoint, plans, budget, *, strict_audio):
    rows = corridor.playable_rows(folder, route, live=checkpoint_report(checkpoint), allow_empty=True)
    ready, pending, errors = audio_inventory(rows, budget, engine.STATE, strict=strict_audio)
    counts = {}
    for mode in MODES:
        approved_ids = {r["id"] for r in rows if r["experience"] == mode and not r.get("regionalLibrary")}
        outcome_key = "exploreOutcome" if mode == "explore" else "resolution"
        reviewed = checkpoint[mode]
        counts[mode] = {
            "planned": len(plans[mode]), "processed": len(reviewed), "remaining": len(plans[mode]) - len(reviewed),
            "approved": len(approved_ids),
            "rejected": sum(r["placeId"] not in approved_ids and r.get(outcome_key) == "rejected" for r in reviewed),
            "withheld": sum(r["placeId"] not in approved_ids and r.get(outcome_key) != "rejected" for r in reviewed),
        }
    return rows, pending, {"candidates": counts, "verifiedRecordings": len(ready),
                           "pendingRecordings": len(pending), "audioErrors": errors,
                           "coverage": corridor.coverage(route, ready + corridor.corridor_coverage.existing_regions(
                               (corridor.ROOT / "index.html").read_text("utf-8"), route))}


def preview(folder, route, checkpoint, plans, targets, completed, budget, config, cap):
    rows, pending, summary = summarize(folder, route, checkpoint, plans, budget, strict_audio=True)
    selected = {m: targets[m] - completed[m] for m in MODES}
    text_estimate = engine._estimate_phase3c_pilot_cost(
        config, explore_count=selected["explore"], imagine_count=selected["imagine"])["estimatedTotalUsd"]
    known_audio = sum(estimate_micro_usd(config["pricing"], GEMINI_PROFILE, r["text"]) for r in pending)
    # Use the existing style's maximum editorial word counts as the planning case.
    future_audio = sum(selected[m] * estimate_micro_usd(config["pricing"], GEMINI_PROFILE, "sample " * words)
                       for m, words in (("explore", 235), ("imagine", 135)))
    ledger = budget.status()
    remaining_today = max(0, usd_to_micro(config["budget"]["dailyCapUsd"]) - ledger["daySpentMicroUsd"])
    print("Free preview:", json.dumps({
        **summary, "newCandidatesSelected": selected, "estimatedTextUsd": text_estimate,
        "estimatedExistingMissingAudioUsd": known_audio / MICRO,
        "estimatedNewAudioIfAllApprovedUsd": future_audio / MICRO,
        "estimatedTotalUsd": round(text_estimate + (known_audio + future_audio) / MICRO, 6),
        "runCapUsd": cap / MICRO, "monthlyRemainingUsd": ledger["remainingMicroUsd"] / MICRO,
        "dailyRemainingUsd": remaining_today / MICRO, "ledgerPause": ledger["paused"],
        "notes": "Text estimate uses initial output ceilings. Retries and actual prompt lengths affect spending.",
    }, indent=2), flush=True)
    return rows, pending


def archive_live_report(folder):
    path = folder / "live.json"
    if path.exists():
        previous = path.read_bytes()
        archive = folder / "reports" / (pilot.sha(previous) + ".json")
        if not archive.exists():
            atomic_write(archive, previous)


def automate(folder, route, *, live, batch, limit_per_mode, max_spend_usd):
    config = load_config()
    cap = spending_cap(max_spend_usd, config)
    if live:
        with engine.phase3c_pilot_lock():
            return run(folder, route, config, cap, live, batch, limit_per_mode)
    return run(folder, route, config, cap, live, batch, limit_per_mode)


def run(folder, route, config, cap, live, batch, limit_per_mode):
    args = corridor.corridor_args(folder, route, live, batch, out=folder / "live.json")
    setup = engine._phase3c_pilot_setup(args, config)
    config, _, explore, imagine, digest = setup
    plans = dict(zip(MODES, (explore, imagine)))
    checkpoint = engine._read_phase3c_checkpoint(digest)
    initial = completed_counts(folder, checkpoint, plans)
    targets = {m: len(plans[m]) if limit_per_mode is None else min(len(plans[m]), initial[m] + limit_per_mode)
               for m in MODES}
    run_id = uuid.uuid4().hex
    budget = Budget(engine.STATE / "budget.json", config, run_id=run_id, run_cap_micro=cap)
    rows, pending = preview(folder, route, checkpoint, plans, targets, initial, budget, config, cap)
    if not live:
        return 0
    new_text = initial != targets
    saved_path = folder / "live.json"
    refresh_report = any(initial.values()) and (
        not saved_path.exists() or any(len(rows) != initial[m] for m, rows in
                                       report_records(pilot.read_json(saved_path)).items()))
    if new_text or pending:
        if not config["safety"]["allowPaidCalls"]:
            raise PermissionError("Paid calls are disabled in engine.config.json")
        if budget.status()["level"] == "paused":
            raise BudgetError("spending is paused")
        budget.require_settled((digest, corridor.AUDIO_SCOPE, corridor.REGIONAL_AUDIO_SCOPE))
    if new_text or refresh_report:
        engine._require_live_provider_args(args)

    source = (corridor.ROOT / "index.html").read_text("utf-8")
    corridor.render_corridor(source, rows, route)  # Validate the builder before spending.
    if new_text or pending:
        try:
            prompt = input(f"Type RUN to authorize this corridor run up to ${cap / MICRO:.6f}: ")
        except EOFError:
            prompt = ""
        if prompt.strip() != "RUN":
            raise PermissionError("Cancelled before paid generation.")

    result, problem = "completed", None
    try:
        provider = None
        if new_text or pending:
            provider = pilot.load_synthesizer()
            pilot.audio_credentials(provider)  # Check authentication before any billed text request.
        current = initial
        while current != targets or refresh_report:
            explore_limit = min(batch, targets["explore"] - current["explore"])
            imagine_limit = min(batch, targets["imagine"] - current["imagine"])
            context_end = checkpoint.get("imagineBatchEnd", 0)
            if context_end > current["imagine"]:
                imagine_limit = min(imagine_limit, context_end - current["imagine"])
            limits = (explore_limit, imagine_limit)
            archive_live_report(folder)
            engine._run_phase3c_pilot(args, setup=setup, budget=budget, corridor_limits=limits)
            checkpoint = engine._read_phase3c_checkpoint(digest)
            completed = completed_counts(folder, checkpoint, plans)
            if any(completed[m] - current[m] != n for m, n in zip(MODES, limits)):
                raise RuntimeError("Corridor batch did not complete its planned candidates.")
            current, refresh_report = completed, False
            spent, _ = budget.run_totals()
            print(f"Automated text progress {current} of {targets}. Recorded ${spent / MICRO:.6f}.", flush=True)
        rows, pending, _ = summarize(folder, route, checkpoint, plans, budget, strict_audio=True)
        for library, scope in ((False, corridor.AUDIO_SCOPE), (True, corridor.REGIONAL_AUDIO_SCOPE)):
            group = [r for r in pending if bool(r.get("regionalLibrary")) == library]
            for start in range(0, len(group), corridor.AUDIO_BATCH):
                pilot.generate_audio(group[start:start + corridor.AUDIO_BATCH], config, budget, engine.STATE, provider,
                                     scope=scope, max_requests=corridor.MAX_PER_MODE * 2, authorized_run=True)
        if budget.status()["paused"] == "request exceeded reserved estimate":
            raise BudgetError("A provider exceeded the reservation. Review billing before continuing.")
        if rows:
            corridor.write_playable(source, rows, route, budget, corridor.ROOT / "miles-i75-pilot.html",
                                     state=engine.STATE, require_complete=True)
        else:
            print("No approved stories are available for the playable HTML.", flush=True)
    except (BudgetError, OSError, ValueError, RuntimeError, SubprocessError, KeyboardInterrupt) as exc:
        key = os.environ.get("GEMINI_API_KEY")
        problem = str(exc) or "Interrupted. Checkpoints and open reservations were retained."
        if key:
            problem = problem.replace(key, "[redacted]")
        result = "paused"
    checkpoint = engine._read_phase3c_checkpoint(digest)
    _, _, summary = summarize(folder, route, checkpoint, plans, budget, strict_audio=False)
    spent, reserved = budget.run_totals()
    report = {**summary, "status": result, "runId": run_id, "stopReason": problem,
              "runCapMicroUsd": cap, "recordedMicroUsd": spent, "reservedMicroUsd": reserved,
              "ledger": budget.status(), "selectedThrough": targets,
              "completedThisRun": {m: len(checkpoint[m]) - initial[m] for m in MODES}}
    path = folder / "automation-runs" / (run_id + ".json")
    corridor.dump(path, report)
    print(f"Corridor run {result}. Recorded ${spent / MICRO:.6f}, reserved ${reserved / MICRO:.6f}.", flush=True)
    if problem:
        print(problem, flush=True)
    print("Run report:", path, json.dumps(summary), flush=True)
    return int(result == "paused")
