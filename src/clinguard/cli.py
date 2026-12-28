"""
One-command CLI for ClinGuard (v0.2.0).

Examples:
    python -m clinguard.cli build --data-dir ./coherent-clinical-data-csv/coherent-clinical-data-csv
    python -m clinguard.cli query-required
    python -m clinguard.cli verify-oracle --data-dir ./coherent-clinical-data-csv/coherent-clinical-data-csv
    python -m clinguard.cli serve --host 127.0.0.1 --port 8000
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from clinguard.config import (
    DEFAULT_MANIFEST_PATH,
    DEFAULT_MAPPINGS_DIR,
    DEFAULT_PRIVATE_DIR,
    DEFAULT_REPORT_PATH,
    DEFAULT_TERMINOLOGY_REVIEW_PATH,
    MIN_COHORT_SIZE,
    PipelineConfig,
)
from clinguard.logging_config import configure_logging
from clinguard.oracle import compute_required_cohort_python_oracle, verify_raw_csv_oracle_parity
from clinguard.pipeline import resolve_published_snapshot, run_pipeline
from clinguard.query import (
    SuppressedCohortError,
    _compute_internal_cohort_count,
    get_required_research_question,
    resolve_effective_min_cohort_size,
    run_safe_cohort_query,
)


def _resolve_db_arg(db: str | None, private_dir: str) -> Path:
    if db:
        return Path(db)
    snap = resolve_published_snapshot(Path(private_dir))
    if snap is None:
        raise SystemExit("ERROR: No published snapshot found. Run `python -m clinguard.cli build --data-dir <path>` first.")
    return snap


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="clinguard", description="ClinGuard Clinical Data Platform CLI")
    parser.add_argument("--log-level", default=None, choices=["DEBUG", "INFO", "WARNING", "ERROR"], help="Structured stage log verbosity")
    sub = parser.add_subparsers(dest="command", required=True)

    p_build = sub.add_parser("build", help="Ingest, validate, normalize, pseudonymize, and publish immutable DuckDB snapshot")
    p_build.add_argument("--data-dir", required=True, help="Folder containing the 4 CSV files")
    p_build.add_argument("--private-dir", default=str(DEFAULT_PRIVATE_DIR), help="Private local directory for snapshots & HMAC key")
    p_build.add_argument("--db", default=None, help="Optional explicit output DuckDB file path (overrides versioned snapshot)")
    p_build.add_argument("--secret-path", default=None, help="Optional explicit local HMAC secret file path")
    p_build.add_argument("--mappings-dir", default=str(DEFAULT_MAPPINGS_DIR), help="Mappings folder path")
    p_build.add_argument("--report", default=str(DEFAULT_REPORT_PATH), help="Output JSON quality report path")
    p_build.add_argument("--manifest", default=str(DEFAULT_MANIFEST_PATH), help="Output JSON reproducible evidence manifest path")
    p_build.add_argument("--terminology-review", default=str(DEFAULT_TERMINOLOGY_REVIEW_PATH), help="Output CSV listing unmapped drug codes for operator review")
    p_build.add_argument("--date-shift", action="store_true", help="Enable optional deterministic +/-180d per-patient date shifting")
    p_build.add_argument("--min-cohort-size", type=int, default=MIN_COHORT_SIZE)

    p_q = sub.add_parser("query-required", help="Answer the official research question dynamically")
    p_q.add_argument("--private-dir", default=str(DEFAULT_PRIVATE_DIR))
    p_q.add_argument("--db", default=None)
    p_q.add_argument("--min-cohort-size", type=int, default=MIN_COHORT_SIZE)

    p_o = sub.add_parser("verify-oracle", help="Cross-check DuckDB SQL against independent pure-Python oracle (disclosure-safe)")
    p_o.add_argument("--private-dir", default=str(DEFAULT_PRIVATE_DIR))
    p_o.add_argument("--db", default=None)
    p_o.add_argument("--data-dir", default=None, help="Optional raw CSV directory for end-to-end membership-set parity")
    p_o.add_argument("--secret-path", default=None, help="Optional HMAC secret path (defaults to <private-dir>/hmac_secret.key)")
    p_o.add_argument("--mappings-dir", default=str(DEFAULT_MAPPINGS_DIR))
    p_o.add_argument("--min-cohort-size", type=int, default=MIN_COHORT_SIZE)

    p_serve = sub.add_parser("serve", help="Start the read-only FastAPI server pinned to published snapshot")
    p_serve.add_argument("--private-dir", default=str(DEFAULT_PRIVATE_DIR))
    p_serve.add_argument("--db", default=None)
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=8000)

    args = parser.parse_args(argv)
    priv_log_dir = Path(getattr(args, "private_dir", str(DEFAULT_PRIVATE_DIR)))
    configure_logging(level=args.log_level, log_file=priv_log_dir / "logs" / "clinguard.log")

    if args.command == "build":
        cfg = PipelineConfig(
            data_dir=Path(args.data_dir),
            private_dir=Path(args.private_dir),
            db_path=Path(args.db) if args.db else None,
            secret_path=Path(args.secret_path) if args.secret_path else None,
            mappings_dir=Path(args.mappings_dir),
            report_path=Path(args.report) if args.report else None,
            manifest_path=Path(args.manifest) if args.manifest else None,
            terminology_review_path=Path(args.terminology_review) if args.terminology_review else None,
            date_shift=bool(args.date_shift),
            min_cohort_size=args.min_cohort_size,
        )
        summary = run_pipeline(cfg)
        snap_path = Path(summary["published_snapshot_path"])
        print("=== CLINGUARD PIPELINE COMPLETE ===")
        print(f"Run ID           : {summary['run_id']}")
        print(f"Total time       : {summary['timings']['total_seconds']:.2f}s (ingest={summary['timings']['ingest_seconds']:.2f}s, transform={summary['timings']['transform_seconds']:.2f}s, query={summary['timings']['cohort_query_ms']:.2f}ms)")
        print(f"Date shift       : {'ENABLED (+/-' + str(summary['date_shift_max_days']) + 'd)' if summary['date_shift_enabled'] else 'DISABLED (Evidence Manifest active)'} | invariant={summary['date_shift_invariant']}")
        print(f"Med mapping      : mapped={summary['terminology_coverage']['mapped_medication_rows']:,} rows ({summary['terminology_coverage']['mapped_rxnorm_codes']} codes) | unmapped={summary['terminology_coverage']['unmapped_medication_rows']:,} rows ({summary['terminology_coverage']['unmapped_rxnorm_codes']} codes)")
        print("\nRow Reconciliation (Parent Source Rows):")
        for tbl, rec in summary["reconciliation"].items():
            ok = "OK" if rec["reconciled"] else "MISMATCH"
            print(
                f"  {tbl:14s} | in={rec['input_rows']:>9,} | ok={rec['accepted_rows']:>9,} | "
                f"dup={rec['deduplicated_rows']:>6,} | quar={rec['quarantined_rows']:>5,} | [{ok}]"
            )
        if summary["rule_breakdown"]:
            print("\nTerminal Dispositions:")
            for r in summary["rule_breakdown"]:
                print(f"  {r['source_file']:16s} | {r['disposition']:12s} | {r['rule_id']:28s} | {r['count']:>6,}")
        if summary["warnings"]:
            print("\nNon-Terminal Warnings:")
            for w in summary["warnings"]:
                print(f"  {w['source_file']:16s} | {w['rule_id']:28s} | {w['count']:>6,} | {w['action']}")

        eff_min = resolve_effective_min_cohort_size(snap_path, cfg.min_cohort_size)
        try:
            res = run_safe_cohort_query(snap_path, get_required_research_question(cfg.mappings_dir), min_cohort_size=eff_min)
            print(f"\nOfficial Research Question Answer: {res['patient_count']} distinct patients")
        except SuppressedCohortError:
            print("\nOfficial Research Question Answer: SUPPRESSED (disclosure policy)")
        return 0

    if args.command == "query-required":
        db_path = _resolve_db_arg(args.db, args.private_dir)
        eff_min = resolve_effective_min_cohort_size(db_path, args.min_cohort_size)
        try:
            res = run_safe_cohort_query(db_path, get_required_research_question(), min_cohort_size=eff_min)
            print(json.dumps(res, indent=2))
            return 0
        except SuppressedCohortError as exc:
            print(json.dumps({"status": "suppressed", "reason": "disclosure_policy", "min_cohort_size": exc.min_cohort_size}))
            return 1

    if args.command == "verify-oracle":
        db_path = _resolve_db_arg(args.db, args.private_dir)
        eff_min = resolve_effective_min_cohort_size(db_path, args.min_cohort_size)
        if args.data_dir:
            sec_path = Path(args.secret_path) if args.secret_path else (Path(args.private_dir) / "hmac_secret.key")
            parity = verify_raw_csv_oracle_parity(
                Path(args.data_dir), db_path, sec_path, mappings_dir=Path(args.mappings_dir)
            )
            oracle_count = int(parity["oracle_count"])
            sql_count = int(parity["sql_count"])
            match = bool(parity["count_match"] and parity["membership_match"])
            mode = "raw-csv+membership"
        else:
            oracle_count = compute_required_cohort_python_oracle(db_path)
            sql_count = _compute_internal_cohort_count(db_path, get_required_research_question(Path(args.mappings_dir)))
            match = oracle_count == sql_count
            mode = "curated-table"

        # BUG-05: Never reveal exact suppressed counts (< effective_min) on researcher-facing CLI!
        if oracle_count < eff_min or sql_count < eff_min:
            print(f"Python oracle = SUPPRESSED (< {eff_min}) | DuckDB SQL = SUPPRESSED (< {eff_min}) | match = {match} (mode={mode})")
        else:
            print(f"Python oracle = {oracle_count} | DuckDB SQL = {sql_count} | match = {match} (mode={mode})")
        return 0 if match else 1

    if args.command == "serve":
        import uvicorn

        db_path = _resolve_db_arg(args.db, args.private_dir)
        os.environ["CLINGUARD_DB_PATH"] = str(db_path)
        os.environ["CLINGUARD_PRIVATE_DIR"] = str(Path(args.private_dir))
        print("=== CLINGUARD API SERVER STARTING ===", flush=True)
        print(f"API Base URL     : http://{args.host}:{args.port}", flush=True)
        print(f"OpenAPI Docs     : http://{args.host}:{args.port}/docs", flush=True)
        print(f"Published DB     : {db_path.name} (read-only hardened)", flush=True)
        print(f"Live Log File    : {Path(args.private_dir) / 'logs' / 'clinguard.log'}", flush=True)
        print("Live request, 6-step query, validation-lab, and assistant traces will print below.", flush=True)
        uvicorn.run("clinguard.api:app", host=args.host, port=args.port, reload=False)
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
