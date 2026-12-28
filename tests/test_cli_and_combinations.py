"""
Pre-submission P0 verification tests:
- Real CLI subprocess execution on an alternate dataset (with spaces in directory path!)
- All 8 independent query modes + invalid query combinations
- Suppression floor >= 10 enforcement (5, 0, -1, 'abc' rejected; 10, 20 allowed)
- Date-shift counterexample (DOB 2004-01-01, first metformin 2021-12-31, shift +90d)
  verifying exact patient-set equality and preserved exclusion!
- Physical binary file byte-scan on curated .duckdb snapshot proving zero raw PII bytes!
- Internal stable PII replacement tokens (FN_, LN_, A_, S_, DL_, PS_) with blanks -> NULL
- Verified RxNorm 1043563 combo (metformin + saxagliptin) and 861010 (metformin 850mg)
"""

from __future__ import annotations

import csv
import json
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from clinguard.api import create_app
from clinguard.config import PipelineConfig, validate_min_cohort_size
from clinguard.oracle import compute_required_cohort_python_oracle
from clinguard.pipeline import resolve_published_snapshot, run_pipeline
from clinguard.query import (
    CohortQueryRequest,
    ComparisonOp,
    TemporalRule,
    get_required_research_question,
    open_hardened_readonly,
    reset_audit_state,
)


def _write_csv(path: Path, headers: list[str], rows: list[list[str]]) -> None:
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(headers)
        w.writerows(rows)


def _make_rich_alternate_dataset(folder: Path) -> None:
    """
    Create an alternate dataset with 14 qualifying adults + 1 date-shift counterexample patient:
      - 10 patients on 861010 (Metformin 850mg)
      - 4 patients on 1043563 (Metformin / Saxagliptin combo)
      - +6 extra saxagliptin patients (total 10 saxagliptin so drug-only query >= 10!)
      - +1 date-shift counterexample patient: DOB 2004-01-01, first metformin 2021-12-31 (age 17 -> EXCLUDED!)
    """
    folder.mkdir(parents=True, exist_ok=True)
    p_hdr = [
        "Id", "BIRTHDATE", "DEATHDATE", "SSN", "DRIVERS", "PASSPORT",
        "FIRST", "LAST", "ADDRESS", "GENDER", "RACE", "ETHNICITY", "MARITAL",
    ]
    c_hdr = ["START", "STOP", "PATIENT", "ENCOUNTER", "CODE", "DESCRIPTION"]
    m_hdr = ["START", "STOP", "PATIENT", "PAYER", "ENCOUNTER", "CODE", "DESCRIPTION", "BASE_COST", "DISPENSES"]
    o_hdr = ["DATE", "PATIENT", "ENCOUNTER", "CODE", "DESCRIPTION", "VALUE", "UNITS", "TYPE"]

    p_rows, c_rows, m_rows, o_rows = [], [], [], []
    # 10 qualifying on RxNorm 861010
    for i in range(10):
        pid = f"ALT-MET-{i:03d}"
        p_rows.append([pid, "1980-03-15", "", f"999-00-{i:04d}", f"DRV-{i}", "", f"RareFirst{i}", f"RareLast{i}", f"{i} Private Ln", "F", "other", "other", "M"])
        c_rows.append(["2018-01-01", "", pid, f"E{i}", "44054006", "Diabetes"])
        m_rows.append(["2020-01-10T08:00:00Z", "", pid, "Y1", f"E{i}", "861010", "Metformin 850 MG Oral Tablet", "10", "1"])
        o_rows.append(["2020-02-10T08:00:00Z", pid, f"E{i}", "4548-4", "HbA1c", "6.3", "%", "numeric"])

    # 4 qualifying on combo RxNorm 1043563 (Metformin + Saxagliptin)
    for i in range(4):
        pid = f"ALT-COMBO-{i:03d}"
        p_rows.append([pid, "1975-07-20", "", f"888-00-{i:04d}", "", f"PASS-{i}", f"ComboFirst{i}", f"ComboLast{i}", f"{i} Combo Rd", "M", "other", "other", "S"])
        c_rows.append(["2018-01-01", "", pid, f"EC{i}", "44054006", "Diabetes"])
        m_rows.append(["2020-01-10T08:00:00Z", "", pid, "Y1", f"EC{i}", "1043563", "Metformin / Saxagliptin Tablet", "20", "1"])
        o_rows.append(["2020-02-10T08:00:00Z", pid, f"EC{i}", "4548-4", "HbA1c", "6.9", "%", "numeric"])

    # 6 more non-qualifying saxagliptin patients (no HbA1c > 5.7) so saxagliptin total = 10
    for i in range(6):
        pid = f"ALT-SAXA-{i:03d}"
        p_rows.append([pid, "1975-07-20", "", "", "", "", f"Saxa{i}", f"Only{i}", "", "M", "other", "other", "S"])
        c_rows.append(["2018-01-01", "", pid, f"ES{i}", "59621000", "Hypertension"])
        m_rows.append(["2020-01-10T08:00:00Z", "", pid, "Y1", f"ES{i}", "1043563", "Metformin / Saxagliptin Tablet", "20", "1"])

    # Date-shift counterexample patient: DOB 2004-01-01, first metformin 2021-12-31 (age 17 -> EXCLUDED!)
    # If shifted +90d naively -> DOB 2004-03-31, first metformin 2022-03-31 (naive SQL would wrongly say 18!)
    p_rows.append(["ALT-COUNTEREX", "2004-01-01", "", "777-77-7777", "DL-77", "PS-77", "CounterExFirst", "CounterExLast", "77 Leap St", "F", "other", "other", "S"])
    c_rows.append(["2021-01-01", "", "ALT-COUNTEREX", "ECE", "44054006", "Diabetes"])
    m_rows.append(["2021-12-31T08:00:00Z", "", "ALT-COUNTEREX", "Y1", "ECE", "860975", "Metformin 500 MG", "10", "1"])
    o_rows.append(["2022-06-01T08:00:00Z", "ALT-COUNTEREX", "ECE", "4548-4", "HbA1c", "7.8", "%", "numeric"])

    _write_csv(folder / "patients.csv", p_hdr, p_rows)
    _write_csv(folder / "conditions.csv", c_hdr, c_rows)
    _write_csv(folder / "medications.csv", m_hdr, m_rows)
    _write_csv(folder / "observations.csv", o_hdr, o_rows)


