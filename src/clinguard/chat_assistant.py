"""Model-independent validation for proposed aggregate cohort queries.

The model proposes a query; it never receives database access or executes SQL.
Only a validated proposal can be reviewed in the existing query builder.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from clinguard.query import CohortQueryRequest


class ChatTurn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: Literal["user", "assistant"]
    content: str = Field(min_length=1, max_length=2000)


class ChatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    message: str = Field(min_length=1, max_length=2000)
    history: list[ChatTurn] = Field(default_factory=list, max_length=8)


class ChatProposal(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: Literal["ready", "clarification", "unsupported"]
    message: str = Field(min_length=1, max_length=1200)
    query: CohortQueryRequest | None = None

    @model_validator(mode="after")
    def validate_status(self) -> ChatProposal:
        if (self.status == "ready") != (self.query is not None):
            raise ValueError("A ready response must contain a query; other responses must not.")
        return self


def validate_proposal(raw: Any, terminology: dict[str, Any]) -> ChatProposal:
    """Fail closed when a proposed query uses terms outside configured reference mappings."""
    proposal = ChatProposal.model_validate(raw)
    query = proposal.query
    if query is None:
        return proposal
    if query.condition_code and query.condition_code not in terminology.get("conditions", {}):
        raise ValueError("Unsupported diagnosis code")
    if query.generic_drug:
        ingredients = {str(name).casefold() for name in terminology.get("verified_ingredients", [])}
        if query.generic_drug.strip().casefold() not in ingredients:
            raise ValueError("Unsupported drug ingredient")
    if query.lab_code:
        labs = terminology.get("labs", {})
        if query.lab_code not in labs:
            raise ValueError("Unsupported lab code")
        if not query.lab_unit:
            raise ValueError("Lab unit must be explicit")
    # Caller controls session tracking, never the model.
    query.session_id = "dashboard_researcher"
    return proposal
