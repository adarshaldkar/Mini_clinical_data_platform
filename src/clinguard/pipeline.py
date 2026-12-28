"""
ClinGuard DuckDB ETL Pipeline (v0.2.0 — HLD/LLD Compliant).

Architectural guarantees:
1. Physically separated in-memory raw staging vs. curated immutable DuckDB snapshot
   (zero raw CSV bytes or WAL remnants can ever persist in curated storage).
2. Versioned immutable snapshot publishing + atomic `current_snapshot.json` pointer
   (safe on Windows even while FastAPI holds a read-only connection to the previous snapshot).
3. Pre/post source SHA-256 verification (detects file tampering during ingestion).
4. Strict RFC-4180 quote-parity check (catastrophic unclosed quotes fail closed) +
   recoverable malformed CSV row capture via DuckDB `store_rejects=true` (zero raw `csv_line` stored).
5. Exact full-row deduplication (never collapses distinct events with different columns).
6. Strict ISO date & wall-clock timestamp validation extracting literal calendar day as written.
7. Verified RxNorm -> `medication_ingredients` one-to-many bridge (no substring guessing) +
   `first_exposure_uncertainty` tracking when an ingredient row has invalid/missing START or CODE.
8. Exact `DECIMAL(18, 6)` precision for numeric observations; strict controlled unit governance via `mappings/canonical_units.csv`.
9. Namespace-scoped HMAC-SHA256 pseudonyms with collision checks; zero empty-string hashing.
10. Reproducible Evidence Manifest (`reports/evidence_manifest.json`) + optional opt-in date shifting.
"""

from __future__ import annotations

import csv
import hashlib
import json
import os
import re
import shutil
import tempfile
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import duckdb
import pandas as pd

from clinguard.config import (
    DATE_SHIFT_MAX_DAYS,
    NORMALIZATION_POLICY_VERSION,
    PIPELINE_VERSION,
    PRIVACY_POLICY_VERSION,
    TERMINOLOGY_VERSION,
    PipelineConfig,
    load_research_question,
)
from clinguard.logging_config import get_logger
from clinguard.normalize import (
    compute_mapping_checksums,
    load_ingredient_map,
    load_unit_rules,
    parse_lossless_decimal,
)
from clinguard.privacy import (
    deterministic_date_shift_days,
    load_or_create_secret,
    pseudonymize_batch_checked,
    pseudonymize_id,
    sanitize_row_token,
)

EXPECTED_FILES = {
    "patients": "patients.csv",
    "conditions": "conditions.csv",
    "medications": "medications.csv",
    "observations": "observations.csv",
}

log = get_logger("clinguard.pipeline")

REQUIRED_COLUMNS = {
    "patients": {"Id", "BIRTHDATE"},
    "conditions": {"START", "PATIENT", "CODE"},
    "medications": {"START", "PATIENT", "CODE"},
    "observations": {"DATE", "PATIENT", "CODE", "VALUE", "UNITS"},
}

# Strict ISO calendar date OR full ISO timestamp with valid HH(00..23), MM(00..59), SS(00..59), offset(00..14:00)
# Year range 1850..2150 matches Python normalize.parse_literal_calendar_date() identically (BUG-10).
STRICT_ISO_REGEX = (
    r"^(18[5-9][0-9]|19[0-9]{2}|20[0-9]{2}|21[0-4][0-9]|2150)-"
    r"(0[1-9]|1[0-2])-(0[1-9]|[12][0-9]|3[01])"
    r"($|T([01][0-9]|2[0-3]):[0-5][0-9](:[0-5][0-9](\.[0-9]{1,9})?)?"
    r"(Z|[+-](0[0-9]|1[0-3]):?[0-5][0-9]|[+-]14:?00)$)"
)

# Lossless finite decimal fitting DECIMAL(18, 6) without rounding (supports simple scientific notation handled in Python fallback if needed)
STRICT_DECIMAL_REGEX = r"^[+-]?(\d{1,12}(\.\d{1,6})?|\.\d{1,6})$"


def _fingerprint_and_check_quotes(path: Path) -> tuple[str, int]:
    """
    Single-pass streaming SHA-256 + RFC-4180 quote-parity check.
    Odd number of double quotes across a CSV means an unclosed quote that destroys
    logical record boundaries (I11 -> fail closed).
    """
    h = hashlib.sha256()
    quote_count = 0
    size_bytes = 0
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
            quote_count += chunk.count(b'"')
            size_bytes += len(chunk)
    if quote_count % 2 != 0:
        raise ValueError(f"Unclosed quote detected in {path.name}; CSV record boundaries unreliable.")
    return h.hexdigest(), size_bytes


def _preflight_csv_header_and_count(path: Path, table: str) -> tuple[list[str], int]:
    """
    Validate non-empty file, full-file UTF-8 encoding/BOM, duplicate headers, mandatory columns,
    and compute an INDEPENDENT logical CSV record count (BUG-07) using Python's RFC-4180 csv.reader.
    """
    try:
        with path.open("r", encoding="utf-8-sig", newline="") as f:
            reader = csv.reader(f)
            try:
                header = next(reader)
            except StopIteration as exc:
                raise ValueError(f"Empty CSV file with no header: {path.name}") from exc
            independent_rows = 0
            for row in reader:
                if row and any(cell != "" for cell in row):
                    independent_rows += 1
    except UnicodeDecodeError as exc:
        raise ValueError(f"Invalid UTF-8 encoding in {path.name}") from exc

    cleaned = [h.strip() for h in header]
    if not cleaned or all(h == "" for h in cleaned):
        raise ValueError(f"Empty header row in {path.name}")
    if len(set(cleaned)) != len(cleaned):
        raise ValueError(f"Duplicate header columns detected in {path.name}")
    missing = REQUIRED_COLUMNS[table] - set(cleaned)
    if missing:
        raise ValueError(f"File {path.name} missing required columns: {sorted(missing)}")
    return cleaned, independent_rows


def _validate_data_dir(data_dir: Path) -> dict[str, Path]:
    if not data_dir.is_dir():
        raise FileNotFoundError(f"Data directory not found: {data_dir}")
    paths: dict[str, Path] = {}
    for table, filename in EXPECTED_FILES.items():
        p = data_dir / filename
        if not p.exists() or not p.is_file():
            raise FileNotFoundError(f"Missing required CSV file: {filename}")
        paths[table] = p
    return paths


def _sql_col_or_empty(cols: set[str], name: str, alias: str = "s") -> str:
    if name in cols:
        return f'TRIM(COALESCE({alias}."{name}", \'\'))'
    return "''"


_SQL_OPERATORS = {">": ">", ">=": ">=", "<": "<", "<=": "<=", "=": "="}


def _temporal_clause(rule: str, obs_col: str, first_col: str) -> str:
    if rule == "lab_after_first_drug":
        return f"AND {obs_col} > {first_col}"
    if rule == "lab_on_or_after_first_drug":
        return f"AND {obs_col} >= {first_col}"
    return ""


def _compute_required_cohort_keys_sql(
    con: duckdb.DuckDBPyConnection, rq: dict[str, object], prefix: str = "curated."
) -> set[str]:
    """
    Qualifying patient_key set for the configured research question (mappings/research_question.json),
    using the preserved pre-shift completed age (invariant under any per-patient date shift).
    All clinical constants are bound parameters; operator/temporal text comes from fixed allowlists.
    """
    op = _SQL_OPERATORS[str(rq["lab_operator"])]
    temporal = _temporal_clause(str(rq["temporal_rule"]), "o.observed_date", "e.first_date")
    rows = con.execute(
        f"""
        WITH first_med AS (
            SELECT
                m.patient_key,
                MIN(m.start_date) AS first_date,
                ARG_MIN(m.age_at_start_years, m.start_date) AS age_at_first_drug
            FROM {prefix}medications m
            JOIN {prefix}medication_ingredients mi ON mi.medication_key = m.event_key
            WHERE mi.ingredient_name = ?
            GROUP BY m.patient_key
        ),
        eligible AS (
            SELECT p.patient_key, f.first_date
            FROM {prefix}patients p
            JOIN first_med f USING (patient_key)
            WHERE f.age_at_first_drug >= ?
              AND NOT EXISTS (
                  SELECT 1 FROM {prefix}first_exposure_uncertainty u
                  WHERE u.patient_key = p.patient_key AND u.ingredient_name IN (?, '*')
              )
              AND EXISTS (
                  SELECT 1 FROM {prefix}conditions c
                  WHERE c.patient_key = p.patient_key AND c.snomed_code = ?
              )
        )
        SELECT e.patient_key
        FROM eligible e
        WHERE EXISTS (
            SELECT 1
            FROM {prefix}observations o
            WHERE o.patient_key = e.patient_key
              AND o.loinc_code = ?
              AND o.canonical_unit = ?
              AND o.value_kind = 'numeric'
              AND o.numeric_value {op} CAST(? AS DECIMAL(18, 6))
              {temporal}
        )
        """,
        [
            rq["ingredient"],
            int(rq["minimum_age_at_first_medication"]),
            rq["ingredient"],
            rq["diagnosis_code"],
            rq["lab_code"],
            rq["lab_unit"],
            rq["lab_threshold"],
        ],
    ).fetchall()
    return {r[0] for r in rows}


