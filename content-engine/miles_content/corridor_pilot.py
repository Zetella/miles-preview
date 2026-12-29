"""Progressive, playable highway corridor expansion. Preparation is unpaid.
All generated content remains in an isolated preview until its owner publishes it.
"""
import argparse
import base64
import copy
import hashlib
import json
import math
import sys
from pathlib import Path

from . import corridor_editorial, discovery, legacy, playable_pilot as pilot
from .budget import Budget, BudgetError, estimate_micro_usd
from .audio_keys import GEMINI_PROFILE
from .config import load_config
from .publish import atomic_write

ROOT, STATE = pilot.ROOT, pilot.STATE
FOLDER = STATE / "corridor-i75"
NAME = "To Orlando · I-75"
CITY = "Thomaston"
MAX_PER_MODE = 60
BUFFER_MILES = 5.0
SEGMENT_MILES = 25.0
LOW_VALUE = {"ordinary_school", "administrative_organization", "radio_station", "utility_structure", "cemetery", "roadside_stop"}


def dump(path, data):
    atomic_write(path, (json.dumps(data, ensure_ascii=True, indent=1) + "\n").encode())


def extract_route(html, city=CITY, name=NAME):
    """Read the exact source route, not a straight-line approximation."""
    routes = []
    for line in html.splitlines():
        if line.startswith("const D="):
            routes.extend(json.loads(line[len("const D="):].rstrip(";"))["routes"])
        elif line.startswith("D.routes.push(...["):
            value, _ = json.JSONDecoder().raw_decode(line[len("D.routes.push(..."):])
            routes.extend(value)
    matches = [r for r in routes if r["city"] == city and r["name"] == name]
    if len(matches) != 1 or len(matches[0]["points"]) < 2:
        raise ValueError("Expected one existing Miles route: " + city + " / " + name)
    return matches[0]


def mileage(points):
    cumulative = [0.0]
    for a, b in zip(points, points[1:]):
        cumulative.append(cumulative[-1] + discovery._haversine_miles(a, b))
    return cumulative


def route_segments(points, target_miles=SEGMENT_MILES):
    """Use contiguous geometry chunks, retaining shared endpoints."""
    cum = mileage(points)
    start = 0
    segments = []
    for i in range(1, len(points)):
        if cum[i] - cum[start] >= target_miles:
            segments.append(points[start:i+1])
            start = i
    if start < len(points) - 1:
        # Avoid a separate tiny final query.
        tail = points[start:]
        if segments and cum[-1] - cum[start] < target_miles * .25:
            segments[-1].extend(tail[1:])
        else:
            segments.append(tail)
    return segments


def locate(point, points, cum=None):
    """Project onto the existing route; original location remains immutable."""
    cum = cum or mileage(points)
    best = None
    for i, (a, b) in enumerate(zip(points, points[1:])):
        scale = math.cos(math.radians((a[1]+b[1]+point[1])/3))
        dx, dy = (b[0]-a[0])*scale, b[1]-a[1]
        qx, qy = (point[0]-a[0])*scale, point[1]-a[1]
        t = min(1, max(0, (qx*dx+qy*dy)/(dx*dx+dy*dy))) if dx or dy else 0
        anchor = [a[0]+(b[0]-a[0])*t, a[1]+(b[1]-a[1])*t]
        gap = discovery._haversine_miles(point, anchor)
        along = cum[i]+t*(cum[i+1]-cum[i])
        if best is None or gap < best[0]:
            best = (gap, along, anchor)
    return {"gapMiles": round(best[0], 4), "mile": round(best[1], 3),
            "listenPoint": [round(v, 7) for v in best[2]]}


