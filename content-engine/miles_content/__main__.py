"""Command line: python3 -m miles_content <command>. Offline only; makes no paid or network calls."""

import argparse
import json
import sys
from pathlib import Path

from . import discovery, jobs as jobs_module, legacy, publish as publish_module, schema
from .budget import Budget, MICRO
from .config import load_config

REPO = Path(__file__).resolve().parents[2]
STATE = Path(__file__).resolve().parents[1] / "state"


def _usd(micro):
    return f"${micro / MICRO:.4f}"


def cmd_validate(args):
    lib = legacy.import_legacy(args.root)
    errors = schema.validate_library(lib) + legacy.verify_audio_files(args.root, lib)
    print(f"places={len(lib['places'])} narrations={len(lib['narrations'])} audio={len(lib['audio'])}")
    for error in errors:
        print("ERROR", error)
    return 1 if errors else 0


def cmd_roundtrip(args):
    """Prove the legacy files can be regenerated exactly from the central library."""
    lib = legacy.import_legacy(args.root)
    root, bad = Path(args.root), []
    for profile in ("neural2-d-v1", "gemini-algieba-v1"):
        for name, data in legacy.export_audio_index_files(lib, profile).items():
            if (root / "premium" / name).read_bytes() != data:
                bad.append(name)
    manifest = json.loads((root / "premium/explore-cloud-manifest.json").read_text("utf-8"))
    if legacy.export_cloud_manifest(lib) != manifest:
        bad.append("explore-cloud-manifest.json")
    print("round trip OK" if not bad else "MISMATCH: " + ", ".join(bad))
    return 1 if bad else 0


def cmd_export(args):
    lib = legacy.import_legacy(args.root)
    out = Path(args.out)
    publish_module.atomic_write(out / "library.json", json.dumps(lib, ensure_ascii=True, indent=1).encode() + b"\n")
    print("wrote", out / "library.json")


def cmd_publish(args):
    lib = legacy.import_legacy(args.root)
    manifest = publish_module.publish(lib, args.out)
    print(f"published revision {manifest['libraryRevision']}: {len(manifest['shards'])} shards -> {args.out}")


def cmd_plan_audio(args):
    config = load_config()
    lib = legacy.import_legacy(args.root)
    store = jobs_module.JobStore(STATE / "jobs.json")
    plan = jobs_module.plan_audio(lib, store, config, args.profile)
    print(f"queued={len(plan['queued'])} already-audio={plan['satisfied']} duplicates={plan['duplicates']}")
    print(f"estimated cost if ever generated: {_usd(plan['estimateMicroUsd'])} (dry run; nothing was spent)")


def cmd_status(args):
    config = load_config()
    status = Budget(STATE / "budget.json", config).status()
    counts = {}
    for job in jobs_module.JobStore(STATE / "jobs.json").all():
        counts[job["status"]] = counts.get(job["status"], 0) + 1
    print(json.dumps({"budget": status, "jobs": counts,
                      "deviceNarrationFallback": config["safety"]["deviceNarrationFallback"]}, indent=2))


def cmd_schema(args):
    text = json.dumps(schema.json_schema(), indent=2) + "\n"
    target = Path(__file__).resolve().parents[1] / "schema/miles-content.v1.schema.json"
    target.write_text(text, encoding="utf-8")
    print("wrote", target)


def cmd_discover(args):
    config = discovery.load_discovery_config(args.config)
    lib = legacy.import_legacy(args.root)
    report = discovery.discover_candidates(lib, config, dry_run=(not args.apply))
    if args.out:
        publish_module.atomic_write(Path(args.out), (json.dumps(report, indent=2) + "\n").encode("utf-8"))
    if args.apply and report.get("sourceErrors") and not args.allow_partial_sources:
        print("refusing --apply because one or more sources failed; rerun when sources are healthy or pass --allow-partial-sources")
        for error in report["sourceErrors"]:
            print(f"  source-failure target={error['targetId']} source={error['source']}: {error['error']}")
        return 2
    if args.apply:
        merged = discovery.merge_discoveries_as_drafts(lib, report)
        out = Path(args.apply_out or (STATE / "discovery-library.json"))
        publish_module.atomic_write(out, (json.dumps(merged, ensure_ascii=True, indent=1) + "\n").encode("utf-8"))
        print(f"applied {len(report['proposedPlaces'])} draft discoveries -> {out}")
    print(f"dry-run={report['dryRun']} targets={len(report['results'])} proposed={len(report['proposedPlaces'])} duplicates={len(report['duplicates'])} coverage={report.get('coverage', {}).get('status')}")
    for row in report["results"]:
        print(f"- {row['targetId']} mode={row['mode']} env={row['environment']} selected={row['selected']} duplicates={row['duplicates']} coverage={row.get('coverage', {}).get('status')}")
    if args.out:
        print("report", args.out)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="miles_content")
    parser.add_argument("--root", default=str(REPO), help="Miles repository root")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("validate").set_defaults(run=cmd_validate)
    sub.add_parser("roundtrip").set_defaults(run=cmd_roundtrip)
    sub.add_parser("status").set_defaults(run=cmd_status)
    sub.add_parser("schema").set_defaults(run=cmd_schema)
    for name, fn in (("export", cmd_export), ("publish", cmd_publish)):
        p = sub.add_parser(name)
        p.add_argument("out")
        p.set_defaults(run=fn)
    p = sub.add_parser("plan-audio")
    p.add_argument("--profile", default="gemini-algieba-v1", choices=("gemini-algieba-v1", "neural2-d-v1"))
    p.set_defaults(run=cmd_plan_audio)
    p = sub.add_parser("discover")
    p.add_argument("--config", required=True, help="Path to discovery pipeline configuration JSON.")
    p.add_argument("--out", help="Where to write a discovery report JSON.")
    p.add_argument("--apply", action="store_true",
                   help="Merge discoveries into a local draft library file (never publishes).")
    p.add_argument("--allow-partial-sources", action="store_true",
                   help="Allow --apply even if one or more sources fail. Default is safe refusal.")
    p.add_argument("--apply-out", help="Output file path for --apply; default content-engine/state/discovery-library.json.")
    p.set_defaults(run=cmd_discover)
    args = parser.parse_args(argv)
    return args.run(args) or 0


if __name__ == "__main__":
    sys.exit(main())
