# ClinGuard — Detailed Phase-by-Phase Execution Plan (`phases.md`)

> **Hackathon:** Dumroo Hackathon 2026 · **Problem 3 — Mini Clinical Data Platform (`ClinGuard`)**
> **Strategy:** Correctness first (25 pts) → Privacy & safety second (25 pts) → Code quality (20 pts) → Originality & demo (30 pts)
> **Timeline:** Kickoff `27 Dec 2026, 7:00 PM IST` · Early Bonus (20h) = **`28 Dec 2026, 3:00 PM IST`** · Hard Final = **`28 Dec 2026, 7:00 PM IST`**
> **Purpose of this document:** Single source of truth for *every* phase — scope, exact technical design, edge cases, failure modes, verification commands, exit criteria, and remaining work.

---

## Status Legend

- `[x]` Completed and verified with measured evidence
- `[ ]` Remaining, optional hardening, or awaiting your review/go-ahead

---

## Global Engineering Invariants (Apply to Every Phase)

These rules hold across the entire repository and must never be violated:

1. **Zero hardcoded patient IDs or answers.** The reference cohort count (`66`) is used strictly as an independent cross-check on the official dataset — never inside application logic.
2. **Zero silent data loss.** Every single row in all four CSVs gets exactly one final, mutually exclusive disposition: `ACCEPTED`, `DEDUPLICATED`, or `QUARANTINED`, so that for every table:
   $$\text{input\_rows} = \text{accepted\_rows} + \text{deduplicated\_rows} + \text{quarantined\_rows}$$
3. **Zero raw PII in any output.** No original `Id`, `PATIENT`, `SSN`, `DRIVERS`, `PASSPORT`, `FIRST`, `LAST`, `ADDRESS`, `CITY`, `ZIP`, `LAT`, `LON`, or raw CSV line may appear in clean DuckDB tables, `quarantine_log`, `reports/quality_summary.json`, API responses, UI screens, or logs.
4. **Zero raw data or secrets committed to Git.** `data/`, `coherent-clinical-data-csv/`, `*.zip`, `*.duckdb`, `private/`, and `.env` remain strictly gitignored.
5. **Measured claims only.** Every runtime, row count, test count, and query latency quoted in documentation comes from an actual executed command.
6. **Literal calendar dates as written.** Never convert ISO timestamps to UTC or local timezones before extracting the calendar day.

---

## Official Judging Rubric Mapping

| Category | Points | Primary Phases Responsible | Key Evidence Judges Inspect |
| --- | :---: | --- | --- |
| Data correctness, ingestion → query | **25** | Phases 0, 1, 2, 4, 6 | Reconciliation ledger, exact cohort semantics, alternate folder test, unit/date/age tests |
| Privacy & safety, incl. bad-input tests | **25** | Phases 3, 5, 6 | HMAC pseudonymization, 17 PII columns dropped, `<10` suppression, 6+ bad-input tests, differencing write-up |
| Code quality | **20** | Phases 1–6 | Clean modular package (`src/clinguard/`), one-command CLI, Pydantic validation, atomic temp-DB publish |
| Original thinking (with/without bonuses) | **15** | Phases 2, 3, 4, 7 | Data-quality reconciliation ledger, reproducible policy manifest, `±180d` date-shift invariance proof, session differencing detector |
| Demo, explanation & AI log | **15** | Phase 8 | Clear demo, `README.md`, 1-page design doc, honest AI log, live-call readiness |
| **Total** | **100** | — | — |

---

## Phase 0 — Research, Problem Selection & Dataset Profiling

**Status:** `[x]` Complete & independently cross-verified

### Objective
Eliminate assumptions *before* writing production code: confirm dataset access, inspect exact headers/formats/anomalies, verify clinical codes, establish an independent reference cohort count, and select the highest-predictability track.

### Detailed Tasks
- [x] Extract all three 2-page PDF briefs into structured Markdown (`docs/problem-1-*.md`, `docs/problem-2-*.md`, `docs/problem-3-*.md`).
- [x] Extract hidden hyperlinks from Problem 3 PDF (SharePoint direct download URL, AWS Open Data Registry URL, CC BY 4.0 license URL).
- [x] Evaluate all three problems across technical risk, rubric weights, dependencies, and 15-minute live-call modifiability (`docs/analysis-and-recommendation.md`, `docs/deep-dive-blueprints.md`).
- [x] Conditionally select **Problem 3 — `ClinGuard`**, gated on official dataset verification.
- [x] Download & verify official ZIP (`44.87 MB` compressed, `340.93 MB` uncompressed, 4/4 CSV files present).
- [x] Build PII-safe profiling scripts (`scripts/inspect_data.py`, `scripts/inspect_deep.py`).
- [x] Confirm raw DuckDB `2.0.1` ingestion benchmark (`all_varchar=true`): **`2.86s`** total for `1,891,032` rows (vs. `6.11s` pure Python reference query).
- [x] Cross-verify **two independent runs** (external Python check + local DuckDB check) — exact match on all counts.