def discovery_config(route):
    config = discovery.load_discovery_config(str(ROOT / "content-engine" / "discovery-pilots" / "thomaston-ga.json"))
    config.update(name="i75-corridor-4b", includeHighwayDestinations=True)
    config["apiPolicy"]["cache"].update(directory=str(STATE / "discovery-cache"), ttlSeconds=86400)
    config["limits"].update(perSource=220, maxDiscoveriesPerTarget=15)
    config["densityProfiles"]["highway"].update(maxCount=15, minSpacingMiles=1.5, perSqMile=.25)
    config["targets"] = [{"id": f"i75-section-{i+1:02}", "mode": "highway_corridor",
        "journeyKind": "highway", "bufferMiles": BUFFER_MILES, "polyline": section}
        for i, section in enumerate(route_segments(route["points"]))]
    return config


def enrich_report(report, route, *, allow_partial=False):
    """Never convert partial source health into full coverage."""
    good = {r["targetId"] for r in report["results"]
            if r["coverage"]["status"] == "complete" or
            (allow_partial and r["coverage"].get("successfulSources", 0) > 0)}
    result = copy.deepcopy(report)
    result["proposedPlaces"] = []
    cum = mileage(route["points"])
    for place in report["proposedPlaces"]:
        meta = place["attributes"]["discovery"]
        if meta["targetId"] not in good or meta["category"] in LOW_VALUE:
            continue
        projection = locate(place["location"], route["points"], cum)
        if projection["gapMiles"] > BUFFER_MILES:
            continue
        p = copy.deepcopy(place)
        # Off-route points are listening contexts, not assertions about signs,
        # road access, or physical visits.
        projection["regional"] = projection["gapMiles"] > .12 or meta["candidateKind"] == "regional_narration"
        p["attributes"]["corridor"] = projection
        result["proposedPlaces"].append(p)
    result["corridor"] = {"city": route["city"], "name": route["name"], "distanceMiles": round(cum[-1], 2),
        "routeSha256": route_digest(route), "bufferMiles": BUFFER_MILES, "partialAllowed": allow_partial,
        "eligibleTargets": len(good), "totalTargets": len(report["results"])}
    return result


def route_digest(route):
    return hashlib.sha256(json.dumps(route["points"], separators=(",", ":")).encode()).hexdigest()


def select_candidates(places, length, experience, cap=MAX_PER_MODE):
    """Five geographic zones, then fill gaps in successive five-place rounds."""
    pools = [[] for _ in range(5)]
    for p in places:
        meta = p["attributes"]["discovery"]
        if meta["category"] in LOW_VALUE:
            continue
        local = p["attributes"]["corridor"]
        score = float(meta["rankScore"])
        tags = meta.get("tags") or {}
        article = bool(tags.get("wikipedia") or tags.get("wikidataQid") or tags.get("wikidata") or
            any(s.get("type") == "wikipedia" or "wikipedia.org" in (s.get("url") or "") for s in p.get("sources", [])))
        if experience == "explore":
            score += .12*article + (.12 if meta["category"] in {"historic_site", "cultural_attraction", "distinctive_architecture", "civic_landmark"} else 0)
        else:
            score += .1 if meta["category"] in {"natural_attraction","geographic_feature","historic_site"} else 0
        if tags.get("place") in {"city","town","village"}:
            score += .09
        if " dam" in p["name"].lower() and not article:
            score -= .12
        zone = min(4, int(local["mile"]/max(1, length)*5))
        pools[zone].append((score, p))
    chosen = []
    categories = {}
    while len(chosen) < cap and any(pools):
        for pool in pools:
            if not pool or len(chosen) >= cap:
                continue
            def value(item):
                score,p = item
                mile = p["attributes"]["corridor"]["mile"]
                spacing = min((abs(mile-q["attributes"]["corridor"]["mile"]) for q in chosen), default=20)
                category = p["attributes"]["discovery"]["category"]
                return score + .012*min(20,spacing) - .025*min(6,categories.get(category,0))
            best = max(pool,key=lambda x:(value(x),x[1]["id"]))
            pool.remove(best)
            p = best[1]
            if any(abs(p["attributes"]["corridor"]["mile"]-q["attributes"]["corridor"]["mile"]) < 1.5 for q in chosen):
                continue
            chosen.append(p)
            category = p["attributes"]["discovery"]["category"]
            categories[category] = categories.get(category,0)+1
    return chosen


