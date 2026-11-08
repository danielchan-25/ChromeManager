"""Keep managed process state current without collecting resource metrics."""

from __future__ import annotations

import logging
from threading import Event, Lock, Thread
import time

from chrome_manager.core.process_manager import ProcessManager
from chrome_manager.core.log_rotation import ProfileLogRotator
from chrome_manager.utils.audit import operation


class StatusSynchronizer:
    """Reconcile browser lifecycle state; retain only the last check's outcome."""

    def __init__(self, database, profiles, settings=None):
        self.profiles = profiles
        self.processes = ProcessManager(database, settings.shutdown_timeout if settings else 10, settings)
        self.lock = Lock()
        self.checked_at = 0.0
        self.warning = None
        self.stop_event = Event()
        self.thread = None
        self.log_rotator = ProfileLogRotator(self.processes.settings)
        self._last_log_maintenance = None

    def refresh(self):
        with operation('instances.synchronize', level=logging.DEBUG):
            self.processes.reconcile()
            profile_list = self.profiles.list()
            self.processes.recover_restarted(profile_list)
        with self.lock:
            self.checked_at = time.time()
            self.warning = None
        # File maintenance is independent from lifecycle health. In particular,
        # a full/unwritable log directory must not make live browsers look stale.
        now = time.monotonic()
        if self._last_log_maintenance is None or now - self._last_log_maintenance >= 60:
            self._last_log_maintenance = now
            try:
                self.log_rotator.maintain(profile.id for profile in profile_list)
            except Exception:
                logging.getLogger('chrome_manager.logs').warning('Chrome 日志维护失败，下轮重试', exc_info=True)

    def snapshot(self):
        with self.lock:
            return {'checked_at': self.checked_at, 'warning': self.warning}

    def record_error(self):
        with self.lock:
            self.warning = '实例状态更新失败，正在重试'
        logging.getLogger('chrome_manager.lifecycle').exception(self.warning)

    def start(self):
        if self.thread is not None:
            return
        try:
            self.refresh()
        except Exception:
            self.record_error()

        def synchronize():
            while not self.stop_event.wait(10):
                try:
                    self.refresh()
                except Exception:
                    self.record_error()

        self.thread = Thread(target=synchronize, name='chrome-manager-instance-status', daemon=True)
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        if self.thread:
            self.thread.join(timeout=6)
