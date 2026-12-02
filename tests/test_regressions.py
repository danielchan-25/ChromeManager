from pathlib import Path
from http.client import BadStatusLine
import subprocess
from unittest.mock import Mock

import psutil
import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from chrome_manager.config import Settings
from chrome_manager.core.chrome_service import ChromeService, ChromeStartError
from chrome_manager.core.process_manager import ProcessManager
from chrome_manager.core.profile_manager import ProfileManager, ProfileError
from chrome_manager.db.database import Database
from chrome_manager.web import create_app
from chrome_manager.core.instance_status import StatusSynchronizer
from chrome_manager.cli import app as cli_app
from chrome_manager import __version__
from chrome_manager.web import version_info


@pytest.fixture
def profiles(tmp_path):
    database = Database(tmp_path / 'test.db')
    database.initialize()
    return ProfileManager(database, tmp_path / 'profiles')


@pytest.mark.parametrize('name', ['..', '.', 'CON', 'nul.txt', 'COM1', 'trailing.'])
def test_windows_reserved_names_rejected(profiles, name):
    with pytest.raises(ProfileError):
        profiles.create(name, cdp_port=9511)


@pytest.mark.parametrize('proxy', ['http://localhost:abc', 'http://localhost:99999', 'http://[broken', 'http://localhost:0', 'http://localhost:7890/path'])
def test_malformed_proxy_is_validation_error(proxy):
    with pytest.raises(ProfileError):
        ProfileManager._parse_proxy(proxy)


def test_launch_failure_can_be_retried(profiles, tmp_path, monkeypatch):
    profile = profiles.create('retry', cdp_port=9511)
    service = ChromeService(profiles.database, Settings(tmp_path, headless=True, sandbox=False))
    monkeypatch.setattr(service, '_find_chrome', lambda: Path('chrome.exe'))
    monkeypatch.setattr('chrome_manager.core.chrome_service.is_port_available', lambda port: True)
    launch = Mock(side_effect=OSError('launch denied'))
    monkeypatch.setattr('chrome_manager.core.chrome_service.subprocess.Popen', launch)
    with pytest.raises(ChromeStartError):
        service.start(profile)
    assert profiles.show('retry').status == 'stopped'


def test_custom_web_port_and_direct_proxy(profiles, tmp_path, monkeypatch):
    profile = profiles.create('custom', cdp_port=9511, default_url='https://example.com, https://example.org')
    service = ChromeService(profiles.database, Settings(tmp_path, headless=True, sandbox=False), web_port=8877)
    monkeypatch.setattr(service, '_find_chrome', lambda: Path('chrome.exe'))
    monkeypatch.setattr('chrome_manager.core.chrome_service.is_port_available', lambda port: True)
    launch = Mock(side_effect=OSError('stop before launching'))
    monkeypatch.setattr('chrome_manager.core.chrome_service.subprocess.Popen', launch)
    with pytest.raises(ChromeStartError):
        service.start(profile)
    args = launch.call_args.args[0]
    assert '--no-proxy-server' in args
    assert '--disable-background-timer-throttling' in args
    assert '--disable-backgrounding-occluded-windows' in args
    assert '--disable-renderer-backgrounding' in args
    assert args[-3:] == ['http://127.0.0.1:8877/profiles/custom', 'https://example.com', 'https://example.org']


def test_manual_exit_reconciled(profiles, monkeypatch):
    profile = profiles.create('closed', cdp_port=9511)
    with profiles.database.transaction() as db:
        db.execute("UPDATE profiles SET status='running' WHERE id=?", (profile.id,))
        db.execute('INSERT INTO runtime_sessions(profile_id,pid,process_create_time,cdp_port) VALUES (?,123456,1,9511)', (profile.id,))
    monkeypatch.setattr('chrome_manager.core.process_manager.psutil.Process', Mock(side_effect=psutil.NoSuchProcess(123456)))
    ProcessManager(profiles.database, 1).reconcile()
    assert profiles.show('closed').status == 'stopped'


