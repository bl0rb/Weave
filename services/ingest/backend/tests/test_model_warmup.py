"""P3-23: OCR models are downloaded and loaded once, by the OCR pod's
init container, before the worker takes its first job -- not by the first
job (whose load time counted against its time limit and drove a CPU
autoscaler to its maximum)."""

import logging
import os
import subprocess
import sys
from pathlib import Path

import pytest

from app.services import paddle_service, ppstructure_pipeline
from app.workers import model_warmup

BACKEND = Path(__file__).resolve().parents[1]


@pytest.fixture
def built(monkeypatch):
    calls: list[tuple] = []

    def fake_build(profile):
        calls.append(ppstructure_pipeline.key(profile))
        return object()

    monkeypatch.setattr(ppstructure_pipeline, 'build', fake_build)
    return calls


def _key(profile_id: str) -> tuple:
    return ppstructure_pipeline.key(paddle_service._PADDLE_PROFILES[profile_id])


def test_warmup_builds_the_configured_ppstructure_profiles(built):
    """Each configured profile and the lower profiles a job may fall back to
    (P1-02's downgrade), each pipeline once."""
    failed = model_warmup.warm(['ppocrv6_small_structurev3', 'ppocrv6_tiny_structurev3'])

    assert failed == []
    assert built == [_key('ppocrv6_small_structurev3'), _key('ppocrv6_tiny_structurev3')]


def test_warmup_defaults_to_the_admin_default_profile_and_skips_remote_profiles(monkeypatch, built, caplog):
    monkeypatch.setattr(paddle_service, 'get_paddle_settings', lambda db=None: {'default_profile': 'ppocrv6_medium'})
    assert model_warmup.profiles_to_warm([]) == ['ppocrv6_medium', 'ppocrv6_tiny']

    caplog.set_level(logging.INFO)
    vl_built: list[int] = []
    monkeypatch.setattr(model_warmup, '_build_paddlevl', lambda: vl_built.append(1))
    # Remote profiles have nothing to download; the local VL model does; an
    # unknown id (a typo in modelWarmup.profiles) is a failure, so that
    # required=true catches it.
    assert model_warmup.warm(['openai_vision', 'vl:conn-1', 'paddlevl_1_6_0_9b', 'unknown']) == ['unknown']
    assert built == [] and vl_built == [1]
    assert 'nothing to warm for openai_vision' in caplog.text
    assert 'nothing to warm for vl:conn-1' in caplog.text


def test_warmup_fails_loudly_when_models_are_unavailable(monkeypatch, caplog):
    def no_network(profile):
        raise ConnectionError('model host unreachable')

    monkeypatch.setattr(ppstructure_pipeline, 'build', no_network)
    caplog.set_level(logging.INFO)

    assert model_warmup.warm(['ppocrv6_tiny']) == ['ppocrv6_tiny']
    errors = [record for record in caplog.records if record.levelno == logging.ERROR]
    assert len(errors) == 1 and 'ppocrv6_tiny' in errors[0].getMessage()

    # Exit code follows `required`: by default a pod without egress still
    # starts (jobs then fall back, P1-02), with required=true it does not.
    monkeypatch.setenv('MODEL_WARMUP_PROFILES', 'ppocrv6_tiny')
    monkeypatch.setenv('MODEL_WARMUP_REQUIRED', 'false')
    assert model_warmup.main() == 0
    monkeypatch.setenv('MODEL_WARMUP_REQUIRED', 'true')
    assert model_warmup.main() == 1


def test_ppstructure_module_imports_without_app_config():
    """The builder needs no settings, database or secrets: it imports in an
    empty environment (app.core.config would refuse without SECRET_KEY)."""
    code = (
        'import sys, app.services.ppstructure_pipeline as m; '
        'assert callable(m.build) and callable(m.key); '
        "assert 'app.core.config' not in sys.modules, sorted(n for n in sys.modules if n.startswith('app.'))"
    )
    env = {'PATH': os.environ.get('PATH', '')}
    result = subprocess.run([sys.executable, '-c', code], cwd=BACKEND, env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
