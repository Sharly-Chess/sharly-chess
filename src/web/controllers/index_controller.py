import sys
from dataclasses import dataclass
from logging import Logger
from typing import Annotated, ClassVar

import anyio

from litestar import (
    Response,
    get,
    post,
    route,
    HttpMethod,
    status_codes,
    websocket,
    WebSocket,
)
from litestar.channels import ChannelsPlugin
from litestar.config.response_cache import CACHE_FOREVER
from litestar.di import NamedDependency
from litestar.exceptions import HTTPException, WebSocketDisconnect
from litestar.params import Body, FromPath, FromQuery
from litestar.plugins.htmx import ClientRedirect, HTMXRequest, HTMXTemplate
from litestar.response import Redirect, Template
from litestar.status_codes import HTTP_204_NO_CONTENT
from uvicorn.protocols.utils import ClientDisconnected

from common import DEVEL_ENV
from common.i18n import _
from common.logger import get_logger
from common.sharly_chess_config import SharlyChessConfig
from data.access_levels.actions import AuthAction
from web.channels import APP_CHANNEL, event_admin_channel, event_channel
from web.controllers.admin.base_admin_controller import AdminWebContext
from web.controllers.admin.index_admin_controller import IndexAdminController
from web.controllers.base_controller import BaseController, WebContext
from web.guards import ActionGuard, EventGuard
from web.remote_access import remote_identity
from web.session import SessionEventsShowDetails
from web.utils import MovedScreenException


logger: Logger = get_logger()


@dataclass
class SlowRequestReport:
    """The phases of a request a page found slow, in milliseconds, as the
    browser timed them."""

    url: str
    kind: str
    total: float
    queued: float
    before_request: float
    connect: float
    server: float
    download: float
    transfer_size: int