def test_stale_session_reconciliation_keeps_new_running_session(profiles, monkeypatch):
    profile = profiles.create('new-session', cdp_port=9511)
    with profiles.database.transaction() as db:
        db.execute("UPDATE profiles SET status='running' WHERE id=?", (profile.id,))
        for pid in (111, 222):
            db.execute('INSERT INTO runtime_sessions(profile_id,pid,process_create_time,cdp_port) VALUES (?,?,1,9511)',
                       (profile.id, pid))
    process = Mock()
    process.create_time.return_value = 1
    monkeypatch.setattr('chrome_manager.core.process_manager.psutil.Process',
                        Mock(side_effect=[psutil.NoSuchProcess(111), process]))
    ProcessManager(profiles.database, 1).reconcile()
    assert profiles.show('new-session').status == 'running'
    with profiles.database.read() as db:
        assert db.execute('SELECT pid FROM runtime_sessions WHERE stopped_at IS NULL').fetchone()[0] == 222


def test_web_routes_without_login(tmp_path, monkeypatch):
    monkeypatch.setenv('CHROME_MANAGER_DATA_ROOT', str(tmp_path))
    monkeypatch.delenv('CHROME_MANAGER_WEB_PASSWORD', raising=False)
    with TestClient(create_app()) as client:
        assert client.get('/').status_code == 200
        assert client.get('/health').json()['status'] == 'ok'
        assert client.get('/profiles', follow_redirects=False).status_code == 303
        assert client.get('/').status_code == 200
        assert client.get('/api/status').json()['checked_at'] > 0
        assert client.post('/profiles/missing/stop', headers={'Origin': 'https://example.invalid'}, follow_redirects=False).status_code == 403
        assert client.get('/profiles/missing').status_code == 404


def test_version_route_captures_startup_identity(tmp_path, monkeypatch):
    monkeypatch.setenv('CHROME_MANAGER_DATA_ROOT', str(tmp_path))
    (tmp_path / '.git').mkdir()
    package_dir = tmp_path / 'chrome_manager'
    package_dir.mkdir()
    run = Mock(side_effect=[Mock(stdout='a' * 40 + '\n'), Mock(stdout=' M README.md\n')])
    monkeypatch.setattr('chrome_manager.web.subprocess.run', run)
    with monkeypatch.context() as context:
        context.setattr('chrome_manager.web.PACKAGE_DIR', package_dir)
        startup_info = version_info()
    capture = Mock(return_value=startup_info)
    monkeypatch.setattr('chrome_manager.web.version_info', capture)
    app = create_app()
    with TestClient(app) as client:
        response = client.get('/version')
        assert response.status_code == 200
        assert response.headers['cache-control'] == 'no-store'
        info = response.json()
        assert info['version'] == __version__ == app.version
        assert info['git_commit'] == 'a' * 40
        assert info['git_dirty'] is True
        assert Path(info['project_path']).is_absolute()
        assert Path(info['python_executable']).is_absolute()
        assert info['started_at'].endswith('+00:00')
        assert client.get('/version').json() == info
        assert run.call_count == 2
        capture.assert_called_once()


def test_version_without_git_repository(tmp_path, monkeypatch):
    package_dir = tmp_path / 'chrome_manager'
    package_dir.mkdir()
    monkeypatch.setattr('chrome_manager.web.PACKAGE_DIR', package_dir)
    run = Mock()
    monkeypatch.setattr('chrome_manager.web.subprocess.run', run)
    info = version_info()
    assert info['git_commit'] is None
    assert info['git_dirty'] is None
    assert info['version'] == __version__
    assert info['project_path'] == str(tmp_path.resolve())
    run.assert_not_called()


@pytest.mark.parametrize('error', [FileNotFoundError(), subprocess.TimeoutExpired('git', 2),
                                  subprocess.CalledProcessError(128, 'git')])
def test_version_git_failure_is_optional(tmp_path, monkeypatch, error):
    (tmp_path / '.git').mkdir()
    package_dir = tmp_path / 'chrome_manager'
    package_dir.mkdir()
    monkeypatch.setattr('chrome_manager.web.PACKAGE_DIR', package_dir)
    monkeypatch.setattr('chrome_manager.web.subprocess.run', Mock(side_effect=error))
    info = version_info()
    assert info['git_commit'] is None
    assert info['git_dirty'] is None
    assert info['version'] == __version__


