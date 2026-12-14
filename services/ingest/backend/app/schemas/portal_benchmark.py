"""Profile comparison of a portal document ('Profile vergleichen',
app/api/portal_benchmark.py)."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field, field_validator

BENCHMARK_VARIANT_COUNT = 3

BenchmarkRunStatus = Literal['pending', 'running', 'completed', 'failed']


class PortalBenchmarkStartRequest(BaseModel):
    # Exactly three distinct profiles from /paddle/capabilities.
    profile_ids: list[str] = Field(min_length=BENCHMARK_VARIANT_COUNT, max_length=BENCHMARK_VARIANT_COUNT)
    # Hash of the preview the comparison starts from (optimistic concurrency).
    markdown_sha256: str = Field(pattern=r'^[0-9a-fA-F]{64}$')

    @field_validator('profile_ids')
    @classmethod
    def _distinct(cls, value: list[str]) -> list[str]:
        cleaned = [item.strip() for item in value]
        if any(not item for item in cleaned):
            raise ValueError('profile_ids must not be empty')
        if len(set(cleaned)) != len(cleaned):
            raise ValueError('profile_ids must be distinct')
        return cleaned


class PortalBenchmarkAdoptRequest(BaseModel):
    variant_job_id: str = Field(min_length=1, max_length=36)
    markdown_sha256: str = Field(pattern=r'^[0-9a-fA-F]{64}$')


class PortalBenchmarkVariant(BaseModel):
    job_id: str
    profile_id: str
    # The server's profile label ('VL: <connection>' for a VL profile).
    label: str
    kind: Literal['ocr', 'vl']
    status: str
    error_message: str | None = None
    quality_grade: str | None = None
    duration_seconds: float | None = None
    page_count: int | None = None
    # FINISHED through the pypdf fallback, not through the chosen profile.
    used_fallback: bool | None = None
    output_chars: int | None = None
    # FAILED because someone cancelled it (P3-14), not because it failed.
    cancelled: bool = False


class PortalBenchmarkCell(BaseModel):
    present: bool
    lines: list[str]


class PortalBenchmarkSection(BaseModel):
    """One aligned section; `cells` follow the order of `variants`."""

    heading_path: list[str]
    differs: bool
    cells: list[PortalBenchmarkCell]


class PortalBenchmarkResponse(BaseModel):
    id: str
    document_id: str
    status: BenchmarkRunStatus
    created_at: datetime
    # The document changed after the comparison started: it can no longer be adopted.
    stale: bool
    adopted_job_id: str | None = None
    adopted_at: datetime | None = None
    adopted_by: str | None = None
    variants: list[PortalBenchmarkVariant]
    # From the first FINISHED variant on (P3-15); cells of a variant that is
    # still processing or failed are not present. Null until then.
    sections: list[PortalBenchmarkSection] | None = None
