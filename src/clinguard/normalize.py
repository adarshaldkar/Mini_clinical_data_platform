"""
Strict normalization & validation primitives (dates, completed age, Decimal labs, terminology).

Design rules (from LLD 03, Testing Matrix 04 & Audit Fixes BUG-10/BUG-11):
- Dates: strict ISO calendar date OR full ISO timestamp with valid wall-clock time ranges
  (00..23:00..59[:00..59], valid timezone offset), year range 1850..2150 identical to SQL.
  Extracts literal written calendar date; NEVER converts timezone to UTC.
- Completed age: exact year/month/day comparison identical between Python and SQL.
  Leap-day convention: Feb 29 birthday turns next age on March 1 in non-leap years.
- Numeric labs: ONE explicit decimal grammar rejecting underscores ("5_7"), silent underflow
  ("1e-9999999999"), overflow, NaN/Infinity, booleans, and precision truncation (>6 decimal places).
- Mapping loaders fail loudly on missing, empty, malformed, or internally contradictory files.
"""

from __future__ import annotations

import csv
import hashlib
import re
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path

_STRICT_DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
_STRICT_TS_RE = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})(?::(\d{2})(?:\.(\d{1,9}))?)?(Z|([+-])(\d{2}):?(\d{2}))$"
)
# Explicit clinical numeric grammar: optional sign, digits (no underscores!), optional fraction,
# optional bounded exponent (at most 2 digits, checked within [-20, 20] to prevent underflow/overflow).
_STRICT_NUMERIC_RE = re.compile(
    r"^([+-]?(?:\d+(?:\.\d+)?|\.\d+))(?:[eE]([+-]?\d{1,2}))?$"
)
_MAX_ABS_DECIMAL = Decimal("999999999999")  # Fits cleanly in DECIMAL(18, 6)
_MIN_QUANT = Decimal("0.000001")

_REQUIRED_INGREDIENT_COLS = {"rxnorm_code", "ingredient_code", "ingredient_name", "expected_keyword"}
_REQUIRED_UNIT_COLS = {
    "loinc_code",
    "accepted_unit",
    "value_kind",
    "canonical_unit",
    "conversion_type",
    "factor",
    "offset",
    "min_exclusive",
    "max_inclusive",
}


def parse_literal_calendar_date(raw_value: str | None) -> date | None:
    """
    Validate an ISO date (YYYY-MM-DD) or full ISO timestamp and return the literal
    calendar date AS WRITTEN (no UTC/timezone conversion).
    Year bounds (1850..2150) match DuckDB SQL STRICT_ISO_REGEX identically.
    """
    if raw_value is None:
        return None
    text = raw_value.strip()
    if not text:
        return None

    m_date = _STRICT_DATE_RE.match(text)
    if m_date:
        try:
            y, mo, d = int(m_date.group(1)), int(m_date.group(2)), int(m_date.group(3))
            if y < 1850 or y > 2150:
                return None
            return date(y, mo, d)
        except ValueError:
            return None

    m_ts = _STRICT_TS_RE.match(text)
    if m_ts:
        try:
            y, mo, d = int(m_ts.group(1)), int(m_ts.group(2)), int(m_ts.group(3))
            hh, mm = int(m_ts.group(4)), int(m_ts.group(5))
            ss = int(m_ts.group(6)) if m_ts.group(6) is not None else 0
            if y < 1850 or y > 2150:
                return None
            if not (0 <= hh <= 23 and 0 <= mm <= 59 and 0 <= ss <= 59):
                return None
            if m_ts.group(8) != "Z":
                oh, om = int(m_ts.group(10)), int(m_ts.group(11))
                if not (0 <= oh <= 14 and 0 <= om <= 59):
                    return None
                if oh == 14 and om > 0:
                    return None
            return date(y, mo, d)
        except ValueError:
            return None

    return None


def completed_age_years(birth_date: date, event_date: date) -> int:
    """
    Exact completed years on event_date (matches DuckDB SQL formula identically).
    Feb 29 birthday turns next age on March 1 in non-leap years.
    """
    return (
        event_date.year
        - birth_date.year
        - int((event_date.month, event_date.day) < (birth_date.month, birth_date.day))
    )


def parse_lossless_decimal(raw_value: str | None) -> Decimal | None:
    """
    Parse a finite clinical numeric string losslessly into DECIMAL(18, 6) range.
    Explicit grammar rejects underscores ("5_7"), silent underflow ("1e-9999999999"),
    overflow, NaN, Infinity, booleans, garbage text, or >6 fractional digits.
    """
    if raw_value is None or isinstance(raw_value, bool):
        return None
    text = str(raw_value).strip()
    m = _STRICT_NUMERIC_RE.match(text)
    if not m:
        return None
    mantissa, exp_str = m.group(1), m.group(2)
    if exp_str is not None:
        exp_val = int(exp_str)
        if exp_val < -20 or exp_val > 20:
            return None
    try:
        dec = Decimal(text)
    except InvalidOperation:
        return None
    if not dec.is_finite():
        return None
    if abs(dec) >= _MAX_ABS_DECIMAL:
        return None
    # Prevent silent underflow to zero when mantissa contains non-zero digits
    mantissa_has_nonzero = any(ch in "123456789" for ch in mantissa)
    if mantissa_has_nonzero and dec == 0:
        return None
    # Verify lossless fit at scale=6 (no silent rounding or underflow!)
    try:
        quantized = dec.quantize(_MIN_QUANT)
    except InvalidOperation:
        return None
    if quantized != dec:
        return None
    return dec.normalize()


