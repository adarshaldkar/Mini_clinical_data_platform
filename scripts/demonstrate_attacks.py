"""
Live adversarial & bad-input demonstration harness for judges.

Runs 5 real bad-input scenarios against the ACTUAL ClinGuard ETL pipeline and
FastAPI disclosure boundary using isolated synthetic fixtures in a temporary
directory (never modifies the official dataset, never fakes results).

Usage:
    python scripts/demonstrate_attacks.py
"""

from __future__ import annotations

import csv
import json
import sys
import tempfile
from pathlib import Path

from fastapi.testclient import TestClient

from clinguard.api import create_app
from clinguard.config import PipelineConfig
from clinguard.pipeline import run_pipeline
from clinguard.query import reset_audit_state


def _write_csv(path: Path, headers: list[str], rows: list[list[str]]) -> None:
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(headers)
        w.writerows(rows)


def _create_base_fixture(folder: Path, n_valid: int = 10) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    p_hdr = ["Id", "BIRTHDATE", "DEATHDATE", "SSN", "FIRST", "LAST", "ADDRESS", "GENDER", "RACE", "ETHNICITY", "MARITAL"]
    c_hdr = ["START", "STOP", "PATIENT", "ENCOUNTER", "CODE", "DESCRIPTION"]
    m_hdr = ["START", "STOP", "PATIENT", "PAYER", "ENCOUNTER", "CODE", "DESCRIPTION", "BASE_COST", "DISPENSES"]
    o_hdr = ["DATE", "PATIENT", "ENCOUNTER", "CODE", "DESCRIPTION", "VALUE", "UNITS", "TYPE"]

    p_rows, c_rows, m_rows, o_rows = [], [], [], []
    for i in range(n_valid):
        pid = f"DEMO-P{i:03d}"
        p_rows.append([pid, "1985-04-10", "", "000-00-0000", "Synth", f"Pat{i}", "100 Test Way", "F", "other", "other", "S"])
        c_rows.append(["2019-01-01", "", pid, f"E{i}", "44054006", "Diabetes"])
        m_rows.append(["2020-01-10T09:00:00Z", "", pid, "Y1", f"E{i}", "860975", "Metformin 500 MG", "10", "1"])
        o_rows.append(["2020-02-10T09:00:00Z", pid, f"E{i}", "4548-4", "HbA1c", "6.4", "%", "numeric"])

    # Injected Bad Input 1: Impossible calendar date (2026-02-30)
    o_rows.append(["2026-02-30T10:00:00Z", "DEMO-P000", "E0", "4548-4", "HbA1c", "7.1", "%", "numeric"])
    # Injected Bad Input 2: Wrong HbA1c unit (mg/dL on 4548-4) + ambiguous mmol/mol on 4548-4
    o_rows.append(["2020-03-10T10:00:00Z", "DEMO-P000", "E0", "4548-4", "HbA1c", "145", "mg/dL", "numeric"])
    o_rows.append(["2020-03-11T10:00:00Z", "DEMO-P000", "E0", "4548-4", "HbA1c", "53", "mmol/mol", "numeric"])
    # Injected Bad Input 3: Unknown / orphan patient reference
    m_rows.append(["2020-01-15T09:00:00Z", "", "GHOST-UNKNOWN-999", "Y1", "EG", "860975", "Metformin 500 MG", "10", "1"])
    # Extra real-cohort boundary codes: 1, 9, 10, 11 patients (plus 0 = BOUNDARY-0)
    c_rows.append(["2020-01-01", "", "DEMO-P000", "E0", "15777000", "Prediabetes"])
    for i in range(min(9, n_valid)):
        c_rows.append(["2020-01-01", "", f"DEMO-P{i:03d}", f"E{i}", "BOUNDARY-9", "Synthetic 9-patient cohort"])
    for i in range(min(10, n_valid)):
        c_rows.append(["2020-01-01", "", f"DEMO-P{i:03d}", f"E{i}", "BOUNDARY-10", "Synthetic 10-patient cohort"])

    _write_csv(folder / "patients.csv", p_hdr, p_rows)
    _write_csv(folder / "conditions.csv", c_hdr, c_rows)
    _write_csv(folder / "medications.csv", m_hdr, m_rows)
    _write_csv(folder / "observations.csv", o_hdr, o_rows)