def make_plan(report):
    length = report["corridor"]["distanceMiles"]
    modes = {m: select_candidates(report["proposedPlaces"], length, m) for m in ("explore","imagine")}
    rows = {}
    for mode, selected in modes.items():
        for p in selected:
            row = rows.setdefault(p["id"], {"placeId": p["id"], "assessment": {
                "explore": {"outcome":"rejected"}, "imagine":{"outcome":"rejected"}}})
            # This is only permission to attempt live qualification/generation,
            # not a factual assessment or publication approval.
            row["assessment"][mode] = {"outcome":"accepted","method":"corridor_candidate_selection",
                "reason":"Selected for live gated processing; not editorial approval."}
    # The orchestration uses one list for both modes. Separate explicit orders
    # let it retain fair per-mode route coverage.
    return {"phase":"4b-candidate-plan","corridor":report["corridor"],"results":list(rows.values()),
            "candidateOrder":{m:[p["id"] for p in v] for m,v in modes.items()}}


def prepare(folder, route, allow_partial=False):
    folder.mkdir(parents=True, exist_ok=True)
    if (folder/"plan.json").exists():
        raise ValueError("Existing fixed corridor plan preserved. Use generate/build to continue it.")
    config = discovery_config(route)
    dump(folder/"discovery-config.json", config)
    print(f"Discovering {len(config['targets'])} sections on {mileage(route['points'])[-1]:.1f} miles. Public sources only; no paid generation.",flush=True)
    report = discovery.discover_candidates(legacy.import_legacy(ROOT), config, dry_run=True, progress=lambda message: print(message, flush=True))
    dump(folder/"discovery-raw.json", report)
    enriched = enrich_report(report, route, allow_partial=allow_partial)
    dump(folder/"discovery.json", enriched)
    plan = make_plan(enriched)
    if not any(plan["candidateOrder"].values()):
        raise ValueError("No eligible candidates; inspect discovery-raw.json and retry preparation.")
    dump(folder/"plan.json", plan)
    print("Source coverage:",report["coverage"],"eligible sections:",enriched["corridor"]["eligibleTargets"])
    print("Candidate plan:",{m:len(v) for m,v in plan["candidateOrder"].items()})
    print("Plan frozen; approved narratives not yet generated.")


def generate(folder, route, live=False, batch=5):
    from .__main__ import main as engine_main
    report = pilot.read_json(folder/"discovery.json")
    plan = pilot.read_json(folder/"plan.json")
    if report["corridor"]["routeSha256"] != route_digest(route) or plan["corridor"] != report["corridor"]:
        raise ValueError("Existing route/plan changed. Preserve the previous checkpoint.")
    args = ["phase3c-pilot","--editorial","--provider","gemini","--corridor-batch",str(batch),
        "--max-explore",str(MAX_PER_MODE),"--max-imagine",str(MAX_PER_MODE),
        "--phase3a-report",str(folder/"plan.json"),"--discovery-report",str(folder/"discovery.json"),
        "--out",str(folder/("live.json" if live else "preview.json"))]
    if live:
        args += ["--run-live","--authorize-paid-generation"]
    return engine_main(args)


