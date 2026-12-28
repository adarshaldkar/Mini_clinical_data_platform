# Hardcoded Values Audit & Resolution Status

> Every accidental hardcoded clinical value, local path, CORS origin, proxy target, or version mismatch identified in the audit has been externalized into `mappings/` configuration files or environment variables. Only **intentional challenge requirements** (the organizer's hard minimum cohort floor `>= 10`, the 4 prescribed CSV filenames/mandatory columns, and synthetic test fixtures) remain explicit by design.

## 1. Research Question & Clinical Rules

| Value / Policy | Previous Status | Current Status | Where It Lives Now |
| --- | --- | :---: | --- |
| Required research question (`44054006`, `metformin`, `18`, `4548-4`, `%`, `> 5.7`, `lab_after_first_drug`) | Fallback dict in `src/clinguard/config.py` | **EXTERNALIZED** | Exclusively in `mappings/research_question.json` (overrideable via `CLINGUARD_RESEARCH_QUESTION_PATH`). Fallback removed; missing file fails loudly (`FileNotFoundError`). Endpoint `/v1/cohorts/required` is generic (with `/v1/cohorts/metformin-hba1c` kept as a backward-compatible alias). |
| RxNorm medication mappings (`14/161` = `85.7%`) | Partial static CSV | **EXPANDED TO `99.90%`** | Offline-curated from NLM RxNav REST API into `mappings/medication_ingredients.csv` (`188` rows covering `159` NLM-verified RxNorm codes = `370,666 / 371,035` accepted rows; `8` retired/404 RxCUIs transparently listed in `reports/terminology_review.csv`). |
| LOINC unit rules | Static CSV | **EXTERNALIZED + GUARDED** | `mappings/canonical_units.csv` (strict `4548-4` → `%` only; `59261-8` separate) + `curated.lab_code_unit_status` refusing un-united queries on all `5` real mixed-unit LOINC codes (`422`). |
| UI terminology labels, brand hints & ingredient list | Hardcoded dictionaries in `frontend/src/queryHelpers.ts` | **EXTERNALIZED** | `mappings/terminology_labels.json` + `mappings/medication_ingredients.csv` served dynamically via `GET /v1/metadata/terminology`. Zero clinical codes or drug lists remain in TypeScript. |
| Four CSV filenames & mandatory columns | `src/clinguard/pipeline.py` | **INTENTIONAL CONTRACT** | Required by the official Problem 3 layout (`patients.csv`, `conditions.csv`, `medications.csv`, `observations.csv`); extra columns and any column ordering are accepted dynamically. |
| Date bounds (`1850..2150`), `DECIMAL(18, 6)`, age `0–130` | `normalize.py`, `pipeline.py`, `query.py` | **SYNCHRONIZED POLICY** | Identical grammar & year bounds enforced identically across Python, DuckDB SQL, API, and frontend validation. |

## 2. Privacy & Operational Configuration

| Value | Previous Status | Current Status | Where It Lives Now |
| --- | --- | :---: | --- |
| Minimum cohort floor `10` | `src/clinguard/config.py` | **INTENTIONAL HARD FLOOR** | Required by organizer rules; `CLINGUARD_MIN_COHORT_SIZE` can raise the floor (`>= 10`) and unified `max(10, snapshot_min, runtime_min)` prevents weakening across API, catalog, manifest, and CLI. |
| Date shift max days (`180`) | Literal `180` in `pipeline.py` & `cli.py` | **ENV-CONFIGURABLE** | Controlled via `CLINGUARD_DATE_SHIFT_MAX_DAYS` (default `180`) in `config.py` and propagated consistently to `pipeline.py` and `cli.py`. |
| CORS origins & Vite API proxy | Fixed literals in `api.py` & `vite.config.ts` | **ENV-CONFIGURABLE** | `CLINGUARD_CORS_ORIGINS` (backend), `VITE_API_TARGET` and `VITE_PORT` (frontend Vite proxy). |
| Audit & session memory bounds | Fixed literals in `query.py` | **ENV-CONFIGURABLE** | `CLINGUARD_MAX_SESSIONS` (256), `CLINGUARD_MAX_SESSION_HISTORY` (25), `CLINGUARD_MAX_AUDIT_EVENTS` (500). |
| Package vs. pipeline versions | `0.1.0` vs `0.2.0` | **SYNCHRONIZED** | `0.2.0` across `pyproject.toml`, `frontend/package.json`, and `src/clinguard/config.py`. |
| Machine-specific Windows path in `scripts/inspect_deep.py` | Hardcoded local path | **FIXED** | Converted to portable `--data-dir` CLI argument (and excluded from submission zip). |
| Published snapshot pointer (`private/current_snapshot.json`) | Absolute machine path | **PORTABLE RELATIVE PATH** | Stores portable relative path (`snapshots/clinguard_<run_id>.duckdb`) resolved against `private_dir`; `private/` remains strictly gitignored and excluded from submission. |

## 3. Verification Proof

- Zero-hardcoding grep scan across `config.py`, `pipeline.py`, `query.py`, `oracle.py`, `normalize.py`, `App.tsx`, and `queryHelpers.ts`: **`0` matches** for clinical codes/drugs/thresholds.
- Automated regression suite (`pytest --cov=clinguard --cov-branch --strict-markers`): **`83 passed`** (including `test_zero_hardcoded_config_fails_loudly_and_terminology_endpoint_is_dynamic`, all 14 audit bug regressions, 8 Hypothesis property suites, and zero-PII log verification).
- Schemathesis OpenAPI fuzzing: **`717 / 717` passed** (`0` HTTP `500`s).
- True end-to-end raw-CSV differential oracle: **`66 == 66` (`membership_match = True`)**.
