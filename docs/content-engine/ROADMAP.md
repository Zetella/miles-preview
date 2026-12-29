# Content Engine roadmap

| Phase | Scope | Exit criteria |
|---|---|---|
| 1 (done) | Schema v1, legacy import/export, interfaces, budget ledger, job store, dedupe, publication layout, docs | `unittest` green; `roundtrip` OK; no paid calls |
| 2 | Extract remaining embedded content (editorial `story()` calls, Imagine `realmPack` stories, `wiki-`/`area-` runtime markers) into the library; wire ingest sources (Wikipedia, NRHP, GNIS) with source/licence capture; automated validation checks; import the cloud audio index read-only | Library covers everything the app can say; validation rules documented |
| 3 | App reads the published manifest/shards (offline fallback to bundled data); remove id-by-index couplings; implement device-fallback-off setting | App picks up content changes with no rebuild; behaviour tests pass |
| 4 | Real provider adapter behind `AudioProvider`; sandbox spend test with a tiny cap; GCS upload; reconcile billed vs ledger | Ledger matches billing within tolerance |
| 5 | Autonomous prioritization and predictive generation from demand signals; adaptive density targets per journey kind | Spend stays within cap over a simulated month |
| 6 | Mobile dashboard, exception queue, approvals, alerts | Operator can pause, resume and approve from a phone |
| 7 | Hosted scheduler/worker, secrets, monitoring; then APK packaging | Separate approval required |
