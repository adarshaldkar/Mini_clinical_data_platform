"""
FastAPI server for ClinGuard (v0.2.0 — HLD/LLD & Audit Compliant).

Security & privacy controls:
- Read-only pinned immutable snapshot (auto-resolved from `private/current_snapshot.json` or explicit `db_path`).
- Unified effective suppression policy `max(10, snapshot_min, runtime_min)` across every endpoint (BUG-04).
- Sanitized 422 RequestValidationError handler — NEVER reflects raw input values or unknown field names (BUG-02).
- Audit endpoint strips session identifiers & backend stores opaque hashed tokens only (BUG-03).
- Generic 500 error handler — NEVER exposes stack traces, SQL, or filesystem paths.
- Localhost-only CORS; zero individual patient endpoints; zero raw SQL or file upload/download routes.
"""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any

from fastapi import APIRouter, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from clinguard.config import (
    DEFAULT_PRIVATE_DIR,
    MIN_COHORT_SIZE,
    PIPELINE_VERSION,
    get_cors_origins,
    load_research_question,
    load_terminology_metadata,
    validate_min_cohort_size,
)
from clinguard.logging_config import configure_logging, get_logger
from clinguard.pipeline import resolve_published_snapshot

log = get_logger("clinguard.api")
from clinguard.query import (
    CohortQueryRequest,
    SuppressedCohortError,
    get_audit_events,
    get_required_research_question,
    load_evidence_manifest,
    load_quality_summary,
    load_safe_catalog,
    resolve_effective_min_cohort_size,
    run_safe_cohort_query,
)
from clinguard.validation_lab import run_validation_lab_suite
from clinguard.chat_assistant import ChatRequest, ChatUnavailable, ask_ollama


class _TraceHTTPMiddleware:
    """Zero-overhead pure ASGI middleware for privacy-safe request/response terminal traces.

    Logs only HTTP method, path, status code, and duration — never query strings, bodies, or PII.
    """

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        t0 = time.perf_counter()
        method = str(scope.get("method", "GET"))
        path = str(scope.get("path", "/"))
        log.info("[API REQ] --> %s %s", method, path)
        status_code = 500

        async def _send_wrapper(message: dict[str, Any]) -> None:
            nonlocal status_code
            if message.get("type") == "http.response.start":
                status_code = int(message.get("status", 500))
            await send(message)

        try:
            await self.app(scope, receive, _send_wrapper)
        finally:
            elapsed_ms = round((time.perf_counter() - t0) * 1000, 2)
            log.info("[API RES] <-- %s %s | status=%d | %.2fms", method, path, status_code, elapsed_ms)


def _suppressed_response(min_cohort_size: int) -> JSONResponse:
    """Identical refusal body for every suppressed count 0..min_cohort_size-1."""
    return JSONResponse(
        status_code=403,
        content={
            "status": "suppressed",
            "reason": "cohort_below_minimum",
            "min_cohort_size": min_cohort_size,
        },
    )


