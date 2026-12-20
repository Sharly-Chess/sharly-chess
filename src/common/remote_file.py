"""Files read from the addresses the users give."""

import ipaddress
import socket
from typing import Any
from urllib.parse import urlsplit

import requests
from requests.adapters import HTTPAdapter
from requests.exceptions import InvalidURL

from common import REQUEST_TIMEOUT


def _leads_to_this_computer(host: str) -> bool:
    try:
        addresses = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except OSError, UnicodeError:
        # Left to the request, which may go through a proxy.
        return False
    for *_info, address in addresses:
        ip = ipaddress.ip_address(str(address[0]).partition('%')[0])
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        if ip.is_loopback or ip.is_unspecified:
            return True
    return False


class _OtherComputersAdapter(HTTPAdapter):
    """Reaches any computer but this one, redirections included: what comes
    from this computer has the rights of the administrator."""

    def send(
        self, request: requests.PreparedRequest, *args: Any, **kwargs: Any
    ) -> requests.Response:
        host = urlsplit(request.url or '').hostname
        if not host or _leads_to_this_computer(str(host)):
            raise InvalidURL(f'[{host}] is this computer', request=request)
        return super().send(request, *args, **kwargs)


def get_remote_file(url: str) -> requests.Response:
    """Request a file from another computer."""
    with requests.Session() as session:
        for scheme in ('http://', 'https://'):
            session.mount(scheme, _OtherComputersAdapter())
        return session.get(url, timeout=REQUEST_TIMEOUT)
