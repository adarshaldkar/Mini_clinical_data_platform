# ClinGuard — Privacy-Preserving Clinical Data Platform (`v0.2.0`)

> **Dumroo Hackathon 2026 · Problem 3 (Healthcare)**
> **Live Synthetic Preview:** https://hackathon-three-steel.vercel.app *(34-patient synthetic demo built in ephemeral `/tmp` at startup — zero MITRE CSVs or private files hosted; run locally with the MITRE dataset to reproduce **`66`** across `1,891,032` records).*
>
> Physically separated DuckDB ETL pipeline, versioned immutable snapshots, config-driven research question (`mappings/research_question.json`), independent RFC-4180 CSV row counting & zero-silent-drop disposition ledger, verified RxNorm/LOINC terminology & lab-unit governance, strict `DECIMAL(18, 6)` grammar, domain-separated HMAC-SHA256 identifier replacement, unified `>=10` disclosure floor + persistent cross-session disclosure ledger, hardened read-only FastAPI API, true raw-CSV membership-set pure-Python oracle, Reproducible Evidence Manifest, live Validation Lab, category-only zero-PII terminal execution traces, and React + Recharts dashboard.

## Local AI research assistant

The Cohort Explorer includes an optional local Ollama assistant. Install and start Ollama with the `llama3.2:latest` model available (`ollama list`); set `CLINGUARD_OLLAMA_MODEL` if you use a different locally installed model. Restart the ClinGuard API after setting environment variables. Ollama defaults to `127.0.0.1:11434`; set `CLINGUARD_OLLAMA_URL` to a different local HTTP origin if needed. The API sends the question and public terminology mappings to that local service, not the clinical rows or an external AI provider (zero external cloud LLM API keys).

Ask a research question, inspect the proposed structured filters and preview, then click **Run Safe Aggregate Query**. The count is computed by DuckDB through the existing disclosure gate, not invented by the model. The assistant supports only the engine's available combinations (one diagnosis, one optional excluded diagnosis, one drug, one lab threshold, minimum age at first drug, and supported timing rules). It should ask for clarification or refuse unsupported requests. The model can still misunderstand or omit details: users must review every proposed filter. Avoid entering patient identifiers; the project is a synthetic-data research prototype. The first model request may take longer while the model loads.

You can ask about other conditions, medications and labs, such as hypertension with lisinopril or total cholesterol above 200 mg/dL. If a diagnosis or lab is not in the bundled terminology labels, include its explicit `SNOMED` or `LOINC` code. An accepted code is not proof that the code exists in the dataset or that its label is clinically verified; the same small-cohort disclosure gate applies. Medication ingredient and lab-unit coverage remain incomplete.

---

## Quick Start (One Command)

### 1. Install Python package (pinned versions in [`requirements-lock.txt`](requirements-lock.txt))
```bash
pip install -e ".[dev]"
```

### 2. Build & publish an immutable clinical snapshot from ANY 4-CSV folder
*(Never commit or upload raw CSVs, `.zip`, `.duckdb`, or `private/` files.)*
```bash
python -m clinguard.cli build --data-dir ./coherent-clinical-data-csv/coherent-clinical-data-csv --terminology-review ./reports/terminology_review.csv
```
*(Optional: add `--date-shift` for deterministic `±180d` per-patient date shifting with exact patient-set membership verification.)*

### 3. Cross-check DuckDB SQL against the true raw-CSV pure-Python oracle
```bash
python -m clinguard.cli verify-oracle --data-dir ./coherent-clinical-data-csv/coherent-clinical-data-csv
```

### 4. Run the full 119-test verification suite (coverage + Hypothesis properties + 6 clinical mutation kills + zero-PII logging + cross-session disclosure ledger + AI guardrails)
```bash
python -m pytest --cov=clinguard -q
```

### 5. Run the 7-scenario live bad-input & real-cohort boundary demonstration
```bash
python scripts/demonstrate_attacks.py
```

