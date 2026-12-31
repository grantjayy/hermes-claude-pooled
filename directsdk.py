"""Request-scoped Claude Code transport with host-owned HTTP admission."""
from __future__ import annotations

import asyncio
import atexit
import base64
import binascii
import copy
from collections import OrderedDict
from contextlib import suppress
import hashlib
import inspect
import json
import logging
import math
import os
from pathlib import Path
import queue
import re
import selectors
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import weakref
from types import SimpleNamespace

try:
    from . import concurrency
    from .cli_facts import npm_modules
    from .cli_update import update_hint
    from .model_catalog import accepts_thinking_disable, names_foreign_model, native_model, supported_effort, supports_adaptive_thinking, writes_progress_updates
    from .process_tree import kill_process_tree, own_process_group, unreaped
    from .directsdk_setup import (
        CONSOLE_KEY_HINT, ClaudeCodeLoggedOut, INSTALL_HINT, PROXY_AUTH_HINT, installed_facts, logged_out_message, _MIN_CLAUDE_VERSION, missing_hint, _resolve as resolve_claude,
        apply_config_dir, apply_login, apply_pool_login, is_console_api_key, pool_login,
        apply_traffic_policy, check_extra_usage, drop_api_credentials, egress_env, login_confirmed_signed_in, max_concurrent, observe_rate_limit,
        pool_has_another_login, proxy_routing, reap_orphaned_refresh_lock, refresh_in_flight, relay, resolve_upstream, scrub_hermes_internal_env, Upstream,
        wait_out_refresh, wants_progress_updates)
except ImportError:
    import concurrency
    from cli_facts import npm_modules
    from cli_update import update_hint
    from model_catalog import accepts_thinking_disable, names_foreign_model, native_model, supported_effort, supports_adaptive_thinking, writes_progress_updates
    from process_tree import kill_process_tree, own_process_group, unreaped
    from directsdk_setup import (
        CONSOLE_KEY_HINT, ClaudeCodeLoggedOut, INSTALL_HINT, PROXY_AUTH_HINT, installed_facts, logged_out_message, _MIN_CLAUDE_VERSION, missing_hint, _resolve as resolve_claude,
        apply_config_dir, apply_login, apply_pool_login, is_console_api_key, pool_login,
        apply_traffic_policy, check_extra_usage, drop_api_credentials, egress_env, login_confirmed_signed_in, max_concurrent, observe_rate_limit,
        pool_has_another_login, proxy_routing, reap_orphaned_refresh_lock, refresh_in_flight, relay, resolve_upstream, scrub_hermes_internal_env, Upstream,
        wait_out_refresh, wants_progress_updates)


logger = logging.getLogger(__name__)

# Read at import and written next to each request's tools.json: Hermes imports this module from a frozen copy in
# the temp directory, and a temp cleaner can remove that copy while the process runs (hermes-agent#156493).
INERT_MCP = Path(__file__).with_name('inert_mcp.py').read_text(encoding='utf-8')


# Hermes picks retry vs fallback from an error's status_code (main loop and auxiliary ladder alike).
class ClaudeCodeMissing(RuntimeError):
    """The official Claude Code CLI this transport drives is not installed (or not on PATH)."""
    status_code = 503


def _request_id(value):
    """Only a bounded opaque ID may enter diagnostics, never arbitrary header contents."""
    return value if isinstance(value, str) and re.fullmatch(r'req_[A-Za-z0-9_-]{1,124}', value) else None


CACHE_WRITE_TIERS = ('ephemeral_5m_input_tokens', 'ephemeral_1h_input_tokens')
THINKING_BINDING_BETA = 'thinking-binding-controls-2026-08-01'
PROGRESS_UPDATES_BETA = 'thinking-display-updates-2026-08-18'


def cache_write_tiers(usage):
    """The API's split of a request's cache writes by tier (``usage.cache_creation``), its two counts only.

    A counter native did not report, or reported as anything but a count, stays absent: unknown, never 0.
    """
    creation = usage.get('cache_creation')
    if not isinstance(creation, dict):
        return {}
    return {key: n for key in CACHE_WRITE_TIERS if type(n := creation.get(key)) is int and n >= 0}


# Anthropic's 400 when a model needs a newer Claude Code than the one that sent the request.
CLI_TOO_OLD = re.compile(r'version\s+\S+\s+or\s+(?:newer|later|higher)\s+is\s+required'
                         r'|claude code\b.{0,80}\bdoes not support this model', re.IGNORECASE)
CLI_TOO_OLD_HINT = 'This model needs a newer Claude Code: run `%s`, then send your message again.'


class ClaudeAPIError(RuntimeError):
    """A failed upstream or native-answered request; status_code is None when there is no HTTP equivalent."""

    def __init__(self, message, status_code=None, *, request_id=None, resets_at=None, plan_window=None, cli=None):
        if status_code == 400 and CLI_TOO_OLD.search(message):
            message = CLI_TOO_OLD_HINT % update_hint(cli) + ' ' + message
        request_id = _request_id(request_id)
        if request_id:
            message += f' (request_id={request_id})'
        super().__init__(message)
        self.status_code = status_code
        self.request_id = request_id
        # Core reads a limit's reopening (epoch seconds) from body['resets_at']; native's own text names a
        # clock time (`resets 3:45pm`) that core cannot parse.
        self.body = {'resets_at': resets_at} if resets_at else None
        # The rejected window's own headers, where Hermes reads every provider's: a spent plan window moves a pooled
        # login on this first 429 (retrying the used-up login only repeats the answer). No other header rides along.
        if plan_window:
            self.response = SimpleNamespace(status_code=status_code, headers=dict(plan_window), text='',
                                            json=lambda: {})


# The relay records a transport failure as an exception class name (``UpstreamIdle``,
# ``ConnectionResetError``). Core's classifier reads the message, not this plugin's types, so a
# status-less wrapper used to reach it as an unclassifiable error: no same-provider retry, no
# fallback, and no compression network-failure guard (#396). Name the failure with wording core
# already matches, keeping the original label for reports. Mid-stream failures use core's
# premature-close wording, never its server-disconnect wording: on a large session with a
# non-reasoning model core reads a disconnect as a probable context overflow and compresses.
_TRANSPORT_PHRASES = {
    "UpstreamIdle": "response ended prematurely",
    "ConnectionResetError": "connection reset",
    "ConnectionAbortedError": "connection reset",
    "RemoteDisconnected": "connection reset",  # hung up without answering
    "BrokenPipeError": "connection reset",
    "RemoteProtocolError": "response ended prematurely",
    "LocalProtocolError": "response ended prematurely",
    "IncompleteRead": "response ended prematurely",
    "ConnectionRefusedError": "connection refused",
    # A plain OSError carries its network errno in the label (admission.failure_label), and a failed name
    # lookup is socket.gaierror: connect failures, never a disconnect (#549).
    "ENETUNREACH": "network is unreachable",
    "ENETDOWN": "network is unreachable",
    "EHOSTUNREACH": "no route to host",
    "EHOSTDOWN": "no route to host",
    "ENETRESET": "connection reset",
    "gaierror": "getaddrinfo failed",
    "SSLError": "connection reset",
    "SSLEOFError": "connection reset",
    "SSLZeroReturnError": "connection reset",
    "TimeoutError": "timed out",
    "socket.timeout": "timed out",
}


def transport_phrase(failure):
    """Canonical transport wording for a relay failure label, or "" when it names no transport."""
    if not isinstance(failure, str) or not failure:
        return ""
    return _TRANSPORT_PHRASES.get(failure.rsplit(".", 1)[-1], "")


class RequestRejected(ValueError):
    """A request this transport cannot serve, refused before Claude Code starts: the same input fails every time."""


class ClaudeModelNotFound(RequestRejected):
    """Another vendor's model id (`gpt-5.1`, `gemini-3-pro`), refused before Claude Code starts.

    Native has no route for it: it would spawn and send the turn upstream only for Anthropic's 404, which core
    reads as an unknown, retryable error. The profile classifies this type as `model_not_found`.
    """
    status_code = 404

    def __init__(self, model):
        super().__init__(f'Model not found for provider claude-subscription-directsdk-experimental: {model!r} '
                         'is not a Claude model')


# Native's own error codes for errors it answers without a relayed upstream status.
NATIVE_ERROR_STATUS = {
    'rate_limit': 429,  # plan/session limit ("You've hit your session limit")
    'billing_error': 402,
    'authentication_failed': 401,
    'overloaded': 529,
    'server_error': 503,  # native's code for capacity, 5xx and OAuth-refresh races: transient
}

# An error Anthropic sends inside a 200 stream, by the status it gives the same error before the headers.
STREAM_ERROR_STATUS = {'rate_limit_error': 429, 'overloaded_error': 529, 'api_error': 500, 'timeout_error': 504}


CARRIER = 'claude-subscription-directsdk-experimental.native_assistant'
PREFIX = 'mcp__hermes__'
logger = logging.getLogger(__name__)


class Object(SimpleNamespace):
    def model_dump(self, **_):
        def unpack(v):
            if isinstance(v, Object):
                return {k: unpack(x) for k, x in vars(v).items()}
            if isinstance(v, list):
                return [unpack(x) for x in v]
            return copy.deepcopy(v)
        return unpack(self)


def obj(value):
    if isinstance(value, dict):
        return Object(**{k: copy.deepcopy(v) if k in ('reasoning_details', 'native_usage') else obj(v) for k, v in value.items()})
    if isinstance(value, list):
        return [obj(v) for v in value]
    return value


_UNPARSED_ARGUMENTS_CAP = 2000


def _parse_tool_arguments(args):
    """Parse tool_calls[].function.arguments; degrade malformed JSON into a bounded dict so history stays sendable."""
    if not isinstance(args, str):
        return args
    try:
        parsed = json.loads(args)
    except ValueError as err:
        logger.warning('Malformed JSON in assistant tool_calls arguments (%s); preserving bounded raw text', err)
        return {'_unparsed_arguments': args[:_UNPARSED_ARGUMENTS_CAP]}
    if not isinstance(parsed, dict):
        # A tool_use input must be an object: a list or scalar would 400 every retry of the same history.
        logger.warning('Assistant tool_calls arguments are JSON %s, not an object; preserving bounded raw text',
                       type(parsed).__name__)
        return {'_unparsed_arguments': args[:_UNPARSED_ARGUMENTS_CAP]}
    return parsed


def projection(message):
    calls = []
    for tc in message.get('tool_calls') or []:
        f = tc['function']
        calls.append({'id': tc['id'], 'name': f['name'],
                      'input': _parse_tool_arguments(f['arguments'])})
    return {'content': (message.get('content') or '').strip(), 'tool_calls': calls}


_ANTHROPIC_IMAGE_MEDIA_TYPES = frozenset({'image/jpeg', 'image/png', 'image/gif', 'image/webp'})
_DATA_BASE64_URL_RE = re.compile(r'^data:([^,]*?);base64,(.*)$', re.IGNORECASE | re.DOTALL)
_IMAGE_MAGIC = (
    (((0, b'\x89PNG\r\n\x1a\n'),), 'image/png'),
    (((0, b'\xff\xd8\xff'),), 'image/jpeg'),
    (((0, b'GIF87a'),), 'image/gif'),
    (((0, b'GIF89a'),), 'image/gif'),
    (((0, b'RIFF'), (8, b'WEBP')), 'image/webp'),
    (((0, b'BM'),), 'image/bmp'),
    (((0, b'II*\x00'),), 'image/tiff'),
    (((0, b'MM\x00*'),), 'image/tiff'),
    (((0, b'\x00\x00\x01\x00'),), 'image/x-icon'),
)
_AVIF_BRANDS = frozenset({b'avif', b'avis', b'av01'})
_HEIC_BRANDS = frozenset({b'heic', b'heix', b'hevc', b'hevx', b'mif1', b'msf1', b'heim', b'heis'})