def _compute_unshifted_cohort_keys(con: duckdb.DuckDBPyConnection, rq: dict[str, object]) -> set[str]:
    """Same question evaluated on UNSHIFTED staging data (completed age from original dates)."""
    op = _SQL_OPERATORS[str(rq["lab_operator"])]
    temporal = _temporal_clause(str(rq["temporal_rule"]), "o.obs_date_parsed", "e.first_date")
    rows = con.execute(
        f"""
        WITH first_med AS (
            SELECT m.patient_key, MIN(m.start_date_parsed) AS first_date
            FROM _m_disp m
            JOIN _verified_med_map vm ON m.rxnorm_code = vm.rxnorm_code
            WHERE m.d[1] = 'ACCEPTED' AND vm.ingredient_name = ?
            GROUP BY m.patient_key
        ),
        eligible AS (
            SELECT pm.patient_key, f.first_date
            FROM _p_surviving p
            JOIN _patient_map pm ON p.raw_id = pm.raw_id
            JOIN first_med f ON f.patient_key = pm.patient_key
            WHERE p.id_cnt = 1
              AND (
                  EXTRACT(YEAR FROM f.first_date) - EXTRACT(YEAR FROM p.birth_date_parsed)
                  - CASE
                      WHEN (EXTRACT(MONTH FROM f.first_date)*100 + EXTRACT(DAY FROM f.first_date))
                         < (EXTRACT(MONTH FROM p.birth_date_parsed)*100 + EXTRACT(DAY FROM p.birth_date_parsed))
                      THEN 1 ELSE 0
                    END
              ) >= ?
              AND NOT EXISTS (
                  SELECT 1 FROM _first_exposure_uncertainty u
                  WHERE u.patient_key = pm.patient_key AND u.ingredient_name IN (?, '*')
              )
              AND EXISTS (
                  SELECT 1 FROM _c_disp c
                  WHERE c.patient_key = pm.patient_key AND c.d[1] = 'ACCEPTED' AND c.snomed_code = ?
              )
        )
        SELECT e.patient_key FROM eligible e
        WHERE EXISTS (
            SELECT 1 FROM _o_disp o
            WHERE o.patient_key = e.patient_key
              AND o.d[1] = 'ACCEPTED'
              AND o.loinc_code = ?
              AND o.normalized_unit = ?
              AND o.value_kind = 'numeric'
              AND o.normalized_dec {op} CAST(? AS DECIMAL(18, 6))
              {temporal}
        )
        """,
        [
            rq["ingredient"],
            int(rq["minimum_age_at_first_medication"]),
            rq["ingredient"],
            rq["diagnosis_code"],
            rq["lab_code"],
            rq["lab_unit"],
            rq["lab_threshold"],
        ],
    ).fetchall()
    return {r[0] for r in rows}


def resolve_published_snapshot(private_dir: Path) -> Path | None:
    """Read the atomic pointer file to locate the currently published immutable snapshot (portable relative or absolute)."""
    pointer_path = private_dir / "current_snapshot.json"
    if not pointer_path.exists():
        return None
    data = json.loads(pointer_path.read_text(encoding="utf-8"))
    raw = Path(data["snapshot_path"])
    snap = raw if raw.is_absolute() else (private_dir / raw)
    return snap if snap.exists() else None


_LOCK_STALE_SECONDS = 2 * 60 * 60


def _acquire_build_lock(private_dir: Path) -> Path:
    """Single-writer guard (I15): refuse concurrent builds; recover from stale locks older than 2h."""
    private_dir.mkdir(parents=True, exist_ok=True)
    lock_path = private_dir / ".build.lock"
    for _ in range(2):
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            try:
                age = time.time() - lock_path.stat().st_mtime
            except FileNotFoundError:
                continue
            if age > _LOCK_STALE_SECONDS:
                lock_path.unlink(missing_ok=True)
                continue
            raise RuntimeError("Another ClinGuard build is already running (lock file present).") from None
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(f"pid={os.getpid()} started={datetime.now(timezone.utc).isoformat()}\n")
        return lock_path
    raise RuntimeError("Could not acquire ClinGuard build lock.")


def run_pipeline(config: PipelineConfig) -> dict[str, Any]:
    """Run one build at a time (single writer); always release the lock, even on failure."""
    lock_path = _acquire_build_lock(config.private_dir)
    log.info("[LOCK] Acquired single-writer build lock")
    try:
        return _run_pipeline_locked(config)
    finally:
        lock_path.unlink(missing_ok=True)
        log.info("[LOCK] Released single-writer build lock")


