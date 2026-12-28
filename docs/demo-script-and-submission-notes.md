# ClinGuard — Demo Recording Script, Portal Submission Notes & Live Final Cheat Sheet

---

## 1. Ready-to-Paste Dumroo Portal Fields

### GitHub Repository URL
```text
https://github.com/adarshaldkar/Mini_clinical_data_platform
```

### Proposal PDF
Upload **`ClinGuard-Proposal-Dumroo-Hackathon-2026.pdf`** (2-page executive design, architecture diagram, measured reconciliation & 6-stage funnel, differencing defense, complete verification matrix, honest limits & AI log — ~150 KB, well under the 5 MB limit).

### Notes (Optional — Ready to Copy & Paste)
```text
ClinGuard v0.2.0 — Privacy-Preserving Mini Clinical Data Platform (Problem 3)

• Dynamic Research Answer (never hardcoded): 66 distinct patients (computed dynamically from mappings/research_question.json in 52.48ms via DuckDB 2.0.1).
• End-to-End Differential Verification: True pure-Python raw-CSV oracle confirms both exact count and exact HMAC-projected patient-key membership equality — `Python oracle = 66 | DuckDB SQL = 66 | match = True (mode=raw-csv+membership)` across the 6-stage funnel (3,539 -> 215 -> 215 -> 215 -> 70 -> 66).
• Zero Silent Drops on 1,891,032 Rows (18.86s full ETL): 4/4 tables reconciled against independent Python RFC-4180 csv.reader counts; 1,249 exact observation duplicates deduplicated; 70 STOP < START medication rows preserve valid START with explicit `stop_date_status='CLEARED_STOP_BEFORE_START'`.
• 99.90% NLM RxNav Drug Coverage & Real Defect Caught: Offline-curated 159 NLM RxNav-verified RxNorm codes (370,666 / 371,035 accepted rows; 8 retired/404 RxCUIs explicitly exported to reports/terminology_review.csv). Automatically caught and quarantined 175 real CODE_DESCRIPTION_CONFLICT rows in the official Synthea dataset (RxNorm 833036 labeled "Captopril 25 MG" vs authoritative NLM "Acetaminophen/Hydrocodone"). Also guards 5 real mixed-unit LOINC codes (HTTP 422 if queried without unit).
• Privacy & Verification: Physically separated in-memory staging -> immutable DuckDB snapshot (0 raw PII bytes verified by binary scan), domain-separated HMAC-SHA256 replacement tokens, unified hard disclosure floor >=10, zero 422 input/key reflection, structured zero-PII stage logs, 83/83 Pytest (84% branch coverage + 8 Hypothesis suites), 717/717 Schemathesis OpenAPI fuzz cases passed (0 HTTP 500s), and 7/7 live Validation Lab (including real 0/1/9 -> 403 and 10/11 -> 200 boundary sweep).
• Intentional Privacy Design (Live URL): Analytical clinical snapshots intentionally remain local-only on 127.0.0.1 rather than exposed on public hosting. Full reproduction runs with one command (`python -m clinguard.cli build --data-dir <path>`).
```

---

## 2. Timestamped 3-Minute Demo Video Script

Keep screen resolution crisp (1080p), open **Terminal** (PowerShell) on the left and **Chrome/Edge at `http://localhost:5173`** on the right.

### `0:00 – 0:40` — One-Command ETL, Live Stage Logs & Raw-CSV Oracle
Run in PowerShell:
```powershell
python -m clinguard.cli build --data-dir .\coherent-clinical-data-csv\coherent-clinical-data-csv
python -m clinguard.cli verify-oracle --data-dir .\coherent-clinical-data-csv\coherent-clinical-data-csv
```
**What to say:**
> "ClinGuard ingests any 4-CSV clinical folder into a physically separated, pseudonymized DuckDB snapshot in under 19 seconds. You can see every privacy-safe stage log live: preflight SHA-256 and independent RFC-4180 row counting across all 1,891,032 records, 99.9% NLM RxNav-verified drug coverage, automatic quarantine of 175 real code/description conflicts on Synthea RxNorm 833036, 4/4 exact reconciliation, and our independent raw-CSV Python oracle confirming both the dynamic count of 66 and exact patient-set membership parity."

