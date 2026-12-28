"""
PII-safe profiling and DuckDB benchmark script for the official
coherent-clinical-data-csv folder.

Usage:
    python scripts/inspect_data.py --data-dir ./data/coherent-clinical-data-csv

Guarantees:
- Never prints patient names, addresses, SSNs, or raw patient IDs.
- Only emits schema, aggregate counts, format patterns, code/unit frequencies,
  and measured DuckDB ingestion timings.
"""

from __future__ import annotations

import argparse
import hashlib
import time
from pathlib import Path

import duckdb

EXPECTED_FILES = [
    "patients.csv",
    "conditions.csv",
    "medications.csv",
    "observations.csv",
]


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()[:16]


def main() -> None:
    parser = argparse.ArgumentParser(description="Inspect and benchmark clinical CSVs safely.")
    parser.add_argument("--data-dir", required=True, help="Path to coherent-clinical-data-csv")
    args = parser.parse_args()

    data_dir = Path(args.data_dir)
    if not data_dir.is_dir():
        raise SystemExit(f"ERROR: Directory not found: {data_dir}")

    print("=== 1. FILE MANIFEST ===")
    for name in EXPECTED_FILES:
        p = data_dir / name
        if not p.exists():
            raise SystemExit(f"ERROR: Missing expected file: {p}")
        size_mb = p.stat().st_size / (1024 * 1024)
        print(f"  {name:18s} | {size_mb:7.2f} MB | sha256:{sha256_file(p)}")

    con = duckdb.connect(":memory:")

    print("\n=== 2. DUCKDB INGESTION BENCHMARK (all_varchar=true) ===")
    total_start = time.perf_counter()
    for name in EXPECTED_FILES:
        table = name.replace(".csv", "")
        p = (data_dir / name).as_posix()
        t0 = time.perf_counter()
        con.execute(
            f"""
            CREATE TABLE raw_{table} AS
            SELECT * FROM read_csv('{p}', header=true, all_varchar=true, ignore_errors=false)
            """
        )
        dt = time.perf_counter() - t0
        row_count = con.execute(f"SELECT COUNT(*) FROM raw_{table}").fetchone()[0]
        cols = [r[0] for r in con.execute(f"DESCRIBE raw_{table}").fetchall()]
        print(f"  raw_{table:14s} | {row_count:>10,} rows | {dt:5.2f}s | {len(cols)} cols: {cols}")
    print(f"  TOTAL ingest time: {time.perf_counter() - total_start:.2f}s")

    print("\n=== 3. DUPLICATE ROWS & KEY BLANKS ===")
    for table, key_col in [
        ("patients", "Id"),
        ("conditions", "PATIENT"),
        ("medications", "PATIENT"),
        ("observations", "PATIENT"),
    ]:
        total = con.execute(f"SELECT COUNT(*) FROM raw_{table}").fetchone()[0]
        distinct = con.execute(
            f"SELECT COUNT(*) FROM (SELECT DISTINCT * FROM raw_{table})"
        ).fetchone()[0]
        blanks = con.execute(
            f"SELECT COUNT(*) FROM raw_{table} WHERE \"{key_col}\" IS NULL OR TRIM(\"{key_col}\") = ''"
        ).fetchone()[0]
        print(f"  {table:14s} | exact_dups={total - distinct:>8,} | blank_{key_col}={blanks:>6,}")

    # Distinct patient IDs in patients.csv vs duplicates
    p_total = con.execute("SELECT COUNT(*) FROM raw_patients").fetchone()[0]
    p_uniq = con.execute("SELECT COUNT(DISTINCT Id) FROM raw_patients").fetchone()[0]
    print(f"  patients Id    | unique={p_uniq:>8,} | duplicate_ids={p_total - p_uniq:>6,}")

    print("\n=== 4. ORPHAN PATIENT REFERENCES ===")
    for table in ["conditions", "medications", "observations"]:
        orphans = con.execute(
            f"""
            SELECT COUNT(*) FROM raw_{table} t
            LEFT JOIN (SELECT DISTINCT Id FROM raw_patients) p ON t.PATIENT = p.Id
            WHERE p.Id IS NULL
            """
        ).fetchone()[0]
        print(f"  {table:14s} | orphan_rows={orphans:>8,}")

    print("\n=== 5. DATE / TIMESTAMP FORMATS ===")
    for table, cols in [
        ("patients", ["BIRTHDATE", "DEATHDATE"]),
        ("conditions", ["START", "STOP"]),
        ("medications", ["START", "STOP"]),
        ("observations", ["DATE"]),
    ]:
        for col in cols:
            res = con.execute(
                f"""
                SELECT
                    COUNT(*) FILTER (WHERE "{col}" IS NULL OR TRIM("{col}") = '') AS nulls,
                    COUNT(*) FILTER (WHERE REGEXP_MATCHES(COALESCE("{col}", ''), '^[0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}}$')) AS date_only,
                    COUNT(*) FILTER (WHERE REGEXP_MATCHES(COALESCE("{col}", ''), '^[0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}}T')) AS iso_ts,
                    COUNT(*) FILTER (WHERE TRIM(COALESCE("{col}", '')) != ''
                        AND TRY_STRPTIME(LEFT("{col}", 10), '%Y-%m-%d') IS NULL) AS invalid_date
                FROM raw_{table}
                """
            ).fetchone()
            print(
                f"  {table}.{col:10s} | blank={res[0]:>9,} | date={res[1]:>9,} | ts={res[2]:>9,} | invalid={res[3]:>6,}"
            )

    print("\n=== 6. DIABETES (SNOMED 44054006) IN CONDITIONS ===")
    for row in con.execute(
        """
        SELECT CODE, DESCRIPTION, COUNT(*) AS n
        FROM raw_conditions
        WHERE CODE = '44054006' OR LOWER(DESCRIPTION) LIKE '%diabetes%'
        GROUP BY CODE, DESCRIPTION
        ORDER BY n DESC
        LIMIT 15
        """
    ).fetchall():
        print(f"  {row[0]:14s} | {row[2]:>6,} | {row[1]}")

    print("\n=== 7. METFORMIN IN MEDICATIONS ===")
    for row in con.execute(
        """
        SELECT CODE, DESCRIPTION, COUNT(*) AS n
        FROM raw_medications
        WHERE LOWER(DESCRIPTION) LIKE '%metformin%'
        GROUP BY CODE, DESCRIPTION
        ORDER BY n DESC
        """
    ).fetchall():
        print(f"  {row[0]:14s} | {row[2]:>7,} | {row[1]}")

    print("\n=== 8. HbA1c (LOINC 4548-4) IN OBSERVATIONS ===")
    for row in con.execute(
        """
        SELECT
            CODE,
            DESCRIPTION,
            UNITS,
            COUNT(*) AS n,
            COUNT(*) FILTER (WHERE TRY_CAST(VALUE AS DOUBLE) IS NULL) AS non_numeric,
            MIN(TRY_CAST(VALUE AS DOUBLE)) AS min_val,
            MAX(TRY_CAST(VALUE AS DOUBLE)) AS max_val
        FROM raw_observations
        WHERE CODE = '4548-4' OR LOWER(DESCRIPTION) LIKE '%hba1c%' OR LOWER(DESCRIPTION) LIKE '%a1c%'
        GROUP BY CODE, DESCRIPTION, UNITS
        ORDER BY n DESC
        """
    ).fetchall():
        print(
            f"  {row[0]:10s} | unit={str(row[2]):8s} | n={row[3]:>7,} | non_num={row[4]:>4} | min={row[5]} | max={row[6]} | {row[1]}"
        )


if __name__ == "__main__":
    main()
