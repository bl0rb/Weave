import re
from dataclasses import dataclass

from fastapi import Depends, Header, HTTPException, Request, status

from app.core.ratelimit import enforce_rate_limit
from app.core.request_id import PURPOSE_KEY
from app.models.models import User

RUN_ID_HEADER = 'X-Weave-Run-Id'
QUERY_ID_HEADER = 'X-Weave-Query-Id'
BENCHMARK_SCOPE = 'benchmark'
BENCHMARK_PURPOSE = 'benchmark'
BENCHMARK_NOT_ALLOWED = 'benchmark_not_allowed'
BENCHMARK_MARKER_INVALID = 'benchmark_marker_invalid'
_MARKER_VALUE = re.compile(r'[A-Za-z0-9._:-]{1,200}')


@dataclass(frozen=True)
class BenchmarkMarker:
    run_id: str
    query_id: str


def stored_marker(run_id: str | None, query_id: str | None) -> BenchmarkMarker | None:
    if run_id is None or query_id is None:
        return None
    return BenchmarkMarker(run_id=run_id, query_id=query_id)


def benchmark_marker(
    request: Request,
    user: User = Depends(enforce_rate_limit),
    run_id: str | None = Header(default=None, alias=RUN_ID_HEADER),
    query_id: str | None = Header(default=None, alias=QUERY_ID_HEADER),
) -> BenchmarkMarker | None:
    if run_id is None and query_id is None:
        return None
    grant = user.technical
    if grant is None or BENCHMARK_SCOPE not in grant.scopes:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=BENCHMARK_NOT_ALLOWED)
    if run_id is None or query_id is None or not all(_MARKER_VALUE.fullmatch(value) for value in (run_id, query_id)):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=BENCHMARK_MARKER_INVALID)
    setattr(request.state, PURPOSE_KEY, BENCHMARK_PURPOSE)
    return BenchmarkMarker(run_id=run_id, query_id=query_id)
