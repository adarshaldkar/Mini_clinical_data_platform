"""
Parameterized, privacy-preserving Cohort Query Engine (v0.2.0 — HLD/LLD & Audit Compliant).

Controls:
- Hardened read-only DuckDB connection: `enable_external_access = false`, `lock_configuration = true`.
- Unified effective suppression policy: `max(10, snapshot_min_cohort_size, runtime_min_cohort_size)`
  applied consistently across queries, catalog, manifest disclosures, and CLI (BUG-04).
- Opaque SHA-256 session tokens with bounded memory (`MAX_SESSIONS=256`, `MAX_AUDIT_EVENTS=500`)
  — zero raw client session identifiers stored or reflected (BUG-03).
- Strict cross-field query validation rejecting orphan `lab_value`/`lab_unit`/`lab_op`,
  missing `lab_value`, missing `generic_drug`, or invalid temporal combinations with 422 (BUG-09).
- Aggregate distinct-patient counts ONLY; exact `DECIMAL(18, 6)` comparisons; single disclosure gate.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
import time
import uuid
from collections import OrderedDict
from datetime import datetime, timezone
from decimal import Decimal
from enum import Enum
from pathlib import Path
from typing import Any

import duckdb
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from clinguard.config import (
    HARD_MIN_COHORT_FLOOR,
    MIN_COHORT_SIZE,
    load_research_question,
    validate_min_cohort_size,
)
from clinguard.logging_config import get_logger
from clinguard.normalize import parse_lossless_decimal

log = get_logger("clinguard.query")


class ComparisonOp(str, Enum):
    GT = ">"
    GTE = ">="
    LT = "<"
    LTE = "<="
    EQ = "="


class TemporalRule(str, Enum):
    ANY = "any"
    LAB_AFTER_FIRST_DRUG = "lab_after_first_drug"
    LAB_ON_OR_AFTER_FIRST_DRUG = "lab_on_or_after_first_drug"


class CohortQueryRequest(BaseModel):
    """Strict allowlisted cohort filter — rejects extra fields, booleans, and orphan filter combinations."""

    model_config = ConfigDict(extra="forbid")

    condition_code: str | None = Field(default=None, min_length=1, max_length=32)
    excluded_condition_code: str | None = Field(default=None, min_length=1, max_length=32)
    generic_drug: str | None = Field(default=None, min_length=1, max_length=80)
    lab_code: str | None = Field(default=None, min_length=1, max_length=32)
    lab_op: ComparisonOp | None = Field(default=None)
    lab_value: Decimal | None = Field(default=None)
    lab_unit: str | None = Field(default=None, min_length=1, max_length=32)
    min_age_at_first_drug: int | None = Field(default=None, ge=0, le=130)
    temporal_rule: TemporalRule = Field(default=TemporalRule.ANY)
    session_id: str = Field(default="default", max_length=64)

    @field_validator("condition_code", "excluded_condition_code", "generic_drug", "lab_code", "lab_unit", mode="before")
    @classmethod
    def _reject_blank_strings(cls, v: Any) -> Any:
        if isinstance(v, str) and v.strip() == "":
            raise ValueError("Filter value cannot be empty or whitespace-only.")
        return v

    @field_validator("lab_value", mode="before")
    @classmethod
    def _validate_lossless_decimal(cls, v: Any) -> Decimal | None:
        if v is None:
            return None
        if isinstance(v, bool):
            raise ValueError("Boolean is not a valid numeric lab_value.")
        parsed = parse_lossless_decimal(str(v))
        if parsed is None:
            raise ValueError("lab_value must be a finite decimal within DECIMAL(18, 6) precision.")
        return parsed

    @field_validator("min_age_at_first_drug", mode="before")
    @classmethod
    def _reject_bool_age(cls, v: Any) -> Any:
        if isinstance(v, bool):
            raise ValueError("Boolean is not a valid integer age.")
        return v

    @model_validator(mode="after")
    def _validate_cross_field_consistency(self) -> CohortQueryRequest:
        if not any([self.condition_code, self.generic_drug, self.lab_code]):
            raise ValueError("Provide at least one filter: condition_code, generic_drug, or lab_code.")
        if self.lab_code is None:
            if self.lab_value is not None:
                raise ValueError("lab_code is required when lab_value is provided.")
            if self.lab_unit is not None:
                raise ValueError("lab_code is required when lab_unit is provided.")
            if self.lab_op is not None:
                raise ValueError("lab_code is required when lab_op is provided.")
        else:
            if self.lab_value is None:
                raise ValueError("lab_value is required when lab_code is provided.")
            if self.lab_op is None:
                self.lab_op = ComparisonOp.GT
        if self.min_age_at_first_drug is not None and not self.generic_drug:
            raise ValueError("generic_drug is required when min_age_at_first_drug is specified.")
        if self.temporal_rule != TemporalRule.ANY and not (self.generic_drug and self.lab_code):
            raise ValueError("Both generic_drug and lab_code are required for temporal lab/drug rules.")
        return self


class SuppressedCohortError(Exception):
    """Raised when a query count falls below the effective minimum disclosure threshold."""

    def __init__(self, min_cohort_size: int) -> None:
        super().__init__("Cohort count is below minimum disclosure threshold.")
        self.min_cohort_size = min_cohort_size


_MAX_SESSIONS = max(1, int(os.getenv("CLINGUARD_MAX_SESSIONS", "256")))
_MAX_SESSION_HISTORY = max(1, int(os.getenv("CLINGUARD_MAX_SESSION_HISTORY", "25")))
_MAX_AUDIT_EVENTS = max(1, int(os.getenv("CLINGUARD_MAX_AUDIT_EVENTS", "500")))

_AUDIT_LOCK = threading.Lock()
_SESSION_HISTORY: OrderedDict[str, list[tuple[str, int]]] = OrderedDict()
_AUDIT_EVENTS: list[dict[str, Any]] = []


def _opaque_session_token(raw_session_id: str) -> str:
    """Convert any caller-provided session identifier into an opaque non-reversible token (BUG-03)."""
    digest = hashlib.sha256(f"clinguard_session|{raw_session_id}".encode("utf-8")).hexdigest()[:16]
    return f"S_{digest}"


def reset_audit_state() -> None:
    with _AUDIT_LOCK:
        _SESSION_HISTORY.clear()
        _AUDIT_EVENTS.clear()


def get_audit_events(limit: int = 50) -> list[dict[str, Any]]:
    bounded = max(1, min(int(limit), _MAX_AUDIT_EVENTS))
    with _AUDIT_LOCK:
        return list(_AUDIT_EVENTS[-bounded:])


def _record_audit(
    session_token: str,
    query_sig: str,
    status: str,
    count_bucket: str,
    differencing_warning: bool,
    note: str,
) -> None:
    with _AUDIT_LOCK:
        _AUDIT_EVENTS.append(
            {
                "audit_id": str(uuid.uuid4())[:8],
                "session_token": session_token,
                "queried_at_utc": datetime.now(timezone.utc).isoformat(),
                "query_signature": query_sig,
                "status": status,
                "returned_count_bucket": count_bucket,
                "differencing_warning": differencing_warning,
                "note": note,
            }
        )
        if len(_AUDIT_EVENTS) > _MAX_AUDIT_EVENTS:
            del _AUDIT_EVENTS[: len(_AUDIT_EVENTS) - _MAX_AUDIT_EVENTS]


def _check_differencing(session_token: str, query_sig: str, count: int, min_size: int) -> tuple[bool, str]:
    """Warn if another distinct permitted query in the same session differs by 1..min_size-1 patients."""
    with _AUDIT_LOCK:
        if session_token in _SESSION_HISTORY:
            _SESSION_HISTORY.move_to_end(session_token)
            history = _SESSION_HISTORY[session_token]
        else:
            if len(_SESSION_HISTORY) >= _MAX_SESSIONS:
                _SESSION_HISTORY.popitem(last=False)
            history = []
            _SESSION_HISTORY[session_token] = history

        for prev_sig, prev_count in history[-_MAX_SESSION_HISTORY:]:
            diff = abs(count - prev_count)
            if prev_sig != query_sig and 0 < diff < min_size:
                history.append((query_sig, count))
                if len(history) > _MAX_SESSION_HISTORY:
                    del history[:-_MAX_SESSION_HISTORY]
                return (
                    True,
                    f"Potential differencing risk: count differs by fewer than {min_size} patients from a recent session query.",
                )
        history.append((query_sig, count))
        if len(history) > _MAX_SESSION_HISTORY:
            del history[:-_MAX_SESSION_HISTORY]
        return (False, "")


class DisclosureLedgerError(Exception):
    """The persistent disclosure ledger is unavailable; counts must fail closed."""


def _disclosure_ledger_path(db_path: Path) -> Path:
    # Versioned snapshots share a ledger across versions; a standalone DB uses its parent.
    directory = db_path.parent.parent if db_path.parent.name == "snapshots" else db_path.parent
    return directory / "disclosure_ledger.sqlite3"


def _reserve_disclosure(db_path: Path, signature: str, count: int, min_size: int) -> bool:
    """Atomically record a released count, blocking near-count differences globally.

    The SQLite transaction serializes processes and survives API restarts. This is a
    conservative pairwise heuristic, not protection against all composition attacks.
    """
    ledger_path = _disclosure_ledger_path(db_path)
    identity = hashlib.sha256((str(db_path.resolve()) + "|" + signature).encode("utf-8")).hexdigest()
    connection = None
    try:
        connection = sqlite3.connect(str(ledger_path), timeout=15, isolation_level=None)
        connection.execute("PRAGMA busy_timeout=15000")
        connection.execute("BEGIN IMMEDIATE")
        connection.execute("CREATE TABLE IF NOT EXISTS releases (identity TEXT PRIMARY KEY, released_count INTEGER NOT NULL)")
        existing = connection.execute("SELECT released_count FROM releases WHERE identity = ?", (identity,)).fetchone()
        if existing is not None and existing[0] == count:
            connection.commit()
            return True
        if connection.execute("SELECT 1 FROM releases WHERE released_count != ? AND ABS(released_count - ?) < ? LIMIT 1", (count, count, min_size)).fetchone():
            connection.rollback()
            return False
        limit = max(1, int(os.getenv("CLINGUARD_MAX_DISCLOSURE_RELEASES", "10000")))
        if connection.execute("SELECT COUNT(*) FROM releases").fetchone()[0] >= limit:
            raise DisclosureLedgerError("Disclosure ledger capacity reached")
        connection.execute("INSERT INTO releases(identity, released_count) VALUES (?, ?)", (identity, count))
        connection.commit()
        return True
    except (sqlite3.Error, OSError, ValueError) as exc:
        if connection is not None:
            connection.rollback()
        raise DisclosureLedgerError("Disclosure ledger unavailable") from exc
    finally:
        if connection is not None:
            connection.close()


def open_hardened_readonly(db_path: Path) -> duckdb.DuckDBPyConnection:
    """Open immutable DuckDB snapshot read-only with external access disabled, config locked, and bounded threads (P30)."""
    # DuckDB shares database configuration between connections in one process.
    # Supplying identical hardened settings at connect time avoids racing concurrent SETs
    # after another request has locked the configuration, and bounding threads prevents OOM
    # when external disk spilling is disabled under concurrent load.
    threads = str(max(1, int(os.getenv("CLINGUARD_DUCKDB_THREADS", "2"))))
    return duckdb.connect(
        str(db_path),
        read_only=True,
        config={
            "enable_external_access": "false",
            "lock_configuration": "true",
            "threads": threads,
        },
    )


def resolve_effective_min_cohort_size(db_path: Path, runtime_min: int | None = None) -> int:
    """
    Single consistent suppression policy (BUG-04):
        effective = max(HARD_MIN_COHORT_FLOOR (10), snapshot_min, runtime_min)
    Prevents a stricter build-time snapshot threshold (e.g. 20) from being weakened by a looser
    runtime default (10), and prevents a looser snapshot from weakening a stricter runtime policy.
    """
    runtime_val = validate_min_cohort_size(runtime_min if runtime_min is not None else MIN_COHORT_SIZE)
    snapshot_val = HARD_MIN_COHORT_FLOOR
    if db_path.exists():
        con = open_hardened_readonly(db_path)
        try:
            row = con.execute("SELECT value_json FROM pipeline_meta WHERE key='quality_summary'").fetchone()
            if row:
                raw_snap_min = json.loads(row[0]).get("min_cohort_size")
                if raw_snap_min is not None:
                    snapshot_val = validate_min_cohort_size(raw_snap_min)
        finally:
            con.close()
    return max(HARD_MIN_COHORT_FLOOR, snapshot_val, runtime_val)


def _execute_raw_cohort_count(
    con: duckdb.DuckDBPyConnection,
    req: CohortQueryRequest,
    plan_notes: list[str] | None = None,
) -> int:
    """Compile strictly parameterized DuckDB SQL from validated allowlisted filters."""
    params: list[Any] = []
    ctes: list[str] = []
    where_clauses: list[str] = []

    if req.lab_code and not req.lab_unit:
        try:
            unit_row = con.execute(
                "SELECT unit_status FROM lab_code_unit_status WHERE loinc_code = ?",
                [req.lab_code.strip()],
            ).fetchone()
        except duckdb.CatalogException:
            unit_row = None
        if unit_row and unit_row[0] == "MIXED_UNIT_UNSUPPORTED":
            log.warning(
                "[QUERY STEP 4/6 BLOCKED] Refused un-united query on MIXED_UNIT_UNSUPPORTED laboratory code"
            )
            raise ValueError("lab_unit is required for laboratory codes reported in multiple units.")
        if plan_notes is not None and unit_row:
            plan_notes.append(f"lab_unit_status={unit_row[0]}")

    if req.generic_drug:
        drug_clean = req.generic_drug.strip().lower()
        ctes.append(
            """
            first_drug AS (
                SELECT
                    m.patient_key,
                    MIN(m.start_date) AS first_date,
                    ARG_MIN(m.age_at_start_years, m.start_date) AS age_at_first_drug
                FROM medications m
                JOIN medication_ingredients mi ON mi.medication_key = m.event_key
                WHERE mi.ingredient_name = ?
                GROUP BY m.patient_key
            )
            """
        )
        params.append(drug_clean)
        from_sql = "patients p JOIN first_drug fd ON p.patient_key = fd.patient_key"
        # Exclude patients with uncertain earliest exposure to this ingredient OR unknown blank-code drug ('*')
        where_clauses.append(
            "NOT EXISTS (SELECT 1 FROM first_exposure_uncertainty u WHERE u.patient_key = p.patient_key AND u.ingredient_name IN (?, '*'))"
        )
        params.append(drug_clean)
        if plan_notes is not None:
            plan_notes.append("CTE first_drug (MIN start_date + preserved pre-shift age) + uncertainty guard")
        if req.min_age_at_first_drug is not None:
            where_clauses.append("fd.age_at_first_drug >= ?")
            params.append(int(req.min_age_at_first_drug))
            if plan_notes is not None:
                plan_notes.append(f"age_at_first_drug >= {int(req.min_age_at_first_drug)}")
    else:
        from_sql = "patients p"

    if req.condition_code:
        where_clauses.append(
            "EXISTS (SELECT 1 FROM conditions c WHERE c.patient_key = p.patient_key AND c.snomed_code = ?)"
        )
        params.append(req.condition_code.strip())
        if plan_notes is not None:
            plan_notes.append("EXISTS diagnosis_filter (any date, parameterized)")

    if req.excluded_condition_code:
        where_clauses.append("NOT EXISTS (SELECT 1 FROM conditions c WHERE c.patient_key = p.patient_key AND c.snomed_code = ?)")
        params.append(req.excluded_condition_code.strip())
        if plan_notes is not None:
            plan_notes.append("NOT EXISTS excluded diagnosis (any date, parameterized)")

    if req.lab_code:
        op_sql = (req.lab_op or ComparisonOp.GT).value
        lab_conds = [
            "o.patient_key = p.patient_key",
            "o.loinc_code = ?",
            "o.value_kind = 'numeric'",
            f"o.numeric_value {op_sql} CAST(? AS DECIMAL(18, 6))",
        ]
        params.extend([req.lab_code.strip(), str(req.lab_value)])
        if req.lab_unit:
            lab_conds.append("LOWER(o.canonical_unit) = LOWER(?)")
            params.append(req.lab_unit.strip())
        if req.temporal_rule == TemporalRule.LAB_AFTER_FIRST_DRUG:
            lab_conds.append("o.observed_date > fd.first_date")
        elif req.temporal_rule == TemporalRule.LAB_ON_OR_AFTER_FIRST_DRUG:
            lab_conds.append("o.observed_date >= fd.first_date")
        where_clauses.append(f"EXISTS (SELECT 1 FROM observations o WHERE {' AND '.join(lab_conds)})")
        if plan_notes is not None:
            unit_mode = "explicit_unit" if req.lab_unit else "omitted_unit"
            plan_notes.append(
                f"EXISTS laboratory_filter (op={op_sql}, DECIMAL(18,6), {unit_mode}, temporal={req.temporal_rule.value})"
            )

    cte_sql = f"WITH {', '.join(ctes)} " if ctes else ""
    where_sql = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""
    sql = f"{cte_sql}SELECT COUNT(DISTINCT p.patient_key) FROM {from_sql} {where_sql}"
    if plan_notes is not None:
        plan_notes.append(f"bound_params={len(params)} (zero raw SQL interpolation)")
    return int(con.execute(sql, params).fetchone()[0])


def run_safe_cohort_query(
    db_path: Path,
    req: CohortQueryRequest,
    min_cohort_size: int = MIN_COHORT_SIZE,
) -> dict[str, Any]:
    """Execute cohort query through single effective disclosure gate with 6-step privacy-safe trace logs."""
    t_total = time.perf_counter()
    session_token = _opaque_session_token(req.session_id)
    sig_payload = json.loads(req.model_dump_json(exclude={"session_id"}))
    full_query_sig = hashlib.sha256(json.dumps(sig_payload, sort_keys=True).encode("utf-8")).hexdigest()
    query_sig = full_query_sig[:12]

    # Privacy rule: NEVER log or reflect arbitrary researcher-supplied string filter values.
    # Log only fixed allowlisted filter categories so accidental PII in filter fields cannot leak.
    active_filter_types = [
        name
        for name, present in (
            ("diagnosis", bool(req.condition_code)),
            ("excluded_diagnosis", bool(req.excluded_condition_code)),
            ("medication", bool(req.generic_drug)),
            ("min_age_at_first_drug", req.min_age_at_first_drug is not None),
            ("laboratory", bool(req.lab_code)),
            ("temporal_rule", req.temporal_rule != TemporalRule.ANY),
        )
        if present
    ]
    filter_summary = ", ".join(active_filter_types)
    log.info(
        "[QUERY STEP 1/6 RECEIVED] sig=%s | session=%s | filter_types=[%s]",
        query_sig,
        session_token,
        filter_summary,
    )

    runtime_val = validate_min_cohort_size(min_cohort_size)
    t_open = time.perf_counter()
    con = open_hardened_readonly(db_path)
    open_ms = round((time.perf_counter() - t_open) * 1000, 2)
    plan_notes: list[str] = []
    try:
        t_pol = time.perf_counter()
        meta_row = con.execute("SELECT value_json FROM pipeline_meta WHERE key='quality_summary'").fetchone()
        meta_obj = json.loads(meta_row[0]) if meta_row else {}
        run_id = meta_obj.get("run_id")
        raw_snap_min = meta_obj.get("min_cohort_size")
        snapshot_val = validate_min_cohort_size(raw_snap_min) if raw_snap_min is not None else HARD_MIN_COHORT_FLOOR
        enforced_min = max(HARD_MIN_COHORT_FLOOR, snapshot_val, runtime_val)
        pol_ms = round((time.perf_counter() - t_pol) * 1000, 2)
        log.info(
            "[QUERY STEP 2/6 POLICY] sig=%s | effective_min_cohort_size=%d (hard_floor>=10) | %.2fms",
            query_sig,
            enforced_min,
            pol_ms,
        )
        log.info(
            "[QUERY STEP 3/6 DB_OPEN] sig=%s | snapshot_run=%s | read_only=True | external_access=False | %.2fms",
            query_sig,
            run_id,
            open_ms,
        )

        t_exec = time.perf_counter()
        count = _execute_raw_cohort_count(con, req, plan_notes=plan_notes)
        exec_ms = round((time.perf_counter() - t_exec) * 1000, 2)
        plan_text = " -> ".join(plan_notes)
        log.info("[QUERY STEP 4/6 COMPILE] sig=%s | plan=%s", query_sig, plan_text)
        log.info("[QUERY STEP 5/6 EXECUTE] sig=%s | duckdb_aggregate_done | %.2fms", query_sig, exec_ms)
    finally:
        con.close()

    total_ms = round((time.perf_counter() - t_total) * 1000, 2)

    if count < enforced_min or not _reserve_disclosure(db_path, full_query_sig, count, enforced_min):
        _record_audit(
            session_token=session_token,
            query_sig=query_sig,
            status="SUPPRESSED",
            count_bucket="withheld",
            differencing_warning=False,
            note="Refused by disclosure policy",
        )
        log.info(
            "[QUERY STEP 6/6 DISCLOSURE_GATE] sig=%s | decision=SUPPRESSED (policy floor=%d) -> HTTP 403 refusal, exact count withheld | total=%.2fms",
            query_sig,
            enforced_min,
            total_ms,
        )
        raise SuppressedCohortError(enforced_min)

    diff_warn, diff_note = False, ""
    _record_audit(
        session_token=session_token,
        query_sig=query_sig,
        status="ALLOWED",
        count_bucket=f">= {enforced_min}",
        differencing_warning=diff_warn,
        note=diff_note or "Aggregate count returned safely",
    )
    log.info(
        "[QUERY STEP 6/6 DISCLOSURE_GATE] sig=%s | decision=ALLOWED (bucket=>=%d) | diff_warn=%s | audit_recorded=True | total=%.2fms",
        query_sig,
        enforced_min,
        diff_warn,
        total_ms,
    )
    execution_trace = [
        {"step": 1, "stage": "Validate Request", "detail": f"Strict Pydantic schema & cross-field rules passed (filter_types: {filter_summary})", "duration_ms": 0.0},
        {"step": 2, "stage": "Resolve Disclosure Policy", "detail": f"Enforced unified minimum floor >= {enforced_min} (max of 10, snapshot, runtime)", "duration_ms": pol_ms},
        {"step": 3, "stage": "Open Immutable Snapshot", "detail": f"Opened snapshot {run_id or 'published'} read-only (enable_external_access=false, lock_configuration=true)", "duration_ms": open_ms},
        {"step": 4, "stage": "Compile Parameterized SQL", "detail": plan_text, "duration_ms": 0.0},
        {"step": 5, "stage": "Execute DuckDB Aggregate", "detail": "Computed COUNT(DISTINCT patient_key) with zero join multiplication", "duration_ms": exec_ms},
        {"step": 6, "stage": "Disclosure Gate & Audit", "detail": f"Passed >= {enforced_min} gate; differencing_warning={diff_warn}; opaque audit entry recorded", "duration_ms": total_ms},
    ]
    return {
        "status": "ok",
        "patient_count": count,
        "min_cohort_size": enforced_min,
        "snapshot_version": run_id,
        "query_signature": query_sig,
        "differencing_warning": diff_warn,
        "differencing_note": diff_note or None,
        "execution_trace": execution_trace,
    }


def _compute_internal_cohort_count(db_path: Path, req: CohortQueryRequest) -> int:
    """Authorized internal-only helper for oracle parity & tests (never exposed via API)."""
    con = open_hardened_readonly(db_path)
    try:
        return _execute_raw_cohort_count(con, req)
    finally:
        con.close()


def _compute_internal_cohort_keys(db_path: Path, req: CohortQueryRequest) -> set[str]:
    """Authorized internal-only helper returning qualifying patient_key set for differential membership parity."""
    con = open_hardened_readonly(db_path)
    try:
        params: list[Any] = []
        ctes: list[str] = []
        where_clauses: list[str] = []

        if req.generic_drug:
            drug_clean = req.generic_drug.strip().lower()
            ctes.append(
                """
                first_drug AS (
                    SELECT
                        m.patient_key,
                        MIN(m.start_date) AS first_date,
                        ARG_MIN(m.age_at_start_years, m.start_date) AS age_at_first_drug
                    FROM medications m
                    JOIN medication_ingredients mi ON mi.medication_key = m.event_key
                    WHERE mi.ingredient_name = ?
                    GROUP BY m.patient_key
                )
                """
            )
            params.append(drug_clean)
            from_sql = "patients p JOIN first_drug fd ON p.patient_key = fd.patient_key"
            where_clauses.append(
                "NOT EXISTS (SELECT 1 FROM first_exposure_uncertainty u WHERE u.patient_key = p.patient_key AND u.ingredient_name IN (?, '*'))"
            )
            params.append(drug_clean)
            if req.min_age_at_first_drug is not None:
                where_clauses.append("fd.age_at_first_drug >= ?")
                params.append(int(req.min_age_at_first_drug))
        else:
            from_sql = "patients p"

        if req.condition_code:
            where_clauses.append(
                "EXISTS (SELECT 1 FROM conditions c WHERE c.patient_key = p.patient_key AND c.snomed_code = ?)"
            )
            params.append(req.condition_code.strip())

        if req.excluded_condition_code:
            where_clauses.append("NOT EXISTS (SELECT 1 FROM conditions c WHERE c.patient_key = p.patient_key AND c.snomed_code = ?)")
            params.append(req.excluded_condition_code.strip())

        if req.lab_code:
            op_sql = (req.lab_op or ComparisonOp.GT).value
            lab_conds = [
                "o.patient_key = p.patient_key",
                "o.loinc_code = ?",
                "o.value_kind = 'numeric'",
                f"o.numeric_value {op_sql} CAST(? AS DECIMAL(18, 6))",
            ]
            params.extend([req.lab_code.strip(), str(req.lab_value)])
            if req.lab_unit:
                lab_conds.append("LOWER(o.canonical_unit) = LOWER(?)")
                params.append(req.lab_unit.strip())
            if req.temporal_rule == TemporalRule.LAB_AFTER_FIRST_DRUG:
                lab_conds.append("o.observed_date > fd.first_date")
            elif req.temporal_rule == TemporalRule.LAB_ON_OR_AFTER_FIRST_DRUG:
                lab_conds.append("o.observed_date >= fd.first_date")
            where_clauses.append(f"EXISTS (SELECT 1 FROM observations o WHERE {' AND '.join(lab_conds)})")

        cte_sql = f"WITH {', '.join(ctes)} " if ctes else ""
        where_sql = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""
        sql = f"{cte_sql}SELECT DISTINCT p.patient_key FROM {from_sql} {where_sql}"
        return {r[0] for r in con.execute(sql, params).fetchall()}
    finally:
        con.close()


def get_required_research_question(mappings_dir: Path | None = None) -> CohortQueryRequest:
    """Mandatory research question, loaded from mappings/research_question.json (no hardcoded answer)."""
    rq = load_research_question(mappings_dir)
    return CohortQueryRequest(
        condition_code=str(rq["diagnosis_code"]),
        generic_drug=str(rq["ingredient"]),
        lab_code=str(rq["lab_code"]),
        lab_op=ComparisonOp(str(rq["lab_operator"])),
        lab_value=Decimal(str(rq["lab_threshold"])),
        lab_unit=str(rq["lab_unit"]),
        min_age_at_first_drug=int(rq["minimum_age_at_first_medication"]),
        temporal_rule=TemporalRule(str(rq["temporal_rule"])),
        session_id="official_research_question",
    )


def load_meta_json(db_path: Path, key: str) -> dict[str, Any]:
    con = open_hardened_readonly(db_path)
    try:
        row = con.execute("SELECT value_json FROM pipeline_meta WHERE key=?", [key]).fetchone()
        if not row:
            raise ValueError(f"Missing pipeline metadata key: {key}")
        return json.loads(row[0])
    finally:
        con.close()


def load_quality_summary(db_path: Path) -> dict[str, Any]:
    return load_meta_json(db_path, "quality_summary")


def load_evidence_manifest(db_path: Path, min_cohort_size: int | None = None) -> dict[str, Any]:
    """Load evidence manifest and enforce effective minimum cohort size consistently (BUG-04)."""
    manifest = load_meta_json(db_path, "evidence_manifest")
    effective_min = resolve_effective_min_cohort_size(db_path, min_cohort_size)
    dp = manifest.get("disclosure_policy")
    if isinstance(dp, dict):
        dp["min_cohort_size"] = effective_min
    rq_block = manifest.get("required_research_question")
    if isinstance(rq_block, dict):
        res = rq_block.get("result")
        if isinstance(res, dict) and res.get("status") == "ok":
            if int(res.get("patient_count", 0)) < effective_min:
                rq_block["result"] = {"status": "suppressed", "reason": "minimum_cohort_not_met"}
        funnel = rq_block.get("stage_funnel")
        if isinstance(funnel, list):
            for entry in funnel:
                if isinstance(entry, dict) and entry.get("status") == "ok":
                    if int(entry.get("patient_count", 0)) < effective_min:
                        entry["status"] = "suppressed"
                        entry.pop("patient_count", None)
                        entry["reason"] = "minimum_cohort_not_met"
    return manifest


def load_safe_catalog(db_path: Path, min_cohort_size: int = MIN_COHORT_SIZE, limit: int = 20) -> dict[str, Any]:
    """Return top aggregate condition, verified drug ingredient, and lab codes with >= effective_min distinct patients."""
    enforced_min = resolve_effective_min_cohort_size(db_path, min_cohort_size)
    con = open_hardened_readonly(db_path)
    try:
        conditions = [
            {"code": r[0], "label": f"SNOMED {r[0]}", "patients": int(r[1])}
            for r in con.execute(
                """
                SELECT snomed_code, COUNT(DISTINCT patient_key) AS n
                FROM conditions
                GROUP BY 1
                HAVING n >= ?
                ORDER BY n DESC, 1
                LIMIT ?
                """,
                [enforced_min, limit],
            ).fetchall()
        ]
        drugs = [
            {"ingredient": r[0], "patients": int(r[1])}
            for r in con.execute(
                """
                SELECT mi.ingredient_name, COUNT(DISTINCT m.patient_key) AS n
                FROM medications m
                JOIN medication_ingredients mi ON mi.medication_key = m.event_key
                GROUP BY 1
                HAVING n >= ?
                ORDER BY n DESC, 1
                LIMIT ?
                """,
                [enforced_min, limit],
            ).fetchall()
        ]
        labs = [
            {"code": r[0], "label": f"LOINC {r[0]}", "unit": r[1], "patients": int(r[2])}
            for r in con.execute(
                """
                SELECT loinc_code, COALESCE(canonical_unit, ''), COUNT(DISTINCT patient_key) AS n
                FROM observations
                WHERE value_kind = 'numeric'
                GROUP BY 1, 2
                HAVING n >= ?
                ORDER BY n DESC, 1
                LIMIT ?
                """,
                [enforced_min, limit],
            ).fetchall()
        ]
        return {"conditions": conditions, "drugs": drugs, "labs": labs}
    finally:
        con.close()
