# Content Engine roadmap

| Phase | Scope | Exit criteria |
|---|---|---|
| 1 (done) | Schema v1, legacy import/export, interfaces, budget ledger, job store, dedupe, publication layout, docs | `unittest` green; `roundtrip` OK; no paid calls |
| 2 (implemented) | Reusable automated geographic discovery pipeline with OpenStreetMap/Wikidata/Wikipedia sources, dry-run reporting, duplicate detection against existing Miles content, adaptive density by environment, source/licensing capture, classification refinement (story potential vs reliability), and Thomaston GA pilot config; plus extraction of remaining embedded content in follow-up | Discovery can propose verified draft candidates by area/corridor/walking boundary without publishing; docs/tests cover rules and limits |
| 3A (implemented) | Automated story qualification (`accepted/rejected/needs_review`), cached factual research pipeline with source attribution/license retention, provider-independent narration draft generation, factual claim validation, and review queue routing; plus Thomaston repeatable workflow command | Phase 3A tests cover ordinary infrastructure rejection pressure, historic-location consideration, unsupported-claim blocking, folklore separation, Explore/Imagine divergence, and ID/coordinate stability |
| 3A.1 (implemented) | AI-assisted structured storytelling assessment (provider-independent, batch + cache), deeper evidence attempts for promising candidates, stricter separation of retrieval vs sufficiency, independent Imagine suitability evaluation, and explicit skip/defer reporting | Phase 3A.1 tests cover non-identical same-category scoring, retrieval-vs-sufficiency distinction, skip/defer reason accounting, and geographic-fixture robustness without Thomaston hardcoding |
| 3B (implemented) | Imagine worldbuilding engine with persistent, versioned worlds; world memory and contradiction checks; provider-independent fictional narration drafts; and explicit accepted/rejected/deferred/manual-review reporting | Tests cover multi-world interpretations, persistent memory, consistency checks, cache reuse, travel-order stability, custom vocabulary/config, and preservation of existing content |
| 3C (implemented) | Optional live Gemini structured-output integration for Explore assessment/narration and Imagine worldbuilding/narration/consistency, with explicit paid authorization gates, budget enforcement, and pilot tooling | Regression tests cover provider failure/malformed output, budget enforcement, cache isolation, and consistency handling; pilot command supports 5+5 Thomaston validation |
| 4 | App reads the published manifest/shards (offline fallback to bundled data); remove id-by-index couplings; implement device-fallback-off setting | App picks up content changes with no rebuild; behaviour tests pass |
| 5 | Real provider adapter behind `AudioProvider`; sandbox spend test with a tiny cap; GCS upload; reconcile billed vs ledger | Ledger matches billing within tolerance |
| 6 | Autonomous prioritization and predictive generation from demand signals; adaptive density targets per journey kind | Spend stays within cap over a simulated month |
| 7 | Mobile dashboard, exception queue, approvals, alerts | Operator can pause, resume and approve from a phone |
| 8 | Hosted scheduler/worker, secrets, monitoring; then APK packaging | Separate approval required |


- Phase 3C.1 — provider recovery, paid-attempt accounting, bounded retry,
  output/thinking configuration and resumable pilot implemented. Offline
  regression coverage added; authorized real Gemini pilot validation remains
  outstanding before automated premium audio integration.

- Phase 3C.2 — opt-in editorial pilot: deeper bounded Wikimedia research,
  optional NPS source, evidence gate, diverse Imagine themes, consistency
  handling, independent review and bounded rewrite. Offline tests are
  required; compare live pilot quality before premium audio. Broader
  regional synthesis, archive integrations and multi-stop story arcs remain
  follow-up work.
