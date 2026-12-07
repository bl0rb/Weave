"""Contract v3 end to end against the shipped
reference flow docs/integrations/n8n-rag-openai.workflow.json: requests
produced by the real Runtime signer (`run_flow`) are checked by the flow's
own "Signatur prüfen" Code node, executed under Node.js with n8n's globals
stubbed. The replay check itself runs in the operator's n8n against a shared
Redis; here only its wiring and decision rule are checked. Atomicity across
real n8n workers is a live release gate, not proven by these local tests.
"""

import base64
import hashlib
import hmac
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from app.core.config import settings
from app.schemas.bot import BotConfig
from app.schemas.chat import ChatUser
from app.services.n8n_client import run_flow

_WORKFLOW = Path(__file__).resolve().parents[4] / 'docs' / 'integrations' / 'n8n-rag-openai.workflow.json'
_SECRET = 'unit-test-delegation-secret'
_WEBHOOK_SECRET = 'unit-test-n8n-webhook-secret'
_NODE = shutil.which('node')

_HARNESS = """
const fs = require('fs');
const input = JSON.parse(fs.readFileSync(0, 'utf8'));
const $env = { WEAVE_N8N_WEBHOOK_SECRET: input.secret };
const $input = { first: () => ({ json: { headers: input.headers } }) };
const ctx = { helpers: { getBinaryDataBuffer: async () => Buffer.from(input.body_b64, 'base64') } };
Date.now = () => input.now_ms;
(async function () {
%s
}).call(ctx).then(
  (items) => process.stdout.write(JSON.stringify(items[0].json)),
  (err) => process.stdout.write(JSON.stringify({ error: String(err.message) })),
);
"""


def _workflow() -> dict:
    return json.loads(_WORKFLOW.read_text(encoding='utf-8'))


def _node(name: str) -> dict:
    return next(n for n in _workflow()['nodes'] if n['name'] == name)


@pytest.fixture(autouse=True)
def _keys(monkeypatch):
    monkeypatch.setattr(settings, 'weave_delegation_secret', _SECRET)
    monkeypatch.setattr(settings, 'weave_n8n_webhook_secret', _WEBHOOK_SECRET)
    monkeypatch.setattr(settings, 'delegation_token_ttl_seconds', 300)
    monkeypatch.setattr(settings, 'tools_base_url', 'https://weave-tools.internal.example.com')


@pytest.fixture
def signed_request(monkeypatch) -> dict:
    """One real webhook request as Runtime sends it (bot `n8n-agent`, the
    reference flow's EXPECTED_BOT_ID)."""
    captured = {}

    class _Response:
        status_code = 200

        @staticmethod
        def json():
            return {'answer': 'ok'}

    def _fake_post(url, content=None, headers=None, timeout=None):
        captured.update(body=content, headers=dict(headers))
        return _Response()

    monkeypatch.setattr('app.services.n8n_client.httpx.post', _fake_post)
    bot = BotConfig.model_validate({
        'id': 'n8n-agent', 'name': 'n8n Agent', 'model': {'provider': 'n8n', 'model': 'flow'},
        'system_prompt': 'x', 'n8n': {'webhook_url': 'https://n8n.example.test/webhook/weave-rag-openai'},
    })
    run_flow(bot, 'Frage', [], ChatUser(id='u-1'), ['vertraege'])
    return captured


