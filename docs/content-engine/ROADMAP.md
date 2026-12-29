# Content Engine roadmap

| Phase | Scope | Exit criteria |
|---|---|---|
| 1 (done) | Schema v1, legacy import/export, interfaces, budget ledger, job store, dedupe, publication layout, docs | `unittest` green; `roundtrip` OK; no paid calls |
| 2 (implemented) | Reusable automated geographic discovery pipeline with OpenStreetMap/Wikidata/Wikipedia sources, dry-run reporting, duplicate detection against existing Miles content, adaptive density by environment, source/licensing capture, classification refinement (story potential vs reliability), and Thomaston GA pilot config; plus extraction of remaining embedded content in follow-up | Discovery can propose verified draft candidates by area/corridor/walking boundary without publishing; docs/tests cover rules and limits |
| 3 | App reads the published manifest/shards (offline fallback to bundled data); remove id-by-index couplings; implement device-fallback-off setting | App picks up content changes with no rebuild; behaviour tests pass |
| 4 | Real provider adapter behind `AudioProvider`; sandbox spend test with a tiny cap; GCS upload; reconcile billed vs ledger | Ledger matches billing within tolerance |
| 5 | Autonomous prioritization and predictive generation from demand signals; adaptive density targets per journey kind | Spend stays within cap over a simulated month |
| 6 | Mobile dashboard, exception queue, approvals, alerts | Operator can pause, resume and approve from a phone |
| 7 | Hosted scheduler/worker, secrets, monitoring; then APK packaging | Separate approval required |
