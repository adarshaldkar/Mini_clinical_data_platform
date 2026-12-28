"""
Independent pure-Python reference oracle for differential verification against DuckDB SQL.

Provides TWO levels of verification:
1. `compute_required_cohort_python_oracle(db_path)` — queries curated snapshot with pure Python
   sets/dicts/Decimal (verifies SQL cohort compiler independently of DuckDB SQL joins).
2. `compute_required_cohort_from_raw_csvs(data_dir, mappings_dir)` & `verify_raw_csv_oracle_parity(...)`
   (BUG-13) — reads the 4 ORIGINAL raw CSV files directly using pure Python `csv.DictReader`
   (zero DuckDB code!), computes qualifying raw patient IDs, projects through the local HMAC key,
   and asserts EXACT PATIENT-SET MEMBERSHIP EQUALITY (`raw_keys == duckdb_keys`) without exposing IDs!
"""

from __future__ import annotations

import csv
import operator
import time
from collections import Counter
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

from clinguard.config import DEFAULT_MAPPINGS_DIR, load_research_question
from clinguard.logging_config import get_logger
from clinguard.normalize import (
    completed_age_years,
    load_ingredient_map,
    load_unit_rules,
    parse_literal_calendar_date,
    parse_lossless_decimal,
)
from clinguard.privacy import load_or_create_secret, pseudonymize_id
from clinguard.query import (
    _compute_internal_cohort_keys,
    get_required_research_question,
    open_hardened_readonly,
)

_PY_OPS = {
    ">": operator.gt,
    ">=": operator.ge,
    "<": operator.lt,
    "<=": operator.le,
    "=": operator.eq,
}

log = get_logger("clinguard.oracle")


def compute_required_cohort_python_oracle(db_path: Path, rq: dict[str, object] | None = None) -> int:
    """Independently compute the configured cohort count from curated tables."""
    rq = rq or load_research_question()
    ingredient = str(rq["ingredient"])
    min_age = int(rq["minimum_age_at_first_medication"])
    diagnosis = str(rq["diagnosis_code"])
    lab_code = str(rq["lab_code"])
    lab_unit = str(rq["lab_unit"])
    compare = _PY_OPS[str(rq["lab_operator"])]
    threshold = Decimal(str(rq["lab_threshold"]))
    temporal = str(rq["temporal_rule"])

    con = open_hardened_readonly(db_path)
    try:
        uncertain: set[str] = {
            pk
            for (pk,) in con.execute(
                "SELECT patient_key FROM first_exposure_uncertainty WHERE ingredient_name IN (?, '*')",
                [ingredient],
            ).fetchall()
        }
        diagnosed: set[str] = {
            pk
            for (pk,) in con.execute(
                "SELECT DISTINCT patient_key FROM conditions WHERE snomed_code = ?", [diagnosis]
            ).fetchall()
        }
        patients: set[str] = {pk for (pk,) in con.execute("SELECT patient_key FROM patients").fetchall()}

        first_exposure: dict[str, tuple[date, int]] = {}
        for pk, start_d, age_at_start in con.execute(
            """
            SELECT m.patient_key, m.start_date, m.age_at_start_years
            FROM medications m
            JOIN medication_ingredients mi ON mi.medication_key = m.event_key
            WHERE mi.ingredient_name = ?
            """,
            [ingredient],
        ).fetchall():
            prev = first_exposure.get(pk)
            if prev is None or start_d < prev[0]:
                first_exposure[pk] = (start_d, int(age_at_start))

        eligible: dict[str, date] = {
            pk: first_d
            for pk, (first_d, age_at_start) in first_exposure.items()
            if pk in patients and pk in diagnosed and pk not in uncertain and age_at_start >= min_age
        }

        qualifying: set[str] = set()
        for pk, obs_d, val in con.execute(
            """
            SELECT patient_key, observed_date, numeric_value
            FROM observations
            WHERE loinc_code = ? AND canonical_unit = ? AND value_kind = 'numeric' AND numeric_value IS NOT NULL
            """,
            [lab_code, lab_unit],
        ).fetchall():
            first_d = eligible.get(pk)
            if first_d is None or not compare(Decimal(str(val)), threshold):
                continue
            if temporal == "lab_after_first_drug" and not obs_d > first_d:
                continue
            if temporal == "lab_on_or_after_first_drug" and not obs_d >= first_d:
                continue
            qualifying.add(pk)

        return len(qualifying)
    finally:
        con.close()


