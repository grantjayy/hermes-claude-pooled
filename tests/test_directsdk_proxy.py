import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import sys
import threading
import urllib.request
import socket

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from admission import Admission
from directsdk_setup import proxy_routing


def _proxy_env(url='http://127.0.0.1:8080', key='fixture-key', **extra):
    return {'CLAUDE_SUBSCRIPTION_DIRECTSDK_PROXY_URL': url,
            'CLAUDE_SUBSCRIPTION_DIRECTSDK_PROXY_KEY': key, **extra}


def test_proxy_routing_requires_both_values_and_validates_loopback():
    with pytest.raises(ValueError, match='together'):
        proxy_routing({'CLAUDE_SUBSCRIPTION_DIRECTSDK_PROXY_URL': '', 'CLAUDE_SUBSCRIPTION_DIRECTSDK_PROXY_KEY': ''})
    with pytest.raises(ValueError, match='together'):
        proxy_routing({'CLAUDE_SUBSCRIPTION_DIRECTSDK_PROXY_URL': 'http://127.0.0.1:8080'})
    with pytest.raises(ValueError, match='together'):
        proxy_routing({'CLAUDE_SUBSCRIPTION_DIRECTSDK_PROXY_KEY': 'fixture-key'})
    with pytest.raises(ValueError, match='loopback'):
        proxy_routing({'CLAUDE_SUBSCRIPTION_DIRECTSDK_PROXY_URL': 'http://proxy.invalid:8080', 'CLAUDE_SUBSCRIPTION_DIRECTSDK_PROXY_KEY': 'fixture-key'})
    for key in ('fixture\nkey', 'fixture\rkey'):
        with pytest.raises(ValueError, match='newline'):
            proxy_routing(_proxy_env(key=key))
    with pytest.raises(ValueError, match='path'):
        proxy_routing({'CLAUDE_SUBSCRIPTION_DIRECTSDK_PROXY_URL': 'http://127.0.0.1:8080/v1', 'CLAUDE_SUBSCRIPTION_DIRECTSDK_PROXY_KEY': 'fixture-key'})


@pytest.mark.parametrize('url', [
    'https://localhost:8080', 'http://localhost:8080/', 'http://127.0.0.1:8080',
])
def test_proxy_routing_accepts_approved_loopback_urls(url):
    assert proxy_routing(_proxy_env(url=url))[0] == url


def test_proxy_routing_accepts_ipv6_loopback_when_available():
    try:
        selected, key, _ = proxy_routing(_proxy_env(url='http://[::1]:8080'))
    except OSError:
        pytest.skip('IPv6 is unavailable')
    assert (selected, key) == ('http://[::1]:8080', 'fixture-key')


@pytest.mark.parametrize('url', [
    'http://127.0.0.1:not-a-port', 'http://user@127.0.0.1:8080',
    'http://127.0.0.1:8080?fixture-url-secret', 'http://127.0.0.1:8080#fixture-url-secret',
    'http://127.0.0.1:8080/v1', 'http://[fixture-url-secret]:8080',
])
def test_proxy_routing_rejects_malformed_urls_without_echoing_input(url):
    with pytest.raises(ValueError) as exc:
        proxy_routing(_proxy_env(url=url))
    assert url not in str(exc.value)
    assert 'fixture-url-secret' not in str(exc.value)
    import traceback
    formatted=''.join(traceback.format_exception(exc.value))
    assert 'fixture-url-secret' not in formatted
    assert 'not-a-port' not in formatted


def test_proxy_routing_is_opt_in_and_does_not_mutate_input():
    source = {'CLAUDE_CODE_OAUTH_TOKEN': 'oauth-fixture', 'PATH': os.defpath}
    selected, key, child = proxy_routing(source)
    assert selected == 'https://api.anthropic.com'
    assert key is None
    assert child == source
    assert source == {'CLAUDE_CODE_OAUTH_TOKEN': 'oauth-fixture', 'PATH': os.defpath}

    configured = {
        'CLAUDE_SUBSCRIPTION_DIRECTSDK_PROXY_URL': 'http://127.0.0.1:8080/',
        'CLAUDE_SUBSCRIPTION_DIRECTSDK_PROXY_KEY': 'proxy-fixture',
        'CLAUDE_CODE_OAUTH_TOKEN': 'oauth-fixture',
    }
    before = dict(configured)
    selected, key, child = proxy_routing(configured)
    assert configured == before
    assert selected == 'http://127.0.0.1:8080/'
    assert key == 'proxy-fixture'
    assert child['ANTHROPIC_AUTH_TOKEN'] == 'proxy-fixture'
    assert 'CLAUDE_CODE_OAUTH_TOKEN' not in child
    assert 'CLAUDE_SUBSCRIPTION_DIRECTSDK_PROXY_KEY' not in child