### 6. Start the hardened read-only API & React Dashboard
```bash
# Terminal 1: FastAPI (127.0.0.1:8000, read-only pinned snapshot, enable_external_access=false)
python -m clinguard.cli serve --host 127.0.0.1 --port 8000

# Terminal 2: React + Recharts dashboard (port 5173)
cd frontend && npm ci && npm run dev
```

---

## Measured Results on Official Dataset (DuckDB `2.0.1`, Python `3.11.9`)

- **Total source rows processed:** `1,891,032` (`325.14 MB`)
- **Full end-to-end runtime (incl. independent RFC-4180 CSV row count & pre/post SHA-256):** **`19.25s`** (`ingest 1.97s`, `transform/validate/publish 12.97s`)
- **Dynamic cohort query latency:** **`57.62ms`**
- **NLM RxNav-verified medication terminology coverage:** **`99.90%`** of accepted rows (`370,666` mapped rows across `152` active NLM-verified RxNorm codes; only `369` rows across `8` retired/404 RxCUIs left explicitly `UNMAPPED` in [`reports/terminology_review.csv`](reports/terminology_review.csv), zero substring guessing). Also includes verified metformin `861010` and combos `1043563` (`metformin` + `saxagliptin`) and `861748` (`metformin` + `glyburide`).
- **Real Upstream Clinical Anomaly Caught:** Quarantined **`175` rows** of `CODE_DESCRIPTION_CONFLICT` on RxNorm `833036` (source Synthea description says `"Captopril 25 MG Oral Tablet"`, whereas authoritative NLM RxNorm `833036` is `Acetaminophen 750 MG / Hydrocodone 7.5 MG`).
- **Lab unit governance (`curated.lab_code_unit_status`):** `1` controlled (`4548-4` strictly `%`), `111` single-unit unverified, **`5` mixed-unit unsupported** (`10834-0`, `1742-6`, `1920-8`, `33914-3`, `6768-6` — automatically refused with HTTP `422` if queried without an explicit `lab_unit`).
- **Row Reconciliation (Parent Source Rows — all `[OK]`):**
  - `patients.csv`: `3,539` in → `3,539` accepted (`0` dup, `0` quar)
  - `conditions.csv`: `35,874` in → `35,874` accepted (`0` dup, `0` quar)
  - `medications.csv`: `371,210` in → `371,035` accepted (`0` exact dup, `175` `CODE_DESCRIPTION_CONFLICT` quarantined; `70` `STOP_BEFORE_START` non-terminal warnings preserving valid `START` with `stop_date = NULL` and explicit `stop_date_status = 'CLEARED_STOP_BEFORE_START'`)
  - `observations.csv`: `1,480,409` in → `1,479,160` accepted (`1,249` `EXACT_DUPLICATE`, `0` quar)
- **Official Research Question Funnel & Answer** *(loaded from [`mappings/research_question.json`](mappings/research_question.json), computed dynamically)*: `3,539` valid patients → `215` metformin exposed → `215` age ≥ 18 → `215` with diabetes `44054006` → `70` with HbA1c > 5.7% any date → **`66` distinct patients** strictly after first metformin day
- **True End-to-End Raw-CSV Differential Oracle:** `Python oracle = 66 | DuckDB SQL = 66 | match = True (mode=raw-csv+membership)` (verifies both exact count and exact HMAC-projected qualifying patient-set equality!)
- **Automated Test Suite:** **`119 passed, 0 failed`** (`88%` coverage on core suite, including Hypothesis property tests, 12-case hand-computed clinical fixture + 6 targeted clinical mutation kills, zero-PII category-only log tests, cross-session disclosure ledger tests, and bidirectional AI grounding tests)
- **OpenAPI Fuzzing (Schemathesis v4.36.5):** **`523` generated fuzz cases across 21 endpoints** (`0` HTTP `500` server errors, `0` undocumented status codes)
- **Fresh GitHub Clone Verification:** Cloned clean from GitHub into an isolated temp directory with zero Ollama dependency — built an alternate dataset and verified `Python oracle = 12 | DuckDB SQL = 12 | match = True (mode=raw-csv+membership)`
- **Live Bad-Input Harness & Dashboard Validation Lab:** **`7/7 [PASS]`** (includes isolated synthetic real-cohort boundary sweep: `n=0->403`, `n=1->403`, `n=9->403`, `n=10->200(10)`, `n=11->200(11)`)
- **Frontend Production Build (`tsc && vite build`):** **`0` TypeScript errors** (`5.25s`) with searchable non-silent clinical suggestions, dependent-field locking, live plain-English query preview, immutable result snapshots, and stale-edit warnings

