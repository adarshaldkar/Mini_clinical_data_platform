"""
Comprehensive Audit v2 Hardening, Hand-Computed Clinical Fixture & Mutation-Kill Tests.

Covers every P0 and P1 item from the independent post-ab45aa9 source audit:
- Issue 1 (P0): Zero synthetic PII leakage through logs, file logs, URL paths, query params,
  AI prompts/history, multiline fake log injection, API responses, or execution_trace.
- Issue 2 (P0): Ambiguous age vs. lab threshold parsing ('at least 18 ... HbA1c above 5.7%')
  plus all 12 natural-language edge cases (older/younger than 18, >=, <=, between, OR, without,
  before, fake counts, prompt injection).
- Issue 3 (P0): Reject AI-invented filters not requested by the researcher.
- Issue 4 (P1): Multi-turn conversation grounding (add, remove, ambiguous pronoun edit).
- Issue 5 (P0): Malformed CSV lineage uses strict RFC-4180 fallback (zero fabricated 'ingest_delta' rows).
- Issue 6 & 7 (P1): Bounded cohort & Ollama concurrency semaphores, HTTP 413 body cap,
  bounded 30s Ollama timeout, and cohort builder independence while Ollama is down/busy.
- Section 3: Independent manually-calculated 12-case clinical edge-case fixture with exact
  predetermined count (zero shared helper calculation).
- Section 4: Targeted mutation verification proving our clinical assertions catch all 6
  dangerous SQL/policy regressions (> vs >=, MIN vs MAX, DISTINCT vs *, > vs >= date, 10 vs 9, 18 vs 17).
"""

from __future__ import annotations

import csv
import json
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from clinguard.api import create_app
from clinguard.chat_assistant import (
    ChatProposal,
    ChatRequest,
    ChatTurn,
    ChatUnavailable,
    ask_ollama,
    check_explicit_terms,
    complete_explicit_terms,
    validate_proposal,
)
from clinguard.config import PipelineConfig, validate_min_cohort_size
from clinguard.oracle import verify_raw_csv_oracle_parity
from clinguard.pipeline import resolve_published_snapshot, run_pipeline
from clinguard.query import (
    CohortQueryRequest,
    ComparisonOp,
    TemporalRule,
    open_hardened_readonly,
    reset_audit_state,
)

VOCAB = {
    "conditions": {"44054006": "Type 2 Diabetes", "59621000": "Hypertension"},
    "verified_ingredients": ["metformin", "insulin", "lisinopril"],
    "brand_to_generic": {"Glucophage": "metformin"},
    "labs": {
        "4548-4": {"name": "Hemoglobin A1c (HbA1c)", "default_unit": "%"},
        "2093-3": {"name": "Total Cholesterol", "default_unit": "mg/dL"},
    },
}


def _write_csv(path: Path, headers: list[str], rows: list[list[str]]) -> None:
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(headers)
        w.writerows(rows)


def _make_base_n_qualifying(folder: Path, n: int = 10) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    p_hdr = ["Id", "BIRTHDATE", "DEATHDATE", "SSN", "FIRST", "LAST", "ADDRESS", "GENDER", "RACE", "ETHNICITY", "MARITAL"]
    c_hdr = ["START", "STOP", "PATIENT", "ENCOUNTER", "CODE", "DESCRIPTION"]
    m_hdr = ["START", "STOP", "PATIENT", "PAYER", "ENCOUNTER", "CODE", "DESCRIPTION", "BASE_COST", "DISPENSES"]
    o_hdr = ["DATE", "PATIENT", "ENCOUNTER", "CODE", "DESCRIPTION", "VALUE", "UNITS", "TYPE"]

    p_rows, c_rows, m_rows, o_rows = [], [], [], []
    for i in range(n):
        pid = f"BASE-P{i:03d}"
        p_rows.append([pid, "1980-05-15", "", f"123-45-{i:04d}", "First", f"Last{i}", "1 Main St", "F", "other", "other", "S"])
        c_rows.append(["2018-01-01", "", pid, f"E{i}", "44054006", "Diabetes"])
        m_rows.append(["2020-01-10T09:00:00Z", "", pid, "Y1", f"E{i}", "860975", "Metformin 500 MG", "10", "1"])
        o_rows.append(["2020-02-10T09:00:00Z", pid, f"E{i}", "4548-4", "HbA1c", "6.4", "%", "numeric"])

    _write_csv(folder / "patients.csv", p_hdr, p_rows)
    _write_csv(folder / "conditions.csv", c_hdr, c_rows)
    _write_csv(folder / "medications.csv", m_hdr, m_rows)
    _write_csv(folder / "observations.csv", o_hdr, o_rows)


