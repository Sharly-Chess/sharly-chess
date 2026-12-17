from typing import Any

from litestar import Response, get
from litestar.params import FromPath
from litestar.plugins.htmx import HTMXRequest
from litestar.response import Template, Redirect

from data.access_levels.actions import AuthAction
from data.tournament import Tournament
from litestar.plugins.htmx import HTMXTemplate
from web.controllers.admin.base_event_admin_controller import (
    BaseEventAdminController,
    BaseEventAdminWebContext,
)
from litestar.status_codes import HTTP_204_NO_CONTENT
from web.guards import EventGuard
from web.urls import (
    admin_event_pairings_url,
    admin_event_players_url,
    admin_event_tournaments_url,
)


class EventAdminController(BaseEventAdminController):
    # Litestar declares `guards` on `Controller` as an instance variable, so
    # it cannot be narrowed to a class variable here.
    guards = [EventGuard()]  # noqa: RUF012

    @classmethod
    def _admin_event_render(
        cls,
        web_context: BaseEventAdminWebContext,
        template_context: dict[str, Any] | None = None,
    ) -> Template:
        return cls._admin_base_event_render(
            web_context.template_context | (template_context or {}),
        )

    @get(
        path='/event/{event_uniq_id:str}',
        name='admin-event',
    )
    async def htmx_admin_event(
        self,
        request: HTMXRequest,
        event_uniq_id: FromPath[str],
    ) -> Template | Redirect:
        web_context = BaseEventAdminWebContext(request)
        if web_context.admin_event is None:
            raise RuntimeError('admin_event not defined')

        def redirect(path: str) -> Redirect:
            # The query is kept on the tab redirected to, such as
            # ?open_modal= to open a window again once back on the event.
            query = request.url.query
            return Redirect(path=f'{path}?{query}' if query else path)

        if web_context.client.can_view_pairings_tab:
            started_tournaments: list[Tournament] = [
                tournament
                for tournament in web_context.client.allowed_tournaments_for_action(
                    AuthAction.VIEW_PAIRINGS_TAB
                )
                if tournament.started
            ]
            if len(started_tournaments) > 0 and web_context:
                return redirect(
                    admin_event_pairings_url(
                        request,
                        web_context.admin_event.uniq_id,
                        started_tournaments[0].id,
                    )
                )
        if (
            web_context.admin_event.player_count
            and web_context.client.can_view_players_tab
        ):
            return redirect(
                admin_event_players_url(request, web_context.admin_event.uniq_id)
            )
        if web_context.client.can_view_tournaments_tab:
            return redirect(
                admin_event_tournaments_url(request, web_context.admin_event.uniq_id)
            )

        if web_context.client.can_view_public_screens:
            return redirect(
                request.app.route_reverse(
                    'admin-event-screens-tab'
                    if web_context.client.can_manage_screens
                    else 'admin-event-display-tab',
                    event_uniq_id=event_uniq_id,
                )
            )

        # default display with no tab selected
        return self._admin_base_event_render(web_context.template_context)

    @get(
        path='/event/{event_uniq_id:str}/data-transfer-item',
        name='event-data-transfer-item',
    )
    async def htmx_event_data_transfer_item(
        self, request: HTMXRequest
    ) -> HTMXTemplate | Response:
        web_context = BaseEventAdminWebContext(request)
        upload_item = web_context.template_context['nav_tabs'].get(
            'admin-data-transfer-item'
        )
        if not upload_item:
            return Response(status_code=HTTP_204_NO_CONTENT, content=None)

        return HTMXTemplate(
            template_name='admin/event_layout_nav_item.html',
            context=web_context.template_context
            | {
                'swap_oob': True,
                'nav_id': 'admin-data-transfer-item',
                'nav_tab': upload_item,
            },
        )
