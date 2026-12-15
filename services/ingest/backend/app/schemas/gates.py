from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel


class GateResultResponse(BaseModel):
    """Last measurement of a gate. ``status`` is the verdict (ok, triggered,
    attention, insufficient, info, staging_only) or why there is none
    (timeout, error, busy, unsupported). ``rows`` holds one row list per query."""

    gate_id: str
    status: str
    values: dict[str, Any]
    rows: list[list[dict[str, Any]]]
    measured_at: datetime
    duration_ms: int
    detail: str | None = None


class GateResponse(BaseModel):
    id: str
    group: str
    kind: Literal['measured', 'partial', 'staging', 'sampler', 'command']
    measurable: bool
    result: GateResultResponse | None


class GateListResponse(BaseModel):
    gates: list[GateResponse]
    statement_timeout_ms: int
