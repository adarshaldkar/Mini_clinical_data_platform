"""Validation boundary for model-generated clinical query proposals."""
import pytest
from pydantic import ValidationError

from clinguard.chat_assistant import ChatRequest, check_explicit_terms, validate_proposal

VOCAB = {"conditions": {"44054006": "Type 2 Diabetes"}, "verified_ingredients": ["metformin"], "labs": {"4548-4": {"name": "HbA1c"}}}


def test_valid_proposal_is_typed_and_session_is_not_model_controlled():
    result = validate_proposal({"status": "ready", "message": "Review this query.", "query": {"condition_code": "44054006", "generic_drug": "metformin", "session_id": "model-controlled"}}, VOCAB)
    assert result.query is not None
    assert result.query.session_id == "dashboard_researcher"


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
