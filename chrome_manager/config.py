"""Program-level configuration stored in TOML, never profile data."""

from __future__ import annotations

import os
import json
import tomllib
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from typing import Any

from chrome_manager.exceptions import ConfigurationError

DEFAULT_DATA_ROOT = Path(__file__).resolve().parents[1] / ".data"
ENV_DATA_ROOT = "CHROME_MANAGER_DATA_ROOT"


@dataclass(frozen=True, slots=True)
class Settings:
    data_root: Path
    chrome_path: str = ""
    bind_address: str = "0.0.0.0"
    auto_port_start: int = 9500
    auto_port_end: int = 9999
    startup_timeout: int = 15
    shutdown_timeout: int = 10
    log_max_size_mb: int = 10
    log_backup_count: int = 10
    diagnostic_level: str = 'INFO'
    headless: bool = False
    runtime: str = 'direct'
    relay_enabled: bool = False
    relay_bind: str = '0.0.0.0'
    sandbox: bool = True
    rendering: str = 'auto'
    desktop_enabled: bool = False
    desktop_port: int = 5900
    @property
    def config_path(self) -> Path:
        return self.data_root / "config" / "settings.toml"

    @property
    def database_path(self) -> Path:
        return self.data_root / "data" / "chrome_manager.db"


def _read_toml(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        with path.open("rb") as file:
            return tomllib.load(file)
    except (OSError, tomllib.TOMLDecodeError) as exc:

        raise ConfigurationError(f"Unable to read settings file: {path}") from exc


def load_settings(data_root: Path | None = None) -> Settings:
    """Load built-in defaults, then TOML, then the environment override."""
    env_root = os.environ.get(ENV_DATA_ROOT)
    installed = Path.home() / '.config/chromemanager/install.json'
    if not env_root and data_root is None and os.name == 'posix' and installed.is_file():
        try:
            saved = json.loads(installed.read_text(encoding='utf-8'))
            if not isinstance(saved, dict) or not isinstance(saved.get('data_root'), str) or not saved['data_root'].strip():
                raise ValueError('Invalid installation metadata')
            env_root = str(Path(saved['data_root']).resolve())
        except (OSError, ValueError, KeyError) as exc:
            raise ConfigurationError('无法读取用户安装位置，请检查 ~/.config/chromemanager/install.json') from exc
    root = Path(env_root) if env_root else (data_root or DEFAULT_DATA_ROOT)
    root = root.expanduser().resolve()
    raw = _read_toml(root / "config" / "settings.toml")

    for section in ('data', 'browser', 'cdp', 'process', 'logging', 'relay', 'desktop'):
        if section in raw and not isinstance(raw[section], dict):
            raise ConfigurationError(f'配置段 {section} 必须是 TOML 表')
    fields = {
        'data': {'root': str},
        'browser': {'chrome_path': str, 'headless': bool, 'sandbox': bool, 'rendering': str},
        'cdp': {'bind_address': str, 'auto_port_start': int, 'auto_port_end': int, 'startup_timeout': int},
        'process': {'runtime': str, 'shutdown_timeout': int},
        'logging': {'max_size_mb': int, 'backup_count': int, 'diagnostic_level': str},
        'relay': {'enabled': bool, 'bind_address': str},
        'desktop': {'enabled': bool, 'port': int},
    }
    for section, options in fields.items():
        for key, expected in options.items():
            if key in raw.get(section, {}) and type(raw[section][key]) is not expected:
                raise ConfigurationError(f'配置 {section}.{key} 类型错误，需要 {expected.__name__}')
    for section, key in [('cdp', 'startup_timeout'), ('process', 'shutdown_timeout'),
                         ('logging', 'max_size_mb'), ('logging', 'backup_count')]:
        if raw.get(section, {}).get(key, 1) <= 0:
            raise ConfigurationError(f'配置 {section}.{key} 必须大于 0')
    start = raw.get('cdp', {}).get('auto_port_start', 9500)
    end = raw.get('cdp', {}).get('auto_port_end', 9999)
    if not 9500 <= start <= end <= 65535:
        raise ConfigurationError('自动 CDP 端口范围必须在 9500–65535 内且起始值不大于结束值')
    if raw.get('process', {}).get('runtime', 'direct') not in {'direct', 'systemd'}:
        raise ConfigurationError('process.runtime 必须为 direct 或 systemd')
    if raw.get('logging', {}).get('diagnostic_level', 'INFO').strip().upper() not in {'INFO', 'DEBUG'}:
        raise ConfigurationError('logging.diagnostic_level 必须为 INFO 或 DEBUG')
    if raw.get('browser', {}).get('rendering', 'auto').strip().lower() not in {'auto', 'software'}:
        raise ConfigurationError('browser.rendering 必须为 auto 或 software')
    if not 1 <= raw.get('desktop', {}).get('port', 5900) <= 65535:
        raise ConfigurationError('desktop.port 必须在 1–65535 内')
    for section in ('cdp', 'relay'):
        if not raw.get(section, {}).get('bind_address', '0.0.0.0').strip():
            raise ConfigurationError(f'{section}.bind_address 不能为空')
    data = raw.get("data", {})
    browser = raw.get("browser", {})
    cdp = raw.get("cdp", {})
    process = raw.get("process", {})
    logging = raw.get("logging", {})
    relay = raw.get('relay', {})
    configured_root = data.get("root")
    if configured_root and not env_root and data_root is None:
        configured_path = Path(configured_root).expanduser()
        if configured_path.is_absolute() or PureWindowsPath(configured_root).is_absolute():
            # Older generated settings stored the original machine's .data path.
            # Ignore only that legacy default; explicit external roots belong in the env override.
            if configured_path.name.lower() != ".data":

                raise ConfigurationError("请用 CHROME_MANAGER_DATA_ROOT 指定外部数据目录，不要在配置中写绝对路径")
        else:
            root = (DEFAULT_DATA_ROOT.parent / configured_path).resolve()

    return Settings(
        data_root=root,
        chrome_path=str(browser.get("chrome_path", "")),
        bind_address=str(cdp.get("bind_address", "0.0.0.0")),
        auto_port_start=int(cdp.get("auto_port_start", 9500)),
        auto_port_end=int(cdp.get("auto_port_end", 9999)),
        startup_timeout=int(cdp.get("startup_timeout", 15)),
        shutdown_timeout=int(process.get("shutdown_timeout", 10)),
        log_max_size_mb=int(logging.get("max_size_mb", 10)),
        log_backup_count=int(logging.get("backup_count", 10)),
        diagnostic_level=logging.get('diagnostic_level', 'INFO').strip().upper(),
        headless=bool(browser.get('headless', False)),
        runtime=str(process.get('runtime', 'direct')),
        relay_enabled=bool(relay.get('enabled', False)),
        relay_bind=str(relay.get('bind_address', '0.0.0.0')),
        sandbox=bool(browser.get('sandbox', True)),
        rendering=browser.get('rendering', 'auto').strip().lower(),
        desktop_enabled=raw.get('desktop', {}).get('enabled', False),
        desktop_port=raw.get('desktop', {}).get('port', 5900),
    )


def ensure_data_directories(settings: Settings) -> None:
    """Create the fixed program directories without creating profile directories."""
    for directory in (
        settings.data_root / "data",
        settings.data_root / "profiles",
        settings.data_root / "backups",
        settings.data_root / "logs" / "profiles",
        settings.data_root / "config",
    ):
        directory.mkdir(parents=True, exist_ok=True)


def write_default_settings(settings: Settings) -> Path:
    """Write a human-editable initial file only when it does not already exist."""
    ensure_data_directories(settings)
    path = settings.config_path
    if path.exists():
        return path
    path.write_text(
        "[browser]\nchrome_path = \"\"\nheadless = false\nsandbox = true\nrendering = \"auto\"\n\n"
        "[cdp]\n"
        "# 管理控制台的监听地址；0.0.0.0 允许局域网访问，127.0.0.1 仅本机\n"
        "bind_address = \"0.0.0.0\"\nauto_port_start = 9500\nauto_port_end = 9999\nstartup_timeout = 15\n\n"
        "[process]\nshutdown_timeout = 10\nruntime = \"direct\"\n\n"
        "[relay]\nenabled = false\nbind_address = \"0.0.0.0\"\n\n"
        "[desktop]\nenabled = false\nport = 5900\n\n"
        "[logging]\nmax_size_mb = 10\nbackup_count = 10\ndiagnostic_level = \"INFO\"\n",

        encoding="utf-8",
    )
    return path