def _verify(tmp_path, headers: dict, body: bytes, *, now: int, secret: str = _WEBHOOK_SECRET) -> dict:
    if _NODE is None:
        pytest.fail('Node.js is required to run the reference flow verifier')
    script = tmp_path / 'verify.js'
    script.write_text(_HARNESS % _node('Signatur prüfen')['parameters']['jsCode'], encoding='utf-8')
    payload = {
        'secret': secret,
        'headers': {k.lower(): v for k, v in headers.items()},  # n8n lowercases header names
        'body_b64': base64.b64encode(body).decode(),
        'now_ms': now * 1000,
    }
    out = subprocess.run([_NODE, str(script)], input=json.dumps(payload), capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def _ts(request: dict) -> int:
    return int(request['headers']['X-Weave-Timestamp'])


def test_reference_flow_accepts_a_valid_runtime_request(tmp_path, signed_request):
    result = _verify(tmp_path, signed_request['headers'], signed_request['body'], now=_ts(signed_request))
    assert result['signature_valid'] is True
    assert result['valid_through'] == _ts(signed_request) + 60
    assert result['event_key'] == f"weave:n8n:event:{signed_request['headers']['X-Weave-Event-Id']}"
    assert result['delegation_token'] == json.loads(signed_request['body'])['delegation_token']


@pytest.mark.parametrize(
    'tamper',
    [
        pytest.param(lambda h, b: (h, b.replace(b'Frage', b'Frage!')), id='body'),
        pytest.param(lambda h, b: ({**h, 'X-Weave-Timestamp': str(int(h['X-Weave-Timestamp']) - 1)}, b), id='timestamp'),
        pytest.param(lambda h, b: ({**h, 'X-Weave-Event-Id': '0' * 32}, b), id='event id'),
        pytest.param(lambda h, b: ({**h, 'X-Weave-Bot-Id': 'other-bot'}, b), id='bot id'),
        pytest.param(lambda h, b: ({k: v for k, v in h.items() if k != 'X-Weave-Event-Id'}, b), id='missing event id'),
    ],
)
def test_reference_flow_rejects_a_manipulated_request(tmp_path, signed_request, tamper):
    headers, body = tamper(signed_request['headers'], signed_request['body'])
    assert _verify(tmp_path, headers, body, now=_ts(signed_request))['signature_valid'] is False


@pytest.mark.parametrize('offset, accepted', [(60, True), (-60, True), (61, False), (-61, False), (3600, False)])
def test_reference_flow_enforces_the_60_second_window(tmp_path, signed_request, offset, accepted):
    now = _ts(signed_request) + offset
    assert _verify(tmp_path, signed_request['headers'], signed_request['body'], now=now)['signature_valid'] is accepted


def test_reference_flow_rejects_the_old_signature_scheme_and_the_delegation_key(tmp_path, signed_request):
    headers, body = signed_request['headers'], signed_request['body']
    stage1 = hmac.new(_WEBHOOK_SECRET.encode(), body, hashlib.sha256).hexdigest()
    for old in ({'X-Weave-Signature': stage1}, {**headers, 'X-Weave-Signature': stage1}):
        assert _verify(tmp_path, old, body, now=_ts(signed_request))['signature_valid'] is False
    # A flow that (wrongly) holds the delegation key cannot verify Runtime.
    assert _verify(tmp_path, headers, body, now=_ts(signed_request), secret=_SECRET)['signature_valid'] is False


# --- replay check: wiring and decision rule ---------------------------------


def _reachable(connections: dict, start: str, skip: str) -> set[str]:
    seen, todo = set(), [start]
    while todo:
        name = todo.pop()
        if name in seen or name == skip:
            continue
        seen.add(name)
        for branch in connections.get(name, {}).get('main', []):
            todo.extend(edge['node'] for edge in branch)
    return seen


def test_every_paid_or_state_changing_step_runs_only_after_a_first_event_id_reservation():
    workflow = _workflow()
    connections = workflow['connections']
    out = lambda name: [[e['node'] for e in branch] for branch in connections[name]['main']]  # noqa: E731
    assert out('Weave-Runtime Webhook') == [['Signatur prüfen']]
    assert out('Signatur gültig?') == [['Event-ID einmalig reservieren'], ['401 Ungültige Anfrage']]
    assert out('Event-ID einmalig reservieren') == [['Event-ID neu?']]
    assert out('Event-ID neu?') == [['Anfrage übernehmen'], ['409 Wiederholung']]
    # Without the "first delivery" branch, no Tools call and no LLM call is reachable.
    reachable = _reachable(connections, 'Weave-Runtime Webhook', skip='Anfrage übernehmen')
    assert not reachable & {'Konfiguration', 'Weave-Tools: Suche', 'LLM: Chat Completion', 'Antwort an Weave'}


def test_replay_store_is_atomic_incr_kept_beyond_the_acceptance_window_and_fails_closed():
    store = _node('Event-ID einmalig reservieren')
    params = store['parameters']
    assert store['type'] == 'n8n-nodes-base.redis'
    assert params['operation'] == 'incr' and params['key'] == '={{ $json.event_key }}'
    max_skew = int(re.search(r'MAX_SKEW_SECONDS = (\d+);', _node('Signatur prüfen')['parameters']['jsCode']).group(1))
    assert max_skew == 60
    # An event ID stays recorded at least as long as any worker could still
    # accept its timestamp (window on both sides) -- with ample margin.
    assert params['expire'] is True and params['ttl'] >= 300 > 2 * max_skew
    # A store error stops the run: no continue-on-fail, no empty output.
    assert store.get('onError', 'stopWorkflow') == 'stopWorkflow'
    assert not store.get('continueOnFail') and not store.get('alwaysOutputData')
    condition = _node('Event-ID neu?')['parameters']['conditions']
    assert condition['options']['typeValidation'] == 'strict'
    [rule] = condition['conditions']
    # INCR returns 1 to exactly one caller per key (Redis runs commands one at
    # a time), so only the first of any number of concurrent deliveries passes.
    assert (rule['leftValue'], rule['operator']['operation'], rule['rightValue']) == (
        "={{ $json[$('Signatur prüfen').first().json.event_key] }}", 'equals', 1
    )



@pytest.mark.parametrize('delay, accepted', [(60, True), (61, False), (301, False)])
def test_handoff_rechecks_deadline_after_reservation(tmp_path, signed_request, delay, accepted):
    ts = _ts(signed_request)
    request = _verify(tmp_path, signed_request['headers'], signed_request['body'], now=ts)
    script = """
const request = JSON.parse(require('fs').readFileSync(0, 'utf8'));
const $ = () => ({ first: () => ({ json: request }) });
Date.now = () => %d;
function handoff() { %s }
try { process.stdout.write(JSON.stringify(handoff())); }
catch (error) { process.stdout.write(JSON.stringify({ error: error.message })); }
""" % ((ts + delay) * 1000, _node('Anfrage übernehmen')['parameters']['jsCode'])
    run = subprocess.run([_NODE, '-e', script], input=json.dumps(request), capture_output=True,
                         text=True, check=True, timeout=30)
    result = json.loads(run.stdout)
    if accepted:
        assert result == [{'json': request}]
    else:
        assert result == {'error': 'Zeitfenster bei der Event-ID-Reservierung abgelaufen'}
