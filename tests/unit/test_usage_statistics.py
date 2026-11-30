"""The anonymous usage statistics: one ping a day once the first settings
have been given, unless they are turned off, under an ID of their own."""

import platform
import re
import sys
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from requests.exceptions import ConnectionError as RequestsConnectionError

from common import SHARLY_CHESS_VERSION
from common import usage_statistics as module
from common.computer_identity import computer_identity
from common.usage_statistics import installation_id, send_usage_ping, usage_ping
from database.sqlite.config.config_database import ConfigDatabase

MONDAY = datetime(2026, 11, 30, 9, tzinfo=UTC)
TUESDAY = datetime(2026, 12, 1, 9, tzinfo=UTC)


def _set_config(**fields: Any) -> None:
    with ConfigDatabase(write=True) as database:
        for field, value in fields.items():
            database.execute(f'UPDATE `info` SET `{field}` = ?', (value,))


def _stored(field: str) -> Any:
    with ConfigDatabase() as database:
        return getattr(database.load_stored_config(), field)


class FakeServer:
    """Answers the pings the way the registration platform does."""

    def __init__(self) -> None:
        self.pings: list[dict[str, str | None]] = []
        self.status_code = 204
        self.error: Exception | None = None

    def post(
        self, url: str, json: dict[str, str | None], timeout: int
    ) -> SimpleNamespace:
        if self.error:
            raise self.error
        self.pings.append(json)
        return SimpleNamespace(ok=self.status_code < 400, status_code=self.status_code)


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeServer]:
    federation, force_edit = _stored('federation'), _stored('force_edit')
    _set_config(
        usage_statistics=1,
        last_usage_ping=None,
        installation_id=None,
        federation='FRA',
        force_edit=0,
    )
    fake = FakeServer()
    monkeypatch.setattr(module, 'post', fake.post)
    monkeypatch.setattr(module, 'host_resolves', lambda url: True)
    yield fake
    _set_config(
        usage_statistics=1,
        last_usage_ping=None,
        installation_id=None,
        federation=federation,
        force_edit=force_edit,
    )


@pytest.mark.unit
class TestInstallationId:
    def test_the_id_is_a_random_uuid(self, server: FakeServer) -> None:
        assert re.fullmatch(
            r'[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[0-9a-f]{4}-[0-9a-f]{12}',
            installation_id(),
        )

    def test_the_id_is_kept(self, server: FakeServer) -> None:
        assert installation_id() == installation_id()
        assert _stored('installation_id') == installation_id()

    def test_the_id_is_not_the_computer_key(self, server: FakeServer) -> None:
        identity = computer_identity()

        assert installation_id().replace('-', '') != identity.device_id
        assert installation_id() not in identity.public_key


@pytest.mark.unit
class TestUsagePing:
    def test_the_ping_tells_the_version_the_platform_and_the_federation(
        self, server: FakeServer
    ) -> None:
        ping = usage_ping()

        assert set(ping) == {
            'installation_id',
            'version',
            'os',
            'distro',
            'os_version',
            'arch',
            'packaging',
            'federation',
        }
        assert ping['installation_id'] == installation_id()
        assert ping['version'] == str(SHARLY_CHESS_VERSION)
        assert ping['os'] in ('windows', 'macos', 'linux')
        assert re.fullmatch(r'[0-9a-z_]+', ping['arch'] or '')
        assert ping['packaging'] in ('standard', 'flatpak')
        assert ping['federation'] == 'FRA'


