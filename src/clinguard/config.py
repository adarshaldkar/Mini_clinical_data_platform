"""Configuration loader for ClinGuard — zero hardcoded clinical codes or thresholds."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_PRIVATE_DIR = PROJECT_ROOT / "private"
DEFAULT_SNAPSHOTS_DIR = DEFAULT_PRIVATE_DIR / "snapshots"
DEFAULT_POINTER_PATH = DEFAULT_PRIVATE_DIR / "current_snapshot.json"
DEFAULT_SECRET_PATH = DEFAULT_PRIVATE_DIR / "hmac_secret.key"
DEFAULT_MAPPINGS_DIR = PROJECT_ROOT / "mappings"
DEFAULT_REPORT_PATH = PROJECT_ROOT / "reports" / "quality_summary.json"
DEFAULT_MANIFEST_PATH = PROJECT_ROOT / "reports" / "evidence_manifest.json"
DEFAULT_TERMINOLOGY_REVIEW_PATH = PROJECT_ROOT / "reports" / "terminology_review.csv"

PIPELINE_VERSION = "0.2.0"
NORMALIZATION_POLICY_VERSION = "2026.12.v2"
PRIVACY_POLICY_VERSION = "2026.12.v2"
TERMINOLOGY_VERSION = "2026.12.v2"

HARD_MIN_COHORT_FLOOR = 10


def validate_min_cohort_size(value: int | str) -> int:
    """Enforce organizer policy: disclosure threshold may be >= 10, never weakened below 10."""
    if isinstance(value, bool):
        raise ValueError("min_cohort_size must be an integer >= 10, not boolean.")
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("min_cohort_size must be a valid integer >= 10.") from exc
    if parsed < HARD_MIN_COHORT_FLOOR:
        raise ValueError(f"min_cohort_size cannot be less than {HARD_MIN_COHORT_FLOOR} (got {parsed}).")
    return parsed


def get_cors_origins() -> list[str]:
    """Read allowed CORS origins from CLINGUARD_CORS_ORIGINS env var (localhost default)."""
    raw = os.getenv("CLINGUARD_CORS_ORIGINS", "http://localhost:5173,http://127.0.0.1:5173")
    return [origin.strip() for origin in raw.split(",") if origin.strip()]


MIN_COHORT_SIZE = validate_min_cohort_size(os.getenv("CLINGUARD_MIN_COHORT_SIZE", "10"))
DATE_SHIFT_MAX_DAYS = int(os.getenv("CLINGUARD_DATE_SHIFT_MAX_DAYS", "180"))

_RQ_OPERATORS = {">", ">=", "<", "<=", "="}
_RQ_TEMPORAL = {"any", "lab_after_first_drug", "lab_on_or_after_first_drug"}
_RQ_REQUIRED_KEYS = frozenset(
    {
        "name",
        "question",
        "diagnosis_code",
        "ingredient",
        "minimum_age_at_first_medication",
        "lab_code",
        "lab_unit",
        "lab_operator",
        "lab_threshold",
        "temporal_rule",
    }
)


def load_research_question(mappings_dir: Path | None = None) -> dict[str, object]:
    """
    Load the required research question strictly from external JSON configuration (zero hardcoded clinical defaults).

    Resolution order: CLINGUARD_RESEARCH_QUESTION_PATH env var -> <mappings_dir>/research_question.json.
    Fails loudly if the file is missing, omits required fields, or contains invalid operators/thresholds.
    """
    from clinguard.normalize import parse_lossless_decimal  # local import avoids cycles

    env_path = os.getenv("CLINGUARD_RESEARCH_QUESTION_PATH")
    path = Path(env_path) if env_path else (mappings_dir or DEFAULT_MAPPINGS_DIR) / "research_question.json"
    if not path.exists() or not path.is_file():
        raise FileNotFoundError(f"Required research question config file not found: {path.name}")

    loaded = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(loaded, dict):
        raise ValueError("research_question.json must contain a JSON object.")

    unknown = set(loaded) - _RQ_REQUIRED_KEYS
    if unknown:
        raise ValueError(f"Unknown research question fields: {sorted(unknown)}")
    missing = _RQ_REQUIRED_KEYS - set(loaded)
    if missing:
        raise ValueError(f"Missing required research question fields: {sorted(missing)}")

    data: dict[str, object] = dict(loaded)
    for key in ("name", "diagnosis_code", "ingredient", "lab_code", "lab_unit", "question"):
        if not isinstance(data[key], str) or not str(data[key]).strip():
            raise ValueError(f"Research question field '{key}' must be a non-empty string.")
        data[key] = str(data[key]).strip()
    data["ingredient"] = str(data["ingredient"]).lower()

    age = data["minimum_age_at_first_medication"]
    if isinstance(age, bool) or not isinstance(age, int) or not 0 <= age <= 130:
        raise ValueError("minimum_age_at_first_medication must be an integer between 0 and 130.")
    if data["lab_operator"] not in _RQ_OPERATORS:
        raise ValueError("lab_operator must be one of >, >=, <, <=, =.")
    if data["temporal_rule"] not in _RQ_TEMPORAL:
        raise ValueError("temporal_rule must be any, lab_after_first_drug, or lab_on_or_after_first_drug.")
    parsed = parse_lossless_decimal(str(data["lab_threshold"]))
    if parsed is None:
        raise ValueError("lab_threshold must be a finite decimal within DECIMAL(18, 6) precision.")
    data["lab_threshold"] = format(parsed, "f")
    return data


def load_terminology_metadata(mappings_dir: Path | None = None) -> dict[str, Any]:
    """
    Load public clinical reference labels & verified ingredient vocabulary strictly from external
    files in `mappings/` (zero patient data, zero hardcoded UI dictionaries).
    """
    from clinguard.normalize import load_ingredient_map

    base_dir = mappings_dir or DEFAULT_MAPPINGS_DIR
    labels_path = base_dir / "terminology_labels.json"
    labels: dict[str, Any] = {"conditions": {}, "labs": {}, "brand_to_generic": {}}
    if labels_path.exists() and labels_path.is_file():
        loaded = json.loads(labels_path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            labels["conditions"] = loaded.get("conditions", {})
            labels["labs"] = loaded.get("labs", {})
            labels["brand_to_generic"] = loaded.get("brand_to_generic", {})

    ing_map = load_ingredient_map(base_dir)
    verified_ingredients = sorted({entry["ingredient_name"] for entries in ing_map.values() for entry in entries})
    return {
        "conditions": labels["conditions"],
        "labs": labels["labs"],
        "brand_to_generic": labels["brand_to_generic"],
        "verified_ingredients": verified_ingredients,
    }


@dataclass(frozen=True)
class PipelineConfig:
    data_dir: Path
    private_dir: Path = DEFAULT_PRIVATE_DIR
    db_path: Path | None = None
    secret_path: Path | None = None
    mappings_dir: Path = DEFAULT_MAPPINGS_DIR
    report_path: Path | None = DEFAULT_REPORT_PATH
    manifest_path: Path | None = DEFAULT_MANIFEST_PATH
    date_shift: bool = False
    min_cohort_size: int = MIN_COHORT_SIZE
    terminology_review_path: Path | None = None

    def __post_init__(self) -> None:
        validate_min_cohort_size(self.min_cohort_size)

    @property
    def resolved_secret_path(self) -> Path:
        return self.secret_path or (self.private_dir / "hmac_secret.key")

    @property
    def resolved_snapshots_dir(self) -> Path:
        return self.private_dir / "snapshots"

    @property
    def resolved_pointer_path(self) -> Path:
        return self.private_dir / "current_snapshot.json"
