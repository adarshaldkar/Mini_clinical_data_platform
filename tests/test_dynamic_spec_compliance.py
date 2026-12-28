"""
Spec-compliance tests for the dynamic / hardening requirements in the .md specs:
- Research question is configuration-driven (mappings/research_question.json), validated, and honoured
  by the pipeline, shared query engine, manifest and independent Python oracle.
- Lab codes reported in multiple units are never silently merged.
- Terminology review report for unmapped drug codes (no free-text leakage).
- Single-writer build lock, disk-space preflight, failed-build recovery (prior snapshot untouched).
- First-exposure uncertainty works for ANY verified ingredient, not just one drug.
- Privacy leakage: malformed JSON / oversized / unknown-field sentinels never reflected or logged.
- Verified terminology maps (combo products, no duplicates) and floor >= 10 at import time.
"""

from __future__ import annotations

import csv
import json
import os
import subprocess
import sys
import time
from collections import namedtuple
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import clinguard.pipeline as pl
from clinguard.api import create_app
from clinguard.config import PipelineConfig, load_research_question
from clinguard.normalize import load_ingredient_map, load_unit_rules
from clinguard.oracle import compute_required_cohort_python_oracle
from clinguard.pipeline import resolve_published_snapshot, run_pipeline
from clinguard.query import (
    _compute_internal_cohort_count,
    get_required_research_question,
    load_evidence_manifest,
    open_hardened_readonly,
    reset_audit_state,
)
from test_cli_and_combinations import _make_rich_alternate_dataset
from test_edge_cases import _build_n_qualifying

MAPPINGS = Path(__file__).resolve().parents[1] / "mappings"


def _cfg(folder: Path, priv: Path, **kw) -> PipelineConfig:
    kw.setdefault("report_path", None)
    kw.setdefault("manifest_path", None)
    return PipelineConfig(data_dir=folder, private_dir=priv, **kw)


def _append(path: Path, rows: list[list[str]]) -> None:
    with path.open("a", newline="", encoding="utf-8") as f:
        csv.writer(f).writerows(rows)