def render_corridor(source, rows, route):
    html = pilot.render(source, rows)
    changes = [
        ("const key='miles.pilot.4a';","const key='miles.pilot.4b';"),
        ("const webCache='miles.pilot.wiki.1';","const webCache='miles.corridor.wiki.1';"),
        ("const devKey='miles.pilot.dev.1',","const devKey='miles.corridor.dev.1',"),
        ("&&(liveJourney||route?.contentPilot);","&&!liveJourney&&!!route?.contentPilot;"),
        ("url:'',pilotStories:{}","url:r.url||'',pilotListen:r.listenPoint,regionalPilot:r.regional,pilotCategories:r.categories,pilotStories:{}"),
        ("const points=sites.map(r=>r.location.slice()),a=points[0],b=points.at(-1);\n points.unshift([a[0]-.004,a[1]]);points.push([b[0]+.004,b[1]]);",
         "const points="+json.dumps(route["points"],separators=(",",":"))+";"),
        ("city:'Thomaston area',name:'Engine pilot · '+(mode?'Imagine':'Explore')","city:'Thomaston',name:'I-75 to Orlando · Engine '+(mode?'Imagine':'Explore')"),
        ("title:pilot.title,line:pilot.text,marker:true,grade:2,contentPilot:true","title:(pilot.regional?'Nearby · ':'')+pilot.title,line:pilot.text,url:pilot.url,marker:!pilot.regional,premiumMarker:true,grade:2,contentPilot:true"),
        ("function projectRoute(s,path=pts,distances=cum){","function projectRoute(s,path=pts,distances=cum){\n if(route?.contentPilot&&s.pilotListen&&path===pts){const q=projectRoute({p:s.pilotListen},path,distances);return {...q,anchor:s.pilotListen}}"),
        ("contentPilot?35:","contentPilot?65:"),
        ("Content Engine preview · simulated straight-line route, not driving directions. Separate test progress.","I-75 Content Engine preview · existing simulated route. Nearby stories are not physical visits. Separate test progress."),
        ("'Test new '+label+' stories ('","'Test I-75 '+label+' ('"),
        ("const direct=p.geoRecord?.categories||p.categories||exploreTagTable[id];","const direct=p.geoRecord?.categories||p.categories||D.sites[p.i]?.pilotCategories||exploreTagTable[id];"),
    ]
    for old,new in changes:
        html = pilot.replace_once(html,old,new)
    return html


def playable_rows(folder, route):
    report = pilot.read_json(folder/"discovery.json")
    if report["corridor"]["routeSha256"] != route_digest(route):
        raise ValueError("Route geometry changed after discovery.")
    live = corridor_editorial.apply_recovery(pilot.read_json(folder/"live.json"), folder)
    corridor_editorial.apply_immersion(live, folder / "live.json")
    rows = pilot.approved_stories(live, report, cap=MAX_PER_MODE*2)
    by_id = {p["id"]:p for p in report["proposedPlaces"]}
    for r in rows:
        p = by_id[r["id"]]
        # Recompute from immutable real coordinates, never trust projected points supplied by a model.
        projection = locate(r["location"],route["points"])
        if projection["gapMiles"] > BUFFER_MILES:
            raise ValueError("Approved location no longer within corridor")
        r.update(projection, regional=projection["gapMiles"] > .12 or p["attributes"]["discovery"]["candidateKind"]=="regional_narration")
        category = p["attributes"]["discovery"]["category"]
        r["categories"] = {
            "natural_attraction": ["nature", "geography"], "nature_area": ["nature", "geography"],
            "geographic_feature": ["geography", "science"], "engineering_achievement": ["industry", "science"],
            "historic_site": ["history", "landmarks"], "civic_landmark": ["history", "culture"],
            "cultural_attraction": ["culture", "history"], "distinctive_architecture": ["landmarks", "history"],
        }.get(category, ["landmarks", "unusual"])
        r["url"] = next((s["url"] for s in p["sources"] if (s.get("url") or "").startswith("https://")), "")
    return rows


