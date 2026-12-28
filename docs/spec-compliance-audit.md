# ClinGuard — Specification Compliance Audit Matrix

> **Verified against:** Official Problem 3 brief (`docs/problem-3-clinical-data-platform.md`), Research & Architecture/HLD/LLD/Testing/Acceptance specs (`clinguard-research-system-design/docs/01`–`05`), and Senior Developer Pre-Submission Audit.
> **Latest measured verification:** `82 passed` (`pytest --cov=clinguard --cov-branch`, `84%` total branch coverage / `92–98%` core modules, `8` Hypothesis property suites, zero-PII structured stage logging), **`717/717` Schemathesis OpenAPI fuzz cases passed**, official 1,891,032-row rebuild in **`17.67s`** (`57.84ms` query), **true raw-CSV membership-set differential oracle `66 == 66` (`membership_match = True`)**, live bad-input & real-cohort boundary suite **`7/7 [PASS]`**, frontend production build **`5.25s` (`0` errors)**, and live Vite → FastAPI proxy verification across all endpoints.

---

## 1. Official Problem 3 Requirements

| Requirement | Status | Implementation | Verification |
| --- | :---: | --- | --- |
| Ingest all 4 CSVs (`patients`, `conditions`, `medications`, `observations`) | **DONE** | `src/clinguard/pipeline.py` | `tests/test_bad_inputs_and_pipeline.py`, official `1,891,032` rows reconciled `[OK]` |
| Run on another same-layout data folder with zero hardcoding | **DONE** | `python -m clinguard.cli build --data-dir <path>`, `mappings/research_question.json` | `tests/test_cli_and_combinations.py::test_cli_build_and_query_on_alternate_folder_with_spaces`, `tests/test_dynamic_spec_compliance.py` |
| Record every rejected/removed row with reason (zero silent drops) | **DONE** | `curated.row_dispositions`, `reports/quality_summary.json` | Exact parent-row invariant `input == accepted + deduplicated + quarantined` asserted in pipeline & tests |
| Normalize all dates as literal calendar days (no UTC timezone shift) | **DONE** | `src/clinguard/normalize.py`, `STRICT_ISO_REGEX` in `pipeline.py` | `tests/test_edge_cases.py`, `tests/test_properties.py::test_literal_calendar_date_ignores_timezone_offset` |
| Normalize generic medication names via verified mapping (no substring guessing) | **DONE** | `mappings/medication_ingredients.csv` (one-to-many bridge incl. `861010`, combos `1043563` metformin+saxagliptin and `861748` metformin+glyburide verified on NLM DailyMed), `reports/terminology_review.csv` | `tests/test_audit_fixes.py::test_bug01_rxnorm_861748_maps_to_glyburide_and_metformin_not_sitagliptin`, `tests/test_cli_and_combinations.py`, `tests/test_dynamic_spec_compliance.py` |
| One canonical unit per lab test | **DONE** | `mappings/canonical_units.csv` (strict `4548-4` → `%` only; `59261-8` separate), `curated.lab_code_unit_status` (`CONTROLLED`, `SINGLE_UNIT_UNVERIFIED`, `MIXED_UNIT_UNSUPPORTED`), `query.py` refuses un-united mixed-unit queries with HTTP `422` | `tests/test_dynamic_spec_compliance.py::test_mixed_unit_uncontrolled_lab_code_refuses_query_without_unit`, live proxy check on real mixed-unit LOINC `10834-0` → `422` |
| Handle duplicates, blanks, and patient relationships | **DONE** | Exact full-row dedup (`1,249` in `observations.csv`, `0` in `medications.csv`), orphan FK quarantine (`UNKNOWN_OR_INVALID_PATIENT`), conflicting duplicate patient IDs quarantined | `tests/test_bad_inputs_and_pipeline.py`, `tests/test_edge_cases.py`, `tests/test_properties.py` |
| Replace patient IDs, names, addresses & all ID numbers with stable made-up IDs | **DONE** | `src/clinguard/privacy.py` domain-separated HMAC-SHA256 (`P_`, `FN_`, `LN_`, `A_`, `S_`, `DL_`, `PS_`, `E_`, `Y_`, `R_`); blanks kept `NULL`; raw PII dropped before snapshot publish | `tests/test_cli_and_combinations.py::test_binary_curated_duckdb_contains_zero_raw_pii_and_retains_internal_tokens` |
| Count patients by diagnosis, lab value, or drug independently + combinations | **DONE** | `src/clinguard/query.py` (`CohortQueryRequest` supports all 8 combinations + strict cross-field validation) | `tests/test_cli_and_combinations.py::test_all_eight_independent_and_combined_query_modes` |
| Official research question answered dynamically & cross-checked | **DONE** | `mappings/research_question.json`, `src/clinguard/query.py`, `src/clinguard/oracle.py` | Official dataset: **`66` distinct patients**, `Python oracle = 66 | DuckDB SQL = 66 | match = True` |
| Refuse counts `< 10` on every researcher path | **DONE** | `HARD_MIN_COHORT_FLOOR = 10` (`config.py`), single disclosure gate in `query.py`, `HAVING COUNT(DISTINCT ...) >= 10` in catalog, bucketed `row_count_bucket` in `terminology_review.csv` | `tests/test_edge_cases.py` (`0/1/9 -> 403`, `10/11 -> 200`), `tests/test_cli_and_combinations.py`, `tests/test_dynamic_spec_compliance.py` |
| Explain defense against repeated-query (differencing) attacks | **DONE** | Written production defense in `docs/one-page-design-and-ai-log.md` + lightweight session delta warning heuristic | `tests/test_api_and_suppression.py` |
| Demonstrate at least 3 bad inputs cleanly | **DONE** | `scripts/demonstrate_attacks.py`, `src/clinguard/validation_lab.py`, `POST /v1/validation-lab/run`, Dashboard **Validation Lab** tab (6 real sandboxed scenarios) | `6/6 [PASS]` CLI + live API (`384.1ms`) |
| Clean repo (zero raw dataset, DBs, or secrets) + 1-page design + honest AI log | **DONE** | `.gitignore`, `docs/one-page-design-and-ai-log.md`, `README.md`, automated zip audit | Verified `0` forbidden files & `0` local username/PII leaks |