def load_ingredient_map(mappings_dir: Path) -> dict[str, list[dict[str, str]]]:
    """
    Load and validate verified RxNorm product -> one-to-many generic ingredient map.
    Fails loudly if file is missing, empty, missing mandatory columns, or malformed (BUG-11).
    """
    path = mappings_dir / "medication_ingredients.csv"
    if not path.exists() or not path.is_file():
        raise FileNotFoundError(f"Required medication mapping file missing: {path.name}")

    mapping: dict[str, list[dict[str, str]]] = {}
    seen_pairs: set[tuple[str, str]] = set()
    with path.open(encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        fieldnames = {c.strip() for c in (reader.fieldnames or [])}
        missing_cols = _REQUIRED_INGREDIENT_COLS - fieldnames
        if missing_cols:
            raise ValueError(f"medication_ingredients.csv missing required columns: {sorted(missing_cols)}")
        for line_no, row in enumerate(reader, start=2):
            code = (row.get("rxnorm_code") or "").strip()
            ing_code = (row.get("ingredient_code") or "").strip()
            ing_name = (row.get("ingredient_name") or "").strip().lower()
            keyword = (row.get("expected_keyword") or "").strip().lower()
            if not code or not ing_code or not ing_name or not keyword:
                raise ValueError(f"medication_ingredients.csv line {line_no} has blank required field(s).")
            if (code, ing_name) in seen_pairs:
                raise ValueError(f"medication_ingredients.csv line {line_no} has duplicate mapping ({code}, {ing_name}).")
            seen_pairs.add((code, ing_name))
            mapping.setdefault(code, []).append(
                {
                    "ingredient_code": ing_code,
                    "ingredient_name": ing_name,
                    "expected_keyword": keyword,
                }
            )
    if not mapping:
        raise ValueError("medication_ingredients.csv is empty; at least one verified mapping is required.")
    return mapping


def load_unit_rules(mappings_dir: Path) -> dict[str, dict[str, dict]]:
    """
    Load and validate controlled LOINC unit rules indexed as:
      rules[loinc_code][accepted_unit_lower] = {...}
    Fails loudly if missing, empty, invalid numeric factors, or contradictory canonical units (BUG-11).
    """
    path = mappings_dir / "canonical_units.csv"
    if not path.exists() or not path.is_file():
        raise FileNotFoundError(f"Required unit mapping file missing: {path.name}")

    rules: dict[str, dict[str, dict]] = {}
    canonical_by_loinc: dict[str, str] = {}
    with path.open(encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        fieldnames = {c.strip() for c in (reader.fieldnames or [])}
        missing_cols = _REQUIRED_UNIT_COLS - fieldnames
        if missing_cols:
            raise ValueError(f"canonical_units.csv missing required columns: {sorted(missing_cols)}")
        for line_no, row in enumerate(reader, start=2):
            code = (row.get("loinc_code") or "").strip()
            acc = (row.get("accepted_unit") or "").strip()
            canon = (row.get("canonical_unit") or "").strip()
            vkind = (row.get("value_kind") or "").strip().lower()
            ctype = (row.get("conversion_type") or "").strip().lower()
            if not code or not acc or not canon or vkind not in {"numeric", "categorical"} or ctype not in {"identity", "linear"}:
                raise ValueError(f"canonical_units.csv line {line_no} has invalid or blank metadata.")
            prev_canon = canonical_by_loinc.get(code)
            if prev_canon is not None and prev_canon != canon:
                raise ValueError(f"canonical_units.csv has contradictory canonical_unit for LOINC {code}.")
            canonical_by_loinc[code] = canon

            factor = parse_lossless_decimal(row.get("factor"))
            offset = parse_lossless_decimal(row.get("offset"))
            min_exc = parse_lossless_decimal(row.get("min_exclusive"))
            max_inc = parse_lossless_decimal(row.get("max_inclusive"))
            if factor is None or factor <= 0 or offset is None or min_exc is None or max_inc is None:
                raise ValueError(f"canonical_units.csv line {line_no} has invalid numeric conversion or bounds.")
            if max_inc <= min_exc:
                raise ValueError(f"canonical_units.csv line {line_no} has max_inclusive <= min_exclusive.")
            if acc.lower() in rules.get(code, {}):
                raise ValueError(f"canonical_units.csv line {line_no} has duplicate rule for ({code}, {acc}).")

            rules.setdefault(code, {})[acc.lower()] = {
                "value_kind": vkind,
                "canonical_unit": canon,
                "conversion_type": ctype,
                "factor": factor,
                "offset": offset,
                "min_exclusive": min_exc,
                "max_inclusive": max_inc,
            }
    if not rules:
        raise ValueError("canonical_units.csv is empty; at least one verified unit rule is required.")
    return rules


def compute_mapping_checksums(mappings_dir: Path) -> dict[str, str]:
    """Compute SHA-256 prefixes (16 hex) for all terminology & research configuration files."""
    checksums: dict[str, str] = {}
    for fname in ("medication_ingredients.csv", "canonical_units.csv", "research_question.json"):
        p = mappings_dir / fname
        if p.exists() and p.is_file():
            checksums[fname] = hashlib.sha256(p.read_bytes()).hexdigest()[:16]
    return checksums