def test_edit_invalid_proxy_and_running_profile(tmp_path, monkeypatch):
    monkeypatch.setenv('CHROME_MANAGER_DATA_ROOT', str(tmp_path))
    app = create_app()
    database = Database(tmp_path / 'data' / 'chrome_manager.db')
    manager = ProfileManager(database, tmp_path / 'profiles')
    profile = manager.create('edit', cdp_port=9511)
    with TestClient(app) as client:
        response = client.post('/profiles/edit/edit', data={'proxy_enabled': 'true', 'proxy_url': 'http://localhost:bad'}, follow_redirects=False)
        assert response.status_code == 303
        assert 'error=' in response.headers['location']
        with database.transaction() as db:
            db.execute("UPDATE profiles SET status='starting' WHERE id=?", (profile.id,))
        assert client.get('/profiles/edit/edit', follow_redirects=False).status_code == 303


def test_profile_info_accessible_from_lan_without_login(tmp_path, monkeypatch):
    monkeypatch.setenv('CHROME_MANAGER_DATA_ROOT', str(tmp_path))
    app = create_app()
    manager = ProfileManager(Database(tmp_path / 'data' / 'chrome_manager.db'), tmp_path / 'profiles')
    manager.create('info', cdp_port=9511)
    with TestClient(app, client=('127.0.0.1', 12345)) as client:
        assert client.get('/profiles/info').status_code == 200
        assert client.get('/').status_code == 200
    with TestClient(app, client=('192.168.1.20', 12345)) as client:
        assert client.get('/profiles/info').status_code == 200


def test_state_synchronizer_does_not_collect_hardware_metrics(profiles, monkeypatch):
    forbidden = Mock(side_effect=AssertionError('Hardware metrics must not be collected'))
    monkeypatch.setattr(psutil, 'cpu_percent', forbidden)
    monkeypatch.setattr(psutil, 'virtual_memory', forbidden)
    monkeypatch.setattr(psutil.Process, 'memory_info', forbidden)
    synchronizer = StatusSynchronizer(profiles.database, profiles)
    synchronizer.refresh()
    assert synchronizer.snapshot()['checked_at'] > 0
    forbidden.assert_not_called()


def test_initial_status_failure_keeps_page_available(tmp_path, monkeypatch):
    monkeypatch.setenv('CHROME_MANAGER_DATA_ROOT', str(tmp_path))
    monkeypatch.setattr(StatusSynchronizer, 'refresh', Mock(side_effect=RuntimeError('state unavailable')))
    with TestClient(create_app()) as client:
        assert client.get('/').status_code == 200
        assert client.get('/health').status_code == 503
        payload = client.get('/api/status').json()
        assert payload['checked_at'] == 0
        assert '实例状态更新失败' in payload['warning']


def test_cli_only_exposes_web(tmp_path):
    runner = CliRunner()
    environment = {
        'CHROME_MANAGER_DATA_ROOT': str(tmp_path),
    }
    result = runner.invoke(cli_app, ['web', '--dry-run'], env=environment)
    assert result.exit_code == 0, result.output
    assert '检查通过' in result.output
    assert runner.invoke(cli_app, ['create', 'demo'], env=environment).exit_code != 0


def test_cli_dry_run_does_not_initialize_or_recover_state(tmp_path):
    data = tmp_path / 'uninitialized'
    env = {'CHROME_MANAGER_DATA_ROOT': str(data)}
    runner = CliRunner()
    assert runner.invoke(cli_app, ['web', '--dry-run'], env=env).exit_code == 0
    assert not data.exists()
    database = Database(data / 'data/chrome_manager.db')
    database.initialize()
    p = ProfileManager(database, data / 'profiles').create('pending', cdp_port=9511)
    with database.transaction() as connection:
        connection.execute("UPDATE profiles SET status='starting' WHERE id=?", (p.id,))
    assert runner.invoke(cli_app, ['web', '--dry-run'], env=env).exit_code == 0
    assert ProfileManager(database, data / 'profiles').show(p.name).status == 'starting'


def test_state_synchronizer_recovers_after_temporary_error(profiles, monkeypatch):
    synchronizer = StatusSynchronizer(profiles.database, profiles)
    real_refresh = synchronizer.refresh
    calls = 0

    def refresh():
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError('temporary status failure')
        real_refresh()

    monkeypatch.setattr(synchronizer, 'refresh', refresh)
    monkeypatch.setattr(synchronizer.stop_event, 'wait', Mock(side_effect=[False, False, True]))
    synchronizer.start()
    synchronizer.thread.join(timeout=5)
    assert calls == 3
    assert synchronizer.snapshot()['warning'] is None
    assert synchronizer.snapshot()['checked_at'] > 0


