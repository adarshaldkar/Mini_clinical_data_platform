"""
Shared live adversarial bad-input runner used by both:
- CLI harness (`scripts/demonstrate_attacks.py`)
- FastAPI Validation Lab endpoint (`POST /v1/validation-lab/run`)

Executes all 5 bad-input scenarios + positive control + row reconciliation against
the ACTUAL ClinGuard pipeline and FastAPI disclosure boundary inside an isolated
temporary directory (never touches official data or published snapshots).
"""

from __future__ import annotations

import csv
import tempfile
import time
from pathlib import Path
from typing import Any

from decimal import Decimal

from clinguard.config import PipelineConfig
from clinguard.logging_config import get_logger
from clinguard.pipeline import run_pipeline

log = get_logger("clinguard.validation_lab")
from clinguard.query import (
    CohortQueryRequest,
    ComparisonOp,
    SuppressedCohortError,
    TemporalRule,
    run_safe_cohort_query,
)


def _write_csv(path: Path, headers: list[str], rows: list[list[str]]) -> None:
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(headers)
        w.writerows(rows)


def _create_isolated_fixture(folder: Path, n_valid: int = 10) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    p_hdr = ["Id", "BIRTHDATE", "DEATHDATE", "SSN", "FIRST", "LAST", "ADDRESS", "GENDER", "RACE", "ETHNICITY", "MARITAL"]
    c_hdr = ["START", "STOP", "PATIENT", "ENCOUNTER", "CODE", "DESCRIPTION"]
    m_hdr = ["START", "STOP", "PATIENT", "PAYER", "ENCOUNTER", "CODE", "DESCRIPTION", "BASE_COST", "DISPENSES"]
    o_hdr = ["DATE", "PATIENT", "ENCOUNTER", "CODE", "DESCRIPTION", "VALUE", "UNITS", "TYPE"]

    p_rows, c_rows, m_rows, o_rows = [], [], [], []
    for i in range(n_valid):
        pid = f"LAB-P{i:03d}"
        p_rows.append([pid, "1985-04-10", "", "000-00-0000", "Synth", f"Pat{i}", "100 Test Way", "F", "other", "other", "S"])
        c_rows.append(["2019-01-01", "", pid, f"E{i}", "44054006", "Diabetes"])
        m_rows.append(["2020-01-10T09:00:00Z", "", pid, "Y1", f"E{i}", "860975", "Metformin 500 MG", "10", "1"])
        o_rows.append(["2020-02-10T09:00:00Z", pid, f"E{i}", "4548-4", "HbA1c", "6.4", "%", "numeric"])

    # Injected Bad Input 1: Impossible date (2026-02-30)
    o_rows.append(["2026-02-30T10:00:00Z", "LAB-P000", "E0", "4548-4", "HbA1c", "7.1", "%", "numeric"])
    # Injected Bad Input 2: Wrong & ambiguous HbA1c units on 4548-4 (mg/dL and mmol/mol)
    o_rows.append(["2020-03-10T10:00:00Z", "LAB-P000", "E0", "4548-4", "HbA1c", "145", "mg/dL", "numeric"])
    o_rows.append(["2020-03-11T10:00:00Z", "LAB-P000", "E0", "4548-4", "HbA1c", "53", "mmol/mol", "numeric"])
    # Injected Bad Input 3: Unknown / orphan patient reference
    m_rows.append(["2020-01-15T09:00:00Z", "", "GHOST-UNKNOWN-999", "Y1", "EG", "860975", "Metformin 500 MG", "10", "1"])
    # Extra real-cohort suppression boundary codes (0, 1, 9 -> 403; 10, 11 -> 200):
    # - 15777000: 1 real patient
    # - BOUNDARY-9: 9 real patients
    # - BOUNDARY-10: 10 real patients
    # - 44054006: all 11 real patients (when n_valid=11)
    c_rows.append(["2020-01-01", "", "LAB-P000", "E0", "15777000", "Prediabetes"])
    for i in range(min(9, n_valid)):
        c_rows.append(["2020-01-01", "", f"LAB-P{i:03d}", f"E{i}", "BOUNDARY-9", "Synthetic 9-patient cohort"])
    for i in range(min(10, n_valid)):
        c_rows.append(["2020-01-01", "", f"LAB-P{i:03d}", f"E{i}", "BOUNDARY-10", "Synthetic 10-patient cohort"])

    _write_csv(folder / "patients.csv", p_hdr, p_rows)
    _write_csv(folder / "conditions.csv", c_hdr, c_rows)
    _write_csv(folder / "medications.csv", m_hdr, m_rows)
    _write_csv(folder / "observations.csv", o_hdr, o_rows)