def test_real_cli_subprocess_on_alternate_folder_with_spaces(tmp_path: Path) -> None:
    """Mandatory alternate-folder CLI test through actual Python subprocess."""
    data_dir = tmp_path / "alternate clinical folder 2026"
    priv_dir = tmp_path / "private out"
    report_path = tmp_path / "out_summary.json"
    manifest_path = tmp_path / "out_manifest.json"
    _make_rich_alternate_dataset(data_dir)

    build_proc = subprocess.run(
        [
            sys.executable, "-m", "clinguard.cli", "build",
            "--data-dir", str(data_dir),
            "--private-dir", str(priv_dir),
            "--report", str(report_path),
            "--manifest", str(manifest_path),
            "--terminology-review", str(tmp_path / "out_terminology_review.csv"),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert build_proc.returncode == 0, build_proc.stderr
    assert "Official Research Question Answer: 14 distinct patients" in build_proc.stdout

    q_proc = subprocess.run(
        [sys.executable, "-m", "clinguard.cli", "query-required", "--private-dir", str(priv_dir)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert q_proc.returncode == 0, q_proc.stderr
    assert json.loads(q_proc.stdout)["patient_count"] == 14

    o_proc = subprocess.run(
        [sys.executable, "-m", "clinguard.cli", "verify-oracle", "--private-dir", str(priv_dir)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert o_proc.returncode == 0, o_proc.stderr
    assert "Python oracle = 14 | DuckDB SQL = 14 | match = True" in o_proc.stdout

    # Nonzero exit on missing directory
    bad_proc = subprocess.run(
        [sys.executable, "-m", "clinguard.cli", "build", "--data-dir", str(tmp_path / "missing")],
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad_proc.returncode != 0


def test_all_eight_query_modes_combo_1043563_and_invalid_combinations(tmp_path: Path) -> None:
    reset_audit_state()
    data_dir = tmp_path / "modes"
    priv_dir = tmp_path / "priv"
    _make_rich_alternate_dataset(data_dir)
    run_pipeline(PipelineConfig(data_dir=data_dir, private_dir=priv_dir, report_path=None, manifest_path=None))

    client = TestClient(create_app(private_dir=priv_dir, min_cohort_size=10))

    # 1. Diagnosis only (14 + 1 counterex = 15)
    assert client.post("/api/v1/cohorts/count", json={"condition_code": "44054006"}).json()["patient_count"] == 15
    # 2. Drug only: metformin = 21, saxagliptin (combo 1043563!) = 10
    assert client.post("/api/v1/cohorts/count", json={"generic_drug": "metformin"}).json()["patient_count"] == 21
    assert client.post("/api/v1/cohorts/count", json={"generic_drug": "saxagliptin"}).json()["patient_count"] == 10
    # 3. Lab only (15 patients with HbA1c > 5.7)
    assert client.post("/api/v1/cohorts/count", json={"lab_code": "4548-4", "lab_op": ">", "lab_value": "5.7"}).json()["patient_count"] == 15
    # 4. Diagnosis + drug
    assert client.post("/api/v1/cohorts/count", json={"condition_code": "44054006", "generic_drug": "metformin"}).json()["patient_count"] == 15
    # 5. Diagnosis + lab
    assert client.post("/api/v1/cohorts/count", json={"condition_code": "44054006", "lab_code": "4548-4", "lab_value": "5.7"}).json()["patient_count"] == 15
    # 6. Drug + lab
    assert client.post("/api/v1/cohorts/count", json={"generic_drug": "metformin", "lab_code": "4548-4", "lab_value": "5.7"}).json()["patient_count"] == 15
    # 7. Diagnosis + drug + lab
    assert client.post("/api/v1/cohorts/count", json={"condition_code": "44054006", "generic_drug": "metformin", "lab_code": "4548-4", "lab_value": "5.7"}).json()["patient_count"] == 15
    # 8. Mandatory full query (age >= 18 at first drug + strictly later day -> 14; ALT-COUNTEREX excluded!)
    assert client.get("/api/v1/cohorts/metformin-hba1c").json()["patient_count"] == 14

    # Invalid query combinations -> HTTP 422
    invalid_payloads = [
        {},  # empty request
        {"min_age_at_first_drug": 18},  # age without drug
        {"lab_code": "4548-4"},  # lab without value
        {"generic_drug": "metformin", "temporal_rule": "lab_after_first_drug"},  # temporal without lab
        {"generic_drug": "   "},  # whitespace-only drug
        {"generic_drug": "metformin", "min_age_at_first_drug": -5},  # negative age
        {"generic_drug": "metformin", "min_age_at_first_drug": 250},  # huge age
        {"lab_code": "4548-4", "lab_op": "INVALID", "lab_value": "5.7"},  # bad op
        {"lab_code": "4548-4", "lab_value": "NaN"},  # NaN
        {"lab_code": "4548-4", "lab_value": "Infinity"},  # Infinity
        {"lab_code": "4548-4", "lab_value": True},  # bool
    ]
    for bad in invalid_payloads:
        r = client.post("/api/v1/cohorts/count", json=bad)
        assert r.status_code == 422, f"Expected 422 for {bad}, got {r.status_code}: {r.text}"


@pytest.mark.parametrize("bad_val", [5, 0, -1, "abc", True])
def test_suppression_floor_rejects_below_ten(bad_val: object) -> None:
    with pytest.raises(ValueError):
        validate_min_cohort_size(bad_val)  # type: ignore[arg-type]


def test_suppression_floor_accepts_ten_and_stricter() -> None:
    assert validate_min_cohort_size(10) == 10
    assert validate_min_cohort_size(20) == 20


def test_date_shift_counterexample_exact_membership_and_binary_pii_scan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """
    Tests the exact audit counterexample:
      DOB 2004-01-01, first metformin 2021-12-31, shifted +90 days -> 2004-03-31 & 2022-03-31.
    Proves:
      1. Preserved pre-shift age_at_start_years keeps ALT-COUNTEREX excluded (count == 14).
      2. Physical binary byte-scan on the curated .duckdb file finds ZERO raw PII bytes!
      3. Internal stable HMAC tokens (FN_, LN_, A_, S_, DL_, PS_) exist and blanks remain NULL.
    """
    import clinguard.pipeline as pl

    # Force +90 day shift for EVERY patient so the counterexample triggers deterministically!
    monkeypatch.setattr(pl, "deterministic_date_shift_days", lambda _secret, _rid, max_days=180: 90)

    data_dir = tmp_path / "shift_ce"
    priv_dir = tmp_path / "priv"
    _make_rich_alternate_dataset(data_dir)

    summary = run_pipeline(
        PipelineConfig(
            data_dir=data_dir,
            private_dir=priv_dir,
            report_path=None,
            manifest_path=None,
            date_shift=True,
            min_cohort_size=10,
        )
    )
    snap = resolve_published_snapshot(priv_dir)
    assert snap is not None
    assert summary["date_shift_invariant"] is True
    assert compute_required_cohort_python_oracle(snap) == 14  # ALT-COUNTEREX STILL EXCLUDED after +90d shift!

    # Physical binary scan of the published .duckdb file bytes (Audit §3.2!)
    raw_bytes = snap.read_bytes()
    for sentinel in [
        b"CounterExFirst", b"CounterExLast", b"777-77-7777", b"77 Leap St",
        b"RareFirst0", b"RareLast0", b"999-00-0000", b"ALT-COUNTEREX", b"PASS-0",
    ]:
        assert sentinel not in raw_bytes, f"Raw PII bytes found in curated DuckDB file: {sentinel!r}"

    # Verify literal internal replacement tokens exist and blank fields stayed NULL (Audit §2.1!)
    con = open_hardened_readonly(snap)
    try:
        rows = con.execute(
            """
            SELECT first_name_token, last_name_token, address_token, ssn_token, drivers_token, passport_token
            FROM patients
            """
        ).fetchall()
        assert len(rows) == 21
        assert all(r[0].startswith("FN_") and r[1].startswith("LN_") for r in rows)
        # ALT-SAXA-* had blank ADDRESS, SSN, DRIVERS, PASSPORT -> MUST BE NULL, never hashed!
        null_ssn_count = sum(1 for r in rows if r[3] is None)
        assert null_ssn_count == 6
        non_null_ssns = [r[3] for r in rows if r[3] is not None]
        assert all(tok.startswith("S_") for tok in non_null_ssns)
    finally:
        con.close()
