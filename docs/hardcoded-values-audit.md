# Hardcoded Values Audit & Resolution Status

> **Current review:** Hardcoded values remain. Many are intentional constraints, examples, defaults or test fixtures; others are operational and maintainability limitations. The required question is configured in `mappings/research_question.json`, and patient counts are computed, but the assistant prompt contains fixed clinical examples. See the current findings below.

## 1. Research Question & Clinical Rules

| Value / Policy | Previous Status | Current Status | Where It Lives Now |
| --- | --- | :---: | --- |
| Required research question (`44054006`, `metformin`, `18`, `4548-4`, `%`, `> 5.7`, `lab_after_first_drug`) | Fallback dict in `src/clinguard/config.py` | **EXTERNALIZED** | Exclusively in `mappings/research_question.json` (overrideable via `CLINGUARD_RESEARCH_QUESTION_PATH`). Fallback removed; missing file fails loudly (`FileNotFoundError`). Endpoint `/v1/cohorts/required` is generic (with `/v1/cohorts/metformin-hba1c` kept as a backward-compatible alias). |
| RxNorm medication mappings (`14/161` = `85.7%`) | Partial static CSV | **EXPANDED TO `99.90%`** | Offline-curated from NLM RxNav REST API into `mappings/medication_ingredients.csv` (`188` rows covering `159` NLM-verified RxNorm codes = `370,666 / 371,035` accepted rows; `8` retired/404 RxCUIs transparently listed in `reports/terminology_review.csv`). |
| LOINC unit rules | Static CSV | **EXTERNALIZED + GUARDED** | `mappings/canonical_units.csv` (strict `4548-4` → `%` only; `59261-8` separate) + `curated.lab_code_unit_status` refusing un-united queries on all `5` real mixed-unit LOINC codes (`422`). |
| UI terminology labels, brand hints & ingredient list | Hardcoded dictionaries in `frontend/src/queryHelpers.ts` | **EXTERNALIZED** | `mappings/terminology_labels.json` + `mappings/medication_ingredients.csv` served dynamically via `GET /v1/metadata/terminology`. Terminology dictionaries are loaded dynamically; fixed clinical examples still appear in the UI and assistant prompt. |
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

- The previous zero-hardcoding scan did not cover the assistant prompt and is not a claim that the current project has no hardcoded values.
- Automated regression suite (`pytest --cov=clinguard --cov-branch --strict-markers`): **`83 passed`** (including `test_zero_hardcoded_config_fails_loudly_and_terminology_endpoint_is_dynamic`, all 14 audit bug regressions, 8 Hypothesis property suites, and zero-PII log verification).
- Schemathesis OpenAPI fuzzing: **`717 / 717` passed** (`0` HTTP `500`s).
- True end-to-end raw-CSV differential oracle: **`66 == 66` (`membership_match = True`)**.

## 4. Current Code Review (December 2026)

| Finding | Location | Effect / recommendation |
| --- | --- | --- |
| Clinical examples and codes in the model prompt | `src/clinguard/chat_assistant.py` (`system` prompt) | Fixed few-shot examples can influence interpretation. They do not substitute a patient count, but can bias an AI proposal. Keep review and validation; consider versioned, configurable examples and broader evaluation. |
| Ollama endpoint | `src/clinguard/chat_assistant.py` | Default is local; `CLINGUARD_OLLAMA_URL` permits a different local HTTP origin. |
| Session identity | `src/clinguard/query.py` | Client session IDs remain optional and unauthenticated; the persistent pairwise disclosure gate is global and does not rely on them. |
| Fixed synthetic validation data and suppression example | `src/clinguard/validation_lab.py`, `frontend/src/App.tsx` | Intentional demo/test examples, not measured production data. The placeholder `NONEXISTENT-999` assumes it will not match a real code. |
| Hard minimum disclosure threshold | `src/clinguard/config.py` | Intentional problem requirement; configuration can increase but not decrease the floor of 10. |
| Dates, numeric precision and age limits | `src/clinguard/normalize.py`, `src/clinguard/query.py`, frontend validation | Explicit validation policies; changes require coordinated review so layers remain consistent. |
| Structured query scope | `src/clinguard/query.py`, `src/clinguard/chat_assistant.py` | One inclusion diagnosis, one explicitly recognized excluded diagnosis, one medication, one numeric lab and limited timing. Other clinical logic must not be presented as supported. |

### Code quality and remaining risks

- A persistent global pairwise check blocks counts close to previously released counts. This is not a guarantee against inference from combinations, equal counts, other channels, or disclosures predating the ledger; production requires separately reviewed disclosure controls.
- Natural-language grounding relies on regular expressions and model proposals, so it can reject valid wording or misunderstand a question. Users must review filters. Exclusion recognition is limited to an explicit terminal diagnosis phrase, and follow-up questions after an exclusion require a fresh conversation.
- `pipeline.py` and `App.tsx` are large files (about 1,671 and 1,374 lines at this review). Separating ingestion stages and UI components would improve maintainability and make changes easier to review. Count and internal membership queries now share the same SQL compiler.
- The frontend has TypeScript build checking but no lint or test script in `frontend/package.json`; the old pattern interpreter in `frontend/src/questionInterpreter.ts` appears unused by the current UI. Confirm before removal.
- Earlier numerical claims in this document describe previous runs, not proof that the current working tree passed those checks. Rerun checks before relying on them.

### Checks run for this review

- `pytest -q`: **113 passed**, with one Starlette TestClient/httpx deprecation warning.
- Frontend `npm run build`: passed after the chatbot changes; Vite reported a bundle-size warning.
- These checks do not prove clinical correctness or protection against query differencing.

## Subsequent changes

The Ollama origin is configurable using `CLINGUARD_OLLAMA_URL` and is restricted to local HTTP addresses. Prompt examples moved to `mappings/assistant_examples.json`; they remain fixed examples by design. The dashboard no longer specifies a shared session ID for queries. Intentional constants, synthetic validation examples, and policy constraints remain.

The API now uses a persistent private cross-session ledger to withhold counts within the disclosure floor of a previous released count. This is a conservative pairwise heuristic, not complete protection against composition or metadata disclosure. The API catalog and manifest omit exact cohort counts that could bypass that check. See README for storage and operational limits.
