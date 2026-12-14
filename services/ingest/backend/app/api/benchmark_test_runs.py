"""Test run of the admin Benchmark area (docs/betrieb.md section 13.3).

GET/PUT /settings switch test runs on and off and bound them (stored in
runtime_settings, app/services/benchmark_test_runs.py). GET /preflight lists
the start checks, POST /runs starts a run with the synthetic test set and/or
up to five own files (multipart), GET /runs is the polled history and
POST /runs/{id}/cancel stops a run in one database transaction -- no rate
limit, no Redis or Celery, so it works when everything else is under load.

Refusals (the mapping of app/api/reingest.py; `detail` is a German string):
- 409: test runs switched off, another test run active, a re-ingest or a
  restore running, or the daily quota too small for the planned jobs.
- 503: no OCR worker answers.
- 422: invalid input (profile outside the allowlist or twice, no document,
  more than five files, a type other than PDF/PNG/JPEG, an empty, encrypted
  or duplicate file, more planned jobs than max_jobs_per_run), and on PUT
  /settings a quota below one full run (string detail; field errors keep
  FastAPI's list).
- 413: the request body or one file is too large.
- 404: unknown run (comparison runs count as unknown here).
- 429: only the rate limit, never the quota.
Cancelling a run that is already cancelling or finalized answers 200 with
the unchanged run, so a double click or a race with the tick is harmless.

The run routes carry their final contract but answer 501 until the test run
backend ships.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile, status
from sqlalchemy.orm import Session

from app.api.deps import origin_guard, require_admin
from app.database.session import get_db
from app.models.models import User
from app.schemas.benchmark_test_runs import (
    BenchmarkTestRunListResponse,
    BenchmarkTestRunPreflight,
    BenchmarkTestRunResponse,
    BenchmarkTestRunSettings,
    BenchmarkTestRunSettingsUpdate,
)
from app.services import benchmark_test_runs
from app.services.security import enforce_rate_limit

router = APIRouter(
    prefix='/api/v1/admin/benchmark/test-runs',
    tags=['benchmark-test-runs-admin'],
    dependencies=[Depends(require_admin), Depends(origin_guard)],
)

_NOT_YET = 'Testläufe sind in dieser Version noch nicht verfügbar.'
_QUOTA_BELOW_RUN = 'Das Tageskontingent muss mindestens so groß sein wie die Höchstzahl je Testlauf.'


_START_RESPONSES = {
    409: {'description': 'Ausgeschaltet, ein anderer Testlauf, Re-Ingest oder Wiederherstellung läuft, Kontingent reicht nicht'},
    413: {'description': 'Anfrage oder eine Datei zu groß'},
    422: {'description': 'Ungültige Eingabe (Feldfehler als Liste, sonst Text)'},
    429: {'description': 'Ratenbegrenzung'},
    503: {'description': 'Kein OCR-Worker antwortet'},
    501: {'description': 'Noch nicht verfügbar'},
}
_SETTINGS_RESPONSES = {
    422: {'description': 'Feldfehler als Liste; Tageskontingent unter einem vollen Lauf als Text'},
    429: {'description': 'Ratenbegrenzung'},
}
_NOT_YET_RESPONSES = {501: {'description': 'Noch nicht verfügbar'}}


def _not_yet() -> HTTPException:
    return HTTPException(status.HTTP_501_NOT_IMPLEMENTED, _NOT_YET)


def _settings_response(db: Session) -> BenchmarkTestRunSettings:
    row = benchmark_test_runs.settings_row(db)
    values = benchmark_test_runs.parse_settings(row.value if row is not None else None)
    return BenchmarkTestRunSettings(
        **values, bounds=benchmark_test_runs.bounds(), updated_at=row.updated_at if row is not None else None,
    )


@router.get('/settings', response_model=BenchmarkTestRunSettings)
def get_test_run_settings(db: Session = Depends(get_db)) -> BenchmarkTestRunSettings:
    return _settings_response(db)


@router.put('/settings', response_model=BenchmarkTestRunSettings, responses=_SETTINGS_RESPONSES)
def update_test_run_settings(
    payload: BenchmarkTestRunSettingsUpdate,
    request: Request,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
) -> BenchmarkTestRunSettings:
    enforce_rate_limit(request)
    if payload.daily_job_quota < payload.max_jobs_per_run:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, _QUOTA_BELOW_RUN)
    benchmark_test_runs.update_settings(db, admin, **payload.model_dump())
    return _settings_response(db)


@router.get('/preflight', response_model=BenchmarkTestRunPreflight, responses={429: _START_RESPONSES[429], **_NOT_YET_RESPONSES})
def test_run_preflight(request: Request) -> BenchmarkTestRunPreflight:
    enforce_rate_limit(request)
    raise _not_yet()


@router.post(
    '/runs', response_model=BenchmarkTestRunResponse, status_code=status.HTTP_201_CREATED, responses=_START_RESPONSES,
)
def start_test_run(
    request: Request,
    profile_ids: list[str] = Form(...),
    repetitions: int = Form(1, ge=1, le=benchmark_test_runs.MAX_REPETITIONS),
    use_test_set: bool = Form(True),
    files: list[UploadFile] = File(default=[]),
) -> BenchmarkTestRunResponse:
    enforce_rate_limit(request)
    raise _not_yet()


@router.get('/runs', response_model=BenchmarkTestRunListResponse, responses=_NOT_YET_RESPONSES)
def list_test_runs(limit: int = Query(10, ge=1, le=50)) -> BenchmarkTestRunListResponse:
    raise _not_yet()


@router.post(
    '/runs/{run_id}/cancel', response_model=BenchmarkTestRunResponse,
    responses={404: {'description': 'Testlauf nicht gefunden'}, **_NOT_YET_RESPONSES},
)
def cancel_test_run(run_id: str) -> BenchmarkTestRunResponse:
    raise _not_yet()