---

## 2. HLD / LLD / Senior Audit Hardening Controls

| Control / Spec Item | Status | Implementation | Verification |
| --- | :---: | --- | --- |
| Physical separation: in-memory raw staging vs. fresh immutable curated snapshot | **DONE** | `pipeline.py` builds in `:memory:` staging and writes only clean projections to `private/snapshots/clinguard_<run_id>.duckdb` + atomic `current_snapshot.json` | `tests/test_cli_and_combinations.py` binary `.duckdb` byte scan |
| Hardened read-only DuckDB reader (`enable_external_access = false`, `lock_configuration = true`) | **DONE** | `query.py::_open_hardened_readonly()` | `tests/test_edge_cases.py` verifies `read_csv` raises `PermissionException` |
| Config-driven research question (zero hardcoded clinical codes in app/UI) | **DONE** | `mappings/research_question.json`, `config.py::load_research_question()`, `oracle.py`, `pipeline.py`, `query.py`, `api.py` (`/cohorts/required`), `frontend/src/App.tsx` | `tests/test_dynamic_spec_compliance.py::test_config_driven_research_question_drives_pipeline_query_oracle_and_api` |
| Non-terminal `STOP < START` preservation + generic `first_exposure_uncertainty` | **DONE** | `pipeline.py` nulls invalid optional `STOP` (preserving valid `START`) and flags `first_exposure_uncertainty` for **every** verified ingredient | `tests/test_dynamic_spec_compliance.py::test_first_exposure_uncertainty_works_for_non_metformin_ingredient` |
| Exact `DECIMAL(18, 6)` precision + strict wall-clock ISO validation | **DONE** | `normalize.py::parse_lossless_decimal()`, `STRICT_ISO_REGEX`, `STRICT_DECIMAL_REGEX` | `tests/test_edge_cases.py`, `tests/test_properties.py` |
| Pre-shift `age_at_start_years` + exact membership invariance for opt-in `--date-shift` | **DONE** | `pipeline.py` stores pre-shift completed age on `curated.medications` and checks exact `patient_key` set equality (`unshifted_keys == final_cohort_keys`) | `tests/test_cli_and_combinations.py::test_date_shift_preserves_exact_membership_on_plus_90_day_counterexample` (`2004-01-01`/`2021-12-31`, `+90d`) |
| FastAPI custom `422` handler with zero value or unknown-key reflection | **DONE** | `api.py::_sanitized_validation_handler()` replaces unknown keys with `"unsupported_field"` and strips raw inputs | `tests/test_audit_fixes.py::test_bug02_and_bug03_sanitized_422_and_opaque_bounded_sessions`, `tests/test_dynamic_spec_compliance.py` |
| Opaque hashed bounded session tokens & audit log scoping | **DONE** | `query.py::_opaque_session_token()` + `MAX_SESSIONS=256` / `MAX_AUDIT_EVENTS=500`; `api.py::audit_queries()` strips all session fields | `tests/test_audit_fixes.py::test_bug02_and_bug03_sanitized_422_and_opaque_bounded_sessions` |
| Unified effective suppression floor `max(10, snapshot_min, runtime_min)` across API/catalog/manifest/CLI | **DONE** | `query.py::resolve_effective_min_cohort_size()`, `cli.py` `verify-oracle` suppresses `<floor` | `tests/test_audit_fixes.py::test_bug04_...`, `test_bug05_...` |
| Independent RFC-4180 CSV row count, apostrophe paths, multiline/blank lines, stage-namespaced tokens | **DONE** | `pipeline.py::_preflight_csv_header_and_count()`, explicit `columns={...}` + Python RFC-4180 fallback | `tests/test_audit_fixes.py::test_bug07_...` |
| Missing-code / blank-drug `first_exposure_uncertainty` (`'*'`) + strict orphan-filter `422` validation | **DONE** | `pipeline.py`, `query.py::CohortQueryRequest._validate_cross_field_consistency()` | `tests/test_audit_fixes.py::test_bug08_...`, `test_bug09_...` |
| Strict decimal grammar (rejects `5_7`, `1e-9999999999`), year parity `1850..2150`, fail-loud mapping loaders & checksums | **DONE** | `normalize.py`, `pipeline.py` (`mapping_checksums` in manifest), atomic `os.replace()` | `tests/test_audit_fixes.py::test_bug10_...`, `test_bug11_...`, `test_bug12_...` |
| True raw-CSV end-to-end membership-set differential oracle & all-column PII injection tests | **DONE** | `oracle.py::verify_raw_csv_oracle_parity()`, `terminology_review.csv` code+desc charset guard | `tests/test_audit_fixes.py::test_bug12_and_bug13_...`, `test_bug14_...`; official dataset `66 == 66 (mode=raw-csv+membership)` |
| Single-writer build lock (`private/.build.lock`) + stale lock recovery | **DONE** | `pipeline.py::_acquire_build_lock()` | `tests/test_dynamic_spec_compliance.py::test_single_writer_build_lock_blocks_concurrent_build_and_recovers_stale` |
| Disk-space preflight (`>= 3x` exact source bytes) + failed-build preservation | **DONE** | `pipeline.py` uses `shutil.disk_usage()` on exact `stat().st_size` before build | `tests/test_dynamic_spec_compliance.py::test_disk_space_preflight_fails_before_any_output` |
| Dual API prefixes (`/v1/*` and `/api/v1/*`) + `/reports/summary` & `/cohorts/required` | **DONE** | `api.py` mounts router on both `/v1` and `/api/v1` | `tests/test_api_and_suppression.py`, `tests/test_dynamic_spec_compliance.py` |
| Hypothesis property-based invariant tests | **DONE** | `tests/test_properties.py` (5 properties, 150 examples each) | `pytest` (`59 passed`) |
| Reproducible Evidence Manifest + operator `terminology_review.csv` | **DONE** | `reports/evidence_manifest.json`, `reports/terminology_review.csv` (safe charset + `<10`/`>=10` buckets) | Verified on official 1.89M-row build |

---

## 3. Intentionally Omitted Scope (Documented Honestly)

| Item | Status | Rationale |
| --- | :---: | --- |
| Formal differential privacy (`ε`-budget Laplace/Gaussian noise) | **INTENTIONALLY OMITTED** | Exact benchmark cohort count is required for grading; full production defense documented in `docs/one-page-design-and-ai-log.md`. |
| Enterprise user authentication / RBAC / TLS termination | **INTENTIONALLY OMITTED** | Prototype binds to `127.0.0.1` with localhost CORS; documented as a production prerequisite rather than claimed complete. |
| Automated RxNorm API / LLM lookup at runtime for remaining `8` retired/404 RxCUIs (`0.10%` of rows) | **INTENTIONALLY OMITTED** | All `152` active official RxNorm codes (`99.90%` of accepted rows) are curated offline from NLM RxNav; the `8` retired/404 codes (`369` rows) are transparently exported to `reports/terminology_review.csv` with zero runtime network calls or substring guessing. |
| HIPAA Safe Harbor / GDPR certification claim | **INTENTIONALLY OMITTED** | Pseudonymization reduces direct identification risk but does not eliminate quasi-identifier or linkage attacks; explicitly disclaimed everywhere. |
