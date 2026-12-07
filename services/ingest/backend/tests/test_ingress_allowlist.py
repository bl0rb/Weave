"""The Helm charts' public path allowlist for this backend.

The token-only routes under /api/v1/internal and /api/v1/quality sit inside
the public /api/v1, and an Ingress cannot exclude a sub-path -- so both
charts route an explicit list of public prefixes instead
(weave.ingestBackendPublicPaths in deploy/charts/weave,
weave-ingest.backendPublicPaths in services/ingest/charts/weave-ingest).
A new public router missing from that list would be unreachable through
the Ingress; an entry covering an internal route would publish it.
"""

import re
from pathlib import Path

import pytest
import yaml
from fastapi.routing import iter_route_contexts

from app.main import app

REPO_ROOT = Path(__file__).resolve().parents[4]
CHART_LISTS = {
    'weave': (REPO_ROOT / 'deploy/charts/weave/templates/_helpers.tpl', 'weave.ingestBackendPublicPaths'),
    'weave-ingest': (
        REPO_ROOT / 'services/ingest/charts/weave-ingest/templates/_helpers.tpl',
        'weave-ingest.backendPublicPaths',
    ),
}
PRIVATE_PREFIXES = ('/api/v1/internal', '/api/v1/quality')


def _allowlist(chart: str) -> list[tuple[str, str]]:
    path, name = CHART_LISTS[chart]
    match = re.search(
        r'\{\{- define "' + re.escape(name) + r'" -\}\}\n(.*?)\n\{\{- end -\}\}',
        path.read_text(encoding='utf-8'),
        re.S,
    )
    assert match, f'{name} not found in {path}'
    return [(entry['path'], entry['pathType']) for entry in yaml.safe_load(match.group(1))]


def _covers(entry: tuple[str, str], route: str) -> bool:
    # Kubernetes semantics: Prefix matches whole path segments, Exact the path.
    path, path_type = entry
    if path_type == 'Exact':
        return route == path
    assert path_type == 'Prefix', entry
    return route == path or route.startswith(path.rstrip('/') + '/')


def _is_private(route: str) -> bool:
    return any(route == p or route.startswith(p + '/') for p in PRIVATE_PREFIXES)


ROUTES = sorted({ctx.path for ctx in iter_route_contexts(app.routes) if ctx.path and ctx.path.startswith('/api/v1')})


def test_routes_include_both_private_groups():
    # Guards the test itself: an empty route list would pass everything.
    for prefix in PRIVATE_PREFIXES:
        assert any(route.startswith(prefix + '/') for route in ROUTES), prefix


def test_both_charts_carry_the_same_list():
    assert _allowlist('weave') == _allowlist('weave-ingest')


@pytest.mark.parametrize('chart', sorted(CHART_LISTS))
def test_every_public_route_is_routed(chart):
    allowlist = _allowlist(chart)
    missing = [r for r in ROUTES if not _is_private(r) and not any(_covers(e, r) for e in allowlist)]
    assert missing == []


@pytest.mark.parametrize('chart', sorted(CHART_LISTS))
def test_no_private_route_is_routed(chart):
    allowlist = _allowlist(chart)
    for entry in allowlist:
        for prefix in PRIVATE_PREFIXES:
            assert not _covers(entry, prefix), entry
        exposed = [r for r in ROUTES if _is_private(r) and _covers(entry, r)]
        assert exposed == [], entry
