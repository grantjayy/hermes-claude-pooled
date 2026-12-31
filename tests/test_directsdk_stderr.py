"""Native's stderr reaches the failure message: its exit code and a bounded, redacted tail.

Every native here is a fake CLI script; no credential, network or real Claude Code is used.
"""
import json
import re
import os
import signal
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

import directsdk
from directsdk_setup import LOGGED_OUT_HINT
from test_directsdk import FAKE, _wait_gone
from test_finished_answer import ask  # noqa: F401  (fixture)

# A replayed history: the first user frame waits for native's zero-turn acknowledgment.
HISTORY = [{'role': 'user', 'content': 'first'}, {'role': 'assistant', 'content': 'ok'},
           {'role': 'user', 'content': 'second'}]


def _client(tmp_path, script, **env):
    native = tmp_path / 'native.py'
    native.write_text(script)
    return directsdk.Client(command=[sys.executable, str(native)],
                            env={'PATH': os.defpath, 'HOME': str(tmp_path), **env})


def _exits_before_ack(stderr_expr, code):
    """Reads the first replay frame, writes ``stderr_expr`` to stderr, exits ``code`` without acknowledging."""
    return ('import sys\nsys.stdin.readline()\n'
            f'sys.stderr.buffer.write({stderr_expr})\nsys.stderr.flush()\nsys.exit({code})\n')


def _failure(tmp_path, script, messages=HISTORY, expected=RuntimeError):
    client = _client(tmp_path, script)
    try:
        with pytest.raises(expected) as raised:
            client.create(model='sonnet', messages=messages)
    finally:
        client.close()
    return raised.value


def _tail(message):
    head, marker, rest = str(message).rpartition('native stderr tail: ')
    assert marker, message
    assert rest.endswith(')')
    return rest[:-1]


def test_exit_before_replay_ack_names_exit_code_and_stderr(tmp_path):
    error = _failure(tmp_path, _exits_before_ack("b'boom: test stderr\\n'", 3))
    assert str(error).startswith('Native exited before replay acknowledgment')
    assert 'native exit code 3' in str(error)
    assert _tail(error) == 'boom: test stderr'


def test_unacknowledged_replay_names_what_came_back_and_the_stderr_tail(tmp_path):
    """Private fork: upstream's replay refusal takes its stderr text from NativeStderr, as every native failure does."""
    ack = json.dumps({'type': 'result', 'subtype': 'success', 'is_error': False, 'num_turns': 1, 'result': 'ran'})
    script = ('import sys, time\nsys.stdin.readline()\n'
              "sys.stderr.write('refused: fixture\\n')\nsys.stderr.flush()\ntime.sleep(.5)\n"
              f'print({ack!r}, flush=True)\ntime.sleep(60)\n')
    error = _failure(tmp_path, script)
    assert str(error).startswith('Native history replay not supported: expected zero-turn acknowledgment, got num_turns 1')
    assert _tail(error) == 'refused: fixture'