### Measured Dataset Profile (Saved in `docs/dataset-profile.md`)

| File | Size (MB) | SHA-256 (16) | Rows | Columns | Exact Full-Row Dups | Clinical-Key Dups | Blank Keys | Orphans |
| --- | ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `patients.csv` | 0.99 | `74d1c883ff5642b6` | 3,539 | 25 | 0 | 0 | 0 | — |
| `conditions.csv` | 4.31 | `f2bf7d3ac48c8ef1` | 35,874 | 6 | 0 | 0 | 0 | 0 |
| `medications.csv` | 86.90 | `24b77210359a7a68` | 371,210 | 13 | 0 | **66** | 0 | 0 |
| `observations.csv` | 232.94 | `ef55fdfdb58fa4c7` | 1,480,409 | 8 | **1,249** | — | 0 | 0 |
| **Total** | **325.14** | — | **1,891,032** | — | **1,249** | **66** | **0** | **0** |

### Key Clinical & Format Discoveries
- **Mixed date styles confirmed:** `patients` & `conditions` store date-only `YYYY-MM-DD`; `medications` & `observations` store full ISO timestamps `YYYY-MM-DDT...`.
- **Optional blanks:** `patients.DEATHDATE` = `2,000` living patients; `conditions.STOP` = `22,007` ongoing conditions; `medications.STOP` = `11,819` ongoing prescriptions; `observations.UNITS` = `51,831` rows (all non-numeric/unitless types; `0` blank units among `numeric` rows).
- **Chronology anomaly discovered:** `medications.csv` contains **`70` rows with `STOP < START`** across 11 cardiac/pulmonary drugs (`Verapamil`, `Digoxin`, `Warfarin`, `Amlodipine`, etc.). **`0` metformin rows affected.**
- **Diabetes codes in `conditions.csv`:** Must filter strictly on SNOMED **`44054006`** (`382` rows, `"Diabetes"`). Naive `LIKE '%diabetes%'` would wrongly sweep in `1,516` `Prediabetes` (`15777000`) and diabetic complication rows.
- **Metformin in `medications.csv`:** Exactly one code/description in this snapshot: RxNorm **`860975`** (`28,065` rows, `215` distinct patients).
- **HbA1c in `observations.csv`:** LOINC **`4548-4`** (`31,234` rows), all `%`, `0` non-numeric, range `2.3–9.6%`.
- **Independent reference cohort & boundary sensitivity:**
  - Exact answer (`> 5.7` AND `obs_date > first_met_date`): **`66` distinct patients**
  - Wrong `>= 5.7`: `68` (+2 false positives)
  - Wrong same-day `>= first_met_date`: `70` (+4 false positives)

### Exit Criteria
- [x] All 4 CSVs verified, anomalies documented, reference cohort cross-checked independently, zero PII in profiling outputs.

---

## Phase 1 — Project Initialization & Ingestion Engine

**Status:** `[x]` Complete & verified

### Objective
Build a clean, installable, single-command Python package that ingests *any* directory matching the 4-CSV clinical schema safely, deterministically, and atomically into DuckDB with full row lineage.

### Implemented Files
- `pyproject.toml` — editable package config (`clinguard 0.2.0`), `pytest` paths, dependencies (`duckdb`, `fastapi`, `uvicorn`, `pydantic`, `pandas`, plus dev `pytest`, `httpx`, `hypothesis`, `pytest-cov`).
- `.gitignore` — blocks `data/`, `coherent-clinical-data-csv/`, `*.zip`, `*.duckdb`, `*.duckdb.wal`, `*.parquet`, `private/`, `.env`, `*.key`, `*.pem`, `node_modules/`, `dist/`.
- `mappings/research_question.json` — config-driven research question parameters (`CLINGUARD_RESEARCH_QUESTION_PATH` overrideable).
- `src/clinguard/config.py` — centralized `PipelineConfig`, hard suppression floor (`HARD_MIN_COHORT_FLOOR = 10` enforced at import and runtime), strict `load_research_question()`.
- `src/clinguard/pipeline.py` (Stage 1) — physically separated in-memory raw staging, single-writer lock (`private/.build.lock`), disk-space preflight, RFC-4180 quote check, and schema validation.
- `src/clinguard/cli.py` — `python -m clinguard.cli build --data-dir <path>`.

