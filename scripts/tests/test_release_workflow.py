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
if args[0] == 'release' and args[1] in ('create', 'edit'):
    print(json.dumps(args))
    sys.exit(0)
responses = json.loads(os.environ['GH_RESPONSES'])
created = 'created-ref'
if args[1].endswith('/git/refs'):
    fields = dict(arg.split('=', 1) for arg in args if '=' in arg)
    with open(created, 'w') as file:
        json.dump(fields, file)
    sys.exit(0)
if os.path.exists(created):
    fields = json.load(open(created))
    if args[1].endswith('/commits/' + fields['ref']):
        responses[args[1]] = dict(sha=fields['sha'])
if args[1] not in responses:
    sys.exit('gh: request failed')
assert args[0] == 'api' and args[2] == '--jq'
sys.exit(subprocess.run(['jq', '-r', args[3]], input=json.dumps(responses[args[1]]), text=True).returncode)
'''
DOCKER_STUB = '#!/bin/sh\necho "$@" >> docker-calls\n'


def _run_release_step(tmp_path: Path, job: str, name: str, responses: dict, **env: str):
    step = next(step for step in RELEASE['jobs'][job]['steps'] if step['name'] == name)
    script = re.sub(r'\$\{\{ env\.(\w+) \}\}', lambda match: RELEASE['env'][match[1]], step['run'])
    assert '${{' not in script
    for command, content in (('gh', GH_STUB), ('docker', DOCKER_STUB)):
        stub = tmp_path / command
        stub.write_text(content)
        stub.chmod(0o755)
    (tmp_path / 'step.sh').write_text(script)
    output = tmp_path / 'output'
    output.touch()
    result = subprocess.run(
        ['bash', '--noprofile', '--norc', '-eo', 'pipefail', 'step.sh'], cwd=tmp_path, capture_output=True, text=True,
        env=os.environ | RELEASE['env'] | {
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


def _latest(tmp_path: Path, *releases: str):
    responses = _published('9.9.9', releases=releases)
    return _run_release_step(
        tmp_path, 'latest', 'Point latest at the highest stable release', responses, GH_REPO='bl0rb/weave',
    )[0]


@pytest.mark.parametrize('releases, highest', [
    (('0.1.0',), '0.1.0'),
    (('0.2.0', '0.10.0', '0.9.0'), '0.10.0'),
    (('0.1.9', '0.2.0', '0.1.8'), '0.2.0'),
])
def test_latest_always_points_at_the_highest_stable_release(tmp_path, releases, highest):
    result = _latest(tmp_path, *releases)
    assert result.returncode == 0, result.stderr
    assert (tmp_path / 'docker-calls').read_text().splitlines() == [
        f'buildx imagetools create -t ghcr.io/bl0rb/{image}:latest ghcr.io/bl0rb/{image}:{highest}'
        for image in RELEASE['env']['IMAGES'].split()
    ]
    assert json.loads(result.stdout) == ['release', 'edit', f'v{highest}', '--latest']


def test_latest_stays_without_a_known_stable_release(tmp_path):
    assert _latest(tmp_path).returncode != 0
    assert not (tmp_path / 'docker-calls').exists()


def test_latest_is_moved_by_one_run_at_a_time_and_never_by_a_prerelease():
    job = RELEASE['jobs']['latest']
    assert job['concurrency'] == {'group': 'release-latest', 'cancel-in-progress': False}
    assert job['if'] == "needs.version.outputs.prerelease == 'false'"
    assert 'release' in job['needs']
    metadata = next(
        step for step in RELEASE['jobs']['manifests']['steps'] if step['name'] == 'Extract Docker metadata'
    )
    assert 'latest' not in metadata['with']['tags']


CHECK, TAG = ('version', 'Check published versions'), ('tag', 'Tag the released commit')


@pytest.mark.parametrize('job, step', [CHECK, TAG])
def test_release_refuses_a_version_published_from_another_commit(tmp_path, job, step):
    result, output = _run_release_step(
        tmp_path, job, step, _published('0.2.0', OTHER_COMMIT, ('0.2.0',)), VERSION='0.2.0',
    )
    assert result.returncode != 0
    assert OTHER_COMMIT in result.stdout
    assert output == []


@pytest.mark.parametrize('job, step', [CHECK, TAG])
def test_release_continues_for_a_tag_on_its_own_commit(tmp_path, job, step):
    result, _ = _run_release_step(tmp_path, job, step, _published('0.2.0', COMMIT), VERSION='0.2.0')
    assert result.returncode == 0, result.stderr
    assert not (tmp_path / 'created-ref').exists()


@pytest.mark.parametrize('failing', ['git/matching-refs/tags/v0.2.0', 'commits/refs/tags/v0.2.0'])
@pytest.mark.parametrize('job, step', [CHECK, TAG])
def test_release_stops_when_published_versions_are_unknown(tmp_path, job, step, failing):
    responses = _published('0.2.0', COMMIT)
    del responses[f'{API}/{failing}']
    result, _ = _run_release_step(tmp_path, job, step, responses, VERSION='0.2.0')
    assert result.returncode != 0


def test_a_manual_release_is_tagged_before_anything_is_published(tmp_path):
    result, _ = _run_release_step(tmp_path, *TAG, _published('0.2.0'), VERSION='0.2.0')
    assert result.returncode == 0, result.stderr
    assert json.loads((tmp_path / 'created-ref').read_text()) == {'ref': 'refs/tags/v0.2.0', 'sha': COMMIT}
    for job in ('manifests', 'chart'):
        assert 'tag' in RELEASE['jobs'][job]['needs']


def test_each_version_has_its_own_queue_for_tags_and_manual_runs():
    assert RELEASE['concurrency'] == {
        'group': "release-${{ github.event_name == 'workflow_dispatch' && format('v{0}', inputs.version) || github.ref_name }}",
        'cancel-in-progress': False,
    }


def test_every_built_image_is_listed_for_the_release():
    images = RELEASE['env']['IMAGES'].split()
    for job in ('images', 'manifests'):
        assert RELEASE['jobs'][job]['strategy']['matrix']['image'] == images


def test_release_passes_its_commit_on_and_leaves_latest_alone(tmp_path):
    result, _ = _run_release_step(
        tmp_path, 'release', 'Create release', {}, VERSION='0.1.9', PRERELEASE='false', GH_REPO='bl0rb/weave',
    )
    assert result.returncode == 0, result.stderr
    args = json.loads(result.stdout)
    assert '--latest=false' in args
    assert args[args.index('--target') + 1] == COMMIT
    notes = (tmp_path / 'notes.md').read_text()
    assert all(f'ghcr.io/bl0rb/{image}:0.1.9' in notes for image in RELEASE['env']['IMAGES'].split())
