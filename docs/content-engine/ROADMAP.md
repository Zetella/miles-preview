# Content Engine roadmap

| Phase | Scope | Exit criteria |
|---|---|---|
| 1 (done) | Schema v1, legacy import/export, interfaces, budget ledger, job store, dedupe, publication layout, docs | `unittest` green; `roundtrip` OK; no paid calls |
| 2 (implemented) | Reusable automated geographic discovery pipeline with OpenStreetMap/Wikidata/Wikipedia sources, dry-run reporting, duplicate detection against existing Miles content, adaptive density by environment, source/licensing capture, classification refinement (story potential vs reliability), and Thomaston GA pilot config; plus extraction of remaining embedded content in follow-up | Discovery can propose verified draft candidates by area/corridor/walking boundary without publishing; docs/tests cover rules and limits |
| 3A (implemented) | Automated story qualification (`accepted/rejected/needs_review`), cached factual research pipeline with source attribution/license retention, provider-independent narration draft generation, factual claim validation, and review queue routing; plus Thomaston repeatable workflow command | Phase 3A tests cover ordinary infrastructure rejection pressure, historic-location consideration, unsupported-claim blocking, folklore separation, Explore/Imagine divergence, and ID/coordinate stability |
| 3B | Imagine Generation Engine on shared geographic/research structures (World Forge vocabulary, kingdoms/creatures/magic/lore compatibility) without presenting fiction as fact | Fictional drafts can reference real geography while preserving factual/fictional separation |
| 4 | App reads the published manifest/shards (offline fallback to bundled data); remove id-by-index couplings; implement device-fallback-off setting | App picks up content changes with no rebuild; behaviour tests pass |
| 5 | Real provider adapter behind `AudioProvider`; sandbox spend test with a tiny cap; GCS upload; reconcile billed vs ledger | Ledger matches billing within tolerance |
| 6 | Autonomous prioritization and predictive generation from demand signals; adaptive density targets per journey kind | Spend stays within cap over a simulated month |
| 7 | Mobile dashboard, exception queue, approvals, alerts | Operator can pause, resume and approve from a phone |
| 8 | Hosted scheduler/worker, secrets, monitoring; then APK packaging | Separate approval required |