### `0:40 – 1:15` — Automated Verification (Pytest + Live Bad-Input Harness)
Run in PowerShell:
```powershell
python scripts/demonstrate_attacks.py
```
*(Optionally show `83 passed` / `717/717 Schemathesis passed` from terminal history or summary.)*
**What to say:**
> "We verified ClinGuard with 83 Pytest tests at 84% branch coverage, 8 Hypothesis property suites, 717 Schemathesis OpenAPI fuzz cases with zero HTTP 500s, and this 7-scenario live bad-input harness proving impossible dates (`2026-02-30`), wrong/ambiguous HbA1c units (`mg/dL`, `mmol/mol`), orphan patients, forbidden `patient_id` filters with zero input reflection, binary `.duckdb` PII byte scans, and exact real-cohort suppression boundaries (`0, 1, 9 -> 403`; `10, 11 -> 200`)."

### `1:15 – 2:35` — Live Researcher Dashboard (`http://localhost:5173`)
Click cleanly through all 5 tabs:
1. **Overview (`15s`):** Point to `1,891,032` rows ingested, `66 distinct patients` dynamically loaded from `mappings/research_question.json`, zero individual patient views.
2. **Data Quality (`15s`):** Show exact 4/4 Row Reconciliation table, `1,249` observation duplicates, `175` real `CODE_DESCRIPTION_CONFLICT` rows, `70` `STOP_BEFORE_START` non-terminal warnings, `99.90%` Medication Terminology Coverage, and `5` Mixed-Unit Lab codes guarded.
3. **Cohort Explorer (`30s`):**
   - Show the **Generated Research Question Preview** updating live as you type.
   - Type `metfomin` (typo!) → show the non-silent **"Did you mean metformin?"** confirmation chip (click to accept).
   - Click **Run Safe Aggregate Query** → `66` with immutable **Executed query** snapshot.
   - Change threshold `5.7` → `6.5` → show the amber **"Filters edited since last run"** banner → click Run → show live count & **Differencing Warning** if delta `< 10`!
   - Clear filters, enter Lab `10834-0`, Threshold `1.0` (no unit) → click Run → show **HTTP 422** refusing mixed-unit lab comparison without an explicit unit!
   - Click **Test `<10` Suppression** → show **HTTP 403 — Cohort Suppressed** (exact count withheld).
4. **Privacy & Audit (`10s`):** Show the 9 internal HMAC-SHA256 replacement tokens (`P_`, `FN_`, `LN_`, `A_`, `S_`, `DL_`, `PS_`, `E_`, `Y_`), dropped raw PII columns, and scoped audit log (zero `session_id` exposed).
5. **Validation Lab (`10s`):** Click **Run Live Bad-Input Suite** → show all **7/7 PASS** live in <1 second, highlighting `BOUND-01` (`n=0->403, n=1->403, n=9->403, n=10->200(10), n=11->200(11)`).

### `2:35 – 3:00` — Honest Limits, Differencing Defense & AI Log
**What to say:**
> "Finally, we document our honest limits clearly: pseudonymization is not HIPAA certification, session differencing warnings are a heuristic alongside our written production differential-privacy defense, and our AI log documents real AI defects we caught and fixed — including an AI-hallucinated RxNorm mapping on `861748` that we corrected from sitagliptin to glyburide+metformin against NLM DailyMed. Thank you!"

---

## 3. 15-Minute Live Final Call Cheat Sheet

| Judge Request | Fastest Verified Way |
| --- | --- |
| Change HbA1c threshold `5.7` → `6.5` or min age `18` → `30` | Edit `mappings/research_question.json` (zero code changes!) or run directly in Cohort Explorer (`POST /v1/cohorts/count`) |
| Count diabetes patients without a medication filter | Clear Medication & Lab in Cohort Explorer, keep Diagnosis `44054006` → click Run |
| Count patients taking `lisinopril` or `insulin human` | Enter `lisinopril` (`830` patients) or `insulin human` in Cohort Explorer (all 133 NLM-verified ingredients work immediately!) |
| Raise disclosure floor `10` → `15` (and prove `<10` is blocked) | Set `$env:CLINGUARD_MIN_COHORT_SIZE="15"` → works; `$env:CLINGUARD_MIN_COHORT_SIZE="5"` → hard `ValueError` at startup! |
| Demonstrate date-shifting preserves exact cohort | Run `python -m clinguard.cli build --data-dir <path> --date-shift` → prints `invariant=True` and `66 distinct patients` |
| Explain why `66` (not `68` or `70`) | `> 5.7` excludes 2 patients at exactly `5.7%`; strictly later calendar day excludes 4 same-day/earlier HbA1c patients (`70 -> 66`) |