### Technical Design Details
1. **Dynamic directory input (`--data-dir`):** Validates directory existence and presence of all 4 required CSVs (`patients.csv`, `conditions.csv`, `medications.csv`, `observations.csv`). Fails immediately with `FileNotFoundError` if any is missing.
2. **All-text in-memory staging (`all_varchar=true`, `store_rejects=true`):** Keeps raw source data strictly out of the published `.duckdb` file, preserves leading zeros, and captures recoverable malformed CSV rows without storing raw `csv_line` text.
3. **Deterministic row lineage:** Assigns `ROW_NUMBER() OVER () AS logical_ordinal` per file on load so every row tracks through validation to `curated.row_dispositions`.
4. **UTF-8 BOM, duplicate header & quote parity checks:** Strips leading `\ufeff`, rejects duplicate headers, and fails closed on unclosed RFC-4180 quotes.
5. **Single-writer lock, disk preflight & pre/post tamper SHA-256:** Acquires `private/.build.lock` (with stale-lock recovery), verifies free disk space `>= 3×` exact source bytes, and re-hashes all 4 CSVs before publish.
6. **Versioned immutable snapshots + atomic pointer swap:** Publishes `private/snapshots/clinguard_<run_id>.duckdb` and atomically updates `private/current_snapshot.json` so a failed build never corrupts or replaces a working snapshot.

### Edge Cases Covered
| Edge Case | Status | Behavior |
| --- | :---: | --- |
| Missing input directory / missing CSV file | `[x]` | Raises `FileNotFoundError` with explicit filename |
| Missing mandatory column / duplicate headers | `[x]` | Raises `ValueError` listing missing/duplicate columns |
| Different column order / extra columns | `[x]` | Reads by name; ignores non-projected columns |
| UTF-8 BOM on first header | `[x]` | Strips `\ufeff` automatically; covered by `pytest` |
| Interrupted ingestion / failed publish | `[x]` | Temp curated DB cleaned up; active snapshot pointer untouched |
| Running pipeline twice on same folder | `[x]` | Fresh immutable snapshot; idempotent counts & pseudonyms |
| Empty CSV file (header-only, 0 data rows) | `[x]` | Handled cleanly & tested in `tests/test_edge_cases.py` |
| Insufficient disk space preflight | `[x]` | Fails fast before creating outputs (`tests/test_dynamic_spec_compliance.py`) |
| Concurrent build lock + stale lock recovery | `[x]` | Enforced via `private/.build.lock` (`tests/test_dynamic_spec_compliance.py`) |

### Verification Command
```powershell
python -m clinguard.cli build --data-dir ./coherent-clinical-data-csv/coherent-clinical-data-csv --terminology-review ./reports/terminology_review.csv
```
**Measured:** `ingest_seconds = 1.882s`, `total_seconds = 18.50s` for all `1,891,032` rows (including independent RFC-4180 Python CSV row count and pre/post SHA-256 verification).

### Exit Criteria
- [x] Single CLI command ingests any valid 4-CSV folder with manifest checksums and full row accounting.

---

## Phase 2 — Data Normalization, Quality Rules & Reconciliation Ledger

**Status:** `[x]` Complete & verified

### Objective
Standardize dates, generic medication names, and laboratory units; eliminate exact duplicates and invalid chronology without corrupting earliest-exposure evidence; and prove mathematically that **no row vanished silently**.

### Implemented Files
- `mappings/medication_ingredients.csv` — offline-curated NLM RxNav-verified RxNorm → one-to-many generic ingredient map (`188` rows covering `159` NLM-verified RxNorm codes = **`99.90%`** of accepted official medication rows, incl. `861010`, combos `1043563` metformin+saxagliptin and `861748` metformin+glyburide; only `8` retired/404 RxCUIs left explicitly `UNMAPPED` in `reports/terminology_review.csv`).
- `mappings/canonical_units.csv` — strict LOINC unit governance (`4548-4` strictly `%` only; `mg/dL`, `mmol/mol`, blank → `UNIT_MISMATCH`; `59261-8` kept separate as `mmol/mol`). `curated.lab_code_unit_status` tracks `CONTROLLED` (`1`), `SINGLE_UNIT_UNVERIFIED` (`111`), and `MIXED_UNIT_UNSUPPORTED` (`5`: `10834-0`, `1742-6`, `1920-8`, `33914-3`, `6768-6`).
- `src/clinguard/normalize.py` — strict wall-clock ISO validation (`00..23:00..59:00..59`), literal calendar-day extraction, exact `completed_age_years()`, lossless `DECIMAL(18, 6)` parser.
- `src/clinguard/pipeline.py` (Stages 2–5) — DuckDB SQL validation, disposition logging, non-terminal `STOP_BEFORE_START` preservation, generic `first_exposure_uncertainty` across all verified ingredients, and parent-row reconciliation.

