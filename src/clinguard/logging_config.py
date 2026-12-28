"""
Privacy-safe structured stage logging for ClinGuard.

Design rules:
- Emits clear stage-by-stage progress to `stderr` (never pollutes JSON `stdout` of CLI commands)
  and optionally to a gitignored local log file (`private/logs/clinguard.log`).
- NEVER logs raw patient identifiers, names, SSNs, addresses, raw CSV lines, raw client session IDs,
  or exact suppressed cohort counts (< min_cohort_size).
- Includes a defense-in-depth redaction filter scrubbing accidental SSN/email patterns.
"""

from __future__ import annotations

import logging
import os
import re
import sys
from pathlib import Path

_SSN_RE = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_CONTROL_RE = re.compile(r"[\r\n\x00-\x1f\x7f]+")


class _PIIRedactingFilter(logging.Filter):
    """Defense-in-depth log sanitizer scrubbing SSN/email patterns and CWE-117 control/newline injection."""

    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        clean = _SSN_RE.sub("[REDACTED_SSN]", msg)
        clean = _EMAIL_RE.sub("[REDACTED_EMAIL]", clean)
        clean = _CONTROL_RE.sub(" ", clean)
        if clean != msg:
            record.msg = clean
            record.args = ()
        return True


class _FlushingPrintHandler(logging.Handler):
    """Immediately prints formatted stage/step traces to stderr with flush=True.

    Using stderr guarantees live real-time terminal visibility across uvicorn, CLI runs,
    attack scripts, and `pytest -s` without polluting JSON stdout of CLI subcommands.
    """

    def emit(self, record: logging.LogRecord) -> None:
        try:
            print(self.format(record), file=sys.stderr, flush=True)
        except Exception:
            self.handleError(record)


def configure_logging(level: str | None = None, log_file: Path | None = None) -> logging.Logger:
    """Configure the root `clinguard` logger once cleanly (idempotent)."""
    root_logger = logging.getLogger("clinguard")
    level_name = (level or os.getenv("CLINGUARD_LOG_LEVEL") or "INFO").upper()
    numeric_level = getattr(logging, level_name, logging.INFO)
    root_logger.setLevel(numeric_level)
    root_logger.propagate = True

    fmt = logging.Formatter(
        fmt="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%SZ",
    )
    redactor = _PIIRedactingFilter()

    has_stream = any(isinstance(h, _FlushingPrintHandler) for h in root_logger.handlers)
    if not has_stream:
        sh = _FlushingPrintHandler()
        sh.setFormatter(fmt)
        sh.addFilter(redactor)
        root_logger.addHandler(sh)

    if log_file is not None:
        resolved = log_file.resolve()
        has_file = any(
            isinstance(h, logging.FileHandler) and Path(getattr(h, "baseFilename", "")).resolve() == resolved
            for h in root_logger.handlers
        )
        if not has_file:
            try:
                resolved.parent.mkdir(parents=True, exist_ok=True)
                fh = logging.FileHandler(resolved, encoding="utf-8")
                fh.setFormatter(fmt)
                fh.addFilter(redactor)
                root_logger.addHandler(fh)
            except OSError:
                pass

    return root_logger


def get_logger(name: str) -> logging.Logger:
    logger = logging.getLogger(name)
    if not logging.getLogger("clinguard").handlers:
        configure_logging()
    return logger
