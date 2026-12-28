"""Validation boundary for model-generated clinical query proposals."""
import json
import urllib.error
import pytest
from pydantic import ValidationError
from fastapi.testclient import TestClient

from clinguard.chat_assistant import ChatRequest, ChatUnavailable, ask_ollama, check_explicit_terms, complete_explicit_terms, include_explicit_codes, validate_proposal
from clinguard.api import create_app

VOCAB = {"conditions": {"44054006": "Type 2 Diabetes"}, "verified_ingredients": ["metformin"], "labs": {"4548-4": {"name": "HbA1c"}}}


def test_valid_proposal_is_typed_and_session_is_not_model_controlled():
    result = validate_proposal({"status": "ready", "message": "Review this query.", "query": {"condition_code": "44054006", "generic_drug": "metformin", "session_id": "model-controlled"}}, VOCAB)
    assert result.query is not None
    assert result.query.session_id == "default"


@pytest.mark.parametrize("raw", [
    {"status": "ready", "message": "Missing query", "query": None},
    {"status": "unsupported", "message": "No", "query": {"condition_code": "44054006"}},
    {"status": "ready", "message": "No", "query": {"condition_code": "unknown"}},
    {"status": "ready", "message": "No", "query": {"generic_drug": "unknown"}},
    {"status": "ready", "message": "No", "query": {"lab_code": "4548-4", "lab_value": "5.7"}},
    {"status": "ready", "message": "No", "query": {"condition_code": "44054006", "sql": "select *"}},
])
def test_invalid_or_unreviewable_proposals_fail_closed(raw):
    with pytest.raises((ValidationError, ValueError)):
        validate_proposal(raw, VOCAB)


def test_chat_request_limits_conversation_and_rejects_extra_fields():
    with pytest.raises(ValidationError):
        ChatRequest(message="x", history=[{"role": "user", "content": "x"}] * 9)
    with pytest.raises(ValidationError):
        ChatRequest(message="x", sql="select *")


def test_dropped_drug_or_unsupported_exclusion_never_produces_ready_query():
    hypertension_vocab = {**VOCAB, "conditions": {"59621000": "Hypertension"}}
    proposal = validate_proposal({"status": "ready", "message": "Review", "query": {"condition_code": "59621000"}}, hypertension_vocab)
    assert check_explicit_terms(proposal, "Patients with hypertension taking metformin", hypertension_vocab).status == "clarification"
    assert check_explicit_terms(proposal, "Patients with hypertension without diabetes", hypertension_vocab).status == "unsupported"


def test_age_threshold_operator_and_timing_cannot_be_silently_changed():
    vocab = {**VOCAB, "labs": {"4548-4": {"name": "Hemoglobin A1c (HbA1c)"}}}
    raw = {"status": "ready", "message": "Review", "query": {"condition_code": "44054006", "generic_drug": "metformin", "min_age_at_first_drug": 18, "lab_code": "4548-4", "lab_value": "5.7", "lab_op": ">", "lab_unit": "%", "temporal_rule": "lab_after_first_drug"}}
    proposal = validate_proposal(raw, vocab)
    question = "Patients aged 18 or over with Type 2 Diabetes taking metformin and HbA1c above 5.7% after treatment"
    assert check_explicit_terms(proposal, question, vocab).status == "ready"
    for changed in [question.replace('5.7%', '57%'), question.replace('above', 'below'), question.replace('18 or over', '21 or over')]:
        assert check_explicit_terms(proposal, changed, vocab).status == "clarification"
    assert check_explicit_terms(proposal, question.replace('5.7%', '5.7'), vocab).status == "clarification"


def test_explicit_terms_restore_missing_fields_without_overwriting_conflicts():
    vocab = {**VOCAB, "labs": {"4548-4": {"name": "Hemoglobin A1c (HbA1c)"}}}
    question = "Patients aged 18 or over with Type 2 Diabetes taking metformin and HbA1c above 5.7% after treatment"
    raw = {"status": "ready", "message": "Review", "query": {"min_age_at_first_drug": 18, "temporal_rule": "lab_after_first_drug"}}
    fixed = complete_explicit_terms(raw, question, vocab)
    proposal = validate_proposal(fixed, vocab)
    assert check_explicit_terms(proposal, question, vocab).status == "ready"
    assert proposal.query.generic_drug == "metformin"
    assert proposal.query.lab_value == 5.7 or str(proposal.query.lab_value) == "5.7"
    raw["query"]["lab_value"] = "57"
    changed = validate_proposal(complete_explicit_terms(raw, question, vocab), vocab)
    assert check_explicit_terms(changed, question, vocab).status == "clarification"


def test_local_model_transport_and_invalid_response_fail_closed(monkeypatch):
    class Response:
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def read(self, size):
            return json.dumps({"message": {"content": json.dumps({"status": "ready", "message": "review", "query": {"generic_drug": "metformin"}})}}).encode()

    def fake_open(request, timeout):
        assert request.full_url == "http://127.0.0.1:11434/api/chat"
        payload = json.loads(request.data)
        assert payload["format"]["type"] == "object"
        assert payload["messages"][-1]["content"] == "Patients taking metformin"
        return Response()

    monkeypatch.setattr("clinguard.chat_assistant.urllib.request.urlopen", fake_open)
    result = ask_ollama(ChatRequest(message="Patients taking metformin"), VOCAB)
    assert result.status == "ready" and result.query.generic_drug == "metformin"
    monkeypatch.setattr("clinguard.chat_assistant.urllib.request.urlopen", lambda *args, **kwargs: (_ for _ in ()).throw(urllib.error.URLError("offline")))
    with pytest.raises(ChatUnavailable):
        ask_ollama(ChatRequest(message="Patients taking metformin"), VOCAB)


