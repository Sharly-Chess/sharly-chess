from contextlib import suppress
from typing import Any

from litestar import get, Response
from litestar.params import FromQuery
from litestar.response import Redirect, Template
from litestar_htmx import HTMXRequest

from plugins.chess960.utils import (
    board_svg,
)
from web.controllers.admin.screen_admin_controller import (
    ScreenAdminRenderer,
)
from web.controllers.base_controller import BaseController


class Chess960Controller(ScreenAdminRenderer):
    @get(
        path='/event/{event_uniq_id:str}/chess960-screens',
        name='admin-event-chess960-screens-tab',
    )
    async def admin_event_chess960_screens_tab(
        self,
        request: HTMXRequest,
    ) -> Template | Redirect:
        return self._admin_event_screens_render(request, screen_type='chess960')


class Chess960SvgController(BaseController):
    @get(
        path='/chess960-svg',
        name='chess960-svg',
    )
    async def chess960_svg(
        self,
        chess960_number: FromQuery[Any] = 0,
    ) -> Response[str]:
        number: int = 0
        with suppress(ValueError):
            number = int(chess960_number)
        return Response(content=board_svg(number), media_type='image/svg+xml')