### Measured Official Dataset Reconciliation (`reports/quality_summary.json`)

| Table | Input | Accepted | Deduplicated | Quarantined | Rule(s) / Warnings Triggered | Reconciled? |
| --- | ---: | ---: | ---: | ---: | --- | :---: |
| `patients.csv` | 3,539 | 3,539 | 0 | 0 | — | **True** |
| `conditions.csv` | 35,874 | 35,874 | 0 | 0 | — | **True** |
| `medications.csv` | 371,210 | 371,035 | 0 | 175 | Terminal: `CODE_DESCRIPTION_CONFLICT` (175, Synthea `833036` Captopril vs NLM Acetaminophen/Hydrocodone). Warnings: `STOP_BEFORE_START` (70, valid `START` preserved, `stop_date=NULL`, `stop_date_status='CLEARED_STOP_BEFORE_START'`), `FIRST_EXPOSURE_UNCERTAINTY` (331) | **True** |
| `observations.csv` | 1,480,409 | 1,479,160 | 1,249 | 0 | Terminal: `EXACT_DUPLICATE` (1,249) | **True** |

### Hardening Completed
- `[x]` Strict ISO wall-clock time-component range validation (`T99:00:00Z` and invalid timezone offsets rejected; tested in `tests/test_edge_cases.py` & `tests/test_properties.py`).
- `[x]` Exact full-row deduplication only (no clinical-key drops on `medications.csv`).
- `[x]` Non-terminal `STOP < START` warning preserving earliest-exposure chronology.
- `[x]` Multi-unit lab detection (`5` real mixed-unit LOINC codes flagged and guarded against un-united comparison).

### Exit Criteria
- [x] Every table reconciles exactly; `curated.row_dispositions` records reason codes and opaque row tokens; zero raw PII stored.

---

## Phase 3 — Privacy, Pseudonymization & Optional Date Shifting

**Status:** `[x]` Complete & membership-invariance verified

### Objective
Replace direct identifiers with stable domain-separated HMAC-SHA256 pseudonyms, strip raw PII before snapshot publication, prove zero raw PII bytes exist in the curated `.duckdb` file, and support opt-in per-patient date shifting without altering cohort membership.

### Implemented Files
- `src/clinguard/privacy.py`:
  - `load_or_create_secret(secret_path)` — reads `CLINGUARD_HMAC_SECRET` env var or generates a 32-byte cryptographically random hex key saved to gitignored `private/hmac_secret.key`.
  - `pseudonymize_id()` & `pseudonymize_batch_checked()` — length-prefixed domain-separated `HMAC-SHA256` with collision checks (`P_`, `FN_`, `LN_`, `A_`, `S_`, `DL_`, `PS_`, `E_`, `Y_`, `R_`); blanks preserved as `NULL` (never hashed).
  - `deterministic_date_shift_days(secret, raw_patient_id, max_days=180)` — opt-in (`--date-shift`) deterministic non-zero per-patient offset in `[-180, +180]` days applied uniformly across all 4 tables.
  - `sanitize_row_token(secret, token_scope, ordinal)` — stage-namespaced (`ingest` vs `normalize`) opaque `R_<12 hex>` tokens for `curated.row_dispositions` (zero raw CSV text stored).

### Direct PII Handling
- **Internal HMAC replacement tokens stored in curated tables (never exposed by API):** `Id -> P_...`, `FIRST -> FN_...`, `LAST -> LN_...`, `ADDRESS -> A_...`, `SSN -> S_...`, `DRIVERS -> DL_...`, `PASSPORT -> PS_...`, `ENCOUNTER -> E_...`, `PAYER -> Y_...`.
- **Raw direct PII & free text dropped before publish:** all 17 direct PII columns + raw free-text `DESCRIPTION` (verified absent via binary `.duckdb` byte scan in `tests/test_cli_and_combinations.py`).

### Date-Shifting Exact Membership Invariance
- Pre-shift completed age (`age_at_start_years`) is computed from original dates and persisted on `curated.medications` BEFORE shifting, eliminating leap-year / birthday-boundary age drift (verified on the `2004-01-01` / `2021-12-31` `+90d` counterexample).
- Pipeline asserts **exact qualifying `patient_key` set equality** (`unshifted_keys == final_cohort_keys`) whenever `--date-shift` is enabled; **Reproducible Evidence Manifest** (`reports/evidence_manifest.json`) is active by default.

