"""Regional library, frozen Explore retry evidence, and offline pilot validation."""
import copy
import hashlib
import json
import os
import re
import uuid

from . import editorial, phase3a, playable_pilot as pilot
from .budget import Budget, MICRO
from .config import load_config
from .phase3c_provider import GeminiExploreNarrationProvider
from .story_research import NPSStorySource, StoryResearchSource


def registry(places):
    """Resolve each geographic ID once without changing its coordinates."""
    result = {}
    for place in places:
        key = place["id"]
        if not pilot.SAFE_ID.fullmatch(key) or key in result:
            raise ValueError("Duplicate or invalid canonical geographic ID: " + key)
        result[key] = place
    return result


def library_rows(source, length):
    match = re.search(r"^const territoryStories=(\[.*?^\]);$", source, re.M | re.S)
    if not match:
        return []
    rows = []
    for record in json.loads(match[1]):
        text = record["text"]
        if editorial.has_imagine_framing(text):
            raise ValueError("Immersion-breaking wording in regional library.")
        first, last = record["window"]
        rows.append({"id": "territory-" + record["id"], "experience": "imagine",
                     "name": record["title"], "title": record["title"], "text": text,
                     "regional": True, "regionalLibrary": True, "categories": [record["category"]],
                     "startMile": length * first, "endMile": length * last, "mile": length * (first + last) / 2})
    return rows


def row_key(row):
    return hashlib.sha256(json.dumps(row, sort_keys=True).encode()).hexdigest()


def approved(draft):
    status = draft.get("validation", {}).get("status")
    return status == "human_approved" or (status == "auto_passed" and draft.get("editorial", {}).get("accepted"))


def eligible(row):
    return (row.get("exploreOutcome") in ("rejected", "needs_review")
            and not any(approved(n) for n in row.get("narrationRecords", [])))


def apply_retries(live, folder):
    for row in live["live"]["explore"]:
        if not eligible(row):
            continue
        path = folder / "explore-retries" / (row_key(row) + ".json")
        if path.exists():
            saved = pilot.read_json(path)
            if saved["placeId"] != row["placeId"] or saved["originalRowSha256"] != row_key(row):
                raise ValueError("Explore retry does not match the original candidate.")
            drafts = saved["narrationRecords"]
            if any(approved(n) for n in drafts):
                row["narrationRecords"] = drafts
                row["exploreOutcome"] = "accepted"
    return live