---

## Data Attribution & License

Built and verified using the synthetic **Coherent Data Set** (MITRE, [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/)). Raw clinical CSV files are **not** included in this repository. ClinGuard is a hackathon research prototype with documented privacy limits — not HIPAA/GDPR certified.

---

## API Endpoints (Mounted at both `/v1/*` and `/api/v1/*`)

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/health` | Service status, version, snapshot readiness, effective disclosure floor |
| `GET` | `/v1/pipeline/status` | Published `run_id`, policy versions, source digest, effective floor, timings |
| `GET` | `/v1/quality/summary` | File reconciliation, terminal dispositions, warnings, medication & lab-unit coverage (zero PII) |
| `GET` | `/v1/reports/manifest` *(alias `/reports/summary`)* | Reproducible Evidence Manifest with `mapping_checksums` & effective disclosure policy |
| `GET` | `/v1/metadata/catalog` | Top condition/drug/lab codes with `>= effective_min` distinct patients |
| `GET` | `/v1/metadata/terminology` | External public reference labels & all NLM-verified ingredients loaded dynamically from `mappings/` |
| `GET` | `/v1/cohorts/required` *(alias `/cohorts/metformin-hba1c`)* | Dynamic execution of `mappings/research_question.json` |
| `POST` | `/v1/cohorts/count` | Strict typed cohort builder (`422` sanitized, `403` suppressed `< effective_min`) |
| `GET` | `/v1/audit/queries` | Safe query audit trail & session differencing warnings (zero session identifiers exposed) |
| `POST` | `/v1/assistant/interpret` | Optional local Ollama query proposer (zero patient data sent; bidirectional grounding + human review required) |
| `POST` | `/v1/validation-lab/run` | Live sandboxed 7-scenario bad-input & real-cohort boundary verification (`0/1/9/10/11`) |

---

## Documentation Index

- [`docs/one-page-design-and-ai-log.md`](docs/one-page-design-and-ai-log.md) — Concise one-page design summary, differencing defense, honest limits & AI log
- [`docs/spec-compliance-audit.md`](docs/spec-compliance-audit.md) — Full requirement & BUG-01..BUG-14 audit compliance matrix
- [`docs/phases.md`](docs/phases.md) — Phase-by-phase build log & live final rehearsal checklist
- [`docs/dataset-profile.md`](docs/dataset-profile.md) — Verified PII-safe official dataset profile
- [`reports/evidence_manifest.json`](reports/evidence_manifest.json) & [`reports/quality_summary.json`](reports/quality_summary.json) — Freshly regenerated post-fix evidence reports

### Disclosure controls and limitations

Cohort counts below 10 are withheld. A persistent SQLite ledger in the private directory also blocks a proposed count when it differs by 1–9 from any previously released cohort count, across sessions, API workers, and restarts. The ledger serializes competing requests and fails closed when unavailable or full (`CLINGUARD_MAX_DISCLOSURE_RELEASES`, default 10000). Protect and back up this private ledger with the private snapshot; deleting, rolling it back, or using a different private directory resets its history. Counts disclosed before the ledger existed are not recorded automatically. The server will conservatively withhold some harmless queries.

This is a pairwise heuristic, **not a guarantee against differencing or composition attacks**: equal counts, combinations of multiple released values, metadata and previously released information can still leak information. Catalog entries do not include exact counts and the API manifest omits cohort funnel counts, but other dataset summaries and local files can reveal aggregate information. Production deployment requires authenticated access, protection of all output channels, durable centralized accounting, and a formally reviewed disclosure-control strategy such as differential privacy. The local CLI and generated files are for trusted operators and are not protected by this API ledger.

The configured examples for the local AI are in `mappings/assistant_examples.json`. They are illustrative, not answers. Always review the proposed filters.