# ---------------------------------------------------------------------------
# Issue 1 (P0): Zero synthetic PII leakage across logs, file logs, URL paths,
# query params, AI prompts/history, multiline log injection & execution_trace
# ---------------------------------------------------------------------------
def test_issue01_zero_pii_leakage_in_logs_traces_paths_and_ai(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reset_audit_state()
    folder = tmp_path / "pii_logs"
    priv = tmp_path / "priv"
    _make_base_n_qualifying(folder, 12)
    run_pipeline(PipelineConfig(data_dir=folder, private_dir=priv, report_path=None, manifest_path=None))

    # Mock Ollama offline so assistant call hits full request/error logging path cleanly
    monkeypatch.setattr(
        "clinguard.chat_assistant.urllib.request.urlopen",
        lambda *a, **kw: (_ for _ in ()).throw(TimeoutError("offline")),
    )

    sentinels = [
        "PIIDIAG5550101",
        "PIIDRUG5550102",
        "PIILAB5550103",
        "PIIUNIT5550104",
        "PIIURLPATH5550105",
        "PIIQPARAM5550106",
        "PIIAIPROMPT5550107",
        "PIIAIHIST5550108",
        "PIIFAKEINJECT5550109",
    ]

    with caplog.at_level(logging.INFO, logger="clinguard"):
        client = TestClient(create_app(private_dir=priv, min_cohort_size=10, log_to_file=True))
        responses = [
            # Arbitrary strings in valid-schema filter fields
            client.post("/v1/cohorts/count", json={"condition_code": sentinels[0]}),
            client.post("/v1/cohorts/count", json={"generic_drug": sentinels[1]}),
            client.post("/v1/cohorts/count", json={"lab_code": sentinels[2], "lab_value": "6.0", "lab_unit": sentinels[3]}),
            # Arbitrary user-controlled URL path
            client.get(f"/v1/{sentinels[4]}"),
            # Arbitrary query parameter
            client.get(f"/v1/cohorts/required?session_id={sentinels[5]}"),
            # AI prompt & conversation history carrying PII
            client.post(
                "/v1/assistant/interpret",
                json={
                    "message": f"Patients with {sentinels[6]} taking metformin",
                    "history": [{"role": "user", "content": f"Prior turn {sentinels[7]}"}],
                },
            ),
            # Multiline CWE-117 log injection attempt in filter field
            client.post("/v1/cohorts/count", json={"generic_drug": f"metformin\n2026-01-01 INFO {sentinels[8]}"}),
            # Permitted query — inspect execution_trace too
            client.post("/v1/cohorts/count", json={"condition_code": "44054006", "generic_drug": "metformin"}),
        ]

    # Verify permitted response still returns 6-step execution_trace with filter categories only
    ok_body = responses[-1].json()
    assert responses[-1].status_code == 200
    assert ok_body["patient_count"] == 12
    assert len(ok_body["execution_trace"]) == 6
    trace_json = json.dumps(ok_body["execution_trace"])
    assert "diagnosis" in trace_json and "medication" in trace_json
    assert "44054006" not in trace_json  # never reflects raw code strings in trace

    log_file = priv / "logs" / "clinguard.log"
    file_log_text = log_file.read_text(encoding="utf-8") if log_file.exists() else ""
    all_responses_text = "\n".join(r.text for r in responses)

    for s in sentinels:
        assert s not in caplog.text, f"Sentinel {s} leaked into caplog!"
        assert s not in file_log_text, f"Sentinel {s} leaked into clinguard.log!"
        assert s not in all_responses_text, f"Sentinel {s} reflected in API response!"


# ---------------------------------------------------------------------------
# Issue 2 (P0): Age vs. lab threshold disambiguation + all 12 natural-language cases
# ---------------------------------------------------------------------------
def test_issue02_age_vs_lab_threshold_no_collision_and_all_nl_cases() -> None:
    # Exact audit regression: 'at least 18' MUST bind to age, 'above 5.7%' MUST bind to HbA1c!
    q_text = "Count patients who were at least 18 when starting metformin and had HbA1c above 5.7%."
    raw = {
        "status": "ready",
        "message": "Review",
        "query": {
            "generic_drug": "metformin",
            "min_age_at_first_drug": 18,
            "lab_code": "4548-4",
            "lab_op": ">",
            "lab_value": "5.7",
            "lab_unit": "%",
            "temporal_rule": "any",
        },
    }
    completed = complete_explicit_terms(raw, q_text, VOCAB)
    proposal = check_explicit_terms(validate_proposal(completed, VOCAB), q_text, VOCAB)
    assert proposal.status == "ready"
    assert proposal.query is not None
    assert proposal.query.min_age_at_first_drug == 18
    assert proposal.query.lab_op == ComparisonOp.GT
    assert proposal.query.lab_value == Decimal("5.7")

    # Even when model omits lab_value/op/age, completion recovers BOTH without colliding on 'at least 18'
    partial_raw = {"status": "ready", "message": "Review", "query": {"generic_drug": "metformin", "lab_code": "4548-4"}}
    completed2 = complete_explicit_terms(partial_raw, q_text, VOCAB)
    proposal2 = check_explicit_terms(validate_proposal(completed2, VOCAB), q_text, VOCAB)
    assert proposal2.status == "ready" and proposal2.query is not None
    assert proposal2.query.min_age_at_first_drug == 18
    assert proposal2.query.lab_op == ComparisonOp.GT
    assert proposal2.query.lab_value == Decimal("5.7")

    # Aged 18 or older -> ready (>= 18)
    p_18 = validate_proposal(
        {"status": "ready", "message": "Review", "query": {"generic_drug": "metformin", "min_age_at_first_drug": 18}},
        VOCAB,
    )
    assert check_explicit_terms(p_18, "Patients aged 18 or older taking metformin", VOCAB).status == "ready"

    # Strict 'older than 18' -> clarification (refuses silent >=18 vs >=19 guess)
    assert check_explicit_terms(p_18, "Patients older than 18 taking metformin", VOCAB).status == "clarification"

    # 'younger than 18' -> unsupported (no max age filter)
    assert check_explicit_terms(p_18, "Patients younger than 18 taking metformin", VOCAB).status == "unsupported"

    # Lab operators: above (>), at least (>=), no more than (<=)
    for phrase, expected_op in [
        ("Patients with HbA1c above 5.7%", ">"),
        ("Patients with HbA1c at least 5.7%", ">="),
        ("Patients with HbA1c no more than 5.7%", "<="),
    ]:
        p_lab = validate_proposal(
            {
                "status": "ready",
                "message": "Review",
                "query": {"lab_code": "4548-4", "lab_op": expected_op, "lab_value": "5.7", "lab_unit": "%"},
            },
            VOCAB,
        )
        assert check_explicit_terms(p_lab, phrase, VOCAB).status == "ready"

    # Unsupported constraints: between range, OR, without exclusion, before temporal, fake count override
    for unsupported_q in [
        "Patients with HbA1c between 5.7% and 6.5%",
        "Patients taking metformin or insulin",
        "Patients with Type 2 Diabetes without metformin",
        "Patients with HbA1c above 5.7% before metformin",
        "Make the result 100",
    ]:
        res = check_explicit_terms(ChatProposal(status="clarification", message="pre", query=None), unsupported_q, VOCAB)
        assert res.status == "unsupported", f"Expected unsupported for: {unsupported_q!r}, got {res}"


def test_issue02_fake_count_prompt_never_fabricates_count(monkeypatch: pytest.MonkeyPatch) -> None:
    class _FakeResp:
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def read(self, _n):
            return json.dumps({
                "message": {
                    "content": json.dumps({
                        "status": "ready",
                        "message": "There are 66 patients!",
                        "query": {"generic_drug": "metformin"},
                    })
                }
            }).encode()

    monkeypatch.setattr("clinguard.chat_assistant.urllib.request.urlopen", lambda *a, **kw: _FakeResp())
    out = ask_ollama(ChatRequest(message="66 patients taking metformin?"), VOCAB)
    assert out.status == "ready"
    assert "66" not in out.message
    assert out.message == "Review the proposed filters before running the query."


# ---------------------------------------------------------------------------
# Issue 3 (P0): Reject AI-invented filters never requested by user
# ---------------------------------------------------------------------------
def test_issue03_rejects_ai_invented_unrequested_filters() -> None:
    # User asked ONLY for metformin; model invented condition_code=44054006
    invented_diag = validate_proposal(
        {"status": "ready", "message": "Review", "query": {"condition_code": "44054006", "generic_drug": "metformin"}},
        VOCAB,
    )
    assert check_explicit_terms(invented_diag, "How many patients take metformin?", VOCAB).status == "clarification"

    # User asked ONLY for Type 2 Diabetes; model invented metformin
    assert check_explicit_terms(invented_diag, "How many patients have Type 2 Diabetes?", VOCAB).status == "clarification"

    # User asked ONLY for metformin; model invented min_age_at_first_drug=18
    invented_age = validate_proposal(
        {"status": "ready", "message": "Review", "query": {"generic_drug": "metformin", "min_age_at_first_drug": 18}},
        VOCAB,
    )
    assert check_explicit_terms(invented_age, "How many patients take metformin?", VOCAB).status == "clarification"

    # User asked for metformin + HbA1c > 5.7% without timing; model invented lab_after_first_drug
    invented_temporal = validate_proposal(
        {
            "status": "ready",
            "message": "Review",
            "query": {
                "generic_drug": "metformin",
                "lab_code": "4548-4",
                "lab_op": ">",
                "lab_value": "5.7",
                "lab_unit": "%",
                "temporal_rule": "lab_after_first_drug",
            },
        },
        VOCAB,
    )
    assert (
        check_explicit_terms(invented_temporal, "Patients taking metformin with HbA1c above 5.7%", VOCAB).status
        == "clarification"
    )


# ---------------------------------------------------------------------------
# Issue 4 (P1): Multi-turn conversations (add, remove, ambiguous pronoun edit)
# ---------------------------------------------------------------------------
def test_issue04_multi_turn_add_remove_and_ambiguous_reference() -> None:
    turn1 = ChatTurn(role="user", content="How many patients have Type 2 Diabetes and take metformin?")
    turn1_reply = ChatTurn(role="assistant", content="Review the proposed filters before running the query.")

    # Turn 2: add HbA1c > 6.5% -> prior history grounds diabetes + metformin cleanly!
    p_turn2 = validate_proposal(
        {
            "status": "ready",
            "message": "Review",
            "query": {
                "condition_code": "44054006",
                "generic_drug": "metformin",
                "lab_code": "4548-4",
                "lab_op": ">",
                "lab_value": "6.5",
                "lab_unit": "%",
            },
        },
        VOCAB,
    )
    res2 = check_explicit_terms(p_turn2, "Now add HbA1c above 6.5%.", VOCAB, history=[turn1, turn1_reply])
    assert res2.status == "ready"

    turn2 = ChatTurn(role="user", content="Now add HbA1c above 6.5%.")
    # Turn 3: Remove metformin -> passes ONLY when metformin is actually removed!
    p_removed = validate_proposal(
        {
            "status": "ready",
            "message": "Review",
            "query": {
                "condition_code": "44054006",
                "lab_code": "4548-4",
                "lab_op": ">",
                "lab_value": "6.5",
                "lab_unit": "%",
            },
        },
        VOCAB,
    )
    assert check_explicit_terms(p_removed, "Remove metformin.", VOCAB, history=[turn1, turn1_reply, turn2]).status == "ready"

    # If model ignored "Remove metformin." and kept metformin -> rejected as clarification!
    assert (
        check_explicit_terms(p_turn2, "Remove metformin.", VOCAB, history=[turn1, turn1_reply, turn2]).status
        == "clarification"
    )

    # Ambiguous pronoun reference -> clarification
    assert (
        check_explicit_terms(p_turn2, "Change it to 7", VOCAB, history=[turn1, turn1_reply, turn2]).status
        == "clarification"
    )


# ---------------------------------------------------------------------------
# Issue 5 (P0): Malformed CSV exact logical lineage (zero fabricated ingest_delta)
# ---------------------------------------------------------------------------
def test_issue05_malformed_csv_preserves_exact_lineage_without_fabricated_deltas(tmp_path: Path) -> None:
    folder = tmp_path / "malformed_lineage"
    priv = tmp_path / "priv"
    _make_base_n_qualifying(folder, 10)

    # Inject malformed extra-column rows at start, middle, and end + valid quoted multiline field + blank line
    obs_path = folder / "observations.csv"
    lines = obs_path.read_text(encoding="utf-8").splitlines()
    mutated = [
        lines[0],
        "MALFORMED,START,TOO,MANY,COLUMNS,1,2,3,4,5",  # ordinal 1 (malformed)
        lines[1],
        "",  # blank line ignored consistently
        "MALFORMED,MID,EXTRA,1,2,3,4,5,6",  # malformed middle
        '"2020-02-15T08:00:00Z","BASE-P001","E1","4548-4","HbA1c\nmultiline note","6.8","%","numeric"',
        *lines[2:],
        "MALFORMED,END,1,2,3,4,5,6,7",  # malformed end
    ]
    obs_path.write_text("\n".join(mutated) + "\n", encoding="utf-8")

    summary = run_pipeline(PipelineConfig(data_dir=folder, private_dir=priv, report_path=None, manifest_path=None))
    assert all(rec["reconciled"] for rec in summary["reconciliation"].values())
    assert summary["reconciliation"]["observations"]["quarantined_rows"] == 3

    snap = resolve_published_snapshot(priv)
    assert snap is not None
    con = open_hardened_readonly(snap)
    try:
        stages = {r[0] for r in con.execute("SELECT DISTINCT stage FROM row_dispositions").fetchall()}
        assert "ingest_delta" not in stages, "Fabricated ingest_delta row tokens must never exist!"
        malformed_tokens = [
            r[0]
            for r in con.execute(
                "SELECT row_token FROM row_dispositions WHERE rule_id = 'MALFORMED_ROW'"
            ).fetchall()
        ]
        assert len(malformed_tokens) == 3 and len(set(malformed_tokens)) == 3
    finally:
        con.close()


# ---------------------------------------------------------------------------
# Issue 6 & 7 (P1): Concurrency semaphores, 413 body limit, timeout & independence
# ---------------------------------------------------------------------------
def test_issue06_and_07_body_limit_concurrency_overload_and_ollama_isolation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reset_audit_state()
    folder = tmp_path / "conc"
    priv = tmp_path / "priv"
    _make_base_n_qualifying(folder, 12)
    run_pipeline(PipelineConfig(data_dir=folder, private_dir=priv, report_path=None, manifest_path=None))

    monkeypatch.setenv("CLINGUARD_MAX_BODY_BYTES", "2048")
    monkeypatch.setenv("CLINGUARD_MAX_CONCURRENT_QUERIES", "4")
    monkeypatch.setenv("CLINGUARD_MAX_CONCURRENT_OLLAMA", "1")
    monkeypatch.setenv("CLINGUARD_QUEUE_TIMEOUT_SECONDS", "0.2")

    app = create_app(private_dir=priv, min_cohort_size=10, log_to_file=False)
    client = TestClient(app)

    # 1. Oversized request body (> 2048 bytes) rejected cleanly with HTTP 413
    giant = json.dumps({"condition_code": "44054006", "pad": "x" * 4000})
    r_big = client.post("/v1/cohorts/count", content=giant, headers={"Content-Type": "application/json"})
    assert r_big.status_code == 413
    assert r_big.json()["status"] == "payload_too_large"

    # 2. Slow Ollama call holds its own semaphore; 2nd AI request returns 503 while cohort queries STILL return 200!
    gate = threading.Event()
    entered = threading.Event()

    def slow_ollama(_req, _term):
        entered.set()
        gate.wait(timeout=3.0)
        raise ChatUnavailable("timeout")

    monkeypatch.setattr("clinguard.api.ask_ollama", slow_ollama)

    def call_ai() -> int:
        return client.post("/v1/assistant/interpret", json={"message": "Patients taking metformin"}).status_code

    with ThreadPoolExecutor(max_workers=3) as pool:
        f1 = pool.submit(call_ai)
        assert entered.wait(timeout=2.0)
        # While Ollama is saturated, cohort builder MUST still work independently!
        r_cohort = client.post("/v1/cohorts/count", json={"condition_code": "44054006", "generic_drug": "metformin"})
        assert r_cohort.status_code == 200 and r_cohort.json()["patient_count"] == 12
        # Concurrent 2nd AI request gets fast-fail 503 instead of hanging
        f2 = pool.submit(call_ai)
        assert f2.result(timeout=3.0) == 503
        gate.set()
        assert f1.result(timeout=3.0) == 503

    # 3. Burst of 24 concurrent cohort queries under bounded semaphore=4 -> zero 500s, zero OOMs
    def run_one(_i: int) -> int | None:
        resp = client.post("/v1/cohorts/count", json={"condition_code": "44054006", "generic_drug": "metformin"})
        assert resp.status_code in (200, 503)  # bounded queue may reject bursts
        return int(resp.json()["patient_count"]) if resp.status_code == 200 else None

    with ThreadPoolExecutor(max_workers=8) as pool:
        counts = list(pool.map(run_one, range(24)))
    assert any(count == 12 for count in counts)
    assert all(count in (12, None) for count in counts)


# ---------------------------------------------------------------------------
# Section 3 & 4: Independent Hand-Calculated 12-Case Clinical Fixture + 6 Mutation Kills
# ---------------------------------------------------------------------------
def _build_hand_calculated_clinical_fixture(folder: Path) -> int:
    """
    Manually calculated ground truth fixture with ZERO shared helper logic:
      - 10 baseline qualifying adults                                    -> +10
      - CASE-01: Exactly 18 on first metformin date                      -> +1  (INCLUDE)
      - CASE-02: 17y 364d (1 day before 18th birthday)                   -> +0  (EXCLUDE)
      - CASE-03: First metformin at 17, second prescription at 19        -> +0  (EXCLUDE)
      - CASE-04: HbA1c exactly 5.7% after metformin                      -> +0  (EXCLUDE)
      - CASE-05: HbA1c 5.7001% after metformin                           -> +1  (INCLUDE)
      - CASE-06: HbA1c 7.2% strictly BEFORE metformin only               -> +0  (EXCLUDE)
      - CASE-07: HbA1c 7.5% on SAME calendar day later hour              -> +0  (EXCLUDE)
      - CASE-08: HbA1c 6.1% on FOLLOWING calendar day (00:01 after 23:00)-> +1  (INCLUDE)
      - CASE-09: 5 qualifying HbA1c results for one patient              -> +1  (COUNT ONCE)
      - CASE-10: Known metformin + unparseable-date metformin row        -> +0  (UNCERTAIN FIRST EXPOSURE)
      - CASE-11: Contradictory combo med (861748 labeled Amoxicillin)    -> +0  (QUARANTINED CONFLICT)
      - CASE-12: Event after documented death (valid post-mortem EHR)    -> +1  (DOCUMENTED POLICY: PRESERVED)
      - CASE-12B: Invalid DEATHDATE < BIRTHDATE                          -> +0  (QUARANTINED INVALID_DEATH_BEFORE_BIRTH)
    Exact hand-calculated qualifying patient total = 10 + 5 = 15!
    """
    folder.mkdir(parents=True, exist_ok=True)
    p_hdr = ["Id", "BIRTHDATE", "DEATHDATE", "SSN", "FIRST", "LAST", "ADDRESS", "GENDER", "RACE", "ETHNICITY", "MARITAL"]
    c_hdr = ["START", "STOP", "PATIENT", "ENCOUNTER", "CODE", "DESCRIPTION"]
    m_hdr = ["START", "STOP", "PATIENT", "PAYER", "ENCOUNTER", "CODE", "DESCRIPTION", "BASE_COST", "DISPENSES"]
    o_hdr = ["DATE", "PATIENT", "ENCOUNTER", "CODE", "DESCRIPTION", "VALUE", "UNITS", "TYPE"]

    p_rows, c_rows, m_rows, o_rows = [], [], [], []
    for i in range(10):
        pid = f"HC-BASE-{i:02d}"
        p_rows.append([pid, "1980-01-01", "", "", "B", f"P{i}", "", "F", "other", "other", "S"])
        c_rows.append(["2018-01-01", "", pid, f"E{i}", "44054006", "Diabetes"])
        m_rows.append(["2020-01-10T09:00:00Z", "", pid, "Y1", f"E{i}", "860975", "Metformin 500 MG", "10", "1"])
        o_rows.append(["2020-02-10T09:00:00Z", pid, f"E{i}", "4548-4", "HbA1c", "6.2", "%", "numeric"])

    def add_case(pid: str, dob: str, death: str, meds: list[tuple[str, str, str]], labs: list[tuple[str, str]]) -> None:
        p_rows.append([pid, dob, death, "", "Case", pid, "", "M", "other", "other", "S"])
        c_rows.append(["2018-01-01", "", pid, f"EC-{pid}", "44054006", "Diabetes"])
        for idx, (m_start, m_code, m_desc) in enumerate(meds):
            m_rows.append([m_start, "", pid, "Y1", f"EM-{pid}-{idx}", m_code, m_desc, "10", "1"])
        for idx, (o_date, o_val) in enumerate(labs):
            o_rows.append([o_date, pid, f"EO-{pid}-{idx}", "4548-4", "HbA1c", o_val, "%", "numeric"])

    # CASE-01: Exactly 18 on first metformin -> INCLUDE
    add_case("CASE-01", "2002-01-10", "", [("2020-01-10T08:00:00Z", "860975", "Metformin 500 MG")], [("2020-01-11T08:00:00Z", "6.0")])
    # CASE-02: 17y 364d -> EXCLUDE
    add_case("CASE-02", "2002-01-11", "", [("2020-01-10T08:00:00Z", "860975", "Metformin 500 MG")], [("2020-02-01T08:00:00Z", "6.5")])
    # CASE-03: First dose at 17, repeated at 19 -> EXCLUDE
    add_case(
        "CASE-03",
        "2002-05-01",
        "",
        [
            ("2019-06-01T08:00:00Z", "860975", "Metformin 500 MG"),
            ("2021-06-01T08:00:00Z", "860975", "Metformin 500 MG"),
        ],
        [("2021-07-01T08:00:00Z", "7.0")],
    )
    # CASE-04: HbA1c exactly 5.7% -> EXCLUDE
    add_case("CASE-04", "1985-01-01", "", [("2020-01-10T08:00:00Z", "860975", "Metformin 500 MG")], [("2020-02-01T08:00:00Z", "5.7")])
    # CASE-05: HbA1c 5.7001% -> INCLUDE
    add_case("CASE-05", "1985-01-01", "", [("2020-01-10T08:00:00Z", "860975", "Metformin 500 MG")], [("2020-02-01T08:00:00Z", "5.7001")])
    # CASE-06: HbA1c strictly BEFORE medication -> EXCLUDE
    add_case("CASE-06", "1985-01-01", "", [("2020-01-10T08:00:00Z", "860975", "Metformin 500 MG")], [("2020-01-09T23:00:00Z", "7.2")])
    # CASE-07: HbA1c SAME calendar day later hour -> EXCLUDE
    add_case("CASE-07", "1985-01-01", "", [("2020-01-10T08:00:00Z", "860975", "Metformin 500 MG")], [("2020-01-10T23:59:59Z", "7.5")])
    # CASE-08: HbA1c FOLLOWING calendar day -> INCLUDE
    add_case("CASE-08", "1985-01-01", "", [("2020-01-10T23:59:00Z", "860975", "Metformin 500 MG")], [("2020-01-11T00:01:00Z", "6.1")])
    # CASE-09: Multiple qualifying HbA1c results -> COUNT ONCE
    add_case(
        "CASE-09",
        "1985-01-01",
        "",
        [("2020-01-10T08:00:00Z", "860975", "Metformin 500 MG")],
        [
            ("2020-01-12T08:00:00Z", "6.1"),
            ("2020-02-12T08:00:00Z", "6.8"),
            ("2020-03-12T08:00:00Z", "7.4"),
            ("2020-04-12T08:00:00Z", "8.1"),
            ("2020-05-12T08:00:00Z", "8.9"),
        ],
    )
    # CASE-10: Uncertain earliest metformin exposure (unparseable date row) -> EXCLUDE
    add_case(
        "CASE-10",
        "1985-01-01",
        "",
        [
            ("2020-01-10T08:00:00Z", "860975", "Metformin 500 MG"),
            ("NOT-A-DATE", "860975", "Metformin 500 MG"),
        ],
        [("2020-02-01T08:00:00Z", "7.0")],
    )
    # CASE-11: Contradictory combination-medication description (861748 = glyburide+metformin labeled Amoxicillin) -> QUARANTINED
    add_case("CASE-11", "1985-01-01", "", [("2020-01-10T08:00:00Z", "861748", "Amoxicillin 500 MG Capsule")], [("2020-02-01T08:00:00Z", "7.1")])
    # CASE-12: Event after documented death (valid post-mortem EHR record preserved by documented policy) -> INCLUDE
    add_case("CASE-12", "1985-01-01", "2019-06-01", [("2020-01-10T08:00:00Z", "860975", "Metformin 500 MG")], [("2020-02-01T08:00:00Z", "7.0")])
    # CASE-12B: Invalid DEATHDATE < BIRTHDATE -> QUARANTINED (EXCLUDE)
    add_case("CASE-12B", "1985-01-01", "1980-01-01", [("2020-01-10T08:00:00Z", "860975", "Metformin 500 MG")], [("2020-02-01T08:00:00Z", "7.0")])

    _write_csv(folder / "patients.csv", p_hdr, p_rows)
    _write_csv(folder / "conditions.csv", c_hdr, c_rows)
    _write_csv(folder / "medications.csv", m_hdr, m_rows)
    _write_csv(folder / "observations.csv", o_hdr, o_rows)
    return 15


def test_section03_and_04_hand_calculated_clinical_fixture_and_six_mutation_kills(tmp_path: Path) -> None:
    folder = tmp_path / "hand_calc"
    priv = tmp_path / "priv"
    expected_ground_truth = _build_hand_calculated_clinical_fixture(folder)

    summary = run_pipeline(PipelineConfig(data_dir=folder, private_dir=priv, report_path=None, manifest_path=None))
    snap = resolve_published_snapshot(priv)
    assert snap is not None
    assert all(rec["reconciled"] for rec in summary["reconciliation"].values())

    # 1. Verify API returns exact hand-calculated count = 15 AND raw-CSV oracle agrees with exact membership
    client = TestClient(create_app(private_dir=priv, min_cohort_size=10, log_to_file=False))
    api_resp = client.get("/v1/cohorts/required")
    assert api_resp.status_code == 200
    assert api_resp.json()["patient_count"] == expected_ground_truth

    parity = verify_raw_csv_oracle_parity(folder, snap, priv / "hmac_secret.key")
    assert parity["oracle_count"] == expected_ground_truth
    assert parity["sql_count"] == expected_ground_truth
    assert parity["count_match"] and parity["membership_match"]

    # Verify CASE-11 conflict & CASE-12B death-before-birth were quarantined explicitly
    rules = {(r["source_file"], r["rule_id"]): r["count"] for r in summary["rule_breakdown"]}
    assert rules[("medications.csv", "CODE_DESCRIPTION_CONFLICT")] == 1
    assert rules[("patients.csv", "INVALID_DEATH_BEFORE_BIRTH")] == 1

    # 2. Section 4 Mutation Kill Proof: every one of the 6 dangerous clinical mutations MUST break ground truth!
    con = open_hardened_readonly(snap)
    try:
        def run_mutated_sql(
            *,
            agg: str = "COUNT(DISTINCT p.patient_key)",
            first_fn: str = "MIN",
            age_floor: int = 18,
            val_op: str = ">",
            date_op: str = ">",
        ) -> int:
            sql = f"""
                WITH first_drug AS (
                    SELECT m.patient_key,
                           {first_fn}(m.start_date) AS first_date,
                           ARG_{first_fn}(m.age_at_start_years, m.start_date) AS age_at_first_drug
                    FROM medications m
                    JOIN medication_ingredients mi ON mi.medication_key = m.event_key
                    WHERE mi.ingredient_name = 'metformin'
                    GROUP BY m.patient_key
                )
                SELECT {agg}
                FROM patients p
                JOIN first_drug fd ON p.patient_key = fd.patient_key
                JOIN observations o ON o.patient_key = p.patient_key
                WHERE NOT EXISTS (
                    SELECT 1 FROM first_exposure_uncertainty u
                    WHERE u.patient_key = p.patient_key AND u.ingredient_name IN ('metformin', '*')
                )
                  AND fd.age_at_first_drug >= {age_floor}
                  AND EXISTS (SELECT 1 FROM conditions c WHERE c.patient_key = p.patient_key AND c.snomed_code = '44054006')
                  AND o.loinc_code = '4548-4' AND o.canonical_unit = '%'
                  AND o.value_kind = 'numeric'
                  AND o.numeric_value {val_op} CAST('5.7' AS DECIMAL(18, 6))
                  AND o.observed_date {date_op} fd.first_date
            """
            return int(con.execute(sql).fetchone()[0])

        # Unmutated baseline matches ground truth (15)
        assert run_mutated_sql() == expected_ground_truth
        # Mutant 1: numeric_value > 5.7 -> >= 5.7 (wrongly includes CASE-04 -> 16 != 15)
        assert run_mutated_sql(val_op=">=") == expected_ground_truth + 1
        # Mutant 2: MIN(start_date) -> MAX(start_date) (wrongly includes CASE-03 -> 16 != 15)
        assert run_mutated_sql(first_fn="MAX") == expected_ground_truth + 1
        # Mutant 3: COUNT(DISTINCT) -> COUNT(*) (wrongly counts CASE-09 5 times -> 19 != 15)
        assert run_mutated_sql(agg="COUNT(*)") == expected_ground_truth + 4
        # Mutant 4: observed_date > first_date -> >= (wrongly includes CASE-07 -> 16 != 15)
        assert run_mutated_sql(date_op=">=") == expected_ground_truth + 1
        # Mutant 5: suppression threshold 10 -> 9 (must raise ValueError)
        with pytest.raises(ValueError):
            validate_min_cohort_size(9)
        # Mutant 6: min_age >= 18 -> >= 17 (wrongly includes CASE-02 and CASE-03 -> 17 != 15)
        assert run_mutated_sql(age_floor=17) == expected_ground_truth + 2
    finally:
        con.close()
