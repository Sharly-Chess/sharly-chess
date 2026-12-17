"""Refuses the requests other web sites make through a browser.

The computer Sharly Chess runs on has the rights of the administrator, and a
page of any site open in its browser can send requests to it. The browser tells
which site a request comes from, and the name it was sent to."""

from ipaddress import ip_address
from socket import gethostname
from urllib.parse import urlsplit

from litestar.connection import ASGIConnection
from litestar.enums import ScopeType
from litestar.response.base import ASGIResponse
from litestar.types import ASGIApp, Receive, Scope, Send

from common.logger import get_logger
from common.network import LOCALHOST_IP, LOCALHOST_NAME

logger = get_logger()

SAFE_METHODS = ('GET', 'HEAD', 'OPTIONS')

# The endings of the names given inside a local network, which no public site
# can have.
LOCAL_SUFFIXES = ('.local', '.localhost', '.lan', '.home', '.internal', '.home.arpa')


def is_local_host_name(host: str) -> bool:
    """Whether a `Host` header names a computer by its address or by a name of
    the local network. A public name leading to this computer may be one a web
    site has pointed here in order to read the answers as its own."""
    try:
        name = urlsplit(f'//{host}').hostname or ''
    except ValueError:
        return False
    try:
        ip_address(name)
    except ValueError:
        return (
            '.' not in name
            or name.endswith(LOCAL_SUFFIXES)
            or name == gethostname().lower()
        )
    return True


def comes_from_another_site(connection: ASGIConnection) -> bool:
    """Whether the browser says the request was made by a page of another site.
    Nothing is said of the requests programs other than browsers send."""
    fetch_site = connection.headers.get('sec-fetch-site')
    if fetch_site is not None:
        return fetch_site not in ('same-origin', 'none')
    origin = connection.headers.get('origin')
    if origin is None:
        return False
    return urlsplit(origin).netloc.lower() != connection.headers.get('host', '').lower()


class RequestOriginMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope['type'] not in (ScopeType.HTTP, ScopeType.WEBSOCKET):
            await self.app(scope, receive, send)
            return
        connection: ASGIConnection = ASGIConnection(scope)
        reason = self._refusal_reason(connection)
        if reason is None:
            await self.app(scope, receive, send)
            return
        logger.warning(
            'Request to [%s] refused: %s (host: %s, origin: %s)',
            scope['path'],
            reason,
            connection.headers.get('host'),
            connection.headers.get('origin'),
        )
        if scope['type'] == ScopeType.WEBSOCKET:
            await receive()
            await send({'type': 'websocket.close', 'code': 1008, 'reason': reason})
            return
        response = ASGIResponse(
            body=f'403 - {reason}'.encode(), status_code=403, media_type='text/plain'
        )
        await response(scope, receive, send)

    @staticmethod
    def _refusal_reason(connection: ASGIConnection) -> str | None:
        client = connection.client
        if (
            client
            and client.host in (LOCALHOST_IP, LOCALHOST_NAME)
            and not is_local_host_name(connection.headers.get('host', ''))
        ):
            return 'this address does not belong to the local network'
        scope = connection.scope
        is_safe = scope['type'] == ScopeType.HTTP and scope['method'] in SAFE_METHODS
        if not is_safe and comes_from_another_site(connection):
            return 'the request comes from another site'
        return None
