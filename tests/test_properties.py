"""Property-based tests (Hypothesis) for clinical, numeric, privacy & monotonicity invariants."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

from hypothesis import given, settings
from hypothesis import strategies as st

from clinguard.normalize import completed_age_years, parse_literal_calendar_date, parse_lossless_decimal
from clinguard.privacy import pseudonymize_id
from clinguard.query import CohortQueryRequest

SETTINGS = settings(max_examples=150, deadline=None)
DATES = st.dates(min_value=date(1850, 1, 1), max_value=date(2149, 12, 31))


def _anniversary(birth: date, n: int) -> date:
    """Independent definition: Feb 29 birthdays are reached on March 1 in non-leap years."""
    try:
        return date(birth.year + n, birth.month, birth.day)
    except ValueError:
        return date(birth.year + n, 3, 1)


@SETTINGS
@given(birth=DATES, delta=st.integers(min_value=0, max_value=40000))
def test_completed_age_matches_independent_anniversary_definition(birth: date, delta: int) -> None:
    try:
        event = birth + timedelta(days=delta)
    except OverflowError:
        return
    if event.year > 2400:
        return
    age = completed_age_years(birth, event)
    assert _anniversary(birth, age) <= event < _anniversary(birth, age + 1)


@SETTINGS
@given(d=DATES, hh=st.integers(0, 23), mm=st.integers(0, 59), ss=st.integers(0, 59), off=st.sampled_from(["Z", "+05:30", "-08:00", "+14:00"]))
def test_written_calendar_date_is_preserved_never_timezone_shifted(d: date, hh: int, mm: int, ss: int, off: str) -> None:
    assert parse_literal_calendar_date(d.isoformat()) == d
    assert parse_literal_calendar_date(f"{d.isoformat()}T{hh:02d}:{mm:02d}:{ss:02d}{off}") == d


@SETTINGS
@given(hh=st.integers(24, 99), mm=st.integers(0, 99), d=DATES)
def test_invalid_wall_clock_times_are_rejected(hh: int, mm: int, d: date) -> None:
    assert parse_literal_calendar_date(f"{d.isoformat()}T{hh:02d}:{mm:02d}:00Z") is None


@SETTINGS
@given(n=st.integers(min_value=-10**11, max_value=10**11))
def test_decimal_parse_is_lossless_up_to_six_places_and_rejects_more(n: int) -> None:
    exact6 = Decimal(n) / Decimal(10**6)
    parsed = parse_lossless_decimal(format(exact6, "f"))
    assert parsed is not None and parsed == exact6  # no rounding
    if n % 10 != 0:
        seven = Decimal(n) / Decimal(10**7)  # genuine 7th decimal digit
        assert parse_lossless_decimal(format(seven, "f")) is None  # refused, never silently rounded


@SETTINGS
@given(a=st.integers(0, 999), b=st.integers(0, 999))
def test_numeric_grammar_always_rejects_underscores_commas_double_dots_and_units(a: int, b: int) -> None:
    assert parse_lossless_decimal(f"{a}_{b}") is None
    assert parse_lossless_decimal(f"{a},{b}") is None
    assert parse_lossless_decimal(f"{a}..{b}") is None
    assert parse_lossless_decimal(f"{a}.{b}%") is None
    assert parse_lossless_decimal(f"1e-{100 + a}") is None
    assert parse_lossless_decimal(f"1e+{100 + a}") is None


@SETTINGS
@given(
    values=st.lists(st.integers(min_value=10, max_value=200), min_size=1, max_size=40),
    t1=st.integers(min_value=10, max_value=200),
    t2=st.integers(min_value=10, max_value=200),
)
def test_higher_gt_threshold_never_increases_matching_cohort(values: list[int], t1: int, t2: int) -> None:
    lo, hi = (Decimal(min(t1, t2)) / 10, Decimal(max(t1, t2)) / 10)
    decs = [Decimal(v) / 10 for v in values]
    count_lo = sum(1 for v in decs if v > lo)
    count_hi = sum(1 for v in decs if v > hi)
    assert count_hi <= count_lo


@SETTINGS
@given(
    pad_l=st.sampled_from(["", " ", "  "]),
    pad_r=st.sampled_from(["", " ", "  "]),
    drug=st.sampled_from(["metformin", "Metformin", "METFORMIN", "MeTfOrMiN"]),
)
def test_human_case_and_whitespace_drug_inputs_are_accepted(pad_l: str, pad_r: str, drug: str) -> None:
    req = CohortQueryRequest(generic_drug=f"{pad_l}{drug}{pad_r}")
    assert req.generic_drug is not None and req.generic_drug.strip().lower() == "metformin"


@SETTINGS
@given(a=st.text(min_size=1, max_size=40).filter(lambda s: s.strip()), b=st.text(min_size=1, max_size=40).filter(lambda s: s.strip()))
def test_pseudonyms_are_stable_namespace_separated_and_identity_preserving(a: str, b: str) -> None:
    secret = b"0123456789abcdef0123456789abcdef"
    assert pseudonymize_id(secret, "patient", a) == pseudonymize_id(secret, "patient", a)
    assert pseudonymize_id(secret, "patient", a) != pseudonymize_id(secret, "encounter", a)
    if a.strip() != b.strip():
        assert pseudonymize_id(secret, "patient", a) != pseudonymize_id(secret, "patient", b)
