"""UI deployments update readonly pages while preserving in-progress edits."""

import os
import re

from fastapi.testclient import TestClient

from chrome_manager.core.profile_manager import ProfileManager
from chrome_manager.db.database import Database
from chrome_manager.web import FrontendRevision, create_app


def test_revision_tracks_ui_content_without_server_restart(tmp_path):
    templates = tmp_path / 'templates'
    static = tmp_path / 'static'
    templates.mkdir()
    static.mkdir()
    script = static / 'app.js'
    script.write_text('old script')
    page = templates / 'profile.html'
    page.write_text('old page')
    revisions = FrontendRevision(tmp_path)
    original = revisions.current()
    assert re.fullmatch('[0-9a-f]{16}', original)
    script.touch()
    assert revisions.current() == original  # timestamps alone are not updates
    original_stat = script.stat()
    script.write_text('new script')
    os.utime(script, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
    changed = revisions.current()
    assert changed != original  # same size and restored mtime still detects writes
    page.write_text('new page')
    assert revisions.current() != changed


def test_ui_pages_and_status_publish_same_revision_and_disable_html_cache(tmp_path, monkeypatch):
    monkeypatch.setenv('CHROME_MANAGER_DATA_ROOT', str(tmp_path))
    revision = {'value': 'a' * 16}
    monkeypatch.setattr(FrontendRevision, 'current', lambda self: revision['value'])
    app = create_app()
    database = Database(tmp_path / 'data/chrome_manager.db')
    profile = ProfileManager(database, tmp_path / 'profiles').create('revision', cdp_port=9519)
    with TestClient(app) as client:
        for value in ('a' * 16, 'b' * 16):
            revision['value'] = value
            payload = client.get('/api/status')
            assert payload.headers['cache-control'] == 'no-store'
            assert payload.json()['frontend_revision'] == value
            for path in ('/', f'/profiles/{profile.name}', f'/profiles/{profile.name}/edit'):
                response = client.get(path)
                assert response.status_code == 200
                assert response.headers['cache-control'] == 'no-store'
                assert f'<meta name="frontend-revision" content="{value}">' in response.text
                assert f'/static/app.js?v={value}' in response.text
                assert f'/static/app.css?v={value}' in response.text
            viewer = client.get(f'/profiles/{profile.name}/browser')
            assert viewer.status_code == 200
            assert f'/static/desktop.js?v={value}' in viewer.text


def test_revision_changes_when_template_is_added_or_removed(tmp_path):
    (tmp_path / 'templates').mkdir()
    revisions = FrontendRevision(tmp_path)
    original = revisions.current()
    added = tmp_path / 'templates/added.html'
    added.write_text('new template')
    assert revisions.current() != original
    added.unlink()
    assert revisions.current() == original
