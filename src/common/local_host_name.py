"""The name of the server on the local network.

The devices of the venue reach the server at http://sharly.local rather than
at its IP address: the server answers the Multicast DNS (mDNS) queries for
that name itself, on every system, without relying on Bonjour, Avahi or the
name of the computer. The name is also published as a web service (DNS-SD),
so that the network browsers list the server.

The user can choose another name. When another server already answers for
the name on the network (several computers at the same venue), the next free
one is taken: sharly-2.local, sharly-3.local…

Each network the server is connected to has its own responder, which only
gives the address the server has on that network: a device is never handed
an address it cannot reach.
"""

import re
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from logging import Logger
from threading import Event, Thread
from time import monotonic
from typing import ClassVar

from text_unidecode import unidecode
from zeroconf import IPVersion, ServiceInfo, Zeroconf
from zeroconf._services.info import AddressResolverIPv4

from common import TEST_ENV
from common.logger import get_logger
from common.network import find_lan_interfaces, is_tailscale_ip

logger: Logger = get_logger()

DEFAULT_HOST_NAME = 'sharly'

#: The number of names tried before giving up (sharly, sharly-2… sharly-9).
MAX_HOST_NAMES = 9

#: The longest name the user can choose, leaving room for the `-9` suffix
#: within the 63 characters of a DNS label.
MAX_HOST_NAME_LENGTH = 61

_HOST_NAME_REGEX = re.compile(r'^[a-z0-9]([a-z0-9-]*[a-z0-9])?$')

SERVICE_TYPE = '_http._tcp.local.'

#: How long another server is given to answer for a name.
LOOKUP_TIMEOUT_MS = 1000

#: How often the addresses of the server are checked for changes.
CHECK_INTERVAL_SECONDS = 15

#: How often the name is announced again. The devices forget it after two
#: minutes, and asking for it can take them long on the Wi-Fi networks that lose
#: multicast packets.
ANNOUNCE_INTERVAL_SECONDS = 30

#: How long the server waits for the name to be withdrawn when it stops.
STOP_TIMEOUT_SECONDS = 5


def normalize_host_name(text: str) -> str | None:
    """The name typed by the user as the network expects it (`Salle A` gives
    `salle-a`), None when it can not be one."""
    name = unidecode(text).strip().lower().removesuffix('.local')
    name = re.sub(r'[\s_]+', '-', name)
    if len(name) > MAX_HOST_NAME_LENGTH or not _HOST_NAME_REGEX.match(name):
        return None
    return name


def host_name_candidates(base_name: str) -> list[str]:
    """The names tried in turn, the first free one being taken."""
    return [base_name] + [
        f'{base_name}-{index}' for index in range(2, MAX_HOST_NAMES + 1)
    ]


def _in_parallel[T, R](function: Callable[[T], R], items: list[T]) -> list[R]:
    """Runs *function* on all the items at once: each network has its own
    answers to wait for."""
    if not items:
        return []
    with ThreadPoolExecutor(max_workers=len(items)) as pool:
        return list(pool.map(function, items))


class _Responder:
    """Answers for the name of the server on one network."""

    def __init__(self, ip: str) -> None:
        self.ip = ip
        self.zeroconf = Zeroconf(interfaces=[ip], ip_version=IPVersion.V4Only)
        self.info: ServiceInfo | None = None

    def is_taken(self, host_name: str) -> bool:
        """Whether another server, on this computer or another, answers for
        the name on this network."""
        try:
            resolver = AddressResolverIPv4(f'{host_name}.local.')
            return resolver.request(self.zeroconf, LOOKUP_TIMEOUT_MS)
        except Exception as e:
            logger.debug('Looking up %s.local on %s failed: %s', host_name, self.ip, e)
            return False

    def register(self, host_name: str, port: int) -> None:
        """Answers for the name, `info` being set once it does."""
        info = ServiceInfo(
            SERVICE_TYPE,
            f'Sharly Chess ({host_name}).{SERVICE_TYPE}',
            port=port,
            properties={'path': '/'},
            server=f'{host_name}.local.',
            parsed_addresses=[self.ip],
        )
        try:
            self.zeroconf.register_service(info, allow_name_change=True)
        except Exception as e:
            logger.debug('No local name on %s: %s', self.ip, e)
            return
        self.info = info

    def announce(self) -> None:
        """Reminds the devices of the name before they forget it."""
        if not self.info:
            return
        try:
            self.zeroconf.send(
                self.zeroconf.generate_service_broadcast(self.info, None)
            )
        except Exception as e:
            logger.debug('Announcing the local name on %s failed: %s', self.ip, e)

    def close(self) -> None:
        try:
            if self.info:
                self.zeroconf.unregister_service(self.info)
        except Exception as e:
            logger.debug('Withdrawing the local name on %s failed: %s', self.ip, e)
        finally:
            self.zeroconf.close()


def _open_responder(ip: str) -> _Responder | None:
    try:
        return _Responder(ip)
    except Exception as e:
        logger.debug('No local name on %s: %s', ip, e)
        return None


