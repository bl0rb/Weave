"""Verifies app/main.py's actual startup sequence: the model loads on a
background thread (never blocking ASGI startup or /health), and /health +
/v1/embeddings correctly reflect the cold -> warm transition. Uses a fake
`build_embedder` (monkeypatched onto app.main's own module reference, see
that module's docstring for why it looks the function up fresh on every
call rather than capturing it as a default argument) with an artificial
delay -- long enough to reliably observe the "still starting" window, short
enough to keep this test fast.
"""

import threading
import time

import pytest
from fastapi.testclient import TestClient

import app.main as main_module
from app.services.encoder import EncodeResult
from tests.conftest import AUTH_HEADERS, FAKE_MODEL_NAME, reset_encoder_state

_FAKE_LOAD_DELAY_SECONDS = 0.3


class _SlowFakeEmbedder:
    model_name = FAKE_MODEL_NAME
    dimension = 384
    threads = 1

    def encode(self, texts, *, input_type):
        return EncodeResult(vectors=[[0.0] * self.dimension for _ in texts], token_counts=[1 for _ in texts])


def _slow_fake_build_embedder(settings):
    time.sleep(_FAKE_LOAD_DELAY_SECONDS)
    return _SlowFakeEmbedder()


def test_startup_does_not_block_and_health_transitions_from_starting_to_ok(monkeypatch):
    reset_encoder_state()
    monkeypatch.setattr(main_module.encoder_module, 'build_embedder', _slow_fake_build_embedder)

    entered_at = time.monotonic()
    with TestClient(main_module.app) as test_client:
        entry_elapsed = time.monotonic() - entered_at
        # Entering the lifespan context returns almost immediately -- if
        # app/main.py's lifespan awaited build_embedder() inline instead of
        # handing it to a background thread, this would take at least
        # _FAKE_LOAD_DELAY_SECONDS.
        assert entry_elapsed < _FAKE_LOAD_DELAY_SECONDS / 2

        immediate_health = test_client.get('/health')
        assert immediate_health.status_code == 200
        immediate_body = immediate_health.json()
        assert immediate_body['warm'] is False
        assert immediate_body['status'] == 'starting'

        immediate_embeddings = test_client.post(
            '/v1/embeddings', headers=AUTH_HEADERS, json={'model': FAKE_MODEL_NAME, 'input': 'x'}
        )
        assert immediate_embeddings.status_code == 503

        deadline = time.monotonic() + 5.0
        warm = False
        while time.monotonic() < deadline:
            if test_client.get('/health').json()['warm']:
                warm = True
                break
            time.sleep(0.02)
        assert warm, 'background loader never finished within the test deadline'

        warm_health = test_client.get('/health').json()
        assert warm_health['status'] == 'ok'
        assert warm_health['dimension'] == 384

        ready_embeddings = test_client.post(
            '/v1/embeddings', headers=AUTH_HEADERS, json={'model': FAKE_MODEL_NAME, 'input': 'x'}
        )
        assert ready_embeddings.status_code == 200

    reset_encoder_state()


def test_startup_failure_is_reported_as_error_status(monkeypatch):
    reset_encoder_state()

    def _failing_build_embedder(settings):
        raise RuntimeError('simulated model load failure')

    monkeypatch.setattr(main_module.encoder_module, 'build_embedder', _failing_build_embedder)

    with TestClient(main_module.app) as test_client:
        deadline = time.monotonic() + 5.0
        body = test_client.get('/health').json()
        while time.monotonic() < deadline and body['status'] == 'starting':
            time.sleep(0.02)
            body = test_client.get('/health').json()

        assert body['status'] == 'error'
        assert body['warm'] is False

    reset_encoder_state()


def test_model_load_is_retried_with_a_growing_pause_until_it_succeeds(monkeypatch):
    outcomes = [OSError('hub unreachable')] * 7 + [_SlowFakeEmbedder()]
    pauses, statuses_while_waiting = [], set()

    def _flaky_build_embedder(settings):
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    class _Stop(threading.Event):
        def wait(self, timeout=None):
            pauses.append(timeout)
            statuses_while_waiting.add(main_module.health().status)
            return False

    monkeypatch.setattr(main_module.encoder_module, 'build_embedder', _flaky_build_embedder)
    main_module._load_model_in_background(_Stop())

    assert statuses_while_waiting == {'error'}
    assert pauses == [10.0, 20.0, 40.0, 80.0, 160.0, 300.0, 300.0]
    health = main_module.health()
    assert health.status == 'ok' and health.warm is True
    assert main_module.ready().status_code == 200


# --- Hugging Face revision pinning -----------------------------------------


def _download_revisions(monkeypatch, settings):
    """Run build_embedder up to (not including) tokenizer loading and return
    the `revision` each hf_hub_download call received."""
    import app.services.encoder as encoder_module

    calls = []

    def _fake_download(**kwargs):
        calls.append(kwargs)
        return '/nonexistent'

    class _Stop(Exception):
        pass

    def _stop(path):
        raise _Stop

    monkeypatch.setattr(encoder_module, 'hf_hub_download', _fake_download)
    monkeypatch.setattr(encoder_module.Tokenizer, 'from_file', _stop)
    with pytest.raises(_Stop):
        encoder_module.build_embedder(settings)
    assert [call['filename'] for call in calls] == ['onnx/tokenizer.json', 'onnx/model.onnx']
    return [call['revision'] for call in calls]


def test_default_model_is_pinned_to_its_commit_sha(monkeypatch):
    from app.core.config import DEFAULT_EMBEDDINGS_MODEL, DEFAULT_EMBEDDINGS_MODEL_REVISION, Settings

    settings = Settings(_env_file=None, embeddings_model=DEFAULT_EMBEDDINGS_MODEL, embeddings_model_revision='')
    assert _download_revisions(monkeypatch, settings) == [DEFAULT_EMBEDDINGS_MODEL_REVISION] * 2
    assert len(DEFAULT_EMBEDDINGS_MODEL_REVISION) == 40


def test_overridden_model_does_not_inherit_the_default_sha(monkeypatch):
    from app.core.config import Settings

    settings = Settings(_env_file=None, embeddings_model='intfloat/multilingual-e5-base', embeddings_model_revision='')
    assert _download_revisions(monkeypatch, settings) == [None, None]


def test_explicit_revision_wins(monkeypatch):
    from app.core.config import Settings

    settings = Settings(
        _env_file=None, embeddings_model='intfloat/multilingual-e5-base', embeddings_model_revision='abc123'
    )
    assert _download_revisions(monkeypatch, settings) == ['abc123', 'abc123']