def create_app(
    db_path: Path | None = None,
    private_dir: Path | None = None,
    min_cohort_size: int | None = None,
    *,
    log_to_file: bool = True,
) -> FastAPI:
    env_db = os.getenv("CLINGUARD_DB_PATH")
    resolved_private = private_dir or Path(os.getenv("CLINGUARD_PRIVATE_DIR", str(DEFAULT_PRIVATE_DIR)))
    if log_to_file:
        configure_logging(log_file=resolved_private / "logs" / "clinguard.log")
    pinned_db: Path | None = db_path or (Path(env_db) if env_db else resolve_published_snapshot(resolved_private))
    runtime_min = validate_min_cohort_size(min_cohort_size if min_cohort_size is not None else MIN_COHORT_SIZE)
    log.info("[API INIT] ClinGuard API v%s initialized | snapshot_ready=%s | runtime_floor=%d", PIPELINE_VERSION, bool(pinned_db and pinned_db.exists()), runtime_min)

    app = FastAPI(
        title="ClinGuard API",
        version=PIPELINE_VERSION,
        description="Privacy-preserving aggregate-only clinical cohort query API.",
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=get_cors_origins(),
        allow_credentials=False,
        allow_methods=["GET", "POST"],
        allow_headers=["Content-Type"],
    )
    app.add_middleware(_TraceHTTPMiddleware)

    # BUG-02: Sanitized 422 validation error — NEVER echo raw input values OR unknown field names!
    @app.exception_handler(RequestValidationError)
    async def _sanitized_validation_handler(_request: Request, exc: RequestValidationError) -> JSONResponse:
        safe_fields: list[dict[str, str]] = []
        known_fields = set(CohortQueryRequest.model_fields)
        for err in exc.errors():
            err_type = str(err.get("type", "validation_error"))
            parts = [str(part) for part in err.get("loc", []) if part not in {"body", "query", "path"}]
            if err_type == "extra_forbidden":
                loc = "unsupported_field"
            elif parts and parts[0] in known_fields:
                loc = parts[0]
            elif parts:
                loc = "unsupported_field"
            else:
                loc = "request"
            safe_fields.append({"field": loc, "error_type": err_type})
        log.warning("[API 422] Rejected invalid request | fields=%s", [f["field"] for f in safe_fields])
        return JSONResponse(
            status_code=422,
            content={
                "status": "invalid_request",
                "reason": "Request failed strict schema validation.",
                "fields": safe_fields,
            },
        )

    @app.exception_handler(Exception)
    async def _sanitized_internal_handler(_request: Request, exc: Exception) -> JSONResponse:
        log.error("[API 500] Unhandled internal exception type=%s", type(exc).__name__)
        return JSONResponse(
            status_code=500,
            content={"status": "error", "reason": "Internal server error."},
        )

    def _require_snapshot() -> Path:
        snap = pinned_db if (pinned_db is not None and pinned_db.exists()) else resolve_published_snapshot(resolved_private)
        if snap is None or not snap.exists():
            raise HTTPException(
                status_code=503,
                detail="Published clinical snapshot unavailable.",
            )
        return snap

    @app.get("/health")
    def health() -> dict[str, Any]:
        snap = pinned_db if (pinned_db is not None and pinned_db.exists()) else resolve_published_snapshot(resolved_private)
        ready = bool(snap and snap.exists())
        eff_min = resolve_effective_min_cohort_size(snap, runtime_min) if (ready and snap is not None) else runtime_min
        return {
            "status": "ok",
            "service": "clinguard",
            "version": PIPELINE_VERSION,
            "database_ready": ready,
            "min_cohort_size": eff_min,
        }

    router = APIRouter()

    @router.post("/assistant/interpret")
    def interpret_question(req: ChatRequest) -> Any:
        log.info("[API ASSISTANT] Interpreting researcher question | history_turns=%d", len(req.history))
        try:
            proposal = ask_ollama(req, load_terminology_metadata())
            proposed_keys = sorted(
                k for k, v in (proposal.query.model_dump(exclude={"session_id"}, exclude_none=True) if proposal.query else {}).items()
                if v is not None
            )
            log.info("[API ASSISTANT] Proposal ready | status=%s | proposed_fields=%s", proposal.status, proposed_keys)
            return proposal.model_dump(mode="json", exclude_none=True)
        except ChatUnavailable:
            log.warning("[API ASSISTANT] Returning HTTP 503 (local Ollama unavailable or invalid response)")
            raise HTTPException(status_code=503, detail="Local AI is unavailable or could not safely interpret this question. Check that Ollama and the configured model are running.") from None

    @router.get("/pipeline/status")
    def pipeline_status() -> dict[str, Any]:
        snap = _require_snapshot()
        summary = load_quality_summary(snap)
        return {
            "status": "published",
            "run_id": summary.get("run_id"),
            "generated_at_utc": summary.get("generated_at_utc"),
            "source_digest": summary.get("source_digest"),
            "pipeline_version": summary.get("pipeline_version"),
            "normalization_policy_version": summary.get("normalization_policy_version"),
            "privacy_policy_version": summary.get("privacy_policy_version"),
            "min_cohort_size": resolve_effective_min_cohort_size(snap, runtime_min),
            "timings": summary.get("timings"),
        }

    @router.get("/quality/summary")
    def quality_summary() -> dict[str, Any]:
        snap = _require_snapshot()
        summary = load_quality_summary(snap)
        summary["min_cohort_size"] = resolve_effective_min_cohort_size(snap, runtime_min)
        return summary

    @router.get("/reports/manifest")
    @router.get("/reports/summary")
    def evidence_manifest() -> dict[str, Any]:
        snap = _require_snapshot()
        return load_evidence_manifest(snap, min_cohort_size=runtime_min)

    @router.get("/metadata/catalog")
    def metadata_catalog(limit: int = 20) -> dict[str, Any]:
        snap = _require_snapshot()
        bounded = max(1, min(limit, 100))
        return load_safe_catalog(snap, min_cohort_size=runtime_min, limit=bounded)

    @router.get("/metadata/terminology")
    def metadata_terminology() -> dict[str, Any]:
        """Return public external terminology labels & verified ingredient list from mappings/ (zero patient data)."""
        return load_terminology_metadata()

    @router.get(
        "/cohorts/metformin-hba1c",
        responses={403: {"description": "Cohort suppressed (< minimum threshold)"}, 503: {"description": "Snapshot unavailable"}},
    )
    @router.get(
        "/cohorts/required",
        responses={403: {"description": "Cohort suppressed (< minimum threshold)"}, 503: {"description": "Snapshot unavailable"}},
    )
    def required_question(session_id: str = "official_research_question") -> Any:
        snap = _require_snapshot()
        req = get_required_research_question()
        req.session_id = session_id[:64]
        try:
            result = run_safe_cohort_query(snap, req, min_cohort_size=runtime_min)
            return {
                "question": load_research_question()["question"],
                **result,
            }
        except SuppressedCohortError as exc:
            return _suppressed_response(exc.min_cohort_size)

    @router.post(
        "/cohorts/count",
        responses={
            400: {"description": "Malformed request body"},
            403: {"description": "Cohort suppressed (< minimum threshold)"},
            422: {"description": "Sanitized schema validation failure"},
            503: {"description": "Snapshot unavailable"},
        },
    )
    def cohort_count(req: CohortQueryRequest) -> Any:
        snap = _require_snapshot()
        try:
            return run_safe_cohort_query(snap, req, min_cohort_size=runtime_min)
        except ValueError as exc:
            log.warning("[API COHORT] Rejected domain policy error -> HTTP 422")
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except SuppressedCohortError as exc:
            log.info("[API COHORT] Disclosure gate triggered -> HTTP 403 suppressed (floor=%d)", exc.min_cohort_size)
            return _suppressed_response(exc.min_cohort_size)

    @router.get("/audit/queries")
    def audit_queries(limit: int = 50) -> dict[str, Any]:
        bounded = max(1, min(limit, 200))
        # BUG-03: Never expose raw or tokenized session identifiers across callers.
        return {
            "events": [
                {k: v for k, v in e.items() if k not in {"session_id", "session_token"}}
                for e in get_audit_events(limit=bounded)
            ]
        }

    @router.post("/validation-lab/run")
    def validation_lab_run() -> dict[str, Any]:
        """Run isolated real bad-input suite against the actual ClinGuard pipeline & disclosure gate."""
        log.info("[API VALIDATION_LAB] Running isolated 7-scenario sandbox suite")
        res = run_validation_lab_suite()
        log.info(
            "[API VALIDATION_LAB] Completed | passed=%d/%d | duration=%.1fms",
            res["passed_count"],
            res["total_count"],
            res["duration_ms"],
        )
        return res

    app.include_router(router, prefix="/v1")
    app.include_router(router, prefix="/api/v1")

    return app


app = create_app()
