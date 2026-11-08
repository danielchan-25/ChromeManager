"""Local CDP HTTP probes must not load TLS stores or follow redirects."""

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ssl
from threading import Thread
from unittest.mock import Mock
from urllib.error import HTTPError, URLError

import pytest

from chrome_manager.core import cdp
from chrome_manager.core.cdp_monitor import CdpMonitor


@pytest.fixture
def cdp_http_server():
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path)
            port = self.server.server_port
            if self.path == '/json/version':
                payload = {'webSocketDebuggerUrl': f'ws://127.0.0.1:{port}/devtools/browser/test'}
            elif self.path == '/json/list':
                payload = [{'id': 'page', 'type': 'page'}, {'id': 'worker', 'type': 'worker'}]
            elif self.path == '/redirect':
                self.send_response(302)
                self.send_header('Location', f'http://127.0.0.1:{port}/unexpected')
                self.send_header('Content-Length', '0')
                self.end_headers()
                return
            else:
                self.send_response(503)
                self.send_header('Content-Length', '0')
                self.end_headers()
                return
            body = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_port, requests
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


@pytest.mark.parametrize('probe', ['browser', 'pages'])
def test_plain_http_cdp_checks_never_load_tls_certificates(cdp_http_server, monkeypatch, probe):
    port, requests = cdp_http_server
    tls = Mock(side_effect=AssertionError('Local HTTP checks must not create an SSL context'))
    monkeypatch.setattr(ssl, '_create_default_https_context', tls)
    monkeypatch.setenv('HTTP_PROXY', 'http://127.0.0.1:1')
    monkeypatch.setenv('http_proxy', 'http://127.0.0.1:1')
    monkeypatch.setenv('NO_PROXY', '')
    monkeypatch.setenv('no_proxy', '')
    if probe == 'browser':
        monkeypatch.setattr(cdp, 'command', Mock(return_value={'product': 'Chrome/test', 'protocolVersion': '1.3'}))
        assert cdp.probe_browser(port, 2)['product'] == 'Chrome/test'
        assert requests == ['/json/version']
    else:
        assert CdpMonitor._targets(port, 2) == [{'id': 'page', 'type': 'page'}]
        assert requests == ['/json/list']
    tls.assert_not_called()


@pytest.mark.parametrize(('path', 'status'), [('/redirect', 302), ('/unavailable', 503)])
def test_local_http_errors_are_reported_without_following_redirects(cdp_http_server, path, status):
    port, requests = cdp_http_server
    with pytest.raises(HTTPError) as error:
        cdp.local_http_opener().open(f'http://127.0.0.1:{port}{path}', timeout=2)
    assert error.value.code == status
    error.value.close()
    assert requests == [path]


@pytest.mark.parametrize('url', ['https://127.0.0.1:1/json/version', 'file:///etc/hosts', 'data:,private'])
def test_local_http_probe_does_not_support_other_protocols(url):
    with pytest.raises(URLError, match='unknown url type'):
        cdp.local_http_opener().open(url, timeout=1)
