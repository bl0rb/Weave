from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.main import api_docs_urls
from tests.conftest import client

DOCS_PATHS = ('/docs', '/redoc', '/openapi.json')


def test_api_docs_are_off_by_default():
    assert Settings.model_fields['api_docs_enabled'].default is False
    for path in DOCS_PATHS:
        assert client.get(path).status_code == 404, path


def test_api_docs_enabled_are_served():
    enabled = TestClient(FastAPI(**api_docs_urls(True)))
    for path in DOCS_PATHS:
        assert enabled.get(path).status_code == 200, path
