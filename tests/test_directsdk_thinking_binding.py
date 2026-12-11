"""Replayed signed thinking whose earlier conversation changed must be dropped, not sent stale or refused."""
import json
import logging
import sys

import pytest

import directsdk
from admission import Capture


@pytest.mark.parametrize('route', [
    'opus', 'claude-opus-5-5[1m]', 'sonnet', 'claude-sonnet-5-5', 'haiku', 'claude-haiku-5-5',
    'fable', 'claude-fable-5-1', 'claude-mythos-5-2', 'claude-opus-5', 'claude-sonnet-5', 'claude-opus-4-8',
])
def test_adaptive_thinking_drops_blocks_bound_to_a_changed_conversation(route):
    """Hermes compaction rewrites the history in front of kept turns, so their signed thinking no longer
    matches the conversation it was made in. With the setting unset, the API either sends that stale
    reasoning to the model or answers 400, and native's strip-and-retry for the 400 is refused by the
    one-request relay, so every later turn fails."""
    body = json.loads(directsdk.request_body({
        'model': route, 'messages': [{'role': 'user', 'content': 'go'}],
        'extra_body': {'reasoning': {'enabled': True, 'effort': 'medium'}}})[0])
    assert body['thinking']['block_binding'] == {'prefix_mismatch_behavior': 'drop_block'}, route


def test_no_binding_where_the_plugin_sets_no_adaptive_thinking():
    off = json.loads(directsdk.request_body({
        'model': 'claude-opus-5', 'messages': [{'role': 'user', 'content': 'go'}],
        'extra_body': {'reasoning': {'enabled': False}}})[0])
    assert off['thinking'] == {'type': 'disabled'}
    haiku_4_5 = json.loads(directsdk.request_body({
        'model': 'claude-haiku-4-5', 'messages': [{'role': 'user', 'content': 'go'}],
        'extra_body': {'reasoning': {'enabled': True, 'effort': 'medium'}}})[0])
    assert 'thinking' not in haiku_4_5


def sse(*events):
    return ''.join('event: %s\ndata: %s\n\n' % (event['type'], json.dumps(event)) for event in events).encode()


def message_start(**extra):
    return {'type': 'message_start', 'message': {
        'id': 'msg_1', 'type': 'message', 'role': 'assistant', 'model': 'claude-opus-5-5', 'content': [],
        'stop_reason': None, 'usage': {'input_tokens': 1, 'output_tokens': 0}, **extra}}


def test_relay_logs_thinking_the_api_dropped(caplog):
    capture = Capture()
    start = message_start(input_transformations=[
        {'type': 'thinking_dropped', 'path': 'messages.3.content.0', 'reason': 'prefix_binding_mismatch'},
        {'type': 'thinking_dropped', 'path': 'messages.5.content.0', 'reason': 'prefix_binding_mismatch'},
    ])
    with caplog.at_level(logging.INFO, logger='admission'):
        capture.feed(sse(start))
    dropped = [(r.levelname, r.getMessage()) for r in caplog.records if 'thinking' in r.getMessage()]
    assert dropped == [('INFO', 'API dropped 2 replayed thinking block(s): prefix_binding_mismatch x2')]
    assert capture.message == start['message']


def test_relay_is_quiet_when_nothing_was_dropped(caplog):
    capture = Capture()
    with caplog.at_level(logging.INFO, logger='admission'):
        capture.feed(sse(message_start(input_transformations=[])))
        capture.feed(sse(message_start()))
    assert not [r for r in caplog.records if 'thinking' in r.getMessage()]


BETA = 'thinking-binding-controls-2026-08-01'


def _spawn_env(profile, tmp_path, reasoning, **env):
    """The environment the native CLI receives for one turn on Opus 5.5."""
    from test_directsdk_telemetry import CAPTURE, FAKE, _base_env, _captured
    script = tmp_path / 'native.py'
    script.write_text(FAKE.replace('rows=[]', CAPTURE + 'rows=[]'))
    client = profile.create_client(command=[sys.executable, str(script)], env=_base_env(tmp_path, HOME=str(tmp_path), **env))
    try:
        client.create(model='claude-opus-5-5', messages=[{'role': 'user', 'content': 'go'}],
                      tools=[{'type': 'function', 'function': {'name': 'probe', 'description': 'TAIL',
                                                               'parameters': {'type': 'object', 'properties': {}}}}],
                      extra_body={'reasoning': reasoning})
    finally:
        client.close()
    (captured,) = _captured(tmp_path)
    return captured


def test_the_binding_field_travels_with_its_beta_header(profile, tmp_path):
    """The API refuses `thinking.adaptive.block_binding` ("Extra inputs are not permitted")
    unless the request carries the binding beta. Claude Code adds that beta only when it builds the
    thinking block itself, and the plugin always builds it, so only the shared proxy added it. A spawn
    that reaches Anthropic directly (a login on the host, no proxy) got a 400 on every turn."""
    env = _spawn_env(profile, tmp_path, {'enabled': True, 'effort': 'medium'})
    assert env['ANTHROPIC_BETAS'] == BETA


def test_the_binding_beta_keeps_betas_the_host_already_asks_for(profile, tmp_path):
    env = _spawn_env(profile, tmp_path, {'enabled': True, 'effort': 'medium'}, ANTHROPIC_BETAS='other-beta-2026-01-01')
    assert env['ANTHROPIC_BETAS'] == 'other-beta-2026-01-01,' + BETA


def test_no_binding_beta_when_thinking_is_off(profile, tmp_path):
    env = _spawn_env(profile, tmp_path, {'enabled': False})
    assert 'ANTHROPIC_BETAS' not in env
