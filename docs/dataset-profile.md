# Official Dataset Profile & Measured Benchmarks (`coherent-clinical-data-csv`)

> **Measured:** 28 Dec 2026 on local Windows machine · **DuckDB `2.0.1`** · **Python `3.11.9`**
> **Privacy guarantee:** Zero patient IDs, names, addresses, or individual records appear in this document.

---

## 1. File Manifest & Measured DuckDB Ingestion Benchmark

All four CSVs loaded with `all_varchar=true` (zero auto-typing coercion):

| File | Size | SHA-256 (first 16) | Rows | Columns | Ingest Time |
| --- | ---: | --- | ---: | ---: | ---: |
| `patients.csv` | 0.99 MB | `74d1c883ff5642b6` | 3,539 | 25 | 0.24s |
| `conditions.csv` | 4.31 MB | `f2bf7d3ac48c8ef1` | 35,874 | 6 | 0.14s |
| `medications.csv` | 86.90 MB | `24b77210359a7a68` | 371,210 | 13 | 0.75s |
| `observations.csv` | 232.94 MB | `ef55fdfdb58fa4c7` | 1,480,409 | 8 | 1.70s |
| **Total** | **325.14 MB** | — | **1,891,032** | — | **2.86s** |

### Exact Headers
- `patients.csv`: `Id, BIRTHDATE, DEATHDATE, SSN, DRIVERS, PASSPORT, PREFIX, FIRST, LAST, SUFFIX, MAIDEN, MARITAL, RACE, ETHNICITY, GENDER, BIRTHPLACE, ADDRESS, CITY, STATE, COUNTY, ZIP, LAT, LON, HEALTHCARE_EXPENSES, HEALTHCARE_COVERAGE`
- `conditions.csv`: `START, STOP, PATIENT, ENCOUNTER, CODE, DESCRIPTION`
- `medications.csv`: `START, STOP, PATIENT, PAYER, ENCOUNTER, CODE, DESCRIPTION, BASE_COST, PAYER_COVERAGE, DISPENSES, TOTALCOST, REASONCODE, REASONDESCRIPTION`
- `observations.csv`: `DATE, PATIENT, ENCOUNTER, CODE, DESCRIPTION, VALUE, UNITS, TYPE`

---

## 2. Measured Data Quality Findings

| Check | `patients` | `conditions` | `medications` | `observations` |
| --- | ---: | ---: | ---: | ---: |
| **Exact duplicate rows** | 0 | 0 | 0 | **1,249** *(1,249 pairs)* |
| **Duplicate `Id`** | 0 | — | — | — |
| **Blank `Id` / `PATIENT`** | 0 | 0 | 0 | 0 |
| **Orphan `PATIENT` refs** | — | 0 | 0 | 0 |
| **Blank critical `CODE`/`START`/`DATE`/`VALUE`** | 0 | 0 | 0 | 0 |
| **Invalid date strings** | 0 | 0 | 0 | 0 |
| **`STOP < START` anomalies** | — | 0 | **70** | — |

### Mixed Date & Timestamp Formats (Confirmed!)
| Column | Blank | Date-only (`YYYY-MM-DD`) | ISO Timestamp (`YYYY-MM-DDT...`) | Range |
| --- | ---: | ---: | ---: | --- |
| `patients.BIRTHDATE` | 0 | 3,539 | 0 | `1911-09-06` → `2003-07-15` |
| `patients.DEATHDATE` | 2,000 | 1,539 | 0 | — |
| `conditions.START` | 0 | 35,874 | 0 | `1912-01-22` → `2021-07-21` |
| `conditions.STOP` | 22,007 | 13,867 | 0 | — |
| `medications.START` | 0 | 0 | 371,210 | `1912-01-23` → `2021-07-22` |
| `medications.STOP` | 11,819 | 0 | 359,391 | — |
| `observations.DATE` | 0 | 0 | 1,480,409 | `1911-12-24` → `2021-07-24` |

### Observations `TYPE` & Units
- `numeric`: `1,372,101` rows (`0` blank units)
- `text`: `108,308` rows
- **Multi-unit LOINC codes in official snapshot:** `0` (every LOINC code has consistent units in the supplied folder — our normalization engine still handles IFCC `mmol/mol` → NGSP `%` conversion and quarantines invalid units for unseen folders and bad-input tests!)

