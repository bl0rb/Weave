import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO_DIR = Path(__file__).resolve().parent.parent.parent
RELEASE = yaml.safe_load((REPO_DIR / '.github/workflows/release.yml').read_text())
COMMIT = 'a' * 40
OTHER_COMMIT = 'b' * 40
API = 'repos/bl0rb/weave'
GH_STUB = f'''#!{sys.executable}
import json, os, subprocess, sys
args = [arg for arg in sys.argv[1:] if arg != '--paginate']
if args[:2] == ['release', 'create']:
    print(json.dumps(args))
    sys.exit(0)
responses = json.loads(os.environ['GH_RESPONSES'])
if args[1] not in responses:
    sys.exit('gh: request failed')
assert args[0] == 'api' and args[2] == '--jq'
sys.exit(subprocess.run(['jq', '-r', args[3]], input=json.dumps(responses[args[1]]), text=True).returncode)
'''


def _run_release_step(tmp_path: Path, job: str, name: str, responses: dict, **env: str):
    step = next(step for step in RELEASE['jobs'][job]['steps'] if step['name'] == name)
    script = re.sub(r'\$\{\{ env\.(\w+) \}\}', lambda match: RELEASE['env'][match[1]], step['run'])
    assert '${{' not in script
    stub = tmp_path / 'gh'
    stub.write_text(GH_STUB)
    stub.chmod(0o755)
    (tmp_path / 'step.sh').write_text(script)
    output = tmp_path / 'output'
    output.touch()
    result = subprocess.run(
        ['bash', '--noprofile', '--norc', '-eo', 'pipefail', 'step.sh'], cwd=tmp_path, capture_output=True, text=True,
        env=os.environ | {
            'PATH': f'{tmp_path}:{os.environ["PATH"]}', 'GH_RESPONSES': json.dumps(responses),
            'GITHUB_REPOSITORY': 'bl0rb/weave', 'GITHUB_SHA': COMMIT, 'GITHUB_OUTPUT': str(output),
            'GITHUB_EVENT_NAME': 'workflow_dispatch',
        } | env,
    )
    return result, output.read_text().splitlines()


def _published(version: str, commit: str | None = None, releases: tuple[str, ...] = ()) -> dict:
    refs = [{'ref': f'refs/tags/v{version}-rc.1'}] + ([{'ref': f'refs/tags/v{version}'}] if commit else [])
    return {
        f'{API}/git/matching-refs/tags/v{version}': refs,
        f'{API}/releases': [
            {'tag_name': 'v9.0.0', 'draft': True, 'prerelease': False},
            {'tag_name': 'v9.0.0-rc.1', 'draft': False, 'prerelease': True},
            *({'tag_name': f'v{release}', 'draft': False, 'prerelease': False} for release in releases),
        ],
    } | ({f'{API}/commits/refs/tags/v{version}': {'sha': commit}} if commit else {})


@pytest.mark.parametrize('version, prerelease, responses, latest', [
    ('0.1.0', 'false', _published('0.1.0'), 'true'),
    ('0.10.0', 'false', _published('0.10.0', releases=('0.2.0', '0.9.0')), 'true'),
    ('0.2.0', 'false', _published('0.2.0', COMMIT, ('0.1.0', '0.2.0')), 'true'),
    ('0.1.9', 'false', _published('0.1.9', releases=('0.1.8', '0.2.0')), 'false'),
    ('0.3.0-rc.2', 'true', _published('0.3.0-rc.2', releases=('0.2.0',)), 'false'),
])
def test_release_moves_latest_only_to_the_highest_stable_version(tmp_path, version, prerelease, responses, latest):
    result, output = _run_release_step(
        tmp_path, 'version', 'Check published versions', responses, VERSION=version, PRERELEASE=prerelease,
    )
    assert result.returncode == 0, result.stderr
    assert output == [f'latest={latest}']


def test_release_refuses_a_version_published_from_another_commit(tmp_path):
    result, output = _run_release_step(
        tmp_path, 'version', 'Check published versions', _published('0.2.0', OTHER_COMMIT, ('0.2.0',)),
        VERSION='0.2.0', PRERELEASE='false',
    )
    assert result.returncode != 0
    assert OTHER_COMMIT in result.stdout
    assert output == []


@pytest.mark.parametrize('failing', ['git/matching-refs/tags/v0.2.0', 'commits/refs/tags/v0.2.0', 'releases'])
def test_release_stops_when_published_versions_are_unknown(tmp_path, failing):
    responses = _published('0.2.0', COMMIT)
    del responses[f'{API}/{failing}']
    result, output = _run_release_step(
        tmp_path, 'version', 'Check published versions', responses, VERSION='0.2.0', PRERELEASE='false',
    )
    assert result.returncode != 0
    assert output == []


def test_releases_run_one_at_a_time_and_use_the_version_check():
    assert RELEASE['concurrency'] == {'group': 'release', 'cancel-in-progress': False}
    assert RELEASE['jobs']['version']['outputs']['latest'] == '${{ steps.published.outputs.latest }}'
    metadata = next(
        step for step in RELEASE['jobs']['manifests']['steps'] if step['name'] == 'Extract Docker metadata'
    )
    assert "value=latest,enable=${{ needs.version.outputs.latest == 'true' }}" in metadata['with']['tags']


def test_release_passes_the_version_check_and_its_commit_on(tmp_path):
    result, _ = _run_release_step(
        tmp_path, 'release', 'Create release', {}, VERSION='0.1.9', PRERELEASE='false', LATEST='false',
        GH_REPO='bl0rb/weave',
    )
    assert result.returncode == 0, result.stderr
    args = json.loads(result.stdout)
    assert '--latest=false' in args
    assert args[args.index('--target') + 1] == COMMIT
