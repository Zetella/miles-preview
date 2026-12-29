# Miles Content Engine (Phase 1 foundation)

Offline tooling for the central content schema, legacy import/export, budget ledger and job tracking.
See `../docs/content-engine/` for architecture, roadmap and open issues.

    python3 -m miles_content validate
    python3 -m miles_content roundtrip
    python3 -m unittest discover -s tests -t .

No command makes network or paid API calls.