def test_stderr_tail_keeps_only_the_last_4096_bytes(tmp_path):
    lines = b''.join(b'line-%04d %s\n' % (i, b'x' * 40) for i in range(10_240 // 51 + 1))
    assert len(lines) > 10_000
    script = 'LINES = ' + repr(lines) + '\n' + _exits_before_ack('LINES', 3)
    error = _failure(tmp_path, script)
    # 51-byte lines: the last 4096 bytes hold 80 whole lines plus a partial one, which is dropped.
    assert _tail(error) == '\\n'.join(lines.decode().splitlines()[-80:])
    assert 'line-0000' not in str(error)


def test_a_secret_cut_by_the_tail_bound_is_dropped_with_its_partial_line(tmp_path):
    secret = b'leading sk-ant-' + b'S' * 200 + b'\n'
    rest = b'r' * (4096 - 100 - 1) + b'\n'  # the 4096-byte cut lands 100 bytes into the secret's line
    script = 'DATA = ' + repr(b'x' * 5000 + b'\n' + secret + rest) + '\n' + _exits_before_ack('DATA', 3)
    error = _failure(tmp_path, script)
    assert 'SSSS' not in str(error)
    assert _tail(error) == 'r' * (4096 - 100 - 1)


def test_stderr_tail_strips_bearer_tokens_and_anthropic_keys(tmp_path):
    # Assembled at runtime: tools that scrub key-shaped literals would otherwise rewrite this fixture.
    key = 'sk' + '-ant-' + 'xyz_1-2'
    line = f'auth header Bearer abc and key {key} end\n'.encode()
    error = _failure(tmp_path, _exits_before_ack(repr(line), 3))
    assert 'abc' not in _tail(error) and key not in str(error) and 'xyz_1-2' not in str(error)
    assert _tail(error) == 'auth header  and key  end'


def test_newlines_in_the_tail_become_escaped_and_the_tail_is_stripped(tmp_path):
    error = _failure(tmp_path, _exits_before_ack("b'\\n  first\\r\\nsecond\\n\\n'", 3))
    assert _tail(error) == 'first\\nsecond'


def test_nonzero_exit_without_a_result_names_exit_code_and_stderr(tmp_path):
    script = ('import sys\nsys.stdin.readline()\n'
              "sys.stderr.write('crashed: fixture\\n')\nsys.stderr.flush()\nsys.exit(5)\n")
    error = _failure(tmp_path, script, messages=[{'role': 'user', 'content': 'go'}])
    assert str(error).startswith('Incomplete native response: assistant, message_stop and one result required')
    assert 'native exit code 5' in str(error)
    assert _tail(error) == 'crashed: fixture'


def test_incomplete_upstream_response_keeps_status_and_adds_exit_code_and_stderr(tmp_path):
    class Peer(BaseHTTPRequestHandler):
        def log_message(self, *args): pass
        def do_POST(self):
            self.rfile.read(int(self.headers['Content-Length']))
            body = b'{"type":"error","error":{"type":"overloaded_error","message":"fixture overloaded"}}'
            self.send_response(529); self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(body))); self.end_headers(); self.wfile.write(body)
    peer = ThreadingHTTPServer(('127.0.0.1', 0), Peer)
    thread = threading.Thread(target=peer.serve_forever, daemon=True)
    thread.start()
    script = '''import json, os, sys, urllib.request, urllib.error
sys.stdin.readline()
try: urllib.request.urlopen(os.environ["ANTHROPIC_BASE_URL"] + "/v1/messages", data=b"{}", timeout=5)
except urllib.error.HTTPError: pass
sys.stderr.write("upstream refused: fixture\\n"); sys.stderr.flush()
print(json.dumps({"type": "result", "subtype": "error", "is_error": True}), flush=True)
sys.exit(2)
'''
    native = tmp_path / 'native.py'
    native.write_text(script)
    client = directsdk.Client(command=[sys.executable, str(native)],
                              env={'PATH': os.defpath, 'HOME': str(tmp_path),
                                   'ANTHROPIC_BASE_URL': f'http://127.0.0.1:{peer.server_port}'})
    try:
        with pytest.raises(directsdk.ClaudeAPIError) as raised:
            client.create(model='sonnet', messages=[{'role': 'user', 'content': 'go'}])
    finally:
        client.close(); peer.shutdown(); thread.join(); peer.server_close()
    assert str(raised.value).startswith('Incomplete upstream response (first upstream attempt: status 529')
    assert raised.value.status_code == 529
    assert 'native exit code 2' in str(raised.value)
    assert _tail(raised.value) == 'upstream refused: fixture'


def test_healthy_turn_with_stderr_noise_succeeds(tmp_path):
    """More noise than an OS pipe buffer holds: native would block on stderr if nothing drained it."""
    from test_directsdk import Contract

    noisy = FAKE.replace('rows=[]', "sys.stderr.write('native noise\\n' * 20000); sys.stderr.flush()\nrows=[]", 1)
    assert noisy != FAKE
    client = _client(tmp_path, noisy)
    try:
        result = client.create(**Contract().request())
    finally:
        client.close()
    assert result.choices[0].finish_reason == 'tool_calls'
    assert result.choices[0].message.tool_calls[0].function.name == 'probe'


def test_native_that_dies_before_reading_its_input_names_exit_code_and_stderr(tmp_path):
    """A first frame larger than any OS pipe buffer cannot be written once native has exited."""
    script = "import sys\nsys.stderr.write('startup crash: fixture\\n'); sys.stderr.flush()\nsys.exit(4)\n"
    # The write error keeps its type (BrokenPipeError on POSIX, EINVAL on Windows); only the message grows.
    error = _failure(tmp_path, script, messages=[{'role': 'user', 'content': 'x' * 2_000_000}], expected=OSError)
    assert 'native exit code 4' in str(error)
    assert _tail(error) == 'startup crash: fixture'


