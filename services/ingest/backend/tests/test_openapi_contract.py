"""contracts/openapi.json must be the current export of this service
(scripts/export_openapi.py)."""

import json
from pathlib import Path

from app.main import app

CONTRACT = Path(__file__).resolve().parents[4] / 'contracts' / 'openapi.json'


def test_openapi_matches_committed_contract():
    committed = json.loads(CONTRACT.read_text(encoding='utf-8'))
    assert json.loads(json.dumps(app.openapi())) == committed, (
        'contracts/openapi.json is outdated -- run services/ingest/scripts/export_openapi.py and commit the result'
    )