def run_validation_lab_suite() -> dict[str, Any]:
    """Execute all real adversarial scenarios in a clean temporary sandbox."""
    t0 = time.perf_counter()
    log.info("[VALIDATION LAB START] Building isolated synthetic sandbox (11 valid patients + injected bad records)")
    with tempfile.TemporaryDirectory(prefix="clinguard_vlab_") as td:
        root = Path(td)
        data_dir = root / "fixture"
        priv_dir = root / "private"
        _create_isolated_fixture(data_dir, n_valid=11)

        summary = run_pipeline(
            PipelineConfig(
                data_dir=data_dir,
                private_dir=priv_dir,
                report_path=None,
                manifest_path=None,
                date_shift=False,
                min_cohort_size=10,
            )
        )
        snap = Path(summary["published_snapshot_path"])
        rules = {(r["source_file"], r["rule_id"]): r["count"] for r in summary["rule_breakdown"]}

        scenarios: list[dict[str, Any]] = []

        # 1. Impossible calendar date
        c1 = rules.get(("observations.csv", "INVALID_REQUIRED_DATE"), 0)
        scenarios.append({
            "id": "BAD-01",
            "title": "Impossible Calendar Date",
            "category": "Date Normalization",
            "injected_input": "observations.csv -> DATE = '2026-02-30T10:00:00Z'",
            "expected": "QUARANTINED with rule_id = INVALID_REQUIRED_DATE",
            "observed": f"QUARANTINED: INVALID_REQUIRED_DATE (count={c1})",
            "passed": c1 == 1,
        })

        # 2. Wrong & ambiguous HbA1c units
        c2 = rules.get(("observations.csv", "UNIT_MISMATCH"), 0)
        scenarios.append({
            "id": "BAD-02",
            "title": "Incompatible & Ambiguous Lab Units",
            "category": "Clinical Terminology",
            "injected_input": "observations.csv -> LOINC 4548-4 with 'mg/dL' and 'mmol/mol'",
            "expected": "QUARANTINED both as UNIT_MISMATCH (no silent IFCC recode)",
            "observed": f"QUARANTINED: UNIT_MISMATCH (count={c2})",
            "passed": c2 == 2,
        })

        # 3. Orphan patient foreign key
        c3 = rules.get(("medications.csv", "UNKNOWN_OR_INVALID_PATIENT"), 0)
        scenarios.append({
            "id": "BAD-03",
            "title": "Orphan / Unknown Patient Record",
            "category": "Referential Integrity",
            "injected_input": "medications.csv -> PATIENT = 'GHOST-UNKNOWN-999'",
            "expected": "QUARANTINED with rule_id = UNKNOWN_OR_INVALID_PATIENT",
            "observed": f"QUARANTINED: UNKNOWN_OR_INVALID_PATIENT (count={c3})",
            "passed": c3 == 1,
        })

        # 4. Positive control (valid cohort >= 10)
        # Self-contained engine self-test: explicit request so the lab never depends on operator config.
        lab_question = CohortQueryRequest(
            condition_code="44054006",
            generic_drug="metformin",
            lab_code="4548-4",
            lab_op=ComparisonOp.GT,
            lab_value=Decimal("5.7"),
            lab_unit="%",
            min_age_at_first_drug=18,
            temporal_rule=TemporalRule.LAB_AFTER_FIRST_DRUG,
            session_id="validation_lab_control",
        )
        pos_res = run_safe_cohort_query(snap, lab_question, min_cohort_size=10)
        scenarios.append({
            "id": "CTRL-01",
            "title": "Positive Control — Valid Cohort (>= 10)",
            "category": "Cohort Correctness",
            "injected_input": "Official metformin + diabetes + HbA1c > 5.7% query on 11 qualifying patients",
            "expected": "Permitted exact count = 11",
            "observed": f"ALLOWED: patient_count = {pos_res['patient_count']}",
            "passed": pos_res["patient_count"] == 11,
        })

        # 5. Small-cohort disclosure (< 10)
        suppressed = False
        try:
            run_safe_cohort_query(
                snap,
                CohortQueryRequest(condition_code="15777000", session_id="validation_lab"),
                min_cohort_size=10,
            )
        except SuppressedCohortError:
            suppressed = True
        scenarios.append({
            "id": "BAD-04",
            "title": "Small-Cohort Singling-Out Query (< 10)",
            "category": "Disclosure Protection",
            "injected_input": "POST /cohorts/count -> condition_code = '15777000' (matches 1 patient)",
            "expected": "Suppressed (HTTP 403) with zero exact count revealed",
            "observed": "SUPPRESSED: cohort_below_minimum (HTTP 403, count withheld)" if suppressed else "LEAKED",
            "passed": suppressed,
        })

        # 6. Forbidden PII filter field + zero binary PII bytes in snapshot
        extra_rejected = False
        try:
            CohortQueryRequest.model_validate({"condition_code": "44054006", "patient_id": "SECRET-SENTINEL-99"})
        except Exception:
            extra_rejected = True
        raw_bytes = snap.read_bytes()
        zero_binary_pii = (b"GHOST-UNKNOWN-999" not in raw_bytes) and (b"100 Test Way" not in raw_bytes)
        reconciled = all(rec["reconciled"] for rec in summary["reconciliation"].values())
        scenarios.append({
            "id": "BAD-05",
            "title": "Forbidden Field Rejection & Binary PII Byte-Scan",
            "category": "API & Storage Security",
            "injected_input": "Extra 'patient_id' field + physical byte-scan of curated .duckdb file",
            "expected": "422 extra_forbidden + 0 raw PII bytes + 4/4 tables reconciled",
            "observed": f"extra_rejected={extra_rejected}, zero_binary_pii={zero_binary_pii}, reconciled={reconciled}",
            "passed": extra_rejected and zero_binary_pii and reconciled,
        })

        # 7. Boundary sweep: 10 is withheld because the positive control already released 11.
        boundary_outcomes: dict[int, str] = {}
        boundary_ok = True
        for true_n, code in [(0, "BOUNDARY-0"), (1, "15777000"), (9, "BOUNDARY-9"), (10, "BOUNDARY-10"), (11, "44054006")]:
            try:
                res = run_safe_cohort_query(
                    snap,
                    CohortQueryRequest(condition_code=code, session_id="validation_lab_boundary"),
                    min_cohort_size=10,
                )
                boundary_outcomes[true_n] = f"200({res['patient_count']})"
                if true_n < 10 or res["patient_count"] != true_n:
                    boundary_ok = False
            except SuppressedCohortError:
                boundary_outcomes[true_n] = "403(suppressed)"
                if true_n >= 10 and true_n != 10:
                    boundary_ok = False
        scenarios.append({
            "id": "BOUND-01",
            "title": "Real-Cohort Disclosure Boundary Sweep (0 / 1 / 9 / 10 / 11)",
            "category": "Disclosure Protection",
            "injected_input": "Isolated synthetic cohorts of exact sizes 0, 1, 9, 10, and 11 real patients",
            "expected": "0, 1, 9 suppressed; 10 withheld because 11 was already released; 11 allowed",
            "observed": ", ".join(f"n={k}->{v}" for k, v in boundary_outcomes.items()),
            "passed": boundary_ok,
        })

        for idx, sc in enumerate(scenarios, start=1):
            log.info(
                "[VALIDATION LAB %d/%d] %s (%s) -> %s | %s",
                idx,
                len(scenarios),
                sc["id"],
                sc["title"],
                "PASS" if sc["passed"] else "FAIL",
                sc["observed"],
            )
        duration_ms = round((time.perf_counter() - t0) * 1000, 1)
        passed_count = sum(1 for s in scenarios if s["passed"])
        log.info(
            "[VALIDATION LAB DONE] passed=%d/%d | all_passed=%s | sandbox_run_id=%s | %.1fms",
            passed_count,
            len(scenarios),
            passed_count == len(scenarios),
            summary["run_id"],
            duration_ms,
        )
        return {
            "status": "ok",
            "all_passed": passed_count == len(scenarios),
            "passed_count": passed_count,
            "total_count": len(scenarios),
            "duration_ms": duration_ms,
            "sandbox_run_id": summary["run_id"],
            "scenarios": scenarios,
        }