class IndexController(BaseController):
    ALL_HTTP_METHODS: ClassVar[list[HttpMethod]] = [
        HttpMethod.GET,
        HttpMethod.POST,
        HttpMethod.PATCH,
        HttpMethod.PUT,
        HttpMethod.HEAD,
        HttpMethod.OPTIONS,
    ]

    @get(
        path='/',
        name='index',
    )
    async def index(
        self,
        request: HTMXRequest,
        locale: FromQuery[str | None] = None,
        show_details: FromQuery[bool | None] = None,
    ) -> Template | Redirect:
        web_context = AdminWebContext(request)
        self.set_locale(request, locale)
        if show_details is not None:
            SessionEventsShowDetails(request).set(show_details)
        return IndexAdminController._admin_render(web_context)

    @get(
        path='/robots.txt',
        name='robots',
        cache=CACHE_FOREVER,
    )
    async def robots(self, request: HTMXRequest) -> Response[str]:
        """Ask crawlers to leave the event alone.

        A tournament's screens are of no use in a search engine, and an event
        that has finished should not go on being served from one. This is a
        request rather than a barrier: it is honoured by the crawlers that
        index, and ignored by the ones probing for files the server has never
        had.
        """
        return Response(
            'User-agent: *\nDisallow: /\n',
            media_type='text/plain',
        )

    @get(
        path='/favicon.ico',
        name='favicon',
        cache=CACHE_FOREVER,
    )
    async def favicon(
        self,
        request: HTMXRequest,
    ) -> Redirect:
        return Redirect(
            request.app.route_reverse(
                'static',
                file_path='/images/sharly-chess-dev.ico'
                if (DEVEL_ENV and sys.platform == 'win32')
                else '/images/sharly-chess.ico',
                version=SharlyChessConfig.version,
            )
        )

    @staticmethod
    def _error_template(
        request: HTMXRequest,
        status_code: int,
    ) -> HTMXTemplate:
        reload_message: str | None = None
        title: str
        error_message: str
        if request.htmx:
            reload_message = _('Reload the page')
        match status_code:
            case status_codes.HTTP_400_BAD_REQUEST:
                title = _('400 - Bad request')
                error_message = _('Consult the logs for more details.')
            case status_codes.HTTP_401_UNAUTHORIZED:
                title = _('401 - Authentication failed')
                error_message = _('Sorry, authorization failed.')
                if request.htmx:
                    reload_message = _('Retry')
            case status_codes.HTTP_403_FORBIDDEN:
                title = _('403 - Access Forbidden')
                error_message = _('Sorry, you are not allowed to access this page.')
                if request.htmx:
                    reload_message = _('Retry')
            case status_codes.HTTP_404_NOT_FOUND:
                title = _('404 - Page Not Found')
                error_message = _('Sorry, the page you are looking for does not exist.')
                reload_message = None
            case status_codes.HTTP_423_LOCKED:
                title = _('The event could not be opened')
                error_message = _(
                    'The event is present on the server but could not be opened. It may be '
                    'temporarily locked by another program, by file synchronisation '
                    '(OneDrive, Google Drive, DropBox, etc.) or by antivirus software. Wait '
                    'a moment and try again. If it keeps happening, move the data folder '
                    'out of any synchronised location (Console > Parameters > Data folder < Move).'
                )
                reload_message = reload_message or _('Retry')
            case status_codes.HTTP_500_INTERNAL_SERVER_ERROR:
                title = _('500 - Internal Server Error')
                error_message = _('Sorry, an unexpected error has occurred.')
            case _:
                title = _('{status_code} - Unknown error').format(
                    status_code=status_code
                )
                error_message = _('An unexpected error occurred.')
        return HTMXTemplate(
            template_name='error.html',
            context=WebContext(request).template_context
            | {
                'reload_message': reload_message,
                'error_title': title,
                'error_message': error_message,
            },
            re_target='body',
        )

    @classmethod
    def handle_exception(
        cls, request: HTMXRequest, exception: HTTPException
    ) -> Redirect | ClientRedirect | HTMXTemplate:
        if isinstance(exception, MovedScreenException) and request.method == 'GET':
            # A screen turned into a paged screen, or the reverse: the page
            # viewing it (or refreshing it) goes to its new address.
            path = request.app.route_reverse(
                exception.route_name, **exception.path_params
            )
            if request.url.query:
                path += f'?{request.url.query}'
            if request.htmx:
                return ClientRedirect(path)
            return Redirect(path=path)
        return cls._render_error(request, getattr(exception, 'status_code', 500))

    @classmethod
    def handle_database_inaccessible(
        cls, request: HTMXRequest, exception: Exception
    ) -> Redirect | HTMXTemplate:
        # An event file that opened fine at page load can become locked (another
        # program, file sync, antivirus…) before a later action reaches it. Such
        # actions open the database directly, without going through get_event, so
        # the raised DatabaseInaccessibleException is mapped to the 423 page here
        # rather than surfacing as a generic 500 error.
        return cls._render_error(request, status_codes.HTTP_423_LOCKED)

    @classmethod
    def _render_error(
        cls, request: HTMXRequest, status_code: int
    ) -> Redirect | HTMXTemplate:
        # Prevent infinite redirect loops if the error handler itself fails
        if request.url.path.startswith('/error/'):
            return cls._error_template(request, status_code)

        # A locked event may become accessible again once the lock is released,
        # so the error is rendered on the original URL (rather than redirecting to
        # /error/423) to let the "Retry" link re-request that same URL.
        if request.htmx or status_code == status_codes.HTTP_423_LOCKED:
            return cls._error_template(request, status_code)
        return Redirect(
            path=request.app.route_reverse('http-error', status_code=status_code)
        )

    @route(
        http_method=ALL_HTTP_METHODS,
        path='/error/{status_code:int}',
        name='http-error',
    )
    async def handle_http_error(
        self, request: HTMXRequest, status_code: FromPath[int]
    ) -> HTMXTemplate:
        return self._error_template(request, status_code)

    @staticmethod
    async def _forward_events(
        socket: WebSocket, channels: ChannelsPlugin, channel_names: list[str]
    ) -> None:
        """Forwards the events published on the channels to the page until it
        goes away. A page can go away while an event is being sent to it, so a
        failed send ends the connection just as a failed read does; it can
        also be gone before its connection is accepted, when it is left or
        drawn again at once."""
        try:
            await socket.accept()
        except WebSocketDisconnect, ClientDisconnected:
            return
        async with channels.start_subscription(channel_names) as subscriber:

            async def forward_events() -> None:
                async for raw_event in subscriber.iter_events():
                    await socket.send_data(raw_event)

            try:
                async with anyio.create_task_group() as task_group:
                    task_group.start_soon(forward_events)
                    # The pages send nothing, the read only waits for them to go.
                    while True:
                        await socket.receive_data('text')
            except* WebSocketDisconnect, ClientDisconnected:
                pass

    @websocket('/ws', name='ws')
    async def ws_handler(
        self, socket: WebSocket, channels: NamedDependency[ChannelsPlugin]
    ) -> None:
        await self._forward_events(socket, channels, [APP_CHANNEL])

    @websocket('/ws/event/{event_uniq_id:str}', name='ws-event', guards=[EventGuard()])
    async def ws_event_handler(
        self,
        socket: WebSocket,
        channels: NamedDependency[ChannelsPlugin],
        event_uniq_id: FromPath[str],
    ) -> None:
        """The events of the administration pages of an event: those of the
        application and those of the event."""
        await self._forward_events(
            socket,
            channels,
            [
                APP_CHANNEL,
                event_channel(event_uniq_id),
                event_admin_channel(event_uniq_id),
            ],
        )

    @websocket(
        '/ws/event/{event_uniq_id:str}/screens',
        name='ws-event-screens',
        guards=[EventGuard(), ActionGuard(AuthAction.VIEW_PUBLIC_SCREENS)],
    )
    async def ws_event_screens_handler(
        self,
        socket: WebSocket,
        channels: NamedDependency[ChannelsPlugin],
        event_uniq_id: FromPath[str],
    ) -> None:
        """The events of the screens of an event: only those of the event."""
        await self._forward_events(socket, channels, [event_channel(event_uniq_id)])

    @post(
        path='/slow-request',
        name='slow-request',
        status_code=HTTP_204_NO_CONTENT,
    )
    async def slow_request(
        self, request: HTMXRequest, data: Annotated[SlowRequestReport, Body()]
    ) -> None:
        client = request.client.host if request.client else '?'
        logger.warning(
            'SLOW client=%s kind=%s url=%s total=%.0fms queued=%.0fms '
            'before_request=%.0fms connect=%.0fms server=%.0fms download=%.0fms '
            'transfer_size=%d',
            client,
            data.kind[:40].encode('unicode_escape').decode(),
            data.url[:300].encode('unicode_escape').decode(),
            data.total,
            data.queued,
            data.before_request,
            data.connect,
            data.server,
            data.download,
            data.transfer_size,
        )

    @get('/.well-known/appspecific/com.chrome.devtools.json')
    async def chrome_devtools_placeholder(self) -> Response:
        return Response(content='{}', media_type='application/json')

    @get('/.well-known/sharly-chess-instance')
    async def remote_access_instance(self, request: HTMXRequest) -> Response:
        """Answers which event is behind this hostname, for whoever issued it.

        Unguarded on purpose: it is asked from outside, before anyone has
        logged in, and it says nothing an attacker gains by. The nonce is only
        useful to whoever handed it down."""
        identity = remote_identity(request.headers.get('host', ''))
        if identity is None:
            # Answered rather than raised: the application turns a raised 404
            # into a redirect to a page for a person to read, and this is read
            # by the control plane.
            return Response(
                content={},
                media_type='application/json',
                status_code=status_codes.HTTP_404_NOT_FOUND,
                headers={'Cache-Control': 'no-store'},
            )
        return Response(
            content={
                'remote_uniq_id': identity.remote_uniq_id,
                'instance_nonce': identity.instance_nonce,
            },
            media_type='application/json',
            headers={'Cache-Control': 'no-store'},
        )

    @get(
        path=[
            '/apple-touch-icon.png',
            '/apple-touch-icon-precomposed.png',
            '/currentsetting.htm',
        ],
    )
    async def no_content(self) -> Response:
        return Response(status_code=HTTP_204_NO_CONTENT, content=None)
