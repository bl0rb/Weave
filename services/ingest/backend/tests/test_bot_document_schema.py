"""Weave-Ingest's mirror of the portable bot document (app/schemas/
bot_document.py) must produce exactly the committed contract, which
Weave-Runtime generates from its own BotConfig -- drift on either side
fails both suites (contracts/bot-document.md)."""

import json
from pathlib import Path

import pytest

from app.schemas.bot_document import BotDocument
from app.services.bot_document import BotDocumentError, parse_document

CONTRACT = Path(__file__).resolve().parents[4] / 'contracts' / 'bot-document.schema.json'


def test_mirror_schema_matches_committed_contract():
    committed = json.loads(CONTRACT.read_text(encoding='utf-8'))
    assert BotDocument.model_json_schema() == committed, (
        'app/schemas/bot_document.py drifted from contracts/bot-document.schema.json -- repeat the Runtime '
        'change (services/runtime/backend/app/schemas/bot.py) here, or regenerate the contract there'
    )


@pytest.mark.parametrize('raw', [b'valid_until: 2026-06-31', b'a: !!timestamp foo', b'a: !!int ""', b'a: !!bool foo', b'a: 1' + b':0' * 200 + b'.0', b'a: ' + b'[' * 5000 + b']' * 5000])
def test_unreadable_yaml_values_are_a_document_error(raw):
    with pytest.raises(BotDocumentError, match='Ungültiges YAML'):
        parse_document(raw, 'bot.yaml')
