# ClinGuard — Privacy-Preserving Clinical Data Platform (Architecture & Build Blueprint)

> **Status:** Problem 3 **LOCKED IN** · Dataset cross-verified independently (both runs match `1,891,032` rows, `1,249` dupes, `66` cohort baseline).
> **Timeline:** Start `11:35 AM IST` → **Early Bonus v1 target `2:45 PM IST`** → **Final Polish & Submit `6:30 PM IST`** (hard deadline `7:00 PM IST`).

---

## 1. Cross-Verification Summary (2 Independent Checks Match!)

| Metric | User's Independent Python | Local DuckDB `2.0.1` | Match? |
| --- | ---: | ---: | :---: |
| `patients.csv` rows / exact dups | 3,539 / 0 | 3,539 / 0 | Yes |
| `conditions.csv` rows / exact dups | 35,874 / 0 | 35,874 / 0 | Yes |
| `medications.csv` rows / exact dups | 371,210 / 0 | 371,210 / 0 | Yes |
| `observations.csv` rows / exact dups | 1,480,409 / 1,249 | 1,480,409 / 1,249 | Yes |
| `observations` missing `UNITS` | 51,831 | 51,831 | Yes |
| Orphan `PATIENT` references | 0 | 0 | Yes |
| `medications` `STOP < START` *(extra find)* | — | **70** *(0 metformin)* | Documented |
| Diabetes `44054006` / Metformin `860975` / HbA1c `4548-4` | 382 / 215 / 31,234 | 382 / 215 / 31,234 | Yes |
| Preliminary exact cohort answer *(NOT hardcoded!)* | **66** | **66** | Yes |
| Measured ingest time | 6.11s (Python query) | **2.86s** (DuckDB ingest) | Measured |

> **Rule:** Never hardcode `66` or any patient ID into `ClinGuard`. The pipeline dynamically computes every count from `--data-dir`. `66` is used strictly as an integration-test reference on the official dataset.

---

## 2. Final Repository Structure (Clean, Modular, Easy for 15-Min Live Call)

```text
hackathon/
├── .gitignore                        # Excludes data/, coherent-clinical-data-csv/, *.duckdb, *.zip, .env, private/
├── README.md                         # One-command setup, run pipeline, API, tests, limits
├── pyproject.toml                    # Dependencies & package config
├── mappings/
│   ├── medication_ingredients.csv    # RxNorm code/description -> canonical generic ingredient
│   └── canonical_units.csv           # LOINC code -> canonical unit & IFCC conversion rules
├── src/clinguard/
│   ├── __init__.py
│   ├── config.py                     # Settings, suppression threshold (default 10), paths
│   ├── privacy.py                    # HMAC-SHA256 pseudonymization + deterministic date shifting
│   ├── normalize.py                  # Calendar date parser, generic drug normalizer, unit converter
│   ├── pipeline.py                   # DuckDB ETL: raw -> validate/quarantine -> normalize -> pseudonymize -> clean DB
│   ├── query.py                      # Parameterized cohort engine + small-cell (<10) suppression + differencing detector
│   ├── api.py                        # FastAPI endpoints (aggregate-only, zero patient rows!)
│   └── cli.py                        # One-command CLI: `build`, `query-required`, `serve`, `report`
├── scripts/
│   ├── inspect_data.py               # PII-safe profiler (already executed)
│   └── inspect_deep.py               # Secondary anomaly profiler (already executed)
├── tests/
│   ├── test_pipeline_and_privacy.py  # Normalization, HMAC stability, zero PII leak, date-shift invariance
│   ├── test_bad_inputs.py            # >=5 bad inputs on isolated synthetic 4-CSV fixtures
│   └── test_api.py                   # FastAPI suppression (0,1,9 blocked; 10+ allowed), differencing warning, SQLi/ID rejection
├── frontend/                         # Phase 4 (after backend & tests pass!): React + TypeScript + Tailwind + Recharts
└── docs/
    ├── ...                           # Extracted briefs & analysis
    ├── dataset-profile.md            # Measured official dataset profile
    ├── clinguard-implementation-blueprint.md  # This file
    └── one-page-design-and-ai-log.md # Final submission 1-pager (updated during build!)
```