def build(folder, route, *, audio=False):
    rows = playable_rows(folder,route)
    config = load_config()
    budget = Budget(STATE/"budget.json",config)
    pending = list({pilot.logical_id(r): r for r in rows if pilot.checked_audio(r,budget) is None}.values())[:10]
    estimate = sum(estimate_micro_usd(config["pricing"],GEMINI_PROFILE,r["text"]) for r in pending)/1e6
    print("Approved:",len(rows),"next audio batch:",len(pending),"estimated USD:",estimate)
    # Verify patch anchors before possible generation.
    source = (ROOT/"index.html").read_text("utf-8")
    render_corridor(source,rows,route)
    if audio and pending:
        pilot.generate_audio(pending,config,budget,scope="4b-i75-audio",max_requests=120)
    ready = []
    for r in rows:
        data=pilot.checked_audio(r,budget)
        if data:
            r["audio"]="data:audio/mpeg;base64,"+base64.b64encode(data).decode("ascii")
            ready.append(r)
    if not ready:
        raise ValueError("No verified premium recordings ready to build.")
    output=ROOT/"miles-i75-pilot.html"
    rendered=render_corridor(source,ready,route).encode()
    if len(rendered)>85_000_000:
        raise ValueError("Preview too large for safe single-file publishing; split assets in a later release.")
    atomic_write(output,rendered)
    print("Built:",output,"ready",len(ready),"of",len(rows),"approved; no upload.")
    for mode in ("explore","imagine"):
        miles=sorted(r["mile"] for r in ready if r["experience"]==mode)
        markers=sum(r["experience"]==mode and not r["regional"] for r in ready)
        ends=[0]+miles+[mileage(route["points"])[-1]]
        print(mode,"stories",len(miles),"physical",markers,"largest empty stretch miles",round(max(b-a for a,b in zip(ends,ends[1:])),1))


def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__)
    immersion_commands = ("immersion-preview", "immersion-approve")
    review_commands = ("reassess", "regenerate", "recovery-preview", "recovery-approve", *immersion_commands)
    p.add_argument("command", choices=("prepare", "generate", "build", *review_commands))
    p.add_argument("--allow-partial",action="store_true",help="Plan from successful sources even in partially covered sections (preview only).")
    p.add_argument("--live",action="store_true",help="Explicitly authorize paid Gemini text generation; config gate also required.")
    p.add_argument("--batch",type=int,choices=range(1,6),default=5)
    p.add_argument("--audio",action="store_true",help="Request up to ten missing premium recordings; config and interactive authorization required.")
    p.add_argument("--narration-id", help="Exact narration ID for targeted review or regeneration.")
    p.add_argument("--authorize-paid-generation", action="store_true",
                   help="Explicitly authorize paid targeted regeneration.")
    p.add_argument("--opening", help="Replacement first sentence for a specific Imagine draft.")
    p.add_argument("--report", type=Path, help="Alternate live report for the immersion commands.")
    p.add_argument("--expect-text-sha256", help="Proposed narration checksum from immersion-preview.")
    args = p.parse_args(argv)
    if args.opening is not None and (args.command not in ("recovery-preview", "recovery-approve", *immersion_commands)
                                     or not args.narration_id):
        p.error("--opening requires a preview or approval command with --narration-id")
    if args.report is not None and args.command not in immersion_commands:
        p.error("--report requires an immersion command")
    if args.expect_text_sha256 is not None and args.command != "immersion-approve":
        p.error("--expect-text-sha256 requires immersion-approve")
    if args.command in review_commands:
        if args.command in ("regenerate", "recovery-approve", "immersion-approve") and not args.narration_id:
            p.error(f"{args.command} requires --narration-id")
        if args.command == "immersion-approve" and not args.expect_text_sha256:
            p.error("immersion-approve requires --expect-text-sha256 from the preview")
        return corridor_editorial.main(args, args.report or FOLDER / "live.json")
    route=extract_route((ROOT/"index.html").read_text("utf-8"))
    if args.command=="prepare":
        prepare(FOLDER,route,args.allow_partial)
    elif args.command=="generate":
        return generate(FOLDER,route,args.live,args.batch)
    else:
        build(FOLDER,route,audio=args.audio)
    return 0


if __name__=="__main__":
    try:
        raise SystemExit(main())
    except (OSError,ValueError,RuntimeError,BudgetError,PermissionError) as exc:
        print("Corridor pilot stopped:",exc,file=sys.stderr)
        raise SystemExit(1)