---

## 3. Clinical Code Profiling (Critical for Exactness)

### Diabetes in `conditions.csv`
- **`44054006` (`Diabetes`): `382` rows** ← exact required code!
- Also present (must NOT be swept in via naive `LIKE '%diabetes%'`):
  - `15777000` (`Prediabetes`): `1,516` rows
  - Diabetic complications (`368581000119106`, `422034002`, `1551000119108`, etc.): `390` rows
  - `427089005` (`Diabetes from Cystic Fibrosis`): `1` row

### Metformin in `medications.csv`
- Exactly one code/description in this dataset:
  - **`860975`** — `24 HR Metformin hydrochloride 500 MG Extended Release Oral Tablet` (`28,065` rows)
- Normalized generic ingredient: **`metformin`** (also supports combo/other formulations via versioned regex + RxNorm map for unseen folders).

### HbA1c in `observations.csv`
- **`4548-4`** (`Hemoglobin A1c/Hemoglobin.total in Blood`): `31,234` rows, **all in `%`**, `0` non-numeric, range **`2.3%` → `9.6%`**, `0` values `<= 0` or `> 20`.

---

## 4. Exact Research Question Baseline & Boundary Sensitivity

Query: *Patients aged >= 18 on earliest metformin `START` date, with SNOMED `44054006` on any date, and at least one HbA1c (`4548-4`, `%`) > `5.7` on a strictly later calendar day.*

| Metric | Distinct Patients |
| --- | ---: |
| Distinct patients with metformin (`860975`) | 215 |
| Distinct patients with diabetes (`44054006`) | 382 |
| Adults >= 18 on first metformin date with diabetes (`44054006`) | 215 |
| **EXACT answer (`> 5.7` AND `obs_date > first_met_date`)** | **66** |
| *Sensitivity: wrong `>= 5.7`* | *68 (+2 error)* |
| *Sensitivity: wrong same-day `>= first_met_date`* | *70 (+4 error)* |

---

## 5. Policy Decisions Locked In for `ClinGuard`

1. **No silent drops:** Every row from all 4 CSVs gets an explicit disposition (`ACCEPTED`, `DEDUPLICATED`, `QUARANTINED`, or `NORMALIZED_WARN`) recorded in `quarantine_log` with `source_file`, `row_num`, `rule_id`, and `reason` (zero raw PII in exported summaries).
2. **Exact duplicate deduplication:** Remove the **1,249** exact duplicate rows in `observations.csv` and log each with `EXACT_DUPLICATE`.
3. **Chronology (`STOP < START` — 70 medication rows):** Verified `0` metformin rows affected (11 cardiac/pulmonary codes: Verapamil, Digoxin, Warfarin, Amlodipine, etc.). Quarantine cleanly with reason `INVALID_STOP_BEFORE_START` and report exact row count!
4. **Dates as written:** Extract `LEFT(value, 10)` strictly after validating ISO date/timestamp format — **never timezone-convert**.
5. **Generic drug names:** Versioned deterministic normalizer + RxNorm ingredient map (maps `860975` and any other metformin/combo description in unseen folders to `metformin`).
6. **Lab units:** Canonical unit table (`4548-4` → `%`, supports IFCC `mmol/mol` conversion `(0.09148 * val) + 2.152`, quarantines unrecognized units).
7. **Privacy:** HMAC-SHA256 stable pseudonymization with per-install secret kept outside DB/repo across all IDs (`Id`, `PATIENT`, `ENCOUNTER`, `PAYER`); drop all direct PII (`FIRST`, `LAST`, `SSN`, `DRIVERS`, `PASSPORT`, `ADDRESS`, `CITY`, `ZIP`, `LAT`, `LON`, etc.).
8. **Small-cell suppression:** Strictly refuse any count `0–9` inclusive (HTTP `403`, generic `"cohort_below_minimum"` message, no exact blocked count leaked in API/UI/logs).
9. **Date shifting:** Implement *only* with verified exact invariance (derive `age_at_first_metformin` cleanly or preserve exact leap-year anniversary offset) and automated invariance test proving `66 == 66`!