---

## 3. Core Architecture & Module Contracts

### A. Ingestion & Zero-Silent-Drop Quarantine Ledger (`pipeline.py`)
- Reads all 4 CSVs from `--data-dir` with **`all_varchar=true`** (never loses leading zeros or silently coerces malformed dates/numbers).
- Assigns a deterministic `source_row_num` per file.
- Builds **`quarantine_log`** (`source_file`, `source_row_num`, `rule_id`, `severity`, `reason`, `row_token`) — **zero raw PII stored in exported reports**.
- Reconciles row counts per file: **`input_rows == accepted_rows + deduplicated_rows + quarantined_rows`**.
- **Explicit Rules Applied:**
  1. `EXACT_DUPLICATE` — remove duplicate rows (keeps first occurrence; affects `1,249` rows in `observations.csv`).
  2. `BLANK_REQUIRED_FIELD` — quarantine missing `Id`/`PATIENT`/`BIRTHDATE`/`CODE`/`START`/`DATE`/`VALUE` (for numeric labs).
  3. `INVALID_DATE` — validate literal ISO date (`YYYY-MM-DD`) or ISO timestamp (`YYYY-MM-DDT...`), extract **calendar date as written** (`LEFT(s, 10)` — **no timezone shift!**). Reject impossible dates like `2025-02-30`.
  4. `UNKNOWN_PATIENT` — quarantine any event whose `PATIENT` is not in the clean `patients` roster.
  5. `INVALID_STOP_BEFORE_START` — quarantine rows where `STOP < START` (affects `70` cardiac/pulmonary rows in `medications.csv`; `0` metformin rows).
  6. `INVALID_LAB_VALUE` — quarantine non-numeric values for numeric observations, negative HbA1c, or impossible out-of-range HbA1c (`<= 0` or `> 20%`).
  7. `UNIT_CONVERTED` — log (info) & convert IFCC HbA1c `mmol/mol` → NGSP `%` using `(0.09148 * val) + 2.152`.
  8. `UNSUPPORTED_UNIT` — quarantine recognized lab tests with incompatible/unconvertible units (e.g., HbA1c in `mg/dL` or `g/dL`).
  9. `CHRONOLOGY_BEFORE_BIRTH` *(optional flag)* — log warning if event date `< birth_date` (quarantine if clearly impossible).

### B. Privacy & Pseudonymization Engine (`privacy.py`)
- Secret generated once locally (`private/hmac_secret.key`, gitignored, or `CLINGUARD_HMAC_SECRET` env var). Never written into DB, API, or logs.
- **Namespace-scoped HMAC-SHA256** stable tokens:
  - `patient_key = 'P_' + hmac_sha256(secret, 'patient:' + raw_id)[:16]` (stable across all 4 tables!)
  - `encounter_key = 'E_' + hmac_sha256(secret, 'encounter:' + raw_id)[:16]`
  - `payer_key = 'Y_' + hmac_sha256(secret, 'payer:' + raw_id)[:16]`
- **Direct PII dropped from clean analytical tables:** `Id`, `SSN`, `DRIVERS`, `PASSPORT`, `PREFIX`, `FIRST`, `LAST`, `SUFFIX`, `MAIDEN`, `ADDRESS`, `CITY`, `STATE`, `COUNTY`, `ZIP`, `LAT`, `LON`, `BIRTHPLACE`.
- **Optional Date Shifting (Bonus — verified invariant!):**
  - Deterministic per-patient integer shift in `[-180, +180]` days derived from `HMAC(secret, 'shift:' + raw_patient_id)`.
  - Applied uniformly to `BIRTHDATE`, `DEATHDATE`, `START`, `STOP`, `DATE` across all 4 tables.
  - **Leap-year safety:** Compute `age_at_first_metformin` cleanly using unshifted dates *before* shifting and store an invariant `is_adult_at_first_metformin` flag OR prove invariance via automated unit + integration test on exact Feb-29 boundary cases AND the official dataset (`66 == 66`)!