@pytest.mark.parametrize('code, expected, prefix', [
    ('rate_limit', directsdk.ClaudeAPIError, 'Native API error: fixture native error'),
    ('authentication_failed', directsdk.ClaudeCodeLoggedOut, f'{LOGGED_OUT_HINT} (native: fixture native error)'),
])
def test_native_error_then_exit_without_a_result_names_exit_code_and_stderr(tmp_path, code, expected, prefix):
    """Native reports an error event, then dies before its result. The error keeps its type, text and status."""
    event = {'type': 'assistant', 'error': code,
             'message': {'content': [{'type': 'text', 'text': 'fixture native error'}]}}
    script = ('import sys\nsys.stdin.readline()\n'
              "sys.stderr.write('boom: fixture\\n'); sys.stderr.flush()\n"
              f'print({json.dumps(event)!r}, flush=True)\nsys.exit(3)\n')
    error = _failure(tmp_path, script, messages=[{'role': 'user', 'content': 'go'}], expected=expected)
    tail = ' (native exit code 3, native stderr tail: boom: fixture)'
    assert str(error).endswith(tail)
    head = str(error)[:-len(tail)]
    if expected is directsdk.ClaudeCodeLoggedOut:
        # Upstream names the sign-in, the CLI and the login directory it tried (#47).
        assert re.fullmatch(re.escape(LOGGED_OUT_HINT) + r' Sign in with .+'
                            + re.escape(prefix[len(LOGGED_OUT_HINT):-1] + '; cli: ') + r'.+; login: .+\.claude\)',
                            head, re.S)
    else:
        assert head == prefix
    assert error.status_code == directsdk.NATIVE_ERROR_STATUS[code]


@pytest.fixture
def killpg_calls(monkeypatch):
    """Records every process-group kill sent after native was reaped, and sends nothing. Once native is reaped, its
    pid can name an unrelated group. A kill of our own exited-but-unreaped group is safe (upstream #106): the
    unreaped leader still pins the group id, so it is not recorded."""
    from types import SimpleNamespace

    calls = []

    def record(pgid, sig):
        if not directsdk.unreaped(SimpleNamespace(pid=pgid)):  # 0.4.0 moved it to process_tree
            calls.append((pgid, sig))

    monkeypatch.setattr(os, 'killpg', record, raising=False)
    return calls


@pytest.mark.skipif(os.name == 'nt', reason='Windows select() takes only sockets; a straggler there keeps the blocking drain until it exits')
@pytest.mark.parametrize('own_session', [False, True], ids=['in-native-group', 'own-session'])
def test_stderr_drain_ends_when_an_exited_native_leaves_a_descendant(tmp_path, monkeypatch, killpg_calls, own_session):
    """A descendant inherits stderr but not stdout and outlives native, in native's group or in a session of its
    own. Cleanup must end the drain and close the pipe without signalling anything by the reaped native's pid."""
    import psutil

    drains = []

    class Observed(directsdk.NativeStderr):
        def __init__(self, pipe):
            super().__init__(pipe)
            drains.append(self)

    monkeypatch.setattr(directsdk, 'NativeStderr', Observed)
    pids = tmp_path / 'pids.json'
    script = ('import json, os, subprocess, sys\nsys.stdin.readline()\n'
              'child = subprocess.Popen([sys.executable, "-c", "import signal; signal.pause()"], '
              f'stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, start_new_session={own_session})\n'
              f'open({str(pids)!r}, "w").write(json.dumps([os.getpid(), child.pid]))\n'
              "sys.stderr.write('parent crash\\n'); sys.stderr.flush()\nsys.exit(3)\n")
    try:
        error = _failure(tmp_path, script)
        native, child = json.loads(pids.read_text())
        # The topology under test: the child still holds stderr, in native's group or in its own.
        assert psutil.Process(child).status() != psutil.STATUS_ZOMBIE
        assert os.getpgid(child) == (child if own_session else native)
        assert killpg_calls == []
        assert not drains[0].thread.is_alive()
        assert drains[0]._pipe.closed
        assert 'native exit code 3' in str(error) and _tail(error) == 'parent crash'
    finally:
        # Cleanup leaves the descendant running by design; it is this test's own fake, so end it here.
        if pids.exists():
            child = json.loads(pids.read_text())[1]
            os.kill(child, signal.SIGKILL)
            assert _wait_gone(child)
        for drain in drains:
            drain.thread.join(5)


# A complete plain-text turn: one text block, a successful result and native exit code 0.
PLAIN = FAKE.replace('if len(rows)>1:', "blocks=[b for b in blocks if b['type']=='text']\nif len(rows)>1:", 1)


