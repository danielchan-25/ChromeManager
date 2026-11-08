"""Chrome log maintenance keeps writers alive and stays inside known paths."""

import fcntl
import logging
import os
from pathlib import Path
import time
from unittest.mock import Mock

import pytest

from chrome_manager.config import Settings
from chrome_manager.core import log_rotation
from chrome_manager.core.instance_status import StatusSynchronizer
from chrome_manager.core.log_rotation import ProfileLogRotator, prepare_profile_logs
from chrome_manager.core.profile_manager import ProfileManager
from chrome_manager.db.database import Database


@pytest.fixture
def logs(tmp_path):
    settings = Settings(tmp_path, log_max_size_mb=1, log_backup_count=2)
    directory = tmp_path / 'logs/profiles/1'
    directory.mkdir(parents=True)
    return settings, directory, ProfileLogRotator(settings)


@pytest.mark.parametrize('name', log_rotation.LOG_NAMES)
def test_rotation_preserves_open_append_writer_inode_and_bounded_history(logs, name):
    _, directory, rotator = logs
    path = directory / name
    first = b'first\n' + b'a' * (1024 * 1024)
    with path.open('ab', buffering=0) as writer:
        writer.write(first)
        original_inode = path.stat().st_ino
        assert rotator.maintain([1]) == 1
        assert path.stat().st_ino == original_inode and path.read_bytes() == b''
        assert path.with_name(name + '.1').read_bytes() == first
        writer.write(b'continued\n')
        assert path.read_bytes() == b'continued\n'
        second = b'continued\n' + b'b' * (1024 * 1024)
        writer.write(b'b' * (1024 * 1024))
        assert rotator.maintain([1]) == 1
        assert path.with_name(name + '.1').read_bytes() == second
        assert path.with_name(name + '.2').read_bytes() == first
        writer.write(b'c' * (1024 * 1024))
        assert rotator.maintain([1]) == 1
        assert not path.with_name(name + '.3').exists()
        assert path.with_name(name + '.2').read_bytes() == second
        assert path.stat().st_ino == original_inode
        writer.write(b'still live')
        assert path.read_bytes() == b'still live'


def test_only_known_profile_ids_and_known_log_names_are_maintained(logs):
    _, directory, rotator = logs
    oversized = b'x' * (1024 * 1024)
    (directory / 'other.log').write_bytes(oversized)
    (directory / 'chrome.log').write_bytes(b'below threshold')
    (directory / 'chrome_debug.log').touch()
    unknown = directory.parent / '2'
    unknown.mkdir()
    (unknown / 'chrome.log').write_bytes(oversized)
    assert rotator.maintain([1]) == 0
    assert (directory / 'other.log').read_bytes() == oversized
    assert (unknown / 'chrome.log').read_bytes() == oversized
    assert not (unknown / '.chrome-log-rotation.lock').exists()
    assert not list(directory.glob('*.1'))


@pytest.mark.parametrize('component', ['logs', 'profiles', 'profile', 'file', 'archive', 'lock'])
def test_symlinks_are_not_followed_or_truncated(logs, tmp_path, component, caplog, monkeypatch):
    monkeypatch.setattr(logging.getLogger('chrome_manager'), 'propagate', True)
    _, directory, rotator = logs
    outside = tmp_path / 'outside'
    outside.mkdir()
    secret = outside / 'secret'
    secret.write_bytes(b'outside data' * 100000)
    path = directory / 'chrome.log'
    path.write_bytes(b'x' * (1024 * 1024))
    if component in {'logs', 'profiles', 'profile'}:
        replace = {'logs': directory.parent.parent, 'profiles': directory.parent, 'profile': directory}[component]
        actual = tmp_path / ('moved-' + component)
        replace.rename(actual)
        replace.symlink_to(actual, target_is_directory=True)
        expected = (actual / {'logs': 'profiles/1/chrome.log', 'profiles': '1/chrome.log', 'profile': 'chrome.log'}[component]).read_bytes()
    elif component == 'file':
        path.unlink()
        path.symlink_to(secret)
    else:
        (directory / ('chrome.log.1' if component == 'archive' else '.chrome-log-rotation.lock')).symlink_to(secret)
    assert rotator.maintain([1]) == 0
    assert secret.read_bytes() == b'outside data' * 100000
    if component in {'logs', 'profiles', 'profile'}:
        assert path.read_bytes() == expected
    assert '日志' in caplog.text


