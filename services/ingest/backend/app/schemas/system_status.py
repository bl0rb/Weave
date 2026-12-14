from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict

StatusValue = Literal['ok', 'degraded', 'down']
AreaKey = Literal['portal', 'processing', 'chat']


class AreaStatus(BaseModel):
    key: AreaKey
    status: StatusValue


class SystemStatusResponse(BaseModel):
    """What every signed-in person sees: functional areas only, no service names or addresses."""

    status: StatusValue
    checked_at: datetime
    areas: list[AreaStatus]


class ComponentStatusResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    key: str
    area: AreaKey
    status: StatusValue
    latency_ms: int | None
    detail: str | None
    target: str | None


class ComponentVersionResponse(BaseModel):
    key: str
    # Worker hostname; None for single-instance components.
    instance: str | None
    version: str | None
    state: Literal['ok', 'outdated', 'dev', 'unknown']


class DatabaseVersionResponse(BaseModel):
    # Applied Alembic revision vs. the newest one the backend's code ships.
    revision: str | None
    head: str | None
    state: Literal['ok', 'pending', 'ahead', 'unknown']


class VersionReportResponse(BaseModel):
    """Release versions of all components; ``mismatch`` flags a half-finished update."""

    expected: str | None
    mismatch: bool
    components: list[ComponentVersionResponse]
    database: DatabaseVersionResponse


class QueueStatusResponse(BaseModel):
    """One broker queue (P4-05). ``depth`` is None when the broker could not be read.
    ``oldest_age_seconds`` is the older publish stamp of the queue's two ends (a message
    requeued after a lost worker goes to the far end); None for an empty queue or when
    neither end has a readable stamp."""

    service: Literal['ingest', 'knowledge']
    name: str
    depth: int | None
    oldest_age_seconds: int | None


class JobActivityResponse(BaseModel):
    """RUNNING jobs; ``stale`` of them stopped heartbeating (job_stale_seconds) and await the reaper."""

    running: int
    stale: int


class AdminSystemStatusResponse(SystemStatusResponse):
    components: list[ComponentStatusResponse]
    versions: VersionReportResponse
    queues: list[QueueStatusResponse]
    # None when the database is down or the count failed (logged).
    jobs: JobActivityResponse | None