def _close_responders(responders: list[_Responder]) -> None:
    _in_parallel(_Responder.close, responders)


def _is_taken(host_name: str, responders: list[_Responder]) -> bool:
    return any(_in_parallel(lambda r: r.is_taken(host_name), responders))


class LocalHostName:
    """Advertises the server under its name, for as long as it runs."""

    #: The name claimed (sharly.local), None until it is.
    host_name: ClassVar[str | None] = None

    #: The name wanted, without `.local`; the one claimed has a suffix when
    #: another server already answers for it.
    base_name: ClassVar[str] = DEFAULT_HOST_NAME

    _listeners: ClassVar[list[Callable[[], None]]] = []
    _thread: ClassVar[Thread | None] = None
    _stopping: ClassVar[Event] = Event()
    _wake: ClassVar[Event] = Event()
    _responders: ClassVar[list[_Responder]] = []

    @classmethod
    def add_listener(cls, listener: Callable[[], None]) -> None:
        """Calls *listener*, from any thread, when the name changes."""
        cls._listeners.append(listener)

    @classmethod
    def start(cls, port: int, base_name: str | None) -> None:
        """Claims the name in the background: probing the network takes a
        few seconds, which the server does not wait for."""
        cls.base_name = base_name or DEFAULT_HOST_NAME
        if TEST_ENV or cls._thread:
            return
        cls._stopping.clear()
        cls._thread = Thread(target=cls._run, args=(port,), daemon=True)
        cls._thread.start()

    @classmethod
    def is_free(cls, base_name: str) -> bool:
        """Whether no other server answers for *base_name* on the networks of
        the server. Blocks for about a second."""
        if cls.host_name == f'{base_name}.local':
            return True
        return not _is_taken(base_name, list(cls._responders))

    @classmethod
    def rename(cls, base_name: str | None) -> None:
        """Claims *base_name* (the default name for None) instead of the name
        claimed, which keeps answering until the new one does."""
        cls.base_name = base_name or DEFAULT_HOST_NAME
        cls._wake.set()

    @classmethod
    def stop(cls) -> None:
        """Withdraws the name, so that the devices stop using it at once."""
        thread = cls._thread
        if not thread:
            return
        cls._stopping.set()
        cls._wake.set()
        thread.join(STOP_TIMEOUT_SECONDS)
        cls._thread = None

    @classmethod
    def _run(cls, port: int) -> None:
        advertised: tuple[list[str], str] | None = None
        announced_at = 0.0
        try:
            while not cls._stopping.is_set():
                # Tailscale does not carry the multicast queries.
                ips = sorted(
                    {
                        iface['ip']
                        for iface in find_lan_interfaces()
                        if not is_tailscale_ip(iface['ip'])
                    }
                )
                wanted = (ips, cls.base_name)
                if wanted != advertised:
                    advertised = wanted
                    cls._advertise(*wanted, port)
                    announced_at = monotonic()
                elif monotonic() - announced_at >= ANNOUNCE_INTERVAL_SECONDS:
                    for responder in cls._responders:
                        responder.announce()
                    announced_at = monotonic()
                cls._wake.wait(CHECK_INTERVAL_SECONDS)
                cls._wake.clear()
        except Exception:
            logger.exception('Advertising the local name failed')
        finally:
            cls._withdraw()

    @classmethod
    def _advertise(cls, ips: list[str], base_name: str, port: int) -> None:
        responders = [
            responder for responder in _in_parallel(_open_responder, ips) if responder
        ]
        if not responders:
            cls._withdraw()
            return

        # The name claimed is answered for by the server itself.
        claimed = cls.host_name.removesuffix('.local') if cls.host_name else None
        host_name = next(
            (
                candidate
                for candidate in host_name_candidates(base_name)
                if candidate == claimed or not _is_taken(candidate, responders)
            ),
            None,
        )
        if host_name is None:
            logger.warning(
                'All the local names (%s.local to %s.local) are taken on the network',
                base_name,
                host_name_candidates(base_name)[-1],
            )
            _close_responders(responders)
            cls._withdraw()
            return

        # A new name is claimed before the previous one is withdrawn, so that
        # the server always answers for one; the same name on new addresses
        # is withdrawn first, the network not taking two answers for it.
        if host_name == claimed:
            cls._withdraw()
        _in_parallel(lambda responder: responder.register(host_name, port), responders)
        _close_responders([responder for responder in responders if not responder.info])
        previous, cls._responders = (
            cls._responders,
            [responder for responder in responders if responder.info],
        )
        cls._set_host_name(f'{host_name}.local' if cls._responders else None)
        _close_responders(previous)

    @classmethod
    def _withdraw(cls) -> None:
        responders, cls._responders = cls._responders, []
        _close_responders(responders)
        cls._set_host_name(None)

    @classmethod
    def _set_host_name(cls, host_name: str | None) -> None:
        if host_name == cls.host_name:
            return
        cls.host_name = host_name
        if host_name:
            logger.info('Local network name: %s', host_name)
        for listener in cls._listeners:
            try:
                listener()
            except Exception:
                logger.exception('Local name listener failed')