def test_hard_linked_source_is_not_truncated(logs, tmp_path):
    _, directory, rotator = logs
    original = tmp_path / 'original'
    original.write_bytes(b'x' * (1024 * 1024))
    os.link(original, directory / 'chrome.log')
    assert rotator.maintain([1]) == 0
    assert original.stat().st_size == 1024 * 1024


def test_shared_file_lock_prevents_a_second_rotation(logs):
    _, directory, rotator = logs
    path = directory / 'chrome.log'
    path.write_bytes(b'x' * (1024 * 1024))
    with (directory / '.chrome-log-rotation.lock').open('a+b') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert rotator.maintain([1]) == 0
        assert path.stat().st_size == 1024 * 1024
    assert rotator.maintain([1]) == 1


def test_copy_failure_keeps_original_logs_and_history(logs, monkeypatch):
    _, directory, rotator = logs
    path = directory / 'chrome.log'
    data = b'x' * (1024 * 1024)
    path.write_bytes(data)
    (directory / 'chrome.log.1').write_bytes(b'previous')
    monkeypatch.setattr(log_rotation.os, 'write', Mock(side_effect=OSError('disk full')))
    assert rotator.maintain([1]) == 0
    assert path.read_bytes() == data
    assert (directory / 'chrome.log.1').read_bytes() == b'previous'
    assert not list(directory.glob('*.tmp'))


def test_busy_appender_is_deferred_without_truncating(logs, monkeypatch):
    _, directory, rotator = logs
    path = directory / 'chrome.log'
    data = b'x' * (1024 * 1024)
    path.write_bytes(data)
    (directory / 'chrome.log.1').write_bytes(b'previous')
    fsync = os.fsync
    with path.open('ab', buffering=0) as writer:
        def append_after_flush(descriptor):
            fsync(descriptor)
            writer.write(b'concurrent\n')
        monkeypatch.setattr(log_rotation.os, 'fsync', append_after_flush)
        monkeypatch.setattr(log_rotation, '_COPY_TIMEOUT', .03)
        assert rotator.maintain([1]) == 0
    assert path.read_bytes().startswith(data)
    assert path.stat().st_size > len(data)
    assert (directory / 'chrome.log.1').read_bytes() == b'previous'
    assert not list(directory.glob('*.tmp'))


def test_startup_uses_same_rotation_and_keeps_short_native_log(logs):
    settings, directory, _ = logs
    stdout = directory / 'chrome.log'
    native = directory / 'chrome_debug.log'
    stdout.write_bytes(b'previous stdout')
    native.write_bytes(b'previous native')
    stdout_inode, native_inode = stdout.stat().st_ino, native.stat().st_ino
    assert prepare_profile_logs(settings, 1) == (stdout, native)
    assert stdout.read_bytes() == b'previous stdout'
    assert native.read_bytes() == b''
    assert (directory / 'chrome_debug.log.1').read_bytes() == b'previous native'
    assert (stdout.stat().st_ino, native.stat().st_ino) == (stdout_inode, native_inode)


def test_log_maintenance_failure_does_not_fail_instance_status(tmp_path, monkeypatch):
    database = Database(tmp_path / 'data/chrome_manager.db')
    database.initialize()
    profiles = ProfileManager(database, tmp_path / 'profiles')
    profiles.create('state-survives', cdp_port=9519)
    sync = StatusSynchronizer(database, profiles)
    maintenance = Mock(side_effect=OSError('unwritable logs'))
    monkeypatch.setattr(sync.log_rotator, 'maintain', maintenance)
    sync.refresh()
    assert sync.snapshot()['checked_at'] > 0 and sync.snapshot()['warning'] is None
    assert maintenance.call_count == 1
    sync.refresh()
    assert maintenance.call_count == 1
    sync._last_log_maintenance = time.monotonic() - 61
    sync.refresh()
    assert maintenance.call_count == 2
    assert sync.snapshot()['warning'] is None
