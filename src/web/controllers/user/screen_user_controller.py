import asyncio
from datetime import datetime

from litestar import head, get
from litestar.datastructures import CacheControlHeader
from litestar.exceptions import NotFoundException
from litestar.params import FromPath
from litestar.plugins.htmx import HTMXRequest, Reswap
from litestar.response import File, Response, Template
from litestar.status_codes import HTTP_304_NOT_MODIFIED
from litestar_htmx import HTMXTemplate

from data.access_levels.actions import AuthAction
from data.screens.pdf import PdfError
from web.channels import screens_changed_at
from web.controllers.user.base_screen_user_controller import (
    BaseScreenUserController,
    DisplayControllerUserWebContext,
    DisplayControllerWaitingWebContext,
    MenuUserWebContext,
    MenuWaitingWebContext,
    PagedScreenUserWebContext,
    RotatorUserWebContext,
    RotatorWaitingWebContext,
    ScreenUserWebContext,
    ScreenEntityUserWebContext,
)
from web.guards import (
    ActionGuard,
    EventGuard,
    ViewScreenGuard,
    ViewScreenImageGuard,
    ViewRotatorGuard,
    ViewDisplayControllerGuard,
    ViewFamilyGuard,
)
from web.slideshow_images import slideshow_image_response
from web.utils import RequestUtils


