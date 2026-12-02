"""Resize the private Xvfb screen without restarting its X11 clients."""

import math
import os
import re
import shutil
import subprocess
from threading import Lock
import time


OWN_MODE = re.compile(r'^CM_AUTO_\d+x\d+$')


class DesktopResizeError(Exception):
    def __init__(self, message: str, status_code: int = 503):
        super().__init__(message)
        self.status_code = status_code


def fit_size(width: int, height: int, maximum_width: int, maximum_height: int) -> tuple[int, int]:
    # Chrome's frame needs at least 500px width. Scale small viewers up and
    # large viewers down, keeping the same aspect ratio within Xvfb's bounds.
    scale = min(max(1, 500 / width, 180 / height), maximum_width / width, maximum_height / height)
    return max(1, math.floor(width * scale)), max(1, math.floor(height * scale))


class DesktopResizer:
    def __init__(self):
        self._lock = Lock()

    @staticmethod
    def _run(arguments: list[str], deadline: float) -> str:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError('desktop resize deadline')
        return subprocess.run(['xrandr', *arguments], capture_output=True, text=True,
            check=True, timeout=remaining).stdout

    def resize(self, width: int, height: int) -> dict[str, int]:
        if not os.environ.get('DISPLAY') or not shutil.which('xrandr'):
            raise DesktopResizeError('当前桌面无法自动调整尺寸')
        if not self._lock.acquire(timeout=1):
            raise DesktopResizeError('桌面正在调整，请稍后重试', 429)
        try:
            return self._resize(width, height)
        except (OSError, subprocess.SubprocessError, TimeoutError) as exc:
            raise DesktopResizeError('调整桌面尺寸失败，请重新连接后重试') from exc
        finally:
            self._lock.release()

    def _resize(self, width: int, height: int) -> dict[str, int]:
        deadline = time.monotonic() + 4
        query = self._run(['--query'], deadline)
        bounds = re.search(r'current (\d+) x (\d+), maximum (\d+) x (\d+)', query)
        outputs = re.findall(r'^(\S+) connected\b', query, re.M)
        # Do not create synthetic modelines on a user's physical monitor.
        if not bounds or outputs != ['screen']:
            raise DesktopResizeError('当前显示环境不支持自动调整分辨率', 409)
        current_width, current_height, maximum_width, maximum_height = map(int, bounds.groups())
        width, height = fit_size(width, height, maximum_width, maximum_height)
        result = {'width': width, 'height': height, 'max_width': maximum_width, 'max_height': maximum_height}
        if (width, height) == (current_width, current_height):
            return result
        modes = {}
        for line in query.splitlines():
            parts = line.split()
            if line.startswith('   ') and len(parts) >= 2:
                modes[parts[0]] = '*' in line
        previous = next((name for name, active in modes.items() if active), None)
        name = f'CM_AUTO_{width}x{height}'
        try:
            if name not in modes:
                # A virtual output has no physical scan timings. Zero pixel
                # clock is also used by Xvfb's built-in framebuffer mode.
                self._run(['--newmode', name, '0', str(width), str(width + 8),
                    str(width + 16), str(width + 24), str(height), str(height + 1),
                    str(height + 2), str(height + 3)], deadline)
                self._run(['--addmode', 'screen', name], deadline)
            self._run(['--output', 'screen', '--mode', name], deadline)
        except BaseException:
            if previous:
                try:
                    self._run(['--output', 'screen', '--mode', previous], time.monotonic() + 1)
                except (OSError, subprocess.SubprocessError, TimeoutError):
                    pass
            self._remove_mode(name)
            raise
        # Keep only the active application-owned mode, leaving every original
        # or externally-created mode untouched during repeated window drags.
        for obsolete in modes:
            if OWN_MODE.fullmatch(obsolete) and obsolete != name:
                self._remove_mode(obsolete)
        return result

    def _remove_mode(self, name: str) -> None:
        if not OWN_MODE.fullmatch(name):
            return
        for arguments in (['--delmode', 'screen', name], ['--rmmode', name]):
            try:
                self._run(arguments, time.monotonic() + .5)
            except (OSError, subprocess.SubprocessError, TimeoutError):
                pass
