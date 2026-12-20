"""The files the tools and libraries are installed from."""

import hashlib
from io import BytesIO
from unittest.mock import patch

import pytest
import requests

from common import tool_installer
from common.installation_checker import InstallationChecker
from common.tool_checksums import TOOL_CHECKSUMS
from common.tool_installer import (
    ToolInstaller,
    WebLibArchiveInstaller,
    WebLibFileInstaller,
)

URL = 'https://example.org/library.js'


def download(tmp_path, checksums: dict[str, str]):
    response = requests.Response()
    response.status_code = 200
    response.raw = BytesIO(b'content')
    path = tmp_path / 'library.js'
    with (
        patch('common.tool_installer.requests.get', return_value=response),
        patch.object(tool_installer, 'TOOL_CHECKSUMS', checksums),
    ):
        ToolInstaller.download_file(URL, path)
    return path


@pytest.mark.unit
def test_the_expected_file_is_kept(tmp_path):
    checksums = {URL: hashlib.sha256(b'content').hexdigest()}
    assert download(tmp_path, checksums).read_bytes() == b'content'


@pytest.mark.unit
@pytest.mark.parametrize('checksums', [{}, {URL: '0' * 64}])
def test_another_file_is_refused(tmp_path, checksums):
    with pytest.raises(RuntimeError):
        download(tmp_path, checksums)
    assert not list(tmp_path.iterdir())


@pytest.mark.unit
@pytest.mark.parametrize(
    'installer', InstallationChecker.web_lib_installers, ids=lambda item: item.name
)
def test_the_fingerprint_of_each_library_is_known(installer):
    if isinstance(installer, WebLibArchiveInstaller):
        assert installer.archive_url in TOOL_CHECKSUMS
    else:
        assert isinstance(installer, WebLibFileInstaller)
        assert installer.url in TOOL_CHECKSUMS


@pytest.mark.unit
@pytest.mark.parametrize(
    'installer', InstallationChecker.executable_installers, ids=lambda item: item._name
)
@pytest.mark.parametrize(
    'platform, machine',
    [
        ('win32', 'amd64'),
        ('darwin', 'arm64'),
        ('linux', 'arm64'),
        ('linux', 'x86_64'),
    ],
)
def test_the_fingerprint_of_each_tool_is_known(
    monkeypatch, installer, platform: str, machine: str
):
    monkeypatch.setattr('common.tool_installer.sys.platform', platform)
    monkeypatch.setenv('BUILD_ARCH', machine)
    archive = type(installer)().system_handler.archive_filename
    assert any(
        url.endswith(f'/{archive}') and str(installer.version) in url
        for url in TOOL_CHECKSUMS
    )
