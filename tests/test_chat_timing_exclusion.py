from clinguard.chat_assistant import _split_diagnosis_exclusion, complete_explicit_terms, check_explicit_terms, validate_proposal
from clinguard.query import CohortQueryRequest, _execute_raw_cohort_count
import duckdb

VOCAB = {"conditions": {"59621000": "Hypertension", "44054006": "Type 2 Diabetes"}, "verified_ingredients": ["lisinopril"], "labs": {"2093-3": {"name": "Total Cholesterol"}}}


def test_timing_requires_a_lab_relation_not_drug_exposure():
    question = "Patients with hypertension who have taken lisinopril have total cholesterol above 200 mg/dL"
    raw = {"status": "ready", "message": "Review", "query": {"condition_code": "59621000", "generic_drug": "lisinopril", "lab_code": "2093-3", "lab_op": ">", "lab_value": "200", "lab_unit": "mg/dL", "temporal_rule": "lab_after_first_drug"}}
    proposed = validate_proposal(complete_explicit_terms(raw, question, VOCAB), VOCAB)
    assert proposed.query.temporal_rule == "any"
    assert check_explicit_terms(proposed, question, VOCAB).status == "ready"
    explicit = question + " after starting lisinopril"
    proposed = validate_proposal(complete_explicit_terms(raw, explicit, VOCAB), VOCAB)
    assert proposed.query.temporal_rule == "lab_after_first_drug"
    assert check_explicit_terms(proposed, explicit, VOCAB).status == "ready"


def test_exclusion_split_requires_unambiguous_known_complete_term():
    positive, code = _split_diagnosis_exclusion("Patients with hypertension taking lisinopril but do not have type 2 diabetes?", VOCAB)
    assert positive == "Patients with hypertension taking lisinopril"
    assert code == "44054006"
    for question in ("Patients without diabetes", "Patients without type 2 diabetes or hypertension", "Patients without lisinopril"):
        assert _split_diagnosis_exclusion(question, VOCAB) == (question, None)


def test_excluded_diagnosis_filters_each_patient_once_and_is_parameterized():
    con = duckdb.connect(":memory:")
    try:
        con.execute("CREATE TABLE patients(patient_key VARCHAR)")
        con.execute("CREATE TABLE conditions(patient_key VARCHAR, snomed_code VARCHAR)")
        con.executemany("INSERT INTO patients VALUES (?)", [("a",), ("b",), ("c",)])
        con.executemany("INSERT INTO conditions VALUES (?, ?)", [("a", "59621000"), ("b", "59621000"), ("b", "44054006"), ("b", "44054006")])
        q = CohortQueryRequest(condition_code="59621000", excluded_condition_code="44054006")
        assert _execute_raw_cohort_count(con, q) == 1
        q = CohortQueryRequest(condition_code="59621000", excluded_condition_code="44054006' OR '1'='1")
        assert _execute_raw_cohort_count(con, q) == 2
    finally:
        con.close()
