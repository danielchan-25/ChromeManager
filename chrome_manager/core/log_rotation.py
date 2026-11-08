"""Bounded maintenance of Chrome-owned logs without replacing their open files."""

from __future__ import annotations

from contextlib import contextmanager
import fcntl
import logging
import os
from pathlib import Path
import stat
import time
from typing import Iterable
from uuid import uuid4

from chrome_manager.utils.audit import event


LOGGER = logging.getLogger('chrome_manager.logs')
LOG_NAMES = ('chrome.log', 'chrome_debug.log')
_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_FILE_FLAGS = os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
_COPY_CHUNK = 1024 * 1024
_COPY_TIMEOUT = 2.0


def _regular_file(descriptor: int) -> os.stat_result:
    details = os.fstat(descriptor)
    if not stat.S_ISREG(details.st_mode) or details.st_nlink != 1:
        raise OSError('Chrome log must be a regular file with one link')
    return details


@contextmanager
def _profile_directory(root: Path, profile_id: int, *, create: bool = False):
    if type(profile_id) is not int or profile_id <= 0:
        raise ValueError('Invalid profile ID for Chrome log maintenance')
    # Open each application-owned directory separately so even a symlink in
    # data_root/logs cannot redirect maintenance outside the expected tree.
    root_fd = os.open(root.parent.parent, _DIRECTORY_FLAGS)
    try:
        for name in (root.parent.name, root.name):
            if create:
                try:
                    os.mkdir(name, mode=0o700, dir_fd=root_fd)
                except FileExistsError:
                    pass
            child_fd = os.open(name, _DIRECTORY_FLAGS, dir_fd=root_fd)
            os.close(root_fd)
            root_fd = child_fd
    except BaseException:
        os.close(root_fd)
        raise
    directory_fd = lock_fd = None
    try:
        if create:
            try:
                os.mkdir(str(profile_id), mode=0o700, dir_fd=root_fd)
            except FileExistsError:
                pass
        directory_fd = os.open(str(profile_id), _DIRECTORY_FLAGS, dir_fd=root_fd)
        lock_fd = os.open('.chrome-log-rotation.lock', _FILE_FLAGS | os.O_CREAT,
                          0o600, dir_fd=directory_fd)
        _regular_file(lock_fd)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield None
        else:
            try:
                yield directory_fd
            finally:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
    finally:
        for descriptor in (lock_fd, directory_fd, root_fd):
            if descriptor is not None:
                os.close(descriptor)


def _copy_until_current(source: int, target: int, copied: int, deadline: float) -> int | None:
    """Catch up with appenders; defer rotation if the writer cannot be caught."""
    while time.monotonic() < deadline:
        size = os.fstat(source).st_size
        if size < copied:
            return None  # Another owner truncated the file; never truncate it again.
        while copied < size:
            if time.monotonic() >= deadline:
                return None
            chunk = os.pread(source, min(_COPY_CHUNK, size - copied), copied)
            if not chunk:
                return None
            view = memoryview(chunk)
            while view:
                written = os.write(target, view)
                if written <= 0:
                    raise OSError('Unable to write Chrome log archive')
                view = view[written:]
            copied += len(chunk)
        os.fsync(target)
        if os.fstat(source).st_size == copied:
            return copied
    return None