### C. Safe Query & Disclosure Protection Engine (`query.py`)
- Strictly **aggregate distinct patient counts only** — NO patient rows, NO raw SQL endpoint, NO ID filtering.
- **Small-cell suppression:** Configurable `MIN_COHORT_SIZE = 10`. Any count **`0 <= n < 10`** returns:
  - HTTP `403` · `{"status": "suppressed", "reason": "cohort_below_minimum", "min_cohort_size": 10}` (exact count **never** returned or logged!).
- **Bonus — Session Query-Differencing Detector:**
  - Keeps a rolling per-session history of query fingerprints & returned counts (`>= 10`).
  - Flags potential differencing risk when two queries from the same session differ by **`0 < |count_A - count_B| < 10`** and explains the warning!
  - Plus written explanation of differential privacy (`ε`-budget), complementary suppression, rounding, and pre-approved cohort views in the 1-page design doc.

### D. FastAPI Endpoints (`api.py`)
| Method | Endpoint | Purpose |
| --- | --- | --- |
| `GET` | `/health` | Health + DB loaded status (no paths/secrets) |
| `GET` | `/v1/quality/summary` | File-level row reconciliation, quarantine rule counts, runtime metadata (zero PII) |
| `GET` | `/v1/cohorts/metformin-hba1c` | Executes the official hackathon research question dynamically via the shared query engine |
| `POST` | `/v1/cohorts/count` | Flexible safe aggregate cohort query (diagnosis SNOMED, drug generic/RxNorm, lab LOINC + operator + threshold, min age, temporal ordering) |
| `GET` | `/v1/audit/queries` | Safe query audit summary (timestamps, suppression decisions, differencing warnings — no exact small counts!) |
| `GET` | `/v1/metadata/catalog` | Top aggregate condition/drug/lab code counts (only codes with `>= 10` patients!) for dashboard dropdowns |

---

## 4. Phased Build Schedule (Right Now → 7:00 PM IST)

| Phase | Target Time (IST) | Deliverable |
| --- | --- | --- |
| **Phase 1: Core ETL + Privacy** | 11:35 – 12:45 | `mappings/`, `config.py`, `privacy.py`, `normalize.py`, `pipeline.py`, `cli.py` + run on official dataset & verify `66` + row reconciliation + date-shift invariance! |
| **Phase 2: Query Engine + FastAPI** | 12:45 – 13:30 | `query.py`, `api.py` + `<10` suppression + differencing detector + catalog endpoint |
| **Phase 3: Verification Suite** | 13:30 – 14:15 | `pytest` covering 5+ bad inputs, exact age/date/unit boundaries, HMAC privacy scan (zero PII in outputs), API suppression (`0,1,9,10,11`), alternate folder test |
| **Phase 4: Early Bonus Checkpoint** | **14:15 – 14:45** | Run full one-command build + tests + README v1 → **working Early Bonus submission ready before 3:00 PM IST!** |
| **Phase 5: React + Recharts Dashboard** | 15:00 – 16:45 | Clean dark/modern `ClinGuard` dashboard: Overview KPIs, Row Reconciliation chart, Quarantine Breakdown, Interactive Cohort Query Builder (shows `<10` suppression live!), Bad-Input Proof tab, Audit Log |
| **Phase 6: 1-Page Doc, AI Log & Demo** | 16:45 – 18:15 | Honest AI log, 1-page design doc + differencing write-up, short crisp demo video, clean-clone dry run |
| **Phase 7: Final QA & Submit** | 18:15 – 18:45 | Secret/data check (`git status`), verify no raw CSVs/keys uploaded, submit with 15 min buffer! |
