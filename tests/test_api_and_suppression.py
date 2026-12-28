"""FastAPI safe query, small-cell suppression (<10), 422 redaction, and differencing tests."""

from __future__ import annotations

from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import duckdb
import pytest
from fastapi.testclient import TestClient

from clinguard.api import create_app
from clinguard.config import PipelineConfig
from clinguard.pipeline import run_pipeline
from clinguard.query import open_hardened_readonly, reset_audit_state
from test_bad_inputs_and_pipeline import _make_synthetic_dataset


def test_concurrent_readers_keep_hardened_configuration(tmp_path: Path) -> None:
    db = tmp_path / "snapshot.duckdb"
    duckdb.connect(str(db)).close()
    barrier = Barrier(8)

    def read() -> tuple[bool, bool]:
        barrier.wait(timeout=10)
        con = open_hardened_readonly(db)
        try:
            barrier.wait(timeout=10)
            settings = con.execute(
                "SELECT current_setting('enable_external_access'), current_setting('lock_configuration')"
            ).fetchone()
            with pytest.raises(duckdb.Error):
                con.execute("SET enable_external_access = true")
            return settings
        finally:
            con.close()

    with ThreadPoolExecutor(max_workers=8) as pool:
        assert list(pool.map(lambda _: read(), range(8))) == [(False, True)] * 8


def test_api_suppression_422_redaction_differencing_and_security(tmp_path: Path) -> None:
    reset_audit_state()
    data_dir = tmp_path / "api_synth"
    _make_synthetic_dataset(data_dir, inject_bad=True)
    private_dir = tmp_path / "private"
    run_pipeline(
        PipelineConfig(
            data_dir=data_dir,
            private_dir=private_dir,
            report_path=None,
            manifest_path=None,
            date_shift=False,
            min_cohort_size=10,
        )
    )

    client = TestClient(create_app(private_dir=private_dir, min_cohort_size=10))

    # Health, status, quality summary, evidence manifest
    assert client.get("/health").json()["database_ready"] is True
    assert client.get("/v1/pipeline/status").status_code == 200
    assert client.get("/v1/quality/summary").json()["reconciliation"]["observations"]["reconciled"] is True
    manifest = client.get("/v1/reports/manifest").json()
    assert manifest["manifest_type"] == "clinguard.reproducible_evidence_manifest.v1"
    question = manifest["required_research_question"]
    assert "patient_count" not in question["result"]
    assert all("patient_count" not in stage for stage in question["stage_funnel"])

    # Official research question returns 11 (>= 10 allowed!)
    rq = client.get("/v1/cohorts/metformin-hba1c")
    assert rq.status_code == 200
    assert rq.json()["patient_count"] == 11

    # Singling-out: count = 0 and count = 1 return IDENTICAL 403 payload (P19-P21)
    r0 = client.post("/v1/cohorts/count", json={"condition_code": "NONEXISTENT-999", "session_id": "s1"})
    r1 = client.post("/v1/cohorts/count", json={"condition_code": "15777000", "session_id": "s1"})
    assert r0.status_code == 403 and r1.status_code == 403
    assert r0.json() == r1.json()
    assert "patient_count" not in r0.json()

    # P11: Extra PII field or boolean lab_value -> sanitized 422 with ZERO input reflection!
    secret_sentinel = "SECRET-JOHN-DOE-999"
    r_pii = client.post(
        "/v1/cohorts/count",
        json={"condition_code": "44054006", "patient_id": secret_sentinel},
    )
    assert r_pii.status_code == 422
    assert secret_sentinel not in r_pii.text  # ZERO input reflection!
    assert r_pii.json()["status"] == "invalid_request"

    # O09: Boolean rejected for lab_value and min_age_at_first_drug
    r_bool = client.post(
        "/v1/cohorts/count",
        json={"lab_code": "4548-4", "lab_value": True},
    )
    assert r_bool.status_code == 422

    # P13: SQL injection attempt safely bound -> 403 suppressed
    r_sqli = client.post(
        "/v1/cohorts/count",
        json={"condition_code": "44054006' OR '1'='1", "session_id": "s1"},
    )
    assert r_sqli.status_code == 403

    # Differencing attempt: the related count is withheld across session IDs.
    qa = client.post(
        "/v1/cohorts/count",
        json={
            "condition_code": "44054006",
            "generic_drug": "metformin",
            "lab_code": "4548-4",
            "lab_op": ">",
            "lab_value": "5.7",
            "lab_unit": "%",
            "min_age_at_first_drug": 18,
            "temporal_rule": "lab_after_first_drug",
            "session_id": "diff_sess",
        },
    )
    assert qa.status_code == 200 and qa.json()["patient_count"] == 11
    assert qa.json()["differencing_warning"] is False

    qb = client.post(
        "/v1/cohorts/count",
        json={"condition_code": "44054006", "generic_drug": "metformin", "session_id": "diff_sess"},
    )
    assert qb.status_code == 403 and qb.json() == r0.json()
    qb_other_session = client.post("/v1/cohorts/count", json={"condition_code": "44054006", "generic_drug": "metformin", "session_id": "different_session"})
    assert qb_other_session.status_code == 403 and qb_other_session.json() == r0.json()

    # Catalog never exposes rare codes (< 10 patients)
    cat = client.get("/v1/metadata/catalog").json()
    assert all("patients" not in entry for entries in cat.values() for entry in entries)
    assert "44054006" in {c["code"] for c in cat["conditions"]}
    assert "15777000" not in {c["code"] for c in cat["conditions"]}

    # Audit trail records events safely
    assert len(client.get("/v1/audit/queries").json()["events"]) >= 4


def test_api_unavailable_snapshot_returns_503_without_path_leak(tmp_path: Path) -> None:
    empty_priv = tmp_path / "no_snap_yet"
    empty_priv.mkdir()
    client = TestClient(create_app(private_dir=empty_priv, min_cohort_size=10))
    assert client.get("/health").json()["database_ready"] is False
    r = client.get("/v1/cohorts/metformin-hba1c")
    assert r.status_code == 503
    assert str(empty_priv) not in r.text  # No filesystem path leaked!