# --------------------------------------------------------------------------- dynamic research question
def test_research_question_is_config_driven_end_to_end(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    data_dir = tmp_path / "rq_data"
    _make_rich_alternate_dataset(data_dir)

    # Default question (metformin / 44054006 / 4548-4 > 5.7): 14 patients
    priv_default = tmp_path / "priv_default"
    run_pipeline(_cfg(data_dir, priv_default))
    snap_default = resolve_published_snapshot(priv_default)
    assert _compute_internal_cohort_count(snap_default, get_required_research_question()) == 14
    assert compute_required_cohort_python_oracle(snap_default) == 14

    # Operator changes ONLY the JSON file: saxagliptin, HbA1c >= 6.9
    alt = tmp_path / "alt_question.json"
    alt.write_text(
        json.dumps(
            {
                "name": "saxagliptin_hba1c_ge_6_9",
                "question": "Adults on saxagliptin with diabetes and HbA1c >= 6.9 after first dose",
                "diagnosis_code": "44054006",
                "ingredient": "Saxagliptin",
                "minimum_age_at_first_medication": 18,
                "lab_code": "4548-4",
                "lab_unit": "%",
                "lab_operator": ">=",
                "lab_threshold": "6.9",
                "temporal_rule": "lab_after_first_drug",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("CLINGUARD_RESEARCH_QUESTION_PATH", str(alt))
    assert load_research_question()["ingredient"] == "saxagliptin"

    priv_alt = tmp_path / "priv_alt"
    summary = run_pipeline(_cfg(data_dir, priv_alt, date_shift=True))
    assert summary["date_shift_invariant"] is True
    assert summary["research_question_name"] == "saxagliptin_hba1c_ge_6_9"
    snap_alt = resolve_published_snapshot(priv_alt)
    # 4 combo-product patients (HbA1c 6.9 >= 6.9); the 6 saxagliptin-only patients have no diabetes dx
    assert _compute_internal_cohort_count(snap_alt, get_required_research_question()) == 4
    assert compute_required_cohort_python_oracle(snap_alt) == 4
    manifest = load_evidence_manifest(snap_alt)
    params = manifest["required_research_question"]["parameters"]
    assert params["ingredient"] == "saxagliptin" and params["lab_operator"] == ">=" and params["lab_threshold"] == "6.9"
    # 4 < 10: the manifest never stores an exact small count
    assert manifest["required_research_question"]["result"] == {"status": "suppressed", "reason": "minimum_cohort_not_met"}


@pytest.mark.parametrize(
    "patch",
    [
        {"lab_operator": "LIKE"},
        {"lab_threshold": "NaN"},
        {"lab_threshold": "1.1234567"},
        {"minimum_age_at_first_medication": True},
        {"minimum_age_at_first_medication": -1},
        {"minimum_age_at_first_medication": "18"},
        {"temporal_rule": "whenever"},
        {"ingredient": "   "},
        {"unexpected_field": 1},
    ],
)
def test_invalid_research_question_config_fails_loudly(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, patch: dict) -> None:
    base = json.loads((MAPPINGS / "research_question.json").read_text(encoding="utf-8"))
    base.update(patch)
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps(base), encoding="utf-8")
    monkeypatch.setenv("CLINGUARD_RESEARCH_QUESTION_PATH", str(bad))
    with pytest.raises(ValueError):
        load_research_question()


def test_missing_configured_question_file_is_an_error(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("CLINGUARD_RESEARCH_QUESTION_PATH", str(tmp_path / "nope.json"))
    with pytest.raises(FileNotFoundError):
        load_research_question()


def test_suppression_floor_enforced_at_import_time() -> None:
    env = {**os.environ, "CLINGUARD_MIN_COHORT_SIZE": "5"}
    proc = subprocess.run([sys.executable, "-c", "import clinguard.config"], env=env, capture_output=True, text=True)
    assert proc.returncode != 0 and "cannot be less than 10" in proc.stderr
    env["CLINGUARD_MIN_COHORT_SIZE"] = "20"
    ok = subprocess.run([sys.executable, "-c", "import clinguard.config as c; print(c.MIN_COHORT_SIZE)"], env=env, capture_output=True, text=True)
    assert ok.returncode == 0 and ok.stdout.strip() == "20"


# --------------------------------------------------------------------------- units & terminology coverage
def test_mixed_unit_lab_codes_are_never_silently_merged(tmp_path: Path) -> None:
    reset_audit_state()
    folder = tmp_path / "mixed_units"
    _build_n_qualifying(folder, 10)
    obs_rows = []
    for i in range(10):
        pid = f"P{i:03d}"
        obs_rows.append(["2020-03-01T10:00:00Z", pid, f"E{i}", "2345-7", "Glucose", "100", "mg/dL", "numeric"])
        obs_rows.append(["2020-03-02T10:00:00Z", pid, f"E{i}", "2345-7", "Glucose", "5.5", "mmol/L", "numeric"])
    _append(folder / "observations.csv", obs_rows)

    priv = tmp_path / "priv"
    summary = run_pipeline(_cfg(folder, priv))
    cov = summary["lab_unit_coverage"]
    assert cov["controlled_codes"] == 1  # 4548-4
    assert cov["mixed_unit_unsupported_codes"] == 1 and "2345-7" in cov["mixed_unit_codes_sample"]

    client = TestClient(create_app(private_dir=priv, min_cohort_size=10))
    no_unit = client.post("/api/v1/cohorts/count", json={"lab_code": "2345-7", "lab_op": ">", "lab_value": "1"})
    assert no_unit.status_code == 422  # explicit unit required
    with_unit = client.post(
        "/api/v1/cohorts/count", json={"lab_code": "2345-7", "lab_op": ">", "lab_value": "50", "lab_unit": "mg/dL"}
    )
    assert with_unit.status_code == 200 and with_unit.json()["patient_count"] == 10
    wrong_scale = client.post(
        "/api/v1/cohorts/count", json={"lab_code": "2345-7", "lab_op": ">", "lab_value": "50", "lab_unit": "mmol/L"}
    )
    assert wrong_scale.status_code == 403  # 5.5 mmol/L is not > 50: zero patients, suppressed


def test_terminology_review_report_lists_unmapped_codes_safely(tmp_path: Path) -> None:
    folder = tmp_path / "review"
    _build_n_qualifying(folder, 10)
    _append(
        folder / "medications.csv",
        [
            ["2020-05-01T10:00:00Z", "", "P000", "Y1", "E0", "999111", "Fancy Drug 5 MG Oral Tablet", "5", "1"],
            ["2020-05-01T10:00:00Z", "", "P001", "Y1", "E1", "999112", "<script>alert(1)</script>", "5", "1"],
        ],
    )
    review = tmp_path / "review.csv"
    summary = run_pipeline(_cfg(folder, tmp_path / "priv", terminology_review_path=review))
    assert summary["terminology_coverage"]["unmapped_rxnorm_codes"] == 2
    rows = list(csv.DictReader(review.open(encoding="utf-8")))
    by_code = {r["rxnorm_code"]: r for r in rows}
    assert by_code["999111"]["normalized_description"] == "fancy drug 5 mg oral tablet"
    assert by_code["999111"]["row_count_bucket"] == "<10"
    assert by_code["999112"]["normalized_description"].startswith("(withheld")  # unsafe free text withheld
    assert "alert" not in by_code["999112"]["normalized_description"]
    assert "860975" not in by_code  # verified/mapped codes are not listed


def test_first_exposure_uncertainty_is_generic_for_any_verified_ingredient(tmp_path: Path) -> None:
    folder = tmp_path / "generic_unc"
    _build_n_qualifying(folder, 10)
    _append(
        folder / "medications.csv",
        [
            ["2020-02-30T10:00:00Z", "", "P002", "Y1", "E2", "314076", "lisinopril 10 MG Oral Tablet", "5", "1"],
            ["2021-03-01T10:00:00Z", "", "P002", "Y1", "E2", "314076", "lisinopril 10 MG Oral Tablet", "5", "1"],
        ],
    )
    priv = tmp_path / "priv"
    run_pipeline(_cfg(folder, priv))
    con = open_hardened_readonly(resolve_published_snapshot(priv))
    try:
        ingredients = {r[0] for r in con.execute("SELECT DISTINCT ingredient_name FROM first_exposure_uncertainty").fetchall()}
    finally:
        con.close()
    assert "lisinopril" in ingredients  # not only metformin


def test_verified_terminology_maps_are_consistent() -> None:
    ing = load_ingredient_map(MAPPINGS)
    assert {i["ingredient_name"] for i in ing["1043563"]} == {"metformin", "saxagliptin"}
    assert {i["ingredient_name"] for i in ing["861748"]} == {"metformin", "glyburide"}
    assert [i["ingredient_name"] for i in ing["861010"]] == ["metformin"]
    for code, rows in ing.items():
        names = [r["ingredient_name"] for r in rows]
        assert len(names) == len(set(names)), f"duplicate ingredient rows for {code}"
        assert all(r["expected_keyword"] for r in rows), f"missing keyword for {code}"
    units = load_unit_rules(MAPPINGS)
    assert set(units["4548-4"]) == {"%"}  # mmol/mol is NOT accepted for 4548-4
    assert set(units["59261-8"]) == {"mmol/mol"}


# --------------------------------------------------------------------------- operational safety
def test_concurrent_build_lock_and_stale_lock_recovery(tmp_path: Path) -> None:
    folder = tmp_path / "lock"
    _build_n_qualifying(folder, 10)
    priv = tmp_path / "priv"
    priv.mkdir()
    lock = priv / ".build.lock"
    lock.write_text("pid=1", encoding="utf-8")
    with pytest.raises(RuntimeError, match="already running"):
        run_pipeline(_cfg(folder, priv))
    assert lock.exists()  # the live lock of the "other" build is untouched
    old = time.time() - 3 * 3600
    os.utime(lock, (old, old))
    run_pipeline(_cfg(folder, priv))  # stale lock recovered
    assert not lock.exists()


def test_disk_space_preflight_fails_before_any_output(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    folder = tmp_path / "disk"
    _build_n_qualifying(folder, 10)
    priv = tmp_path / "priv"
    Usage = namedtuple("Usage", "total used free")
    monkeypatch.setattr(pl.shutil, "disk_usage", lambda _p: Usage(10, 10, 0))
    with pytest.raises(OSError, match="Insufficient free disk space"):
        run_pipeline(_cfg(folder, priv))
    assert resolve_published_snapshot(priv) is None
    assert not (priv / ".build.lock").exists()


def test_failed_build_keeps_previous_snapshot_and_cleans_temp_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    folder = tmp_path / "recovery"
    _build_n_qualifying(folder, 10)
    priv = tmp_path / "priv"
    run_pipeline(_cfg(folder, priv))
    pointer_before = (priv / "current_snapshot.json").read_text(encoding="utf-8")
    snaps_before = sorted(p.name for p in (priv / "snapshots").iterdir())

    def boom(*_a, **_k):
        raise RuntimeError("simulated crash before publication")

    monkeypatch.setattr(pl, "_compute_required_cohort_keys_sql", boom)
    with pytest.raises(RuntimeError, match="simulated crash"):
        run_pipeline(_cfg(folder, priv))

    assert (priv / "current_snapshot.json").read_text(encoding="utf-8") == pointer_before
    assert sorted(p.name for p in (priv / "snapshots").iterdir()) == snaps_before  # no partial/temp files
    assert not (priv / ".build.lock").exists()
    assert resolve_published_snapshot(priv) is not None


# --------------------------------------------------------------------------- privacy leakage via API
def test_sentinels_never_reflected_or_logged_by_api(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    reset_audit_state()
    folder = tmp_path / "leak"
    _build_n_qualifying(folder, 10)
    priv = tmp_path / "priv"
    run_pipeline(_cfg(folder, priv))
    client = TestClient(create_app(private_dir=priv, min_cohort_size=10))
    s = "SENTINEL-PII-7781"
    secret_session = "session-" + s

    attempts = [
        client.post("/api/v1/cohorts/count", content='{"patient_id": "' + s + '"', headers={"Content-Type": "application/json"}),
        client.post("/api/v1/cohorts/count", json={"condition_code": s * 5}),  # oversized
        client.post("/api/v1/cohorts/count", json={"lab_code": "4548-4", "lab_value": s}),  # bad decimal
        client.post("/api/v1/cohorts/count", json={s: "x"}),  # unknown field NAME carries the sentinel
        client.post("/api/v1/cohorts/count", json={"condition_code": "44054006", "min_age_at_first_drug": s}),
        client.post("/api/v1/cohorts/count", json={"condition_code": "44054006", "session_id": secret_session}),
    ]
    for r in attempts:
        assert s not in r.text, f"sentinel reflected: {r.status_code} {r.text}"
    assert all(r.status_code in (200, 403, 422) for r in attempts)

    audit = client.get("/api/v1/audit/queries")
    assert s not in audit.text and "session_id" not in audit.text  # history is scoped; sessions not exposed
    assert s not in caplog.text
