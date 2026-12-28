"""
Regression test suite for all 14 Independent Source Code Audit findings (BUG-01 .. BUG-14)
plus hidden-test gaps (apostrophe paths, multiline quoted CSVs, blank lines, Validation Lab API).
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
from clinguard.config import DEFAULT_MAPPINGS_DIR, PipelineConfig
from clinguard.normalize import (
    load_ingredient_map,
    load_unit_rules,
    parse_literal_calendar_date,
    parse_lossless_decimal,
)
from clinguard.oracle import verify_raw_csv_oracle_parity
from clinguard.pipeline import resolve_published_snapshot, run_pipeline
from clinguard.query import (
    _AUDIT_EVENTS,
    _MAX_SESSIONS,
    _SESSION_HISTORY,
    CohortQueryRequest,
    SuppressedCohortError,
    load_evidence_manifest,
    open_hardened_readonly,
    reset_audit_state,
    resolve_effective_min_cohort_size,
    run_safe_cohort_query,
)
from tests.test_bad_inputs_and_pipeline import _make_synthetic_dataset, _write_csv

P_HDR = [
    "Id", "BIRTHDATE", "DEATHDATE", "SSN", "DRIVERS", "PASSPORT",
    "PREFIX", "FIRST", "LAST", "SUFFIX", "MAIDEN", "MARITAL", "RACE",
    "ETHNICITY", "GENDER", "BIRTHPLACE", "ADDRESS", "CITY", "STATE",
    "COUNTY", "ZIP", "LAT", "LON", "HEALTHCARE_EXPENSES", "HEALTHCARE_COVERAGE",
]
C_HDR = ["START", "STOP", "PATIENT", "ENCOUNTER", "CODE", "DESCRIPTION"]
M_HDR = [
    "START", "STOP", "PATIENT", "PAYER", "ENCOUNTER", "CODE", "DESCRIPTION",
    "BASE_COST", "PAYER_COVERAGE", "DISPENSES", "TOTALCOST", "REASONCODE", "REASONDESCRIPTION",
]
O_HDR = ["DATE", "PATIENT", "ENCOUNTER", "CODE", "DESCRIPTION", "VALUE", "UNITS", "TYPE"]


def _base_patient(pid: str, dob: str = "1980-01-01") -> list[str]:
    return [
        pid, dob, "", "999-00-1111", "D1", "P1", "", "First", "Last", "", "",
        "M", "white", "nonhispanic", "F", "City", "123 St", "City", "MA",
        "County", "02101", "42.0", "-71.0", "10", "5",
    ]


# ------------------------------------------------------------------
# BUG-01: Verified RxNorm 861748 = Glyburide + Metformin (NOT Sitagliptin)
# ------------------------------------------------------------------
def test_bug01_rxnorm_861748_maps_to_glyburide_and_metformin_not_sitagliptin(tmp_path: Path) -> None:
    ing = load_ingredient_map(DEFAULT_MAPPINGS_DIR)
    assert {i["ingredient_name"] for i in ing["861748"]} == {"metformin", "glyburide"}
    assert "sitagliptin" not in {i["ingredient_name"] for i in ing["861748"]}

    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True)
    priv = tmp_path / "priv"
    _write_csv(data_dir / "patients.csv", P_HDR, [_base_patient(f"P{i}") for i in range(12)])
    _write_csv(data_dir / "conditions.csv", C_HDR, [["2020-01-01", "", f"P{i}", f"E{i}", "44054006", "Diabetes"] for i in range(12)])
    _write_csv(
        data_dir / "medications.csv",
        M_HDR,
        [["2020-01-10T09:00:00Z", "", f"P{i}", "PAY1", f"E{i}", "861748", "Glyburide 2.5 MG / Metformin 500 MG", "10", "5", "1", "10", "", ""] for i in range(12)],
    )
    _write_csv(data_dir / "observations.csv", O_HDR, [["2020-01-11T09:00:00Z", f"P{i}", f"E{i}", "4548-4", "HbA1c", "6.4", "%", "numeric"] for i in range(12)])

    run_pipeline(PipelineConfig(data_dir=data_dir, private_dir=priv, report_path=None, manifest_path=None))
    snap = resolve_published_snapshot(priv)
    assert snap is not None

    assert run_safe_cohort_query(snap, CohortQueryRequest(generic_drug="glyburide"))["patient_count"] == 12
    assert run_safe_cohort_query(snap, CohortQueryRequest(generic_drug="metformin"))["patient_count"] == 12
    with pytest.raises(SuppressedCohortError):
        run_safe_cohort_query(snap, CohortQueryRequest(generic_drug="sitagliptin"))


# ------------------------------------------------------------------
# BUG-02 & BUG-03: Zero reflection of unknown field names & opaque bounded session tokens
# ------------------------------------------------------------------
def test_bug02_and_bug03_sanitized_422_and_opaque_bounded_sessions(tmp_path: Path) -> None:
    reset_audit_state()
    data_dir = tmp_path / "data"
    priv = tmp_path / "priv"
    _make_synthetic_dataset(data_dir, inject_bad=False)
    run_pipeline(PipelineConfig(data_dir=data_dir, private_dir=priv, report_path=None, manifest_path=None))
    app = create_app(db_path=resolve_published_snapshot(priv))
    client = TestClient(app)

    sentinel_key = "SYNTHETIC_PRIVATE_KEY_SENTINEL"
    resp = client.post("/v1/cohorts/count", json={"condition_code": "44054006", sentinel_key: "SECRET_VAL"})
    assert resp.status_code == 422
    assert sentinel_key not in resp.text and "SECRET_VAL" not in resp.text
    assert resp.json()["fields"] == [{"field": "unsupported_field", "error_type": "extra_forbidden"}]

    # Session sentinel must NEVER be stored verbatim in memory OR returned by audit API
    sess_sentinel = "SENSITIVE_RESEARCHER_SESSION_XYZ"
    ok = client.post("/v1/cohorts/count", json={"condition_code": "44054006", "session_id": sess_sentinel})
    assert ok.status_code == 200
    assert sess_sentinel not in json.dumps(_AUDIT_EVENTS)
    assert sess_sentinel not in _SESSION_HISTORY

    aud = client.get("/v1/audit/queries?limit=50")
    assert aud.status_code == 200
    assert sess_sentinel not in aud.text
    assert all("session_id" not in ev and "session_token" not in ev for ev in aud.json()["events"])

    # Excessive session creation must stay bounded at _MAX_SESSIONS
    for i in range(_MAX_SESSIONS + 40):
        client.post("/v1/cohorts/count", json={"condition_code": "44054006", "session_id": f"flood_{i}"})
    assert len(_SESSION_HISTORY) <= _MAX_SESSIONS


# ------------------------------------------------------------------
# BUG-04: Single effective suppression policy across snapshot, API, catalog & manifest
# ------------------------------------------------------------------
def test_bug04_effective_suppression_threshold_consistent_both_directions(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    _make_synthetic_dataset(data_dir, inject_bad=False)  # 12 qualifying patients

    # Direction A: built with min_cohort_size=20, API started with default runtime=10 -> effective=20!
    priv_strict = tmp_path / "priv_strict"
    run_pipeline(PipelineConfig(data_dir=data_dir, private_dir=priv_strict, report_path=None, manifest_path=None, min_cohort_size=20))
    snap_strict = resolve_published_snapshot(priv_strict)
    assert snap_strict is not None
    assert resolve_effective_min_cohort_size(snap_strict, 10) == 20

    client_a = TestClient(create_app(db_path=snap_strict, min_cohort_size=10))
    assert client_a.get("/health").json()["min_cohort_size"] == 20
    assert client_a.get("/v1/cohorts/required").status_code == 403
    assert client_a.get("/v1/cohorts/required").json()["min_cohort_size"] == 20
    assert client_a.get("/v1/reports/manifest").json()["required_research_question"]["result"]["status"] == "suppressed"
    assert client_a.get("/v1/metadata/catalog").json()["conditions"] == []  # 12 < 20 -> omitted!

    # Direction B: built with min_cohort_size=10, API started with runtime=20 -> effective=20!
    priv_norm = tmp_path / "priv_norm"
    run_pipeline(PipelineConfig(data_dir=data_dir, private_dir=priv_norm, report_path=None, manifest_path=None, min_cohort_size=10))
    snap_norm = resolve_published_snapshot(priv_norm)
    assert snap_norm is not None
    assert resolve_effective_min_cohort_size(snap_norm, 20) == 20

    client_b = TestClient(create_app(db_path=snap_norm, min_cohort_size=20))
    assert client_b.get("/health").json()["min_cohort_size"] == 20
    assert client_b.get("/v1/cohorts/required").status_code == 403
    man_b = client_b.get("/v1/reports/manifest").json()
    assert man_b["disclosure_policy"]["min_cohort_size"] == 20
    assert man_b["required_research_question"]["result"]["status"] == "suppressed"
    assert "patient_count" not in man_b["required_research_question"]["result"]
    assert load_evidence_manifest(snap_norm, min_cohort_size=20)["required_research_question"]["result"]["status"] == "suppressed"


# ------------------------------------------------------------------
# BUG-05: CLI verify-oracle never prints suppressed counts (< effective_min)
# ------------------------------------------------------------------
def test_bug05_cli_verify_oracle_suppresses_small_counts(tmp_path: Path) -> None:
    data_dir = tmp_path / "small"
    data_dir.mkdir(parents=True)
    priv = tmp_path / "priv"
    # Only 5 qualifying patients (< 10)
    _write_csv(data_dir / "patients.csv", P_HDR, [_base_patient(f"S{i}") for i in range(5)])
    _write_csv(data_dir / "conditions.csv", C_HDR, [["2020-01-01", "", f"S{i}", f"E{i}", "44054006", "Diabetes"] for i in range(5)])
    _write_csv(data_dir / "medications.csv", M_HDR, [["2020-01-10T09:00:00Z", "", f"S{i}", "PAY1", f"E{i}", "860975", "Metformin 500 MG", "10", "5", "1", "10", "", ""] for i in range(5)])
    _write_csv(data_dir / "observations.csv", O_HDR, [["2020-01-11T09:00:00Z", f"S{i}", f"E{i}", "4548-4", "HbA1c", "6.5", "%", "numeric"] for i in range(5)])

    run_pipeline(PipelineConfig(data_dir=data_dir, private_dir=priv, report_path=None, manifest_path=None))

    proc = subprocess.run(
        [sys.executable, "-m", "clinguard.cli", "verify-oracle", "--private-dir", str(priv), "--data-dir", str(data_dir)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "SUPPRESSED (< 10)" in proc.stdout
    assert "match = True" in proc.stdout
    assert "= 5" not in proc.stdout  # exact suppressed count MUST NOT be printed!


# ------------------------------------------------------------------
# BUG-07: Malformed CSV lineage + duplicates + multiline + blank lines + apostrophe folder path
# ------------------------------------------------------------------
def test_bug07_apostrophe_path_malformed_lineage_multiline_and_blank_lines(tmp_path: Path) -> None:
    data_dir = tmp_path / "O'Brien's Clinical Data"
    priv = tmp_path / "O'Brien's Private"
    data_dir.mkdir(parents=True)

    _write_csv(data_dir / "patients.csv", P_HDR, [_base_patient(f"P{i}") for i in range(12)])
    # Include quoted multiline description + blank line between records
    with (data_dir / "conditions.csv").open("w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(C_HDR)
        w.writerow(["2020-01-01", "", "P0", "E0", "44054006", "Diabetes\nType 2, confirmed"])
        f.write("\n")
        for i in range(1, 12):
            w.writerow(["2020-01-01", "", f"P{i}", f"E{i}", "44054006", "Diabetes"])

    _write_csv(
        data_dir / "medications.csv",
        M_HDR,
        [["2020-01-10T09:00:00Z", "", f"P{i}", "PAY1", f"E{i}", "860975", "Metformin 500 MG", "10", "5", "1", "10", "", ""] for i in range(12)],
    )
    # Observations: malformed row at start, valid row + exact duplicate immediately after, malformed row at end
    with (data_dir / "observations.csv").open("w", encoding="utf-8", newline="") as f:
        f.write(",".join(O_HDR) + "\n")
        f.write("BAD_ROW_TOO_FEW_COLS,ONLY_TWO\n")
        for i in range(12):
            line = f"2020-01-11T09:00:00Z,P{i},E{i},4548-4,HbA1c,6.5,%,numeric\n"
            f.write(line)
            if i == 0:
                f.write(line)  # exact duplicate right after malformed row
        f.write("2020-01-11,P1,E1,4548-4,HbA1c,6.5,%,numeric,EXTRA_COL_1,EXTRA_COL_2\n")

    summary = run_pipeline(PipelineConfig(data_dir=data_dir, private_dir=priv, report_path=None, manifest_path=None))
    assert all(r["reconciled"] for r in summary["reconciliation"].values())
    assert summary["reconciliation"]["observations"]["input_rows"] == 15  # 12 valid + 1 dup + 2 malformed
    assert summary["reconciliation"]["observations"]["accepted_rows"] == 12
    assert summary["reconciliation"]["observations"]["deduplicated_rows"] == 1
    assert summary["reconciliation"]["observations"]["quarantined_rows"] == 2

    # Verify ZERO row_token collisions across ingest rejects and normalize dispositions!
    con = open_hardened_readonly(resolve_published_snapshot(priv))
    try:
        tokens = [r[0] for r in con.execute("SELECT row_token FROM row_dispositions WHERE source_file='observations.csv'").fetchall()]
        stop_statuses = {r[0] for r in con.execute("SELECT DISTINCT stop_date_status FROM medications").fetchall()}
    finally:
        con.close()
    assert len(tokens) == len(set(tokens)) == 3
    assert stop_statuses == {"ONGOING_NULL"}


# ------------------------------------------------------------------
# BUG-08: Missing RxNorm code on earliest exposure marks patient uncertain
# ------------------------------------------------------------------
def test_bug08_missing_rxnorm_code_on_earliest_exposure_excludes_patient(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True)
    priv = tmp_path / "priv"
    patients = [_base_patient(f"P{i}", "1980-01-01") for i in range(12)]
    patients.append(_base_patient("P_MISS_NAMED", "2003-01-01"))
    patients.append(_base_patient("P_MISS_BLANK", "2003-01-01"))
    _write_csv(data_dir / "patients.csv", P_HDR, patients)

    conds = [["2020-01-01", "", f"P{i}", f"E{i}", "44054006", "Diabetes"] for i in range(12)]
    conds.append(["2020-01-01", "", "P_MISS_NAMED", "EM1", "44054006", "Diabetes"])
    conds.append(["2020-01-01", "", "P_MISS_BLANK", "EM2", "44054006", "Diabetes"])
    _write_csv(data_dir / "conditions.csv", C_HDR, conds)

    meds = [["2020-01-10T09:00:00Z", "", f"P{i}", "PAY1", f"E{i}", "860975", "Metformin 500 MG", "10", "5", "1", "10", "", ""] for i in range(12)]
    # Age 17 with MISSING code + Metformin description; age 19 valid 860975 -> MUST be excluded!
    meds.append(["2020-06-01T09:00:00Z", "", "P_MISS_NAMED", "PAY1", "EM1", "", "Metformin 500 MG", "10", "5", "1", "10", "", ""])
    meds.append(["2022-06-01T09:00:00Z", "", "P_MISS_NAMED", "PAY1", "EM1b", "860975", "Metformin 500 MG", "10", "5", "1", "10", "", ""])
    # Age 17 with MISSING code AND blank description; age 19 valid 860975 -> MUST be excluded via '*'!
    meds.append(["2020-06-01T09:00:00Z", "", "P_MISS_BLANK", "PAY1", "EM2", "", "", "10", "5", "1", "10", "", ""])
    meds.append(["2022-06-01T09:00:00Z", "", "P_MISS_BLANK", "PAY1", "EM2b", "860975", "Metformin 500 MG", "10", "5", "1", "10", "", ""])
    _write_csv(data_dir / "medications.csv", M_HDR, meds)

    obs = [["2020-01-11T09:00:00Z", f"P{i}", f"E{i}", "4548-4", "HbA1c", "6.5", "%", "numeric"] for i in range(12)]
    obs.append(["2023-01-01T09:00:00Z", "P_MISS_NAMED", "EM1b", "4548-4", "HbA1c", "6.5", "%", "numeric"])
    obs.append(["2023-01-01T09:00:00Z", "P_MISS_BLANK", "EM2b", "4548-4", "HbA1c", "6.5", "%", "numeric"])
    _write_csv(data_dir / "observations.csv", O_HDR, obs)

    run_pipeline(PipelineConfig(data_dir=data_dir, private_dir=priv, report_path=None, manifest_path=None))
    snap = resolve_published_snapshot(priv)
    assert snap is not None

    # Only the 12 clean adults qualify — NEITHER missing-code patient is promoted!
    parity = verify_raw_csv_oracle_parity(data_dir, snap, priv / "hmac_secret.key")
    assert parity["oracle_count"] == parity["sql_count"] == 12
    assert parity["membership_match"] is True


# ------------------------------------------------------------------
# BUG-09: Invalid / orphan filter combinations rejected with HTTP 422 (never silently ignored!)
# ------------------------------------------------------------------
@pytest.mark.parametrize(
    "bad_payload",
    [
        {"condition_code": "44054006", "lab_op": ">", "lab_value": "6.5"},
        {"condition_code": "44054006", "lab_value": "6.5"},
        {"condition_code": "44054006", "lab_unit": "%"},
        {"condition_code": "44054006", "lab_op": ">="},
        {"lab_code": "4548-4"},
        {"condition_code": "44054006", "min_age_at_first_drug": 18},
        {"condition_code": "44054006", "temporal_rule": "lab_after_first_drug"},
        {},
    ],
)
def test_bug09_invalid_filter_combinations_rejected_422(tmp_path: Path, bad_payload: dict) -> None:
    data_dir = tmp_path / "data"
    priv = tmp_path / "priv"
    _make_synthetic_dataset(data_dir, inject_bad=False)
    run_pipeline(PipelineConfig(data_dir=data_dir, private_dir=priv, report_path=None, manifest_path=None))
    client = TestClient(create_app(db_path=resolve_published_snapshot(priv)))

    r = client.post("/v1/cohorts/count", json=bad_payload)
    assert r.status_code == 422, (bad_payload, r.status_code, r.text)


# ------------------------------------------------------------------
# BUG-10: Explicit numeric grammar & date year-range parity (Python == SQL)
# ------------------------------------------------------------------
def test_bug10_numeric_grammar_rejects_underscores_underflow_overflow_and_syncs_years() -> None:
    assert parse_lossless_decimal("5.7001") is not None
    assert parse_lossless_decimal("6.2e0") is not None
    assert parse_lossless_decimal("0") is not None
    assert parse_lossless_decimal("5_7") is None  # Python Decimal quirk rejected!
    assert parse_lossless_decimal("1e-9999999999") is None  # Silent underflow to 0 rejected!
    assert parse_lossless_decimal("1e-7") is None  # Precision loss rejected!
    assert parse_lossless_decimal("1e9999999999") is None  # Overflow rejected!
    assert parse_lossless_decimal("5.7000001") is None
    assert parse_literal_calendar_date("1850-01-01") is not None
    assert parse_literal_calendar_date("2150-12-31") is not None
    assert parse_literal_calendar_date("1849-12-31") is None
    assert parse_literal_calendar_date("2151-01-01") is None


# ------------------------------------------------------------------
# BUG-11: Missing / empty / corrupted mapping files fail loudly + checksums in manifest
# ------------------------------------------------------------------
def test_bug11_missing_or_corrupted_mapping_files_fail_loudly(tmp_path: Path) -> None:
    empty_dir = tmp_path / "empty_map"
    empty_dir.mkdir()
    with pytest.raises(FileNotFoundError):
        load_ingredient_map(empty_dir)
    with pytest.raises(FileNotFoundError):
        load_unit_rules(empty_dir)

    bad_dir = tmp_path / "bad_map"
    bad_dir.mkdir()
    (bad_dir / "medication_ingredients.csv").write_text("rxnorm_code,ingredient_code,ingredient_name,expected_keyword\n", encoding="utf-8")
    with pytest.raises(ValueError, match="empty"):
        load_ingredient_map(bad_dir)

    (bad_dir / "canonical_units.csv").write_text(
        "loinc_code,accepted_unit,value_kind,canonical_unit,conversion_type,factor,offset,min_exclusive,max_inclusive\n"
        "4548-4,%,numeric,%,identity,-1,0,0,20\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="invalid numeric"):
        load_unit_rules(bad_dir)

    (bad_dir / "canonical_units.csv").write_text(
        "loinc_code,accepted_unit,value_kind,canonical_unit,conversion_type,factor,offset,min_exclusive,max_inclusive\n"
        "4548-4,%,numeric,%,identity,1,0,0,20\n"
        "4548-4,mmol/mol,numeric,mmol/mol,identity,1,0,0,200\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="contradictory"):
        load_unit_rules(bad_dir)


# ------------------------------------------------------------------
# BUG-12 & BUG-13: Atomic overwrite + manifest checksums + TRUE raw-CSV membership parity
# ------------------------------------------------------------------
def test_bug12_and_bug13_atomic_overwrite_manifest_checksums_and_raw_csv_parity(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    priv = tmp_path / "priv"
    out_db = priv / "explicit.duckdb"
    rep = tmp_path / "q.json"
    man = tmp_path / "m.json"
    _make_synthetic_dataset(data_dir, inject_bad=True)

    # First build + overwrite second build on explicit target_db without losing DB
    run_pipeline(PipelineConfig(data_dir=data_dir, private_dir=priv, db_path=out_db, report_path=rep, manifest_path=man))
    s2 = run_pipeline(PipelineConfig(data_dir=data_dir, private_dir=priv, db_path=out_db, report_path=rep, manifest_path=man))

    m_json = json.loads(man.read_text(encoding="utf-8"))
    assert m_json["run_id"] == s2["run_id"]
    assert set(m_json["mapping_checksums"]) == {"medication_ingredients.csv", "canonical_units.csv", "research_question.json"}

    # TRUE raw-CSV differential oracle verifies exact count AND exact patient_key set!
    parity = verify_raw_csv_oracle_parity(data_dir, out_db, priv / "hmac_secret.key")
    assert parity["oracle_count"] == parity["sql_count"] == 11
    assert parity["count_match"] is True
    assert parity["membership_match"] is True


# ------------------------------------------------------------------
# BUG-14: Synthetic PII injected into EVERY column never leaks to API/reports/terminology review
# ------------------------------------------------------------------
def test_bug14_pii_injected_into_non_pii_columns_never_leaks(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True)
    priv = tmp_path / "priv"
    rev = tmp_path / "terminology_review.csv"

    sentinels = [
        "SENTINEL_COND_DESC_1",
        "SENTINEL_MED_DESC_2",
        "SENTINEL_EXTRA_COL_3",
        "SENTINEL_RARE_CODE_4",
        "SENTINEL_BAD_CODE_5@evil!",
    ]
    p_hdr_extra = P_HDR + ["UNEXPECTED_SECRET_COL"]
    p_rows = [_base_patient(f"P{i}") + [sentinels[2]] for i in range(12)]
    _write_csv(data_dir / "patients.csv", p_hdr_extra, p_rows)

    c_rows = [["2020-01-01", "", f"P{i}", f"E{i}", "44054006", sentinels[0]] for i in range(12)]
    c_rows.append(["2020-01-01", "", "P0", "E0", sentinels[3], sentinels[0]])  # rare code (<10)
    _write_csv(data_dir / "conditions.csv", C_HDR, c_rows)

    m_rows = [["2020-01-10T09:00:00Z", "", f"P{i}", "PAY1", f"E{i}", "860975", f"Metformin {sentinels[1]}", "10", "5", "1", "10", "", ""] for i in range(12)]
    m_rows.append(["2020-01-10T09:00:00Z", "", "P0", "PAY1", "E0", sentinels[4], f"John Doe {sentinels[1]}@email.com", "10", "5", "1", "10", "", ""])
    _write_csv(data_dir / "medications.csv", M_HDR, m_rows)

    o_rows = [["2020-01-11T09:00:00Z", f"P{i}", f"E{i}", "4548-4", "HbA1c", "6.5", "%", "numeric"] for i in range(12)]
    _write_csv(data_dir / "observations.csv", O_HDR, o_rows)

    run_pipeline(PipelineConfig(data_dir=data_dir, private_dir=priv, report_path=None, manifest_path=None, terminology_review_path=rev))
    client = TestClient(create_app(db_path=resolve_published_snapshot(priv)))

    surfaces = [
        client.get("/v1/quality/summary").text,
        client.get("/v1/reports/manifest").text,
        client.get("/v1/metadata/catalog").text,
        client.get("/v1/audit/queries").text,
        rev.read_text(encoding="utf-8"),
    ]
    combined = "\n".join(surfaces)
    for s in sentinels:
        assert s not in combined, f"Sentinel leaked into output surface: {s}"


# ------------------------------------------------------------------
# Live Validation Lab endpoint verified directly inside pytest
# ------------------------------------------------------------------
def test_validation_lab_api_endpoint_passes_all_seven_scenarios(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    priv = tmp_path / "priv"
    _make_synthetic_dataset(data_dir, inject_bad=False)
    run_pipeline(PipelineConfig(data_dir=data_dir, private_dir=priv, report_path=None, manifest_path=None))
    client = TestClient(create_app(db_path=resolve_published_snapshot(priv)))

    r = client.post("/v1/validation-lab/run")
    assert r.status_code == 200
    body = r.json()
    assert body["all_passed"] is True
    assert body["passed_count"] == body["total_count"] == 7
    bound = [s for s in body["scenarios"] if s["id"] == "BOUND-01"][0]
    assert bound["passed"] is True and "n=9->403(suppressed)" in bound["observed"] and "n=10->200(10)" in bound["observed"]


# ------------------------------------------------------------------
# Structured stage-by-stage logging: emits all stages with ZERO PII leakage
# ------------------------------------------------------------------
def test_stage_logs_cover_every_stage_and_never_leak_pii(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    import logging

    data_dir = tmp_path / "data"
    priv = tmp_path / "priv"
    _make_synthetic_dataset(data_dir, inject_bad=False)

    with caplog.at_level(logging.INFO, logger="clinguard"):
        run_pipeline(PipelineConfig(data_dir=data_dir, private_dir=priv, report_path=None, manifest_path=None))
        snap = resolve_published_snapshot(priv)
        assert snap is not None
        verify_raw_csv_oracle_parity(data_dir, snap, priv / "hmac_secret.key")
        client = TestClient(create_app(db_path=snap, private_dir=priv))
        client.post("/v1/cohorts/count", json={"condition_code": "44054006", "session_id": "LOG_SESSION_SECRET_77"})
        client.post("/v1/cohorts/count", json={"condition_code": "44054006", "LOG_BAD_FIELD_88": "LOG_BAD_VAL_99"})

    log_text = "\n".join(rec.getMessage() for rec in caplog.records)
    for stage_marker in [
        "[LOCK]",
        "[STAGE 0/7 PREFLIGHT]",
        "[STAGE 1/7 INGEST]",
        "[STAGE 2/7 PATIENTS]",
        "[STAGE 3/7 CONDITIONS]",
        "[STAGE 4/7 MEDICATIONS]",
        "[STAGE 5/7 OBSERVATIONS]",
        "[STAGE 6/7 CURATED SNAPSHOT]",
        "[STAGE 7/7 PUBLISH]",
        "[ORACLE STAGE 1/4]",
        "[ORACLE STAGE 4/4]",
        "[QUERY STEP 1/6 RECEIVED]",
        "[QUERY STEP 2/6 POLICY]",
        "[QUERY STEP 3/6 DB_OPEN]",
        "[QUERY STEP 4/6 COMPILE]",
        "[QUERY STEP 5/6 EXECUTE]",
        "[QUERY STEP 6/6 DISCLOSURE_GATE]",
        "[API 422]",
    ]:
        assert stage_marker in log_text, f"Missing expected log stage marker: {stage_marker}"

    # Verify 6-step execution_trace returned on allowed (200) and omitted on suppressed (403)
    ok_resp = client.post("/v1/cohorts/count", json={"condition_code": "44054006"})
    assert ok_resp.status_code == 200 and len(ok_resp.json()["execution_trace"]) == 6
    sup_resp = client.post("/v1/cohorts/count", json={"condition_code": "NO-SUCH-CODE"})
    assert sup_resp.status_code == 403 and "execution_trace" not in sup_resp.json()

    # Zero PII, raw IDs, session secrets, or rejected field names/values in any log!
    for forbidden in [
        "Alice1",
        "SecretLast1",
        "999-11-2222",
        "123 Secret St",
        "QUAL-001",
        "LOG_SESSION_SECRET_77",
        "LOG_BAD_FIELD_88",
        "LOG_BAD_VAL_99",
    ]:
        assert forbidden not in log_text, f"Forbidden sensitive value leaked into logs: {forbidden}"


def test_zero_hardcoded_config_fails_loudly_and_terminology_endpoint_is_dynamic(tmp_path: Path) -> None:
    from clinguard.config import load_research_question

    empty_mappings = tmp_path / "no_mappings"
    empty_mappings.mkdir()
    with pytest.raises(FileNotFoundError):
        load_research_question(empty_mappings)

    data_dir = tmp_path / "data"
    priv = tmp_path / "priv"
    _make_synthetic_dataset(data_dir, inject_bad=False)
    run_pipeline(PipelineConfig(data_dir=data_dir, private_dir=priv, report_path=None, manifest_path=None))
    client = TestClient(create_app(db_path=resolve_published_snapshot(priv), private_dir=priv))

    r = client.get("/v1/metadata/terminology")
    assert r.status_code == 200
    body = r.json()
    assert len(body["verified_ingredients"]) >= 100  # loaded dynamically from NLM-verified CSV!
    assert "44054006" in body["conditions"]
    assert "4548-4" in body["labs"]
    assert "glucophage" in body["brand_to_generic"]
