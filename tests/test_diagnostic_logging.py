import asyncio
import json
import logging
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi.testclient import TestClient

from chrome_manager.utils.audit import event, operation, step
from chrome_manager.utils.logger import configure_logging
from chrome_manager.web import create_app
from chrome_manager.core.cdp_monitor import CdpMonitor
from chrome_manager.db.database import Database
import websocket


def read_events(path):
    return [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines()]


def test_failure_traceback_context_and_sensitive_details(tmp_path):
    logger = configure_logging(tmp_path, 1, 1, diagnostic_level='DEBUG')
    try:
        with pytest.raises(RuntimeError):
            with operation('browser.start', request_id='request-a', profile_id=4, port=9600):
                with step('cdp.probe'):
                    event('sensitive', token='private-token', headers={'Authorization': 'Bearer private-auth'},
                          url='https://user:private-password@host/path?secret=private-query',
                          arguments=['--proxy-server=http://user:private-proxy@host:8080'])
                    try:
                        raise ValueError('password=private-error')
                    except ValueError as exc:
                        raise RuntimeError('probe failed') from exc
        output = (tmp_path / 'diagnostics.jsonl').read_text(encoding='utf-8')
        assert 'private-' not in output
        records = read_events(tmp_path / 'diagnostics.jsonl')
        failed = [r for r in records if r['event'].endswith('.failed')]
        assert len(failed) == 2
        assert all(r['request_id'] == 'request-a' and r['port'] == 9600 for r in failed)
        assert len({r['operation_id'] for r in failed}) == 1
        assert all('ValueError' in r['traceback'] and 'RuntimeError' in r['traceback'] for r in failed)
        assert all(r['duration_ms'] >= 0 for r in failed)
        assert 'probe failed' in (tmp_path / 'error.log').read_text(encoding='utf-8')
        event('after_operation')
        assert 'operation_id' not in read_events(tmp_path / 'diagnostics.jsonl')[-1]
    finally:
        for handler in list(logger.handlers):
            logger.removeHandler(handler)
            handler.close()


def test_concurrent_context_survives_threads_and_nested_operations(tmp_path):
    logger = configure_logging(tmp_path, 1, 1, diagnostic_level='DEBUG')
    async def check(profile_id):
        with operation('cdp.check', profile_id=profile_id):
            await asyncio.sleep(0)
            with operation('cdp.child'):
                await asyncio.to_thread(event, 'thread_probe')
    async def exercise():
        await asyncio.gather(check(4), check(5))
    try:
        asyncio.run(exercise())
        records = read_events(tmp_path / 'diagnostics.jsonl')
        probes = [r for r in records if r['event'] == 'thread_probe']
        assert {r['profile_id'] for r in probes} == {4, 5}
        assert len({r['operation_id'] for r in probes}) == 2
        for probe in probes:
            parent = next(r for r in records if r.get('operation_id') == probe['parent_operation_id'])
            assert parent['profile_id'] == probe['profile_id']
    finally:
        for handler in list(logger.handlers):
            logger.removeHandler(handler)
            handler.close()


def test_http_correlation_records_errors_without_request_secrets(tmp_path, monkeypatch):
    monkeypatch.setenv('CHROME_MANAGER_DATA_ROOT', str(tmp_path))
    (tmp_path / 'config').mkdir()
    (tmp_path / 'config/settings.toml').write_text('[logging]\ndiagnostic_level="DEBUG"\n', encoding='utf-8')
    app = create_app()
    @app.get('/test-error')
    def fail():
        raise RuntimeError('diagnostic failure')
    with TestClient(app) as client:
        response = client.get('/test-error?token=private-query',
                              headers={'Authorization': 'Bearer private-header'})
        assert response.status_code == 500
        request_id = response.headers['x-request-id']
        assert response.json()['request_id'] == request_id
    output = (tmp_path / 'logs/diagnostics.jsonl').read_text(encoding='utf-8')
    assert 'private-query' not in output and 'private-header' not in output
    records = [r for r in read_events(tmp_path / 'logs/diagnostics.jsonl') if r.get('request_id') == request_id]
    assert any(r['event'] == 'http.request.error' and 'RuntimeError' in r['traceback'] for r in records)
    assert records[-1]['status_code'] == 500


def test_diagnostics_rotate_at_configured_size(tmp_path):
    logger = configure_logging(tmp_path, 1, 1, diagnostic_level='DEBUG')
    try:
        for _ in range(3):
            event('large', detail='x' * 600_000)
        assert (tmp_path / 'diagnostics.jsonl.1').exists()
        assert not (tmp_path / 'diagnostics.jsonl.2').exists()
        assert (tmp_path / 'diagnostics.jsonl').stat().st_size < 1024 * 1024
        read_events(tmp_path / 'diagnostics.jsonl')
        read_events(tmp_path / 'diagnostics.jsonl.1')
    finally:
        for handler in list(logger.handlers):
            logger.removeHandler(handler)
            handler.close()