def test_proxy_admission_replaces_auth_and_strips_api_key():
    seen = {}
    class Peer(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass
        def do_POST(self):
            seen.update({key.lower(): value for key, value in self.headers.items()})
            self.rfile.read(int(self.headers['Content-Length']))
            body = b'data: {"type":"message_start","message":{"id":"x","role":"assistant","content":[],"usage":{}}}\n\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"input_tokens":0,"output_tokens":0}}\n\ndata: {"type":"message_stop"}\n\n'
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
    peer = ThreadingHTTPServer(('127.0.0.1', 0), Peer)
    thread = threading.Thread(target=peer.serve_forever, daemon=True)
    thread.start()
    gate = Admission(f'http://127.0.0.1:{peer.server_port}', 1, proxy_key='proxy-fixture')
    try:
        request = urllib.request.Request(gate.url + '/v1/messages', data=b'{}', headers={
            'Authorization': 'Bearer oauth-fixture', 'x-api-key': 'api-fixture', 'Content-Type': 'application/json'})
        urllib.request.urlopen(request).read()
        assert seen['authorization'] == 'Bearer proxy-fixture'
        assert 'x-api-key' not in seen
    finally:
        gate.close()
        peer.shutdown()
        thread.join()
        peer.server_close()


def test_direct_admission_keeps_native_auth_mode():
    seen = {}
    class Peer(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass
        def do_POST(self):
            seen.update({key.lower(): value for key, value in self.headers.items()})
            self.rfile.read(int(self.headers['Content-Length']))
            body = b'data: {"type":"message_start","message":{"id":"x","role":"assistant","content":[],"usage":{}}}\n\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"input_tokens":0,"output_tokens":0}}\n\ndata: {"type":"message_stop"}\n\n'
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
    peer = ThreadingHTTPServer(('127.0.0.1', 0), Peer)
    thread = threading.Thread(target=peer.serve_forever, daemon=True)
    thread.start()
    gate = Admission(f'http://127.0.0.1:{peer.server_port}', 1)
    try:
        request = urllib.request.Request(gate.url + '/v1/messages', data=b'{}', headers={
            'Authorization': 'Bearer oauth-fixture', 'x-api-key': 'api-fixture', 'Content-Type': 'application/json'})
        urllib.request.urlopen(request).read()
        assert seen['authorization'] == 'Bearer oauth-fixture'
        assert seen['x-api-key'] == 'api-fixture'
    finally:
        gate.close()
        peer.shutdown()
        thread.join()
        peer.server_close()


def test_proxy_conflicting_api_auth_is_rejected():
    with pytest.raises(ValueError, match='ANTHROPIC_API_KEY'):
        proxy_routing({'CLAUDE_SUBSCRIPTION_DIRECTSDK_PROXY_URL': 'http://127.0.0.1:8080', 'CLAUDE_SUBSCRIPTION_DIRECTSDK_PROXY_KEY': 'fixture-key', 'ANTHROPIC_API_KEY': 'api-fixture'})


def test_proxy_failure_has_no_direct_fallback(tmp_path, monkeypatch):
    destinations = []
    real_connect = socket.create_connection
    def guarded(address, *args, **kwargs):
        destinations.append(address)
        host = address[0]
        if host not in ('127.0.0.1', '::1', 'localhost'):
            raise AssertionError(f'non-loopback destination: {host}')
        return real_connect(address, *args, **kwargs)
    monkeypatch.setattr(socket, 'create_connection', guarded)
    calls = []
    class Peer(BaseHTTPRequestHandler):
        def log_message(self, *args): pass
        def do_POST(self):
            calls.append(self.path)
            self.rfile.read(int(self.headers['Content-Length']))
            body = b'{"type":"error","error":{"type":"invalid_request_error","message":"proxy fixture rejected"}}'
            self.send_response(529); self.send_header('Content-Length', str(len(body)))
            self.send_header('Content-Type', 'application/json'); self.end_headers(); self.wfile.write(body)
    peer = ThreadingHTTPServer(('127.0.0.1', 0), Peer)
    thread = threading.Thread(target=peer.serve_forever, daemon=True); thread.start()
    native = tmp_path / 'native.py'
    native.write_text('''import json, os, sys, urllib.request, urllib.error
for line in sys.stdin:
    if json.loads(line).get("shouldQuery") is False: print(json.dumps({"type":"result","num_turns":0}), flush=True); continue
    break
for _ in range(2):
    try: urllib.request.urlopen(os.environ["ANTHROPIC_BASE_URL"]+"/v1/messages", data=b"{}", timeout=5)
    except urllib.error.HTTPError: pass
print(json.dumps({"type":"result","subtype":"error"}), flush=True)
''')
    env = _proxy_env(url=f'http://127.0.0.1:{peer.server_port}')
    try:
        from directsdk import Client, ClaudeAPIError
        client = Client(command=[sys.executable, str(native)], env=env)
        with pytest.raises(ClaudeAPIError, match='status 529') as failure:
            client.create(model='sonnet', messages=[{'role': 'user', 'content': 'fixture'}])
        assert failure.value.status_code == 529
        assert len(calls) == 1
        assert all(host in ('127.0.0.1', '::1', 'localhost') for host, _ in destinations)
        assert len(destinations) >= 1
    finally:
        client.close(); peer.shutdown(); thread.join(); peer.server_close()


@pytest.mark.parametrize('entrypoint', ['client', 'setup', 'discovery'])
@pytest.mark.parametrize('url,key', [('', ''), (None, 'fixture-key'),
    ('http://localhost:8080', None), ('http://[bad-fixture]:8080', 'fixture-key'),
    ('http://localhost:not-a-port', 'fixture-key'), ('http://user@localhost:8080', 'fixture-key'),
    ('http://localhost:8080?query', 'fixture-key'), ('http://localhost:8080#fragment', 'fixture-key'),
    ('http://localhost:8080/v1', 'fixture-key'), ('http://localhost:8080', 'fixture\nkey')])
def test_invalid_proxy_rejected_before_public_entrypoint_opens_relay(tmp_path, monkeypatch, entrypoint, url, key):
    import directsdk
    import directsdk_setup
    marker = tmp_path / 'spawned'
    native = tmp_path / 'native.py'
    native.write_text('from pathlib import Path\nPath(' + repr(str(marker)) + ').touch()\n')
    env = {'PATH': os.defpath, 'HOME': str(tmp_path), 'USERPROFILE': str(tmp_path)}
    if url is not None:
        env['CLAUDE_SUBSCRIPTION_DIRECTSDK_PROXY_URL'] = url
    if key is not None:
        env['CLAUDE_SUBSCRIPTION_DIRECTSDK_PROXY_KEY'] = key
    monkeypatch.setattr(os, 'environ', dict(env))
    opened = []
    def observe_admission(*args, **kwargs):
        opened.append(True)
        raise AssertionError('invalid proxy configuration opened a relay')
    # Every relay is built by directsdk_setup.relay (0.4.0), which names Admission there.
    monkeypatch.setattr(directsdk_setup, 'Admission', observe_admission)
    command = [sys.executable, str(native)]
    client = directsdk.Client(command=command)
    try:
        if entrypoint == 'client':
            with pytest.raises(ValueError):
                client.create(model='sonnet', messages=[{'role':'user','content':'fixture'}])
        elif entrypoint == 'setup':
            status = directsdk_setup.setup_status(command=command)
            assert not status['logged_in'] and status['login_command'] is None
        else:
            assert directsdk_setup.discover_models(command=command) is None
        assert not opened and not marker.exists()
        assert os.environ == env
    finally:
        client.close()


def test_proxy_key_is_not_in_error():
    with pytest.raises(ValueError) as exc:
        proxy_routing({'CLAUDE_SUBSCRIPTION_DIRECTSDK_PROXY_URL': 'http://127.0.0.1:8080/v1', 'CLAUDE_SUBSCRIPTION_DIRECTSDK_PROXY_KEY': 'secret-fixture-key'})
    assert 'secret-fixture-key' not in str(exc.value)


def _clear_proxy_variables(monkeypatch):
    for name in list(os.environ):
        if name.lower().endswith('_proxy'):
            monkeypatch.delenv(name, raising=False)


def test_https_proxy_never_tunnels_private_proxy_mode(monkeypatch):
    _clear_proxy_variables(monkeypatch)
    monkeypatch.setenv('HTTPS_PROXY', 'http://connect-proxy.invalid:3128')
    direct = Admission('https://localhost:8443', 1)
    private = Admission('https://localhost:8443', 1, proxy_key='fixture-key')
    try:
        # Control: the same environment selects the CONNECT tunnel for a direct-mode relay.
        assert direct.proxy == ('connect-proxy.invalid', 3128, None)
        assert private.proxy is None
    finally:
        direct.close()
        private.close()


def test_proxy_mode_ignores_https_proxy_and_sends_the_proxy_key(tmp_path, monkeypatch):
    tunnel = []
    class Connect(BaseHTTPRequestHandler):
        def log_message(self, *args): pass
        def do_CONNECT(self):
            tunnel.append(self.path); self.send_error(502)
        def do_POST(self):
            tunnel.append(self.path); self.send_error(502)
    seen = []
    class Peer(BaseHTTPRequestHandler):
        def log_message(self, *args): pass
        def do_POST(self):
            seen.append({key.lower(): value for key, value in self.headers.items()})
            self.rfile.read(int(self.headers['Content-Length']))
            usage = {'input_tokens': 1, 'output_tokens': 1}
            events = [
                {'type': 'message_start', 'message': {'id': 'm', 'role': 'assistant', 'model': 'sonnet', 'content': [], 'usage': usage}},
                {'type': 'content_block_start', 'index': 0, 'content_block': {'type': 'text', 'text': ''}},
                {'type': 'content_block_delta', 'index': 0, 'delta': {'type': 'text_delta', 'text': 'via proxy'}},
                {'type': 'content_block_stop', 'index': 0},
                {'type': 'message_delta', 'delta': {'stop_reason': 'end_turn'}, 'usage': usage},
                {'type': 'message_stop'},
            ]
            body = ''.join('data: ' + json.dumps(e) + '\n\n' for e in events).encode()
            self.send_response(200); self.send_header('Content-Type', 'text/event-stream')
            self.send_header('Content-Length', str(len(body))); self.end_headers(); self.wfile.write(body)
    servers = [ThreadingHTTPServer(('127.0.0.1', 0), handler) for handler in (Connect, Peer)]
    threads = [threading.Thread(target=server.serve_forever, daemon=True) for server in servers]
    for thread in threads:
        thread.start()
    connect, peer = servers
    _clear_proxy_variables(monkeypatch)
    for name in ('HTTPS_PROXY', 'HTTP_PROXY'):
        monkeypatch.setenv(name, f'http://127.0.0.1:{connect.server_port}')
    native = tmp_path / 'native.py'
    native.write_text('''import json, os, sys, urllib.request
for line in sys.stdin:
    if json.loads(line).get("shouldQuery") is False: print(json.dumps({"type":"result","num_turns":0}), flush=True); continue
    break
urllib.request.urlopen(urllib.request.Request(os.environ["ANTHROPIC_BASE_URL"] + "/v1/messages", data=b"{}",
                       headers={"Authorization": "Bearer oauth-fixture", "x-api-key": "api-fixture"}), timeout=5).read()
print(json.dumps({"type":"stream_event","event":{"type":"message_stop"}}), flush=True)
print(json.dumps({"type":"result","subtype":"success","usage":{"input_tokens":1,"output_tokens":1}}), flush=True)
''')
    from directsdk import Client
    client = Client(command=[sys.executable, str(native)], env=_proxy_env(url=f'http://127.0.0.1:{peer.server_port}'))
    try:
        result = client.create(model='sonnet', messages=[{'role': 'user', 'content': 'fixture'}])
        assert result.choices[0].message.content == 'via proxy'
        assert result.usage.native_admission.upstream_requests == 1
        assert tunnel == []
        assert len(seen) == 1
        assert seen[0]['authorization'] == 'Bearer fixture-key'
        assert 'x-api-key' not in seen[0]
    finally:
        client.close()
        for server, thread in zip(servers, threads):
            server.shutdown(); thread.join(); server.server_close()


@pytest.mark.parametrize('setting', [None, 'false', 'true'])
@pytest.mark.parametrize('child', ['setup', 'turn'])
def test_proxy_mode_spawns_follow_the_traffic_policy(profile, tmp_path, child, setting):
    """Proxy-mode children follow the traffic policy. Discovery spawns nothing in proxy mode (the pinned
    catalog applies), so the setup child is its ``auth status`` probe."""
    from test_directsdk_telemetry import CAPTURE, FAKE_CLI, PINNED_PICKER, PRO, QUIET, _base_env, _captured, _set_telemetry, _turn_env
    if setting is not None:
        _set_telemetry(setting)
    proxy = _proxy_env(url='http://127.0.0.1:9', key='fixture-proxy-key')
    if child == 'setup':
        script = tmp_path / 'claude.py'
        script.write_text(CAPTURE + FAKE_CLI)
        env = _base_env(tmp_path, FAKE_STATE=json.dumps({**PRO, 'models': PINNED_PICKER}), **proxy)
        command = [sys.executable, str(script)]
        assert profile.discover_models(command=command, env=env) is None
        assert not (tmp_path / 'env.jsonl').exists()  # no child spawned
        profile.setup_status(command=command, env=env)
        envs = _captured(tmp_path)
        assert len(envs) == 1
    else:
        envs = [_turn_env(profile, tmp_path, **proxy)]
    for env in envs:
        assert env['ANTHROPIC_AUTH_TOKEN'] == 'fixture-proxy-key'  # the spawn really took the proxy route
        assert env['DISABLE_AUTOUPDATER'] == '1' and env['DISABLE_FEEDBACK_COMMAND'] == '1'
        # 0.4.0 (#331): telemetry is off by default, so only an explicit 'true' lifts the quiet flags.
        expected = dict.fromkeys(QUIET) if setting == 'true' else dict.fromkeys(QUIET, '1')
        assert {k: env.get(k) for k in QUIET} == expected


def test_https_loopback_proxy_mode_never_opens_a_connect_tunnel(tmp_path, monkeypatch):
    """The CONNECT tunnel only applies to an https upstream, so this is the wire-level guard: with
    HTTPS_PROXY set, an https loopback proxy URL is dialed directly, never through CONNECT."""
    import socket
    tunnel = []
    class Connect(BaseHTTPRequestHandler):
        def log_message(self, *args): pass
        def do_CONNECT(self):
            tunnel.append(self.path); self.send_error(502)
    connect = ThreadingHTTPServer(('127.0.0.1', 0), Connect)
    connect_thread = threading.Thread(target=connect.serve_forever, daemon=True)
    connect_thread.start()
    # No TLS behind it: arrival of the relay's direct dial is the whole observation.
    listener = socket.create_server(('127.0.0.1', 0))
    dialed = []
    def accept():
        conn, _ = listener.accept()
        dialed.append(True)
        conn.close()
    accept_thread = threading.Thread(target=accept, daemon=True)
    accept_thread.start()
    _clear_proxy_variables(monkeypatch)
    monkeypatch.setenv('HTTPS_PROXY', f'http://127.0.0.1:{connect.server_port}')
    native = tmp_path / 'native.py'
    native.write_text('''import json, os, sys, urllib.request, urllib.error
for line in sys.stdin:
    if json.loads(line).get("shouldQuery") is False: print(json.dumps({"type":"result","num_turns":0}), flush=True); continue
    break
try: urllib.request.urlopen(os.environ["ANTHROPIC_BASE_URL"] + "/v1/messages", data=b"{}", timeout=5).read()
except Exception: pass
print(json.dumps({"type":"result","subtype":"error"}), flush=True)
''')
    from directsdk import Client
    client = Client(command=[sys.executable, str(native)],
                    env=_proxy_env(url=f'https://localhost:{listener.getsockname()[1]}'))
    try:
        with pytest.raises(RuntimeError):
            client.create(model='sonnet', messages=[{'role': 'user', 'content': 'fixture'}])
        accept_thread.join(5)
        assert tunnel == []
        assert dialed == [True]
    finally:
        client.close()
        listener.close()
        connect.shutdown(); connect_thread.join(); connect.server_close()


@pytest.mark.parametrize('child', ['setup', 'turn'])
def test_proxy_mode_survives_the_internal_secret_scrub_when_the_key_is_a_provider_key_env(profile, tmp_path, monkeypatch, child):
    """A profile can name the proxy key as a provider ``key_env``. The turn and setup probe still route through
    the proxy, and the child carries the key only as its token. Other Hermes-internal secrets are still scrubbed."""
    from hermes_cli.config import get_config_path
    from test_directsdk_internal_secret_scrub import _inherited_turn_env
    from test_directsdk_telemetry import CAPTURE, FAKE_CLI, PRO, _base_env, _captured
    get_config_path().write_text(
        "providers:\n  cliproxy:\n    base_url: http://127.0.0.1:9/v1\n"
        "    key_env: CLAUDE_SUBSCRIPTION_DIRECTSDK_PROXY_KEY\nplugins:\n  enabled: []\n", encoding='utf-8')
    proxy = _proxy_env(url='http://127.0.0.1:9', key='fixture-proxy-key')
    if child == 'setup':
        script = tmp_path / 'claude.py'
        script.write_text(CAPTURE + FAKE_CLI)
        env = _base_env(tmp_path, FAKE_STATE=json.dumps(PRO), HERMES_CUSTOM_RELAY_API_KEY='hk1', **proxy)
        profile.setup_status(command=[sys.executable, str(script)], env=env)
        (env,) = _captured(tmp_path)
    else:
        _clear_proxy_variables(monkeypatch)
        for name, value in proxy.items():
            monkeypatch.setenv(name, value)
        env = _inherited_turn_env(profile, tmp_path, monkeypatch)
    assert env['ANTHROPIC_AUTH_TOKEN'] == 'fixture-proxy-key'
    for name in ('CLAUDE_SUBSCRIPTION_DIRECTSDK_PROXY_URL', 'CLAUDE_SUBSCRIPTION_DIRECTSDK_PROXY_KEY',
                 'HERMES_CUSTOM_RELAY_API_KEY'):
        assert name not in env, name


@pytest.mark.parametrize('proxied', [False, True])
def test_proxy_mode_never_runs_the_model_facts_handshake(tmp_path, monkeypatch, proxied):
    """Proxy mode has no local login to ask. The request path's background model-facts refresh (installed_facts)
    spawns no `auth status` and no `initialize` handshake and records nothing, so the pinned table serves. Without
    the proxy pair the same refresh runs both and records the facts (the control: the refresh really starts)."""
    import time
    import directsdk_setup
    from test_cli_model_facts import HEAD, PICKER, _executable
    log = tmp_path / 'claude.log'
    native = _executable(tmp_path / 'bin', 'claude',
                         f"import sys\nopen({str(log)!r}, 'a').write(' '.join(sys.argv[1:]) + '\\n')\n" + HEAD)
    home = tmp_path / 'hermes-home'
    home.mkdir()
    monkeypatch.setenv('HERMES_HOME', str(home))
    monkeypatch.setenv('PICKER', json.dumps(PICKER))
    if proxied:
        for name, value in _proxy_env(url='http://127.0.0.1:9', key='fixture-proxy-key').items():
            monkeypatch.setenv(name, value)
    else:
        for name in ('CLAUDE_SUBSCRIPTION_DIRECTSDK_PROXY_URL', 'CLAUDE_SUBSCRIPTION_DIRECTSDK_PROXY_KEY'):
            monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv('_CLAUDE_DIRECTSDK_NO_BACKGROUND', raising=False)
    directsdk_setup.installed_facts([str(native)])
    deadline = time.monotonic() + 60
    for thread in threading.enumerate():
        if thread.name == 'claude-directsdk-facts':
            thread.join(max(0, deadline - time.monotonic()))
    facts = home / 'plugin-data' / 'claude-subscription-directsdk' / 'claude-code-models.json'
    if proxied:
        assert not log.exists() and not facts.exists()
    else:
        assert 'auth status' in log.read_text() and facts.exists()



def _fake_claude(tmp_path, ending):
    """A fake Claude Code that records its pid, reads its first frame, then runs ``ending``."""
    script, log = tmp_path / 'claude.py', tmp_path / 'pid'
    script.write_text('import os, sys, time\nopen(os.environ["TURN_LOG"], "w").write(str(os.getpid()))\n'
                      'sys.stdin.readline()\n' + ending + '\n', encoding='utf-8')
    return script, log


def _proxied_client(tmp_path, script, log, **kwargs):
    import directsdk

    config = tmp_path / 'login'
    config.mkdir(exist_ok=True)
    env = _proxy_env(url='http://127.0.0.1:9', PATH=os.defpath, HOME=str(tmp_path), USERPROFILE=str(tmp_path),
                     CLAUDE_CONFIG_DIR=str(config), TURN_LOG=str(log))
    if os.name == 'nt':
        env['SYSTEMROOT'] = os.environ['SYSTEMROOT']
    return directsdk.Client(command=[sys.executable, str(script)], env=env, **kwargs), config


def _until(check, seconds, what):
    import time

    end = time.monotonic() + seconds
    while not check():
        assert time.monotonic() < end, what
        time.sleep(0.02)


def test_proxy_mode_cancel_never_waits_out_a_local_login_refresh(tmp_path):
    """Upstream lets a cancelled Claude Code finish saving a refreshed login first (#864). A proxy-mode child signs in
    with the proxy key, so a live refresh lock in its config dir is another Claude Code's: the cancel kills at once."""
    import psutil

    script, log = _fake_claude(tmp_path, 'time.sleep(120)')
    client, config = _proxied_client(tmp_path, script, log)
    lock = config / '.oauth_refresh.lock'
    lock.mkdir()
    stop = threading.Event()

    def refreshing():  # another Claude Code bumping its lock, as during a token round trip
        while not stop.wait(0.1):
            os.utime(lock)
    threading.Thread(target=refreshing, daemon=True).start()
    errors = []

    def turn():
        try:
            client.create(model='sonnet', messages=[{'role': 'user', 'content': 'hi'}])
        except BaseException as error:
            errors.append(error)
    thread = threading.Thread(target=turn, daemon=True)
    thread.start()
    pid = None
    try:
        _until(lambda: log.exists() and log.read_text(), 20, 'the fake claude never started')
        pid = int(log.read_text())
        client.cancel()
        thread.join(10)
        assert not thread.is_alive() and str(errors[0]) == 'Claude request cancelled'
        _until(lambda: not psutil.pid_exists(pid), 2, 'a proxy-mode cancel waited out a refresh it does not own')
        assert lock.exists()
    finally:
        stop.set()
        if pid and psutil.pid_exists(pid):
            psutil.Process(pid).kill()


def test_proxy_mode_never_refuses_a_pooled_console_key(tmp_path):
    """A pooled Console API key would bill API usage as a login; proxy mode uses no pooled login, so it starts Claude
    Code instead of refusing with the Console-key hint."""
    import directsdk
    import directsdk_setup

    script, log = _fake_claude(tmp_path, "sys.stderr.write('fixture exit\\n'); sys.exit(3)")
    console_key = directsdk_setup.CONSOLE_API_KEY_PREFIX + 'fixture' + 'x' * 24
    client, _ = _proxied_client(tmp_path, script, log, api_key=console_key)
    try:
        with pytest.raises(Exception) as raised:
            client.create(model='sonnet', messages=[{'role': 'user', 'content': 'hi'}])
    finally:
        client.close()
    assert not isinstance(raised.value, directsdk_setup.ClaudeCodeLoggedOut), raised.value
    assert log.exists() and log.read_text(), 'Claude Code never started'
    assert 'native exit code 3' in str(raised.value)
