"""Explicit software rendering keeps the ordinary Chrome sandbox and CDP settings."""

from pathlib import Path

import pytest

from chrome_manager.config import Settings, load_settings
from chrome_manager.core.chrome_service import ChromeService, ChromeStartError
from chrome_manager.core.profile_manager import ProfileManager
from chrome_manager.db.database import Database
from chrome_manager.exceptions import ConfigurationError


@pytest.mark.parametrize(('text', 'diagnostic', 'rendering'), [
    ('', 'INFO', 'auto'),
    ('[logging]\ndiagnostic_level="debug"\n[browser]\nrendering="Software"\n', 'DEBUG', 'software'),
])
def test_rendering_and_diagnostic_configuration(tmp_path, text, diagnostic, rendering):
    (tmp_path / 'config').mkdir()
    (tmp_path / 'config/settings.toml').write_text(text)
    settings = load_settings(tmp_path)
    assert settings.diagnostic_level == diagnostic
    assert settings.rendering == rendering


@pytest.mark.parametrize('text', [
    '[browser]\nrendering="unknown"\n', '[browser]\nrendering=true\n',
    '[logging]\ndiagnostic_level="WARNING"\n', '[logging]\ndiagnostic_level=1\n',
])
def test_invalid_rendering_or_diagnostic_settings_are_rejected(tmp_path, text):
    (tmp_path / 'config').mkdir()
    (tmp_path / 'config/settings.toml').write_text(text)
    with pytest.raises(ConfigurationError):
        load_settings(tmp_path)


@pytest.mark.parametrize('rendering', ['auto', 'software'])
def test_software_arguments_preserve_sandbox_and_managed_connection(tmp_path, monkeypatch, rendering):
    database = Database(tmp_path / 'data/chrome_manager.db')
    database.initialize()
    profile = ProfileManager(database, tmp_path / 'profiles').create('rendering', cdp_port=9519)
    settings = Settings(tmp_path, headless=True, sandbox=True, rendering=rendering)
    monkeypatch.setattr('chrome_manager.core.chrome_service.os.geteuid', lambda: 1001)
    service = ChromeService(database, settings, web_port=18888)
    monkeypatch.setattr(service, '_find_chrome', lambda: Path('/usr/bin/google-chrome-stable'))
    arguments = service.arguments(profile, 20019)
    assert '--remote-debugging-port=20019' in arguments
    assert arguments[-1] == 'http://127.0.0.1:18888/profiles/rendering'
    assert not {'--no-sandbox', '--disable-gpu-sandbox', '--ignore-gpu-blocklist', '--enable-unsafe-swiftshader'} & set(arguments)
    if rendering == 'software':
        assert '--use-gl=angle' in arguments and '--use-angle=swiftshader' in arguments
    else:
        assert not any(argument.startswith(('--use-gl=', '--use-angle=')) for argument in arguments)