def _run_pipeline_locked(config: PipelineConfig) -> dict[str, Any]:
    """Execute the full ClinGuard pipeline with physically separated staging & versioned snapshot publish."""
    t_start = time.perf_counter()
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "_" + uuid.uuid4().hex[:8]
    log.info(
        "[STAGE 0/7 PREFLIGHT] Starting pipeline run_id=%s | date_shift=%s | min_cohort_size=%d",
        run_id,
        config.date_shift,
        config.min_cohort_size,
    )
    paths = _validate_data_dir(config.data_dir)
    secret = load_or_create_secret(config.resolved_secret_path)
    ingredient_map = load_ingredient_map(config.mappings_dir)
    unit_rules = load_unit_rules(config.mappings_dir)
    rq = load_research_question(config.mappings_dir)
    mapping_checksums = compute_mapping_checksums(config.mappings_dir)
    log.info(
        "[STAGE 0/7 PREFLIGHT] Loaded mappings: %d RxNorm codes, %d controlled LOINC codes, question=%s",
        len(ingredient_map),
        len(unit_rules),
        rq["name"],
    )

    # ------------------------------------------------------------------
    # STAGE 0: Preflight headers, full-file UTF-8, independent CSV row count, SHA-256, quote parity
    # ------------------------------------------------------------------
    file_manifests: dict[str, dict[str, Any]] = {}
    table_headers: dict[str, list[str]] = {}
    independent_counts: dict[str, int] = {}
    for table, path in paths.items():
        sha_full, size_bytes = _fingerprint_and_check_quotes(path)
        headers, ind_rows = _preflight_csv_header_and_count(path, table)
        table_headers[table] = headers
        independent_counts[table] = ind_rows
        file_manifests[table] = {
            "file": path.name,
            "size_mb": round(size_bytes / (1024 * 1024), 2),
            "sha256": sha_full,
            "sha256_prefix": sha_full[:16],
            "columns_present": len(headers),
            "independent_csv_rows": ind_rows,
        }
        log.info(
            "[STAGE 0/7 PREFLIGHT] Verified %s | size=%.2fMB | cols=%d | csv_rows=%d | sha256=%s",
            path.name,
            file_manifests[table]["size_mb"],
            len(headers),
            ind_rows,
            sha_full[:12],
        )

    # Determine output snapshot location
    if config.db_path is not None:
        target_db = config.db_path
        target_db.parent.mkdir(parents=True, exist_ok=True)
    else:
        config.resolved_snapshots_dir.mkdir(parents=True, exist_ok=True)
        target_db = config.resolved_snapshots_dir / f"clinguard_{run_id}.duckdb"

    # I12: fail safely (before creating any file) when free disk space is clearly insufficient
    total_source_bytes = sum(p.stat().st_size for p in paths.values())
    free_bytes = shutil.disk_usage(target_db.parent).free
    if free_bytes < max(3 * total_source_bytes, 1):
        raise OSError("Insufficient free disk space for a safe ClinGuard build.")
    log.info(
        "[STAGE 0/7 PREFLIGHT] Disk check OK | source=%.2fMB | free=%.2fGB",
        total_source_bytes / (1024 * 1024),
        free_bytes / (1024 ** 3),
    )

    fd, tmp_curated_name = tempfile.mkstemp(prefix="clinguard_cur_", suffix=".duckdb", dir=str(target_db.parent))
    os.close(fd)
    tmp_curated_path = Path(tmp_curated_name)
    tmp_curated_path.unlink(missing_ok=True)

    # Physically separate in-memory staging DB (never writes raw CSV text to curated file!)
    stage_con = duckdb.connect(":memory:")
    timings: dict[str, float] = {}
    warnings_summary: list[dict[str, Any]] = []
    dispositions_buffer: list[tuple[str, str, str, str, str, str]] = []

    def _add_dispositions(
        table: str,
        ordinals: list[int],
        stage: str,
        disposition: str,
        rule_id: str,
        reason: str,
    ) -> int:
        if not ordinals:
            return 0
        fname = EXPECTED_FILES[table]
        fsha = file_manifests[table]["sha256"]
        # BUG-07: Namespace token by stage ('ingest' line vs 'normalize' ordinal) so tokens never collide!
        token_scope = f"{fsha}:{stage}"
        for ord_num in ordinals:
            dispositions_buffer.append(
                (fname, sanitize_row_token(secret, token_scope, int(ord_num)), stage, disposition, rule_id, reason)
            )
        return len(ordinals)

    try:
        # ------------------------------------------------------------------
        # STAGE 1: Raw CSV ingestion in isolated in-memory staging + reject capture
        # ------------------------------------------------------------------
        t0 = time.perf_counter()
        csv_reject_counts: dict[str, int] = {}
        def _ingest_via_strict_python_rfc4180(tbl: str, csv_path: Path, hdrs: list[str]) -> list[int]:
            """Strict RFC-4180 loader preserving exact 1-based logical record identity for accepted and rejected rows."""
            good_rows: list[tuple[Any, ...]] = []
            bad_ordinals: list[int] = []
            exp_len = len(hdrs)
            with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
                rdr = csv.reader(f)
                next(rdr, None)  # skip verified header
                ordinal = 0
                for row in rdr:
                    if not row or not any(cell != "" for cell in row):
                        continue
                    ordinal += 1
                    if len(row) != exp_len:
                        bad_ordinals.append(ordinal)
                    else:
                        good_rows.append((ordinal, *row))
            df_cols = ["logical_ordinal", *hdrs]
            fb_df = pd.DataFrame(good_rows, columns=df_cols) if good_rows else pd.DataFrame(columns=df_cols)
            for col in hdrs:
                fb_df[col] = fb_df[col].astype(str)
            stage_con.execute(f"DROP TABLE IF EXISTS stg_{tbl}")
            stage_con.execute(f"CREATE TABLE stg_{tbl} AS SELECT * FROM fb_df")
            return bad_ordinals

        for table, path in paths.items():
            posix_sql = path.as_posix().replace("'", "''")
            rej_tbl = f"csv_rej_{table}"
            scn_tbl = f"csv_scn_{table}"
            headers = table_headers[table]
            cols_struct = ", ".join(
                f"'{col.replace(chr(39), chr(39)*2)}': 'VARCHAR'" for col in headers
            )
            used_python_fallback = False
            try:
                stage_con.execute(
                    f"""
                    CREATE TABLE stg_{table} AS
                    SELECT
                        ROW_NUMBER() OVER () AS logical_ordinal,
                        *
                    FROM read_csv(
                        '{posix_sql}',
                        columns={{{cols_struct}}},
                        auto_detect=false,
                        delim=',',
                        quote='"',
                        escape='"',
                        header=true,
                        strict_mode=true,
                        ignore_errors=true,
                        store_rejects=true,
                        rejects_table='{rej_tbl}',
                        rejects_scan='{scn_tbl}',
                        max_line_size=10485760
                    )
                    """
                )
            except duckdb.InvalidInputException:
                # Mixed CRLF/LF line endings can trip DuckDB's strict CSV state machine;
                # fall back to strict RFC-4180 Python csv.reader preserving true logical record identity!
                used_python_fallback = True
                rej_lines = _ingest_via_strict_python_rfc4180(table, path, headers)

            if not used_python_fallback:
                # Normalize any UTF-8 BOM prefix on first header column
                raw_cols = [r[0] for r in stage_con.execute(f"DESCRIBE stg_{table}").fetchall()]
                for col in raw_cols:
                    if col.startswith("\ufeff"):
                        stage_con.execute(f'ALTER TABLE stg_{table} RENAME COLUMN "{col}" TO "{col.lstrip(chr(0xFEFF))}"')

                rej_lines = [
                    int(r[0])
                    for r in stage_con.execute(f"SELECT DISTINCT line FROM {rej_tbl} ORDER BY line").fetchall()
                ]
                loaded_check = int(stage_con.execute(f"SELECT COUNT(*) FROM stg_{table}").fetchone()[0])
                # Issue 5 (Data Integrity): If DuckDB parser count + rejects does NOT exactly match
                # the independent RFC-4180 record count, NEVER fabricate synthetic row indices!
                # Switch to the strict Python RFC-4180 loader so every logical record has exact provenance.
                if loaded_check + len(rej_lines) != independent_counts[table]:
                    log.warning(
                        "[STAGE 1/7 INGEST] DuckDB parser count (%d+%d) != independent RFC-4180 count (%d) on %s — switching to strict Python RFC-4180 lineage loader",
                        loaded_check,
                        len(rej_lines),
                        independent_counts[table],
                        path.name,
                    )
                    used_python_fallback = True
                    rej_lines = _ingest_via_strict_python_rfc4180(table, path, headers)

            csv_reject_counts[table] = _add_dispositions(
                table,
                rej_lines,
                "ingest",
                "QUARANTINED",
                "MALFORMED_ROW",
                "Recoverable malformed CSV row (column count or parse error)",
            )
            loaded_rows = int(stage_con.execute(f"SELECT COUNT(*) FROM stg_{table}").fetchone()[0])
            parser_total = loaded_rows + len(rej_lines)
            ind_total = independent_counts[table]
            if parser_total != ind_total:
                raise RuntimeError(
                    f"Exact CSV row-level lineage mismatch on {path.name}: parsed+rejected={parser_total} != independent={ind_total}. Aborting publication."
                )
            file_manifests[table]["input_rows"] = ind_total
            log.info(
                "[STAGE 1/7 INGEST] Loaded %s into :memory: | parsed=%d | parser_rejects=%d | fallback=%s",
                path.name,
                loaded_rows,
                len(rej_lines),
                used_python_fallback,
            )
        timings["ingest_seconds"] = round(time.perf_counter() - t0, 3)
        log.info("[STAGE 1/7 INGEST] Complete in %.3fs", timings["ingest_seconds"])

        # ------------------------------------------------------------------
        # STAGE 2: Patients validation, exact full-row dedup, conflict quarantine
        # ------------------------------------------------------------------
        t1 = time.perf_counter()
        p_cols = {r[0] for r in stage_con.execute("DESCRIBE stg_patients").fetchall()} - {"logical_ordinal"}
        p_full_cols_sql = ", ".join([f'COALESCE("{c}", \'\')' for c in sorted(p_cols)])

        stage_con.execute(
            f"""
            CREATE TABLE _p_eval AS
            SELECT
                s.logical_ordinal,
                {_sql_col_or_empty(p_cols, 'Id')} AS raw_id,
                {_sql_col_or_empty(p_cols, 'FIRST')} AS raw_first,
                {_sql_col_or_empty(p_cols, 'LAST')} AS raw_last,
                {_sql_col_or_empty(p_cols, 'ADDRESS')} AS raw_address,
                {_sql_col_or_empty(p_cols, 'SSN')} AS raw_ssn,
                {_sql_col_or_empty(p_cols, 'DRIVERS')} AS raw_drivers,
                {_sql_col_or_empty(p_cols, 'PASSPORT')} AS raw_passport,
                {_sql_col_or_empty(p_cols, 'BIRTHDATE')} AS raw_birth,
                {_sql_col_or_empty(p_cols, 'DEATHDATE')} AS raw_death,
                {_sql_col_or_empty(p_cols, 'GENDER')} AS gender,
                {_sql_col_or_empty(p_cols, 'RACE')} AS race,
                {_sql_col_or_empty(p_cols, 'ETHNICITY')} AS ethnicity,
                {_sql_col_or_empty(p_cols, 'MARITAL')} AS marital,
                CASE WHEN REGEXP_MATCHES({_sql_col_or_empty(p_cols, 'BIRTHDATE')}, '{STRICT_ISO_REGEX}')
                     THEN TRY_CAST(TRY_STRPTIME(LEFT({_sql_col_or_empty(p_cols, 'BIRTHDATE')}, 10), '%Y-%m-%d') AS DATE)
                     ELSE NULL END AS birth_date_parsed,
                CASE WHEN {_sql_col_or_empty(p_cols, 'DEATHDATE')} = '' THEN NULL
                     WHEN REGEXP_MATCHES({_sql_col_or_empty(p_cols, 'DEATHDATE')}, '{STRICT_ISO_REGEX}')
                     THEN TRY_CAST(TRY_STRPTIME(LEFT({_sql_col_or_empty(p_cols, 'DEATHDATE')}, 10), '%Y-%m-%d') AS DATE)
                     ELSE NULL END AS death_date_parsed,
                ROW_NUMBER() OVER (PARTITION BY {p_full_cols_sql} ORDER BY s.logical_ordinal) AS dup_rank
            FROM stg_patients s
            """
        )
        stage_con.execute(
            """
            CREATE TABLE _p_disp AS
            SELECT
                *,
                CASE
                    WHEN raw_id = '' THEN ('QUARANTINED', 'MISSING_PATIENT_ID', 'Blank patient Id')
                    WHEN raw_birth = '' OR birth_date_parsed IS NULL THEN ('QUARANTINED', 'INVALID_REQUIRED_DATE', 'Missing or invalid BIRTHDATE')
                    WHEN raw_death != '' AND death_date_parsed IS NULL THEN ('QUARANTINED', 'INVALID_DATE', 'Unparseable or impossible DEATHDATE')
                    WHEN death_date_parsed IS NOT NULL AND death_date_parsed < birth_date_parsed THEN ('QUARANTINED', 'INVALID_DEATH_BEFORE_BIRTH', 'DEATHDATE precedes BIRTHDATE')
                    WHEN dup_rank > 1 THEN ('DEDUPLICATED', 'EXACT_DUPLICATE', 'Exact duplicate patient row removed')
                    ELSE ('ACCEPTED', 'OK', 'Accepted')
                END AS d
            FROM _p_eval
            """
        )
        for disp, rule_id, reason in [
            ("QUARANTINED", "MISSING_PATIENT_ID", "Blank patient Id"),
            ("QUARANTINED", "INVALID_REQUIRED_DATE", "Missing or invalid BIRTHDATE"),
            ("QUARANTINED", "INVALID_DATE", "Unparseable or impossible DEATHDATE"),
            ("QUARANTINED", "INVALID_DEATH_BEFORE_BIRTH", "DEATHDATE precedes BIRTHDATE"),
            ("DEDUPLICATED", "EXACT_DUPLICATE", "Exact duplicate patient row removed"),
        ]:
            ords = [
                r[0]
                for r in stage_con.execute(
                    "SELECT logical_ordinal FROM _p_disp WHERE d[1]=? AND d[2]=? AND d[3]=?",
                    [disp, rule_id, reason],
                ).fetchall()
            ]
            _add_dispositions("patients", ords, "normalize", disp, rule_id, reason)

        # Conflicting duplicate patient IDs (same Id, different rows surviving exact dedup -> quarantine ALL of them!)
        stage_con.execute(
            """
            CREATE TABLE _p_surviving AS
            SELECT *, COUNT(*) OVER (PARTITION BY raw_id) AS id_cnt
            FROM _p_disp
            WHERE d[1] = 'ACCEPTED'
            """
        )
        conflict_ords = [
            r[0] for r in stage_con.execute("SELECT logical_ordinal FROM _p_surviving WHERE id_cnt > 1").fetchall()
        ]
        _add_dispositions(
            "patients",
            conflict_ords,
            "normalize",
            "QUARANTINED",
            "CONFLICTING_DUPLICATE_ID",
            "Conflicting patient rows for same Id (entire conflict group quarantined)",
        )

        # Build collision-checked HMAC patient map + stable internal PII replacement tokens (blanks -> NULL!)
        accepted_p_rows = stage_con.execute(
            """
            SELECT raw_id, raw_first, raw_last, raw_address, raw_ssn, raw_drivers, raw_passport
            FROM _p_surviving WHERE id_cnt = 1
            """
        ).fetchall()
        accepted_raw_ids = [r[0] for r in accepted_p_rows]
        p_token_map = pseudonymize_batch_checked(secret, "patient", accepted_raw_ids, prefix="P_", length=32)
        stage_con.execute(
            """
            CREATE TABLE _patient_map (
                raw_id VARCHAR PRIMARY KEY,
                patient_key VARCHAR,
                shift_days INTEGER,
                first_name_token VARCHAR,
                last_name_token VARCHAR,
                address_token VARCHAR,
                ssn_token VARCHAR,
                drivers_token VARCHAR,
                passport_token VARCHAR
            )
            """
        )
        if p_token_map:
            _p_df = pd.DataFrame(
                [
                    (
                        rid,
                        p_token_map[rid],
                        deterministic_date_shift_days(secret, rid, max_days=DATE_SHIFT_MAX_DAYS) if config.date_shift else 0,
                        pseudonymize_id(secret, "first_name", rf, prefix="FN_", length=16),
                        pseudonymize_id(secret, "last_name", rl, prefix="LN_", length=16),
                        pseudonymize_id(secret, "address", ra, prefix="A_", length=16),
                        pseudonymize_id(secret, "ssn", rs, prefix="S_", length=16),
                        pseudonymize_id(secret, "drivers", rd, prefix="DL_", length=16),
                        pseudonymize_id(secret, "passport", rp, prefix="PS_", length=16),
                    )
                    for (rid, rf, rl, ra, rs, rd, rp) in accepted_p_rows
                ],
                columns=[
                    "raw_id", "patient_key", "shift_days",
                    "first_name_token", "last_name_token", "address_token",
                    "ssn_token", "drivers_token", "passport_token",
                ],
            )
            stage_con.execute("INSERT INTO _patient_map SELECT * FROM _p_df")
        log.info(
            "[STAGE 2/7 PATIENTS] Validated & pseudonymized | accepted=%d | conflict_rows=%d | date_shift=%s",
            len(accepted_raw_ids),
            len(conflict_ords),
            config.date_shift,
        )

        # ------------------------------------------------------------------
        # STAGE 3: Conditions validation, exact full-row dedup
        # ------------------------------------------------------------------
        c_cols = {r[0] for r in stage_con.execute("DESCRIBE stg_conditions").fetchall()} - {"logical_ordinal"}
        c_full_cols_sql = ", ".join([f'COALESCE("{c}", \'\')' for c in sorted(c_cols)])

        stage_con.execute(
            f"""
            CREATE TABLE _c_eval AS
            SELECT
                s.logical_ordinal,
                {_sql_col_or_empty(c_cols, 'PATIENT')} AS raw_patient,
                {_sql_col_or_empty(c_cols, 'ENCOUNTER')} AS raw_encounter,
                {_sql_col_or_empty(c_cols, 'CODE')} AS snomed_code,
                {_sql_col_or_empty(c_cols, 'START')} AS raw_start,
                {_sql_col_or_empty(c_cols, 'STOP')} AS raw_stop,
                CASE WHEN REGEXP_MATCHES({_sql_col_or_empty(c_cols, 'START')}, '{STRICT_ISO_REGEX}')
                     THEN TRY_CAST(TRY_STRPTIME(LEFT({_sql_col_or_empty(c_cols, 'START')}, 10), '%Y-%m-%d') AS DATE)
                     ELSE NULL END AS start_date_parsed,
                CASE WHEN {_sql_col_or_empty(c_cols, 'STOP')} = '' THEN NULL
                     WHEN REGEXP_MATCHES({_sql_col_or_empty(c_cols, 'STOP')}, '{STRICT_ISO_REGEX}')
                     THEN TRY_CAST(TRY_STRPTIME(LEFT({_sql_col_or_empty(c_cols, 'STOP')}, 10), '%Y-%m-%d') AS DATE)
                     ELSE NULL END AS stop_date_parsed,
                pm.patient_key,
                pm.shift_days,
                p_ok.birth_date_parsed AS patient_birth_date,
                ROW_NUMBER() OVER (PARTITION BY {c_full_cols_sql} ORDER BY s.logical_ordinal) AS dup_rank
            FROM stg_conditions s
            LEFT JOIN _patient_map pm ON {_sql_col_or_empty(c_cols, 'PATIENT')} = pm.raw_id
            LEFT JOIN _p_surviving p_ok ON {_sql_col_or_empty(c_cols, 'PATIENT')} = p_ok.raw_id AND p_ok.id_cnt = 1
            """
        )
        stage_con.execute(
            """
            CREATE TABLE _c_disp AS
            SELECT
                *,
                CASE
                    WHEN raw_patient = '' THEN ('QUARANTINED', 'MISSING_PATIENT_ID', 'Blank PATIENT in conditions')
                    WHEN patient_key IS NULL THEN ('QUARANTINED', 'UNKNOWN_OR_INVALID_PATIENT', 'PATIENT not in valid patients roster')
                    WHEN snomed_code = '' THEN ('QUARANTINED', 'MISSING_CODE', 'Blank SNOMED CODE in conditions')
                    WHEN raw_start = '' OR start_date_parsed IS NULL THEN ('QUARANTINED', 'INVALID_REQUIRED_DATE', 'Missing or invalid condition START date')
                    WHEN start_date_parsed < patient_birth_date THEN ('QUARANTINED', 'EVENT_BEFORE_BIRTH', 'Condition START precedes patient BIRTHDATE')
                    WHEN dup_rank > 1 THEN ('DEDUPLICATED', 'EXACT_DUPLICATE', 'Exact duplicate condition row removed')
                    ELSE ('ACCEPTED', 'OK', 'Accepted')
                END AS d,
                CASE
                    WHEN raw_stop != '' AND stop_date_parsed IS NULL THEN 'INVALID_OPTIONAL_STOP'
                    WHEN stop_date_parsed IS NOT NULL AND start_date_parsed IS NOT NULL AND stop_date_parsed < start_date_parsed THEN 'STOP_BEFORE_START'
                    ELSE NULL
                END AS stop_warning
            FROM _c_eval
            """
        )
        for disp, rule_id, reason in [
            ("QUARANTINED", "MISSING_PATIENT_ID", "Blank PATIENT in conditions"),
            ("QUARANTINED", "UNKNOWN_OR_INVALID_PATIENT", "PATIENT not in valid patients roster"),
            ("QUARANTINED", "MISSING_CODE", "Blank SNOMED CODE in conditions"),
            ("QUARANTINED", "INVALID_REQUIRED_DATE", "Missing or invalid condition START date"),
            ("QUARANTINED", "EVENT_BEFORE_BIRTH", "Condition START precedes patient BIRTHDATE"),
            ("DEDUPLICATED", "EXACT_DUPLICATE", "Exact duplicate condition row removed"),
        ]:
            ords = [
                r[0]
                for r in stage_con.execute(
                    "SELECT logical_ordinal FROM _c_disp WHERE d[1]=? AND d[2]=? AND d[3]=?",
                    [disp, rule_id, reason],
                ).fetchall()
            ]
            _add_dispositions("conditions", ords, "normalize", disp, rule_id, reason)
        c_acc = int(stage_con.execute("SELECT COUNT(*) FROM _c_disp WHERE d[1]='ACCEPTED'").fetchone()[0])
        log.info("[STAGE 3/7 CONDITIONS] Validated | accepted=%d", c_acc)

        # ------------------------------------------------------------------
        # STAGE 4: Medications validation, exact full-row dedup, verified bridge, uncertainty
        # ------------------------------------------------------------------
        m_cols = {r[0] for r in stage_con.execute("DESCRIBE stg_medications").fetchall()} - {"logical_ordinal"}
        m_full_cols_sql = ", ".join([f'COALESCE("{c}", \'\')' for c in sorted(m_cols)])

        # Load verified RxNorm ingredient bridge table into staging
        stage_con.execute(
            """
            CREATE TABLE _verified_med_map (
                rxnorm_code VARCHAR,
                ingredient_code VARCHAR,
                ingredient_name VARCHAR,
                expected_keyword VARCHAR
            )
            """
        )
        med_map_rows = []
        for code, ings in ingredient_map.items():
            for ing in ings:
                med_map_rows.append((code, ing["ingredient_code"], ing["ingredient_name"], ing["expected_keyword"]))
        if med_map_rows:
            stage_con.executemany("INSERT INTO _verified_med_map VALUES (?, ?, ?, ?)", med_map_rows)

        stage_con.execute(
            """
            CREATE TABLE _verified_med_codes AS
            SELECT
                rxnorm_code,
                LIST(DISTINCT expected_keyword) AS expected_keywords
            FROM _verified_med_map
            GROUP BY rxnorm_code
            """
        )

        stage_con.execute(
            f"""
            CREATE TABLE _m_eval AS
            SELECT
                s.logical_ordinal,
                {_sql_col_or_empty(m_cols, 'PATIENT')} AS raw_patient,
                {_sql_col_or_empty(m_cols, 'ENCOUNTER')} AS raw_encounter,
                {_sql_col_or_empty(m_cols, 'PAYER')} AS raw_payer,
                {_sql_col_or_empty(m_cols, 'CODE')} AS rxnorm_code,
                {_sql_col_or_empty(m_cols, 'DESCRIPTION')} AS raw_desc,
                {_sql_col_or_empty(m_cols, 'START')} AS raw_start,
                {_sql_col_or_empty(m_cols, 'STOP')} AS raw_stop,
                CASE WHEN REGEXP_MATCHES({_sql_col_or_empty(m_cols, 'START')}, '{STRICT_ISO_REGEX}')
                     THEN TRY_CAST(TRY_STRPTIME(LEFT({_sql_col_or_empty(m_cols, 'START')}, 10), '%Y-%m-%d') AS DATE)
                     ELSE NULL END AS start_date_parsed,
                CASE WHEN {_sql_col_or_empty(m_cols, 'STOP')} = '' THEN NULL
                     WHEN REGEXP_MATCHES({_sql_col_or_empty(m_cols, 'STOP')}, '{STRICT_ISO_REGEX}')
                     THEN TRY_CAST(TRY_STRPTIME(LEFT({_sql_col_or_empty(m_cols, 'STOP')}, 10), '%Y-%m-%d') AS DATE)
                     ELSE NULL END AS stop_date_parsed,
                pm.patient_key,
                pm.shift_days,
                p_ok.birth_date_parsed AS patient_birth_date,
                (vmc.rxnorm_code IS NOT NULL) AS is_mapped_code,
                CASE
                    WHEN vmc.rxnorm_code IS NOT NULL
                         AND {_sql_col_or_empty(m_cols, 'DESCRIPTION')} != ''
                         AND NOT LIST_BOOL_OR(LIST_TRANSFORM(vmc.expected_keywords, lambda kw: CONTAINS(LOWER({_sql_col_or_empty(m_cols, 'DESCRIPTION')}), kw)))
                    THEN TRUE ELSE FALSE
                END AS code_desc_conflict,
                ROW_NUMBER() OVER (PARTITION BY {m_full_cols_sql} ORDER BY s.logical_ordinal) AS dup_rank
            FROM stg_medications s
            LEFT JOIN _patient_map pm ON {_sql_col_or_empty(m_cols, 'PATIENT')} = pm.raw_id
            LEFT JOIN _p_surviving p_ok ON {_sql_col_or_empty(m_cols, 'PATIENT')} = p_ok.raw_id AND p_ok.id_cnt = 1
            LEFT JOIN _verified_med_codes vmc ON {_sql_col_or_empty(m_cols, 'CODE')} = vmc.rxnorm_code
            """
        )
        # Note D04/D05: Invalid optional STOP or STOP < START sets STOP=NULL + warning while preserving valid START!
        stage_con.execute(
            """
            CREATE TABLE _m_disp AS
            SELECT
                *,
                CASE
                    WHEN raw_patient = '' THEN ('QUARANTINED', 'MISSING_PATIENT_ID', 'Blank PATIENT in medications')
                    WHEN patient_key IS NULL THEN ('QUARANTINED', 'UNKNOWN_OR_INVALID_PATIENT', 'PATIENT not in valid patients roster')
                    WHEN rxnorm_code = '' THEN ('QUARANTINED', 'MISSING_CODE', 'Blank RxNorm CODE in medications')
                    WHEN code_desc_conflict THEN ('QUARANTINED', 'CODE_DESCRIPTION_CONFLICT', 'RxNorm code contradicts non-blank drug description')
                    WHEN raw_start = '' OR start_date_parsed IS NULL THEN ('QUARANTINED', 'INVALID_REQUIRED_DATE', 'Missing or invalid medication START date')
                    WHEN start_date_parsed < patient_birth_date THEN ('QUARANTINED', 'EVENT_BEFORE_BIRTH', 'Medication START precedes patient BIRTHDATE')
                    WHEN dup_rank > 1 THEN ('DEDUPLICATED', 'EXACT_DUPLICATE', 'Exact duplicate medication row removed')
                    ELSE ('ACCEPTED', 'OK', 'Accepted')
                END AS d,
                CASE
                    WHEN raw_stop != '' AND stop_date_parsed IS NULL THEN 'INVALID_OPTIONAL_STOP'
                    WHEN stop_date_parsed IS NOT NULL AND start_date_parsed IS NOT NULL AND stop_date_parsed < start_date_parsed THEN 'STOP_BEFORE_START'
                    ELSE NULL
                END AS stop_warning
            FROM _m_eval
            """
        )
        for disp, rule_id, reason in [
            ("QUARANTINED", "MISSING_PATIENT_ID", "Blank PATIENT in medications"),
            ("QUARANTINED", "UNKNOWN_OR_INVALID_PATIENT", "PATIENT not in valid patients roster"),
            ("QUARANTINED", "MISSING_CODE", "Blank RxNorm CODE in medications"),
            ("QUARANTINED", "CODE_DESCRIPTION_CONFLICT", "RxNorm code contradicts non-blank drug description"),
            ("QUARANTINED", "INVALID_REQUIRED_DATE", "Missing or invalid medication START date"),
            ("QUARANTINED", "EVENT_BEFORE_BIRTH", "Medication START precedes patient BIRTHDATE"),
            ("DEDUPLICATED", "EXACT_DUPLICATE", "Exact duplicate medication row removed"),
        ]:
            ords = [
                r[0]
                for r in stage_con.execute(
                    "SELECT logical_ordinal FROM _m_disp WHERE d[1]=? AND d[2]=? AND d[3]=?",
                    [disp, rule_id, reason],
                ).fetchall()
            ]
            _add_dispositions("medications", ords, "normalize", disp, rule_id, reason)

        # Record non-terminal chronology warnings (D04/D05: valid START preserved, invalid STOP nulled)
        for tbl_alias, fname in [("_c_disp", "conditions.csv"), ("_m_disp", "medications.csv")]:
            for w_rule, w_cnt in stage_con.execute(
                f"SELECT stop_warning, COUNT(*) FROM {tbl_alias} WHERE d[1]='ACCEPTED' AND stop_warning IS NOT NULL GROUP BY 1"
            ).fetchall():
                warnings_summary.append(
                    {
                        "source_file": fname,
                        "severity": "WARNING",
                        "rule_id": w_rule,
                        "action": "Preserved valid START date; set invalid STOP to NULL",
                        "count": int(w_cnt),
                    }
                )

        # Track first_exposure_uncertainty (Q23, M04, BUG-08) for EVERY verified ingredient:
        # 1) A row of a verified product code whose START is missing/invalid, code/desc conflict, or precedes birth.
        # 2) Any unverified, missing-code, or invalid row whose description names a verified ingredient keyword.
        # 3) Any missing-code row with blank description ('*'): unknown drug could alter earliest exposure for any ingredient!
        stage_con.execute(
            """
            CREATE TABLE _first_exposure_uncertainty AS
            SELECT DISTINCT md.patient_key, vm.ingredient_name, 'INVALID_EXPOSURE_START_DATE' AS reason
            FROM _m_disp md
            JOIN _verified_med_map vm ON md.rxnorm_code = vm.rxnorm_code
            WHERE md.patient_key IS NOT NULL
              AND md.d[2] IN ('INVALID_REQUIRED_DATE', 'CODE_DESCRIPTION_CONFLICT', 'EVENT_BEFORE_BIRTH')
            UNION
            SELECT DISTINCT md.patient_key, kw.ingredient_name, 'UNVERIFIED_ROW_NAMES_INGREDIENT' AS reason
            FROM _m_disp md
            JOIN (
                SELECT DISTINCT ingredient_name, expected_keyword
                FROM _verified_med_map WHERE expected_keyword <> ''
            ) kw ON CONTAINS(LOWER(md.raw_desc), kw.expected_keyword)
            WHERE md.patient_key IS NOT NULL
              AND (
                  md.d[2] IN ('INVALID_REQUIRED_DATE', 'CODE_DESCRIPTION_CONFLICT', 'EVENT_BEFORE_BIRTH', 'MISSING_CODE')
                  OR (md.d[1] = 'ACCEPTED' AND NOT md.is_mapped_code)
              )
            UNION
            SELECT DISTINCT md.patient_key, '*' AS ingredient_name, 'MISSING_CODE_AND_DESCRIPTION' AS reason
            FROM _m_disp md
            WHERE md.patient_key IS NOT NULL
              AND md.d[2] = 'MISSING_CODE'
              AND md.raw_desc = ''
            """
        )
        unc_cnt = int(stage_con.execute("SELECT COUNT(*) FROM _first_exposure_uncertainty").fetchone()[0])
        if unc_cnt > 0:
            warnings_summary.append(
                {
                    "source_file": "medications.csv",
                    "severity": "WARNING",
                    "rule_id": "FIRST_EXPOSURE_UNCERTAINTY",
                    "action": "Excluded affected patient(s) from first-exposure cohorts for the affected ingredient",
                    "count": unc_cnt,
                }
            )

        # Track terminology mapping coverage (explicit UNMAPPED count)
        med_cov = stage_con.execute(
            """
            SELECT
                COUNT(*) FILTER (WHERE is_mapped_code) AS mapped_rows,
                COUNT(*) FILTER (WHERE NOT is_mapped_code) AS unmapped_rows,
                COUNT(DISTINCT rxnorm_code) FILTER (WHERE is_mapped_code) AS mapped_codes,
                COUNT(DISTINCT rxnorm_code) FILTER (WHERE NOT is_mapped_code) AS unmapped_codes
            FROM _m_disp
            WHERE d[1] = 'ACCEPTED'
            """
        ).fetchone()
        log.info(
            "[STAGE 4/7 MEDICATIONS] Validated | mapped_rows=%d (%d codes) | unmapped_rows=%d (%d codes) | uncertainty_flags=%d",
            int(med_cov[0]),
            int(med_cov[2]),
            int(med_cov[1]),
            int(med_cov[3]),
            unc_cnt,
        )

        # ------------------------------------------------------------------
        # STAGE 5: Observations validation, exact full-row dedup, DECIMAL(18, 6)
        # ------------------------------------------------------------------
        o_cols = {r[0] for r in stage_con.execute("DESCRIBE stg_observations").fetchall()} - {"logical_ordinal"}
        o_full_cols_sql = ", ".join([f'COALESCE("{c}", \'\')' for c in sorted(o_cols)])

        stage_con.execute(
            """
            CREATE TABLE _unit_rules (
                loinc_code VARCHAR,
                accepted_unit_lower VARCHAR,
                value_kind VARCHAR,
                canonical_unit VARCHAR,
                factor DECIMAL(18, 6),
                offset_val DECIMAL(18, 6),
                min_exclusive DECIMAL(18, 6),
                max_inclusive DECIMAL(18, 6)
            )
            """
        )
        ur_rows = []
        for loinc, um in unit_rules.items():
            for acc_lower, spec in um.items():
                ur_rows.append(
                    (
                        loinc,
                        acc_lower,
                        spec["value_kind"],
                        spec["canonical_unit"],
                        spec["factor"],
                        spec["offset"],
                        spec["min_exclusive"],
                        spec["max_inclusive"],
                    )
                )
        if ur_rows:
            stage_con.executemany("INSERT INTO _unit_rules VALUES (?, ?, ?, ?, ?, ?, ?, ?)", ur_rows)

        # Register strict lossless Python Decimal parser only for scientific-notation fallback; fast SQL handles normal decimals
        stage_con.execute(
            f"""
            CREATE TABLE _o_eval AS
            SELECT
                s.logical_ordinal,
                {_sql_col_or_empty(o_cols, 'PATIENT')} AS raw_patient,
                {_sql_col_or_empty(o_cols, 'ENCOUNTER')} AS raw_encounter,
                {_sql_col_or_empty(o_cols, 'CODE')} AS loinc_code,
                {_sql_col_or_empty(o_cols, 'DATE')} AS raw_date,
                {_sql_col_or_empty(o_cols, 'VALUE')} AS raw_value,
                {_sql_col_or_empty(o_cols, 'UNITS')} AS raw_units,
                LOWER({_sql_col_or_empty(o_cols, 'TYPE')}) AS raw_type,
                CASE WHEN REGEXP_MATCHES({_sql_col_or_empty(o_cols, 'DATE')}, '{STRICT_ISO_REGEX}')
                     THEN TRY_CAST(TRY_STRPTIME(LEFT({_sql_col_or_empty(o_cols, 'DATE')}, 10), '%Y-%m-%d') AS DATE)
                     ELSE NULL END AS obs_date_parsed,
                CASE WHEN REGEXP_MATCHES({_sql_col_or_empty(o_cols, 'VALUE')}, '{STRICT_DECIMAL_REGEX}')
                     THEN TRY_CAST({_sql_col_or_empty(o_cols, 'VALUE')} AS DECIMAL(18, 6))
                     ELSE NULL END AS raw_dec,
                pm.patient_key,
                pm.shift_days,
                p_ok.birth_date_parsed AS patient_birth_date,
                ur.canonical_unit AS rule_canonical_unit,
                ur.factor,
                ur.offset_val,
                ur.min_exclusive,
                ur.max_inclusive,
                (ur.loinc_code IS NOT NULL) AS has_unit_match,
                (EXISTS (SELECT 1 FROM _unit_rules r2 WHERE r2.loinc_code = {_sql_col_or_empty(o_cols, 'CODE')})) AS code_has_rules,
                ROW_NUMBER() OVER (PARTITION BY {o_full_cols_sql} ORDER BY s.logical_ordinal) AS dup_rank
            FROM stg_observations s
            LEFT JOIN _patient_map pm ON {_sql_col_or_empty(o_cols, 'PATIENT')} = pm.raw_id
            LEFT JOIN _p_surviving p_ok ON {_sql_col_or_empty(o_cols, 'PATIENT')} = p_ok.raw_id AND p_ok.id_cnt = 1
            LEFT JOIN _unit_rules ur
              ON {_sql_col_or_empty(o_cols, 'CODE')} = ur.loinc_code
             AND LOWER({_sql_col_or_empty(o_cols, 'UNITS')}) = ur.accepted_unit_lower
            """
        )

        # Scientific-notation lossless fallback (O08) only on tiny subset that didn't match plain decimal regex
        sci_candidates = stage_con.execute(
            """
            SELECT logical_ordinal, raw_value FROM _o_eval
            WHERE raw_dec IS NULL
              AND (raw_type = 'numeric' OR code_has_rules)
              AND CONTAINS(LOWER(raw_value), 'e')
            """
        ).fetchall()
        if sci_candidates:
            sci_updates = []
            for lo, rv in sci_candidates:
                parsed = parse_lossless_decimal(rv)
                if parsed is not None:
                    sci_updates.append((parsed, lo))
            if sci_updates:
                stage_con.executemany("UPDATE _o_eval SET raw_dec = ? WHERE logical_ordinal = ?", sci_updates)

        stage_con.execute(
            """
            CREATE TABLE _o_disp AS
            SELECT
                *,
                CASE
                    WHEN has_unit_match AND raw_dec IS NOT NULL
                    THEN CAST(raw_dec * factor + offset_val AS DECIMAL(18, 6))
                    ELSE raw_dec
                END AS normalized_dec,
                CASE
                    WHEN has_unit_match THEN rule_canonical_unit
                    ELSE NULLIF(raw_units, '')
                END AS normalized_unit,
                CASE
                    WHEN raw_type = 'numeric' OR code_has_rules THEN 'numeric'
                    ELSE 'categorical'
                END AS value_kind,
                CASE
                    WHEN raw_patient = '' THEN ('QUARANTINED', 'MISSING_PATIENT_ID', 'Blank PATIENT in observations')
                    WHEN patient_key IS NULL THEN ('QUARANTINED', 'UNKNOWN_OR_INVALID_PATIENT', 'PATIENT not in valid patients roster')
                    WHEN loinc_code = '' THEN ('QUARANTINED', 'MISSING_CODE', 'Blank LOINC CODE in observations')
                    WHEN raw_date = '' OR obs_date_parsed IS NULL THEN ('QUARANTINED', 'INVALID_REQUIRED_DATE', 'Missing or invalid observation DATE')
                    WHEN obs_date_parsed < patient_birth_date THEN ('QUARANTINED', 'EVENT_BEFORE_BIRTH', 'Observation DATE precedes patient BIRTHDATE')
                    WHEN raw_value = '' THEN ('QUARANTINED', 'MISSING_VALUE', 'Blank VALUE in observations')
                    WHEN dup_rank > 1 THEN ('DEDUPLICATED', 'EXACT_DUPLICATE', 'Exact duplicate observation row removed')
                    WHEN (raw_type = 'numeric' OR code_has_rules) AND raw_dec IS NULL THEN ('QUARANTINED', 'INVALID_NUMERIC_VALUE', 'Non-numeric, non-finite, or over-precision value')
                    WHEN code_has_rules AND NOT has_unit_match THEN ('QUARANTINED', 'UNIT_MISMATCH', 'Incompatible or missing unit for controlled LOINC code')
                    WHEN has_unit_match AND (raw_dec * factor + offset_val <= min_exclusive OR raw_dec * factor + offset_val > max_inclusive)
                        THEN ('QUARANTINED', 'OUT_OF_RANGE_VALUE', 'Physically impossible lab value outside valid bounds')
                    ELSE ('ACCEPTED', 'OK', 'Accepted')
                END AS d
            FROM _o_eval
            """
        )
        for disp, rule_id, reason in [
            ("QUARANTINED", "MISSING_PATIENT_ID", "Blank PATIENT in observations"),
            ("QUARANTINED", "UNKNOWN_OR_INVALID_PATIENT", "PATIENT not in valid patients roster"),
            ("QUARANTINED", "MISSING_CODE", "Blank LOINC CODE in observations"),
            ("QUARANTINED", "INVALID_REQUIRED_DATE", "Missing or invalid observation DATE"),
            ("QUARANTINED", "EVENT_BEFORE_BIRTH", "Observation DATE precedes patient BIRTHDATE"),
            ("QUARANTINED", "MISSING_VALUE", "Blank VALUE in observations"),
            ("DEDUPLICATED", "EXACT_DUPLICATE", "Exact duplicate observation row removed"),
            ("QUARANTINED", "INVALID_NUMERIC_VALUE", "Non-numeric, non-finite, or over-precision value"),
            ("QUARANTINED", "UNIT_MISMATCH", "Incompatible or missing unit for controlled LOINC code"),
            ("QUARANTINED", "OUT_OF_RANGE_VALUE", "Physically impossible lab value outside valid bounds"),
        ]:
            ords = [
                r[0]
                for r in stage_con.execute(
                    "SELECT logical_ordinal FROM _o_disp WHERE d[1]=? AND d[2]=? AND d[3]=?",
                    [disp, rule_id, reason],
                ).fetchall()
            ]
            _add_dispositions("observations", ords, "normalize", disp, rule_id, reason)

        # Build encounter & payer token maps (domain-separated, never hashing blanks!)
        distinct_encounters = [
            r[0]
            for r in stage_con.execute(
                """
                SELECT DISTINCT raw_encounter FROM _c_disp WHERE d[1]='ACCEPTED' AND raw_encounter != ''
                UNION
                SELECT DISTINCT raw_encounter FROM _m_disp WHERE d[1]='ACCEPTED' AND raw_encounter != ''
                UNION
                SELECT DISTINCT raw_encounter FROM _o_disp WHERE d[1]='ACCEPTED' AND raw_encounter != ''
                """
            ).fetchall()
        ]
        enc_map = pseudonymize_batch_checked(secret, "encounter", distinct_encounters, prefix="E_", length=24)
        stage_con.execute("CREATE TABLE _encounter_map (raw_id VARCHAR PRIMARY KEY, encounter_key VARCHAR)")
        if enc_map:
            _enc_df = pd.DataFrame(list(enc_map.items()), columns=["raw_id", "encounter_key"])
            stage_con.execute("INSERT INTO _encounter_map SELECT raw_id, encounter_key FROM _enc_df")

        distinct_payers = [
            r[0]
            for r in stage_con.execute(
                "SELECT DISTINCT raw_payer FROM _m_disp WHERE d[1]='ACCEPTED' AND raw_payer != ''"
            ).fetchall()
        ]
        payer_map = pseudonymize_batch_checked(secret, "payer", distinct_payers, prefix="Y_", length=24)
        stage_con.execute("CREATE TABLE _payer_map (raw_id VARCHAR PRIMARY KEY, payer_key VARCHAR)")
        if payer_map:
            _payer_df = pd.DataFrame(list(payer_map.items()), columns=["raw_id", "payer_key"])
            stage_con.execute("INSERT INTO _payer_map SELECT raw_id, payer_key FROM _payer_df")

        # ------------------------------------------------------------------
        # STAGE 6: Attach brand-new curated DB and copy ONLY clean pseudonymized data!
        # ------------------------------------------------------------------
        tmp_curated_sql = tmp_curated_path.as_posix().replace("'", "''")
        stage_con.execute(f"ATTACH '{tmp_curated_sql}' AS curated")

        stage_con.execute(
            """
            CREATE TABLE curated.patients AS
            SELECT
                pm.patient_key,
                CAST(p.birth_date_parsed + CAST(pm.shift_days AS INTEGER) AS DATE) AS birth_date,
                CASE WHEN p.death_date_parsed IS NULL THEN NULL
                     ELSE CAST(p.death_date_parsed + CAST(pm.shift_days AS INTEGER) AS DATE) END AS death_date,
                pm.first_name_token,
                pm.last_name_token,
                pm.address_token,
                pm.ssn_token,
                pm.drivers_token,
                pm.passport_token,
                NULLIF(p.gender, '') AS gender,
                NULLIF(p.race, '') AS race,
                NULLIF(p.ethnicity, '') AS ethnicity,
                NULLIF(p.marital, '') AS marital
            FROM _p_surviving p
            JOIN _patient_map pm ON p.raw_id = pm.raw_id
            WHERE p.id_cnt = 1
            """
        )

        stage_con.execute(
            """
            CREATE TABLE curated.conditions AS
            SELECT
                'C_' || SUBSTR(SHA256(c.patient_key || '|' || CAST(c.logical_ordinal AS VARCHAR)), 1, 20) AS event_key,
                c.patient_key,
                c.snomed_code,
                CAST(c.start_date_parsed + CAST(c.shift_days AS INTEGER) AS DATE) AS start_date,
                CASE WHEN c.stop_date_parsed IS NULL OR c.stop_warning IS NOT NULL THEN NULL
                     ELSE CAST(c.stop_date_parsed + CAST(c.shift_days AS INTEGER) AS DATE) END AS stop_date,
                CASE
                    WHEN c.stop_warning = 'STOP_BEFORE_START' THEN 'CLEARED_STOP_BEFORE_START'
                    WHEN c.stop_warning = 'INVALID_OPTIONAL_STOP' THEN 'CLEARED_INVALID_STOP'
                    WHEN c.stop_date_parsed IS NULL THEN 'ONGOING_NULL'
                    ELSE 'VALID'
                END AS stop_date_status,
                em.encounter_key
            FROM _c_disp c
            LEFT JOIN _encounter_map em ON c.raw_encounter = em.raw_id
            WHERE c.d[1] = 'ACCEPTED'
            """
        )

        stage_con.execute(
            """
            CREATE TABLE curated.medications AS
            SELECT
                'M_' || SUBSTR(SHA256(m.patient_key || '|' || CAST(m.logical_ordinal AS VARCHAR)), 1, 20) AS event_key,
                m.patient_key,
                m.rxnorm_code,
                CAST(m.start_date_parsed + CAST(m.shift_days AS INTEGER) AS DATE) AS start_date,
                CASE WHEN m.stop_date_parsed IS NULL OR m.stop_warning IS NOT NULL THEN NULL
                     ELSE CAST(m.stop_date_parsed + CAST(m.shift_days AS INTEGER) AS DATE) END AS stop_date,
                CASE
                    WHEN m.stop_warning = 'STOP_BEFORE_START' THEN 'CLEARED_STOP_BEFORE_START'
                    WHEN m.stop_warning = 'INVALID_OPTIONAL_STOP' THEN 'CLEARED_INVALID_STOP'
                    WHEN m.stop_date_parsed IS NULL THEN 'ONGOING_NULL'
                    ELSE 'VALID'
                END AS stop_date_status,
                CAST(
                    EXTRACT(YEAR FROM m.start_date_parsed) - EXTRACT(YEAR FROM m.patient_birth_date)
                    - CASE
                        WHEN (EXTRACT(MONTH FROM m.start_date_parsed) * 100 + EXTRACT(DAY FROM m.start_date_parsed))
                           < (EXTRACT(MONTH FROM m.patient_birth_date) * 100 + EXTRACT(DAY FROM m.patient_birth_date))
                        THEN 1 ELSE 0
                      END
                AS INTEGER) AS age_at_start_years,
                CASE WHEN m.is_mapped_code THEN 'MAPPED' ELSE 'UNMAPPED' END AS mapping_status,
                em.encounter_key,
                ym.payer_key
            FROM _m_disp m
            LEFT JOIN _encounter_map em ON m.raw_encounter = em.raw_id
            LEFT JOIN _payer_map ym ON m.raw_payer = ym.raw_id
            WHERE m.d[1] = 'ACCEPTED'
            """
        )

        stage_con.execute(
            """
            CREATE TABLE curated.medication_ingredients AS
            SELECT
                cm.event_key AS medication_key,
                vm.ingredient_code,
                vm.ingredient_name
            FROM curated.medications cm
            JOIN _verified_med_map vm ON cm.rxnorm_code = vm.rxnorm_code
            """
        )

        stage_con.execute(
            """
            CREATE TABLE curated.observations AS
            SELECT
                'O_' || SUBSTR(SHA256(o.patient_key || '|' || CAST(o.logical_ordinal AS VARCHAR)), 1, 20) AS event_key,
                o.patient_key,
                o.loinc_code,
                CAST(o.obs_date_parsed + CAST(o.shift_days AS INTEGER) AS DATE) AS observed_date,
                CASE WHEN o.value_kind = 'numeric' THEN o.normalized_dec ELSE NULL END AS numeric_value,
                o.normalized_unit AS canonical_unit,
                o.value_kind,
                em.encounter_key
            FROM _o_disp o
            LEFT JOIN _encounter_map em ON o.raw_encounter = em.raw_id
            WHERE o.d[1] = 'ACCEPTED'
            """
        )

        # One canonical unit per lab test: controlled codes are converted/validated by canonical_units.csv;
        # uncontrolled codes keep their single observed unit; codes reported in several units are flagged
        # MIXED_UNIT_UNSUPPORTED (never silently merged) and require an explicit lab_unit in queries.
        stage_con.execute(
            """
            CREATE TABLE curated.lab_code_unit_status AS
            SELECT
                loinc_code,
                COUNT(DISTINCT COALESCE(normalized_unit, '')) AS distinct_units,
                CASE
                    WHEN BOOL_OR(code_has_rules) THEN 'CONTROLLED'
                    WHEN COUNT(DISTINCT COALESCE(normalized_unit, '')) > 1 THEN 'MIXED_UNIT_UNSUPPORTED'
                    ELSE 'SINGLE_UNIT_UNVERIFIED'
                END AS unit_status
            FROM _o_disp
            WHERE d[1] = 'ACCEPTED' AND value_kind = 'numeric'
            GROUP BY loinc_code
            """
        )
        lab_cov_rows = stage_con.execute(
            "SELECT unit_status, COUNT(*) FROM curated.lab_code_unit_status GROUP BY 1"
        ).fetchall()
        lab_cov = {r[0]: int(r[1]) for r in lab_cov_rows}
        mixed_unit_codes = [
            r[0]
            for r in stage_con.execute(
                "SELECT loinc_code FROM curated.lab_code_unit_status WHERE unit_status = 'MIXED_UNIT_UNSUPPORTED' ORDER BY 1 LIMIT 50"
            ).fetchall()
        ]
        log.info(
            "[STAGE 5/7 OBSERVATIONS] Validated & unit-profiled | controlled=%d | single_unit=%d | mixed_unit=%d",
            lab_cov.get("CONTROLLED", 0),
            lab_cov.get("SINGLE_UNIT_UNVERIFIED", 0),
            lab_cov.get("MIXED_UNIT_UNSUPPORTED", 0),
        )

        stage_con.execute("CREATE TABLE curated.first_exposure_uncertainty AS SELECT * FROM _first_exposure_uncertainty")

        stage_con.execute(
            """
            CREATE TABLE curated.row_dispositions (
                source_file VARCHAR,
                row_token VARCHAR,
                stage VARCHAR,
                disposition VARCHAR,
                rule_id VARCHAR,
                reason VARCHAR
            )
            """
        )
        if dispositions_buffer:
            _disp_df = pd.DataFrame(
                dispositions_buffer,
                columns=["source_file", "row_token", "stage", "disposition", "rule_id", "reason"],
            )
            stage_con.execute(
                "INSERT INTO curated.row_dispositions SELECT source_file, row_token, stage, disposition, rule_id, reason FROM _disp_df"
            )

        timings["transform_seconds"] = round(time.perf_counter() - t1, 3)

        # Verify source files did not change during ingestion (S05)
        for table, path in paths.items():
            post_sha, _ = _fingerprint_and_check_quotes(path)
            if post_sha != file_manifests[table]["sha256"]:
                raise RuntimeError(f"Source file changed during ingestion: {path.name}")

        # Verify EXACT qualifying patient-set equality (not just counts!) between unshifted & final tables
        t_q = time.perf_counter()
        final_cohort_keys = _compute_required_cohort_keys_sql(stage_con, rq, prefix="curated.")
        final_cohort_count = len(final_cohort_keys)
        timings["cohort_query_ms"] = round((time.perf_counter() - t_q) * 1000, 2)

        date_shift_invariant = True
        if config.date_shift:
            unshifted_keys = _compute_unshifted_cohort_keys(stage_con, rq)
            date_shift_invariant = (unshifted_keys == final_cohort_keys)
            if not date_shift_invariant:
                raise RuntimeError("Date-shifting membership invariance check failed!")

        # Build exact reconciliation table (parent source rows ONLY — bridge expansion counted separately!)
        reconciliation: dict[str, dict[str, Any]] = {}
        for table, fname in EXPECTED_FILES.items():
            accepted = int(stage_con.execute(f"SELECT COUNT(*) FROM curated.{table}").fetchone()[0])
            dedup = int(
                stage_con.execute(
                    "SELECT COUNT(*) FROM curated.row_dispositions WHERE source_file=? AND disposition='DEDUPLICATED'",
                    [fname],
                ).fetchone()[0]
            )
            quarantined = int(
                stage_con.execute(
                    "SELECT COUNT(*) FROM curated.row_dispositions WHERE source_file=? AND disposition='QUARANTINED'",
                    [fname],
                ).fetchone()[0]
            )
            input_rows = file_manifests[table]["input_rows"]
            ok = input_rows == (accepted + dedup + quarantined)
            if not ok:
                raise RuntimeError(f"Row reconciliation invariant failed for {fname}: {input_rows} != {accepted}+{dedup}+{quarantined}")
            reconciliation[table] = {
                "file": fname,
                "input_rows": input_rows,
                "accepted_rows": accepted,
                "deduplicated_rows": dedup,
                "quarantined_rows": quarantined,
                "reconciled": ok,
            }

        ingredient_bridge_rows = int(stage_con.execute("SELECT COUNT(*) FROM curated.medication_ingredients").fetchone()[0])

        rule_breakdown = [
            {"source_file": r[0], "disposition": r[1], "rule_id": r[2], "reason": r[3], "count": int(r[4])}
            for r in stage_con.execute(
                """
                SELECT source_file, disposition, rule_id, reason, COUNT(*) AS n
                FROM curated.row_dispositions
                GROUP BY 1, 2, 3, 4
                ORDER BY 5 DESC, 1, 3
                """
            ).fetchall()
        ]

        total_seconds = round(time.perf_counter() - t_start, 3)
        timings["total_seconds"] = total_seconds

        combined_source_digest = hashlib.sha256(
            "|".join(file_manifests[t]["sha256"] for t in sorted(EXPECTED_FILES)).encode("utf-8")
        ).hexdigest()[:24]

        summary: dict[str, Any] = {
            "run_id": run_id,
            "pipeline_version": PIPELINE_VERSION,
            "normalization_policy_version": NORMALIZATION_POLICY_VERSION,
            "privacy_policy_version": PRIVACY_POLICY_VERSION,
            "terminology_version": TERMINOLOGY_VERSION,
            "duckdb_version": duckdb.__version__,
            "generated_at_utc": datetime.now(timezone.utc).isoformat(),
            "source_digest": combined_source_digest,
            "date_shift_enabled": config.date_shift,
            "date_shift_max_days": DATE_SHIFT_MAX_DAYS if config.date_shift else 0,
            "date_shift_invariant": date_shift_invariant,
            "min_cohort_size": config.min_cohort_size,
            "timings": timings,
            "manifests": {
                t: {k: v for k, v in m.items() if k != "sha256"} for t, m in file_manifests.items()
            },
            "reconciliation": reconciliation,
            "medication_ingredient_bridge_rows": ingredient_bridge_rows,
            "terminology_coverage": {
                "mapped_medication_rows": int(med_cov[0]),
                "unmapped_medication_rows": int(med_cov[1]),
                "mapped_rxnorm_codes": int(med_cov[2]),
                "unmapped_rxnorm_codes": int(med_cov[3]),
            },
            "lab_unit_coverage": {
                "controlled_codes": lab_cov.get("CONTROLLED", 0),
                "single_unit_unverified_codes": lab_cov.get("SINGLE_UNIT_UNVERIFIED", 0),
                "mixed_unit_unsupported_codes": lab_cov.get("MIXED_UNIT_UNSUPPORTED", 0),
                "mixed_unit_codes_sample": mixed_unit_codes,
            },
            "research_question_name": rq["name"],
            "rule_breakdown": rule_breakdown,
            "warnings": warnings_summary,
            "pii_columns_replaced_with_internal_tokens": [
                "Id -> patient_key (P_...)",
                "FIRST -> first_name_token (FN_...)",
                "LAST -> last_name_token (LN_...)",
                "ADDRESS -> address_token (A_...)",
                "SSN -> ssn_token (S_...)",
                "DRIVERS -> drivers_token (DL_...)",
                "PASSPORT -> passport_token (PS_...)",
                "ENCOUNTER -> encounter_key (E_...)",
                "PAYER -> payer_key (Y_...)",
            ],
            "pii_columns_dropped": [
                "Id (raw)", "SSN (raw)", "DRIVERS (raw)", "PASSPORT (raw)", "PREFIX", "FIRST (raw)", "LAST (raw)",
                "SUFFIX", "MAIDEN", "BIRTHPLACE", "ADDRESS (raw)", "CITY", "STATE",
                "COUNTY", "ZIP", "LAT", "LON", "DESCRIPTION (raw free text)",
            ],
            "privacy_controls": [
                "Physically separated in-memory raw staging (zero raw bytes in curated DB)",
                "Domain-separated HMAC-SHA256 pseudonyms with collision check (blanks never hashed)",
                "All 17 direct PII columns + raw free text dropped before snapshot publish",
                "Read-only API connection with enable_external_access=false & lock_configuration=true",
                f"Single disclosure gate suppressing counts 0..{config.min_cohort_size - 1} identically",
                "Sanitized 422 validation errors (zero input reflection)",
                "Session query-differencing warning detector + written production DP defense",
            ],
        }

        # Compute privacy-safe stage-by-stage cohort funnel (gated by min_cohort_size)
        op_sql = _SQL_OPERATORS[str(rq["lab_operator"])]
        raw_stage_counts = stage_con.execute(
            f"""
            WITH first_med AS (
                SELECT m.patient_key, MIN(m.start_date) AS first_date,
                       ARG_MIN(m.age_at_start_years, m.start_date) AS age_at_first_drug
                FROM curated.medications m
                JOIN curated.medication_ingredients mi ON mi.medication_key = m.event_key
                WHERE mi.ingredient_name = ?
                GROUP BY m.patient_key
            ),
            s_med AS (
                SELECT p.patient_key, f.first_date, f.age_at_first_drug
                FROM curated.patients p
                JOIN first_med f USING (patient_key)
                WHERE NOT EXISTS (
                    SELECT 1 FROM curated.first_exposure_uncertainty u
                    WHERE u.patient_key = p.patient_key AND u.ingredient_name IN (?, '*')
                )
            ),
            s_age AS (SELECT * FROM s_med WHERE age_at_first_drug >= ?),
            s_diag AS (
                SELECT a.* FROM s_age a
                WHERE EXISTS (
                    SELECT 1 FROM curated.conditions c
                    WHERE c.patient_key = a.patient_key AND c.snomed_code = ?
                )
            ),
            s_lab_any AS (
                SELECT d.* FROM s_diag d
                WHERE EXISTS (
                    SELECT 1 FROM curated.observations o
                    WHERE o.patient_key = d.patient_key
                      AND o.loinc_code = ? AND o.canonical_unit = ?
                      AND o.value_kind = 'numeric'
                      AND o.numeric_value {op_sql} CAST(? AS DECIMAL(18, 6))
                )
            )
            SELECT
                (SELECT COUNT(*) FROM curated.patients),
                (SELECT COUNT(*) FROM s_med),
                (SELECT COUNT(*) FROM s_age),
                (SELECT COUNT(*) FROM s_diag),
                (SELECT COUNT(*) FROM s_lab_any)
            """,
            [
                rq["ingredient"],
                rq["ingredient"],
                int(rq["minimum_age_at_first_medication"]),
                rq["diagnosis_code"],
                rq["lab_code"],
                rq["lab_unit"],
                rq["lab_threshold"],
            ],
        ).fetchone()

        def _gate_stage(label: str, n: int) -> dict[str, Any]:
            if n >= config.min_cohort_size:
                return {"stage": label, "status": "ok", "patient_count": int(n)}
            return {"stage": label, "status": "suppressed", "reason": "minimum_cohort_not_met"}

        stage_funnel = [
            _gate_stage("1_valid_patients", int(raw_stage_counts[0])),
            _gate_stage("2_verified_ingredient_exposed", int(raw_stage_counts[1])),
            _gate_stage("3_age_eligible_at_first_exposure", int(raw_stage_counts[2])),
            _gate_stage("4_with_target_diagnosis", int(raw_stage_counts[3])),
            _gate_stage("5_with_qualifying_lab_any_date", int(raw_stage_counts[4])),
            _gate_stage("6_final_temporal_cohort", final_cohort_count),
        ]

        evidence_manifest: dict[str, Any] = {
            "manifest_type": "clinguard.reproducible_evidence_manifest.v1",
            "run_id": run_id,
            "generated_at_utc": summary["generated_at_utc"],
            "source_digest": combined_source_digest,
            "versions": {
                "pipeline": PIPELINE_VERSION,
                "normalization_policy": NORMALIZATION_POLICY_VERSION,
                "privacy_policy": PRIVACY_POLICY_VERSION,
                "terminology": TERMINOLOGY_VERSION,
                "duckdb": duckdb.__version__,
            },
            "mapping_checksums": mapping_checksums,
            "source_files": summary["manifests"],
            "reconciliation": reconciliation,
            "terminology_coverage": summary["terminology_coverage"],
            "timings": timings,
            "disclosure_policy": {
                "min_cohort_size": config.min_cohort_size,
                "date_shift_enabled": config.date_shift,
                "date_shift_invariant": date_shift_invariant,
            },
            "required_research_question": {
                "name": rq["name"],
                "parameters": {
                    "diagnosis_code": rq["diagnosis_code"],
                    "ingredient": rq["ingredient"],
                    "minimum_age_at_first_medication": rq["minimum_age_at_first_medication"],
                    "lab_code": rq["lab_code"],
                    "lab_unit": rq["lab_unit"],
                    "lab_operator": rq["lab_operator"],
                    "lab_threshold": rq["lab_threshold"],
                    "temporal_relation": rq["temporal_rule"],
                },
                "result": (
                    {"status": "ok", "patient_count": final_cohort_count}
                    if final_cohort_count >= config.min_cohort_size
                    else {"status": "suppressed", "reason": "minimum_cohort_not_met"}
                ),
                "stage_funnel": stage_funnel,
            },
        }

        review_rows: list[tuple[str, str, str, str]] = []
        if config.terminology_review_path is not None:
            safe_code = re.compile(r"^[A-Za-z0-9._-]{1,32}$")
            safe_desc = re.compile(r"[a-z0-9 .,/%()\[\]\-+]{1,200}")
            for code, desc, n in stage_con.execute(
                """
                SELECT rxnorm_code, MODE(LOWER(TRIM(raw_desc))) AS description, COUNT(*) AS n
                FROM _m_disp WHERE d[1] = 'ACCEPTED' AND NOT is_mapped_code
                GROUP BY rxnorm_code ORDER BY n DESC, rxnorm_code LIMIT 500
                """
            ).fetchall():
                code_str = str(code).strip()
                safe_c = code_str if safe_code.fullmatch(code_str) else "(withheld: unsafe code format)"
                safe_d = desc if (desc and safe_desc.fullmatch(desc)) else "(withheld: description not in safe terminology charset)"
                review_rows.append(
                    (
                        safe_c,
                        safe_d,
                        ">=10" if int(n) >= 10 else "<10",
                        "ADD_VERIFIED_MAPPING_OR_KEEP_UNMAPPED",
                    )
                )

        stage_con.execute("CREATE TABLE curated.pipeline_meta (key VARCHAR PRIMARY KEY, value_json VARCHAR)")
        stage_con.execute("INSERT INTO curated.pipeline_meta VALUES ('quality_summary', ?)", [json.dumps(summary)])
        stage_con.execute("INSERT INTO curated.pipeline_meta VALUES ('evidence_manifest', ?)", [json.dumps(evidence_manifest)])

        stage_con.execute("CHECKPOINT curated")
        stage_con.execute("DETACH curated")
        stage_con.close()
        stage_con = None

        log.info(
            "[STAGE 6/7 CURATED SNAPSHOT] Verified tamper SHA-256, 4/4 row reconciliation, and invariance=%s | query=%.2fms | cohort_bucket=%s",
            date_shift_invariant,
            timings["cohort_query_ms"],
            f">={config.min_cohort_size}" if final_cohort_count >= config.min_cohort_size else f"<{config.min_cohort_size}",
        )

        # BUG-12: Atomic publish using os.replace() WITHOUT unlinking destination first,
        # and unique run_id-scoped temp files for reports & snapshot pointer!
        def _atomic_write_text(dest: Path, text: str) -> None:
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp_p = dest.parent / f".{dest.name}.{run_id}.tmp"
            tmp_p.write_text(text, encoding="utf-8")
            os.replace(tmp_p, dest)

        os.replace(tmp_curated_path, target_db)

        if config.report_path:
            _atomic_write_text(config.report_path, json.dumps(summary, indent=2))

        if config.manifest_path:
            _atomic_write_text(config.manifest_path, json.dumps(evidence_manifest, indent=2))

        if config.terminology_review_path is not None:
            config.terminology_review_path.parent.mkdir(parents=True, exist_ok=True)
            rev_tmp = config.terminology_review_path.parent / f".{config.terminology_review_path.name}.{run_id}.tmp"
            with rev_tmp.open("w", newline="", encoding="utf-8") as f:
                w = csv.writer(f)
                w.writerow(["rxnorm_code", "normalized_description", "row_count_bucket", "review_action"])
                w.writerows(review_rows)
            os.replace(rev_tmp, config.terminology_review_path)

        # Flip snapshot pointer LAST so reports & snapshot share the exact same committed run_id
        if config.db_path is None:
            try:
                rel_snap = target_db.resolve().relative_to(config.private_dir.resolve()).as_posix()
            except ValueError:
                rel_snap = str(target_db.resolve())
            pointer_payload = {
                "run_id": run_id,
                "snapshot_path": rel_snap,
                "source_digest": combined_source_digest,
                "published_at_utc": summary["generated_at_utc"],
            }
            _atomic_write_text(config.resolved_pointer_path, json.dumps(pointer_payload, indent=2))

        log.info(
            "[STAGE 7/7 PUBLISH] Published immutable snapshot run_id=%s | total_time=%.2fs",
            run_id,
            total_seconds,
        )

        return {
            **summary,
            "published_snapshot_path": str(target_db),
        }
    finally:
        if stage_con is not None:
            try:
                stage_con.close()
            except Exception:
                pass
        if tmp_curated_path.exists():
            tmp_curated_path.unlink(missing_ok=True)
