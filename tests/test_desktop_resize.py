from unittest.mock import Mock
import subprocess

import pytest

from chrome_manager.core.desktop_resize import DesktopResizer, DesktopResizeError, fit_size


@pytest.mark.parametrize('width,height', [(1500, 1030), (2560, 1440), (390, 640), (500, 180), (1511, 913)])
def test_resolution_preserves_viewer_aspect_and_stays_inside_display_limit(width, height):
    actual_width, actual_height = fit_size(width, height, 1600, 900)
    assert 1 <= actual_width <= 1600 and 1 <= actual_height <= 900
    assert abs(actual_width / actual_height - width / height) <= 2 / actual_height
    if width >= 500 and height >= 180 and width <= 1600 and height <= 900:
        assert (actual_width, actual_height) == (width, height)


def test_physical_display_is_never_given_synthetic_modes(monkeypatch):
    monkeypatch.setenv('DISPLAY', ':123')
    monkeypatch.setattr('chrome_manager.core.desktop_resize.shutil.which', lambda name: '/usr/bin/xrandr')
    run = Mock(return_value=Mock(stdout='Screen 0: current 1920 x 1080, maximum 8192 x 8192\neDP-1 connected primary 1920x1080+0+0\n'))
    monkeypatch.setattr('chrome_manager.core.desktop_resize.subprocess.run', run)
    with pytest.raises(DesktopResizeError) as error:
        DesktopResizer().resize(1200, 800)
    assert error.value.status_code == 409
    assert run.call_count == 1 and run.call_args.args[0] == ['xrandr', '--query']


def test_timeout_releases_resize_lock_for_retry(monkeypatch):
    monkeypatch.setenv('DISPLAY', ':123')
    monkeypatch.setattr('chrome_manager.core.desktop_resize.shutil.which', lambda name: '/usr/bin/xrandr')
    query = 'Screen 0: current 1600 x 900, maximum 1600 x 900\nscreen connected 1600x900+0+0\n   1600x900 0.00*\n'
    run = Mock(side_effect=[subprocess.TimeoutExpired('xrandr', 4), Mock(stdout=query)])
    monkeypatch.setattr('chrome_manager.core.desktop_resize.subprocess.run', run)
    resizer = DesktopResizer()
    with pytest.raises(DesktopResizeError):
        resizer.resize(1600, 900)
    assert resizer.resize(1600, 900)['width'] == 1600


def test_mode_cleanup_never_removes_foreign_modes(monkeypatch):
    run = Mock()
    monkeypatch.setattr(DesktopResizer, '_run', run)
    DesktopResizer()._remove_mode('1600x900')
    DesktopResizer()._remove_mode('external-custom-mode')
    assert not run.called