### Honest Privacy Disclaimer
- **Pseudonymization ≠ complete anonymization.** Quasi-identifiers still carry linkage risk; ClinGuard does **not** claim HIPAA Safe Harbor or GDPR certification.

### Exit Criteria
- [x] Zero raw patient IDs, names, SSNs, addresses, or non-PII sentinel injections appear in curated `.duckdb` binary bytes, `curated.row_dispositions`, reports, or API responses.

---

## Phase 4 — Cohort Query Engine & Disclosure Protection

**Status:** `[x]` Complete & verified

### Objective
Execute both the config-driven research question (`mappings/research_question.json`) and flexible researcher cohort queries (all 8 combinations) dynamically via parameterized SQL, preventing join multiplication and enforcing a unified suppression floor.

### Implemented Files
- `src/clinguard/query.py`

### Exact Cohort Execution Sequence (No Join Multiplication)
1. **CTE `first_drug`:** Group `medications` joined with `medication_ingredients` by `patient_key` where `mi.ingredient_name = ?`, computing `MIN(m.start_date)` and `ARG_MIN(m.age_at_start_years, m.start_date)`.
2. **Uncertainty & age guard:** Exclude patients in `first_exposure_uncertainty` (`ingredient_name IN (?, '*')`) and check preserved pre-shift `fd.age_at_first_drug >= ?`.
3. **Diagnosis filter:** `EXISTS (SELECT 1 FROM conditions c WHERE c.patient_key = p.patient_key AND c.snomed_code = ?)` (any date).
4. **Lab + unit + temporal filter:** `EXISTS (SELECT 1 FROM observations o WHERE o.patient_key = p.patient_key AND o.loinc_code = ? AND o.value_kind = 'numeric' AND o.numeric_value <op> CAST(? AS DECIMAL(18, 6)) ...)` with allowlisted `ComparisonOp`, `TemporalRule`, and `MIXED_UNIT_UNSUPPORTED` guard (`422` if `lab_unit` omitted on multi-unit LOINC codes).
5. **Distinct count:** `SELECT COUNT(DISTINCT p.patient_key)`.
6. **Unified disclosure gate:** Computes `effective_min = max(10, snapshot_min, runtime_min)`. Any count `< effective_min` raises `SuppressedCohortError` → **HTTP `403`** `{"status": "suppressed", "reason": "cohort_below_minimum", "min_cohort_size": effective_min}` with zero count leakage.

### Request Schema Hardening (`CohortQueryRequest`)
- `extra="forbid"` + `@model_validator` cross-field checks reject unknown fields (`unsupported_field`), booleans, non-finite decimals, and orphan filter combinations (`lab_value`/`lab_unit`/`lab_op` without `lab_code`, `min_age_at_first_drug` without `generic_drug`, temporal rule without drug+lab) with sanitized **HTTP `422`**.
- All values strictly bound via DuckDB `?` parameters on a read-only connection with `enable_external_access = false` and `lock_configuration = true`.

### Lightweight Session Query-Differencing Warning Detector
- Client `session_id` is converted to an opaque SHA-256 token (`S_...`) inside bounded memory (`MAX_SESSIONS=256`, `MAX_AUDIT_EVENTS=500`) and stripped from `/audit/queries`.
- Flags `"differencing_warning": true` when two distinct permitted queries in the same session differ by `0 < |count_A - count_B| < effective_min` (explicitly documented as a heuristic warning alongside the written production DP defense in `docs/one-page-design-and-ai-log.md`).

### Exit Criteria
- [x] Official research question returns **`66` distinct patients** dynamically in **`49.17ms`** (`Python oracle = 66 | DuckDB SQL = 66 | match = True (mode=raw-csv+membership)`).
- [x] Boundary sweep `0, 1, 9 → 403`, `10, 11 → 200` and unified `max(10, snapshot, runtime)` floor pass.
- [x] Zero endpoints return individual patient records or raw SQL access.

---

## Phase 5 — FastAPI Endpoints & Audit Interface

**Status:** `[x]` Complete & verified (`99%` branch coverage on `api.py`)

### Implemented Files
- `src/clinguard/api.py` (mounted at both `/v1/*` and `/api/v1/*`)

### Endpoint Contract

