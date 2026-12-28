"""
Vercel Serverless ASGI entrypoint for ClinGuard Live Synthetic Demo.

Zero raw clinical dataset files and zero secrets are deployed: on cold start,
this builds a clean 34-patient synthetic demo cohort inside ephemeral `/tmp`
using the real ClinGuard ETL pipeline (`run_pipeline`) and serves the hardened
read-only FastAPI API so judges can interactively test Overview, Data Quality,
Cohort Explorer, <10 Suppression, Privacy & Audit, and the 7-scenario Validation Lab.
"""

from __future__ import annotations

import csv
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from clinguard.api import create_app
from clinguard.config import PipelineConfig
from clinguard.pipeline import resolve_published_snapshot, run_pipeline


def _write_csv(path: Path, headers: list[str], rows: list[list[str]]) -> None:
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(headers)
        writer.writerows(rows)


def _create_synthetic_demo_dataset(folder: Path) -> None:
    """Create a 100% synthetic demo dataset (zero MITRE/real records) exercising every dashboard tab."""
    folder.mkdir(parents=True, exist_ok=True)
    p_hdr = [
        "Id", "BIRTHDATE", "DEATHDATE", "SSN", "DRIVERS", "PASSPORT",
        "FIRST", "LAST", "ADDRESS", "GENDER", "RACE", "ETHNICITY", "MARITAL",
    ]
    c_hdr = ["START", "STOP", "PATIENT", "ENCOUNTER", "CODE", "DESCRIPTION"]
    m_hdr = ["START", "STOP", "PATIENT", "PAYER", "ENCOUNTER", "CODE", "DESCRIPTION", "BASE_COST", "DISPENSES"]
    o_hdr = ["DATE", "PATIENT", "ENCOUNTER", "CODE", "DESCRIPTION", "VALUE", "UNITS", "TYPE"]

    p_rows, c_rows, m_rows, o_rows = [], [], [], []

    # 18 qualifying adult Type 2 Diabetes + Metformin + HbA1c > 5.7% after first metformin
    for i in range(18):
        pid = f"DEMO-T2D-{i:03d}"
        p_rows.append([pid, "1978-04-12", "", f"900-10-{i:04d}", f"DL-{i}", "", f"SynthF{i}", f"SynthL{i}", f"{i} Demo Ave", "F" if i % 2 == 0 else "M", "other", "other", "M"])
        c_rows.append(["2018-02-01", "", pid, f"E-T2D-{i}", "44054006", "Diabetes"])
        if i < 12:
            c_rows.append(["2017-05-01", "", pid, f"E-HTN-{i}", "59621000", "Hypertension"])
        m_rows.append(["2020-01-10T09:00:00Z", "", pid, "PAY1", f"E-T2D-{i}", "860975", "24 HR Metformin hydrochloride 500 MG Extended Release Oral Tablet", "12.50", "1"])
        if i < 12:
            m_rows.append(["2020-01-15T09:00:00Z", "", pid, "PAY1", f"E-HTN-{i}", "314076", "lisinopril 10 MG Oral Tablet", "8.00", "1"])
        o_rows.append(["2020-02-15T10:00:00Z", pid, f"E-T2D-{i}", "4548-4", "Hemoglobin A1c/Hemoglobin.total in Blood", f"{6.0 + (i % 4) * 0.4:.1f}", "%", "numeric"])
        o_rows.append(["2020-02-15T10:00:00Z", pid, f"E-T2D-{i}", "2093-3", "Total Cholesterol", f"{195 + (i % 5) * 12}", "mg/dL", "numeric"])

    # 16 Hypertension + Lisinopril patients without diabetes (supports independent drug/condition/exclusion demos)
    for i in range(16):
        pid = f"DEMO-HTN-{i:03d}"
        p_rows.append([pid, "1972-09-20", "", f"900-20-{i:04d}", "", f"PS-{i}", f"DemoF{i}", f"DemoL{i}", f"{i} Sample Blvd", "M" if i % 2 == 0 else "F", "other", "other", "S"])
        c_rows.append(["2019-01-10", "", pid, f"EH-{i}", "59621000", "Hypertension"])
        m_rows.append(["2020-03-01T08:30:00Z", "", pid, "PAY1", f"EH-{i}", "314076", "lisinopril 10 MG Oral Tablet", "8.00", "1"])
        o_rows.append(["2020-04-01T08:30:00Z", pid, f"EH-{i}", "2093-3", "Total Cholesterol", f"{210 + (i % 4) * 10}", "mg/dL", "numeric"])

    # Synthetic bad records so Data Quality tab displays real quarantine & deduplication governance
    o_rows.append(o_rows[0])  # exact duplicate observation
    o_rows.append(["2026-02-30T10:00:00Z", "DEMO-T2D-000", "E-BAD-1", "4548-4", "HbA1c", "7.1", "%", "numeric"])  # impossible date
    o_rows.append(["2020-03-10T10:00:00Z", "DEMO-T2D-000", "E-BAD-2", "4548-4", "HbA1c", "150", "mg/dL", "numeric"])  # incompatible unit
    m_rows.append(["2020-01-12T09:00:00Z", "", "GHOST-DEMO-999", "PAY1", "E-BAD-3", "860975", "Metformin 500 MG", "10", "1"])  # orphan FK
    c_rows.append(["2020-01-01", "", "DEMO-T2D-000", "E-RARE", "15777000", "Prediabetes"])  # small cohort (<10) -> suppressed

    _write_csv(folder / "patients.csv", p_hdr, p_rows)
    _write_csv(folder / "conditions.csv", c_hdr, c_rows)
    _write_csv(folder / "medications.csv", m_hdr, m_rows)
    _write_csv(folder / "observations.csv", o_hdr, o_rows)


def _bootstrap_vercel_app():
    priv_dir = Path(tempfile.gettempdir()) / "clinguard_vercel_demo_private"
    data_dir = Path(tempfile.gettempdir()) / "clinguard_vercel_demo_csv"
    if resolve_published_snapshot(priv_dir) is None:
        _create_synthetic_demo_dataset(data_dir)
        run_pipeline(
            PipelineConfig(
                data_dir=data_dir,
                private_dir=priv_dir,
                mappings_dir=ROOT / "mappings",
                report_path=None,
                manifest_path=None,
                terminology_review_path=None,
                date_shift=False,
                min_cohort_size=10,
            )
        )
    os.environ["CLINGUARD_PRIVATE_DIR"] = str(priv_dir)
    fastapi_app = create_app(private_dir=priv_dir, min_cohort_size=10, log_to_file=False)

    # Serve the built React Vite dashboard from `public/` or `frontend/dist/`
    static_root = next((p for p in (ROOT / "public", ROOT / "frontend" / "dist") if (p / "index.html").exists()), None)
    if static_root is not None:
        assets_dir = static_root / "assets"
        if assets_dir.exists():
            fastapi_app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="frontend-assets")

        index_html = static_root / "index.html"

        @fastapi_app.get("/", include_in_schema=False)
        def serve_spa_root():
            return FileResponse(str(index_html))

    return fastapi_app


app = _bootstrap_vercel_app()
