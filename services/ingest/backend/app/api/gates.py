"""The measurement gates of the admin Benchmark area (docs/betrieb.md section 13.1).

GET lists every gate with its last result (cached, never measured on the
read); POST measures one gate now. Measuring is read-only, bounded and one
at a time (app/services/gate_measurements.py), and rate-limited per client.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request, status

from app.api.deps import origin_guard, require_admin
from app.schemas.gates import GateListResponse, GateResponse, GateResultResponse
from app.services import gate_measurements
from app.services.gate_catalog import GATES
from app.services.security import enforce_rate_limit

router = APIRouter(
    prefix='/api/v1/admin/gates',
    tags=['gates-admin'],
    dependencies=[Depends(require_admin), Depends(origin_guard)],
)


@router.get('', response_model=GateListResponse)
def list_gates() -> GateListResponse:
    results = gate_measurements.cached_results([gate.id for gate in GATES])
    return GateListResponse(
        gates=[
            GateResponse(
                id=gate.id, group=gate.group, plan=list(gate.plan), kind=gate.kind, section=gate.section,
                measurable=bool(gate.queries), result=results.get(gate.id),
            )
            for gate in GATES
        ],
        statement_timeout_ms=gate_measurements.statement_timeout_ms(),
    )


@router.post('/{gate_id}/measure', response_model=GateResultResponse)
def measure_gate(gate_id: str, request: Request) -> dict:
    enforce_rate_limit(request, bucket='admin-gates', per_minute=gate_measurements.MEASURE_PER_MINUTE)
    try:
        return gate_measurements.measure(gate_id)
    except KeyError:
        raise HTTPException(status.HTTP_404_NOT_FOUND, 'Unknown gate') from None
    except gate_measurements.NotMeasurable:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            'This gate is not measured by Weave-Ingest; see its paragraph in docs/betrieb.md section 13.1',
        ) from None