def explore_retry(folder, *, place_id, research=False, live=False, max_spend_usd=None):
    from . import __main__ as engine, corridor_pilot as corridor
    from .corridor_automation import spending_cap
    from .corridor_editorial import FACTUAL_HOLD

    saved = pilot.read_json(folder / "live.json")
    places = registry(pilot.read_json(folder / "discovery.json")["proposedPlaces"])
    rows = [row for row in saved["live"]["explore"] if eligible(row) and row["placeId"] in places]
    if not place_id:
        if live or research:
            raise ValueError("Select a rejected candidate with --place-id.")
        print(json.dumps([{"placeId": r["placeId"], "placeName": r["placeName"], "outcome": r["exploreOutcome"],
                           "reason": (r.get("editorialResearch") or {}).get("reason")}
                          for r in rows], indent=2))
        return 0
    matches = [row for row in rows if row["placeId"] == place_id]
    if len(matches) != 1:
        raise ValueError("Choose a rejected or withheld Explore location with no approved story.")
    original = matches[0]
    if any(n.get("id") == FACTUAL_HOLD for n in original.get("narrationRecords", [])):
        raise ValueError("This candidate has a factual hold and requires human review.")
    place = places[place_id]
    key = row_key(original)
    directory = folder / "explore-retries"
    packet_path = directory / f"{key}.research.json"
    replacement_path = directory / f"{key}.json"
    cache = phase3a.ResearchCache(engine.STATE / "research-cache")
    packet = copy.deepcopy(original.get("editorialResearch") or {})
    if packet_path.exists():
        packet = pilot.read_json(packet_path)
    else:
        if research or live:
            sources = [StoryResearchSource()]
            if os.environ.get("NPS_API_KEY"):
                sources.append(NPSStorySource(os.environ["NPS_API_KEY"]))
            fresh = phase3a.run_research(place, sources, cache, depth=editorial.VERSION)
            packet = phase3a._merge_research_packets(fresh, packet)
        packet = phase3a.coverage_research(place, packet, cache, deepen=research or live)
        if (research or live) and packet["sufficiencyStatus"] == "ok":
            corridor.dump(packet_path, packet)
    config = load_config()
    config.setdefault("editorial", {})["active"] = True
    estimate = engine._estimate_phase3c_pilot_cost(config, explore_count=1, imagine_count=0)
    print(json.dumps({"placeId": place_id, "storyScope": packet["storyScope"], "status": packet["sufficiencyStatus"],
                      "facts": packet["facts"], "references": packet.get("references", []),
                      "sourceErrors": packet.get("errors", []), "retryRecorded": replacement_path.exists(),
                      "estimatedTextUsd": estimate["estimatedTotalUsd"] if packet["sufficiencyStatus"] == "ok" else 0},
                     indent=2), flush=True)
    if not live or replacement_path.exists():
        return 0
    if packet["sufficiencyStatus"] != "ok":
        raise ValueError("This retry still needs supporting evidence or human review.")
    if not config["safety"]["allowPaidCalls"]:
        raise PermissionError("Paid calls are disabled in engine.config.json.")
    cap = spending_cap(max_spend_usd, config)
    budget = Budget(engine.STATE / "budget.json", config, run_id=uuid.uuid4().hex, run_cap_micro=cap)
    scope = "coverage-retry:" + key
    budget.require_settled((scope,))
    try:
        answer = input(f"Type RETRY to authorize this Explore retry up to ${cap / MICRO:.6f}: ")
    except EOFError:
        answer = ""
    if answer.strip() != "RETRY":
        raise PermissionError("Explore retry cancelled.")
    parts = engine._gemini_components(config, stage_name="coverage-explore-retry", authorize_paid_generation=True,
                                      request_scope=scope, budget=budget)
    provider = GeminiExploreNarrationProvider(client=parts["client"], guard=parts["guard"],
        model=parts["models"].get("exploreNarration") or parts["models"].get("assessment") or "gemini-2.5-flash")
    result = phase3a.run_phase3a_for_place(place, config=config, cache=cache, coverage=True, coverage_packet=packet,
        review_queue=phase3a.ReviewQueue(engine.STATE / "review-queue.json"), provider=provider)
    corridor.dump(replacement_path, {"placeId": place_id, "originalRowSha256": key,
                                   "narrationRecords": result.narrations,
                                   "recordedMicroUsd": budget.run_totals()[0]})
    print("Explore retry saved:", replacement_path, "approved:", any(approved(n) for n in result.narrations))
    return 0


def existing_regions(source, route):
    """Map existing reviewed Explore listening circles to contiguous route windows."""
    from . import corridor_pilot as corridor
    from .discovery import _haversine_miles
    points = route["points"]
    distances = corridor.mileage(points)
    rows = []
    for match in re.finditer(r"^const geographic(?:Pilot|C3|C4)=(\[.*\]);$", source, re.M):
        for record in json.loads(match[1]):
            geometry = record["geometry"]
            if "center" not in geometry or not record.get("line") or not record.get("source", {}).get("url"):
                continue
            inside = [_haversine_miles(point, geometry["center"]) * 1609.344 <= geometry["radius"]
                      for point in points]
            start = None
            for i, matches in enumerate([*inside, False]):
                if matches and start is None:
                    start = i
                if not matches and start is not None:
                    if i - start > 1:
                        lo, hi = distances[start], distances[i - 1]
                        rows.append({"id": record["id"], "experience": "explore", "regional": True,
                                     "startMile": lo, "endMile": hi, "mile": (lo + hi) / 2,
                                     "text": record["line"], "existingRegionalCatalog": True})
                    start = None
    return rows