def _decode_base64_prefix(data):
    """Decode only the leading bytes needed for magic-byte sniffing; None if empty or invalid."""
    if not isinstance(data, str):
        return None
    stripped = data.lstrip()
    sliced = len(stripped) > 1024
    head = ''.join(stripped[:1024].split())
    if sliced:
        head = head[:(min(len(head), 768) // 4) * 4]
    if not head:
        return None
    try:
        return base64.b64decode(head, validate=True)
    except (binascii.Error, ValueError):
        return None


def _sniff_image_media_type(raw):
    """Detect image MIME from magic bytes; None when unrecognised."""
    if not raw:
        return None
    for conditions, mime in _IMAGE_MAGIC:
        if all(raw[off:off + len(sig)] == sig for off, sig in conditions):
            return mime
    if len(raw) >= 12 and raw[4:8] == b'ftyp':
        box_size = int.from_bytes(raw[:4], 'big')
        limit = 16 if box_size < 16 else min(box_size, len(raw))
        brands = {raw[8:12]} | {raw[i:i + 4] for i in range(16, limit - 3, 4)}
        if brands & _AVIF_BRANDS:
            return 'image/avif'
        if brands & _HEIC_BRANDS:
            return 'image/heic'
    head = raw[:512].lstrip(b'\xef\xbb\xbf \t\r\n').lower()
    if head.startswith((b'<?xml', b'<svg')) and b'<svg' in head:
        return 'image/svg+xml'
    return None


def _normalize_declared_media_type(media):
    if not isinstance(media, str):
        return ''
    cleaned = media.split(';', 1)[0].strip().lower()
    return 'image/jpeg' if cleaned == 'image/jpg' else cleaned


def _normalize_base64_image(media, data, *, template=None):
    """Match base64 image media_type to actual bytes, or degrade unsendable images to a text hint
    so one mislabeled/unsupported image in history does not hard-400 every later turn."""
    declared = _normalize_declared_media_type(media)
    raw = _decode_base64_prefix(data)
    if raw is None:
        hint = {'type': 'text', 'text': '[Image not attached: invalid base64 image data.]'}
        if template and 'cache_control' in template:
            hint['cache_control'] = copy.deepcopy(template['cache_control'])
        return hint
    effective = _sniff_image_media_type(raw) or declared
    if effective not in _ANTHROPIC_IMAGE_MEDIA_TYPES:
        hint = {'type': 'text', 'text': f'[Image not attached: unsupported image format ({effective or "unknown"}).]'}
        if template and 'cache_control' in template:
            hint['cache_control'] = copy.deepcopy(template['cache_control'])
        return hint
    if template is not None:
        out = copy.deepcopy(template)
        out['source']['media_type'] = effective
        return out
    return {'type': 'image', 'source': {'type': 'base64', 'media_type': effective, 'data': data}}


def content_blocks(content):
    if content is None:
        return []
    if isinstance(content, str):
        return [{'type': 'text', 'text': content}] if content else []
    result = []
    for block in content:
        kind = block.get('type')
        if kind == 'text':
            result.append(copy.deepcopy(block))
        elif kind == 'image_url':
            url = block['image_url']['url']
            if not isinstance(url, str):
                # A malformed value must take the plugin's rejection path, not raise a raw
                # TypeError/AttributeError/KeyError out of the URL prefix check below.
                raise RequestRejected('Only base64 data image_url inputs are supported')
            if url[:8].lower().startswith(('http://', 'https://')):
                # Native routing passes remote URLs through; the transport never fetches. A hint
                # keeps the turn alive where an error would fail every retry of the same history.
                result.append({'type': 'text', 'text': f'[Image not attached: remote URL {url}. '
                               'Call vision_analyze with this URL to see it.]'})
                continue
            match = _DATA_BASE64_URL_RE.match(url)
            if not match:
                raise RequestRejected('Only base64 data image_url inputs are supported')
            result.append(_normalize_base64_image(match.group(1), match.group(2)))
        elif kind == 'image':
            source = block.get('source')
            if isinstance(source, dict) and source.get('type') == 'base64':
                result.append(_normalize_base64_image(source.get('media_type'), source.get('data'), template=block))
            else:
                result.append(copy.deepcopy(block))
        elif kind == 'tool_result':
            copied = copy.deepcopy(block)
            if isinstance(copied.get('content'), list):
                # Native tool results also allow search_result and tool_reference, which
                # aren't top-level inputs. Only apply the image conversion to images.
                for i, part in enumerate(copied['content']):
                    if isinstance(part, dict) and part.get('type') in ('image', 'image_url'):
                        copied['content'][i] = content_blocks([part])[0]
            result.append(copied)
        elif kind == 'document':
            result.append(copy.deepcopy(block))
        else:
            raise RequestRejected(f'Unsupported content block: {kind}')
    return result


def conversation_session_id(system, frames):
    """A native session id that stays the same for every request of one conversation.

    Derived from what the conversation starts with (the system prompt and the first frame), which every
    request replays unchanged until compaction rewrites the history (a cache boundary anyway)."""
    first = frames[0]['message'] if frames else None
    digest = hashlib.sha256(json.dumps([system, first], sort_keys=True, ensure_ascii=False).encode('utf-8')).digest()
    return str(uuid.UUID(bytes=digest[:16], version=4))


def _normalize_history_tool_ids(frames):
    """Map foreign IDs only on the outgoing wire; keep calls/results paired.

    Anthropic rejects IDs containing e.g. ':' from another provider's history.
    Preserve valid native IDs (and signed replay blocks), reserve them before
    assigning deterministic foreign IDs, and avoid collisions in this request.
    Never rewrite the source history, tool arguments, or result bodies.
    """
    references = []
    for frame in frames:
        for block in frame['message']['content']:
            field = {'tool_use': 'id', 'tool_result': 'tool_use_id'}.get(block.get('type'))
            if field is None:
                continue
            tool_id = block.get(field)
            if not isinstance(tool_id, str) or not tool_id:
                raise RequestRejected('Tool call/result IDs must be nonempty strings')
            references.append((block, field, tool_id))
    original_ids = {tool_id for _, _, tool_id in references}
    used = {tool_id for tool_id in original_ids if re.fullmatch(r'[a-zA-Z0-9_-]+', tool_id)}
    mapping = {}
    for tool_id in sorted(original_ids - used):
        base = 'toolu_hermes_' + hashlib.sha256(tool_id.encode('utf-8')).hexdigest()[:32]
        candidate, suffix = base, 0
        while candidate in used:
            suffix += 1
            candidate = f'{base}_{suffix}'
        mapping[tool_id] = candidate
        used.add(candidate)
    for block, field, tool_id in references:
        if tool_id in mapping:
            block[field] = mapping[tool_id]


# `execute_code` answers with a JSON object. Hermes stores and shows that object, but Claude needs only what the script
# printed: escaping every line break and quote cost 4-9% more tokens on real results.
SCRIPT_TOOL = 'execute_code'
SCRIPT_STATUS = f'[{SCRIPT_TOOL} {{'
_SCRIPT_BOOKKEEPING = ('tool_calls_made', 'duration_seconds', 'stdout_bytes_captured', 'stdout_bytes_total', 'stdout_bytes_omitted')
_SCRIPT_SUCCESS = {'status': 'success', 'exit_code': 0, 'stdout_truncated': False}
_KERNEL_BOOKKEEPING = ('mode', 'remote', 'reused', 'execution_count')


def script_text(content):
    """A stored `execute_code` result as Claude reads it: the printed text, then one status line if anything but plain
    success is left to say. Fields this function does not know are kept in that line.

    A pure function of the stored text: the whole history is converted again on every request, and any other answer
    for the same result would miss the prompt cache. Text that is not a result object (a saved oversized result, a
    result with a host note appended) stays as stored. So does a result whose output contains the status mark: plain
    text has no escaping, and Claude could not tell a printed status line from the real one."""
    if not isinstance(content, str):
        return content
    try:
        result = json.loads(content)
    except ValueError:
        return content
    if not isinstance(result, dict) or not isinstance(result.get('output'), str) or SCRIPT_STATUS in result['output']:
        return content
    output = result.pop('output')
    if isinstance(result.get('kernel'), dict):
        result['kernel'] = {k: v for k, v in result['kernel'].items() if v and k not in _KERNEL_BOOKKEEPING}
        if not result['kernel']:
            del result['kernel']
    status = {k: v for k, v in result.items()
              if k not in _SCRIPT_BOOKKEEPING and not (k in _SCRIPT_SUCCESS and v == _SCRIPT_SUCCESS[k])}
    if not status:
        return output
    if output and not output.endswith('\n'):
        output += '\n'
    return f'{output}[{SCRIPT_TOOL} {json.dumps(status, ensure_ascii=False)}]'


def prepare_history(messages, names=None):
    system, frames = [], []
    # Latest call by ID: other providers' histories reuse IDs such as call_1 in every turn.
    called = {}
    for message in messages:
        role = message.get('role')
        if role in ('system', 'developer'):
            if frames:
                raise RequestRejected('System/developer messages must precede conversation history')
            if not isinstance(message.get('content'), str):
                raise RequestRejected('System content must be text')
            system.append(message['content'])
            continue
        if role == 'assistant':
            called.update((call['id'], call['function']['name']) for call in message.get('tool_calls') or [])
            details = message.get('reasoning_details') or []
            carriers = [d for d in details if isinstance(d, dict) and d.get('type') == CARRIER]
            if carriers:
                if len(carriers) != 1 or carriers[0].get('version') != 1:
                    raise RequestRejected('Unsupported native assistant carrier version')
                carrier = carriers[0]
                expected = {**carrier['projection'], 'content': carrier['projection']['content'].strip()}
                if projection(message) == expected:
                    for native in carrier['messages']:
                        native = copy.deepcopy(native)
                        # Native sizes its local "Prompt is too long" gate from the newest assistant
                        # message's `usage`. A replayed frame keeps the usage of the request that made it,
                        # so after Hermes compresses the history it still reports the old size and native
                        # refuses locally without sending (#92). `usage` is local metadata, never on the wire.
                        native.pop('usage', None)
                        frames.append({'type': 'assistant', 'message': native})
                    continue
                # Host compaction/hooks own visible history. Never restore stale
                # pre-edit blocks or attach their signatures to rewritten content.
            blocks = content_blocks(message.get('content'))
            for call in projection(message)['tool_calls']:
                # Inverse of the result mapping: a call outside the inventory (#39) replays as the model named it.
                name = call['name']
                if names is None or name in names:
                    name = PREFIX + (names.get(name, name) if isinstance(names, dict) else name)
                blocks.append({'type': 'tool_use', 'id': call['id'], 'name': name, 'input': call['input']})
        elif role == 'tool':
            role = 'user'
            content = message.get('content')
            if called.get(message['tool_call_id']) == SCRIPT_TOOL:
                content = script_text(content)
            blocks = [{'type': 'tool_result', 'tool_use_id': message['tool_call_id'],
                       'content': content if isinstance(content, str) else content_blocks(content)}]
            if message.get('is_error') is not None:
                blocks[0]['is_error'] = bool(message['is_error'])
        elif role == 'user':
            blocks = content_blocks(message.get('content'))
        else:
            raise RequestRejected(f'Unsupported message role: {role}')
        if frames and frames[-1]['type'] == role and role == 'user':
            frames[-1]['message']['content'].extend(blocks)
        else:
            frames.append({'type': role, 'message': {'role': role, 'content': blocks}})
    if not frames or frames[-1]['type'] != 'user' or not frames[-1]['message']['content']:
        raise RequestRejected('History must end in a nonempty user/tool-result message; assistant prefill is unsupported')
    _normalize_history_tool_ids(frames)
    return '\n\n'.join(system), frames


_BANNED_TOP_LEVEL = ('oneOf', 'allOf', 'anyOf')


def normalize_input_schema(schema):
    """Anthropic's validator hard-400s on top-level oneOf/allOf/anyOf and on the null branch of
    nullable unions. The host normalizes both in ``agent.anthropic_message_convert``, but only for
    ``api_mode='messages'``; this transport is ``chat_completions``, so mirror it here. The
    combinators are advisory (handlers re-validate their arguments); nested unions stay untouched."""
    from tools.schema_sanitizer import strip_nullable_unions
    normalized = strip_nullable_unions(schema, keep_nullable_hint=False)
    if any(key in normalized for key in _BANNED_TOP_LEVEL):
        normalized = {k: v for k, v in normalized.items() if k not in _BANNED_TOP_LEVEL}
        normalized.setdefault('type', 'object')
    if normalized.get('type') == 'object' and not isinstance(normalized.get('properties'), dict):
        normalized = {**normalized, 'properties': {}}
    return normalized


# Native structured output (`output_config.format`) 400s on these keywords (live-probed): numeric
# bounds on integer/number, size bounds on object, array bounds other than `minItems` 0/1, and an
# `enum` beside a `type` list (a nullable enum, whose members are checked against the whole list).
# The reply is validated against the caller's full schema by Hermes (agent/plugin_llm.py), so
# dropping them from the wire keeps them enforced, and the enum or the remaining keywords still
# steer the model. Without this, core retries the request without a schema and every structured
# call is paid twice.
_NUMERIC_BOUNDS = ('minimum', 'maximum', 'exclusiveMinimum', 'exclusiveMaximum', 'multipleOf')
_UNSUPPORTED_FORMAT_KEYS = {
    'integer': _NUMERIC_BOUNDS,
    'number': _NUMERIC_BOUNDS,
    'array': ('maxItems', 'uniqueItems'),
    'object': ('minProperties', 'maxProperties'),
}


def native_format_schema(node):
    """A copy of a JSON Schema without the keywords native structured output rejects."""
    if isinstance(node, list):
        return [native_format_schema(item) for item in node]
    if not isinstance(node, dict):
        return node
    declared = node.get('type')
    kinds = declared if isinstance(declared, list) else [declared]
    dropped = {key for kind in kinds if isinstance(kind, str) for key in _UNSUPPORTED_FORMAT_KEYS.get(kind, ())}
    if isinstance(declared, list) and 'enum' in node:
        dropped.add('type')
    out = {key: native_format_schema(value) for key, value in node.items() if key not in dropped}
    # Native takes `minItems` 0 or 1 only; 1 is the nearest constraint it accepts (validation keeps the real one).
    if 'array' in kinds and isinstance(out.get('minItems'), int) and out['minItems'] > 1:
        out['minItems'] = 1
    return out


def request_body(kwargs, facts=None):
    """``facts``: the installed Claude Code's model facts (cli_facts), which decide the thinking policy for the
    models it answered for."""
    allowed = {'model', 'messages', 'tools', 'stream', 'stream_options', 'max_tokens', 'max_completion_tokens',
               'temperature', 'top_p', 'stop', 'extra_body', 'extra_headers', 'timeout', 'tool_choice', 'parallel_tool_calls', 'n', 'response_format',
               'hermes_auxiliary', 'hermes_cache_ttl'}
    unknown = set(kwargs) - allowed
    if unknown:
        raise RequestRejected('Unsupported request parameters: ' + ', '.join(sorted(unknown)))
    # Hermes Relay attaches host tracing to chat-completions clients. Keep it host-local:
    # never project it into generation fields or override the official CLI's identity.
    headers = kwargs.get('extra_headers')
    if headers is not None and (not isinstance(headers, dict) or any(
            not isinstance(key, str) or key.lower() != 'traceparent' or not isinstance(value, str)
            for key, value in headers.items())):
        raise RequestRejected('extra_headers supports host traceparent metadata only')
    if kwargs.get('n', 1) != 1 or kwargs.get('tool_choice', 'auto') not in ('auto', None):
        raise RequestRejected('Only n=1 and tool_choice=auto are supported')
    if kwargs.get('parallel_tool_calls') is False:
        raise RequestRejected('parallel_tool_calls=False is unsupported')
    if kwargs.get('stream_options') not in (None, {}, {'include_usage': True}, {'include_usage': False}):
        raise RequestRejected('Unsupported stream_options')
    extra = kwargs.get('extra_body')
    if extra is None:
        extra = {}
    if not isinstance(extra, dict):
        raise RequestRejected('extra_body must be an object')
    unknown_extra = set(extra) - {'max_tokens', 'temperature', 'top_p', 'stop_sequences', 'reasoning', 'response_format'}
    if unknown_extra:
        raise RequestRejected('Unsupported extra_body fields: ' + ', '.join(sorted(unknown_extra)))
    body = copy.deepcopy(extra)
    # `updates` leaves the reasoning empty and fills only Claude's notes to the user before a tool call; `summarized`
    # fills both, with nothing to tell them apart, so the notes stay hidden as reasoning.
    updates = bool(kwargs.get('tools')) and writes_progress_updates(kwargs.get('model'), facts) and wants_progress_updates()
    adaptive = {'type': 'adaptive', 'display': 'updates' if updates else 'summarized',
                'block_binding': {'prefix_mismatch_behavior': 'drop_block'}}
    reasoning = body.pop('reasoning', None)
    if reasoning is not None:
        if not isinstance(reasoning, dict) or set(reasoning) - {'enabled', 'effort'}:
            raise RequestRejected('reasoning supports enabled and effort only')
        if 'enabled' in reasoning and type(reasoning['enabled']) is not bool:
            raise RequestRejected('reasoning.enabled must be boolean')
        from agent.reasoning_effort import clamp_effort
        effort = clamp_effort(reasoning.get('effort'), ('none', 'low', 'medium', 'high', 'xhigh', 'max'))
        if effort not in (None, 'none', 'low', 'medium', 'high', 'xhigh', 'max'):
            raise RequestRejected('Unsupported native reasoning effort')
        if reasoning.get('enabled') is False or effort == 'none':
            if accepts_thinking_disable(kwargs.get('model'), facts):
                body['thinking'] = {'type': 'disabled'}
                # Native clear-thinking context edits are invalid when thinking is disabled.
                body['context_management'] = {'edits': []}
            else:
                # The disable is impossible here, and with no effort native thinks at its default
                # (hundreds to ~1k reasoning tokens on a short structured answer, 2x the latency).
                # The lowest effort is the nearest "off": it reaches --effort below.
                body['output_config'] = {'effort': supported_effort(kwargs.get('model'), 'low', facts)}
        else:
            # Routes without adaptive thinking (Haiku 4.5) 400 on the block; their own
            # default thinking plus the effort signal below stand in for it.
            if reasoning.get('enabled') is True and supports_adaptive_thinking(kwargs.get('model'), facts):
                # 4.7+ defaults thinking.display to "omitted" (empty thinking + signature only),
                # which leaves Hermes' reasoning panel blank. Mirror core's anthropic_adapter.
                # Signed thinking is bound to the system prompt, tools and messages before it
                # (preserved thinking: Opus/Sonnet/Haiku 5.5, Fable, Mythos 5.2). Hermes compaction
                # rewrites that prefix for the turns it keeps. Unset, the API either sends
                # the stale reasoning to the model or answers 400, and native's strip-and-retry for
                # that 400 is refused by the one-request admission, so every later turn fails.
                # `drop_block` drops just the bound blocks. The spawn adds its beta (THINKING_BINDING_BETA);
                # older adaptive routes (Opus 5, Sonnet 5) accept the field and never bind.
                body['thinking'] = adaptive
            if effort:
                body['output_config'] = {'effort': supported_effort(kwargs.get('model'), effort, facts)}
    if updates:
        # These models think with no effort set, or with reasoning off, and write their notes then too.
        body.setdefault('thinking', adaptive)
    # Pop the extra_body contract first, then prefer an explicit non-None response_format.
    # kwargs.get('response_format', body.pop(...)) evaluated the default eagerly and dropped
    # the schema when a caller passed response_format=None (a common SDK default).
    extra_response_format = body.pop('response_format', None)
    response_format = kwargs.get('response_format') or extra_response_format
    if response_format and response_format.get('type') != 'text':
        if response_format.get('type') != 'json_schema':
            raise RequestRejected('Only json_schema structured output is supported')
        schema = response_format.get('json_schema', {}).get('schema')
        if not isinstance(schema, dict):
            raise RequestRejected('response_format requires a JSON Schema object')
        body.setdefault('output_config', {})['format'] = {'type': 'json_schema', 'schema': native_format_schema(schema)}
    for key in ('max_tokens', 'temperature', 'top_p'):
        if kwargs.get(key) is not None:
            body[key] = kwargs[key]
    if kwargs.get('max_completion_tokens') is not None:
        if 'max_tokens' in body:
            raise RequestRejected('Specify only one output-token limit')
        body['max_tokens'] = kwargs['max_completion_tokens']
    if kwargs.get('stop') is not None:
        stop = kwargs['stop']
        body['stop_sequences'] = [stop] if isinstance(stop, str) else stop
    for key in ('temperature', 'top_p'):
        if key in body and (isinstance(body[key], bool) or not isinstance(body[key], (int, float)) or not math.isfinite(body[key]) or not 0 <= body[key] <= 1):
            raise RequestRejected(f'{key} must be finite and between zero and one')
        # Subscription models reject sampling controls, including Hermes' title
        # generator default. Match the host's sampling-forbidden model behavior.
        body.pop(key, None)
    if 'max_tokens' in body and (type(body['max_tokens']) is not int or body['max_tokens'] < 1):
        raise RequestRejected('max_tokens must be a positive integer')
    if 'stop_sequences' in body and (not isinstance(body['stop_sequences'], list) or not all(isinstance(x, str) and x for x in body['stop_sequences'])):
        raise RequestRejected('stop_sequences must be a list of nonempty strings')
    manifest, tools, names = [], [], {}
    native_names = {}
    for tool in kwargs.get('tools') or []:
        if tool.get('type') != 'function':
            raise RequestRejected('Only function tools are supported')
        f = tool['function']
        name = f['name']
        if not isinstance(name, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', name) or name in names:
            raise RequestRejected('Tool names must be unique ASCII identifiers of at most 64 characters')
        if f.get('strict'):
            raise RequestRejected('Strict function schemas are unsupported')
        native_name = name if len(name) <= 50 else name[:41] + '_' + hashlib.sha256(name.encode()).hexdigest()[:8]
        if native_name in native_names:
            raise RequestRejected(f'Tool name collision: {name!r} and {native_names[native_name]!r} map to {native_name!r}')
        names[name] = native_name
        native_names[native_name] = name
        schema, description = f.get('parameters', {'type': 'object'}), f.get('description', '')
        if not isinstance(schema, dict) or not isinstance(description, str):
            raise RequestRejected('Tool schema must be an object and description a string')
        # The manifest (inert MCP server) and the request body must advertise the same shape.
        schema = normalize_input_schema(schema)
        manifest.append({'name': native_name, 'description': description, 'inputSchema': schema})
        tools.append({'name': PREFIX + native_name, 'description': description, 'input_schema': schema})
    body['tools'] = tools
    encoded = json.dumps(body, separators=(',', ':'), allow_nan=False)
    return encoded, manifest, names


# Native's stderr is the only diagnosis when it dies without a result (a crashed node, a refused flag).
# The tail feeds failure messages only: it is never logged, and no more than this is ever kept.
STDERR_TAIL_BYTES = 4096
_STDERR_SECRETS = re.compile(r'sk-ant-[A-Za-z0-9_-]+|Bearer \S+')


class NativeStderr:
    """Drains native's stderr on a daemon thread, keeping only the last STDERR_TAIL_BYTES bytes.

    Draining matters on healthy turns too: a native that fills the OS pipe buffer would block mid-turn.
    """

    def __init__(self, pipe):
        self._pipe = pipe
        self._tail = bytearray()
        self._truncated = False
        self._lock = threading.Lock()
        self._stopping = threading.Event()
        self.thread = threading.Thread(target=self._drain, daemon=True)
        self.thread.start()

    def _drain(self):
        # This thread alone closes the pipe, when the drain ends. Another thread closing it would race the pending
        # read: on Windows it blocks on the buffer lock that read holds, and on POSIX the freed descriptor number
        # could be reused under the selector.
        with self._pipe:
            if os.name == 'nt':
                # Windows select() takes only sockets, so this read blocks until every writer closes and stop()
                # cannot end it. taskkill /T cannot find an exited native's descendants either: a straggler that
                # holds stderr keeps this daemon thread, and its at most STDERR_TAIL_BYTES, until it exits.
                while chunk := self._pipe.buffer.read1(STDERR_TAIL_BYTES):
                    self._keep(chunk)
                return
            fd = self._pipe.fileno()
            # A selector, not select.select: select() rejects descriptors past FD_SETSIZE in a busy host process.
            with selectors.DefaultSelector() as selector:
                selector.register(fd, selectors.EVENT_READ)
                # Short waits so stop() takes effect while a descendant holds the pipe open with nothing to say.
                while not self._stopping.is_set():
                    if not selector.select(timeout=.2):
                        continue
                    chunk = os.read(fd, STDERR_TAIL_BYTES)
                    if not chunk:
                        return
                    self._keep(chunk)

    def _keep(self, chunk):
        with self._lock:
            # Trim before appending, so the buffer itself never holds more than the bound.
            overflow = len(self._tail) + len(chunk) - STDERR_TAIL_BYTES
            if overflow > 0:
                del self._tail[:overflow]
                self._truncated = True
            self._tail += chunk

    def stop(self, timeout):
        """Ends the drain once native is gone: it gets ``timeout`` seconds to reach EOF and keep native's last
        words, then is told to stop, which a descendant still holding the pipe can no longer prevent (POSIX)."""
        self.thread.join(timeout)
        self._stopping.set()
        self.thread.join(1)

    def tail(self):
        """The kept bytes as one message-safe line: secrets stripped, whitespace trimmed, newlines as ``\\n``."""
        with self._lock:
            raw, truncated = bytes(self._tail), self._truncated
        text = raw.decode('utf-8', errors='replace')
        if truncated:
            # The cut can split a token, leaving a fragment the secret patterns cannot recognise, so the
            # partial first line goes. A tail that is one partial line yields nothing rather than a fragment.
            text = text.partition('\n')[2]
        text = _STDERR_SECRETS.sub('', text).strip()
        return text.replace('\r\n', '\n').replace('\r', '\n').replace('\n', '\\n')


class Request:
    def __init__(self, client):
        self.client, self.process = client, None
        self.stream = None
        self.cancelled = threading.Event()
        self.admission = None
        self.lock = threading.Lock()
        self.env = None
        self.settling = None
        # Private proxy mode: the child signs in with the proxy key, so no refresh lock in its config dir is its own.
        self.proxied = False

    def cancel(self):
        self.cancelled.set()
        self.stop_attempt()

    def stop_attempt(self):
        admission = self.admission
        if admission is not None:
            admission.abort()
        with self.lock:
            if self.process is None or self.settling is not None:
                return
            if not self.proxied and refresh_in_flight(self.env) and unreaped(self.process):
                # Killed between the server rotating its refresh token and the new login reaching disk, Claude Code
                # loses the login (#864). The relay is already closed, so let it save, then kill it off this thread.
                self.settling = threading.Thread(target=self._kill_after_refresh, args=(self.process,), daemon=True,
                                                 name='directsdk-refresh-settle')
                self.settling.start()
                return
            kill_process_tree(self.process)

    def _kill_after_refresh(self, process):
        wait_out_refresh(self.env, lambda: unreaped(process))
        kill_process_tree(process)

    def spawn(self, command, *, stdin=subprocess.DEVNULL, **kwargs):
        with self.lock:
            if self.cancelled.is_set():
                raise RuntimeError('Claude request cancelled')
            self.env = kwargs.get('env')
            self.process = subprocess.Popen(command, stdin=stdin, **kwargs, **own_process_group())
        return self.process


DRAIN_GRACE_S = 10.0
# How long a finished answer waits for native's own result line, which normally follows within milliseconds.
RESULT_GRACE_S = 15.0
_draining = set()


def _kill_draining():
    for thread in threading.enumerate():
        if thread.name == 'directsdk-refresh-settle':
            # A cancelled native still saving its refreshed login; the wait has its own limit (_kill_after_refresh).
            logger.warning('Waiting for Claude Code to finish refreshing its login before Hermes exits')
            thread.join()
    for process in list(_draining):
        kill_process_tree(process)


atexit.register(_kill_draining)


def _answered(admission, stopped, native_error):
    """The relay holds the whole answer and native has passed all of it on. If native now hangs or dies without its
    result line, the answer still stands: failing it would make Hermes pay for, and show, the same reply twice."""
    return bool(stopped and native_error is None and admission.used and admission.status == 200
                and admission.capture.complete and admission.denied == 0)


def _fast_eligible(result, admission, stopped, native_error):
    """A clean admitted answer returns at native's result event. Its exit code, any later stdout and a hang past
    the timeout are then never read: the answer is already complete, and the drain kills a native that will not exit."""
    return (admission.used and admission.status == 200 and admission.capture.complete
            and stopped and native_error is None and admission.denied == 0
            and admission.capture.message.get('stop_reason') != 'refusal'
            and ((result.get('subtype') == 'success' and not result.get('is_error'))
                 or (result.get('subtype') == 'error_max_turns' and any(
                     b.get('type') == 'tool_use' for b in admission.capture.message['content'])
                     or bool(admission.capture.unparsed))))


# Conversations whose streamed tool input came back invalid: their next requests ask the API to buffer and validate
# arguments (no eager_input_streaming), as core's Anthropic transport does on the same failure. Bounded; compaction
# starts a new conversation id, and with it streaming again.
_BUFFER_TOOL_INPUT = OrderedDict()


def _buffer_tool_input(session_id):
    _BUFFER_TOOL_INPUT[session_id] = True
    _BUFFER_TOOL_INPUT.move_to_end(session_id)
    while len(_BUFFER_TOOL_INPUT) > 256:
        _BUFFER_TOOL_INPUT.popitem(last=False)


def offered_tool_name(name, hermes_names):
    """``(name to carry in native's history, name Hermes runs)`` for a tool_use native streamed."""
    if name in hermes_names:
        # Native sometimes drops the prefix on a tool it was offered (#62); carry the offered name so replayed
        # history does not teach the slip back to the model.
        name = PREFIX + name
    elif name.startswith('mcp__') and not name.startswith(PREFIX) and name[5:] in hermes_names:
        # Or only the server segment (`mcp__tool_call`); restore it so core does not log an auto-repair per call.
        name = PREFIX + name[5:]
    # Any other name is the model's (a Tool Search-deferred tool called directly, #39); Hermes answers it.
    bare = name.removeprefix(PREFIX)
    return name, hermes_names.get(bare, bare)


def _json_suffix(prefix):
    """A suffix that makes a cut-off JSON text parse, or None. Used only for a refused call's streamed arguments:
    Hermes cannot take back a streamed fragment, and one it cannot repair turns the refusal into a truncation
    that it retries. The call is never run."""
    stack, in_string, escaped, unicode = [], False, False, 0
    for ch in prefix:
        if unicode:
            unicode = unicode - 1 if ch in '0123456789abcdefABCDEF' else 0
        elif in_string:
            escaped, in_string, unicode = (False, True, 4 if ch == 'u' else 0) if escaped else (ch == '\\', ch != '"', 0)
        elif ch == '"':
            in_string = True
        elif ch in '{[':
            stack.append('}' if ch == '{' else ']')
        elif ch in '}]' and stack:
            stack.pop()
    head = '0' * unicode + ('\\' if escaped else '') + ('"' if in_string else '')
    closers = ''.join(reversed(stack))
    for filler in ('', 'null', ':null', '"":null', '0', 'e', 'ue', 'rue', 'l', 'll', 'ull', 'se', 'lse', 'alse'):
        try:
            json.loads(prefix + head + filler + closers)
        except ValueError:
            continue
        return head + filler + closers
    return None


class _ShownText:
    """The text Hermes shows for one reply. The stream and the final message build it with the same calls, so the
    two match. A note is its own paragraph."""

    def __init__(self):
        self.text, self._after_note = '', False

    def add(self, piece):
        if piece:
            if self._after_note:
                piece, self._after_note = '\n\n' + piece, False
            self.text += piece
        return piece

    def note(self, piece):
        piece = ('\n\n' if self.text else '') + piece.strip()
        self.text, self._after_note = self.text + piece, True
        return piece


class _ToolStream:
    """Stream each tool call to Hermes as native streams it: the header (id and name) at ``content_block_start``,
    so Hermes shows the tool being prepared at once (#326), then each argument fragment."""

    def __init__(self, hermes_names):
        self.hermes_names, self.slots, self.raw = hermes_names, {}, {}

    def deltas(self, native):
        """The ``tool_calls`` deltas for one native stream event, or None when it is not a tool event."""
        index, block = native.get('index'), native.get('content_block') or {}
        if native['type'] == 'content_block_start' and block.get('type') == 'tool_use':
            self.slots[index], self.raw[index] = (len(self.slots), block.get('id')), ''
            name = offered_tool_name(block.get('name', ''), self.hermes_names)[1]
            return [{'index': self.slots[index][0], 'id': block.get('id'), 'type': 'function', 'function': {'name': name, 'arguments': ''}}]
        if index not in self.slots:
            return None
        if native.get('delta', {}).get('type') == 'input_json_delta':
            fragment = native['delta'].get('partial_json', '')
            self.raw[index] += fragment
            return [{'index': self.slots[index][0], 'function': {'arguments': fragment}}] if fragment else []
        if native['type'] == 'content_block_stop' and not self.raw[index].strip():
            self.raw[index] = '{}'  # A no-argument call streams nothing; Hermes runs '{}'.
            return [{'index': self.slots[index][0], 'function': {'arguments': '{}'}}]
        return None

    def streamed(self, call_id):
        return any(slot[1] == call_id for slot in self.slots.values())

    def close_refused(self):
        """Deltas that make every refused call's streamed arguments parse, so Hermes still sees one refusal."""
        out = []
        for index, (slot, _) in self.slots.items():
            raw = self.raw[index]
            try:
                json.loads(raw)
            except ValueError:
                suffix = _json_suffix(raw) if raw.strip() else '{}'
                if suffix:
                    out.append({'index': slot, 'function': {'arguments': suffix}})
        return out


def _close_pipes(process, reader, *names):
    for name in names:
        pipe = getattr(process, name)
        if not pipe or pipe.closed or (name == 'stdout' and reader is not None and reader.is_alive()):
            continue  # A helper that outlived native holds stdout open: close() would wait for the reader's lock.
        # Closing stdin re-flushes bytes a dead child never read; that BrokenPipe must not replace the cancellation
        # or timeout already raised.
        with suppress(OSError):
            pipe.close()


def _hand_off(process, admission, reader, stderr, slot, tmp, settling=None):
    _draining.add(process)

    def drain():
        try:
            if settling is not None:
                settling.join()  # a cancelled native still saving its refreshed login (Request.cancel)
            try:
                # Kanban may reap native first; its exit code is irrelevant after result.
                process.wait(timeout=DRAIN_GRACE_S)
            except subprocess.TimeoutExpired:
                kill_process_tree(process)
                with suppress(subprocess.TimeoutExpired):
                    process.wait(timeout=5)
        finally:
            # The answer returned long ago; the slot frees only now that this native has exited.
            slot.release()
            try:
                # Keep late native requests behind the consumed admission until it exits.
                admission.close()
            finally:
                try:
                    shutil.rmtree(tmp, ignore_errors=True)  # what Windows would not delete while native had it open
                    reader.join(timeout=5)
                    # The drain thread alone closes stderr (see NativeStderr._drain).
                    stderr.stop(timeout=5)
                    _close_pipes(process, reader, 'stdin', 'stdout')
                finally:
                    # Keep the hand-off tracked through the bounded pipe cleanup.
                    _draining.discard(process)

    threading.Thread(target=drain, daemon=True, name='directsdk-drain').start()


# Node, cmd.exe and Claude Code's own config lookup need these even when the caller hands us a
# deliberately minimal environment; without SystemRoot a Windows child cannot even open a socket.
_WINDOWS_ESSENTIALS = ('SYSTEMROOT', 'SYSTEMDRIVE', 'COMSPEC', 'PATHEXT', 'TEMP', 'TMP', 'USERPROFILE', 'APPDATA', 'LOCALAPPDATA', 'PROGRAMDATA')


def _with_windows_essentials(env):
    if os.name != 'nt':
        return env
    present = {key.upper() for key in env}
    for key, value in os.environ.items():
        if key.upper() in _WINDOWS_ESSENTIALS and key.upper() not in present:
            env[key] = value
    return env


def _with_login_identity(env):
    """Carry the login identity Claude Code's local check reads into the child env.

    Without ``USER`` a perfectly logged-in CLI reports ``loggedIn: false`` - instantly, with
    empty stderr and no upstream request (#44; confirmed with ``claude auth status`` in the
    issue thread). A supervised gateway (launchd background, containers, cron) or a filtered
    env dict can omit it even when the process itself has one, so derive it before spawn:
    from the parent environment, else from the running uid on POSIX.
    """
    if os.name == 'nt':
        name = env.get('USERNAME') or env.get('USER') or os.environ.get('USERNAME') or ''
        if name:
            env.setdefault('USERNAME', name)
            env.setdefault('USER', name)
        return env
    name = env.get('USER') or os.environ.get('USER') or ''
    if not name:
        try:
            import pwd
            name = pwd.getpwuid(os.getuid()).pw_name
        except (ImportError, KeyError):
            name = ''
    if name:
        env.setdefault('USER', name)
        env.setdefault('LOGNAME', name)
    return env


def _rate_limit_summary(event) -> "dict | None":
    """Secret-free summary of native's ``rate_limit_event`` (#43).

    ``overageStatus: "allowed"`` only means overage is permitted, not in use;
    paid use is ``isUsingOverage`` true or the ``overage`` window type.
    Subscription windows (``five_hour``, ``seven_day``, ``seven_day_opus``,
    ``seven_day_sonnet``, ``seven_day_overage_included``) are not paid use.
    ``windows`` keeps each reported window's utilization, reset and status;
    ``utilization`` is the fuller of the 5-hour and weekly ones."""
    info = event.get('rate_limit_info') if isinstance(event, dict) else None
    if not isinstance(info, dict):
        return None
    window = str(info.get('rateLimitType') or '')
    summary = {'window': window, 'overage_status': str(info.get('overageStatus') or ''),
               'using_overage': bool(info.get('isUsingOverage')) or window == 'overage'}
    for key, source in (('status', 'status'), ('overage_disabled_reason', 'overageDisabledReason')):
        if isinstance(info.get(source), str) and info[source]:
            summary[key] = info[source]
    # Epoch seconds: when the plan window frees up, and when the extra-usage allowance does.
    for key, source in (('resets_at', 'resetsAt'), ('overage_resets_at', 'overageResetsAt')):
        if _finite(info.get(source)):
            summary[key] = info[source]
    # Every plan window native reports (unifiedWindows: five_hour, seven_day, ...), each kept on its own: for the
    # plan-limit history, and for a /usage that get_usage cannot answer (a token login, #1096).
    windows, raw_windows = {}, info.get('unifiedWindows')
    for name, raw in (raw_windows.items() if isinstance(raw_windows, dict) else ()):
        if not isinstance(name, str) or not isinstance(raw, dict):
            continue
        entry = {key: raw[source] for key, source in (('utilization', 'utilization'), ('resets_at', 'resetsAt'))
                 if _finite(raw.get(source))}
        if isinstance(raw.get('status'), str) and raw['status']:
            entry['status'] = raw['status']
        if entry:
            windows[name] = entry
    if windows:
        summary['windows'] = windows
    # The fuller account-wide window (0..1 fraction), for an extra_usage reserve (#398).
    used = [windows[name]['utilization'] for name in ('five_hour', 'seven_day') if 'utilization' in windows.get(name, {})]
    if used:
        summary['utilization'] = max(used)
    return summary


def _finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _rejected_rate_limit(event):
    """Epoch reset and rejected plan-window headers from a rejected ``rate_limit_event``, else ``(None, None)``."""
    info = event.get('rate_limit_info') if isinstance(event, dict) else None
    if not isinstance(info, dict) or str(info.get('status') or '').strip().lower() != 'rejected':
        return None, None
    raw = info.get('resetsAt')
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not math.isfinite(raw) or raw <= 0:
        return None, None
    reset = round(raw / 1000 if raw > 1e11 else raw)
    headers = {'anthropic-ratelimit-unified-status': 'rejected', 'anthropic-ratelimit-unified-reset': str(reset)}
    claim = str(info.get('rateLimitType') or '').strip()
    if claim:
        headers['anthropic-ratelimit-unified-representative-claim'] = claim
    return reset, headers


def _replay_refusal(ack, version, cli, requested, stderr_tail):
    """The error for a replayed turn native did not acknowledge with zero turns: what came back, and from which Claude
    Code (its own init event, since PATH can hold another one than the user's shell). Error text only, credentials and
    addresses masked: the text of a turn that ran is the user's conversation, so only its length is given."""
    said = str(ack.get('result') or '')
    if ack.get('is_error'):
        said = f"{said} {ack.get('errors') or ''}".strip()
        said = re.sub(r'sk-ant-[\w-]+|[\w.+-]+@[\w-]+(?:\.[\w-]+)+', '[redacted]', said)[:200]
        said = f', text {said!r}' if said else ''
    else:
        said = f', {len(said)} characters of text' if said else ''
    hint, found = '', re.match(r'(\d+)\.(\d+)\.(\d+)', version or '')
    if ack.get('num_turns') and found and tuple(map(int, found.groups())) < _MIN_CLAUDE_VERSION:
        hint = f'. This Claude Code is too old for the plugin, which needs {".".join(map(str, _MIN_CLAUDE_VERSION))} or newer'
    return RuntimeError(
        f'Native history replay not supported: expected zero-turn acknowledgment, got num_turns {ack.get("num_turns")}, '
        f'is_error {ack.get("is_error")}, subtype {ack.get("subtype")}{said} (Claude Code {version or "version unknown"} at '
        f'{cli}, model request sent: {"yes" if requested else "no"}){hint}' + (f' (native stderr tail: {stderr_tail})' if stderr_tail else ''))


class _StdinWatch:
    """One watchdog thread for every stdin write of a request.

    A child that stops reading stdin blocks a plain write past the timeout; ``on_stall`` kills it then. A
    ``threading.Timer`` per write was one thread started per replayed frame (602 for a 300-round history).
    Here a write only records when it began. The thread never sleeps past ``timeout``, so it always wakes before
    the deadline of a write that began while it slept, and then sleeps until exactly that deadline.
    """

    def __init__(self, timeout, on_stall):
        self.timeout, self.on_stall = timeout, on_stall
        self.stalled = threading.Event()
        self._began = None
        self._done = threading.Event()
        self._thread = None

    def __enter__(self):
        self._began = time.monotonic()
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, daemon=True, name='claude-directsdk-stdin-watch')
            self._thread.start()
        return self

    def __exit__(self, *_):
        self._began = None

    def _run(self):
        wait = self.timeout
        while not self._done.wait(wait):
            began = self._began
            wait = self.timeout if began is None else began + self.timeout - time.monotonic()
            if wait <= 0:
                self.stalled.set()
                self.on_stall()
                return

    def stop(self):
        self._done.set()


class Stream:
    def __init__(self, iterator, request):
        self.iterator, self.request = iterator, request
        self._advancing = threading.Lock()
        request.stream = weakref.ref(self)
    def __iter__(self):
        return self
    def __next__(self):
        with self._advancing:
            return next(self.iterator)
    def close(self):
        self.request.cancel()
        # An active consumer unwinds itself after cancellation. A paused/unstarted
        # generator has no active owner and can be finalized here.
        if self._advancing.acquire(blocking=False):
            try:
                self.iterator.close()
                with self.request.client._lock:
                    self.request.client._requests.discard(self.request)
            finally:
                self._advancing.release()
    def __enter__(self):
        return self
    def __exit__(self, *_):
        self.close()


class AsyncStream:
    def __init__(self, stream):
        self.stream = stream
    def __aiter__(self):
        return self
    async def __anext__(self):
        def advance():
            try:
                return True, next(self.stream)
            except StopIteration:
                return False, None
        try:
            present, item = await asyncio.to_thread(advance)
        except asyncio.CancelledError:
            self.stream.close()
            raise
        if not present:
            raise StopAsyncIteration
        return item
    async def aclose(self):
        self.stream.close()
    async def __aenter__(self):
        return self
    async def __aexit__(self, *_):
        await self.aclose()


def _private_dir(path):
    """Our own real directory, closed to others; hosts without a uid only get the type check."""
    info = os.lstat(path)
    return stat.S_ISDIR(info.st_mode) and (not hasattr(os, 'getuid') or (info.st_uid == os.getuid() and not info.st_mode & 0o077))


def _tighten(path):
    """Close a directory this process just created. Some filesystems hand back a fresh 0700 mkdir as
    0770, and _private_dir would then refuse our own directory on the next request, moving the cwd
    every time. One found open is never tightened or adopted. The mode changes through a descriptor
    opened without following links: a parent others can write lets them swap a symlink in after the
    mkdir, and chmod by name would then change whatever file of ours it points at. Best effort; the
    _private_dir check that follows decides."""
    if hasattr(os, 'getuid'):
        try:
            fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError:
            return path
        try:
            os.fchmod(fd, 0o700)
        except OSError:
            pass
        finally:
            os.close(fd)
    return path


def _create_private(path):
    """Create path closed to others; False when something already sits there."""
    try:
        os.makedirs(path, mode=0o700)
    except FileExistsError:
        return False
    _tighten(path)
    return True


def _under_git(path):
    """True when path or a parent holds a `.git` entry, which is how Claude Code decides its "Is a git
    repository" line: it ignores GIT_CEILING_DIRECTORIES and counts any `.git`, even a broken one.
    Resolved first, as native's getcwd() sees it."""
    real = Path(os.path.realpath(path))
    return any(os.path.lexists(p / '.git') for p in (real, *real.parents))


def profile_workdir():
    """Native's cwd in this profile's Hermes home, or None when it would sit inside a git repo.

    Native names its cwd and whether it is a git repo in the environment block of every request
    (#385). A folder of our own outside any repo leaves those lines nothing wrong to say, unlike a
    tempdir under a repo, and Hermes' scratch prune never reaches it. Created one level at a time
    so a deleted profile's home is never brought back."""
    try:
        from hermes_constants import get_hermes_home
    except ImportError:
        return None
    path = get_hermes_home() / 'plugin-data' / 'claude-subscription-directsdk' / 'workdir'
    try:
        if _under_git(path):
            return None
        for level in (path.parent.parent, path.parent):
            with suppress(FileExistsError):
                os.mkdir(level)
        _create_private(path)
        if not _private_dir(path):
            return None
    except OSError:
        return None
    return str(path)


def shared_workdir():
    """One native cwd for every client of this OS user, or None to fall back to a private one.

    Native writes its cwd into the environment block of every request (message 1 on Opus 5.5), so a
    per-client directory moved the prompt-cache prefix whenever Hermes built a new client (#14, #43).
    The path sits in a tempdir others may share: it must be our own real directory, closed to others,
    in a parent nobody else can rename it out of. The utime keeps Hermes' 24h scratch prune off it.
    """
    if not hasattr(os, 'getuid'):
        return None
    path = Path(tempfile.gettempdir()) / f'claude-directsdk-cwd-{os.getuid()}'
    try:
        parent = path.parent.stat().st_mode
        if parent & 0o022 and not parent & stat.S_ISVTX:
            return None
        _create_private(path)
        if not _private_dir(path):
            return None
        os.utime(path)
    except OSError:
        return None
    return str(path)


_REQUEST_FILES = {'system.md', 'settings.json', 'tools.json', 'inert_mcp.py'}
_swept = False


def _sweep_dead_requests():
    """Once per process: delete request folders (they hold the system prompt) that a killed Hermes process left more
    than a day ago. Only a folder with our name and nothing but our own files in it goes."""
    with suppress(OSError):
        for entry in os.scandir(tempfile.gettempdir()):
            if not re.fullmatch(r'claude-directsdk-[a-z0-9_]{8}', entry.name):
                continue
            with suppress(OSError):
                if time.time() - entry.stat(follow_symlinks=False).st_mtime > 86400 and entry.is_dir(follow_symlinks=False) \
                        and set(os.listdir(entry.path)) <= _REQUEST_FILES:
                    shutil.rmtree(entry.path, ignore_errors=True)


_process_cwd = None
_process_cwd_lock = threading.Lock()


def process_workdir():
    """One private cwd for every client in this process when the shared one is refused.

    Hermes builds new clients for new chats, auxiliary calls and background review; a cwd per client
    moved message 1 for each of them, so none could reuse the conversation's cached prefix. The
    directory is as private as a per-client one (our mkdtemp, checked on every use); it only lives as
    long as the process. Recreated at the same path after a prune, never adopted when someone else
    recreated it.
    """
    global _process_cwd
    with _process_cwd_lock:
        if _process_cwd is not None:
            # A predictable path in a shared tempdir: never adopt one someone else recreated.
            try:
                _create_private(_process_cwd)
                ours = _private_dir(_process_cwd)
            except OSError:
                ours = False
            if ours:
                os.utime(_process_cwd)
                return _process_cwd
        _process_cwd = _tighten(tempfile.mkdtemp(prefix='claude-directsdk-cwd-'))
        atexit.register(shutil.rmtree, _process_cwd, ignore_errors=True)
        return _process_cwd


# An update takes the Claude Code binary away and puts a new one in its place within seconds. A process that has already
# run this binary waits for it, counted once per disappearance; one it never saw is missing at once. Kept short: when
# the update itself failed, the chat this turn falls back to may be what repairs it.
UPDATE_GAP_S = 60
_seen_cli, _gone_since = set(), {}


def _resolve_program(command, env):
    """``resolve_claude``, but None for the ~1 KB placeholder npm unpacks before its install script fetches the program."""
    resolved = resolve_claude(command, env)
    with suppress(OSError):
        if resolved and npm_modules(resolved[0]) and os.path.getsize(resolved[0]) < 100_000:
            return None
    return resolved


def _resolve_through_update(command, env, cancelled, timeout, beat):
    """A generator returning ``resolve_claude(command, env)``; while it waits it yields ``beat()`` about once a second,
    as ``concurrency.acquire`` does, so Hermes' stale timer sees a live call."""
    key = (*(command or ()), env.get('CLAUDE_SUBSCRIPTION_DIRECTSDK_COMMAND'))
    resolved = _resolve_program(command, env)
    if resolved is None and key in _seen_cli:
        now = time.monotonic()
        end = min(_gone_since.setdefault(key, now) + UPDATE_GAP_S, now + timeout)
        if now < end:
            logger.warning('Claude Code at %s is gone, probably being updated; waiting up to %.0f s for it',
                           (command or [key[-1] or 'claude'])[0], end - now)
        next_beat = now + 1
        while resolved is None and time.monotonic() < end:
            if cancelled.wait(.2):
                raise RuntimeError('Claude request cancelled')
            if time.monotonic() >= next_beat:
                next_beat = time.monotonic() + 1
                yield beat()
            resolved = _resolve_program(command, env)
    if resolved is not None:
        _seen_cli.add(key)
        _gone_since.pop(key, None)
    return resolved or resolve_claude(command, env)


class Client:
    HERMES_SKIP_TRANSPORT_WRAP = True
    HERMES_SKIP_ASYNC_WRAP = True

    def __init__(self, command=None, args=None, env=None, timeout=180, api_key=None, **_):
        # The pooled Claude login core selected (`hermes auth add`), or None for the profile's single login. Core
        # rebuilds this client with the next row after a usage limit, so one client keeps one login.
        self._login = pool_login(api_key)
        self._rejected_console_key = is_console_api_key(api_key)
        # Hermes snapshots routing metadata from client-shaped objects; this is not a credential.
        self.api_key = 'external-process'
        self.base_url = 'process://claude-subscription-directsdk-experimental'
        self.env = dict(env) if env is not None else None
        source_env = self.env if self.env is not None else os.environ
        self._explicit_command = ([command] if isinstance(command, str) else list(command)) if command else None
        self._args = list(args or [])
        resolved_cmd = command or (source_env.get('CLAUDE_SUBSCRIPTION_DIRECTSDK_COMMAND') or '').strip() or 'claude'
        self.command = ([resolved_cmd] if isinstance(resolved_cmd, str) else list(resolved_cmd)) + list(self._args)
        self._initial_command = list(self.command)
        self.timeout = timeout if isinstance(timeout, (int, float)) else 180
        self._lock, self._requests = threading.Lock(), set()
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

    def effective_output_cap(self, **kwargs):
        """The output cap ``create(**kwargs)`` will send, for Hermes' prompt-cache warmer.

        The warmer replays only when this is at most the cap it asked for. We report the
        ``max_tokens`` copied into the request body and ``CLAUDE_CODE_MAX_OUTPUT_TOKENS``.
        A call with no cap, a non-positive cap, or both limit fields (which ``create``
        rejects) reports a value above any replay cap, so warming is skipped instead of
        paying for an unbounded reply. Adaptive thinking is not given extra headroom here:
        the cap we write is the cap we report.
        """
        cap = kwargs.get("max_tokens")
        completion = kwargs.get("max_completion_tokens")
        extra = kwargs.get("extra_body") if isinstance(kwargs.get("extra_body"), dict) else {}
        if cap is not None and completion is not None:
            return 2**31
        if completion is not None:
            cap = completion
        elif cap is None and type(extra.get("max_tokens")) is int:
            cap = extra["max_tokens"]
        if type(cap) is not int or cap < 1:
            return 2**31
        return cap

    def cancel(self):
        """Fast cross-thread cancellation: signal owned groups; never close caller-thread FDs."""
        with self._lock:
            requests = tuple(self._requests)
        for request in requests:
            request.cancel()

    def close(self):
        # No-op by design (#378): Hermes' auxiliary cache closes a client bound to a different
        # live event loop, and cancelling its requests here kills parallel tool calls that are
        # still running on that loop. Each request owns and reaps its own native process, so
        # nothing shared is leaked by leaving them alone; Stream.close()/cancel() remain the
        # explicit per-request stop path.
        return None

    def _workdir(self):
        """The profile's own cwd, else the shared tempdir one, else the one private cwd of this process.
        Native runs no tools of its own (`--tools ''`): Hermes runs every tool in its own cwd."""
        return profile_workdir() or shared_workdir() or process_workdir()

    def create(self, **kwargs):
        # Hermes' auxiliary seam returns this same object and awaits create. A running loop alone
        # does not mean the caller awaits: Hermes' NeMo Relay managed execution runs the agent's
        # *sync* provider callback inside asyncio.run, and a coroutine handed back there is never
        # awaited (TypeError in relay_llm._jsonable). Go async only for a coroutine caller.
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            pass
        else:
            caller = sys._getframe(1).f_code.co_flags
            if caller & (inspect.CO_COROUTINE | inspect.CO_ASYNC_GENERATOR | inspect.CO_ITERABLE_COROUTINE):
                return self._acreate(**kwargs)
        return self._create(**kwargs)

    async def _acreate(self, **kwargs):
        request = self._register()
        try:
            result = await asyncio.to_thread(self._create, request, **kwargs)
            return AsyncStream(result) if kwargs.get('stream') else result
        except asyncio.CancelledError:
            # Only this call: a sibling request on the shared client keeps running.
            request.cancel()
            with self._lock:
                self._requests.discard(request)
            raise

    def _register(self):
        request = Request(self)
        with self._lock:
            self._requests.add(request)
        return request

    def _create(self, request=None, **kwargs):
        # Register before preparing, so a cancel during a slow history build reaches this call.
        request = request or self._register()
        try:
            # What the installed Claude Code says about its models: this process's one frozen snapshot (the one the
            # profile sized the context window from), a stat-only read, never a spawn.
            facts = installed_facts(self.command, self.env)
            body, manifest, names = request_body(kwargs, facts)
            system, frames = prepare_history(kwargs.get('messages', []), names)
            if not isinstance(kwargs.get('model'), str) or not kwargs['model']:
                raise RequestRejected('model is required')
            if names_foreign_model(kwargs['model']):
                raise ClaudeModelNotFound(kwargs['model'])
        except BaseException:
            with self._lock:
                self._requests.discard(request)
            raise
        stream = Stream(self._run(request, kwargs, body, manifest, names, system, frames, facts), request)
        if kwargs.get('stream'):
            return stream
        try:
            for chunk in stream:
                if hasattr(chunk, '_response'):
                    return chunk._response
            raise RuntimeError('Native response missing')
        finally:
            stream.close()

    def _run(self, request, kwargs, body, manifest, names, system, frames, facts=None):
        try:
            for first in (True, False):
                retry = yield from self._attempt(request, kwargs, body, manifest, names, system, frames, facts, first)
                if not retry:
                    return
                if request.cancelled.is_set():
                    raise RuntimeError('Claude request cancelled')
        finally:
            with self._lock:
                self._requests.discard(request)

    def _attempt(self, request, kwargs, body, manifest, names, system, frames, facts, first):
        retry_refresh = False
        hermes_names = {native: hermes for hermes, native in names.items()}
        p = None
        reader = None
        slot = None
        watch = None
        tmp = None
        try:
            timeout = kwargs.get('timeout', self.timeout)
            timeout = getattr(timeout, 'read', timeout)
            if not isinstance(timeout, (int, float)) or timeout <= 0:
                raise RequestRejected('timeout must be positive seconds')
            global _swept
            if not _swept:
                _swept = True
                threading.Thread(target=_sweep_dead_requests, daemon=True, name='directsdk-sweep').start()
            # Per-request files only; native runs in the stable cwd from _workdir. Windows stragglers
            # can still hold these open for a moment, and cleanup must not fail the request.
            with tempfile.TemporaryDirectory(prefix='claude-directsdk-', ignore_cleanup_errors=True) as tmp:
                root = Path(tmp)
                # No tools means no inert MCP helper: skipping it drops its interpreter start (~0.6 s)
                # and one server handshake from every tool-less call, e.g. titles and summaries (#42).
                mcp = {'mcpServers': {}}
                if manifest:
                    (root / 'tools.json').write_text(json.dumps(manifest), encoding='utf-8')
                    (root / 'inert_mcp.py').write_text(INERT_MCP, encoding='utf-8')
                    mcp = {'mcpServers': {'hermes': {'command': sys.executable, 'args': [str(root / 'inert_mcp.py'), str(root / 'tools.json')]}}}
                env = _with_login_identity(_with_windows_essentials(dict(self.env if self.env is not None else os.environ)))
                if self.env is None:
                    # Explicit env= is a controlled fixture and keeps its login; only Hermes' own env is filtered.
                    drop_api_credentials(env)
                    conflicts = [key for key in ('ANTHROPIC_BASE_URL',) if env.get(key)]
                    conflicts += [key for key in ('CLAUDE_CODE_USE_BEDROCK', 'CLAUDE_CODE_USE_VERTEX', 'CLAUDE_CODE_USE_FOUNDRY') if env.get(key, '').lower() not in ('', '0', 'false', 'no', 'off')]
                    if conflicts:
                        raise RequestRejected('OAuth provider refuses conflicting native auth/backend overrides: ' + ', '.join(conflicts))
                    # The refusal above saw the inherited overrides; the rest of Hermes' internal
                    # credential names never ride along either (#514): the launch profile's custom
                    # endpoint key_env, HERMES_CUSTOM_*/HERMES_PROVIDER_* keys, GATEWAY_RELAY_* auth,
                    # Tier-1 infrastructure and other-provider credentials.
                    # Private proxy mode: the proxy pair survives the scrub, because a profile can name the proxy
                    # key as a provider key_env; proxy_routing below drops the pair and sets the child's token.
                    scrub_hermes_internal_env(env, keep=('CLAUDE_SUBSCRIPTION_DIRECTSDK_PROXY_URL',
                                                         'CLAUDE_SUBSCRIPTION_DIRECTSDK_PROXY_KEY'))
                upstream_url, proxy_key, env = proxy_routing(env)
                request.proxied = proxy_key is not None
                # Fail with the install hint, not a Popen FileNotFoundError, when Claude Code is absent.
                # Keep inherited CLAUDE_SUBSCRIPTION_DIRECTSDK_COMMAND on the same stale-pin recovery path as setup_status.
                explicit_cmd = self.command if (self._explicit_command is not None or self.command != self._initial_command) else None
                resolved = yield from _resolve_through_update(explicit_cmd, env, request.cancelled, timeout,
                                                              lambda: self._chunk(kwargs['model'], {}))
                if resolved is None:
                    raise ClaudeCodeMissing(missing_hint(explicit_cmd, env))
                if explicit_cmd is None and self._args:
                    resolved = resolved + self._args
                # Private proxy mode never uses a pooled login, so a pooled Console key bills nothing there.
                if self._rejected_console_key and proxy_key is None:
                    raise ClaudeCodeLoggedOut(CONSOLE_KEY_HINT)
                apply_config_dir(env)
                # Private proxy mode is exempt from every local login, pooled or not: the proxy key is the login,
                # and the proxy picks the account.
                if proxy_key is None and self._login:
                    apply_pool_login(env, self._login)
                elif proxy_key is None and self.env is None:
                    # The serving profile's own token, or none when its claude_config_dir picks the login.
                    apply_login(env)
                # A refresh lock an earlier native left mid-refresh would fail this request (claude-code#95236).
                reap_orphaned_refresh_lock(env)
                # Anthropic or the profile's opted-in gateway; an explicit Client(env=...) fixture may name its own.
                # Private proxy mode: the relay goes to the loopback proxy, and no gateway setting applies.
                upstream = (Upstream(upstream_url, None, None, False) if proxy_key is not None
                            else Upstream(env['ANTHROPIC_BASE_URL'], None, None, False) if env.get('ANTHROPIC_BASE_URL')
                            else resolve_upstream())
                # Wait for a free slot (#329), then check extra usage: calls that ran meanwhile may have crossed the limit.
                slot = yield from concurrency.acquire(max_concurrent, request.cancelled, timeout,
                                                      lambda: self._chunk(kwargs['model'], {}))
                # The extra_usage setting refuses here, before anything is billed (#43).
                # Private proxy mode skips it: the proxy picks the account per request, so no probe describes it.
                if proxy_key is None:
                    check_extra_usage(resolved, dict(env), upstream)
                # An inherited effort level would override the --effort Hermes passes below.
                for key in ('CLAUDE_CODE_EXTRA_BODY', 'CLAUDE_CODE_EFFORT_LEVEL'):
                    env.pop(key, None)
                env.update(ENABLE_TOOL_SEARCH='false', CLAUDE_CODE_MAX_RETRIES='0', DISABLE_AUTO_COMPACT='1', DISABLE_COMPACT='1')
                # Telemetry and feature flags follow the user's claude_code_telemetry setting, read per spawn.
                apply_traffic_policy(env)
                # Hermes asked for a 5m cache on this request (a delegated child). A `-p` turn is native's main
                # conversation bucket, so its own variable is the one that applies; a tier the user exported wins.
                if kwargs.get('hermes_cache_ttl') == '5m':
                    env.setdefault('CLAUDE_CODE_PROMPT_CACHE_TTL', '5m')
                egress_env(env, upstream)
                # Hermes owns budgets; native's replayed reminder invalidates cached history.
                env['CLAUDE_CODE_TOTAL_TOKENS_REMINDER'] = 'off'
                # Hermes owns memory and instructions. --setting-sources '' leaves auto memory and the managed
                # CLAUDE.md loading, and native would put them in the conversation as a reminder on the user's
                # turn, where Claude reads Claude Code's notes as text smuggled into the user's message (#195).
                # Hermes owns context and tools. Native's @path expansion reads a file and injects it
                # as a synthetic Read result without a Hermes tool call or approval (#467).
                env.update(CLAUDE_CODE_DISABLE_AUTO_MEMORY='1', CLAUDE_CODE_DISABLE_CLAUDE_MDS='1',
                           CLAUDE_CODE_DISABLE_FILE_MENTIONS='1')
                # The queried frame lets the relay keep the cache breakpoint off native's per-request context.
                request.admission = relay(upstream, timeout, queried=frames[-1]['message']['content'], proxy_key=proxy_key)
                # A Hermes auxiliary one-shot (summary, title: marked by the profile hook, one turn, no tools) is
                # never replayed, so the relay drops its message cache marks instead of moving them.
                request.admission.one_shot = kwargs.get('hermes_auxiliary') is True and not manifest and len(frames) == 1
                env['ANTHROPIC_BASE_URL'] = request.admission.url
                # Native settings apply env inside the process, avoiding execve's
                # per-argument/environment-string limit for full Hermes schemas.
                (root / 'settings.json').write_text(json.dumps({'env': {'CLAUDE_CODE_EXTRA_BODY': body}}), encoding='utf-8')
                (root / 'system.md').write_text(system, encoding='utf-8')
                parsed = json.loads(body)
                # The API refuses block_binding and the `updates` display without their betas. Native adds a beta only
                # for a thinking block it builds itself, and this request carries its own, so ask for them here.
                notes_only = parsed.get('thinking', {}).get('display') == 'updates'
                betas = [THINKING_BINDING_BETA] * ('block_binding' in parsed.get('thinking', {})) + [PROGRESS_UPDATES_BETA] * notes_only
                if betas:
                    env['ANTHROPIC_BETAS'] = ','.join(filter(None, (env.get('ANTHROPIC_BETAS'), *betas)))
                if 'max_tokens' in parsed:
                    env['CLAUDE_CODE_MAX_OUTPUT_TOKENS'] = str(parsed['max_tokens'])
                # The resolved path matters on Windows: CreateProcess finds claude.exe on PATH but not the npm claude.cmd shim.
                command = resolved + ['-p', '--model', native_model(kwargs['model'], facts), '--input-format', 'stream-json', '--output-format', 'stream-json', '--verbose', '--include-partial-messages', '--tools', '', '--system-prompt-file', str(root / 'system.md'), '--settings', str(root / 'settings.json'), '--setting-sources', '', '--strict-mcp-config', '--disable-slash-commands', '--max-turns', '1', '--permission-mode', 'dontAsk', '--no-session-persistence', '--mcp-config', json.dumps(mcp)]
                # Native appends a per-turn effort message at its own level (the CLI default unless
                # --effort is given), which overrides the top-level output_config.effort from the extra body.
                effort = parsed.get('output_config', {}).get('effort')
                if effort:
                    command += ['--effort', effort]
                # One native session per conversation: native names a per-session scratchpad directory in the
                # environment message near the top of every request, so a new session id per spawn moved the cache
                # prefix on every call while feature flags are on.
                session_id = conversation_session_id(system, frames)
                request.admission.eager = session_id not in _BUFFER_TOOL_INPUT
                command += ['--session-id', session_id]
                p = request.spawn(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding='utf-8', cwd=self._workdir(), env=env)
                stderr = NativeStderr(p.stderr)

                def native_exit(process=p):
                    # Only called once native has exited (the stdout reader waited on it). The drain may still
                    # hold its last chunk, so join it with the bound the stdout reader gets after that wait.
                    stderr.thread.join(timeout=1)
                    return f' (native exit code {process.returncode}, native stderr tail: {stderr.tail()})'
                events = queue.Queue()
                def read(process=p):
                    try:
                        for line in process.stdout:
                            events.put(json.loads(line))
                    except Exception as error:
                        events.put(error)
                    finally:
                        # The consumer may close while paused at a yielded chunk.
                        # Reaping belongs to this owner thread, never cancel(). Clear the group
                        # first: a launcher that exits leaves children the reap would orphan.
                        if os.name != 'nt' and hasattr(os, 'waitid') and unreaped(process, block=True):
                            kill_process_tree(process)
                        process.wait()
                        events.put(None)
                reader = threading.Thread(target=read, daemon=True)
                reader.start()
                deadline = time.monotonic() + timeout
                phase = 'history_replay'
                last_event_type = None
                grace_cut = False  # the deadline is upstream's result grace, not the idle limit
                def receive():
                    nonlocal deadline, last_event_type, grace_cut
                    while True:
                        if request.cancelled.is_set():
                            raise RuntimeError('Claude request cancelled')
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            if grace_cut:
                                # Private fork: the idle-timeout ERROR names a stalled turn. A finished answer whose
                                # result line never came is kept below and logged as such.
                                raise TimeoutError('Claude request timed out')
                            logger.error(
                                'Claude native idle timeout model=%s phase=%s idle_limit_s=%s native_pid=%s last_event=%s upstream_used=%s upstream_status=%s',
                                kwargs['model'], phase, timeout, getattr(p, 'pid', None), last_event_type,
                                request.admission.used, request.admission.status,
                            )
                            raise TimeoutError('Claude request timed out')
                        try:
                            event = events.get(timeout=min(remaining, .2))
                        except queue.Empty:
                            continue
                        if isinstance(event, Exception):
                            # The offending stdout line is the whole diagnosis (a shim banner, a stray print); keep it.
                            raise RuntimeError('Invalid native stream-json output: ' + repr((getattr(event, 'doc', None) or str(event))[:300])) from event
                        last_event_type = event.get('type') if isinstance(event, dict) else 'eof'
                        deadline, grace_cut = time.monotonic() + timeout, False
                        return event
                # A child that stops reading stdin blocks a plain write past the timeout: kill it then.
                watch = _StdinWatch(timeout, request.cancel)
                def send(data):
                    error = None
                    with watch:
                        try:
                            if data is None:
                                p.stdin.close()
                            else:
                                p.stdin.write(data)
                                p.stdin.flush()
                        except OSError as exc:
                            if not request.cancelled.is_set():
                                error = exc
                    if error is not None:
                        # Native exited before reading its input (BrokenPipeError; EINVAL on Windows). Let the stdout
                        # reader reap it, as for a missing acknowledgment, then say why it died.
                        while receive() is not None:
                            pass
                        raise type(error)(error.errno, (error.strerror or str(error)) + native_exit()) from error
                    if watch.stalled.is_set():
                        raise TimeoutError('Claude request timed out')
                    if request.cancelled.is_set():
                        raise RuntimeError('Claude request cancelled')
                native_version = None
                for index, frame in enumerate(frames):
                    frame = copy.deepcopy(frame)
                    if frame['type'] == 'user':
                        # Every user frame is Hermes' text, never a line typed at native's prompt; native's own SDK
                        # mark says so. Unmarked, native runs a turn that opens with a built-in name (/skills, /help,
                        # /cost) as a local command even under --disable-slash-commands (#550), on replay too, and
                        # notes "The user @-mentioned X" for any @word in a replayed turn, including memory recall
                        # Hermes injected (#852). The mark changes nothing else upstream.
                        frame['text_not_typed'] = True
                        if index < len(frames) - 1:
                            frame['shouldQuery'] = False
                    send(json.dumps(frame, allow_nan=False) + '\n')
                    if frame.get('shouldQuery') is False:
                        while True:
                            ack = receive()
                            if ack is None:
                                # cancel() kills native, so the reader's None can win the race with receive()'s check.
                                if request.cancelled.is_set():
                                    raise RuntimeError('Claude request cancelled')
                                # The reader waited on the process before pushing None, so returncode is set.
                                raise RuntimeError(f'Native exited before replay acknowledgment (exit={p.returncode})' + native_exit())
                            if ack.get('type') == 'result':
                                if ack.get('num_turns') != 0 or ack.get('is_error'):
                                    raise _replay_refusal(ack, native_version, resolved[0], request.admission.used, stderr.tail())
                                break
                            if ack.get('type') == 'system' and ack.get('subtype') == 'init':
                                native_version = ack.get('claude_code_version')
                send(None)
                watch.stop()
                phase = 'response'
                assistants, results, stopped = [], [], False
                shown, notes, held = _ShownText(), [], ''
                rate_limit = rejected_reset = rejected_window = None
                tool_stream = _ToolStream(hermes_names)
                native_error = native_error_code = None
                streamed = fast = unfinished = False
                while True:
                    if not results and _answered(request.admission, stopped, native_error):
                        grace_end = time.monotonic() + RESULT_GRACE_S
                        if grace_end < deadline:
                            deadline, grace_cut = grace_end, True
                    try:
                        event = receive()
                    except (RuntimeError, TimeoutError):
                        if request.cancelled.is_set() or results or not _answered(request.admission, stopped, native_error):
                            raise
                        fast = unfinished = True  # the drain ends a native that hangs
                        break
                    if event is None:
                        unfinished = not results and _answered(request.admission, stopped, native_error)
                        break
                    kind = event.get('type')
                    if kind == 'assistant':
                        if event.get('error') or event.get('message', {}).get('error'):
                            detail = '\n'.join(b.get('text', '') for b in event.get('message', {}).get('content', []) if b.get('type') == 'text')
                            native_error, native_error_code = detail, event.get('error')
                        else:
                            assistants.append(event['message'])
                            stopped = stopped or request.admission.capture.unstreamed
                    elif kind == 'result':
                        results.append(event)
                        if _fast_eligible(event, request.admission, stopped, native_error):
                            fast = True
                            break
                    elif kind == 'rate_limit_event':
                        # Native reports the subscription window state in-stream;
                        # dropping it leaves quota policy (#43) with no signal.
                        summary = _rate_limit_summary(event)
                        if summary:
                            rate_limit = summary
                            observe_rate_limit(env, summary)
                        reset, window_headers = _rejected_rate_limit(event)
                        if reset is not None:
                            rejected_reset, rejected_window = reset, window_headers
                    elif kind == 'stream_event':
                        native = event['event']
                        if native['type'] != 'ping':
                            streamed = True
                        if native['type'] == 'message_stop':
                            stopped = True
                        delta = native.get('delta', {})
                        if held and native['type'] in ('content_block_start', 'message_stop'):
                            # Only text right before a tool call is a note. Anywhere else it is the API's filler on a
                            # reply that was cut short.
                            if (native.get('content_block') or {}).get('type') == 'tool_use':
                                notes.append(held)
                                yield self._chunk(kwargs['model'], {'content': shown.note(held)})
                            else:
                                yield self._chunk(kwargs['model'], {'reasoning_content': held})
                            held = ''
                        tool_deltas = tool_stream.deltas(native)
                        if tool_deltas:
                            yield self._chunk(kwargs['model'], {'tool_calls': tool_deltas})
                        elif delta.get('type') == 'text_delta':
                            yield self._chunk(kwargs['model'], {'content': shown.add(delta['text'])})
                        elif delta.get('type') == 'thinking_delta' and notes_only:
                            held += delta['thinking']
                            yield self._chunk(kwargs['model'], {})
                        elif delta.get('type') == 'thinking_delta':
                            yield self._chunk(kwargs['model'], {'reasoning_content': delta['thinking']})
                        elif (native.get('content_block') or {}).get('type') in ('thinking', 'redacted_thinking'):
                            # The summary arrives only once the thinking is over; Hermes says "Thinking" from here.
                            # An older Hermes ignores the field and sees the same empty chunk as below.
                            yield self._chunk(kwargs['model'], {'reasoning_started': True})
                        elif native['type'] not in ('message_stop', 'ping'):
                            # The model is working but has nothing to show: tool-call arguments (input_json_delta),
                            # thinking signatures, block boundaries. Hermes' stale detector only sees chunks, so
                            # without this a long tool call looks like a stall and the host kills a healthy request.
                            # A ping stays silent: it proves the connection is open, not that the model is working.
                            yield self._chunk(kwargs['model'], {})
                proc_returncode = None
                if fast:
                    with request.lock:
                        admission = request.admission
                        request.process = None
                        request.admission = None
                    _hand_off(p, admission, reader, stderr, slot, tmp)
                    p = slot = None
                else:
                    p.wait(timeout=max(.1, deadline-time.monotonic()))
                    reader.join(timeout=1)
                    proc_returncode, admission = p.returncode, request.admission
                if request.cancelled.is_set():
                    raise RuntimeError('Claude request cancelled')
                native_assistants = assistants
                if admission.used:
                    if admission.status != 200 or not admission.capture.complete:
                        # Native's last error is the admission denial; name the first attempt's outcome so reports are diagnosable.
                        failure = ''
                        if admission.failure:
                            failure = f', relay failure {admission.failure}'
                            if admission.failure_source:
                                failure += f' during {admission.failure_source}'
                        first = f'first upstream attempt: status {admission.status}, capture ' + ('complete' if admission.capture.complete else 'incomplete') + failure + f', native retries denied: {admission.denied}'
                        if admission.error_text():
                            first += ', upstream said: ' + admission.error_text()[:500]
                        # The first attempt's real HTTP status; a 200 cut short or a relay failure has none.
                        status = admission.status if isinstance(admission.status, int) and admission.status >= 400 else \
                            STREAM_ERROR_STATUS.get(str(admission.capture.error.get('type')))
                        said, failed = native_error, admission.failure
                        if failed and said and 'ANTHROPIC_BASE_URL' in said:
                            # Native saw only this relay hang up and blames "the gateway", which is this relay.
                            said = ('Could not reach ' if admission.failure_source == 'upstream_connect' else 'Lost the connection to ') + str(admission.upstream.hostname)
                        elif not failed and not said and status is None:
                            said = f'Claude Code exited ({proc_returncode}) before the answer was complete'  # native_exit() adds stderr
                        elif not failed and admission.status == 200 and not admission.capture.error:
                            failed = 'IncompleteRead'  # the stream just stopped, with no fault to name
                        message = f'Incomplete upstream response ({first})' + (': ' + said if said else '')
                        phrase = transport_phrase(failed)
                        if phrase and phrase not in message.lower():
                            # Keep the transport class visible to core's message-based classifier.
                            message += f' [{phrase}]'
                        raise ClaudeAPIError(message + native_exit(), status, request_id=admission.request_id,
                                             resets_at=admission.reset_at, plan_window=admission.plan_window, cli=resolved[0])
                    assistants = [admission.capture.message]
                    stopped = True
                native_failure_handled = admission.denied or (admission.used and assistants[0].get('stop_reason') == 'refusal')
                if native_error and not native_failure_handled:
                    # A native that died after its error event, before any result, says why on stderr.
                    crashed = native_exit() if proc_returncode != 0 and not results else ''
                    if native_error_code == 'authentication_failed' and not admission.used:
                        # No usable login where Hermes runs native: it refuses before any upstream request; only its /api/hello pre-flight reaches the relay.
                        # Name what was tried: bot surfaces resolve a different environment than the user's shell (#47).
                        # The child's own HOME, not Hermes': that is where native looked for ~/.claude.
                        home = env.get('HOME') or env.get('USERPROFILE')
                        login = env.get('CLAUDE_CONFIG_DIR') or str((Path(home) if home else Path.home()) / '.claude')
                        # Private fork: native's stderr comes from NativeStderr, even when native exited cleanly.
                        if not crashed:
                            stderr.thread.join(timeout=1)
                            crashed = f' (native stderr tail: {stderr.tail()})' if stderr.tail() else ''
                        # A concurrent process may have won the OAuth refresh. Retry locally once before
                        # any output or upstream use: offline status can be stale, so keep the final login hint.
                        # Private proxy mode uses no local login, so it neither probes the pool, retries a refresh,
                        # nor names a Claude sign-in.
                        rotate = proxy_key is None and self._login and pool_has_another_login(self._login)
                        if (proxy_key is None and (rotate or (first and not streamed and not assistants))
                                and login_confirmed_signed_in(resolved, env)):
                            if not rotate:
                                retry_refresh = True
                                return True
                            raise ClaudeAPIError(
                                f'Native authentication error (login verified signed in; native: {native_error}; '
                                f'cli: {resolved[0]}; login: {login})' + crashed, 401)
                        hint = (PROXY_AUTH_HINT if proxy_key is not None
                                else logged_out_message(resolved[0], env.get('CLAUDE_CONFIG_DIR'), pooled=bool(self._login)))
                        raise ClaudeCodeLoggedOut(f'{hint} (native: {native_error}; cli: {resolved[0]}; login: {login})' + crashed, hint)
                    native_status = NATIVE_ERROR_STATUS.get(str(native_error_code))
                    if native_error_code == 'rate_limit' and rejected_reset is not None:
                        raise ClaudeAPIError('Native API error: ' + native_error + crashed, native_status,
                                             resets_at=rejected_reset, plan_window=rejected_window)
                    raise ClaudeAPIError('Native API error: ' + native_error + crashed, native_status, cli=resolved[0])
                if unfinished:
                    # Private fork: native's stderr tail feeds failure messages only and is never logged (NativeStderr).
                    logger.warning('Claude Code %s after a complete answer, without its result line; the answer is kept',
                                   'hung' if fast else f'exited ({proc_returncode})')
                    results = [{'subtype': 'success'}]
                if len(results) != 1 or not assistants or not stopped:
                    raise RuntimeError('Incomplete native response: assistant, message_stop and one result required' + native_exit())
                final = results[0]
                blocks = [b for a in assistants for b in a['content']]
                calls = []
                for block in blocks:
                    if block.get('type') == 'tool_use':
                        block['name'], name = offered_tool_name(block['name'], hermes_names)
                        calls.append({'id': block['id'], 'type': 'function', 'function': {'name': name, 'arguments': json.dumps(block['input'], separators=(',', ':'), allow_nan=False)}})
                refused = any(a.get('stop_reason') == 'refusal' for a in assistants)
                parsed_calls = list(calls)
                # A call whose arguments did not parse (cut at max_tokens, or invalid streamed JSON) reaches Hermes with
                # its raw arguments and finish length: Hermes never runs a call from a length reply, it re-sends the
                # request with a larger output cap (#164, #221). A refused call stays out (below).
                unparsed = [] if refused or not admission.used else admission.capture.unparsed_calls
                for call_id, native_name, raw in unparsed:
                    calls.append({'id': call_id, 'type': 'function', 'function': {'name': offered_tool_name(native_name or '', hermes_names)[1], 'arguments': raw}})
                if unparsed and not any(a.get('stop_reason') == 'max_tokens' for a in assistants):
                    # Not a cut: the API streamed invalid JSON. This conversation's next requests buffer and validate.
                    _buffer_tool_input(session_id)
                # Native answers a call it cannot parse locally, which sets a follow-up turn --max-turns 1 stops
                # (error_max_turns, exit 1): the same boundary as a kept call.
                turn_with_calls = bool(calls) or bool(admission.capture.unparsed)
                boundary = turn_with_calls and final.get('subtype') == 'error_max_turns' and (fast or proc_returncode == 1)
                if not boundary and not unfinished and not native_failure_handled and ((not fast and proc_returncode != 0) or final.get('is_error') or final.get('subtype') != 'success'):
                    raise RuntimeError('Native request failed: ' + str(final.get('subtype')))
                usage = assistants[0]['usage'] if admission.used else final.get('usage')
                if not isinstance(usage, dict) or not all(isinstance(usage.get(k), (int, float)) for k in ('input_tokens', 'output_tokens')):
                    raise RuntimeError('Native result missing complete token usage')
                final_text = _ShownText()
                for b in blocks:
                    if b.get('type') == 'text':
                        final_text.add(b.get('text', ''))
                    elif b.get('type') == 'thinking' and b.get('thinking') in notes:
                        final_text.note(b['thinking'])
                text, emitted = final_text.text, shown.text
                thinking = ''.join(b.get('thinking', '') for b in blocks if b.get('type') == 'thinking' and b.get('thinking') not in notes) or None
                # With `updates` a reasoning block is empty by design; its signature says that Claude did think.
                thought = thinking or notes_only and any(b.get('signature') for b in blocks if b.get('type') == 'thinking')
                if not text and not thought and not calls:
                    result_text = final.get('result')
                    refusal_details = next((a['stop_details'] for a in assistants if isinstance(a.get('stop_details'), dict)), {})
                    logger.warning(
                        'Claude native empty completion model=%s native_message=%s upstream_request=%s upstream_used=%s upstream_status=%s blocked_requests=%s capture_complete=%s native_assistants=%s native_block_types=%s accepted_block_types=%s stop_reasons=%s refusal_category=%s refusal_has_explanation=%s result_subtype=%s result_chars=%s output_tokens=%s output_limit=%s effort=%s thinking=%s stop_count=%s tool_count=%s frame_count=%s last_frame_types=%s exit_code=%s',
                        kwargs['model'], assistants[-1].get('id'), admission.request_id,
                        admission.used, admission.status, admission.denied, admission.capture.complete,
                        len(native_assistants),
                        [b.get('type') for a in native_assistants for b in a.get('content', [])],
                        [b.get('type') for b in blocks],
                        [a.get('stop_reason') for a in assistants],
                        refusal_details.get('category'), bool(refusal_details.get('explanation')),
                        final.get('subtype'),
                        len(result_text) if isinstance(result_text, str) else 0,
                        usage['output_tokens'], parsed.get('max_tokens'),
                        parsed.get('output_config', {}).get('effort'),
                        parsed.get('thinking', {}).get('type'),
                        len(parsed.get('stop_sequences') or []), len(manifest), len(frames),
                        [b.get('type') for b in frames[-1]['message']['content']], proc_returncode,
                    )
                if emitted != text:
                    if text.startswith(emitted):
                        yield self._chunk(kwargs['model'], {'content': text[len(emitted):]})
                    else:
                        raise RuntimeError('Native final text differs from incremental stream')
                # A turn of thinking alone (no text, no tool call) is Claude stalling, not answering. Hermes promotes a
                # reasoning-only `stop` to the final answer, which ends the tool loop; left empty, its empty-response
                # recovery nudges the model on, as before summarized display. The signed thinking still replays.
                message = {'role': 'assistant', 'content': text or None, 'tool_calls': calls or None,
                           'reasoning_content': thinking if text or calls else None}
                carrier = {'type': CARRIER, 'version': 1, 'messages': assistants, 'projection': projection({**message, 'tool_calls': parsed_calls or None})}
                message['reasoning_details'] = [carrier]
                # An upstream refusal is Hermes' content_filter, as core's Anthropic transport maps it (even with a tool
                # call cut off by the classifier, which must not run): terminal, one fallback try, never retried as an
                # empty reply. Its reason rides stop_details, not a content block.
                if refused:
                    details = next((a['stop_details'] for a in assistants if isinstance(a.get('stop_details'), dict)), {})
                    explanation, category = details.get('explanation'), details.get('category')
                    reason = (explanation.strip() if isinstance(explanation, str) and explanation.strip() else
                              f'provider refusal category: {category}' if isinstance(category, str) and category else None)
                    # The request id is what Anthropic support needs to look a refusal up (#341).
                    request_id = _request_id(admission.request_id)
                    logger.warning('Claude refused the request: model=%s request_id=%s category=%s', kwargs['model'], request_id, category)
                    message['refusal'] = f'{reason or "provider refusal"} (request_id={request_id})' if request_id else reason
                    # The cut-off call stays out of what Hermes acts on: Hermes promotes a refusal to the text it shows
                    # only when nothing else is in the message, so with the call kept the user read "no explanation".
                    # The carrier above still holds native's turn as sent, refused tool_use included.
                    message['tool_calls'], calls = None, []
                inp = usage['input_tokens'] + usage.get('cache_read_input_tokens', 0) + usage.get('cache_creation_input_tokens', 0)
                normalized_usage = {'prompt_tokens': inp, 'completion_tokens': usage['output_tokens'], 'total_tokens': inp + usage['output_tokens'], 'prompt_tokens_details': {'cached_tokens': usage.get('cache_read_input_tokens', 0)}, 'cache_creation_input_tokens': usage.get('cache_creation_input_tokens', 0), 'native_usage': usage,
                                    'completion_tokens_details': {'reasoning_tokens': usage.get('output_tokens_details', {}).get('thinking_tokens', 0)},
                                    'native_cost': {'total_cost_usd': final.get('total_cost_usd'), 'modelUsage': final.get('modelUsage')}}
                # The tier each cache write was granted at, where core reads it: Hermes sends this route no cache marker,
                # so without it /context can only assume 30 minutes.
                if tiers := cache_write_tiers(usage):
                    normalized_usage['cache_creation'] = tiers
                normalized_usage['native_admission'] = {'upstream_requests': int(admission.used), 'blocked_requests': admission.denied, 'request_id': admission.request_id}
                if rate_limit:
                    normalized_usage['native_admission']['rate_limit'] = rate_limit
                if admission.unrestored:
                    normalized_usage['native_admission']['unrestored'] = admission.unrestored
                finish = 'content_filter' if refused else 'length' if unparsed else 'tool_calls' if calls else ('length' if any(a.get('stop_reason') in ('max_tokens', 'model_context_window_exceeded') for a in assistants) else 'stop')
                # Claude's message names the model an alias (`opus`) resolved to; core reads a stream's from its last chunk.
                answered = assistants[-1].get('model') or kwargs['model']
                response = obj({'id': assistants[-1].get('id', 'claude-native'), 'model': answered, 'object': 'chat.completion', 'choices': [{'index': 0, 'finish_reason': finish, 'message': message}], 'usage': normalized_usage})
                # Calls already streamed are not repeated; a refused one gets only what makes its arguments parse.
                late = tool_stream.close_refused() if refused else [
                    dict(tc, index=len(tool_stream.slots) + i) for i, tc in enumerate(c for c in calls if not tool_stream.streamed(c['id']))]
                chunk = self._chunk(answered, {'content': None, 'tool_calls': late or None, 'reasoning_details': [carrier], **({'refusal': message['refusal']} if refused else {})}, finish, normalized_usage)
                chunk._response = response
                # Fast return removes these per-request files while native drains: safe on POSIX;
                # ignore_cleanup_errors already tolerates files still held open on Windows.
                yield chunk
        finally:
            try:
                if watch is not None:
                    watch.stop()
                if retry_refresh:
                    request.stop_attempt()
                else:
                    request.cancel()
                if p is not None and request.settling is not None and unreaped(p):
                    # The caller has its cancel error now; the slot frees when this native has exited.
                    _hand_off(p, request.admission, reader, stderr, slot, tmp, request.settling)
                    p = slot = request.admission = None
                if request.admission is not None:
                    request.admission.close()
                if p is not None:
                    try:
                        p.wait(timeout=5)
                    except subprocess.TimeoutExpired:  # must not replace the error already raised
                        logger.warning('Claude Code (pid %s) is still running after it was stopped', p.pid)
                    shutil.rmtree(tmp, ignore_errors=True)  # what Windows would not delete while native had it open
                    if reader is not None:
                        reader.join(timeout=5)
                    # cancel() kills the tree only while native lives, so a descendant that inherited stderr can outlive
                    # native and hold the pipe open. Nothing here signals it: native is reaped by now, and its pid may
                    # already name an unrelated process group. Stopping the drain instead ends the thread and closes
                    # the pipe; the descendant's later stderr writes then fail (EPIPE or SIGPIPE). On Windows stop()
                    # cannot end a drain that a straggler still holds (see NativeStderr._drain); both joins stay bounded.
                    stderr.stop(timeout=5)
                    _close_pipes(p, reader, 'stdin', 'stdout')
            finally:
                if slot is not None:
                    slot.release()
                if retry_refresh:
                    with request.lock:
                        request.process = request.admission = None

    @staticmethod
    def _chunk(model, delta, finish=None, usage=None):
        return obj({'id': 'claude-native', 'model': model, 'object': 'chat.completion.chunk', 'choices': [{'index': 0, 'delta': {'content': None, 'tool_calls': None, 'reasoning_details': None, **delta}, 'finish_reason': finish}], 'usage': usage})
