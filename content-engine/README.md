# Miles Content Engine (through Phase 3C)

Offline tooling for the central content schema, legacy import/export, budget ledger and job tracking.
See `../docs/content-engine/` for architecture, roadmap and open issues.

    python3 -m miles_content validate
    python3 -m miles_content roundtrip
    python3 -m unittest discover -s tests -t .

Default behavior is mock/offline and makes no paid API calls. Live paid Gemini generation is blocked unless both:
- `safety.allowPaidCalls=true` in `engine.config.json`
- runtime flag `--authorize-paid-generation`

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

Phase 3C adds optional server-side Gemini integration (provider-independent architecture preserved):

    python3 -m miles_content phase3a --discovery-report state/thomaston-discovery-v2.json --provider gemini --authorize-paid-generation --out state/thomaston-phase3a-live.json
    python3 -m miles_content phase3b --phase3a-report state/thomaston-phase3a-live.json --discovery-report state/thomaston-discovery-v2.json --provider gemini --authorize-paid-generation --out state/thomaston-phase3b-live.json

Structured-output Gemini responses are required and validated for:
- Explore storytelling assessment
- evidence-grounded Explore narration drafts
- Imagine worldbuilding interpretation and naming
- world consistency assessment
- Imagine fantasy narration drafts

Pilot preview and live execution (5 Explore + 5 Imagine from Thomaston reports):

    python3 -m miles_content phase3c-pilot --phase3a-report state/thomaston-phase3a-v2.json --discovery-report state/thomaston-discovery-v2.json --provider gemini --out state/thomaston-phase3c-pilot-preview.json
    python3 -m miles_content phase3c-pilot --phase3a-report state/thomaston-phase3a-v2.json --discovery-report state/thomaston-discovery-v2.json --provider gemini --run-live --authorize-paid-generation --out state/thomaston-phase3c-pilot-live.json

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


### Phase 3C.1 — recovery and restart