| Method | Path | Purpose | Error / Privacy Handling |
| --- | --- | --- | --- |
| `GET` | `/health` | Service status, DB readiness, effective `min_cohort_size` | No filesystem paths or secrets |
| `GET` | `/v1/pipeline/status` | Published `run_id`, policy versions, source digest, effective floor, timings | Zero PII |
| `GET` | `/v1/quality/summary` | Reconciliation ledger, dispositions, warnings, terminology & lab-unit coverage | Zero PII, zero raw rows |
| `GET` | `/v1/reports/manifest` *(alias `/reports/summary`)* | Reproducible Evidence Manifest with `mapping_checksums` & effective disclosure policy | Re-suppresses result if `< effective_min` |
| `GET` | `/v1/metadata/catalog` | Top condition/drug/lab codes for UI dropdowns | `HAVING COUNT(DISTINCT patient_key) >= effective_min` |
| `GET` | `/v1/cohorts/required` *(alias `/cohorts/metformin-hba1c`)* | Dynamic execution of `mappings/research_question.json` | HTTP `403` if `< effective_min` |
| `POST` | `/v1/cohorts/count` | Parameterized researcher cohort query | Sanitized HTTP `422` (`unsupported_field`); HTTP `403` if `< effective_min` |
| `GET` | `/v1/audit/queries` | Recent query audit trail (buckets + differencing warnings) | Stores buckets only; strips all session identifiers |
| `POST` | `/v1/validation-lab/run` | Live sandboxed 6-scenario bad-input & privacy verification | Isolated temp workspace (`6/6` passed) |

### Security Controls
- Localhost-only CORS (`http://localhost:5173`, `http://127.0.0.1:5173`, `allow_credentials=False`); server binds `127.0.0.1`.
- Hardened read-only DuckDB (`enable_external_access = false`, `lock_configuration = true`).
- Generic sanitized `500` error handler; no database-download, raw-SQL, or individual-patient endpoints.

### Exit Criteria
- [x] All 9 routes tested via FastAPI `TestClient` and verified live through Vite → FastAPI proxy.

---

## Phase 6 — Automated Testing & Adversarial Bad-Input Verification

**Status:** `[x]` **83 passed in 61.47s** (`84%` branch coverage overall · **`92–98%`** core modules)

### Test Suites (`tests/`)
1. **`tests/test_bad_inputs_and_pipeline.py`** — End-to-end synthetic 4-CSV bad-input & clinical boundary verification (`UNIT_MISMATCH`, `INVALID_REQUIRED_DATE`, `UNKNOWN_OR_INVALID_PATIENT`, `EXACT_DUPLICATE`, `STOP_BEFORE_START`, `FIRST_EXPOSURE_UNCERTAINTY`, combo `861748` glyburide+metformin, date-shift invariance, zero PII scan).
2. **`tests/test_api_and_suppression.py`** — FastAPI endpoint integration (`/health`, `/v1/*`, `/api/v1/*`, `<10` HTTP `403` suppression, SQLi binding, session differencing warning, safe catalog, audit trail).
3. **`tests/test_edge_cases.py`** — Wall-clock ISO date parsing, leap-day parity, `0/1/9/10/11` suppression sweep, `extra="forbid"` `422`, `5.7001%` `DECIMAL(18, 6)` precision, UTF-8 BOM, header-only CSV, hardened read-only DuckDB `PermissionException`.
4. **`tests/test_cli_and_combinations.py`** — Real CLI subprocess on alternate folder with spaces, all 8 independent & combined query modes, combo RxNorm `1043563` (`metformin`+`saxagliptin`), hard suppression floor `>= 10`, `+90d` date-shift counterexample (`2004-01-01`/`2021-12-31`) exact membership equality, and binary `.duckdb` PII byte scan.
5. **`tests/test_dynamic_spec_compliance.py`** — Config-driven `mappings/research_question.json` end-to-end, 9 invalid config checks, import-time floor `>= 10`, mixed-unit lab guard (`422`), `reports/terminology_review.csv`, generic non-metformin `first_exposure_uncertainty`, single-writer build lock & stale recovery, disk-space preflight, failed-build snapshot preservation, and API sentinel redaction.
6. **`tests/test_properties.py`** — 5 Hypothesis property-based invariant suites (150 examples each).
7. **`tests/test_audit_fixes.py`** — Complete regression coverage for all 14 Independent Source Code Audit findings (`BUG-01`..`BUG-14`), apostrophe folder paths, multiline quoted CSVs + blank lines, orphan-filter `422` rejection, strict decimal grammar (`5_7`, `1e-9999999999`), fail-loud mapping loaders, true raw-CSV membership-set oracle, all-column PII injection, and live `/v1/validation-lab/run` verification.

