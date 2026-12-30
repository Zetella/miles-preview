"""Build a separate Miles simulator from live editorial-approved stories.
No production files, published library, or audio index are changed.
"""
import argparse
import base64
import hashlib
import importlib.util
import json
import math
import re
import sys
import uuid
from urllib.error import HTTPError
from pathlib import Path

from .audio_keys import GEMINI_PROFILE, cache_key
from .budget import Budget, BudgetError, estimate_micro_usd
from .config import load_config
from .corridor_editorial import apply_immersion
from .publish import atomic_write

ROOT = Path(__file__).resolve().parents[2]
ENGINE = ROOT / "content-engine"
STATE = ENGINE / "state"
SAFE_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,119}$")
CAP = 10


def read_json(path):
    return json.loads(Path(path).read_text("utf-8"))


def approved_stories(report, discovery, *, cap=CAP, allow_empty=False):
    if (report.get("phase"), report.get("mode"), report.get("provider")) != ("3c.2", "live", "gemini"):
        raise ValueError("Use a live Gemini Phase 3C.2 editorial pilot report.")
    places = {p["id"]: p for p in discovery["proposedPlaces"]}
    rows = []
    seen = set()
    live = report["live"]
    candidates = [(p, n, "explore") for p in live["explore"] for n in p.get("narrationRecords", [])]
    candidates += [(p, p["narrationRecord"], "imagine") for p in live["imagine"]["results"] if p.get("narrationRecord")]
    for row, n, experience in candidates:
        if n.get("validation", {}).get("status") not in ("auto_passed", "human_approved"):
            continue
        if n["validation"]["status"] == "auto_passed" and not n.get("editorial", {}).get("accepted"):
            continue
        variant = n.get("variant", {})
        if (variant.get("edition"), variant.get("generationMode"), n.get("experience")) != ("3c.2", "live", experience):
            continue
        pid = row["placeId"]
        if experience == "imagine" and variant.get("worldId") != "glasswater-marches":
            raise ValueError("This pilot supports the default Glasswater Marches world only.")
        if n.get("placeId") != pid or not SAFE_ID.fullmatch(pid):
            raise ValueError("Invalid narration identity")
        p = places.get(pid)
        if not p:
            raise ValueError("Approved pilot location missing from discovery report: " + pid)
        loc = p.get("location")
        if (not isinstance(loc, list) or len(loc) != 2 or not all(isinstance(x, (int, float)) and math.isfinite(x) for x in loc)
                or not -180 <= loc[0] <= 180 or not -90 <= loc[1] <= 90):
            raise ValueError("Invalid pilot coordinates: " + pid)
        text = n["text"]
        if not isinstance(text, str) or not 0 < len(text) <= 5000 or hashlib.sha256(text.encode()).hexdigest() != n.get("textSha256"):
            raise ValueError("Invalid narration text or checksum: " + pid)
        if (pid, experience) in seen:
            continue
        if not isinstance(p.get("name"), str) or not isinstance(n.get("title"), str):
            raise ValueError("Missing pilot place or story title")
        seen.add((pid, experience))
        rows.append({"id": pid, "experience": experience, "name": p["name"], "title": n["title"],
                     "location": loc, "text": text,
                     **({"storyScope": n["storyScope"]} if "storyScope" in n else {}),
                     **({"evidenceUrl": next((s["url"] for s in n.get("sources", [])
                                              if (s.get("url") or "").startswith("https://")), "")}
                        if n.get("storyScope") == "regional_context" else {})})
    if len(rows) > cap:
        raise ValueError("Pilot exceeds story cap")
    if not rows and not allow_empty:
        raise ValueError("No approved live stories to test.")
    return rows


def sha(data):
    return hashlib.sha256(data).hexdigest()


def valid_mp3(data):
    return len(data) >= 1000 and (data.startswith(b"ID3") or data[0] == 255 and data[1] & 224 == 224)


def cache_path(row, state=STATE):
    return state / "playable-pilot-audio" / (cache_key(GEMINI_PROFILE, row["text"]) + ".mp3")


def logical_id(row):
    return "4a-audio:" + cache_key(GEMINI_PROFILE, row["text"])


