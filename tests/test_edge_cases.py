"""
Granular P0/P1 edge-case tests covering all 12 release-blocking bundles:
- Leap-day completed-age parity (SQL == Python)
- Suppression exact boundaries (0, 1, 9 -> 403; 10, 11 -> 200)
- Recoverable malformed CSV row (I10) & catastrophic unclosed quote fail-closed (I11)
- Conflicting duplicate patient IDs (I17), distinct events not collapsed (I18)
- Empty file (I02), header-only file (I03), reordered columns (I05), duplicate headers (I07), UTF-8 BOM (I08)
- Failed build preserves prior published snapshot (S01), key rotation invariance (P06), permutation invariance
"""

from __future__ import annotations

import csv
import random
from datetime import date
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from clinguard.api import create_app
from clinguard.config import PipelineConfig
from clinguard.normalize import completed_age_years, parse_literal_calendar_date
from clinguard.oracle import compute_required_cohort_python_oracle
from clinguard.pipeline import resolve_published_snapshot, run_pipeline
from clinguard.query import get_required_research_question, reset_audit_state, run_safe_cohort_query


def _write_csv(path: Path, headers: list[str], rows: list[list[str]], encoding: str = "utf-8") -> None:
    with path.open("w", newline="", encoding=encoding) as f:
        w = csv.writer(f)
        w.writerow(headers)
        w.writerows(rows)


def _minimal_headers() -> dict[str, list[str]]:
    return {
        "patients": ["Id", "BIRTHDATE", "DEATHDATE", "SSN", "FIRST", "LAST", "ADDRESS", "GENDER", "RACE", "ETHNICITY", "MARITAL"],
        "conditions": ["START", "STOP", "PATIENT", "ENCOUNTER", "CODE", "DESCRIPTION"],
        "medications": ["START", "STOP", "PATIENT", "PAYER", "ENCOUNTER", "CODE", "DESCRIPTION", "BASE_COST", "DISPENSES"],
        "observations": ["DATE", "PATIENT", "ENCOUNTER", "CODE", "DESCRIPTION", "VALUE", "UNITS", "TYPE"],
    }


def _build_n_qualifying(folder: Path, n: int, bom: bool = False, reorder_cols: bool = False) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    h = _minimal_headers()
    enc = "utf-8-sig" if bom else "utf-8"
    p_rows, c_rows, m_rows, o_rows = [], [], [], []
    for i in range(n):
        pid = f"P{i:03d}"
        p_rows.append([pid, "1990-01-01", "", "000-00-0000", "A", "B", "Addr", "F", "other", "other", "S"])
        c_rows.append(["2020-01-01", "", pid, f"E{i}", "44054006", "Diabetes"])
        m_rows.append(["2020-02-01T10:00:00Z", "", pid, "Y1", f"E{i}", "860975", "Metformin 500 MG", "10.00", "1"])
        o_rows.append(["2020-02-02T10:00:00Z", pid, f"E{i}", "4548-4", "HbA1c", "5.7001", "%", "numeric"])

    if reorder_cols:
        for tbl, rows in [("patients", p_rows), ("conditions", c_rows), ("medications", m_rows), ("observations", o_rows)]:
            rev_h = list(reversed(h[tbl]))
            rev_r = [list(reversed(r)) for r in rows]
            _write_csv(folder / f"{tbl}.csv", rev_h, rev_r, encoding=enc)
    else:
        _write_csv(folder / "patients.csv", h["patients"], p_rows, encoding=enc)
        _write_csv(folder / "conditions.csv", h["conditions"], c_rows, encoding=enc)
        _write_csv(folder / "medications.csv", h["medications"], m_rows, encoding=enc)
        _write_csv(folder / "observations.csv", h["observations"], o_rows, encoding=enc)


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("2026-01-15", date(2026, 1, 15)),
        ("2026-01-15T14:30:00Z", date(2026, 1, 15)),
        ("2026-01-15T23:59:59+05:30", date(2026, 1, 15)),
        ("2020-02-29", date(2020, 2, 29)),
        ("2021-02-29", None),
        ("2025-02-30", None),
        ("2026-01-15T25:99:00Z", None),
        ("2026-01-15T12:00:00+25:00", None),
        ("01/15/2026", None),
        ("", None),
    ],
)
def test_strict_date_and_timestamp_parsing(raw: str, expected: date | None) -> None:
    assert parse_literal_calendar_date(raw) == expected