def compute_required_cohort_from_raw_csvs(
    data_dir: Path,
    mappings_dir: Path = DEFAULT_MAPPINGS_DIR,
    rq: dict[str, object] | None = None,
) -> set[str]:
    """
    TRUE end-to-end independent pure-Python reference oracle (BUG-13).
    Reads the 4 raw source CSV files directly (no DuckDB!) and returns the qualifying raw patient ID set.
    """
    rq = rq or load_research_question(mappings_dir)
    ingredient_map = load_ingredient_map(mappings_dir)
    unit_rules = load_unit_rules(mappings_dir)

    target_ingredient = str(rq["ingredient"]).strip().lower()
    min_age = int(rq["minimum_age_at_first_medication"])
    target_diagnosis = str(rq["diagnosis_code"]).strip()
    target_lab = str(rq["lab_code"]).strip()
    target_unit = str(rq["lab_unit"]).strip().lower()
    compare = _PY_OPS[str(rq["lab_operator"])]
    threshold = Decimal(str(rq["lab_threshold"]))
    temporal = str(rq["temporal_rule"])

    # Build expected keywords for target ingredient
    target_keywords: set[str] = set()
    code_to_keywords: dict[str, list[str]] = {}
    code_has_target: set[str] = set()
    for code, ings in ingredient_map.items():
        code_to_keywords[code] = [i["expected_keyword"] for i in ings]
        for i in ings:
            if i["ingredient_name"] == target_ingredient:
                code_has_target.add(code)
                if i["expected_keyword"]:
                    target_keywords.add(i["expected_keyword"])

    # 1. Patients: validate dates, exact dedup, quarantine conflicting duplicate IDs
    surviving_patients: list[tuple[str, date]] = []
    seen_p_rows: set[tuple[str, ...]] = set()
    with (data_dir / "patients.csv").open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        cols = sorted(reader.fieldnames or [])
        expected_len = len(cols)
        for row in reader:
            if None in row or len(row) != expected_len:
                continue
            pid = (row.get("Id") or "").strip()
            raw_birth = (row.get("BIRTHDATE") or "").strip()
            raw_death = (row.get("DEATHDATE") or "").strip()
            if not pid or not raw_birth:
                continue
            bd = parse_literal_calendar_date(raw_birth)
            if bd is None:
                continue
            if raw_death:
                dd = parse_literal_calendar_date(raw_death)
                if dd is None or dd < bd:
                    continue
            row_sig = tuple((row.get(c) or "") for c in cols)
            if row_sig in seen_p_rows:
                continue
            seen_p_rows.add(row_sig)
            surviving_patients.append((pid, bd))

    id_counts = Counter(pid for pid, _ in surviving_patients)
    valid_patients: dict[str, date] = {pid: bd for pid, bd in surviving_patients if id_counts[pid] == 1}
    log.info("[ORACLE STAGE 1/4] Validated raw patients.csv -> %d valid patients", len(valid_patients))

    # 2. Conditions: diagnosed with target SNOMED code on any valid date >= birth
    diagnosed: set[str] = set()
    with (data_dir / "conditions.csv").open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        expected_len = len(reader.fieldnames or [])
        for row in reader:
            if None in row or len(row) != expected_len:
                continue
            pid = (row.get("PATIENT") or "").strip()
            if pid not in valid_patients:
                continue
            code = (row.get("CODE") or "").strip()
            if code != target_diagnosis:
                continue
            sd = parse_literal_calendar_date(row.get("START"))
            if sd is None or sd < valid_patients[pid]:
                continue
            diagnosed.add(pid)
    log.info("[ORACLE STAGE 2/4] Scanned raw conditions.csv -> %d patients with diagnosis %s", len(diagnosed), target_diagnosis)

    # 3. Medications: earliest exposure + first_exposure_uncertainty
    first_med_date: dict[str, date] = {}
    uncertain_patients: set[str] = set()
    with (data_dir / "medications.csv").open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        expected_len = len(reader.fieldnames or [])
        for row in reader:
            if None in row or len(row) != expected_len:
                continue
            pid = (row.get("PATIENT") or "").strip()
            if pid not in valid_patients:
                continue
            code = (row.get("CODE") or "").strip()
            desc = (row.get("DESCRIPTION") or "").strip()
            desc_lower = desc.lower()
            sd = parse_literal_calendar_date(row.get("START"))

            if not code:
                if not desc or any(kw in desc_lower for kw in target_keywords):
                    uncertain_patients.add(pid)
                continue

            is_mapped = code in ingredient_map
            code_conflict = is_mapped and desc != "" and not any(kw in desc_lower for kw in code_to_keywords[code])
            bad_start = sd is None or sd < valid_patients[pid]

            if code_conflict or bad_start:
                if code in code_has_target or any(kw in desc_lower for kw in target_keywords):
                    uncertain_patients.add(pid)
                continue

            if not is_mapped:
                if any(kw in desc_lower for kw in target_keywords):
                    uncertain_patients.add(pid)
                continue

            if code in code_has_target:
                prev = first_med_date.get(pid)
                if prev is None or sd < prev:
                    first_med_date[pid] = sd

    eligible: dict[str, date] = {
        pid: fdate
        for pid, fdate in first_med_date.items()
        if pid in diagnosed
        and pid not in uncertain_patients
        and completed_age_years(valid_patients[pid], fdate) >= min_age
    }
    log.info("[ORACLE STAGE 3/4] Scanned raw medications.csv -> %d age+diagnosis eligible patients for %s", len(eligible), target_ingredient)

    # 4. Observations: exact unit/bounds/threshold/temporal check
    qualifying: set[str] = set()
    lab_rules = unit_rules.get(target_lab)
    with (data_dir / "observations.csv").open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        expected_len = len(reader.fieldnames or [])
        for row in reader:
            if None in row or len(row) != expected_len:
                continue
            pid = (row.get("PATIENT") or "").strip()
            fdate = eligible.get(pid)
            if fdate is None:
                continue
            code = (row.get("CODE") or "").strip()
            if code != target_lab:
                continue
            od = parse_literal_calendar_date(row.get("DATE"))
            if od is None or od < valid_patients[pid]:
                continue
            if temporal == "lab_after_first_drug" and not (od > fdate):
                continue
            if temporal == "lab_on_or_after_first_drug" and not (od >= fdate):
                continue
            raw_val = (row.get("VALUE") or "").strip()
            dec = parse_lossless_decimal(raw_val)
            if dec is None:
                continue
            raw_unit = (row.get("UNITS") or "").strip().lower()
            if lab_rules is not None:
                spec = lab_rules.get(raw_unit)
                if spec is None:
                    continue
                norm_val = (dec * spec["factor"] + spec["offset"]).quantize(Decimal("0.000001"))
                if norm_val <= spec["min_exclusive"] or norm_val > spec["max_inclusive"]:
                    continue
                norm_unit = spec["canonical_unit"].lower()
            else:
                norm_val = dec
                norm_unit = raw_unit
            if norm_unit != target_unit:
                continue
            if compare(norm_val, threshold):
                qualifying.add(pid)

    log.info("[ORACLE STAGE 4/4] Scanned raw observations.csv -> raw-CSV differential cohort computed")
    return qualifying