class ScreenUserController(BaseScreenUserController):
    # Litestar declares `guards` on `Controller` as an instance variable, so
    # it cannot be narrowed to a class variable here.
    guards = [EventGuard()]  # noqa: RUF012

    @classmethod
    def _user_screen_refresh_needed(
        cls,
        web_context: ScreenEntityUserWebContext,
        date: float,
    ) -> bool:
        date_dt = datetime.fromtimestamp(date)
        screen = web_context.screen
        family = web_context.family
        if family and family.last_update > date_dt:
            return True
        if screen:
            if screens_changed_at(screen.event.uniq_id) > date_dt:
                return True
            if screen.last_update > date_dt:
                return True
            return screen.screen_type.refresh_needed(screen, date_dt)
        return False

    REDRAW_HEADER: str = 'X-Sharly-Chess-Redraw'
    """Asks a screen that turns its pages by itself for the page it shows, to
    draw it again if it changed, rather than for its next page."""

    def _user_rotating_screen_render(
        self, request: HTMXRequest, web_context: ScreenEntityUserWebContext
    ) -> HTMXTemplate | Reswap:
        """A screen that turns its pages by itself is always drawn when it
        turns to its next page, and only if it changed when it is drawn again."""
        date: float | None = (
            self.get_if_modified_since(request)
            if request.headers.get(self.REDRAW_HEADER)
            else None
        )
        if date is None or self._user_screen_refresh_needed(web_context, date):
            return self._user_screen_render(web_context)
        return Reswap(content=None, method='none', status_code=HTTP_304_NOT_MODIFIED)

    @get(
        path='/view/screen/{event_uniq_id:str}/{screen_uniq_id:str}',
        name='user-screen',
        guards=[ViewScreenGuard()],
    )
    async def htmx_user_screen(
        self,
        request: HTMXRequest,
    ) -> HTMXTemplate | Reswap:
        web_context = ScreenUserWebContext(request)
        date: float | None = self.get_if_modified_since(request)
        if date is None or self._user_screen_refresh_needed(web_context, date):
            return self._user_screen_render(web_context)
        return Reswap(content=None, method='none', status_code=HTTP_304_NOT_MODIFIED)

    @head(
        path='/view/screen/{event_uniq_id:str}/{screen_uniq_id:str}',
        name='user-screen-head',
        guards=[ViewScreenGuard()],
        status_code=HTTP_304_NOT_MODIFIED,
    )
    async def htmx_user_screen_head(
        self,
        request: HTMXRequest,
        event_uniq_id: FromPath[str],
        screen_uniq_id: FromPath[str],
    ) -> None:
        pass

    @get(
        path='/view/slideshow-image/{event_uniq_id:str}/{screen_uniq_id:str}/{image_id:str}',
        name='user-slideshow-image',
        guards=[ViewScreenImageGuard()],
        # The address of an image changes with its contents: unlike the
        # screens, the browser keeps it.
        cache_control=CacheControlHeader(private=True, max_age=86400),
    )
    async def user_slideshow_image(
        self,
        request: HTMXRequest,
        image_id: FromPath[str],
    ) -> File:
        return slideshow_image_response(
            RequestUtils.get_screen(request).slideshow, image_id
        )

    @get(
        path='/view/pdf-page/{event_uniq_id:str}/{screen_uniq_id:str}/{page:int}',
        name='user-pdf-page',
        guards=[ViewScreenImageGuard()],
        # The address of a page changes with its document.
        cache_control=CacheControlHeader(private=True, max_age=86400),
    )
    async def user_pdf_page(
        self,
        request: HTMXRequest,
        page: FromPath[int],
    ) -> Response[bytes]:
        """A page of the document of an image screen, among those it shows, as
        an image."""
        screen = RequestUtils.get_screen(request)
        document = screen.pdf_document
        if document is None or page not in screen.pdf_pages:
            raise NotFoundException('Page not found.')
        try:
            image = await asyncio.to_thread(document.page_image, page)
        except PdfError as error:
            raise NotFoundException('Page not shown.') from error
        return Response(content=image, media_type='image/jpeg')

    @get(
        path=[
            '/view/rotator/{event_uniq_id:str}/{rotator_id:int}/{rotator_screen_index:int}',
            '/view/rotator/{event_uniq_id:str}/{rotator_id:int}',
        ],
        name='user-rotator',
        guards=[ViewRotatorGuard()],
    )
    async def htmx_user_rotator(
        self,
        request: HTMXRequest,
        rotator_screen_index: FromPath[int] = 0,
    ) -> Template | Reswap:
        web_context = RotatorUserWebContext(request, rotator_screen_index)
        if not web_context.has_screen:
            return HTMXTemplate(
                template_name='user/waiting.html',
                context=RotatorWaitingWebContext(request).template_context,
            )
        return self._user_rotating_screen_render(request, web_context)

    @head(
        path=[
            '/view/rotator/{event_uniq_id:str}/{rotator_id:int}/{rotator_screen_index:int}',
            '/view/rotator/{event_uniq_id:str}/{rotator_id:int}',
        ],
        name='user-rotator-head',
        guards=[ViewRotatorGuard()],
        status_code=HTTP_304_NOT_MODIFIED,
    )
    async def htmx_user_rotator_head(
        self,
        request: HTMXRequest,
        rotator_screen_index: FromPath[int] = 0,
    ) -> None:
        pass

    @get(
        path=[
            '/view/paged-screen/{event_uniq_id:str}/{family_uniq_id:str}/{page_index:int}',
            '/view/paged-screen/{event_uniq_id:str}/{family_uniq_id:str}',
        ],
        name='user-paged-screen',
        guards=[ViewFamilyGuard()],
    )
    async def htmx_user_paged_screen(
        self,
        request: HTMXRequest,
        page_index: FromPath[int] = 0,
    ) -> Template | Reswap:
        web_context = PagedScreenUserWebContext(request, page_index)
        return self._user_rotating_screen_render(request, web_context)

    @get(
        path=[
            '/view/menu/{event_uniq_id:str}/{menu_id:int}/{rotator_screen_index:int}',
            '/view/menu/{event_uniq_id:str}/{menu_id:int}',
        ],
        name='user-menu',
        guards=[ActionGuard(AuthAction.VIEW_PUBLIC_SCREENS)],
    )
    async def htmx_user_menu(
        self,
        request: HTMXRequest,
        rotator_screen_index: FromPath[int] = 0,
    ) -> Template | Reswap:
        web_context = MenuUserWebContext(request, rotator_screen_index)
        if not web_context.has_screen:
            return HTMXTemplate(
                template_name='user/waiting.html',
                context=MenuWaitingWebContext(request).template_context,
            )
        date: float | None = self.get_if_modified_since(request)
        if date is None or self._user_screen_refresh_needed(web_context, date):
            return self._user_screen_render(web_context)
        return Reswap(content=None, method='none', status_code=HTTP_304_NOT_MODIFIED)

    @get(
        path=[
            '/view/display-controller/{event_uniq_id:str}/{display_controller_id:int}/{rotator_screen_index:int}',
            '/view/display-controller/{event_uniq_id:str}/{display_controller_id:int}',
        ],
        guards=[ViewDisplayControllerGuard()],
        name='user-display-controller',
    )
    async def htmx_user_display_controller(
        self,
        request: HTMXRequest,
        rotator_screen_index: FromPath[int] = 0,
    ) -> Template | Reswap:
        web_context = DisplayControllerUserWebContext(request, rotator_screen_index)
        if not web_context.has_screen:
            return HTMXTemplate(
                template_name='user/waiting.html',
                context=DisplayControllerWaitingWebContext(request).template_context,
            )
        if web_context.is_rotator:
            return self._user_rotating_screen_render(request, web_context)
        date: float | None = self.get_if_modified_since(request)
        if date is None or self._user_screen_refresh_needed(web_context, date):
            return self._user_screen_render(web_context)
        return Reswap(content=None, method='none', status_code=HTTP_304_NOT_MODIFIED)

    @head(
        path=[
            '/view/display-controller/{event_uniq_id:str}/{display_controller_id:int}/{rotator_screen_index:int}',
            '/view/display-controller/{event_uniq_id:str}/{display_controller_id:int}',
        ],
        name='user-display-controller-head',
        guards=[ViewDisplayControllerGuard()],
        status_code=HTTP_304_NOT_MODIFIED,
    )
    async def htmx_user_display_controller_head(
        self,
        request: HTMXRequest,
        event_uniq_id: FromPath[str],
        display_controller_id: FromPath[int],
        rotator_screen_index: FromPath[int] = 0,
    ) -> None:
        pass