def estimated_quiet(rows, length, route_mph=65, target_seconds=300):
    """Model a 65-mph forward drive with midpoint Balanced lulls and no replays."""
    rate = route_mph / 3600
    duration = length / rate
    unheard = {r["id"] for r in rows}
    markers = sorted((r for r in rows if not r["regional"]), key=lambda r: r["mile"])
    regional = [r for r in rows if r["regional"]]
    now = last_end = 0
    gaps = []

    def seconds(row):
        return len(row["text"].split()) / 2.45

    while now < duration:
        at = now * rate
        marker = next((r for r in markers if r["id"] in unheard), None)
        story = marker if marker and marker["mile"] <= at else None
        if story is None and now - last_end >= target_seconds:
            available = sorted(
                (r for r in regional if r["id"] in unheard and r.get("startMile", r["mile"] - 18)
                 <= at <= r.get("endMile", r["mile"] + 18)),
                key=lambda r: (bool(r.get("regionalLibrary")), abs(r["mile"] - at)),
            )
            story = next((r for r in available if not marker or
                          marker["mile"] / rate > now + seconds(r) + 15), None)
        if story is None:
            now = min(duration, now + 5)
        else:
            unheard.remove(story["id"])
            gaps.append(now - last_end)
            now += seconds(story)
            last_end = now
    gaps.append(max(0, duration - last_end))
    return {"speedMph": route_mph, "storiesPlayed": len(gaps) - 1,
            "meanQuietMinutes": round(sum(gaps) / len(gaps) / 60, 1),
            "longestQuietMinutes": round(max(gaps) / 60, 1)}


def preview_published(source, route, root, *, build=False):
    from . import corridor_pilot as corridor
    import base64
    path = root / "miles-i75-pilot.html"
    match = re.search(r"^const pilotRows=(.*);$", path.read_text("utf-8"), re.M)
    if not match:
        raise ValueError("Cannot find the bundled I-75 narration rows.")
    saved_rows = json.loads(match[1])
    published = [r for r in saved_rows if not r.get("regionalLibrary")]
    cached_library_audio = {}
    for row in saved_rows:
        audio = row.get("audio", "")
        if row.get("regionalLibrary") and not audio:
            continue
        if audio.startswith("data:audio/mpeg;base64,"):
            data = base64.b64decode(audio.partition(",")[2], validate=True)
        elif re.fullmatch(r"miles-i75-audio/[a-f0-9]{64}\.mp3", audio):
            data = (root / audio).read_bytes()
            if pilot.sha(data) != audio.rsplit("/", 1)[1][:-4]:
                raise ValueError("Bundled audio digest mismatch.")
        else:
            raise ValueError("Unknown bundled audio reference for " + row["id"])
        if not pilot.valid_mp3(data):
            raise ValueError("Invalid bundled audio for " + row["id"])
        if row.get("regionalLibrary"):
            cached_library_audio[(row["id"], row["text"])] = audio
    length = corridor.mileage(route["points"])[-1]
    imagine_library = library_rows(source, length)
    for row in imagine_library:
        audio = cached_library_audio.get((row["id"], row["text"]))
        if audio:
            row["audio"] = audio
    existing = existing_regions(source, route)
    metric_rows = published + imagine_library + existing
    coverage = corridor.coverage(route, metric_rows)
    for mode in ("explore", "imagine"):
        old = [r for r in published if r["experience"] == mode]
        new = [r for r in metric_rows if r["experience"] == mode]
        coverage[mode].update(bundledPremiumStories=len(old),
                              originalEstimatedQuiet=estimated_quiet(
                                  [{**r, "startMile": max(0, r["mile"] - .15), "endMile": r["mile"] + .15}
                                   for r in old], length, target_seconds=0),
                              balancedEstimatedQuiet=estimated_quiet(new, length))
    print(json.dumps(coverage, indent=2))
    if build:
        from .publish import atomic_write
        output = root / "miles-i75-coverage-preview.html"
        # Keep preview progress isolated from the currently released simulator.
        html = corridor.render_corridor(source, published + imagine_library, route)
        html = pilot.replace_once(html, "const key='miles.pilot.4b';", "const key='miles.pilot.4b.coverage-preview';")
        atomic_write(output, html.encode())
        print("Built local coverage preview:", output)
    return 0