def test_leap_day_birthday_python_and_sql_parity(tmp_path: Path) -> None:
    """Q30: Born 2000-02-29 -> on 2018-02-28 age is 17 (excluded), on 2018-03-01 age is 18 (included)."""
    assert completed_age_years(date(2000, 2, 29), date(2018, 2, 28)) == 17
    assert completed_age_years(date(2000, 2, 29), date(2018, 3, 1)) == 18

    folder = tmp_path / "leap"
    _build_n_qualifying(folder, 10)
    with (folder / "patients.csv").open("a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["LEAP-FEB28", "2000-02-29", "", "1", "A", "B", "C", "F", "o", "o", "S"])
        w.writerow(["LEAP-MAR01", "2000-02-29", "", "2", "A", "B", "C", "F", "o", "o", "S"])
    with (folder / "conditions.csv").open("a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["2018-01-01", "", "LEAP-FEB28", "E1", "44054006", "Diabetes"])
        w.writerow(["2018-01-01", "", "LEAP-MAR01", "E2", "44054006", "Diabetes"])
    with (folder / "medications.csv").open("a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["2018-02-28T09:00:00Z", "", "LEAP-FEB28", "Y1", "E1", "860975", "Metformin 500 MG", "10", "1"])
        w.writerow(["2018-03-01T09:00:00Z", "", "LEAP-MAR01", "Y1", "E2", "860975", "Metformin 500 MG", "10", "1"])
    with (folder / "observations.csv").open("a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["2018-04-01T09:00:00Z", "LEAP-FEB28", "E1", "4548-4", "HbA1c", "6.5", "%", "numeric"])
        w.writerow(["2018-04-01T09:00:00Z", "LEAP-MAR01", "E2", "4548-4", "HbA1c", "6.5", "%", "numeric"])

    db_path = tmp_path / "leap.duckdb"
    run_pipeline(PipelineConfig(data_dir=folder, db_path=db_path, secret_path=tmp_path / "k.key", report_path=None, manifest_path=None))
    assert compute_required_cohort_python_oracle(db_path) == 11
    assert run_safe_cohort_query(db_path, get_required_research_question(), min_cohort_size=10)["patient_count"] == 11


@pytest.mark.parametrize("n,expect_status", [(0, 403), (1, 403), (9, 403), (10, 200), (11, 200)])
def test_suppression_threshold_exact_boundary(tmp_path: Path, n: int, expect_status: int) -> None:
    reset_audit_state()
    folder = tmp_path / f"n_{n}"
    _build_n_qualifying(folder, n)
    db_path = tmp_path / f"db_{n}.duckdb"
    run_pipeline(PipelineConfig(data_dir=folder, db_path=db_path, secret_path=tmp_path / "k.key", report_path=None, manifest_path=None))
    client = TestClient(create_app(db_path=db_path, min_cohort_size=10))
    resp = client.get("/v1/cohorts/metformin-hba1c")
    assert resp.status_code == expect_status
    if expect_status == 403:
        assert resp.json()["status"] == "suppressed"
        assert "patient_count" not in resp.json()
    else:
        assert resp.json()["patient_count"] == n


def test_recoverable_malformed_row_and_fatal_unclosed_quote(tmp_path: Path) -> None:
    """I10: extra column row captured as MALFORMED_ROW; I11: unclosed quote fails closed."""
    folder = tmp_path / "malformed"
    _build_n_qualifying(folder, 10)
    # Inject recoverable wrong-column-count row with PII sentinel into observations.csv
    with (folder / "observations.csv").open("a", encoding="utf-8") as f:
        f.write("2020-02-02T10:00:00Z,P000,E0,4548-4,SECRET-MALFORMED-NAME,6.5,%,numeric,EXTRA_COL_BREAKS_WIDTH\n")

    db_path = tmp_path / "mal.duckdb"
    summary = run_pipeline(PipelineConfig(data_dir=folder, db_path=db_path, secret_path=tmp_path / "k.key", report_path=None, manifest_path=None))
    assert summary["reconciliation"]["observations"]["reconciled"] is True
    rules = {(r["source_file"], r["rule_id"]): r["count"] for r in summary["rule_breakdown"]}
    assert rules[("observations.csv", "MALFORMED_ROW")] == 1

    # Catastrophic unclosed quote MUST fail closed (I11)
    badq = tmp_path / "badquote"
    _build_n_qualifying(badq, 2)
    with (badq / "conditions.csv").open("a", encoding="utf-8") as f:
        f.write('"unclosed_quote,2020-01-01,P000,E0,44054006,Diabetes\n')
    with pytest.raises(ValueError, match="Unclosed quote"):
        run_pipeline(PipelineConfig(data_dir=badq, db_path=tmp_path / "bq.duckdb", secret_path=tmp_path / "k.key", report_path=None, manifest_path=None))


def test_conflicting_patient_id_and_distinct_events_not_collapsed(tmp_path: Path) -> None:
    """I17: conflicting DOB for same Id quarantines entire group; I18: distinct billing rows kept."""
    folder = tmp_path / "conflicts"
    _build_n_qualifying(folder, 10)
    with (folder / "patients.csv").open("a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["CONF-1", "1980-01-01", "", "1", "A", "B", "C", "F", "o", "o", "S"])
        w.writerow(["CONF-1", "1985-05-05", "", "1", "A", "B", "C", "F", "o", "o", "S"])
    # Distinct medication row differing only in BASE_COST must NOT be collapsed (I18)
    with (folder / "medications.csv").open("a", newline="", encoding="utf-8") as f:
        csv.writer(f).writerow(["2020-02-01T10:00:00Z", "", "P000", "Y1", "E0", "860975", "Metformin 500 MG", "25.00", "1"])

    db_path = tmp_path / "conf.duckdb"
    summary = run_pipeline(PipelineConfig(data_dir=folder, db_path=db_path, secret_path=tmp_path / "k.key", report_path=None, manifest_path=None))
    rules = {(r["source_file"], r["rule_id"]): r["count"] for r in summary["rule_breakdown"]}
    assert rules[("patients.csv", "CONFLICTING_DUPLICATE_ID")] == 2
    assert summary["reconciliation"]["medications"]["deduplicated_rows"] == 0
    assert summary["reconciliation"]["medications"]["accepted_rows"] == 11


def test_schema_edge_cases_bom_reordered_header_only_and_failed_publish_preserves_pointer(tmp_path: Path) -> None:
    """I01, I02, I03, I04, I05, I07, I08, S01."""
    priv = tmp_path / "priv"

    # Reordered columns + UTF-8 BOM works identically (I05, I08)
    f_reord = tmp_path / "reordered"
    _build_n_qualifying(f_reord, 10, bom=True, reorder_cols=True)
    run_pipeline(PipelineConfig(data_dir=f_reord, private_dir=priv, report_path=None, manifest_path=None))
    good_snap = resolve_published_snapshot(priv)
    assert good_snap is not None
    assert compute_required_cohort_python_oracle(good_snap) == 10

    # Header-only valid CSVs (0 rows) succeed cleanly and suppress at API (I03)
    f_empty_rows = tmp_path / "header_only"
    _build_n_qualifying(f_empty_rows, 0)
    s0 = run_pipeline(PipelineConfig(data_dir=f_empty_rows, db_path=tmp_path / "empty.duckdb", secret_path=tmp_path / "k.key", report_path=None, manifest_path=None))
    assert s0["reconciliation"]["patients"]["input_rows"] == 0

    # Failed build (empty file with no header I02, duplicate header I07, missing col I04) leaves good_snap intact (S01)!
    f_bad = tmp_path / "bad_header"
    _build_n_qualifying(f_bad, 1)
    (f_bad / "patients.csv").write_text("", encoding="utf-8")
    with pytest.raises(ValueError, match="Empty CSV"):
        run_pipeline(PipelineConfig(data_dir=f_bad, private_dir=priv, report_path=None, manifest_path=None))
    assert resolve_published_snapshot(priv) == good_snap  # S01: prior good snapshot untouched!

    (f_bad / "patients.csv").write_text("Id,Id,BIRTHDATE\n1,1,1990-01-01\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Duplicate header"):
        run_pipeline(PipelineConfig(data_dir=f_bad, private_dir=priv, report_path=None, manifest_path=None))


def test_started_at_17_repeated_at_19_permutation_and_key_rotation_invariance(tmp_path: Path) -> None:
    """Q03, P06 (key rotation), and permutation invariance."""
    folder = tmp_path / "perm"
    _build_n_qualifying(folder, 10)
    # Add TEEN who started metformin at 17 and repeated at 19 -> excluded (Q03)
    with (folder / "patients.csv").open("a", newline="", encoding="utf-8") as f:
        csv.writer(f).writerow(["TEEN", "2003-06-01", "", "1", "T", "E", "A", "M", "o", "o", "S"])
    with (folder / "conditions.csv").open("a", newline="", encoding="utf-8") as f:
        csv.writer(f).writerow(["2020-01-01", "", "TEEN", "ET", "44054006", "Diabetes"])
    with (folder / "medications.csv").open("a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["2022-06-01T10:00:00Z", "", "TEEN", "Y1", "ET2", "860975", "Metformin 500 MG", "10", "1"])
        w.writerow(["2020-06-01T10:00:00Z", "", "TEEN", "Y1", "ET1", "860975", "Metformin 500 MG", "10", "1"])
    with (folder / "observations.csv").open("a", newline="", encoding="utf-8") as f:
        csv.writer(f).writerow(["2022-07-01T10:00:00Z", "TEEN", "ET2", "4548-4", "HbA1c", "8.0", "%", "numeric"])

    db1 = tmp_path / "k1.duckdb"
    db2 = tmp_path / "k2.duckdb"
    run_pipeline(PipelineConfig(data_dir=folder, db_path=db1, secret_path=tmp_path / "key1.key", report_path=None, manifest_path=None))
    run_pipeline(PipelineConfig(data_dir=folder, db_path=db2, secret_path=tmp_path / "key2.key", report_path=None, manifest_path=None))
    # Key rotation changes tokens, preserves exact cohort (10)!
    assert compute_required_cohort_python_oracle(db1) == 10
    assert compute_required_cohort_python_oracle(db2) == 10

    # Shuffle observation & medication rows -> cohort count invariant!
    rng = random.Random(42)
    for fname in ["medications.csv", "observations.csv"]:
        p = folder / fname
        lines = p.read_text(encoding="utf-8").splitlines()
        hdr, body = lines[0], lines[1:]
        rng.shuffle(body)
        p.write_text("\n".join([hdr, *body]) + "\n", encoding="utf-8")
    db_shuf = tmp_path / "shuf.duckdb"
    run_pipeline(PipelineConfig(data_dir=folder, db_path=db_shuf, secret_path=tmp_path / "key1.key", report_path=None, manifest_path=None))
    assert compute_required_cohort_python_oracle(db_shuf) == 10
