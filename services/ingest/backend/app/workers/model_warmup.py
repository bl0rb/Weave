"""Model warm-up for an OCR worker pod (P3-23).

Runs once before the worker starts -- in the Helm chart as the init
container `model-warmup` of the OCR pool (ingestWorker.modelWarmup, only
with ingestWorker.modelCache), in Compose as a one-off command:

    docker compose ... run --rm weave-ingest-worker python -m app.workers.model_warmup

It builds the pipeline of every profile to warm once, which downloads its
models into $HOME/.paddlex (the model cache). Only the download is saved:
the worker still builds (loads) its pipeline per conversion. Without it the
first job of every new pod paid for the download -- several hundred MB --
inside its own time limit.

Profiles: MODEL_WARMUP_PROFILES (comma-separated), or by default the admin
default profile; plus the lower profiles an admin may retry a job with
(the lower-profile retry, P1-02). The local VL model (paddlevl) is warmed
like the OCR profiles; remote profiles (openai_vision, vl:*) have nothing
to download and are skipped. An unknown profile id counts as a failure.

A failure is logged as ERROR per profile. The exit code is 0 unless
MODEL_WARMUP_REQUIRED is true: by default a pod without access to the model
hosts still starts, instead of an init container crash-looping and stopping
all document processing. Its jobs then cannot load their models: a PDF or
XLS(X) falls back to text extraction without OCR (empty for a scan) with a
WARNING, an image fails.
"""

import logging
import os
import sys
import time

from app.services import paddle_service, ppstructure_pipeline

logger = logging.getLogger('app.workers.model_warmup')

_TRUE = {'1', 'true', 'yes', 'on'}


def _lower_profiles() -> dict[str, str]:
    # The same map the worker uses to step a job down (app/workers/tasks.py).
    from app.workers.tasks import _LOWER_PROFILE_RETRY_MAP  # noqa: PLC0415

    return _LOWER_PROFILE_RETRY_MAP


def profiles_to_warm(configured: list[str]) -> list[str]:
    """The configured profiles (or the admin default profile) and every
    profile a job of theirs may fall back to, each once, in order."""
    base = [profile for profile in configured if profile] or [
        str(paddle_service.get_paddle_settings()['default_profile'])
    ]
    lower = _lower_profiles()
    result: list[str] = []
    for profile in base:
        while profile and profile not in result:
            result.append(profile)
            profile = lower.get(profile)
    return result


_LOCAL_PIPELINES = ('ppstructurev3', 'paddlevl')


def _build_paddlevl() -> None:
    """The local VL pipeline as the conversion builds it
    (paddle_service._paddlevl_to_structure): version 1.6 on the selected
    device. Downloads its model on first use."""
    from paddleocr import PaddleOCRVL  # noqa: PLC0415

    device = 'gpu' if paddle_service._runtime_capability().get('selected_device') == 'gpu' else 'cpu'
    PaddleOCRVL(pipeline_version='v1.6', device=device)


def warm(profile_ids: list[str]) -> list[str]:
    """Build each profile's pipeline once (same pipeline, built once);
    returns the profiles that failed (an unknown profile id included)."""
    failed: list[str] = []
    done: set[tuple] = set()
    for profile_id in profile_ids:
        profile = paddle_service._PADDLE_PROFILES.get(profile_id)
        if profile_id.startswith('vl:') or (profile is not None and profile.get('pipeline') not in _LOCAL_PIPELINES):
            logger.info('model warm-up: nothing to warm for %s (a remote endpoint, no local models)', profile_id)
            continue
        if profile is None:
            logger.error('model warm-up: unknown profile %s', profile_id)
            failed.append(profile_id)
            continue
        is_vl = profile.get('pipeline') == 'paddlevl'
        key = ('paddlevl', 'v1.6') if is_vl else ppstructure_pipeline.key(profile)
        if key in done:
            continue
        started = time.monotonic()
        try:
            if is_vl:
                _build_paddlevl()
            else:
                ppstructure_pipeline.build(profile)
        except Exception as exc:  # noqa: BLE001 -- every profile is tried, each failure reported
            logger.error('model warm-up for profile %s failed: %s', profile_id, exc)
            failed.append(profile_id)
            continue
        done.add(key)
        logger.info('model warm-up: profile %s ready in %.1f s', profile_id, time.monotonic() - started)
    return failed


def main() -> int:
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(name)s %(message)s')
    configured = [p.strip() for p in os.environ.get('MODEL_WARMUP_PROFILES', '').split(',') if p.strip()]
    required = os.environ.get('MODEL_WARMUP_REQUIRED', 'false').strip().lower() in _TRUE
    profiles = profiles_to_warm(configured)
    logger.info('model warm-up: profiles %s', ', '.join(profiles))
    failed = warm(profiles)
    if failed and required:
        logger.error('model warm-up: %d profile(s) failed and MODEL_WARMUP_REQUIRED is set; not starting', len(failed))
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
