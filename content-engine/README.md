# Miles Content Engine (through Phase 3B)

Offline tooling for the central content schema, legacy import/export, budget ledger and job tracking.
See `../docs/content-engine/` for architecture, roadmap and open issues.

    python3 -m miles_content validate
    python3 -m miles_content roundtrip
    python3 -m unittest discover -s tests -t .

No command makes paid API calls. `discover` and `phase3a` perform read-only requests to public data APIs by default.

Phase 2 adds reusable geographic discovery with public datasets (OpenStreetMap, Wikidata, Wikipedia):

    python3 -m miles_content discover --config discovery-pilots/thomaston-ga.json --out state/thomaston-discovery.json

`discover` is dry-run by default (no publication); `--apply` merges proposals into a local draft
library file in `state/` with `publication.status=draft` and `validation.status=unvalidated`.
`--apply` is safely refused if any source fails unless `--allow-partial-sources` is explicitly set.
Scoring separates **source reliability** from **storytelling potential**, and each candidate
includes human-readable scoring explanations and rejection reasons.

Phase 3A.1 adds batch AI-assisted qualification refinement, deeper research attempts for
promising insufficient-evidence candidates, explicit skip/defer accounting, and structured
assessment reporting:

    python3 -m miles_content phase3a --discovery-report state/thomaston-discovery.json --out state/thomaston-phase3a.json

`phase3a` keeps outputs in draft state, validates narration claims against retained research evidence,
flags unsupported/conflicting content, separates Explore vs Imagine qualification outcomes, and reports:
- research retrieval status vs evidence sufficiency
- assessment method, confidence, uncertainties, and storytelling angles
- skipped/deferred candidates with reasons (for example `max_places_limit`)

Phase 3B adds persistent fictional worldbuilding and Imagine narration generation on top of
Phase 3A.1 eligibility outputs:

    python3 -m miles_content phase3b --phase3a-report state/thomaston-phase3a-v2.json --out state/thomaston-phase3b.json

`phase3b` preserves real place IDs/coordinates, keeps Explore and Imagine independent, stores
world memory and lore in `content-engine/state/worlds/`, and caches fictional interpretations
and narration drafts by `(placeId, worldId, worldVersion, variant, perspective, world-config digest)`.
Default world is `glasswater-marches`; additional world archetypes and custom world config/bible
can be supplied without code changes.

## Google Cloud Shell quick start (exact commands)

Clone fresh:

    git clone https://github.com/Zetella/miles-preview.git
    cd miles-preview/content-engine
    python3 -m unittest discover -s tests -t .
    python3 -m miles_content discover --config discovery-pilots/thomaston-ga.json --out state/thomaston-discovery.json
    python3 -m miles_content phase3a --discovery-report state/thomaston-discovery.json --out state/thomaston-phase3a.json

Update an existing clone:

    cd ~/miles-preview
    git fetch origin
    git checkout main
    git pull --ff-only origin main
    cd content-engine
    python3 -m unittest discover -s tests -t .
    python3 -m miles_content discover --config discovery-pilots/thomaston-ga.json --out state/thomaston-discovery.json
    python3 -m miles_content phase3a --discovery-report state/thomaston-discovery.json --out state/thomaston-phase3a.json

## Inspecting the discovery report

Summary and source health:

    cd content-engine
    python3 - <<'PY'
    import json
    r=json.load(open("state/thomaston-discovery.json"))
    print("coverage:", r["coverage"])
    for t in r["results"]:
        print(t["targetId"], "selected=", t["selected"], "coverage=", t["coverage"])
        print("  bySource=", t["bySource"])
    PY

Proposed locations with classification and coordinates:

    python3 - <<'PY'
    import json
    r=json.load(open("state/thomaston-discovery.json"))
    for p in r["proposedPlaces"]:
        d=p["attributes"]["discovery"]
        print(p["id"], p["name"], p["location"], d["category"], d["candidateKind"], d["rankScore"])
    PY

Sources, licensing and duplicate exclusions:

    python3 - <<'PY'
    import json
    r=json.load(open("state/thomaston-discovery.json"))
    for p in r["proposedPlaces"][:20]:
        print("\\n", p["id"])
        for s in p["sources"]:
            print(" ", s.get("type"), s.get("ref"), s.get("license"), s.get("url"))
    print("\\nDuplicate exclusions:")
    for d in r["duplicates"][:50]:
        print(" ", d["targetId"], d["id"], d["name"], "->", d.get("duplicateOfName"), d["reason"])
    PY

Candidate scoring explanations and rejection reasons:

    python3 - <<'PY'
    import json
    r=json.load(open("state/thomaston-discovery.json"))
    for t in r["results"]:
        print("\\nTarget:", t["targetId"])
        print(" category counts:", t["classificationDiagnostics"]["categoryCounts"])
        print(" kind counts:", t["classificationDiagnostics"]["candidateKindCounts"])
        for c in t["evaluatedCandidates"][:20]:
            print(" ", c["name"], c["decision"], c["rejectionReason"], c["scores"], c["explanation"])
    PY
