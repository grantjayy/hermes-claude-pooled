"""Claude's notes to the user between tool calls reach the chat; its reasoning does not.

Opus 5.5, Sonnet 5.5, Fable 5 and later write most of those notes as ``thinking`` blocks. Hermes files thinking as
reasoning, so with reasoning hidden a long run said nothing between its first tool call and its last.
"""
import json
import os
from pathlib import Path

import pytest

from test_directsdk_thinking_binding import BETA as BINDING_BETA, _spawn_env
from test_directsdk_tool_stream import REQUEST, USAGE, upstream

UPDATES_BETA = 'thinking-display-updates-2026-08-18'
NOTE = 'Tokens in auth.py last an hour. Checking whether session.py refreshes them.'
FILLER = 'This part of the response was interrupted before it finished.'
OPUS = {**REQUEST, 'model': 'claude-opus-5-6', 'extra_body': {'reasoning': {'enabled': True, 'effort': 'high'}}}


def display(**settings):
    path = Path(os.environ['HERMES_HOME']) / 'config.yaml'
    path.write_text(json.dumps({'plugins': {'enabled': []}, 'display': settings}), encoding='utf-8')


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    folder = tmp_path / 'config-home'
    folder.mkdir()
    monkeypatch.setenv('HERMES_HOME', str(folder))


def thinking(text, signature):
    return {'type': 'thinking', 'thinking': text, 'signature': signature}


def call():
    return {'type': 'tool_use', 'id': 'toolu_1', 'name': 'mcp__hermes__read_file', 'input': {}}


def turn(stop, *blocks):
    events = [{'type': 'message_start', 'message': {'id': 'msg_1', 'role': 'assistant', 'content': [], 'usage': USAGE}}]
    for index, block in enumerate(blocks):
        empty = {**block, **{key: '' for key in ('text', 'thinking', 'signature') if key in block}}
        events.append({'type': 'content_block_start', 'index': index, 'content_block': empty})
        for key in ('text', 'thinking', 'signature'):
            if block.get(key):
                events.append({'type': 'content_block_delta', 'index': index, 'delta': {'type': key + '_delta', key: block[key]}})
        events.append({'type': 'content_block_stop', 'index': index})
    return [*events, {'type': 'message_delta', 'delta': {'stop_reason': stop}, 'usage': USAGE}, {'type': 'message_stop'}]


def run(tmp_path, *replies, request=OPUS):
    """The streamed chunks, the final message, and the request bodies the API received."""
    with upstream(tmp_path, *replies) as (client, bodies):
        chunks = list(client.create(**request, stream=True))
    return chunks, chunks[-1]._response.choices[0].message, bodies


def streamed(chunks, field='content'):
    return ''.join(getattr(c.choices[0].delta, field, None) or '' for c in chunks)


def test_a_note_is_shown_before_its_tool_call_and_replayed_unchanged(tmp_path):
    display(show_reasoning=False)
    blocks = thinking('', 'sig-reasoning'), thinking(NOTE, 'sig-note'), call()
    chunks, message, bodies = run(tmp_path, turn('tool_use', *blocks))
    assert bodies[0]['thinking']['display'] == 'updates'
    assert message.content == streamed(chunks) == NOTE
    assert not message.reasoning_content and not streamed(chunks, 'reasoning_content')
    shown = next(i for i, c in enumerate(chunks) if c.choices[0].delta.content)
    called = next(i for i, c in enumerate(chunks) if c.choices[0].delta.tool_calls)
    assert shown < called
    replayed = message.reasoning_details[0]['messages'][0]['content']
    assert [(b['thinking'], b['signature']) for b in replayed if b['type'] == 'thinking'] == [('', 'sig-reasoning'), (NOTE, 'sig-note')]


def test_a_note_next_to_text_is_its_own_paragraph(tmp_path):
    display(show_reasoning=False)
    chunks, message, _ = run(tmp_path, turn('tool_use', {'type': 'text', 'text': 'Found it.'}, thinking(NOTE, 'sig'), call()))
    assert message.content == streamed(chunks) == 'Found it.\n\n' + NOTE


def test_text_that_introduces_no_tool_call_is_not_a_note(tmp_path):
    """A reply cut short can end on a thinking block that holds the API's own filler."""
    display(show_reasoning=False)
    chunks, message, _ = run(tmp_path, turn('max_tokens', {'type': 'text', 'text': 'Partial.'}, thinking(FILLER, 'sig')))
    assert message.content == streamed(chunks) == 'Partial.'
    assert message.reasoning_content == FILLER


@pytest.mark.parametrize('settings', [
    {'show_reasoning': True}, {}, {'show_reasoning': False, 'show_commentary': False},
    {'show_reasoning': False, 'platforms': {'discord': {'show_reasoning': True}}},
], ids=['reasoning-shown', 'default', 'commentary-off', 'reasoning-shown-on-one-platform'])
def test_the_summary_stays_where_reasoning_is_shown_or_commentary_is_off(tmp_path, settings):
    display(**settings)
    chunks, message, bodies = run(tmp_path, turn('tool_use', thinking('Suspect the retry path.', 'a'), thinking(NOTE, 'b'), call()))
    assert bodies[0]['thinking']['display'] == 'summarized'
    assert message.content is None and not streamed(chunks)
    assert message.reasoning_content == streamed(chunks, 'reasoning_content') == 'Suspect the retry path.' + NOTE


@pytest.mark.parametrize('model, expected', [
    ('claude-opus-5-6[1m]', 'updates'), ('opus', 'updates'), ('claude-sonnet-5-6', 'updates'), ('claude-fable-5-2', 'updates'),
    ('claude-opus-5', 'summarized'), ('claude-haiku-5-5', 'summarized')])
def test_only_models_that_write_notes_as_thinking_are_asked(tmp_path, model, expected):
    display(show_reasoning=False)
    _, _, bodies = run(tmp_path, turn('end_turn', {'type': 'text', 'text': 'Done.'}), request={**OPUS, 'model': model})
    assert bodies[0]['thinking']['display'] == expected


@pytest.mark.parametrize('extra, effort', [({}, None), ({'reasoning': {'enabled': False}}, 'low'), ({'reasoning': {'effort': 'high'}}, 'high')],
                         ids=['unset', 'off', 'effort-only'])
def test_notes_are_shown_whatever_the_effort_setting(tmp_path, extra, effort):
    """These models cannot turn thinking off, so they write notes at every setting."""
    display(show_reasoning=False)
    chunks, message, bodies = run(tmp_path, turn('tool_use', thinking(NOTE, 'sig-note'), call()), request={**OPUS, 'extra_body': extra})
    assert bodies[0]['thinking']['display'] == 'updates'
    assert bodies[0].get('output_config', {}).get('effort') == effort
    assert message.content == streamed(chunks) == NOTE


def test_a_request_without_tools_is_unchanged(tmp_path):
    display(show_reasoning=False)
    request = {'model': 'claude-opus-5-6', 'messages': REQUEST['messages'], 'extra_body': {'reasoning': {'enabled': False}}}
    _, _, bodies = run(tmp_path, turn('end_turn', {'type': 'text', 'text': 'A title'}), request=request)
    assert 'thinking' not in bodies[0]


def test_the_updates_display_travels_with_its_beta(profile, tmp_path):
    """The API answers 400 to `updates` without the beta."""
    display(show_reasoning=False)
    env = _spawn_env(profile, tmp_path, {'enabled': True, 'effort': 'medium'})
    assert env['ANTHROPIC_BETAS'] == f'{BINDING_BETA},{UPDATES_BETA}'