@pytest.mark.unit
class TestSystemRelease:
    def test_linux_tells_the_distribution_and_its_version(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        os_release = tmp_path / 'os-release'
        os_release.write_text(
            '# A comment\nNAME="Ubuntu"\nID=ubuntu\nVERSION_ID="24.04"\n'
            'PRETTY_NAME="Ubuntu 24.04.1 LTS"\n'
        )
        monkeypatch.setattr(
            module, '_OS_RELEASE_FILES', (tmp_path / 'missing', os_release)
        )

        assert module._linux_release() == ('ubuntu', '24.04')

    def test_the_host_system_is_read_before_the_flatpak_runtime(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        host = tmp_path / 'host-os-release'
        host.write_text('ID=fedora\nVERSION_ID=41\n')
        runtime = tmp_path / 'os-release'
        runtime.write_text('ID=org.freedesktop.platform\nVERSION_ID=24.08\n')
        monkeypatch.setattr(module, '_OS_RELEASE_FILES', (host, runtime))

        assert module._linux_release() == ('fedora', '41')

    def test_a_distribution_without_versions_tells_none(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        os_release = tmp_path / 'os-release'
        os_release.write_text('ID=arch\nBUILD_ID=rolling\n')
        monkeypatch.setattr(module, '_OS_RELEASE_FILES', (os_release,))

        assert module._linux_release() == ('arch', None)

    def test_a_rolling_distribution_tells_no_snapshot_date(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        os_release = tmp_path / 'os-release'
        os_release.write_text('ID="opensuse-tumbleweed"\nVERSION_ID="20260912"\n')
        monkeypatch.setattr(module, '_OS_RELEASE_FILES', (os_release,))

        assert module._linux_release() == ('opensuse-tumbleweed', None)

    def test_an_unknown_linux_tells_nothing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(module, '_OS_RELEASE_FILES', (tmp_path / 'missing',))

        assert module._linux_release() == (None, None)

    def test_macos_tells_its_major_and_minor_version(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            platform, 'mac_ver', lambda: ('15.2.1', ('', '', ''), 'arm64')
        )

        assert module._macos_release() == (None, '15.2')

    @pytest.mark.parametrize(
        ('major', 'build', 'version'),
        [(10, 19045, '10'), (10, 22000, '11'), (10, 26100, '11'), (6, 9600, '6')],
    )
    def test_windows_tells_10_or_11_by_the_build(
        self, monkeypatch: pytest.MonkeyPatch, major: int, build: int, version: str
    ) -> None:
        monkeypatch.setattr(
            sys,
            'getwindowsversion',
            lambda: SimpleNamespace(major=major, build=build),
            raising=False,
        )

        assert module._windows_release() == (None, version)


@pytest.mark.unit
class TestRunningSystem:
    """The system the tests run on is recognised as the platform reports it."""

    @pytest.mark.skipif(sys.platform != 'darwin', reason='macOS only')
    def test_macos_is_recognised(self) -> None:
        distro, os_version = module._release()

        assert distro is None
        assert os_version == '.'.join(platform.mac_ver()[0].split('.')[:2])
        assert re.fullmatch(r'\d+\.\d+', os_version or '')

    @pytest.mark.skipif(sys.platform != 'win32', reason='Windows only')
    def test_windows_is_recognised(self) -> None:
        distro, os_version = module._release()

        assert distro is None
        assert os_version in ('10', '11')

    @pytest.mark.skipif(sys.platform != 'linux', reason='Linux only')
    def test_linux_is_recognised(self) -> None:
        fields = platform.freedesktop_os_release()
        version = (
            None
            if fields['ID'] in module._ROLLING_DISTRIBUTIONS
            else fields.get('VERSION_ID')
        )

        assert module._release() == (fields['ID'], version)


@pytest.mark.unit
class TestSendUsagePing:
    def test_one_ping_a_day(self, server: FakeServer) -> None:
        assert send_usage_ping(MONDAY)
        assert not send_usage_ping(MONDAY)
        assert send_usage_ping(TUESDAY)

        assert len(server.pings) == 2
        assert _stored('last_usage_ping') == '2026-12-01'

    def test_nothing_is_sent_before_the_first_settings(
        self, server: FakeServer
    ) -> None:
        _set_config(force_edit=1)

        assert not send_usage_ping(MONDAY)
        assert server.pings == []
        assert _stored('installation_id') is None

    def test_nothing_is_sent_without_a_federation(self, server: FakeServer) -> None:
        _set_config(federation=None)

        assert not send_usage_ping(MONDAY)
        assert server.pings == []

    def test_nothing_is_sent_once_turned_off(self, server: FakeServer) -> None:
        _set_config(usage_statistics=0)

        assert not send_usage_ping(MONDAY)
        assert server.pings == []

    def test_no_id_is_drawn_once_turned_off(self, server: FakeServer) -> None:
        _set_config(usage_statistics=0)

        send_usage_ping(MONDAY)

        assert _stored('installation_id') is None

    def test_a_refused_ping_is_sent_again(self, server: FakeServer) -> None:
        server.status_code = 429
        assert not send_usage_ping(MONDAY)

        server.status_code = 204
        assert send_usage_ping(MONDAY)

    def test_a_failed_ping_is_sent_again(self, server: FakeServer) -> None:
        server.error = RequestsConnectionError('offline')
        assert not send_usage_ping(MONDAY)

        server.error = None
        assert send_usage_ping(MONDAY)

    def test_nothing_is_sent_offline(
        self, server: FakeServer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(module, 'host_resolves', lambda url: False)

        assert not send_usage_ping(MONDAY)
        assert server.pings == []


@pytest.mark.unit
class TestUsageStatisticsSwitch:
    def test_the_switch_is_on_by_default(self) -> None:
        assert _stored('usage_statistics') is True

    def test_the_switch_is_saved_with_the_settings(self, server: FakeServer) -> None:
        with ConfigDatabase() as database:
            stored_config = database.load_stored_config()
        stored_config.usage_statistics = False
        with ConfigDatabase(write=True) as database:
            database.update_stored_config(stored_config)

        assert _stored('usage_statistics') is False