@pytest.mark.parametrize('diagnostic_level', ['INFO', 'DEBUG'])
def test_cdp_checks_emit_one_summary_and_optional_step_details(tmp_path, monkeypatch, diagnostic_level):
    configure_logging(tmp_path, 1, 1, diagnostic_level=diagnostic_level)
    monitor = CdpMonitor(Database(tmp_path / 'unused.sqlite3'))
    monkeypatch.setattr(monitor, '_running', lambda: [(1, 9600, 123), (2, 9601, 456)])
    monkeypatch.setattr('chrome_manager.core.cdp_monitor.probe_browser', Mock(return_value={}))
    monkeypatch.setattr(monitor, '_probe_pages', AsyncMock(return_value=[]))
    for _ in range(3):
        assert all(result['state'] == 'ok' for result in monitor.check_once().values())
    records = [record for record in read_events(tmp_path / 'diagnostics.jsonl')
               if record['event'].startswith('cdp.')]
    summaries = [record for record in records if record['event'] == 'cdp.health_check.summary']
    assert len(summaries) == 3
    assert all(record['level'] == 'INFO' and record['instance_count'] == 2
               and record['healthy_count'] == 2 and record['failed_count'] == 0
               and record['duration_ms'] >= 0 for record in summaries)
    assert all('url' not in record and 'failed_pages' not in record for record in summaries)
    if diagnostic_level == 'INFO':
        assert records == summaries
    else:
        assert sum(record['event'] == 'cdp.health_check.begin' for record in records) == 6
        assert sum(record['event'] == 'cdp.health_check.completed' for record in records) == 6


@pytest.mark.parametrize('failure_stage', ['browser', 'page'])
def test_info_logging_keeps_failed_cdp_tracebacks_and_redacts_secrets(tmp_path, monkeypatch, failure_stage):
    configure_logging(tmp_path, 1, 1)
    monitor = CdpMonitor(Database(tmp_path / 'unused.sqlite3'))
    monkeypatch.setattr(monitor, '_running', lambda: [(1, 9600, 123)])
    if failure_stage == 'browser':
        monkeypatch.setattr('chrome_manager.core.cdp_monitor.probe_browser',
                            Mock(side_effect=ValueError('password=private-error')))
    else:
        monkeypatch.setattr('chrome_manager.core.cdp_monitor.probe_browser', Mock(return_value={}))
        monkeypatch.setattr(monitor, '_targets', lambda *args: [{
            'id': 'task', 'type': 'page',
            'url': 'https://user:private-password@host/path?token=private-query#private-fragment',
            'webSocketDebuggerUrl': 'ws://127.0.0.1:9600/devtools/page/task',
        }])
        monkeypatch.setattr(websocket, 'create_connection',
                            Mock(side_effect=websocket.WebSocketTimeoutException('token=private-error')))
    assert monitor.check_once()[1]['state'] == 'failed'
    output = (tmp_path / 'diagnostics.jsonl').read_text(encoding='utf-8')
    assert 'private-' not in output
    records = read_events(tmp_path / 'diagnostics.jsonl')
    failures = [record for record in records if record['event'] in {'cdp.health_check.error', 'cdp.page.failed'}]
    assert len(failures) == 1
    assert failures[0]['level'] in {'WARNING', 'ERROR'}
    assert failures[0]['profile_id'] == 1 and failures[0]['port'] == 9600
    assert 'Traceback' in failures[0]['traceback']
    assert records[-1]['event'] == 'cdp.health_check.summary' and records[-1]['failed_count'] == 1


def test_logging_defaults_to_info_and_rejects_invalid_diagnostic_levels(tmp_path):
    logger = configure_logging(tmp_path, 1, 1)
    assert logger.getEffectiveLevel() == logging.INFO
    event('suppressed.detail', password='private-password')
    event('visible.warning', level=logging.WARNING, password='private-password')
    output = (tmp_path / 'diagnostics.jsonl').read_text(encoding='utf-8')
    assert 'suppressed.detail' not in output and 'visible.warning' in output
    assert 'private-password' not in output
    with pytest.raises(ValueError, match='INFO or DEBUG'):
        configure_logging(tmp_path, 1, 1, diagnostic_level='WARNING')
    assert logger.getEffectiveLevel() == logging.INFO