Gemini pilot requests now report the current place, operation, reservation,
retry, checkpoint hit and recorded cost. The model-specific
`phase3c.gemini.thinkingByModel` map supports model-appropriate thinking settings;
`outputTokensByTask` controls initial output ceilings, and `maxAttempts` (default 2,
maximum 3) bounds retries. Gemini counts thinking tokens against the output
ceiling, so an overly small ceiling can truncate structured output. See
[Google's thinking guide](https://docs.cloud.google.com/gemini/platform/models/capabilities/thinking).
Unknown models use their default thinking settings unless configured explicitly.

A 402 is not retried automatically: fund the account and run the identical
authorized command again. A 429 or malformed/truncated JSON is retried only with
a new budget reservation. A received invalid response is still accounted for,
including reported thinking tokens. When usage is missing, the reservation
estimate is recorded, not zero. A timeout or unknown billing outcome records a
conservative estimate and blocks automatic or subsequent identical retries;
an interrupted open attempt remains held. Reconcile with AI Studio before
operator resolution; do not delete ledger entries. Old releases made before
3C.1 cannot be assumed to reflect actual provider billing.

Successful structured payloads are stored atomically with their settlement in
the local ledger, so a restart can recover the result without repeating the
paid request. The pilot also has an atomic per-place checkpoint under
`state/phase3c-pilots/`. Run the same command with unchanged input reports,
model configuration and world settings to resume; completed Explore and
Imagine places are skipped. Pilot world memory remains in its draft checkpoint
rather than overwriting the shared world. Semantic validation failures stop the
pilot and retain completed work; no invalid narration is published.

Preview costs now use the initial output ceilings as planning estimates, not
guaranteed final charges; each retry passes the existing daily, monthly,
per-request and pilot limits. A cost overrun is recorded and pauses spending.
All paid calls remain disabled by default. Run offline validation first:

```bash
cd ~/miles-preview/content-engine
python3 -m unittest discover -s tests -t .
python3 -m miles_content validate
python3 -m miles_content phase3c-pilot \
  --phase3a-report state/thomaston-phase3a-v2.json \
  --discovery-report state/thomaston-discovery-v2.json \
  --provider gemini \
  --out state/thomaston-phase3c-pilot-preview.json
```

Keep the budget ledger and checkpoints private and backed up; they contain
generated draft data and accounting history. They contain no API keys.
Historical successful requests from 3C do not have the new atomic payload
checkpoints, so not all historical generation can be recovered.

### Phase 3C.2 — editorial pilot (opt-in, draft-only)

Run the same Thomaston candidates with `--editorial` to compare with the
3C.1 results. This has its own versioned checkpoint and does not rewrite the
previous pilot, markers, saved journeys, published content, or audio. Preview
does not perform research or paid calls:

```bash
cd ~/miles-preview/content-engine
python3 -m unittest discover -s tests -t .
python3 -m miles_content validate
python3 -m miles_content phase3c-pilot --editorial \
  --phase3a-report state/thomaston-phase3a-v2.json \
  --discovery-report state/thomaston-discovery-v2.json \
  --provider gemini --out state/thomaston-phase3c2-preview.json
```

The live editorial plan still requires both the paid configuration gate and
explicit CLI authorization. It looks up existing Wikidata identifiers and
referenced factual properties, follows their English Wikipedia sitelinks,
searches geographically nearby Wikipedia articles, and retains bounded
identity-checked article extracts with revision URL, attribution and evidence
scope. District research may use clearly labelled town context, not conflate
the two. Optional `NPS_API_KEY` enables a free-key NPS park description adapter
with exact-name/coordinate checks; no extra key is needed for the regular
Wikimedia path. Other archives and regional cross-location factual synthesis
remain future work. API references:
[Wikimedia search](https://www.mediawiki.org/wiki/API:Search_and_discovery),
[Wikidata claims](https://www.mediawiki.org/wiki/API:Presenting_Wikidata_knowledge),
[NPS API](https://www.nps.gov/subjects/developer/get-started.htm).

Explore must have at least two concrete sourced facts before paid assessment or
narration. Narration length follows the evidence; generic metadata, ungrounded
numeric detail, unsupported evidence IDs, formulaic openings, repeated motifs,
and real-world instructions are flagged. An independent structured model
review checks factual support, paraphrasing and story quality. Imagine rotates
themes, tracks nearby established names and recent motifs, distinguishes
fiction from reality, and withholds conflicting or editorially failed drafts
from live canon. At most one editorial rewrite is attempted; each generation
and review uses the existing paid guard. The separate preview includes one
possible rewrite and review per attempt, but remains an estimate rather than a
guaranteed charge. Transport retries and actual usage are governed by the
existing ledger. No automated review can guarantee factual correctness;
flagged drafts cannot enter audio planning unless explicitly human approved.

Live reports retain individual quality checks, research provenance and
`editorialSummary`. The existing 3C.1 command is unchanged without
`--editorial`. If public source APIs fail, the new path may intentionally
produce fewer Explore drafts rather than generating registry-only filler.

### Phase 4A — playable editorial pilot

This opt-in builder consumes an existing **live Phase 3C.2** report and its
discovery report. Only editorial auto-passed or explicitly human-approved
drafts enter the pilot; rejected, flagged and mock results remain withheld.
The default Glasswater Marches is the supported Imagine world. Coordinates
remain unchanged. If there are no approved Explore stories, the new Explore
test button is omitted (existing Explore routes remain available).

From `content-engine/`, preview (no paid calls):

    python3 -m miles_content.playable_pilot

To synthesize the approved stories, temporarily enable `safety.allowPaidCalls`
in the configuration and explicitly request `--generate-audio`. Type
`GENERATE` when prompted. This reuses the existing Google Cloud Gemini Algieba
narrator, reserves in the shared budget ledger, checks and caches MP3s, and
records a conservative estimate because the existing audio provider returns
no usage metadata. Ambiguous failures block retry pending reconciliation.

    python3 -m miles_content.playable_pilot --generate-audio --build

The builder writes a **separate** `miles-pilot.html` in the repository root
with embedded verified audio and the current Miles simulator. It does not
publish, upload, alter `index.html`, or update production audio indexes.
The pilot uses isolated browser storage. Its home screen contains a one-tap
test button for each mode with approved stories. It uses a synthetic
straight-line test route through real marker coordinates; it is not road
navigation. The pilot route has no browser-speech fallback, or filler stories.
The regular app and routes remain unchanged outside the pilot copy.

To test on Cloud Shell, serve the repository root with
`python3 -m http.server 8080` and open its Web Preview at
`/miles-pilot.html`. For phone testing, the owner can intentionally commit
only the generated `miles-pilot.html` to the GitHub Pages repository after
review. Do not commit state, the ledger, credentials or config modifications.

### Phase 4B — I-75 corridor pilot

From `content-engine/`, run the free preparation and preview:

```bash
python3 -m miles_content.corridor_pilot prepare
python3 -m miles_content.corridor_pilot generate
```

This reads the existing Thomaston–Orlando I-75 simulation geometry, queries public
discovery sources in roughly 25-mile sections within five miles of the route,
and ranks up to 60 eligible candidates per experience across five geographic
zones. It does not infer that a highway sign actually exists. Source-request
coverage does not establish exhaustive geographic coverage. Incomplete sections
are excluded by default; `prepare --allow-partial` may deliberately include
sections with at least one successful source. Raw and filtered reports remain
in `state/corridor-i75/`; a completed plan is frozen to preserve checkpoints.
Existing place records and IDs are not changed. No paid calls or publication
occur during preparation or preview.

Once the owner approves the estimated cost, configure the existing Gemini key
and temporarily enable `safety.allowPaidCalls` as in Phase 3C.2. Run:

```bash
python3 -m miles_content.corridor_pilot generate --live
```

Each invocation advances at most five new candidates per mode (use `--batch 1`
for a smaller run). Successful operations and world memory are checkpointed;
rerun the same command for the next batch or recovery. The existing shared cost
ledger, monthly/daily/per-job limits and editorial gates apply. A selection is
not a validated narration. Rejected and flagged stories are excluded. Actual
approval counts and expenses vary. The preview cost is for one full batch, not
a guarantee of provider billing or the cost of the full corridor.

With approved live drafts, the following builds a separate HTML test using only
verified premium Algieba recordings. `--audio` requires the existing cloud
project, paid-call safety gate and interactive GENERATE authorization; it
requests at most ten missing recordings per invocation. Shared audio caches
and cost accounting are retained.

```bash
python3 -m miles_content.corridor_pilot build --audio
```

Use `build` without `--audio` to rebuild from verified cached recordings only.
The file `miles-i75-pilot.html` appears in the repository root. It uses the
original route geometry, isolated progress, actual coordinates with separate
projected narration trigger points, and distinguishes nearby regional stories
from physical collectible markers. It is a simulation only. The build reports
the remaining maximum silent stretch by mode and number of ready stories.
No browser narration is substituted for missing premium audio on the pilot
route. The regular `index.html` and earlier `miles-pilot.html` are untouched.
After checking the preview, the owner can explicitly commit and push the single
HTML file for GitHub Pages (no automatic publication). Restore paid calls to
disabled when done. If the file exceeds 85 MB the builder stops; a future asset
packaging step is needed before expanding it further.
### Reassess existing I-75 drafts

From `content-engine/` in the Cloud Shell checkout containing the live report:

    python3 -m miles_content.corridor_pilot reassess

This prints a free, deterministic reassessment of flagged drafts from
`state/corridor-i75/live.json`, including their IDs and prior issues. Passing
the offline checks does not approve a draft or clear prior model-review
findings. The report, approvals and checkpoints are left intact.

To request a replacement for one flagged, unpublished draft, explicitly
authorize paid calls in the config and select its full narration ID:

    python3 -m miles_content.corridor_pilot regenerate --narration-id '<id from reassess>' --authorize-paid-generation

This is a paid command. It uses the shared budget guard, saved Explore
evidence or the saved Imagine interpretation and canon reconstructed from
approved stories in the report. It prints a separate replacement proposal
for review. It does not advance the corridor, replace the saved draft,
synthesize audio, or publish. Reconcile uncertain charges through the
existing ledger recovery workflow before retrying a failed paid call.

### Recover the flagged I-75 drafts

Preview the actions and costs without making API calls:

    python3 -m miles_content.corridor_pilot recovery-preview

Text recovery costs $0. The audio estimate assumes each proposed recording
is missing from the cache. An exact-text cached recording can be reused.
Cordele remains on a factual hold. The preview shows a proposed opening where
it can remove a stock phrase safely. Otherwise supply a replacement opening
that retains the facts of the original scene:

    python3 -m miles_content.corridor_pilot recovery-preview --narration-id '<id>' --opening '<reviewed opening sentence>'

To record the owner's existing approval for Old Fessenden Imagine:

    python3 -m miles_content.corridor_pilot recovery-approve --narration-id wikidata-q7083972:phase3b:glasswater-marches:v1:standard:traveler:live:3c2

For Stephen Foster, Fort Valley or Adel, use the exact ID from the preview
and approve only after checking the proposed opening against the story and
world lore. Use the same `--opening` value for preview and approval if you
provided one. The body after the first sentence stays byte-for-byte the same.

    python3 -m miles_content.corridor_pilot recovery-approve --narration-id '<id>'

Approvals are stored separately in `state/corridor-i75/editorial-recovery/`
and tied to the original draft's checksum. A cache-only `build` reads those
decisions without replacing the live report. With new editorial drafts, the
engine strips recognized Imagine framing clauses locally and rechecks the
result before independent review. Unresolved flags stay in review without a
second full narration request.

### Correct previously approved Imagine narrations

Run these commands from `content-engine/` in the Cloud Shell checkout that
contains the original reports and audio cache. The preview lists only approved
Imagine narrations with recognized fictional framing. It shows the original text,
the proposed first sentence, the proposed full-text checksum, and the estimated
audio cost if the revised recording is missing.

```bash
python3 -m miles_content.corridor_pilot immersion-preview

read -r -p 'Narration ID from the preview: ' narration_id
read -r -p 'proposedTextSha256 from the preview: ' proposed_sha
python3 -m miles_content.corridor_pilot immersion-approve \
  --narration-id "$narration_id" --expect-text-sha256 "$proposed_sha"
```

For Thomaston, add `--report state/thomaston-phase3c2-live.json` to both
commands. For a first sentence that needs a manual edit, preview and approve
with the same replacement sentence:

```bash
read -r -p 'Narration ID: ' narration_id
read -r -p 'Replacement first sentence: ' opening
python3 -m miles_content.corridor_pilot immersion-preview \
  --narration-id "$narration_id" --opening "$opening"
read -r -p 'proposedTextSha256 from the new preview: ' proposed_sha
python3 -m miles_content.corridor_pilot immersion-approve \
  --narration-id "$narration_id" --opening "$opening" --expect-text-sha256 "$proposed_sha"
```

Preview and approval are free. The story body is preserved exactly. Framing
later in a story is reported for manual editorial review. Each approval is
stored next to the source report in `<report-filename>.immersion-approvals/`.
The builders apply the approved text in memory. Original reports, world lore,
coordinates, marker IDs, generation checkpoints, and spending records are
preserved.

Use `python3 -m miles_content.corridor_pilot build` for a cache-only I-75
preview. For Thomaston, use `python3 -m miles_content.playable_pilot` to check
which recordings are ready. The existing paid audio commands apply only to
missing exact-text recordings. All existing recordings stay available in the
cache, including the previous versions of corrected stories.

### Automate the remaining I-75 corridor

Use the checkout containing the existing `state/` directory. Keep the original
frozen plan, provider settings, optional NPS key configuration, and checkpoints
so completed candidates and settled provider requests can be reused.

```bash
cd ~/miles-preview/content-engine
python3 -m miles_content.corridor_pilot automate
```

This free preview reports remaining candidates, estimated text and audio costs,
available daily and monthly budget, and gaps in verified listening coverage.
It requires no API credentials and makes no provider calls. Add
`--limit-per-mode 8` to process up to eight new candidates each in Explore and
Imagine. Omit it to select all remaining candidates, or use `0` for audio and
build only. Internal text batches still default to five candidates per mode.

For a live run, use the existing Gemini key and Miles Google Cloud project
setup. Set `safety.allowPaidCalls` to `true` in your local `engine.config.json`,
then run the command and type `RUN` once after its preview.

```bash
python3 -m miles_content.corridor_pilot automate --live --max-spend-usd 2
```

`--max-spend-usd` overrides `corridorAutomation.maxSpendUsd` for that
authorization. Text, retries, and audio share this reservation limit, the
existing $20 monthly budget, and the daily, per-request, and request-count
limits. The ledger records provider usage where available. Premium audio costs
are conservative estimates. If actual text usage exceeds a reservation, the
ledger records the full charge and pauses spending.

The run retains completed work on interruption or errors. Review the reported
reason and expenses, resolve any authentication or billing issue, then repeat
the live command. Each invocation shows a new preview and asks you to authorize
its own cap. An unresolved reservation or uncertain charge blocks resumption
until reconciled. Prior live reports are archived in
`state/corridor-i75/reports/`. Run summaries are saved in
`state/corridor-i75/automation-runs/` and include approved, rejected and
withheld candidates, recorded expenses, and the remaining geographic gaps.

On completion the builder writes `miles-i75-pilot.html` locally. Large previews
use the sibling `miles-i75-audio/` folder of verified MP3s. Keep that folder
alongside the HTML when testing. With an existing local HTTP server, open
`/miles-i75-pilot.html`. Publishing remains a separate step. Restore
`safety.allowPaidCalls` to `false` when finished.

### Validate storytelling coverage on I-75

From the repository root:

```bash
node --test content-engine/tests/test_story_scheduling.js
cd content-engine
python3 -m unittest discover
python3 -m miles_content validate
python3 -m miles_content.corridor_pilot coverage-preview --build-preview
```

The last command uses the 25 recordings bundled in the published I-75 pilot
and creates a separate local `miles-i75-coverage-preview.html`. It needs no
live report, API key, or paid calls. Serve the repository root to open the
preview in a browser:

```bash
cd ..
python3 -m http.server 3000
```

Open `/miles-i75-coverage-preview.html` on the server. The two I-75 simulator
choices show physical marker and regional counts. **Story frequency** offers
Relaxed, Balanced, Frequent, and Mile Markers Only. The default Balanced
target starts four to six quiet minutes after playback ends. Content
availability, selected topics, and nearby eligible markers can extend a lull.
The coverage command reports modeled times at 65 mph, using midpoint pacing
and estimated spoken durations. Those values are route estimates.

Explore can use the existing reviewed regional catalog along the full I-75
route. Imagine has a reusable regional library with world-specific terms.
Compatible wording reuses exact-text premium audio. New authored lines in
the offline coverage preview can use the device narrator until premium audio
is available. A live `automate` run records missing default-world library
audio under the existing authorization and ledger limits.

Newly prepared plans prioritize the same canonical locations in each mode.
Existing plans, geographic IDs, coordinates and collection history stay
in place. Each experience retains independent story eligibility. Regional
fallbacks use the geographic context without awarding a physical marker.

### Preview and retry a rejected Explore location

Use the Cloud Shell checkout that holds your frozen corridor state. From
`content-engine/`:

```bash
python3 -m miles_content.corridor_pilot explore-retry-preview
read -r -p 'Canonical placeId from the preview: ' place_id
python3 -m miles_content.corridor_pilot explore-retry-preview \
  --place-id "$place_id" --research
```

The first preview lists rejected and withheld locations at no cost. The
second checks identity-matched public sources if deeper research is needed
and freezes usable evidence for the retry. Short stories can use one strong
documented detail. Regional evidence supports regional narration, and
consequential claims lacking appropriate verification stay in review.

To generate and independently review the targeted retry, enable local paid
calls and use the existing Gemini credentials:

```bash
python3 -m miles_content.corridor_pilot explore-retry --live \
  --place-id "$place_id" --max-spend-usd 0.50
```

Type `RETRY` once. Results stay in `state/corridor-i75/explore-retries/`.
Only an editorial pass enters the existing build and audio workflow. To
process missing approved audio without selecting any new marker candidates,
use `python3 -m miles_content.corridor_pilot automate --live --limit-per-mode 0`.
Restore paid calls to disabled when finished. Publishing remains separate.
