"""The file the update is installed from."""

import hashlib
from unittest.mock import patch

import pytest
import requests
from packaging.version import Version

from common.updaters.version_updater import VersionUpdater
from common.updaters.windows_updater import WindowsUpdater

CONTENT = b'the updater'
SHA256 = hashlib.sha256(CONTENT).hexdigest()


@pytest.fixture
def exe_path(tmp_path, monkeypatch):
    monkeypatch.delenv('DEV_WINDOWS_UPDATER_PATH', raising=False)
    monkeypatch.setattr(VersionUpdater, 'LATEST_VERSION', Version('9.9.9'))
    monkeypatch.setattr(VersionUpdater, 'LATEST_VERSION_SHA256', SHA256)
    path = tmp_path / 'updater.exe'
    monkeypatch.setattr(WindowsUpdater, 'exe_path', lambda: path)
    return path


def download(content: bytes) -> bool:
    response = requests.Response()
    response.status_code = 200
    response._content = content
    with patch('common.updaters.windows_updater.get', return_value=response):
        return WindowsUpdater.download()


@pytest.mark.unit
def test_the_published_file_is_kept(exe_path):
    exe_path.write_bytes(b'left by a previous download')
    assert download(CONTENT)
    assert exe_path.read_bytes() == CONTENT


@pytest.mark.unit
def test_another_file_is_refused(exe_path):
    exe_path.write_bytes(b'left by a previous download')
    assert not download(b'something else')
    assert not exe_path.exists()


@pytest.mark.unit
def test_a_file_without_a_known_fingerprint_is_refused(exe_path, monkeypatch):
    monkeypatch.setattr(VersionUpdater, 'LATEST_VERSION_SHA256', None)
    assert not download(CONTENT)
    assert not exe_path.exists()


@pytest.mark.unit
def test_the_fingerprint_is_read_with_the_latest_version(monkeypatch):
    monkeypatch.delenv('SHARLY_CHESS_FAKE_LATEST_VERSION', raising=False)
    monkeypatch.setattr(VersionUpdater, 'LATEST_VERSION', None)
    monkeypatch.setattr(VersionUpdater, 'LATEST_VERSION_SHA256', None)
    monkeypatch.setattr(VersionUpdater, 'LATEST_VERSION_SEARCHED_AT', None)
    asset = {
        'name': VersionUpdater.get_asset_name(Version('9.9.9')),
        'digest': f'sha256:{SHA256}',
    }
    with (
        patch(
            'common.updaters.version_updater.NetworkMonitor.connected',
            return_value=True,
        ),
        patch.object(
            VersionUpdater,
            '_get_github_releases',
            return_value=[{'tag_name': '9.9.9', 'assets': [asset]}],
        ),
    ):
        VersionUpdater.search_for_latest_version(check_beta=False)
    assert Version('9.9.9') == VersionUpdater.LATEST_VERSION
    assert VersionUpdater.LATEST_VERSION_SHA256 == SHA256
