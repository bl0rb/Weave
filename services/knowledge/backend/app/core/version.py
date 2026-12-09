"""The release version this image was built as (`version` in /health, /ready
and, via the worker's `weave_version` control command, /workers).

Baked in by the Dockerfile as WEAVE_VERSION (release builds pass the tag
without its leading "v", local builds leave it at "dev"), so Weave-Ingest's
admin system status can flag components running a different release than
the rest of the installation. Read on every call, not at import time, so
tests can monkeypatch the environment.
"""

import os


def weave_version() -> str | None:
    value = os.environ.get('WEAVE_VERSION', '').strip()
    return value or None