def _rotate(directory_fd: int, name: str, max_bytes: int, backups: int,
            *, force: bool = False, create: bool = False) -> bool:
    flags = _FILE_FLAGS | (os.O_CREAT if create else 0)
    try:
        source = os.open(name, flags, 0o600, dir_fd=directory_fd)
    except FileNotFoundError:
        return False
    archive = None
    temporary = f'.{name}.rotation-{uuid4().hex}.tmp'
    try:
        details = _regular_file(source)
        if details.st_size == 0 or (not force and details.st_size < max_bytes):
            return False
        # Validate old archive entries without opening or following their links.
        history = {}
        prefix = name + '.'
        for entry in os.listdir(directory_fd):
            suffix = entry.removeprefix(prefix)
            if (entry.startswith(prefix) and suffix.isascii() and suffix.isdigit()
                    and int(suffix) > 0 and suffix == str(int(suffix))):
                info = os.stat(entry, dir_fd=directory_fd, follow_symlinks=False)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise OSError('Chrome log archive must be a regular file with one link')
                history[int(suffix)] = entry
        archive = os.open(temporary, _FILE_FLAGS | os.O_CREAT | os.O_EXCL,
                          0o600, dir_fd=directory_fd)
        deadline = time.monotonic() + _COPY_TIMEOUT
        copied = _copy_until_current(source, archive, 0, deadline)
        if copied is None:
            return False
        for number in sorted(history, reverse=True):
            old = history[number]
            if number >= backups:
                os.unlink(old, dir_fd=directory_fd)
            else:
                os.replace(old, f'{name}.{number + 1}',
                           src_dir_fd=directory_fd, dst_dir_fd=directory_fd)
        os.replace(temporary, f'{name}.1', src_dir_fd=directory_fd, dst_dir_fd=directory_fd)
        # History renames take time. Include their concurrent append tail before
        # truncation; a non-cooperating writer can still append in the final
        # stat/truncate window, as with the standard logrotate copytruncate mode.
        copied = _copy_until_current(source, archive, copied, deadline)
        if copied is None:
            return False  # Keep both source and archive; retry on the next pass.
        current = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
        if (current.st_dev, current.st_ino) != (details.st_dev, details.st_ino):
            return False
        os.ftruncate(source, 0)
        os.fsync(source)
        return True
    finally:
        if archive is not None:
            os.close(archive)
        os.close(source)
        try:
            os.unlink(temporary, dir_fd=directory_fd)
        except FileNotFoundError:
            pass


class ProfileLogRotator:
    """Only inspect known profile log paths; never collect process resources."""

    def __init__(self, settings):
        self.root = settings.data_root / 'logs' / 'profiles'
        if type(settings.log_max_size_mb) is not int or settings.log_max_size_mb <= 0:
            raise ValueError('Chrome log size must be a positive integer')
        self.max_bytes = settings.log_max_size_mb * 1024 * 1024
        self.backups = settings.log_backup_count
        if type(self.max_bytes) is not int or self.max_bytes <= 0 or type(self.backups) is not int or self.backups <= 0:
            raise ValueError('Chrome log size and archive count must be positive integers')

    def maintain(self, profile_ids: Iterable[int]) -> int:
        rotated = 0
        for profile_id in profile_ids:
            try:
                with _profile_directory(self.root, profile_id) as directory_fd:
                    if directory_fd is None:
                        continue
                    for name in LOG_NAMES:
                        try:
                            if _rotate(directory_fd, name, self.max_bytes, self.backups):
                                rotated += 1
                                event('chrome.log.rotated', level=logging.INFO,
                                      profile_id=profile_id, file_name=name)
                        except OSError:
                            LOGGER.warning('Chrome 日志轮转失败：实例 %s，文件 %s', profile_id, name, exc_info=True)
            except FileNotFoundError:
                continue
            except (OSError, ValueError):
                LOGGER.warning('Chrome 日志目录维护失败：实例 %s', profile_id, exc_info=True)
        return rotated


def prepare_profile_logs(settings, profile_id: int) -> tuple[Path, Path]:
    """Prepare startup logs under the same lock as periodic maintenance."""
    rotator = ProfileLogRotator(settings)
    with _profile_directory(rotator.root, profile_id, create=True) as directory_fd:
        if directory_fd is not None:
            for name in LOG_NAMES:
                _rotate(directory_fd, name, rotator.max_bytes, rotator.backups,
                        force=name == 'chrome_debug.log', create=True)
    return tuple(rotator.root / str(profile_id) / name for name in LOG_NAMES)
