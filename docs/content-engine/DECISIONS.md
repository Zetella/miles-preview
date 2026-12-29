# Architecture decisions and open issues

## Decisions
1. **Static published content, no server for reads.** Matches the existing GCS index pattern; cheap, cacheable, no rebuild.
2. **Python, standard library only.** Matches `premium/*.py`; no new dependencies.
3. **Schema defined in code, JSON Schema generated.** One source of truth; a test prevents drift.
4. **Existing keys are the permanent ids.** Saved progress is keyed by them.
5. **Cache key = existing filename hash.** No re-spend on existing audio; no file renames.
6. **Reserve-then-spend ledger with a file lock.** App-enforced, not alert-only. Integer micro-USD.
7. **Legacy content imports as approved/published.** It already ships; new content must earn validation.
8. **Phase 1 cannot spend.** `allowPaidCalls: true` is refused at config load; the provider is a stub.
9. **Placeless records allowed for non-markers.** Gates/areas/corridors are derived at runtime today and have no coordinates in the data.
10. **Demand signals are coarse** (1-degree cells and counts) to avoid collecting travel traces.
11. **Qualification and research are first-class draft gates.** Discovery proposal acceptance is separate from narrative acceptance; Explore and Imagine outcomes are evaluated independently.
12. **Research evidence is cached and attributable.** Every retained fact keeps source references with license/attribution, and folklore is explicitly labeled apart from documented history.
13. **Narration generation is provider-independent and draft-first.** Default generation uses a mock provider and never initiates paid calls when safety forbids them.
14. **Uncertain facts route to review, not publication.** Conflicting evidence, insufficient evidence, unsupported claims, and unlabeled folklore are flagged to the review queue.
15. **Story assessment is AI-assisted but constrained.** Deterministic filters run first; a structured provider-independent batch assessment then evaluates storytelling quality using retained evidence and geographic context.
16. **Research success and evidence sufficiency are separate dimensions.** Successful source retrieval can still produce insufficient factual evidence.
17. **Imagine suitability is independent of factual depth.** Geographic and worldbuilding potential can justify Imagine eligibility even when Explore factual narration is rejected.
18. **Skipped/deferred reporting is explicit.** Phase runs must report all unprocessed candidates with a reason (for example max-place cap or deterministic low-story prefilter).
19. **Worlds are persistent, versioned and extensible.** Phase 3B stores world definitions with flexible JSON config/bible sections so new world attributes can be added without application code changes.
20. **Fiction is geography-linked but fact-separated.** Imagine drafts keep real place IDs/coordinates while storing world-specific fictional interpretations and never altering factual Explore content.
21. **Consistency uses persistent memory + contradiction checks.** Recurring entities and place-level lore are tracked per world and validated for contradictions before accepting new Imagine drafts.
22. **Manual review reporting must reflect needs-review outcomes.** Phase 3B reports manual-review requirements independently of queue dedupe state to avoid false zero-review summaries.
23. **Paid generation requires two-step authorization.** Config (`safety.allowPaidCalls`) and runtime (`--authorize-paid-generation`) must both be explicit before any live paid call.
24. **Structured output is mandatory for live providers.** Gemini responses must be JSON-schema constrained and validated before use.
25. **Mock and live outputs must stay isolated.** Cache keys and world memory namespaces include generation mode/provider; only live generation updates production canon.

## Unresolved architectural issues (resolve before Phase 2/3)
1. **Array-index coupling in `index.html`.** Marker photos (`credits.tsv`), embedded recordings (`recordings[p.i+1]`) and route stops use `D.sites` indexes. Inserting or reordering sites would break them; new sites must be appended until Phase 3 removes the coupling.
2. **Content embedded in code.** Editorial `story()` calls, the Glasswater Imagine pack, `fantasyRegion` templates and `D.facts`/`D.ambient` live in JS and are not yet imported. Imagine and Create have no library records yet.
3. **Audio is matched by exact text.** Any edit orphans audio. Needs a revision policy (new narration revision; regenerate only on material change).
4. **Duplicate slots.** Four `(place, edition, depth)` slots hold two different texts; imported with `~1` ordinals. A canonical text must be chosen.
5. **Browser narration fallback is still on in the app** (`speakBrowser`). The requirement says off by default; it needs a user-visible setting and a decision for users without cloud audio.
6. **The cloud audio index (`gs://miles-audio-90aeff5c/explore/index.json`) was not read** (no network calls this phase), so its contents are not in the library. `plan-audio` figures are upper bounds and could re-queue audio already in the bucket. Import it read-only in Phase 2 before any real planning.
7. **Pricing is assumed.** Gemini and input-token rates are copied from existing scripts; verify before Phase 4.
8. **Single-writer assumption.** Ledger and job store use a local file lock; a hosted worker needs a transactional store with the same reserve semantics.
9. **Dashboard operator authentication and hosting** are undecided.
10. **Runtime markers** (`wiki-*`, `area-*`) are built in the browser from live Wikipedia queries. Whether the engine precomputes them, and how they are deduplicated against curated places (today by name + 50 m), needs design.
11. **Licences.** Wikipedia text is CC BY-SA and photos carry attribution; narration derived from such sources must keep `sources[]` attribution once the engine ingests them.
12. **No `highway` routes in the catalog.** Imported routes are `local` or `walking`; highway behaviour currently comes from `gate-*` records and runtime road data.
13. **Discovery is config-driven and dry-run first.** Phase 2 discovery never publishes automatically; it reports proposals and can optionally merge them only as `draft`/`unvalidated`.
14. **Public source ingestion keeps licensing metadata inline.** OpenStreetMap (ODbL), Wikidata (CC0), and Wikipedia (CC BY-SA) references are preserved per discovery candidate.
15. **Adaptive density is environment-based.** Selection caps and spacing vary by inferred or explicit environment (`rural`, `urban`, `highway`, `pedestrian`) instead of hardcoded per-location lists.
16. **Failed source != zero results.** Discovery reports source failures explicitly and marks target/report coverage incomplete; successful source calls with zero matches remain `status=ok` with `count=0`.
17. **Partial-source safety on apply.** Draft merge (`discover --apply`) is blocked when any source fails unless an operator explicitly opts in with `--allow-partial-sources`.
18. **Reliability and story value are scored separately.** A source can be trustworthy but still low storytelling value (for example ordinary administrative entities), so rank uses distinct source-reliability and storytelling-potential components.
19. **Low-priority institutional defaults.** Ordinary schools, administrative organizations, radio stations, utility structures and cemeteries start with reduced priority unless additional significance evidence appears.
20. **World memory store is local JSON state.** Current Phase 3B persistence is file-backed under `content-engine/state/`; moving to a hosted transactional store is deferred with the same world/version and cache-key semantics.
21. **Gemini model and pricing drift is external.** Model IDs and token pricing are configurable in `engine.config.json` and must be refreshed against official docs before live pilots.


- **Phase 3C.1:** Billing and response acceptance are separate decisions.
  Charge received usage even if parsing or content validation fails. Explicit
  request rejection releases the attempt; uncertain delivery is conservatively
  estimated and held against future duplicate execution. Persist response and
  settlement together, preserve ledger history, bound retries, and checkpoint
  draft pilot results rather than modifying production content.

- **Phase 3C.2:** Treat registry entries as discovery, not storytelling evidence.
  Require concrete evidence and scope before spending, allow a bounded
  editorial revision, and flag unsuccessful drafts. Do not replace a narrow
  evidence base with model invention. Separate draft pilot canon from
  published lore; quality review is a screening mechanism, not a factual
  accuracy guarantee.