def test_healthy_turn_whose_drain_lags_cleanup_signals_nothing(tmp_path, monkeypatch, killpg_calls):
    """Native exits 0 and is reaped before its drain thread runs (a scheduling lag, held here by a barrier).
    Its pid is then free for reuse, so cleanup must not signal by it, and the drain must still end at EOF."""
    from test_directsdk import Contract

    assert PLAIN != FAKE
    release = threading.Event()
    drains = []

    class Lagging(directsdk.NativeStderr):
        def __init__(self, pipe):
            super().__init__(pipe)
            drains.append(self)

        def _drain(self):
            release.wait()
            super()._drain()

        def stop(self, timeout):
            # The lag lasts until cleanup starts on the drain, after native has been reaped.
            release.set()
            super().stop(timeout)

    monkeypatch.setattr(directsdk, 'NativeStderr', Lagging)
    client = _client(tmp_path, PLAIN)
    try:
        result = client.create(**Contract().request())
    finally:
        release.set()
        client.close()
    assert killpg_calls == []
    assert result.choices[0].finish_reason == 'stop'
    assert result.choices[0].message.content == 'hello\n'
    assert not drains[0].thread.is_alive()
    assert drains[0]._pipe.closed



def test_a_kept_answer_never_logs_native_stderr(ask, caplog):
    """Upstream logs native's stderr when it keeps an answer Claude Code never closed with its result line. Here the
    stderr tail feeds failure messages only (NativeStderr) and never reaches a log."""
    import logging
    from test_finished_answer import said

    with caplog.at_level(logging.WARNING, logger=directsdk.logger.name):
        chunks = ask("sys.stderr.write('fixture native stderr\\n'); sys.stderr.flush(); os._exit(1)")
    assert said(chunks) == 'the whole answer'
    assert any('without its result line' in record.getMessage() for record in caplog.records)
    assert not any('fixture native stderr' in record.getMessage() for record in caplog.records)



@pytest.mark.skipif(os.name == 'nt', reason='Windows select() takes only sockets; a straggler there keeps the blocking drain until it exits')
def test_the_fast_hand_off_ends_a_stderr_drain_a_descendant_still_holds(ask, tmp_path, monkeypatch):
    """A clean answer returns at native's result line and the hand-off reaps native later. A descendant that inherited
    stderr outlives native: the hand-off must still end the drain and close the pipe (NativeStderr.stop)."""
    import time
    from test_finished_answer import said

    drains = []

    class Observed(directsdk.NativeStderr):
        def __init__(self, pipe):
            super().__init__(pipe)
            drains.append(self)

    monkeypatch.setattr(directsdk, 'NativeStderr', Observed)
    pids = tmp_path / 'descendant'
    ending = ('import subprocess\n'
              "child = subprocess.Popen([sys.executable, '-c', 'import signal; signal.pause()'], stdin=subprocess.DEVNULL,"
              ' stdout=subprocess.DEVNULL, start_new_session=True)\n'
              f'open({str(pids)!r}, "w").write(str(child.pid))\n'
              "out({'type': 'result', 'subtype': 'success', 'is_error': False, 'num_turns': 1,"
              " 'usage': {'input_tokens': 1, 'output_tokens': 4}})\n"
              'sys.exit(0)\n')
    try:
        chunks = ask(ending)
        assert said(chunks) == 'the whole answer'
        end = time.monotonic() + 15
        while drains[0].thread.is_alive():
            assert time.monotonic() < end, 'the hand-off left the stderr drain running behind a descendant'
            time.sleep(0.05)
        assert drains[0]._pipe.closed
    finally:
        if pids.exists():
            os.kill(int(pids.read_text()), signal.SIGKILL)
            assert _wait_gone(int(pids.read_text()))



def test_a_kept_answer_from_a_hung_claude_logs_no_idle_timeout(ask, caplog):
    """Upstream shortens the deadline to its result grace once the answer is complete, and keeps the answer when
    Claude Code hangs. The fork's idle-timeout ERROR is for a stalled turn, so this path must not log it."""
    import logging
    from test_finished_answer import said

    with caplog.at_level(logging.WARNING, logger=directsdk.logger.name):
        chunks = ask('time.sleep(60)')
    assert said(chunks) == 'the whole answer'
    assert any('hung after a complete answer' in record.getMessage() for record in caplog.records)
    assert not any('idle timeout' in record.getMessage() for record in caplog.records)


def test_a_stalled_claude_still_logs_the_idle_timeout(tmp_path, caplog):
    """Guard: a turn that never answers still logs the fork's idle-timeout diagnosis with the real limit."""
    import logging

    native = tmp_path / 'native.py'
    native.write_text('import sys, time\nsys.stdin.readline()\ntime.sleep(60)\n')
    client = directsdk.Client(command=[sys.executable, str(native)], env={'PATH': os.defpath, 'HOME': str(tmp_path)},
                              timeout=1)
    try:
        with caplog.at_level(logging.ERROR, logger=directsdk.logger.name), pytest.raises(TimeoutError):
            client.create(model='sonnet', messages=[{'role': 'user', 'content': 'go'}])
    finally:
        client.close()
    assert any('Claude native idle timeout' in record.getMessage() and 'idle_limit_s=1 ' in record.getMessage()
               for record in caplog.records)