def test_chat_api_reports_unavailable_without_leaking_error(tmp_path, monkeypatch):
    def unavailable(*args):
        raise ChatUnavailable("internal sensitive details")
    monkeypatch.setattr("clinguard.api.ask_ollama", unavailable)
    client = TestClient(create_app(private_dir=tmp_path, log_to_file=False))
    response = client.post("/v1/assistant/interpret", json={"message": "Patients taking metformin"})
    assert response.status_code == 503
    assert "internal sensitive details" not in response.text


def test_explicit_codes_are_accepted_without_asserting_they_exist_in_the_dataset():
    terms = include_explicit_codes(VOCAB, "Patients with SNOMED code 123456789 and LOINC 12345-6 above 2 mg/dL")
    assert terms["conditions"]["123456789"] == "SNOMED 123456789"
    assert terms["labs"]["12345-6"]["name"] == "LOINC 12345-6"
    assert "123456789" not in VOCAB["conditions"]
    proposal = validate_proposal({"status": "ready", "message": "Review", "query": {"condition_code": "123456789", "lab_code": "12345-6", "lab_op": ">", "lab_value": "2", "lab_unit": "mg/dL"}}, terms)
    assert check_explicit_terms(proposal, "Patients with SNOMED code 123456789 and LOINC 12345-6 above 2 mg/dL", terms).status == "ready"


def test_non_diabetes_conditions_drugs_and_labs_can_be_used():
    terms = {"conditions": {"59621000": "Hypertension", "271737000": "Anemia"}, "verified_ingredients": ["lisinopril"], "labs": {"2093-3": {"name": "Total Cholesterol"}}}
    raw = {"status": "ready", "message": "Review", "query": {"condition_code": "59621000", "generic_drug": "lisinopril", "lab_code": "2093-3", "lab_op": ">", "lab_value": "200", "lab_unit": "mg/dL"}}
    question = "Patients with hypertension taking lisinopril and total cholesterol above 200 mg/dL"
    assert check_explicit_terms(validate_proposal(raw, terms), question, terms).status == "ready"


def test_explicit_non_percent_lab_unit_can_be_recovered_without_guessing():
    terms = {**VOCAB, "labs": {"2093-3": {"name": "Total Cholesterol", "default_unit": "mg/dL"}}}
    raw = {"status": "ready", "message": "Review", "query": {"lab_code": "2093-3", "lab_op": ">", "lab_value": "200", "temporal_rule": "any"}}
    q = "How many patients have total cholesterol above 200 mg/dL?"
    proposal = validate_proposal(complete_explicit_terms(raw, q, terms), terms)
    assert proposal.query.lab_unit == "mg/dL"
    assert check_explicit_terms(proposal, q, terms).status == "ready"
    with pytest.raises(ValueError):
        validate_proposal(complete_explicit_terms(raw, q.replace(" mg/dL", ""), terms), terms)


def test_explicit_loinc_code_accepts_an_explicit_unit_without_an_invented_label():
    question = "How many patients have LOINC 718-7 above 10 g/dL?"
    terms = include_explicit_codes(VOCAB, question)
    raw = {"status": "ready", "message": "Review", "query": {"lab_code": "718-7", "lab_op": ">", "lab_value": "10", "temporal_rule": "any"}}
    proposal = validate_proposal(complete_explicit_terms(raw, question, terms), terms)
    assert proposal.query.lab_unit == "g/dL"
    assert check_explicit_terms(proposal, question, terms).status == "ready"


def test_chat_api_displays_lab_threshold_without_scientific_notation(tmp_path, monkeypatch):
    terms = {**VOCAB, "labs": {"2093-3": {"name": "Total Cholesterol"}}}
    proposal = validate_proposal({"status": "ready", "message": "Review", "query": {"lab_code": "2093-3", "lab_op": ">", "lab_value": "200", "lab_unit": "mg/dL"}}, terms)
    monkeypatch.setattr("clinguard.api.ask_ollama", lambda *args: proposal)
    client = TestClient(create_app(private_dir=tmp_path, log_to_file=False))
    response = client.post("/v1/assistant/interpret", json={"message": "Cholesterol above 200 mg/dL"})
    assert response.status_code == 200
    assert response.json()["query"]["lab_value"] == "200"


def test_ollama_url_is_configurable_but_must_remain_local(monkeypatch):
    monkeypatch.setenv("CLINGUARD_OLLAMA_URL", "http://example.com:11434")
    with pytest.raises(ChatUnavailable):
        ask_ollama(ChatRequest(message="Patients taking metformin"), VOCAB)
    class Response:
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def read(self, size):
            return json.dumps({"message": {"content": json.dumps({"status": "ready", "message": "review", "query": {"generic_drug": "metformin"}})}}).encode()
    def fake_open(request, timeout):
        assert request.full_url == "http://localhost:12345/api/chat"
        return Response()
    monkeypatch.setenv("CLINGUARD_OLLAMA_URL", "http://localhost:12345")
    monkeypatch.setattr("clinguard.chat_assistant.urllib.request.urlopen", fake_open)
    assert ask_ollama(ChatRequest(message="Patients taking metformin"), VOCAB).status == "ready"