### Verification Command
```powershell
python -m pytest --cov=clinguard --cov-branch --strict-markers -vv
```
**Measured:** **`82 passed, 1 warning in 57.97s`** (`api.py` 98%, `config.py` 97%, `validation_lab.py` 96%, `pipeline.py` 93%, `query.py` 92%, `logging_config.py` 92%, `privacy.py` 85%, `oracle.py` 85%, `normalize.py` 83%; `TOTAL 84%`).
Plus **`717/717` Schemathesis OpenAPI fuzz cases passed** and **`7/7 [PASS]`** live sandboxed bad-input & real-cohort boundary suite via `python scripts/demonstrate_attacks.py` and `POST /v1/validation-lab/run`.

---

## Phase 7 — Researcher Dashboard UI (`frontend/`)

**Status:** `[x]` Production build green (`0` TypeScript errors in `5.25s`) & live Vite → FastAPI proxy verified across all endpoints

### Implemented Files
- `frontend/package.json`, `vite.config.ts`, `tsconfig.json`, `tailwind.config.js`, `postcss.config.js`, `index.html`
- `frontend/src/types.ts`, `frontend/src/queryHelpers.ts`, `frontend/src/index.css`, `frontend/src/main.tsx`, `frontend/src/App.tsx`

---

## Phase 9 — Human Behavior, UX & Resilience Hardening

**Status:** `[x]` Core P0 & P1 safeguards implemented & verified

### Completed Safeguards
- `[x]` **Non-silent clinical terminology assistance (`queryHelpers.ts`):** Typing disease/lab names (`"diabetes"`, `"hba1c"`), brand names (`"Glucophage"`), strengths (`"Metformin 500mg"`), or close spelling typos (`"metfomin"`) presents clickable confirmation chips — never silently rewriting a researcher's query. Multi-drug strings (`"metformin, insulin"`) display clear guidance.
- `[x]` **Decimal string precision parity:** Threshold input uses `type="text" inputMode="decimal"` so intermediate typing states (`""`, `"5"`, `"5."`) work smoothly without JavaScript float rounding, while rejecting `5,7`, `5_7`, `5..7`, `5.7%`, and `>6` decimal places before submission.
- `[x]` **Dynamic dependent fields:** Removing medication disables & clears `Min Age at First Drug` and drug+lab temporal rules; removing lab code disables operator, threshold, unit, and temporal rules; Run button displays exact blocking reason whenever disabled.
- `[x]` **Plain-English Research Question Preview & immutable result snapshot:** Live human-readable sentence generated before execution, saved alongside each result with a visible amber banner whenever filters are edited after a result returns.
- `[x]` **Action-sequence & cancellation resilience:** `AbortController` + monotonic `queryRequestId` prevents double-click duplicates and stale out-of-order overwrites; **Official Preset** and **Clear All** abort pending requests and clear stale counts; distinct UI states for Loading, `503` uninitialized, `200`, `403`, `422`, `500`, and offline backend.
- `[x]` **Real-cohort suppression boundary proof (`0 / 1 / 9 / 10 / 11`):** Connected Cohort Explorer directly to the isolated sandbox **Validation Lab** (`BOUND-01`, `7/7 [PASS]`).
- `[x]` **Expanded Hypothesis property invariants (`tests/test_properties.py`):** 8 property suites covering calendar-date preservation, anniversary age, decimal precision & grammar rejection, threshold monotonicity, drug case/whitespace normalization, and HMAC identity preservation.

### Five Dashboard Sections (Zero Individual Patient Views, 100% Dynamic)
1. **Overview** — KPI strip, dynamically populated Official Research Question hero card (reads question & parameters from `/v1/cohorts/required` & `/v1/reports/manifest`), Recharts table-level bar chart.
2. **Data Quality** — Row reconciliation ledger, triggered terminal dispositions, non-terminal quality warnings, **Medication Terminology Coverage**, and **Lab Unit Governance** cards.
3. **Cohort Explorer** — Interactive filter builder dynamically initialized from `mappings/research_question.json` + `/v1/metadata/catalog` autocomplete + live **`Test <10 Suppression`** button + live **Differencing Warning** & **HTTP 422** validation error banners.
4. **Privacy & Audit** — Active privacy controls, internal HMAC-SHA256 replacement tokens (`P_`, `FN_`, `LN_`, `A_`, `S_`, `DL_`, `PS_`, `E_`, `Y_`), dropped raw PII columns, live scoped audit log (`session_id` stripped).
5. **Validation Lab** — One-click live sandbox executing all 6 bad-input & privacy-boundary scenarios against the real ClinGuard pipeline (`POST /v1/validation-lab/run`, `6/6` passed in `384.1ms`).