def test_stop_requests_graceful_close_first(profiles, monkeypatch):
    profile = profiles.create('stop', cdp_port=9511)
    with profiles.database.transaction() as db:
        db.execute("UPDATE profiles SET status='running' WHERE id=?", (profile.id,))
        db.execute('INSERT INTO runtime_sessions(profile_id,pid,process_create_time,cdp_port) VALUES (?,123456,1,9511)', (profile.id,))
    process = Mock()
    process.create_time.return_value = 1
    process.cmdline.return_value = [f'--user-data-dir={profile.user_data_dir}', '--remote-debugging-port=9511']
    process.name.return_value = 'chrome'
    monkeypatch.setattr('chrome_manager.core.process_manager.psutil.Process', Mock(return_value=process))
    manager = ProcessManager(profiles.database, 1)
    manager.stop_profile(profile)
    process.terminate.assert_called_once_with()
    process.kill.assert_not_called()
    assert profiles.show('stop').status == 'stopped'


def test_cdp_retries_malformed_http_response(monkeypatch):
    probe = Mock(side_effect=BadStatusLine('malformed response'))
    monkeypatch.setattr('chrome_manager.core.chrome_service.probe_browser', probe)
    monkeypatch.setattr('chrome_manager.core.chrome_service.time.monotonic', Mock(side_effect=[0, 0, 0, 2]))
    monkeypatch.setattr('chrome_manager.core.chrome_service.time.sleep', Mock())
    with pytest.raises(ChromeStartError):
        ChromeService._wait_for_cdp(19522, 1)
    probe.assert_called_once()

@pytest.mark.parametrize('invalid', ['', 'directory', 'pid', 'duplicate', 'starting'])
def test_recover_restarted_browser(profiles, monkeypatch, invalid):
    profile = profiles.create('restarted', cdp_port=9511)
    if invalid == 'starting':
        with profiles.database.transaction() as db:
            db.execute("UPDATE profiles SET status='starting' WHERE id=?", (profile.id,))
        profile = profiles.show(profile.name)
    process = Mock(pid=4321)
    process.name.return_value = 'chrome'
    process.info = {'name': 'chrome', 'cmdline': [
        '--remote-debugging-port=9511',
        '--user-data-dir=' + (profile.user_data_dir + '-other' if invalid == 'directory' else profile.user_data_dir)]}
    process.cmdline.return_value = process.info['cmdline']
    process.create_time.return_value = 1700000000
    process.is_running.return_value = True
    monkeypatch.setattr('chrome_manager.core.process_manager.psutil.process_iter',
                        lambda *args: [process, process] if invalid == 'duplicate' else [process])
    probe = Mock(side_effect=ValueError('PID mismatch') if invalid == 'pid' else None)
    monkeypatch.setattr('chrome_manager.core.process_manager.probe_browser', probe)
    manager = ProcessManager(profiles.database, 1)
    assert manager.recover_restarted([profile]) == ([9511] if invalid in {'pid', 'duplicate'} else [])
    manager.recover_restarted([profile])  # stale snapshot must not create duplicate sessions
    with profiles.database.read() as db:
        sessions = db.execute('SELECT * FROM runtime_sessions WHERE stopped_at IS NULL').fetchall()
    assert len(sessions) == (0 if invalid else 1)
    assert profiles.show(profile.name).status == ('starting' if invalid == 'starting' else 'stopped' if invalid else 'running')
    if not invalid:
        assert sessions[0]['pid'] == 4321
        assert sessions[0]['process_create_time'] == 1700000000


def test_profile_information_refreshes_status(tmp_path, monkeypatch):
    monkeypatch.setenv('CHROME_MANAGER_DATA_ROOT', str(tmp_path))
    app = create_app()
    database = Database(tmp_path / 'data/chrome_manager.db')
    manager = ProfileManager(database, tmp_path / 'profiles')
    profile = manager.create('info-refresh', cdp_port=9511)
    response = TestClient(app).get('/profiles/info-refresh')
    assert response.status_code == 200
    assert f'data-profile-id="{profile.id}"' in response.text
    assert 'profile-refresh-warning' in response.text
    assert 'src="/static/app.js?v=' in response.text
