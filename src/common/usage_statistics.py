"""The anonymous usage statistics.

Once a day, on the days it runs, the application tells the registration
platform which version it is, on which system and system version (the
distribution on Linux), how it was installed and which federation it is set to, so that the association knows how many copies are in
use, which versions they run and where. Nothing about the events, the players
or the user is sent. Nothing is sent either before the first settings have been
given, when the federation is not known yet.

The pings are sent under an ID drawn at random for them alone, rather than
under the computer's key: the key is known to the accounts the computer signs
in to, and the statistics must not be linked to any of them.
"""

import os
import platform
import sys
import time
from urllib.parse import urlparse
from pathlib import Path
from datetime import UTC, datetime
from logging import Logger
from threading import Lock, Thread
from uuid import uuid4

from requests import post
from requests.exceptions import RequestException

from common import (
    DEVEL_ENV,
    FLATPAK_ID,
    REQUEST_TIMEOUT,
    SHARLY_CHESS_VERSION,
    TEST_ENV,
)
from common.logger import get_logger
from common.network import host_resolves, NetworkMonitor
from database.sqlite.config.config_database import ConfigDatabase

logger: Logger = get_logger()

#: Setting it also sends the pings when running from the sources, to try them
#: against a local copy of the registration platform.
_URL_OVERRIDE = os.getenv('SC_USAGE_STATISTICS_URL')
USAGE_STATISTICS_URL = (
    _URL_OVERRIDE or 'https://sharly-chess.com/api/installations/ping'
)

#: How often a running application checks whether a new day has begun.
CHECK_INTERVAL_SECONDS = 3600

_SYSTEMS = {'win32': 'windows', 'darwin': 'macos'}

_ARCHITECTURES = {'amd64': 'x86_64', 'aarch64': 'arm64'}

#: Where Linux describes the system, the first that exists being read. Inside
#: Flatpak, /etc describes the Flatpak runtime and the host's is under
#: /run/host.
_OS_RELEASE_FILES = (
    Path('/run/host/os-release'),
    Path('/etc/os-release'),
    Path('/usr/lib/os-release'),
)

#: Distributions released continuously, whose version is a snapshot date that
#: changes every few days and tells nothing a count could use.
_ROLLING_DISTRIBUTIONS = frozenset(
    {
        'arch',
        'artix',
        'endeavouros',
        'gentoo',
        'manjaro',
        'opensuse-slowroll',
        'opensuse-tumbleweed',
        'void',
    }
)

#: The first build of Windows 11, which still reports itself as Windows 10.
_WINDOWS_11_BUILD = 22000

_lock = Lock()


def installation_id() -> str:
    """The ID the statistics are sent under, drawn the first time it is asked
    for and kept: a new one would count the installation twice."""
    with _lock:
        with ConfigDatabase() as database:
            stored_id = database.load_stored_config().installation_id
        if stored_id:
            return stored_id
        new_id = str(uuid4())
        with ConfigDatabase(write=True) as database:
            database.update_installation_id(new_id)
        return new_id


def _os_name() -> str:
    return _SYSTEMS.get(sys.platform, 'linux')


def _architecture() -> str:
    machine = platform.machine().lower()
    return _ARCHITECTURES.get(machine, machine)


def _read_os_release(path: Path) -> dict[str, str]:
    fields: dict[str, str] = {}
    for line in path.read_text(encoding='utf-8', errors='replace').splitlines():
        key, separator, value = line.partition('=')
        if separator and not key.startswith('#'):
            fields[key.strip()] = value.strip().strip('"\'')
    return fields


def _linux_release() -> tuple[str | None, str | None]:
    """The distribution, as its os-release ID (`ubuntu`, `fedora`...), and its
    version, None for a rolling distribution such as Arch."""
    for path in _OS_RELEASE_FILES:
        try:
            fields = _read_os_release(path)
        except OSError:
            continue
        distro = fields.get('ID') or None
        if distro in _ROLLING_DISTRIBUTIONS:
            return distro, None
        return distro, fields.get('VERSION_ID') or None
    return None, None


def _macos_release() -> tuple[str | None, str | None]:
    version = platform.mac_ver()[0]
    return None, '.'.join(version.split('.')[:2]) or None


def _windows_release() -> tuple[str | None, str | None]:
    windows_version = getattr(sys, 'getwindowsversion')()  # noqa: B009
    if windows_version.major == 10 and windows_version.build >= _WINDOWS_11_BUILD:
        return None, '11'
    return None, str(windows_version.major)


def _release() -> tuple[str | None, str | None]:
    """The distribution (on Linux only) and the version of the system."""
    releases = {'win32': _windows_release, 'darwin': _macos_release}
    try:
        return releases.get(sys.platform, _linux_release)()
    except Exception as ex:
        logger.debug('System version not known: [%s].', ex)
        return None, None


def usage_ping() -> dict[str, str | None]:
    """Everything the statistics hold about this installation."""
    with ConfigDatabase() as database:
        federation = database.load_stored_config().federation
    distro, os_version = _release()
    return {
        'installation_id': installation_id(),
        'version': str(SHARLY_CHESS_VERSION),
        'os': _os_name(),
        'distro': distro,
        'os_version': os_version,
        'arch': _architecture(),
        'packaging': 'flatpak' if FLATPAK_ID else 'standard',
        'federation': federation,
    }


def send_usage_ping(now: datetime | None = None) -> bool:
    """Sends the day's ping, unless the user turned the statistics off, the
    first settings have not been given yet, or it has already been sent today.
    Whether it was sent."""
    day = (now or datetime.now(UTC)).date().isoformat()
    with ConfigDatabase() as database:
        stored_config = database.load_stored_config()
    if (
        not stored_config.usage_statistics
        or stored_config.force_edit
        or not stored_config.federation
        or stored_config.last_usage_ping == day
    ):
        return False
    if not NetworkMonitor.connected():
        logger.debug('Usage statistics not sent: [not connected].')
        return False
    if not host_resolves(USAGE_STATISTICS_URL):
        logger.debug(
            'Usage statistics not sent: [could not resolve %s].',
            urlparse(USAGE_STATISTICS_URL).hostname,
        )
        return False
    try:
        data: dict[str, str | None] = usage_ping()
        response = post(USAGE_STATISTICS_URL, json=data, timeout=REQUEST_TIMEOUT)
        logger.debug('Usage statistics sent: [%s].', data)
    except RequestException as ex:
        logger.debug('Usage statistics not sent: [%s].', ex)
        return False
    if not response.ok:
        logger.debug('Usage statistics refused: [%s].', response.status_code)
        return False
    with ConfigDatabase(write=True) as database:
        database.update_last_usage_ping(day)
    return True


class UsageStatistics:
    """Sends the day's ping in the background, and the next one when the
    application is still running the day after."""

    _started = False

    @classmethod
    def start(cls) -> None:
        if cls._started or TEST_ENV:
            return
        cls._started = True
        logger.info('Installation ID: %s', installation_id())
        if DEVEL_ENV and not _URL_OVERRIDE:
            return
        Thread(target=cls._run, name='usage-statistics', daemon=True).start()

    @classmethod
    def _run(cls) -> None:
        while True:
            try:
                send_usage_ping()
            except Exception as ex:
                logger.debug('Usage statistics not sent: [%s].', ex)
            time.sleep(CHECK_INTERVAL_SECONDS)