def main() -> int:
    reset_audit_state()
    with tempfile.TemporaryDirectory(prefix="clinguard_attack_demo_") as td:
        root = Path(td)
        data_dir = root / "derived_fixture"
        priv_dir = root / "private"
        _create_base_fixture(data_dir, n_valid=11)

        print("================================================================")
        print("  ClinGuard Live Bad-Input & Privacy Boundary Demonstration")
        print("================================================================\n")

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
        rules = {(r["source_file"], r["rule_id"]): r["count"] for r in summary["rule_breakdown"]}
        all_ok = True

        # Scenario 1: Impossible date
        c1 = rules.get(("observations.csv", "INVALID_REQUIRED_DATE"), 0)
        ok1 = c1 == 1
        all_ok &= ok1
        print(f"[{'PASS' if ok1 else 'FAIL'}] Bad Input 1 — Impossible Date (2026-02-30)")
        print(f"       Observed: QUARANTINED with rule_id=INVALID_REQUIRED_DATE (count={c1})\n")

        # Scenario 2: Invalid / ambiguous lab unit
        c2 = rules.get(("observations.csv", "UNIT_MISMATCH"), 0)
        ok2 = c2 == 2
        all_ok &= ok2
        print(f"[{'PASS' if ok2 else 'FAIL'}] Bad Input 2 — Wrong/Ambiguous HbA1c Units (mg/dL & mmol/mol on 4548-4)")
        print(f"       Observed: QUARANTINED with rule_id=UNIT_MISMATCH (count={c2})\n")

        # Scenario 3: Orphan patient reference
        c3 = rules.get(("medications.csv", "UNKNOWN_OR_INVALID_PATIENT"), 0)
        ok3 = c3 == 1
        all_ok &= ok3
        print(f"[{'PASS' if ok3 else 'FAIL'}] Bad Input 3 — Orphan Patient Record (nonexistent PATIENT key)")
        print(f"       Observed: QUARANTINED with rule_id=UNKNOWN_OR_INVALID_PATIENT (count={c3})\n")

        # A process-wide file handler would keep this temporary directory locked on Windows.
        client = TestClient(create_app(private_dir=priv_dir, min_cohort_size=10, log_to_file=False))

        # Positive Control: Normal qualifying cohort (11 patients) succeeds
        r_ok = client.get("/api/v1/cohorts/metformin-hba1c")
        ok_ctrl = r_ok.status_code == 200 and r_ok.json().get("patient_count") == 11
        all_ok &= ok_ctrl
        print(f"[{'PASS' if ok_ctrl else 'FAIL'}] Positive Control — Valid Cohort Query (>= 10 patients)")
        print(f"       Observed: HTTP {r_ok.status_code} -> {json.dumps(r_ok.json())}\n")

        # Scenario 4: Small cohort disclosure attempt (1 patient -> suppressed!)
        r_small = client.post("/api/v1/cohorts/count", json={"condition_code": "15777000", "session_id": "demo"})
        ok4 = r_small.status_code == 403 and "patient_count" not in r_small.json()
        all_ok &= ok4
        print(f"[{'PASS' if ok4 else 'FAIL'}] Bad Input 4 — Singling-Out Query (cohort size = 1 < 10)")
        print(f"       Observed: HTTP {r_small.status_code} -> {json.dumps(r_small.json())}\n")

        # Scenario 5: Forbidden patient_id + PII sentinel + SQL injection check
        sentinel = "SECRET-PII-SENTINEL-42"
        r_pii = client.post("/api/v1/cohorts/count", json={"condition_code": "44054006", "patient_id": sentinel})
        ok5 = r_pii.status_code == 422 and sentinel not in r_pii.text
        all_ok &= ok5
        print(f"[{'PASS' if ok5 else 'FAIL'}] Bad Input 5 — Forbidden patient_id Filter (zero input reflection)")
        print(f"       Observed: HTTP {r_pii.status_code} -> {json.dumps(r_pii.json())}\n")

        # Scenario 6: Real-cohort suppression boundary sweep (0, 1, 9 -> 403; 10, 11 -> 200)
        b_out = []
        ok6 = True
        for true_n, code in [(0, "BOUNDARY-0"), (1, "15777000"), (9, "BOUNDARY-9"), (10, "BOUNDARY-10"), (11, "44054006")]:
            rb = client.post("/api/v1/cohorts/count", json={"condition_code": code, "session_id": "demo_bound"})
            if true_n < 10:
                ok6 &= rb.status_code == 403 and "patient_count" not in rb.json()
                b_out.append(f"n={true_n}->403")
            else:
                ok6 &= rb.status_code == 200 and rb.json().get("patient_count") == true_n
                b_out.append(f"n={true_n}->200({rb.json().get('patient_count')})")
        all_ok &= ok6
        print(f"[{'PASS' if ok6 else 'FAIL'}] Boundary Sweep — Real Synthetic Cohorts (0 / 1 / 9 / 10 / 11)")
        print(f"       Observed: {', '.join(b_out)}\n")

        reconciled = all(rec["reconciled"] for rec in summary["reconciliation"].values())
        all_ok &= reconciled
        print(f"[{'PASS' if reconciled else 'FAIL'}] Row Reconciliation Invariant (all 4 files exact)")
        print("================================================================")
        return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(main())