def verify_raw_csv_oracle_parity(
    data_dir: Path,
    db_path: Path,
    secret_path: Path,
    mappings_dir: Path = DEFAULT_MAPPINGS_DIR,
    rq: dict[str, object] | None = None,
) -> dict[str, Any]:
    """
    Verify true end-to-end differential parity between raw CSV pure-Python oracle and DuckDB snapshot:
    checks BOTH count equality AND exact HMAC-projected qualifying patient_key set equality!
    """
    t0 = time.perf_counter()
    log.info("[ORACLE PARITY START] Running independent pure-Python raw-CSV scan vs DuckDB curated SQL")
    rq = rq or load_research_question(mappings_dir)
    secret = load_or_create_secret(secret_path)
    raw_ids = compute_required_cohort_from_raw_csvs(data_dir, mappings_dir=mappings_dir, rq=rq)
    raw_keys = {pseudonymize_id(secret, "patient", rid, prefix="P_", length=32) for rid in raw_ids}
    sql_keys = _compute_internal_cohort_keys(db_path, get_required_research_question(mappings_dir))
    count_match = len(raw_keys) == len(sql_keys)
    membership_match = raw_keys == sql_keys
    log.info(
        "[ORACLE PARITY DONE] count_match=%s | membership_match=%s | elapsed=%.2fs",
        count_match,
        membership_match,
        time.perf_counter() - t0,
    )
    return {
        "oracle_count": len(raw_keys),
        "sql_count": len(sql_keys),
        "count_match": count_match,
        "membership_match": membership_match,
    }
