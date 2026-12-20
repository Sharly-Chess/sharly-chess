from contextlib import suppress
from typing import Any

from litestar import get, Response
from litestar.params import FromQuery

from plugins.chess960.utils import (
    board_svg,
)
from web.controllers.base_controller import BaseController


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