---

## Phase 8 — Final Hardening, Documentation, Demo & Submission

**Status:** `[x]` Implementation, verification, docs & clean zip complete · `[ ]` Portal upload & demo recording remaining

### Pre-Submission Checklist
- [x] `README.md` with one-command setup, measured results, API reference, privacy limits.
- [x] `docs/one-page-design-and-ai-log.md` with design summary, differencing-attack write-up, limits, omissions, and honest AI log.
- [x] `docs/spec-compliance-audit.md` mapping every requirement across all workspace `.md` specifications.
- [x] `docs/dataset-profile.md` with verified PII-safe profile & measured benchmarks.
- [x] `docs/phases.md` (this file).
- [x] Automated audit of `clinguard-submission.zip` — **ZERO** raw CSVs, `.zip`, `.duckdb`, `private/`, secrets, or local username paths.
- [x] Clean end-to-end smoke check: `pytest` (`59 passed`), `verify-oracle` (`66 == 66`), `demonstrate_attacks.py` (`6/6`), live Vite → FastAPI proxy check (`ALL PASSED`).
- [ ] Click **Select problem → Problem 3** on the Dumroo Hackathon portal.
- [ ] Record short, crisp demo (suggested **3–4 minutes**):
  1. `0:00–0:35` — One-command `clinguard build` output: `1,891,032` rows, **`13.68s`**, `[OK]` reconciliation, `Python oracle = 66 | DuckDB SQL = 66`.
  2. `0:35–1:20` — `pytest --cov=clinguard --cov-branch` (`59 passed`, `92–98%` core coverage) + `demonstrate_attacks.py` (`6/6 [PASS]`).
  3. `1:20–2:30` — Live React Dashboard: Overview → Data Quality (Reconciliation + Terminology & Lab Unit Governance) → Cohort Explorer (run official query → trigger `<10` suppression → trigger mixed-unit `422` → trigger differencing warning) → Privacy & Audit → **Validation Lab** (`6/6` live).
  4. `2:30–3:15` — Brief limits, differencing defense, and honest AI log highlight.
- [ ] Rehearse **15-minute live final call** changes:
  1. Edit `mappings/research_question.json` (e.g., change threshold `5.7` → `6.5` or diagnosis `44054006` → `59621000`) and show pipeline, oracle, API, and dashboard adapting dynamically without code edits.
  2. Raise `CLINGUARD_MIN_COHORT_SIZE` from `10` to `20` (and show setting `< 10` such as `5` is **hard-rejected** to protect the official floor!).
  3. Add a verified RxNorm row from `reports/terminology_review.csv` into `mappings/medication_ingredients.csv` and show `terminology_coverage` updating cleanly.
- [ ] **Submit before 3:00 PM IST** (Early Bonus target) and keep verified backup ready before **7:00 PM IST** (hard deadline).

---

## Measured Performance & Quality Snapshot (Reference)

| Metric | Measured Value | Command / Source |
| --- | --- | --- |
| Raw DuckDB `2.0.1` ingest (`all_varchar=true`) | `1.88s` (pipeline stage) / `2.86s` (standalone) | `clinguard build` / `scripts/inspect_data.py` |
| Pure Python reference query | `6.11s` | User independent check |
| Full ClinGuard ETL + independent CSV count + HMAC + manifest + reconciliation | **`19.25s`** (`ingest 1.97s`, `transform 12.97s`) | `python -m clinguard.cli build` |
| Dynamic cohort query latency (official question) | **`57.62ms`** | `reports/quality_summary.json` |
| Automated test suite (incl. 8 Hypothesis suites + BUG-01..BUG-14 + log privacy + zero hardcoding) | **`83 passed in 61.47s`** (`84%` total / `92–98%` core) | `python -m pytest --cov=clinguard --cov-branch --strict-markers` |
| OpenAPI API fuzzing (Schemathesis v4.36.5) | **`717 / 717 passed`** (`0` 500s) | `schemathesis run http://127.0.0.1:8000/openapi.json` |
| Live Bad-Input & Real-Cohort Boundary Suite (`0/1/9/10/11`) | **`7/7 [PASS]`** | `scripts/demonstrate_attacks.py` / `POST /v1/validation-lab/run` |
| Frontend production build (`tsc && vite build`) | **`5.25s`, `0` errors** | `npm run build` |
| Official research question answer (dynamic) | **`66` distinct patients** | `Python oracle = 66 | DuckDB SQL = 66 | match = True (mode=raw-csv+membership)` |