def checked_audio(row, budget, state=STATE):
    path = cache_path(row, state)
    saved = budget.request_checkpoint(logical_id(row))
    if saved is None:
        if path.exists():
            raise ValueError("Unsettled audio cache; reconcile the ledger before retrying.")
        return None
    if not path.is_file():
        raise ValueError("Paid recording is missing; recover the cached file before retrying.")
    data = path.read_bytes()
    if not valid_mp3(data) or sha(data) != saved.get("sha256"):
        raise ValueError("Paid recording checksum mismatch; recover the cached file.")
    return data


def load_synthesizer():
    spec = importlib.util.spec_from_file_location("miles_existing_gemini_tts", ROOT / "premium" / "generate_gemini.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    if (module.MODEL, module.VOICE, module.STYLE) != (GEMINI_PROFILE["model"], GEMINI_PROFILE["voice"], GEMINI_PROFILE["style"]):
        raise ValueError("Existing narrator profile does not match the ledger.")
    return module


def audio_credentials(provider):
    project = provider.gcloud("config", "get-value", "project")
    if project != "project-90aeff5c-ae37-49cf-878":
        raise ValueError("Select the existing Miles Google Cloud project.")
    return project, provider.gcloud("auth", "print-access-token")


def generate_audio(rows, config, budget, state=STATE, provider=None, *, scope="4a-audio", max_requests=10,
                   authorized_run=False):
    if not config["safety"]["allowPaidCalls"]:
        raise PermissionError("Paid calls disabled. No synthesis attempted.")
    pending = {logical_id(r): r for r in rows if checked_audio(r, budget, state) is None}
    if not pending:
        return
    estimates = {k: estimate_micro_usd(config["pricing"], GEMINI_PROFILE, r["text"]) for k, r in pending.items()}
    print("Premium audio estimate: $%.6f for %d new stories (not verified provider billing)." %
          (sum(estimates.values()) / 1e6, len(pending)), flush=True)
    if authorized_run:
        if budget.run_cap_micro is None:
            raise PermissionError("Automated audio requires an authorized run budget.")
    elif input("Type GENERATE to authorize paid premium audio: ").strip() != "GENERATE":
        raise PermissionError("Cancelled; no synthesis attempted.")
    provider = provider or load_synthesizer()
    project, token = audio_credentials(provider)
    for logical, row in pending.items():
        if checked_audio(row, budget, state) is not None:
            continue
        job = logical + ":" + uuid.uuid4().hex
        estimate = estimates[logical]
        budget.reserve(job, estimate, background=False, logical_id=logical, scope=scope, max_requests=max_requests)
        print("Generating premium audio:", row["name"], flush=True)
        try:
            data = provider.synthesize({"id": row["id"], "text": row["text"]}, project, token)
            if not valid_mp3(data):
                raise ValueError("Invalid MP3")
            path = cache_path(row, state)
            path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write(path, data)
        except Exception as exc:
            http_error = exc if isinstance(exc, HTTPError) else exc.__cause__
            if authorized_run and isinstance(http_error, HTTPError) and http_error.code in (400, 401, 402, 403, 404, 429):
                budget.release(job)
                raise RuntimeError(f"Premium audio stopped on HTTP {http_error.code}. "
                                   "Check credentials, project billing or quota before resuming.") from None
            budget.commit(job, estimate, uncertain=True, estimated=True)
            raise RuntimeError("Audio request failed; estimated cost retained. Reconcile billing before retrying.") from None
        # Existing provider returns bytes without usage metadata. Record the conservative estimate.
        budget.commit(job, estimate, checkpoint={"sha256": sha(data)}, estimated=True)
        print("Recorded estimated cost $%.6f" % (estimate / 1e6), flush=True)


def replace_once(html, old, new):
    if html.count(old) != 1:
        raise ValueError("Miles HTML changed; expected exactly one anchor: " + old[:80])
    return html.replace(old, new, 1)


def render(html, rows):
    """Add a pilot-only route to a copy of the actual app; guard patch anchors."""
    payload = json.dumps(rows, ensure_ascii=True, separators=(",", ":")).replace("<", "\\u003c")
    match = re.search(r"^const D=(.*);$", html, re.M)
    if not match:
        raise ValueError("Miles catalog not found.")
    existing = {s["key"] for s in json.loads(match.group(1))["sites"]}
    coordinates, entries = {}, set()
    for row in rows:
        key = row["id"]
        edition = (key, row["experience"])
        if edition in entries:
            raise ValueError("Duplicate narration for geographic ID and mode: " + key)
        entries.add(edition)
        if not row.get("regionalLibrary"):
            location = row["location"]
            if coordinates.setdefault(key, location) != location:
                raise ValueError("Conflicting coordinates for canonical geographic ID: " + key)
    if existing.intersection(r["id"] for r in rows):
        raise ValueError("Pilot would collide with a bundled Miles place.")
    patches = [
        ("const key='miles.lab.60';", "const pilotRows=" + payload + ";\nconst key='miles.pilot.4a';"),
        ("const webCache='miles.wiki.071';", "const webCache='miles.pilot.wiki.1';"),
        ("const devKey='miles.dev.edits.1',", "const devKey='miles.pilot.dev.1',"),
        ("function included(i){\n const s=D.sites[i];", """function included(i){
 const s=D.sites[i];
 if(s?.pilotStories)return !s.devRemoved&&!!s.pilotStories[P.mode]&&(P.mode!==1||!worldCustom())&&(liveJourney||route?.contentPilot);
 if(route?.contentPilot)return false;"""),
        ("function assess(i,mode=P.mode){\n let site=D.sites[i];", """function assess(i,mode=P.mode){
 let site=D.sites[i];
 if(site?.pilotStories){const n=site.pilotStories[mode];const ok=!!n&&(mode!==1||!worldCustom());return {ok,line:ok?n.text:'',raw:site.name,details:'Content Engine pilot',excluded:[],reason:ok?'':'No approved narration for this mode',url:''}}"""),
        ("function basePassage(i){", """function basePassage(i){
 const pilot=D.sites[i]?.pilotStories?.[P.mode];
 if(pilot&&(P.mode!==1||!worldCustom()))return {i,key:D.sites[i].key,title:pilot.title,line:pilot.text,marker:true,grade:2,contentPilot:true};"""),
        ("function premiumMatches(p){", """function premiumMatches(p){
 const pilot=pilotRows.find(r=>r.id===p.key&&r.experience===((p.replayMode??P.mode)===1?'imagine':'explore')&&r.text===p.line);
 if(pilot)return pilot.audio?[{id:pilot.id,text:pilot.text,file:pilot.audio,provider:'Gemini'}]:[];"""),
        ("function speak(p,after){", """function speak(p,after){
 if(pilotRows.some(r=>r.id===p.key)){
  const matches=premiumMatches(p);
  if(matches.length){if(speechSession||synth?.speaking||synth?.pending)synth?.cancel();playPremiumChoices(matches,after,null);return true}
  audioMsg('Premium pilot recording not ready.');after(false);return false;
 }
 if(route?.contentPilot){after(false);return false}"""),
        ("function extras(){", "function extras(){if(route?.contentPilot)return [];"),
        ("function pickDelay(){", "function pickDelay(){if(route?.contentPilot){wait=Infinity;txt('maxlabel','Pilot');return;}"),
        ("installCustom();listVoices();", """const pilotSites=new Map();
for(const r of pilotRows){
 if(r.regionalLibrary)continue;
 const m=r.experience==='imagine'?1:0;
 if(!pilotSites.has(r.id)){
  if(siteIds.has(r.id))throw Error('Pilot place duplicates existing catalog: '+r.id);
  const site={key:r.id,name:r.name,p:r.location.slice(),type:'Landmark',cat:1,grade:8,raw:r.name,url:'',pilotStories:{}};
  pilotSites.set(r.id,site);D.sites.push(site);siteIds.add(r.id);
 }
 pilotSites.get(r.id).pilotStories[m]=r;
}
const pilotRouteIndex={};
for(const [mode,experience] of [[0,'explore'],[1,'imagine']]){
 const sites=pilotRows.filter(r=>r.experience===experience&&!r.regionalLibrary).sort((a,b)=>a.location[0]-b.location[0]||a.location[1]-b.location[1]);
 if(!sites.length&&!pilotRows.some(r=>r.experience===experience&&r.regionalLibrary))continue;
 const points=sites.map(r=>r.location.slice()),a=points[0],b=points.at(-1);
 points.unshift([a[0]-.004,a[1]]);points.push([b[0]+.004,b[1]]);
 pilotRouteIndex[mode]=D.routes.length;
 D.routes.push({city:'Thomaston area',name:'Engine pilot · '+(mode?'Imagine':'Explore'),points,stops:[],long:true,contentPilot:true});
}
installCustom();listVoices();"""),
        ("else{$('route').selectedIndex=idx('testRoute');$('speed').value=[3,3,11,", "else{$('route').selectedIndex=idx('testRoute');$('speed').value=D.routes[idx('route')].contentPilot?35:[3,3,11,"),
        ("boot();initAudio();wireHistory();initCues();window.addEventListener('resize',draw);", """boot();initAudio();wireHistory();initCues();window.addEventListener('resize',draw);
const pilotPanel=document.createElement('div');pilotPanel.style.cssText='margin:12px 20px;display:grid;gap:8px;color:#f8f5e9;text-align:center';
const pilotHint=document.createElement('small');pilotHint.textContent='Content Engine preview · simulated straight-line route, not driving directions. Separate test progress.';pilotPanel.append(pilotHint);
for(const [m,label] of [[1,'Imagine'],[0,'Explore']]){
 if(pilotRouteIndex[m]===undefined)continue;
 const stories=pilotRows.filter(r=>r.experience===(m?'imagine':'explore'));
 const button=document.createElement('button');button.className='primary';button.style.cssText='width:100%;padding:12px;border-radius:12px';button.textContent='Test new '+label+' stories ('+stories.length+')';
 button.onclick=()=>{setup(m);if(m===1)selectForge('glasswater');$('testRoute').selectedIndex=pilotRouteIndex[m];$('voice').value='premium';mode(3);$('spoken').checked=true;startTrip(false)};
 pilotPanel.append(button)
}
document.getElementById('artGrid').before(pilotPanel);"""),
    ]
    for old, new in patches:
        html = replace_once(html, old, new)
    return html


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--report", default=str(STATE / "thomaston-phase3c2-live.json"))
    p.add_argument("--discovery", default=str(STATE / "thomaston-discovery-v2.json"))
    p.add_argument("--generate-audio", action="store_true")
    p.add_argument("--build", action="store_true", help="Write miles-pilot.html only when every approved story has verified MP3 audio.")
    args = p.parse_args(argv)
    report = Path(args.report)
    rows = approved_stories(apply_immersion(read_json(report), report), read_json(args.discovery))
    config = load_config()
    budget = Budget(STATE / "budget.json", config)
    available = {logical_id(r): checked_audio(r, budget) for r in rows}
    pending = {logical_id(r): r for r in rows if available[logical_id(r)] is None}
    estimate = sum(estimate_micro_usd(config["pricing"], GEMINI_PROFILE, r["text"]) for r in pending.values())
    print("Approved stories:", len(rows), "New premium recordings:", len(pending), "Estimated USD:", estimate/1e6)
    for r in rows:
        print(r["experience"], r["name"])
    # Validate HTML anchors before authorizing a potentially billable operation.
    source = (ROOT / "index.html").read_text("utf-8")
    render(source, rows)
    if args.generate_audio:
        generate_audio(rows, config, budget)
    if args.build:
        for r in rows:
            data = checked_audio(r, budget)
            if not data:
                raise ValueError("Generate missing premium audio before building the playable pilot.")
            r["audio"] = "data:audio/mpeg;base64," + base64.b64encode(data).decode("ascii")
        output = ROOT / "miles-pilot.html"
        atomic_write(output, render(source, rows).encode("utf-8"))
        print("Built:", output, "— no uploads or production changes.")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, PermissionError, RuntimeError, BudgetError) as exc:
        print("Pilot stopped:", exc, file=sys.stderr)
        raise SystemExit(1)
