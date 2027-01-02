import asyncio
import base64
import math
from typing import Annotated, Any

import requests
import validators
from litestar import post, get, delete, patch
from litestar.datastructures import CacheControlHeader
from litestar.enums import RequestEncodingType
from litestar.exceptions import (
    ClientException,
    NotFoundException,
    PermissionDeniedException,
)
from litestar.params import Body, FromPath, FromQuery
from litestar.plugins.htmx import ClientRefresh, HTMXRequest
from litestar.response import File, Template
from litestar.status_codes import HTTP_200_OK, HTTP_204_NO_CONTENT
from litestar_htmx import HTMXTemplate

from common.background import (
    color_behind_image,
    inline_image_data,
    uploaded_image_is_an_image,
)
from common.i18n import _, get_locale, locale_set_to, ngettext
from common.remote_file import get_remote_file
from common.sharly_chess_config import SharlyChessConfig
from data.access_levels.actions import AuthAction
from data.event import Event
from data.screens.live_layout import (
    LAYOUT_FIELDS,
    live_key,
    live_layout,
    start_live_layout,
    stop_live_layout,
    update_live_layout,
)
from data.screens.pdf import (
    PdfError,
    check_pages,
    is_uploaded_pdf,
    parse_pages,
    shown_pages,
    uploaded_pdf,
)
from data.screens.screen import Screen
from data.screens.screen_set import ScreenSet
from data.screens.family import Family
from data.screens.manager import ScreenTypeManager
from data.screens.screen_types import (
    ColumnTogglesScreenType,
    ImageScreenType,
    PlayersScreenType,
    RankingScreenType,
    ResultsScreenType,
    RoundRobinGridScreenType,
    ScreenType,
    SlideshowScreenType,
)
from data.screens.slideshow import (
    SlideshowLibrary,
    SlideshowSettings,
    SlideshowColumnsTransition,
    SlideshowTransition,
)
from utils import Utils
from utils.enum import (
    BoardSelectionMode,
    PlayersScreenBoardFormat,
    PlayersScreenOpponentFormat,
    PlayersScreenPlayerFormat,
)
from database.sqlite.event.event_database import EventDatabase
from database.sqlite.event.event_store import (
    StoredFamily,
    StoredScreen,
    StoredScreenSet,
)
from web.controllers.admin.base_event_admin_controller import (
    BaseEventAdminWebContext,
    BaseEventAdminController,
)
from litestar.response import Redirect
from web.controllers.base_controller import WebContext
from web.channels import notify_changes, publish_ws_event
from web.guards import EventGuard, ActionGuard, ManageScreenEntityGuard
from web.slideshow_images import slideshow_image_response
from web.utils import RequestUtils
from web.messages import Message
from web.session import (
    SessionScreensShowDetails,
    SessionScreensTypeFilter,
)

# A 2 MB image is ~2.8 MB once base64-encoded into a data: URI.
MAX_UPLOADED_IMAGE_CHARS = 2_800_000


class ScreenAdminWebContext(BaseEventAdminWebContext):
    def __init__(
        self,
        request: HTMXRequest,
        screen_id: int | None = None,
        screen_type_id: str | None = None,
        screen_set_id: int | None = None,
        reload_event: bool = False,
        source_family_id: int | None = None,
    ):
        super().__init__(request, reload_event)
        assert self.admin_event is not None
        # The paged screen turned into a screen (action 'convert').
        self.source_family: Family | None = None
        if source_family_id:
            try:
                self.source_family = self.admin_event.families_by_id[source_family_id]
            except KeyError:
                raise NotFoundException(
                    f'Family [{source_family_id}] not found.'
                ) from None
        self.admin_screen: Screen | None = None
        self.admin_screen_set: ScreenSet | None = None
        if screen_id:
            try:
                self.admin_screen = self.admin_event.basic_screens_by_id[screen_id]
            except KeyError:
                raise NotFoundException(f'Screen [{screen_id}] not found.') from None

        if screen_set_id:
            assert self.admin_screen is not None
            try:
                self.admin_screen_set = self.admin_screen.screen_sets_by_id[
                    screen_set_id
                ]
            except KeyError:
                raise NotFoundException(
                    f'Screen set [{screen_set_id}] not found for screen [{self.admin_screen.uniq_id}]'
                ) from None

        # The raw type id (a built-in id or a plugin-defined one).
        self.screen_type_id: str | None = None
        if self.admin_screen:
            self.screen_type_id = self.admin_screen.type
        elif self.source_family:
            self.screen_type_id = self.source_family.type
        elif screen_type_id:
            if screen_type_id not in ScreenTypeManager(self.get_admin_event()).ids():
                raise NotFoundException(f'Unknown screen type [{screen_type_id}].')
            self.screen_type_id = screen_type_id

    def get_admin_screen(self) -> Screen:
        assert self.admin_screen is not None
        return self.admin_screen

    def get_source_family(self) -> Family:
        assert self.source_family is not None
        return self.source_family

    def get_admin_screen_set(self) -> ScreenSet:
        assert self.admin_screen_set is not None
        return self.admin_screen_set

    @property
    def screen_type(self) -> ScreenType | None:
        if self.screen_type_id is None:
            return None
        return ScreenTypeManager(self.get_admin_event()).get_object(self.screen_type_id)

    def screen_tournament_options(self, screen_type: ScreenType) -> dict[str, str]:
        """The tournaments a screen of *screen_type* can show, as options."""
        return {
            self.value_to_form_data(tournament.id): tournament.name
            for tournament in self.get_admin_event().sorted_tournaments
            if screen_type.shows_tournament(tournament)
        }

    @property
    def template_context(self) -> dict[str, Any]:
        return super().template_context | {
            'admin_screen': self.admin_screen,
            'source_family': self.source_family,
            'screen_type': self.screen_type,
            'admin_screen_set': self.admin_screen_set,
        }


PLAYERS_LIVE_FIELDS: tuple[str, ...] = (
    'players_show_unpaired',
    'players_player_format',
    'players_board_format',
    'players_opponent_format',
)
"""The fields of the players screens that their live update shows."""

SLIDESHOW_LIVE_FIELDS: tuple[str, ...] = (
    'slideshow_delay',
    'slideshow_random',
    'slideshow_rows',
    'slideshow_columns',
    'slideshow_background',
    'slideshow_transition',
    'slideshow_columns_transition',
    'slideshow_navigation',
)
"""The fields of the slideshow screens that their live update shows, with the
background colour."""

PREVIEW_SIDE: int = 1280
"""The largest side of the preview of a PDF document in the form of its screen,
in pixels, shared by the pages shown."""
MIN_PREVIEW_PAGE_SIDE: int = 320

IMAGE_SETTINGS_FIELDS: tuple[str, ...] = (
    'slideshow_rows',
    'slideshow_columns',
    'slideshow_background',
    'background_color',
    *ImageScreenType.SEQUENCE_FIELDS,
)
"""The fields that the image screens share with the slideshow screens."""

RESULTS_LIVE_FIELDS: tuple[str, ...] = ('results_limit', 'results_max_age')
"""The fields of the results screens that their live update shows."""

RANKING_POINTS_LIVE_FIELDS: tuple[str, ...] = (
    'ranking_min_points',
    'ranking_max_points',
)
"""The points fields of the ranking screens that their live update shows."""


def _points_form_value(value: float | None) -> str:
    """A number of points as the edit modals show it."""
    return '' if value is None else f'{value:g}'


class ScreenAdminRenderer(BaseEventAdminController):
    # Litestar declares `guards` on `Controller` as an instance variable, so
    # it cannot be narrowed to a class variable here.
    guards = [  # noqa: RUF012
        EventGuard(),
        ActionGuard(AuthAction.VIEW_PUBLIC_SCREENS),
    ]

    @staticmethod
    def _slideshow_context(
        screen_type: ScreenType | None, data: dict[str, str]
    ) -> dict[str, Any]:
        """The slideshows to choose from for a slideshow screen, with the one it
        shows if it does not exist (any more) on this computer, and the ways
        to show their images."""
        if isinstance(screen_type, ImageScreenType):
            return {
                'slideshow_settings_class': SlideshowSettings,
                'slideshow_transition_options': SlideshowTransition.options(),
                'slideshow_columns_transition_options': SlideshowColumnsTransition.options(
                    pages=True
                ),
                'slideshow_formats': SlideshowSettings.preview_formats(),
            }
        if not isinstance(screen_type, SlideshowScreenType):
            return {}
        slideshows = SlideshowLibrary.slideshows()
        options = {'': '-'} | {
            slideshow.id: ngettext(
                '{name} ({count} image)',
                '{name} ({count} images)',
                len(slideshow.images),
            ).format(name=slideshow.name, count=len(slideshow.images))
            for slideshow in slideshows
        }
        slideshow_id = data.get('slideshow_id')
        if slideshow_id and slideshow_id not in options:
            options[slideshow_id] = _('Slideshow [{id}] not found.').format(
                id=slideshow_id
            )
        return {
            'slideshows': slideshows,
            'slideshow_options': options,
            'slideshow_settings_class': SlideshowSettings,
            'slideshow_transition_options': SlideshowTransition.options(),
            'slideshow_columns_transition_options': SlideshowColumnsTransition.options(),
            'slideshow_formats': SlideshowSettings.preview_formats(),
            # Those a new screen takes when its slideshow is chosen.
            'slideshow_settings': {'': SlideshowSettings().fields}
            | {slideshow.id: slideshow.settings.fields for slideshow in slideshows},
        }

    @staticmethod
    def live_form_overrides(
        event_uniq_id: str, kind: str, uniq_id: str
    ) -> dict[str, Any]:
        """The values the live update of the screen or family (*kind*)
        *uniq_id* shows, as values of its edit form: a modal opened while it
        is on shows them rather than the stored ones."""
        values = live_layout(event_uniq_id, live_key(kind, uniq_id)) or {}
        overrides: dict[str, Any] = {
            field: values[field]
            for field in (
                'columns',
                'font_size',
                'timer_id',
                'background_image_name',
                'pdf_pages',
                *SLIDESHOW_LIVE_FIELDS,
            )
            if field in values
        }
        if 'background_color' in values:
            overrides['background_color'] = values['background_color']
        if 'background_image' in values:
            image = values['background_image'] or ''
            uploaded = image.startswith('data:')
            overrides['background_image'] = '' if uploaded else image
            overrides['background_image_upload'] = image if uploaded else ''
        for field in PLAYERS_LIVE_FIELDS:
            if field in values:
                overrides[field] = values[field]
        for field in RESULTS_LIVE_FIELDS:
            if field in values:
                value = values[field]
                overrides[field] = '' if value is None else str(value)
        for field in RANKING_POINTS_LIVE_FIELDS:
            if field in values:
                overrides[field] = _points_form_value(values[field])
        if 'ranking_hidden_columns' in values:
            overrides['ranking_hidden_columns'] = list(values['ranking_hidden_columns'])
        if 'round_robin_grid_by_rank' in values:
            overrides['round_robin_grid_by_rank'] = bool(
                values['round_robin_grid_by_rank']
            )
        if 'message_default' in values:
            overrides['message_text_checkbox'] = bool(values['message_default'])
        if 'message_text' in values:
            overrides['message_text'] = values['message_text']
        return overrides

    @classmethod
    def with_live_overrides(
        cls, form_values: dict[str, Any], event_uniq_id: str, kind: str, uniq_id: str
    ) -> dict[str, Any]:
        """The edit form values *form_values* of the screen or family (*kind*)
        *uniq_id*, with those its live update shows (see
        `live_form_overrides`)."""
        overrides = cls.live_form_overrides(event_uniq_id, kind, uniq_id)
        hidden = overrides.pop('ranking_hidden_columns', None)
        if hidden is not None:
            prefix = ColumnTogglesScreenType.ranking_column_field('')
            for field in form_values:
                if field.startswith(prefix):
                    overrides[field] = field.removeprefix(prefix) not in hidden
        return form_values | overrides

    @staticmethod
    def live_update_context(
        kind: str, uniq_id: str, event_uniq_id: str
    ) -> dict[str, Any]:
        """What the edit modal of a screen or family needs to show the switch
        of its live update."""
        return {
            'live_update': {
                'kind': kind,
                'target': uniq_id,
                'on': live_layout(event_uniq_id, live_key(kind, uniq_id)) is not None,
            }
        }

    @staticmethod
    def screen_form_values(screen: Screen) -> dict[str, Any]:
        """The stored values of *screen*, as the values of its edit form."""
        stored_screen = screen.stored_screen
        assert stored_screen is not None
        form_values: dict[str, Any] = {
            'public': stored_screen.public,
            'name': stored_screen.name,
            'columns': stored_screen.columns,
            'font_size': stored_screen.font_size,
            'menu_text': stored_screen.menu_text,
            'timer_id': stored_screen.timer_id,
            'message_text_checkbox': stored_screen.message_default,
            'message_text': stored_screen.message_text,
        } | screen.screen_type.default_form_data(screen)
        form_values['display_controller_ids'] = [
            display_controller.id for display_controller in screen.display_controllers
        ]
        return form_values

    @classmethod
    def family_to_screen_form_values(cls, family: Family) -> dict[str, Any]:
        """The values of the paged screen *family*, as the values of the edit
        form of the screen it is turned into (the type-specific fields have
        the same names on both). The tournament and the range of the paged
        screen go to the set of the screen, which the form does not show."""
        stored_family = family.stored_family
        form_values: dict[str, Any] = {
            'public': stored_family.public,
            'name': stored_family.name,
            'columns': stored_family.columns,
            'font_size': stored_family.font_size,
            'menu_text': stored_family.menu_text,
            'timer_id': stored_family.timer_id,
            'message_text_checkbox': stored_family.message_default,
            'message_text': stored_family.message_text,
            'display_controller_ids': [
                display_controller.id
                for display_controller in family.display_controllers
            ],
        } | family.screen_type.default_family_form_data(family)
        return cls.with_live_overrides(
            form_values, family.event.uniq_id, 'family', family.uniq_id
        )

    @classmethod
    def _admin_event_screens_render(
        cls,
        request: HTMXRequest,
        modal: str | None = None,
        action: str | None = None,
        screen_id: int | None = None,
        screen_type: str | None = None,
        screen_set_id: int | None = None,
        reload_event: bool = False,
        data: dict[str, str] | None = None,
        errors: dict[str, str] | None = None,
        scroll_to_screen_id: int | str | None = None,
        edit_scrolled_to: bool = False,
        selected_item_ids: list[str] | None = None,
        source_family_id: int | None = None,
    ) -> HTMXTemplate | Redirect:
        web_context = ScreenAdminWebContext(
            request,
            screen_id=screen_id,
            screen_type_id=screen_type,
            screen_set_id=screen_set_id,
            reload_event=reload_event,
            source_family_id=source_family_id,
        )
        event = web_context.get_admin_event()
        admin_screen_types_data: dict[ScreenType, dict[str, Any]] = {
            screen_type: {}
            for screen_type in ScreenTypeManager(event).objects()
            if screen_type.supports_event_type(event.event_type)
        }
        template_context: dict[str, Any] = web_context.template_context

        if web_context.client.can_manage_screens:
            # 'admin' view
            for screen_type_ in list(admin_screen_types_data):
                items: list[Screen | Family] = [
                    *event.sorted_basic_screens_by_screen_type[screen_type_.id],
                    *event.families_by_screen_type.get(screen_type_.id, []),
                ]
                admin_screen_types_data[screen_type_]['has_screen_sets'] = (
                    screen_type_.has_screen_sets
                )
                admin_screen_types_data[screen_type_]['screens'] = sorted(
                    items,
                    key=lambda item: (
                        item.display_name if isinstance(item, Family) else item.name
                    ),
                )
                admin_screen_types_data[screen_type_]['title'] = screen_type_.name
                admin_screen_types_data[screen_type_]['creation_obstacle'] = (
                    screen_type_.creation_obstacle(event)
                )
            type_filter = SessionScreensTypeFilter(request).get()
            if not any(
                screen_type_.id == type_filter and data['screens']
                for screen_type_, data in admin_screen_types_data.items()
            ):
                type_filter = ''
            template_context |= {
                'admin_event_tab': 'admin-event-screens-tab',
                'admin_screen_types_data': admin_screen_types_data,
                'show_details': SessionScreensShowDetails(request).get(),
                'admin_screens_type_filter': type_filter,
                'admin_screens_count': sum(
                    len(data) for data in admin_screen_types_data.values()
                ),
                'scroll_to_screen_id': scroll_to_screen_id,
                # The edit form of the screen scrolled to opens too, or the
                # edit of the screens selected with it.
                'edit_scrolled_to': edit_scrolled_to,
                'selected_item_ids': selected_item_ids or [],
            }
        else:
            screen_type_obj = web_context.screen_type
            return Redirect(
                request.app.route_reverse(
                    'admin-event-display-tab', event_uniq_id=event.uniq_id
                )
                + '?browse=true&kind=screens'
                + (f'&type={screen_type_obj.id}' if screen_type_obj else '')
            )

        match modal:
            case None:
                pass
            case 'screen':
                if data is None:
                    form_values: dict[str, Any]
                    match action:
                        case 'update':
                            admin_screen = web_context.get_admin_screen()
                            form_values = cls.with_live_overrides(
                                cls.screen_form_values(admin_screen),
                                event.uniq_id,
                                'screen',
                                admin_screen.uniq_id,
                            )
                        case 'clone':
                            screen = web_context.get_admin_screen()
                            form_values = cls.screen_form_values(screen)
                            form_values['name'] = (
                                event.get_unused_screen_name(
                                    base_name=form_values['name'],
                                    screen_type=screen.screen_type,
                                )
                                if form_values['name']
                                else None
                            )
                            form_values['init_set_tournament_ids'] = list(
                                dict.fromkeys(
                                    screen_set.tournament.id
                                    for screen_set in screen.sorted_screen_sets
                                )
                            )
                        case 'create':
                            create_type = web_context.screen_type
                            assert create_type is not None
                            type_values = create_type.create_form_data(event)
                            form_values = {
                                'public': True,
                                'columns': type_values.pop('columns', None),
                                'message_text_checkbox': True,
                                # Set-based screens open on a first tournament.
                                # No default name: an unnamed screen is named
                                # automatically from its tournament(s).
                                'init_set_tournament_ids': [
                                    tournament.id
                                    for tournament in event.tournaments_by_id.values()
                                    if create_type.shows_tournament(tournament)
                                ][:1]
                                if create_type.has_screen_sets
                                else [],
                            } | type_values
                        case 'convert':
                            form_values = cls.family_to_screen_form_values(
                                web_context.get_source_family()
                            )
                        case 'delete':
                            form_values = {}
                        case _:
                            raise ValueError(f'action=[{action}]')
                    data = WebContext.values_dict_to_form_data(form_values)
                # Errors are only surfaced when passed in from a failed submit;
                # a freshly opened form must not show validation errors.
                if errors is None:
                    errors = {}
                form_screen_type = web_context.screen_type or (
                    web_context.get_admin_screen().screen_type
                    if web_context.admin_screen is not None
                    else None
                )
                template_context |= {
                    'tournament_options': (
                        web_context.screen_tournament_options(form_screen_type)
                        if form_screen_type is not None
                        else web_context.get_tournament_options()
                    ),
                    'screen_type_options': cls._get_screen_type_options(
                        family_screens_only=False, event=event
                    ),
                    'timer_options': cls._get_timer_options(event),
                    **cls._slideshow_context(form_screen_type, data),
                    'ranking_crosstable_options': cls._get_ranking_crosstable_options(),
                    'screen_uniq_ids': list(event.screens_by_uniq_id.keys()),
                    **cls._display_controller_destination_context(event),
                    'players_player_format_options': web_context.get_players_screen_player_format_options(),
                    'players_board_format_options': web_context.get_players_screen_board_format_options(),
                    'players_opponent_format_options': web_context.get_players_screen_opponent_format_options(),
                    'modal': modal,
                    'action': action,
                    'data': data,
                    'errors': errors,
                }
                if action == 'update':
                    template_context |= cls.live_update_context(
                        'screen', web_context.get_admin_screen().uniq_id, event.uniq_id
                    )
            case 'screen_sets':
                template_context |= {
                    'modal': modal,
                }
            case 'screen_set_form':
                if data is None:
                    if action == 'update' and web_context.admin_screen_set:
                        stored_screen_set = (
                            web_context.admin_screen_set.stored_screen_set
                        )
                        assert stored_screen_set is not None
                        data = {
                            'tournament_id': WebContext.value_to_form_data(
                                stored_screen_set.tournament_id
                            ),
                            'fixed_boards_str': WebContext.value_to_form_data(
                                stored_screen_set.fixed_boards_str
                            ),
                            'name': WebContext.value_to_form_data(
                                stored_screen_set.name
                            ),
                            'first': WebContext.value_to_form_data(
                                stored_screen_set.first
                            ),
                            'last': WebContext.value_to_form_data(
                                stored_screen_set.last
                            ),
                            'fixed_board_order': WebContext.value_to_form_data(
                                stored_screen_set.fixed_board_order
                                or (
                                    BoardSelectionMode.SPECIFIC.value
                                    if stored_screen_set.fixed_boards_str is not None
                                    else BoardSelectionMode.PAIRING.value
                                )
                            ),
                        }
                    else:
                        data = {}
                if errors is None:
                    errors = {}
                template_context |= {
                    'tournament_options': web_context.screen_tournament_options(
                        web_context.get_admin_screen().screen_type
                    ),
                    'modal': modal,
                    'action': action,
                    'data': data,
                    'errors': errors,
                }
            case _:
                raise ValueError(f'modal=[{modal}]')
        return cls._admin_base_event_render(template_context)


class DisplayAdminRenderer(BaseEventAdminController):
    """The display page of those who can view screens but not manage them: the
    feeds to follow, then the screens, menus and rotators to open."""

    # Litestar declares `guards` on `Controller` as an instance variable, so
    # it cannot be narrowed to a class variable here.
    guards = [  # noqa: RUF012
        EventGuard(),
        ActionGuard(AuthAction.VIEW_PUBLIC_SCREENS),
    ]

    @classmethod
    def _admin_event_display_render(
        cls,
        request: HTMXRequest,
        kind: str | None,
        type_id: str | None,
        browse: bool,
    ) -> HTMXTemplate:
        web_context = BaseEventAdminWebContext(request)
        event = web_context.get_admin_event()
        include_private = web_context.client.can_view_private_screens
        feeds = (
            event.sorted_display_controllers
            if include_private
            else event.sorted_public_display_controllers
        )
        screens = [
            screen
            for screen in event.sorted_basic_screens
            if include_private or screen.public
        ]
        families = [
            family
            for family in event.sorted_families
            if (include_private or family.public) and family.screens_by_uniq_id
        ]
        menus = event.menus_for(include_private)
        rotators = [
            rotator
            for rotator in (
                event.sorted_rotators
                if include_private
                else event.public_sorted_rotators
            )
            if rotator.rotating_screens
        ]
        groups: list[tuple[ScreenType, list[Screen | Family]]] = []
        for screen_type in ScreenTypeManager(event).objects():
            items: list[Screen | Family] = [
                screen for screen in screens if screen.type == screen_type.id
            ]
            items += [
                family for family in families if family.screen_type.id == screen_type.id
            ]
            if items:
                groups.append((screen_type, items))
        kinds = [
            (key, count)
            for key, count in (
                ('screens', sum(len(items) for _type, items in groups)),
                ('menus', len(menus)),
                ('rotators', len(rotators)),
            )
            if count
        ]
        kind_keys = [key for key, _count in kinds]
        if kind not in kind_keys:
            kind = kind_keys[0] if kind_keys else None
        if type_id not in [screen_type.id for screen_type, _items in groups]:
            type_id = ''
        return cls._admin_base_event_render(
            web_context.template_context
            | {
                'admin_event_tab': 'admin-event-display-tab',
                'display_step': 'feeds' if feeds and not browse else 'browse',
                'display_feeds': feeds,
                'display_kinds': kinds,
                'display_kind': kind,
                'display_groups': groups,
                'display_type': type_id,
                'display_menus': menus,
                'display_rotators': rotators,
            }
        )


class DisplayAdminController(DisplayAdminRenderer):
    @patch(
        path='/screens-fake-data/{event_uniq_id:str}/{fake_data:int}',
        name='admin-screens-fake-data',
        guards=[ActionGuard(AuthAction.MANAGE_SCREENS)],
    )
    async def htmx_admin_screens_fake_data(
        self, request: HTMXRequest, fake_data: FromPath[int]
    ) -> ClientRefresh:
        event = BaseEventAdminWebContext(request).get_admin_event()
        with EventDatabase(event.uniq_id, True) as database:
            database.set_screens_fake_data(bool(fake_data))
        return ClientRefresh()

    @get(
        path='/event/{event_uniq_id:str}/display',
        name='admin-event-display-tab',
    )
    async def htmx_admin_event_display_tab(
        self,
        request: HTMXRequest,
        kind: FromQuery[str | None] = None,
        type: FromQuery[str | None] = None,
        browse: FromQuery[bool] = False,
    ) -> HTMXTemplate:
        return self._admin_event_display_render(request, kind, type, browse)


class ScreenAdminController(ScreenAdminRenderer):
    # Litestar declares `guards` on `Controller` as an instance variable, so
    # it cannot be narrowed to a class variable here.
    guards = [  # noqa: RUF012
        EventGuard(),
        ActionGuard(AuthAction.VIEW_PUBLIC_SCREENS),
        ManageScreenEntityGuard('screen_id'),
    ]

    @classmethod
    def _admin_validate_screen_update_data(
        cls,
        action: str | None,
        web_context: ScreenAdminWebContext,
        data: dict[str, str] | None = None,
    ) -> StoredScreen:
        event = web_context.get_admin_event()
        errors: dict[str, str] = {}
        if data is None:
            data = {}
        field: str
        type_: str
        init_set_tournament_ids: list[int] = []
        match action:
            case 'convert':
                # The set of the screen shows the tournament of the paged
                # screen, which the form does not show.
                family = web_context.get_source_family()
                type_ = family.type
                if family.tournament_id is not None:
                    init_set_tournament_ids = [family.tournament_id]
            case 'create' | 'clone':
                if action == 'create':
                    screen_type = web_context.screen_type
                    assert screen_type is not None
                    assert web_context.screen_type_id is not None
                    type_ = web_context.screen_type_id
                    if not screen_type.supports_event_type(event.event_type):
                        raise ValueError(
                            f'Screen type [{type_}] is not available for '
                            f'[{event.event_type}] events.'
                        )
                else:
                    screen_type = web_context.get_admin_screen().screen_type
                    type_ = screen_type.id
                # Set-based screens open on their tournaments, a set each;
                # standalone ones (results, image) don't take any.
                if screen_type.has_screen_sets:
                    field = 'init_set_tournament_ids'
                    try:
                        init_set_tournament_ids = list(
                            dict.fromkeys(WebContext.form_data_to_list_int(data, field))
                        )
                    except ValueError:
                        init_set_tournament_ids = []
                    if not init_set_tournament_ids or any(
                        tournament_id not in event.tournaments_by_id
                        or not screen_type.shows_tournament(
                            event.tournaments_by_id[tournament_id]
                        )
                        for tournament_id in init_set_tournament_ids
                    ):
                        errors[field] = _('Please choose the tournaments.')
            case 'update' | 'delete':
                stored_screen = web_context.get_admin_screen().stored_screen
                assert stored_screen is not None
                type_ = stored_screen.type
            case _:
                raise ValueError(f'action=[{action}]')
        name: str | None = None
        public: bool | None = None
        menu_text: str | None = None
        columns: int | None = None
        font_size: int | None = None
        timer_id: int | None = None
        message_default: bool = True
        message_text: str | None = None
        # Type-specific StoredScreen fields, extracted by the screen type.
        type_values: dict[str, Any] = {}
        # Plugin-provided screen data, persisted into StoredScreen.plugin_data.
        plugin_data: dict[str, dict[str, Any]] = {}
        match action:
            case 'create' | 'clone' | 'update' | 'convert':
                name = WebContext.form_data_to_str(data, 'name') or ''
                public = WebContext.form_data_to_bool(data, 'public')
                field = 'columns'
                columns = WebContext.read_int_field(
                    data,
                    field,
                    errors,
                    minimum=Screen.COLUMNS_MIN,
                    maximum=Screen.COLUMNS_MAX,
                    message=_('An integer between {min} and {max} is expected.').format(
                        min=Screen.COLUMNS_MIN, max=Screen.COLUMNS_MAX
                    ),
                )
                field = 'font_size'
                font_size = WebContext.read_int_field(
                    data,
                    field,
                    errors,
                    minimum=Screen.FONT_SIZE_MIN,
                    maximum=Screen.FONT_SIZE_MAX,
                    message=_('An integer between {min} and {max} is expected.').format(
                        min=Screen.FONT_SIZE_MIN, max=Screen.FONT_SIZE_MAX
                    ),
                )
                menu_text = WebContext.form_data_to_str(data, 'menu_text', '')
                field = 'timer_id'
                timer_id = WebContext.read_int_field(data, field, errors)
                if timer_id and timer_id not in event.timers_by_id:
                    errors[field] = _('Timer [{timer_id}] not found.').format(
                        timer_id=timer_id
                    )
                screen_type = web_context.screen_type
                assert screen_type is not None
                type_values = screen_type.read_form_data(data, errors, event)
                for (
                    plugin_id,
                    plugin_data_class,
                ) in screen_type.plugin_data_classes.items():
                    previous_object = (
                        web_context.admin_screen.plugin_data.get(plugin_id)
                        if web_context.admin_screen
                        else None
                    )
                    plugin_data[plugin_id] = plugin_data_class.from_form_data(
                        data, action=action, previous_object=previous_object
                    ).to_stored_value()
                # The background image URL's format and reachability are checked
                # here since that is network I/O (kept out of the data layer).
                if 'background_image' in type_values:
                    field = 'background_image'
                    background_image = type_values[field]
                    # The colour that the image is laid on, when it is its own.
                    image_color: str | None = None
                    own_color = type_values['slideshow_background'] == 'images'
                    if not background_image:
                        errors[field] = _('Please enter an image URL or upload a file.')
                    elif is_uploaded_pdf(background_image):
                        try:
                            page_count = uploaded_pdf(background_image).page_count
                        except PdfError as error:
                            errors[field] = str(error)
                        else:
                            if message := check_pages(
                                type_values['pdf_pages'], page_count
                            ):
                                errors['pdf_pages'] = message
                            elif own_color:
                                image_color = cls._image_background_color(
                                    background_image, type_values['pdf_pages']
                                )
                    elif background_image.startswith('data:'):
                        # An uploaded image, stored inline in the event database.
                        if len(background_image) > MAX_UPLOADED_IMAGE_CHARS:
                            errors[field] = _(
                                'The uploaded image is too large (max 2 MB).'
                            )
                        elif not uploaded_image_is_an_image(background_image):
                            # The form keeps a file that is no image from
                            # being uploaded at all; a form sent all the same
                            # is answered with the same message.
                            errors[field] = _(
                                'This file is not an image or a PDF document: choose a JPEG, PNG, GIF, WebP, SVG or PDF file.'
                            )
                        elif own_color:
                            image_color = cls._image_background_color(background_image)
                    elif not validators.url(background_image):
                        errors[field] = _('Invalid URL [{background_image}].').format(
                            background_image=background_image
                        )
                    else:
                        try:
                            response = get_remote_file(background_image)
                            if response.status_code != 200:
                                errors[field] = _(
                                    'URL [{url}] responded code [{code}].'
                                ).format(
                                    url=background_image, code=response.status_code
                                )
                            elif response.content.startswith(b'%PDF-'):
                                errors[field] = _(
                                    'This URL is that of a PDF document: download it, then upload it here.'
                                )
                            elif own_color:
                                image_color = color_behind_image(response.content)
                        except requests.RequestException as ce:
                            errors[field] = _(
                                'URL [{url}] did not respond (error: [{error}]).'
                            ).format(url=background_image, error=str(ce))
                    if image_color:
                        type_values['background_color'] = image_color
                field = 'message_text'
                message_default = WebContext.form_data_to_bool(
                    data, field + '_checkbox'
                )
                if (
                    message_default
                    and web_context.admin_screen
                    and web_context.admin_screen.stored_screen
                ):
                    # do not change the original value when the default message is used
                    # (needed since disabled fields are not submitted)
                    message_text = web_context.admin_screen.stored_screen.message_text
                elif message_default and web_context.source_family:
                    # the message of the paged screen turned into a screen
                    message_text = web_context.source_family.stored_family.message_text
                else:
                    message_text = WebContext.form_data_to_str(data, field)
                if action == 'update':
                    uniq_id = web_context.get_admin_screen().uniq_id
                elif action == 'convert':
                    # The screen keeps the address of the paged screen, unless
                    # another screen already has it.
                    uniq_id = event.get_unused_screen_uniq_id(
                        base_uniq_id=web_context.get_source_family().uniq_id
                    )
                else:
                    uniq_id = event.get_unused_screen_uniq_id(
                        web_context.screen_type,
                        Utils.name_to_uniq_id(name) if name else None,
                    )
            case 'delete':
                uniq_id = ''
            case _:
                raise ValueError(f'action=[{action}]')

        screen_id: int | None = None
        if web_context.admin_screen and action not in [
            'create',
            'clone',
        ]:
            screen_id = web_context.admin_screen.id

        return StoredScreen(
            id=screen_id,
            uniq_id=uniq_id,
            type=type_,
            public=bool(public),
            name=name,
            columns=columns,
            font_size=font_size,
            menu_text=menu_text,
            timer_id=timer_id,
            message_default=message_default,
            message_text=message_text,
            plugin_data=plugin_data,
            errors=errors,
            init_set_tournament_ids=init_set_tournament_ids,
            **type_values,
        )

    @staticmethod
    def _read_screen_set_form_data(
        web_context: ScreenAdminWebContext,
        data: dict[str, str] | None = None,
    ) -> tuple[dict[str, Any] | None, dict[str, str]]:
        """Validate the screen-set form. Returns a (values, errors) tuple: the
        values dict (tournament_id/name/first/last/fixed_boards_str) is None
        when validation failed."""
        errors: dict[str, str] = {}
        if data is None:
            data = {}
        tournament_id: int | None = None
        name: str | None
        first: int | None = None
        last: int | None = None
        field = 'name'
        name = WebContext.form_data_to_str(data, field)
        field = 'tournament_id'

        event = web_context.get_admin_event()
        screen = web_context.get_admin_screen()
        try:
            if len(event.tournaments_by_id) == 1:
                tournament_id = next(iter(event.tournaments_by_id.keys()))
                data[field] = WebContext.value_to_form_data(tournament_id)
            else:
                tournament_id = WebContext.form_data_to_int(data, field)
                if not tournament_id:
                    errors[field] = _('Please choose the tournament.')
                elif tournament_id not in event.tournaments_by_id:
                    errors[field] = _('Tournament [{tournament_id}] not found.').format(
                        tournament_id=tournament_id
                    )
        except ValueError:
            errors[field] = _('A positive integer is expected.')
        if (
            field not in errors
            and tournament_id in event.tournaments_by_id
            and not screen.screen_type.shows_tournament(
                event.tournaments_by_id[tournament_id]
            )
        ):
            errors[field] = _('This screen cannot show this tournament.')
        mode: BoardSelectionMode | None = None
        if screen.screen_type.supports_fixed_boards:
            mode_value = WebContext.form_data_to_str(data, 'fixed_board_order') or ''
            if mode_value and mode_value not in {m.value for m in BoardSelectionMode}:
                errors['fixed_board_order'] = _('Invalid value.')
            else:
                mode = (
                    BoardSelectionMode(mode_value)
                    if mode_value
                    else BoardSelectionMode.PAIRING
                )
        fixed_boards_str: str | None = None
        if mode == BoardSelectionMode.SPECIFIC:
            # Explicit board numbers; first/last are not used.
            fixed_boards_str = WebContext.form_data_to_str(data, 'fixed_boards_str')
            if fixed_boards_str:
                for fixed_board_str in map(str.strip, fixed_boards_str.split(',')):
                    if fixed_board_str:
                        try:
                            int(fixed_board_str)
                        except ValueError:
                            errors['fixed_boards_str'] = _(
                                'Invalid board number [{fixed_board_str}].'
                            ).format(fixed_board_str=fixed_board_str)
                            break
        else:
            # Range by first/last (pairing position or board number); any
            # explicit board list is cleared.
            field = 'first'
            first = WebContext.read_int_field(data, field, errors, minimum=1)
            field = 'last'
            last = WebContext.read_int_field(data, field, errors, minimum=1)
            if first and last and first > last:
                error: str = _(
                    'Numbers {first} and {last} are not compatible ({first} > {last}).'
                ).format(first=first, last=last)
                errors['first'] = error
                errors['last'] = error

        if errors:
            return None, errors

        assert tournament_id is not None
        return {
            'tournament_id': tournament_id,
            'name': name,
            'first': first,
            'last': last,
            'fixed_boards_str': fixed_boards_str,
            'fixed_board_order': mode.value if mode else None,
        }, errors

    @get(
        path='/event/{event_uniq_id:str}/screens',
        name='admin-event-screens-tab',
    )
    async def htmx_admin_event_screens_tab(
        self,
        request: HTMXRequest,
        show_details: FromQuery[bool | None],
        screen_type_filter: FromQuery[str | None],
        scroll_to: FromQuery[str | None] = None,
        edit: FromQuery[bool] = False,
        selected: FromQuery[list[str] | None] = None,
    ) -> Template | Redirect:
        if show_details is not None:
            SessionScreensShowDetails(request).set(show_details)
        if screen_type_filter is not None:
            SessionScreensTypeFilter(request).set(screen_type_filter)
        return self._admin_event_screens_render(
            request,
            scroll_to_screen_id=scroll_to,
            edit_scrolled_to=edit,
            selected_item_ids=selected,
        )

    @get(
        path='/screen-modal/create/{event_uniq_id:str}/{screen_type:str}',
        name='admin-screen-create-modal',
    )
    async def htmx_admin_screen_create_modal(
        self,
        request: HTMXRequest,
        screen_type: FromPath[str],
    ) -> Template | Redirect:
        return self._admin_event_screens_render(
            request,
            modal='screen',
            action='create',
            screen_id=None,
            screen_type=screen_type,
        )

    @get(
        path='/screen-modal/{action:str}/{event_uniq_id:str}/{screen_id:int}',
        name='admin-screen-modal',
    )
    async def htmx_admin_screen_modal(
        self,
        request: HTMXRequest,
        action: FromPath[str],
        screen_id: FromPath[int | None],
    ) -> Template | Redirect:
        return self._admin_event_screens_render(
            request,
            modal='screen',
            action=action,
            screen_id=screen_id,
        )

    @staticmethod
    def _image_background_color(image: str, pages: str | None = None) -> str | None:
        """The colour the image given by the form is laid on, read from an
        upload's bytes or from what its URL answers. ``None`` when there is
        no image to read: none given, or a URL that does not answer. A PDF
        document gives the colour of the first of its *pages* that is shown."""
        if not image:
            return None
        if is_uploaded_pdf(image):
            try:
                document = uploaded_pdf(image)
                page, *_others = shown_pages(pages, document.page_count) or [1]
                return document.page_color(page)
            except PdfError, ValueError:
                return None
        if image.startswith('data:'):
            image_data = inline_image_data(image)
        elif not validators.url(image):
            return None
        else:
            try:
                response = get_remote_file(image)
            except requests.RequestException:
                return None
            if response.status_code != 200:
                return None
            image_data = response.content
        return color_behind_image(image_data) if image_data else None

    @post(
        path='/screen-image-color/{event_uniq_id:str}',
        name='admin-screen-image-color',
        guards=[ActionGuard(AuthAction.MANAGE_SCREENS)],
    )
    async def htmx_admin_screen_image_color(
        self,
        request: HTMXRequest,
        data: Annotated[
            dict[str, str | list[str]],
            Body(media_type=RequestEncodingType.URL_ENCODED),
        ],
    ) -> str:
        """The colour of the image the screen form holds, for the button
        that fills the colour field in; an empty answer when there is no
        image to read it from. The image is read in a worker thread, a URL
        being fetched."""
        form_data = WebContext.flatten_list_data(data)
        image = form_data.get('background_image_upload') or form_data.get(
            'background_image', ''
        )
        return (
            await asyncio.to_thread(
                self._image_background_color, image, form_data.get('pdf_pages')
            )
            or ''
        )

    @post(
        path='/screen-pdf-preview/{event_uniq_id:str}',
        name='admin-screen-pdf-preview',
        guards=[ActionGuard(AuthAction.MANAGE_SCREENS)],
        status_code=HTTP_200_OK,
    )
    async def htmx_admin_screen_pdf_preview(
        self,
        request: HTMXRequest,
        data: Annotated[
            dict[str, str | list[str]],
            Body(media_type=RequestEncodingType.URL_ENCODED),
        ],
    ) -> dict[str, Any]:
        """What the form of the image screens shows of the PDF document it
        holds: the numbers of the pages shown, the first ones as data: URIs
        with the colours they are laid on, and its number of pages, or the error of a document that
        cannot be shown."""
        form_data = WebContext.flatten_list_data(data)
        locale = get_locale()

        def cells(field: str) -> int:
            value = form_data.get(field, '')
            number = int(value) if value.isdecimal() else 1
            return min(max(number, 1), SlideshowSettings.MAX_CELLS)

        rows, columns = cells('slideshow_rows'), cells('slideshow_columns')
        largest_side = max(MIN_PREVIEW_PAGE_SIDE, PREVIEW_SIDE // max(rows, columns))

        def preview() -> dict[str, Any]:
            with locale_set_to(locale):
                try:
                    document = uploaded_pdf(
                        form_data.get('background_image_upload', '')
                    )
                    count = document.page_count
                    try:
                        pages = shown_pages(form_data.get('pdf_pages'), count)
                    except ValueError:
                        pages = [1]
                    images = [
                        {
                            'url': 'data:image/jpeg;base64,'
                            + base64.b64encode(
                                document.page_image(page, largest_side)
                            ).decode(),
                            'color': document.page_color(page),
                        }
                        for page in pages[: rows * columns]
                    ]
                except PdfError as error:
                    return {'error': str(error)}
                return {
                    'images': images,
                    'numbers': pages,
                    'pages': ngettext(
                        'The document has {count} page.',
                        'The document has {count} pages.',
                        count,
                    ).format(count=count),
                }

        return await asyncio.to_thread(preview)

    # The form of the slideshow screens shows the images of the slideshows to those
    # who choose among them, whether they manage them or not.
    @get(
        path='/slideshow-image/{event_uniq_id:str}/{slideshow_id:str}/{image_id:str}',
        name='admin-slideshow-image',
        guards=[ActionGuard(AuthAction.MANAGE_SCREENS)],
        cache_control=CacheControlHeader(private=True, max_age=86400),
    )
    async def htmx_admin_slideshow_image(
        self, slideshow_id: FromPath[str], image_id: FromPath[str]
    ) -> File:
        return slideshow_image_response(SlideshowLibrary.find(slideshow_id), image_id)

    @staticmethod
    def _show_screen_type(request: HTMXRequest, screen_type: str) -> None:
        """Keeps a screen just created or duplicated in view: the filter on
        another type gives way to the screen's own."""
        type_filter = SessionScreensTypeFilter(request)
        if type_filter.get() not in ('', screen_type):
            type_filter.set(screen_type)

    async def _admin_screen_update(
        self,
        request: HTMXRequest,
        action: str,
        screen_id: int | None,
        screen_type: str | None,
        data: Annotated[
            dict[str, str],
            Body(media_type=RequestEncodingType.URL_ENCODED),
        ],
        source_family_id: int | None = None,
    ) -> Template | Redirect:
        assert (
            screen_id is not None
            or screen_type is not None
            or source_family_id is not None
        )
        match action:
            case 'update' | 'delete' | 'clone' | 'create' | 'convert':
                web_context = ScreenAdminWebContext(
                    request,
                    screen_id=screen_id,
                    screen_type_id=screen_type,
                    source_family_id=source_family_id,
                )
            case _:
                raise ValueError(f'action=[{action}]')

        event = web_context.get_admin_event()
        # The validation checks that a background image URL answers, and
        # reads the colour the image is laid on. It runs in a worker thread,
        # which is given the locale of the request (the locale is
        # thread-local) for its error messages.
        locale = get_locale()

        def validate() -> StoredScreen:
            with locale_set_to(locale):
                return self._admin_validate_screen_update_data(
                    action, web_context, data
                )

        stored_screen: StoredScreen = await asyncio.to_thread(validate)
        display_controller_ids = self._read_display_controller_ids(
            data, stored_screen.errors, event
        )
        if stored_screen.errors:
            return self._admin_event_screens_render(
                request,
                modal='screen',
                action=action,
                screen_id=screen_id,
                screen_type=screen_type,
                data=data,
                errors=stored_screen.errors,
                source_family_id=source_family_id,
            )
        scroll_to_screen_id: int | None = None
        with EventDatabase(event.uniq_id, write=True) as event_database:
            match action:
                case 'create':
                    # The tournaments chosen in the creation form, a screen set
                    # each, kept aside as add_stored_screen() does not store them.
                    init_set_tournament_ids = stored_screen.init_set_tournament_ids
                    stored_screen = event_database.add_stored_screen(stored_screen)
                    assert stored_screen.id is not None
                    event_database.set_stored_screen_display_controllers(
                        stored_screen.id, display_controller_ids
                    )
                    self._show_screen_type(request, stored_screen.type)
                    scroll_to_screen_id = stored_screen.id
                    if (
                        ScreenTypeManager(event)
                        .get_object(stored_screen.type)
                        .has_screen_sets
                    ):
                        if not init_set_tournament_ids:
                            raise RuntimeError(
                                'Missing data: not able to create default screen set'
                            )
                        for tournament_id in init_set_tournament_ids:
                            event_database.add_stored_screen_set(
                                stored_screen.id, tournament_id
                            )
                    Message.success(
                        request,
                        _('Screen [{screen_uniq_id}] has been created.').format(
                            screen_uniq_id=stored_screen.uniq_id
                        ),
                    )
                case 'clone':
                    screen = web_context.get_admin_screen()
                    init_set_tournament_ids = stored_screen.init_set_tournament_ids
                    stored_screen = event_database.add_stored_screen(stored_screen)
                    assert stored_screen.id is not None
                    event_database.set_stored_screen_display_controllers(
                        stored_screen.id, display_controller_ids
                    )
                    self._show_screen_type(request, stored_screen.type)
                    scroll_to_screen_id = stored_screen.id
                    if screen.screen_type.has_screen_sets:
                        # The sets of the tournaments kept are copied, ranges
                        # and names included; a tournament added gets a set.
                        cloned_tournament_ids: set[int] = set()
                        for screen_set in screen.sorted_screen_sets:
                            assert screen_set.id is not None
                            if screen_set.tournament.id in init_set_tournament_ids:
                                event_database.clone_stored_screen_set(
                                    screen_set.id, stored_screen.id
                                )
                                cloned_tournament_ids.add(screen_set.tournament.id)
                        for tournament_id in init_set_tournament_ids:
                            if tournament_id not in cloned_tournament_ids:
                                event_database.add_stored_screen_set(
                                    stored_screen.id, tournament_id
                                )
                    Message.success(
                        request,
                        _('Screen [{screen_uniq_id}] has been created.').format(
                            screen_uniq_id=stored_screen.uniq_id
                        ),
                    )
                case 'update':
                    stored_screen = event_database.update_stored_screen(stored_screen)
                    assert stored_screen.id is not None
                    self.end_live_layout_on_save(
                        event_database.uniq_id, 'screen', stored_screen
                    )
                    event_database.set_stored_screen_display_controllers(
                        stored_screen.id, display_controller_ids
                    )
                    scroll_to_screen_id = stored_screen.id
                    Message.success(
                        request,
                        _('Screen [{screen_uniq_id}] has been updated.').format(
                            screen_uniq_id=stored_screen.uniq_id
                        ),
                    )
                case 'convert':
                    family = web_context.get_source_family()
                    stored_screen = event_database.add_stored_screen(stored_screen)
                    assert stored_screen.id is not None
                    event_database.set_stored_screen_display_controllers(
                        stored_screen.id, display_controller_ids
                    )
                    # The set of the screen shows the tournament and the range
                    # of the paged screen.
                    if family.tournament_id is not None:
                        stored_screen_set = event_database.add_stored_screen_set(
                            stored_screen.id, family.tournament_id
                        )
                        stored_screen_set.first = family.first
                        stored_screen_set.last = family.last
                        stored_screen_set.fixed_board_order = family.fixed_board_order
                        event_database.update_stored_screen_set(stored_screen_set)
                    event_database.move_stored_family_references_to_screen(
                        family.id, stored_screen.id
                    )
                    # The live update of the paged screen goes with it.
                    stop_live_layout(
                        event_database.uniq_id, live_key('family', family.uniq_id)
                    )
                    event_database.delete_stored_family(family.id)
                    self._show_screen_type(request, stored_screen.type)
                    scroll_to_screen_id = stored_screen.id
                    Message.success(
                        request,
                        (
                            _(
                                'Paged screen [{family_uniq_id}] has been turned into a screen.'
                            )
                            if stored_screen.uniq_id == family.uniq_id
                            else _(
                                'Paged screen [{family_uniq_id}] has been turned into screen [{screen_uniq_id}].'
                            )
                        ).format(
                            family_uniq_id=family.uniq_id,
                            screen_uniq_id=stored_screen.uniq_id,
                        ),
                    )
                case 'delete':
                    screen = web_context.get_admin_screen()
                    event_database.delete_stored_screen(screen.id)
                    Message.success(
                        request,
                        _('Screen [{screen_uniq_id}] has been deleted.').format(
                            screen_uniq_id=screen.uniq_id
                        ),
                    )
                case _:
                    raise ValueError(f'action=[{action}]')

        return self._admin_event_screens_render(
            request, reload_event=True, scroll_to_screen_id=scroll_to_screen_id
        )

    @post(
        path='/screen-create/{event_uniq_id:str}/{screen_type:str}',
        name='admin-screen-create',
        guards=[ActionGuard(AuthAction.MANAGE_SCREENS)],
    )
    async def htmx_admin_screen_create(
        self,
        request: HTMXRequest,
        data: Annotated[
            dict[str, str | list[str]],
            Body(media_type=RequestEncodingType.URL_ENCODED),
        ],
        screen_type: FromPath[str],
    ) -> Template | Redirect:
        return await self._admin_screen_update(
            request,
            action='create',
            screen_id=None,
            screen_type=screen_type,
            data=WebContext.flatten_list_data(data),
        )

    @get(
        path='/screen-convert-modal/{event_uniq_id:str}/{family_id:int}',
        name='admin-screen-convert-modal',
        guards=[ActionGuard(AuthAction.MANAGE_SCREENS)],
    )
    async def htmx_admin_screen_convert_modal(
        self,
        request: HTMXRequest,
        family_id: FromPath[int],
    ) -> Template | Redirect:
        """The edit form of the screen the paged screen *family_id* turns
        into, filled with the values of the paged screen."""
        return self._admin_event_screens_render(
            request,
            modal='screen',
            action='convert',
            source_family_id=family_id,
        )

    @post(
        path='/screen-convert/{event_uniq_id:str}/{family_id:int}',
        name='admin-screen-convert',
        guards=[ActionGuard(AuthAction.MANAGE_SCREENS)],
    )
    async def htmx_admin_screen_convert(
        self,
        request: HTMXRequest,
        family_id: FromPath[int],
        data: Annotated[
            dict[str, str | list[str]],
            Body(media_type=RequestEncodingType.URL_ENCODED),
        ],
    ) -> Template | Redirect:
        """Turns the paged screen *family_id* into a screen."""
        return await self._admin_screen_update(
            request,
            action='convert',
            screen_id=None,
            screen_type=None,
            data=WebContext.flatten_list_data(data),
            source_family_id=family_id,
        )

    @post(
        path='/screen-clone/{event_uniq_id:str}/{screen_id:int}',
        name='admin-screen-clone',
    )
    async def htmx_admin_screen_clone(
        self,
        request: HTMXRequest,
        screen_id: FromPath[int],
        data: Annotated[
            dict[str, str | list[str]],
            Body(media_type=RequestEncodingType.URL_ENCODED),
        ],
    ) -> Template | Redirect:
        return await self._admin_screen_update(
            request,
            action='clone',
            screen_id=screen_id,
            screen_type=None,
            data=WebContext.flatten_list_data(data),
        )

    @patch(
        path='/screen-update/{event_uniq_id:str}/{screen_id:int}',
        name='admin-screen-update',
    )
    async def htmx_admin_screen_update(
        self,
        request: HTMXRequest,
        screen_id: FromPath[int],
        data: Annotated[
            dict[str, str | list[str]],
            Body(media_type=RequestEncodingType.URL_ENCODED),
        ],
    ) -> Template | Redirect:
        return await self._admin_screen_update(
            request,
            action='update',
            screen_id=screen_id,
            screen_type=None,
            data=WebContext.flatten_list_data(data),
        )

    @patch(
        path='/screen-uniq-id-update/{event_uniq_id:str}/{screen_id:int}',
        name='admin-screen-uniq-id-update',
    )
    async def htmx_admin_screen_uniq_id_update(
        self,
        request: HTMXRequest,
        data: Annotated[
            dict[str, str],
            Body(media_type=RequestEncodingType.URL_ENCODED),
        ],
        screen_id: FromPath[int],
    ) -> HTMXTemplate:
        web_context = ScreenAdminWebContext(request, screen_id)
        event = web_context.get_admin_event()
        screen = web_context.get_admin_screen()
        new_uniq_id = WebContext.form_data_to_str(data, 'uniq_id')
        if (
            not new_uniq_id
            or not SharlyChessConfig.uniq_id_regex.match(new_uniq_id)
            or (
                new_uniq_id != screen.uniq_id
                and new_uniq_id in event.screens_by_uniq_id
            )
        ):
            # No precise error (validated in JS)
            raise ClientException(f'Invalid uniq ID [{new_uniq_id}].')
        stored_screen = screen.stored_screen
        assert stored_screen is not None
        stored_screen.uniq_id = new_uniq_id
        with EventDatabase(event.uniq_id, True) as database:
            database.update_stored_screen(stored_screen)

        web_context = ScreenAdminWebContext(request, screen_id, reload_event=True)
        event = web_context.get_admin_event()
        return HTMXTemplate(
            template_name='/admin/screens/screen_update_modal_header.html',
            context=web_context.template_context
            | {
                'screen_uniq_ids': list(event.screens_by_uniq_id.keys()),
                'oob_eye_link': True,
            },
            re_swap='innerHTML',
            re_target='.sc-modal-subtitle',
        )

    # The actions on the live update of a screen that only the clients that
    # manage the screens make, from the edit modals; the others are made from
    # the controls shown on the screens, by any client that sees them.
    LIVE_MANAGER_ACTIONS: tuple[str, ...] = ('start', 'stop', 'cancel')
    LIVE_ACTIONS: tuple[str, ...] = (*LIVE_MANAGER_ACTIONS, 'update', 'save')

    @staticmethod
    def _live_target(
        event: Event, target_kind: str, target_uniq_id: str
    ) -> Screen | Family:
        """The screen or the family whose live update is acted on."""
        try:
            match target_kind:
                case 'screen':
                    screen = event.screens_by_uniq_id[target_uniq_id]
                    if screen.stored_screen is None:
                        raise KeyError(target_uniq_id)
                    return screen
                case 'family':
                    return event.families_by_uniq_id[target_uniq_id]
        except KeyError:
            pass
        raise NotFoundException(
            f'Screen [{target_kind}:{target_uniq_id}] not found.'
        ) from None

    @staticmethod
    def read_live_layout_values(
        target: Screen | Family, data: dict[str, str]
    ) -> dict[str, Any]:
        """The layout values given by *data* (the fields of the edit form
        that the live update shows), checked against what the screen or the
        family can show. Only the fields present in *data* are read."""
        screen_type = target.screen_type
        event = target.event
        values: dict[str, Any] = {}
        errors: dict[str, str] = {}
        if 'columns' in data and screen_type.columns_adjustable:
            values['columns'] = WebContext.read_int_field(
                data,
                'columns',
                errors,
                minimum=Screen.COLUMNS_MIN,
                maximum=Screen.COLUMNS_MAX,
            )
        if 'font_size' in data and screen_type.font_size_adjustable:
            values['font_size'] = WebContext.read_int_field(
                data,
                'font_size',
                errors,
                minimum=Screen.FONT_SIZE_MIN,
                maximum=Screen.FONT_SIZE_MAX,
            )
        if 'timer_id' in data:
            timer_id = WebContext.read_int_field(data, 'timer_id', errors, minimum=1)
            if timer_id is not None and timer_id not in event.timers_by_id:
                errors['timer_id'] = 'unknown timer'
            values['timer_id'] = timer_id
        if isinstance(screen_type, ImageScreenType):
            if 'background_image' in data:
                image = (data.get('background_image') or '').strip()
                if is_uploaded_pdf(image):
                    try:
                        uploaded_pdf(image)
                    except PdfError:
                        errors['background_image'] = 'invalid document'
                elif image.startswith('data:'):
                    if len(
                        image
                    ) > MAX_UPLOADED_IMAGE_CHARS or not uploaded_image_is_an_image(
                        image
                    ):
                        errors['background_image'] = 'invalid image'
                elif image and not validators.url(image):
                    errors['background_image'] = 'invalid URL'
                values['background_image'] = image
            if 'background_image_name' in data:
                values['background_image_name'] = WebContext.form_data_to_str(
                    data, 'background_image_name'
                )
            if 'pdf_pages' in data:
                values['pdf_pages'] = WebContext.form_data_to_str(data, 'pdf_pages')
                try:
                    parse_pages(values['pdf_pages'])
                except ValueError:
                    errors['pdf_pages'] = 'invalid pages'
            values |= {
                field: value
                for field, value in SlideshowScreenType.read_settings(
                    dict(data), errors
                ).items()
                if field in data and field in IMAGE_SETTINGS_FIELDS
            }
        if isinstance(screen_type, SlideshowScreenType):
            values |= {
                field: value
                for field, value in screen_type.read_settings(
                    dict(data), errors
                ).items()
                if field in data
            }
        if (
            isinstance(screen_type, (ImageScreenType, SlideshowScreenType))
            and 'slideshow_navigation' in data
        ):
            values['slideshow_navigation'] = WebContext.form_data_to_bool(
                data, 'slideshow_navigation'
            )
        if isinstance(screen_type, PlayersScreenType):
            if 'players_show_unpaired' in data:
                values['players_show_unpaired'] = WebContext.form_data_to_bool(
                    data, 'players_show_unpaired'
                )
            for field, formats in (
                ('players_player_format', PlayersScreenPlayerFormat),
                ('players_board_format', PlayersScreenBoardFormat),
                ('players_opponent_format', PlayersScreenOpponentFormat),
            ):
                if field in data:
                    value = WebContext.read_int_field(data, field, errors)
                    if value is None or value not in set(formats):
                        errors[field] = 'unknown format'
                    values[field] = value
        if isinstance(screen_type, ResultsScreenType):
            for field in RESULTS_LIVE_FIELDS:
                if field in data:
                    values[field] = WebContext.read_int_field(
                        data, field, errors, minimum=0
                    )
        if isinstance(screen_type, RankingScreenType):
            for field in RANKING_POINTS_LIVE_FIELDS:
                if field in data:
                    try:
                        points = WebContext.form_data_to_float(data, field, minimum=0)
                        if points is not None and not math.isfinite(points):
                            raise ValueError(points)
                        values[field] = points
                    except ValueError:
                        errors[field] = 'a number is expected'
        if (
            isinstance(screen_type, RoundRobinGridScreenType)
            and 'round_robin_grid_by_rank' in data
        ):
            values['round_robin_grid_by_rank'] = WebContext.form_data_to_bool(
                data, 'round_robin_grid_by_rank'
            )
        if (
            isinstance(screen_type, ColumnTogglesScreenType)
            and screen_type.ranking_columns_marker in data
        ):
            values['ranking_hidden_columns'] = screen_type.hidden_columns_form_value(
                data, event
            )
        if 'message_text_checkbox' in data:
            values['message_default'] = WebContext.form_data_to_bool(
                data, 'message_text_checkbox'
            )
        if 'message_text' in data:
            values['message_text'] = WebContext.form_data_to_str(data, 'message_text')
        if errors:
            raise ClientException(f'Invalid layout values: {errors}.')
        return values

    @staticmethod
    def live_layout_form_values(values: dict[str, Any]) -> dict[str, Any]:
        """The layout *values* as the edit modals show them. An uploaded image
        is not sent to the pages, only that there is one."""
        form_values: dict[str, Any] = {}
        for field, value in values.items():
            match field:
                case 'columns' | 'font_size' | 'timer_id':
                    form_values[field] = '' if value is None else str(value)
                case (
                    'players_show_unpaired'
                    | 'slideshow_random'
                    | 'slideshow_navigation'
                ):
                    form_values[field] = bool(value)
                case (
                    'players_player_format'
                    | 'players_board_format'
                    | 'players_opponent_format'
                    | 'results_limit'
                    | 'results_max_age'
                    | 'slideshow_delay'
                    | 'slideshow_rows'
                    | 'slideshow_columns'
                    | 'slideshow_background'
                    | 'slideshow_transition'
                    | 'slideshow_columns_transition'
                ):
                    form_values[field] = '' if value is None else str(value)
                case 'ranking_min_points' | 'ranking_max_points':
                    form_values[field] = _points_form_value(value)
                case 'ranking_hidden_columns':
                    form_values[field] = list(value or [])
                case 'round_robin_grid_by_rank':
                    form_values[field] = 'on' if value else 'off'
                case 'message_default':
                    form_values['message_text_checkbox'] = bool(value)
                case 'message_text':
                    form_values[field] = value or ''
                case 'background_color' | 'background_image_name' | 'pdf_pages':
                    form_values[field] = value or ''
                case 'background_image':
                    if value and value.startswith('data:'):
                        form_values['background_image_uploaded'] = True
                    else:
                        form_values[field] = value or ''
        return form_values

    @staticmethod
    def stored_layout_values(stored: StoredScreen | StoredFamily) -> dict[str, Any]:
        """The stored layout values of a screen or a family."""
        return {
            field: getattr(stored, field)
            for field in LAYOUT_FIELDS
            if hasattr(stored, field)
        }

    @staticmethod
    def _stored_target(target: Screen | Family) -> StoredScreen | StoredFamily:
        if isinstance(target, Family):
            return target.stored_family
        assert target.stored_screen is not None
        return target.stored_screen

    @classmethod
    def publish_live_layout(
        cls,
        event_uniq_id: str,
        kind: str,
        target_uniq_id: str,
        active: bool,
        values: dict[str, Any] | None = None,
        origin: str = '',
    ) -> None:
        """Tells the pages of the event (the edit modals and the screens)
        whether the live update of the screen or the family (*kind*) is on,
        and the layout values they should show."""
        publish_ws_event(
            f'screen-live|{event_uniq_id}',
            {
                'kind': kind,
                'target': target_uniq_id,
                'active': active,
                'values': cls.live_layout_form_values(values or {}),
                'origin': origin,
            },
            event_uniq_id=event_uniq_id,
        )

    @classmethod
    def end_live_layout_on_save(
        cls, event_uniq_id: str, kind: str, stored: StoredScreen | StoredFamily
    ) -> None:
        """Turns off the live update of a screen or a family (*kind*) whose
        edit form has just been saved: the stored values are now those shown."""
        if stop_live_layout(event_uniq_id, live_key(kind, stored.uniq_id)) is not None:
            cls.publish_live_layout(
                event_uniq_id,
                kind,
                stored.uniq_id,
                False,
                cls.stored_layout_values(stored),
            )

    @post(
        path='/screen-live/{event_uniq_id:str}/{target_kind:str}'
        '/{target_uniq_id:str}/{live_action:str}',
        name='admin-screen-live',
        status_code=HTTP_204_NO_CONTENT,
    )
    async def htmx_admin_screen_live(
        self,
        request: HTMXRequest,
        target_kind: FromPath[str],
        target_uniq_id: FromPath[str],
        live_action: FromPath[str],
        data: Annotated[
            dict[str, str],
            Body(media_type=RequestEncodingType.URL_ENCODED),
        ],
    ) -> None:
        """Acts on the live update of a screen or of a family (see
        `data.screens.live_layout`):

        - *start*: turns it on with the layout values of the edit modal;
        - *update*: changes the values shown, from a modal or from the
          controls of a screen;
        - *stop*: turns it off, the screens keeping what they show;
        - *cancel*: turns it off, the screens showing the stored values again
          (the modal is closed without saving);
        - *save*: stores the values shown and turns it off, from the controls
          of a screen.

        Starting, stopping and cancelling are left to the clients that manage
        the screens; any client that sees the screen may change the values
        and save them while the live update is on."""
        if live_action not in self.LIVE_ACTIONS:
            raise NotFoundException(f'Unknown live action [{live_action}].')
        web_context = WebContext(request)
        if (
            live_action in self.LIVE_MANAGER_ACTIONS
            and not web_context.client.can_manage_screens
        ):
            raise PermissionDeniedException(
                f'The live update cannot be [{live_action}] by this client.'
            )
        event = RequestUtils.get_event(request)
        target = self._live_target(event, target_kind, target_uniq_id)
        if not target.public and not web_context.client.can_view_private_screens:
            raise PermissionDeniedException(
                f'This client cannot see [{target.uniq_id}].'
            )
        event_uniq_id = event.uniq_id
        origin = data.get('origin', '')
        values = self.read_live_layout_values(target, data)
        stored = self._stored_target(target)
        uniq_id = target.uniq_id
        key = live_key(target_kind, uniq_id)

        def publish(active: bool, published: dict[str, Any] | None = None) -> None:
            self.publish_live_layout(
                event_uniq_id, target_kind, uniq_id, active, published, origin
            )

        match live_action:
            case 'start':
                start_live_layout(
                    event_uniq_id, key, self.stored_layout_values(stored) | values
                )
                notify_changes(event_uniq_id, [], screens=True)
                publish(True, values)
            case 'update':
                if live_layout(event_uniq_id, key) is None:
                    raise ClientException('The live update is off.')
                if update_live_layout(event_uniq_id, key, values):
                    notify_changes(event_uniq_id, [], screens=True)
                publish(True, values)
            case 'stop':
                stop_live_layout(event_uniq_id, key)
                publish(False)
            case 'cancel':
                if stop_live_layout(event_uniq_id, key) is not None:
                    notify_changes(event_uniq_id, [], screens=True)
                    publish(False, self.stored_layout_values(stored))
            case 'save':
                live_values = live_layout(event_uniq_id, key)
                if live_values is None:
                    raise ClientException('The live update is off.')
                live_values = live_values | values
                for field, value in live_values.items():
                    if hasattr(stored, field):
                        setattr(stored, field, value)
                stop_live_layout(event_uniq_id, key)
                with EventDatabase(event_uniq_id, True) as database:
                    if isinstance(stored, StoredFamily):
                        database.update_stored_family(stored)
                    else:
                        database.update_stored_screen(stored)
                publish(False, live_values)

    @delete(
        path='/screen-delete/{event_uniq_id:str}/{screen_id:int}',
        name='admin-screen-delete',
        status_code=HTTP_200_OK,
    )
    async def htmx_admin_screen_delete(
        self,
        request: HTMXRequest,
        screen_id: FromPath[int],
        data: Annotated[
            dict[str, str],
            Body(media_type=RequestEncodingType.URL_ENCODED),
        ],
    ) -> Template | Redirect:
        return await self._admin_screen_update(
            request,
            action='delete',
            screen_id=screen_id,
            screen_type=None,
            data=data,
        )

    @get(
        path='/screen-sets-modal/{event_uniq_id:str}/{screen_id:int}',
        name='admin-screen-sets-modal',
    )
    async def htmx_admin_screen_sets_modal(
        self,
        request: HTMXRequest,
        screen_id: FromPath[int],
    ) -> Template | Redirect:
        return self._admin_event_screens_render(
            request,
            modal='screen_sets',
            screen_id=screen_id,
            screen_set_id=None,
        )

    @get(
        path='/screen-set-modal/create/{event_uniq_id:str}/{screen_id:int}',
        name='admin-screen-set-create-modal',
    )
    async def htmx_admin_screen_set_create_modal(
        self,
        request: HTMXRequest,
        screen_id: FromPath[int],
    ) -> Template | Redirect:
        return self._admin_event_screens_render(
            request,
            modal='screen_set_form',
            action='create',
            screen_id=screen_id,
            screen_set_id=None,
        )

    @get(
        path='/screen-set-modal/update/{event_uniq_id:str}/{screen_id:int}/{screen_set_id:int}',
        name='admin-screen-set-update-modal',
    )
    async def htmx_admin_screen_set_update_modal(
        self,
        request: HTMXRequest,
        screen_id: FromPath[int],
        screen_set_id: FromPath[int],
    ) -> Template | Redirect:
        return self._admin_event_screens_render(
            request,
            modal='screen_set_form',
            action='update',
            screen_id=screen_id,
            screen_set_id=screen_set_id,
        )

    def _admin_screen_sets_update(
        self,
        request: HTMXRequest,
        screen_id: int,
        screen_set_id: int | None,
        action: str,
        data: Annotated[
            dict[str, Any],
            Body(media_type=RequestEncodingType.URL_ENCODED),
        ],
    ) -> Template | Redirect:
        match action:
            case 'delete' | 'clone' | 'create' | 'update' | 'reorder':
                web_context: ScreenAdminWebContext = ScreenAdminWebContext(
                    request,
                    screen_id=screen_id,
                    screen_set_id=screen_set_id,
                )
            case _:
                raise ValueError(f'action=[{action}]')
        event = web_context.get_admin_event()
        screen = web_context.get_admin_screen()
        if action == 'delete' and len(screen.sorted_screen_sets) <= 1:
            raise ClientException('The last set of a screen can not be deleted.')
        with EventDatabase(event.uniq_id, write=True) as event_database:
            match action:
                case 'create' | 'update':
                    values, errors = self._read_screen_set_form_data(web_context, data)
                    if values is None:
                        return self._admin_event_screens_render(
                            request,
                            modal='screen_set_form',
                            action=action,
                            screen_id=screen_id,
                            screen_set_id=screen_set_id,
                            data=data,
                            errors=errors,
                        )
                    if action == 'create':
                        stored_screen_set: StoredScreenSet = (
                            event_database.add_stored_screen_set(
                                screen.id, values['tournament_id']
                            )
                        )
                    else:
                        existing = web_context.get_admin_screen_set().stored_screen_set
                        assert existing is not None
                        stored_screen_set = existing
                        stored_screen_set.tournament_id = values['tournament_id']
                    stored_screen_set.name = values['name']
                    stored_screen_set.first = values['first']
                    stored_screen_set.last = values['last']
                    stored_screen_set.fixed_boards_str = values['fixed_boards_str']
                    stored_screen_set.fixed_board_order = values['fixed_board_order']
                    event_database.update_stored_screen_set(stored_screen_set)
                case 'delete':
                    screen_set = web_context.get_admin_screen_set()
                    assert screen_set.id is not None
                    event_database.delete_stored_screen_set(screen_set.id, screen.id)
                case 'clone':
                    screen_set = web_context.get_admin_screen_set()
                    assert screen_set.id is not None
                    event_database.clone_stored_screen_set(screen_set.id, screen.id)
                case 'reorder':
                    event_database.reorder_stored_screen_sets(screen.id, data['item'])
                case _:
                    raise ValueError(f'action=[{action}]')

        return self._admin_event_screens_render(
            request,
            modal='screen_sets',
            screen_id=screen_id,
            screen_set_id=None,
            reload_event=True,
        )

    @post(
        path='/screen-set-create/{event_uniq_id:str}/{screen_id:int}',
        name='admin-screen-set-create',
    )
    async def htmx_admin_screen_set_create(
        self,
        request: HTMXRequest,
        screen_id: FromPath[int],
        data: Annotated[
            dict[str, str],
            Body(media_type=RequestEncodingType.URL_ENCODED),
        ],
    ) -> Template | Redirect:
        return self._admin_screen_sets_update(
            request,
            action='create',
            screen_id=screen_id,
            screen_set_id=None,
            data=data,
        )

    @post(
        path='/screen-set-clone/{event_uniq_id:str}/{screen_id:int}/{screen_set_id:int}',
        name='admin-screen-set-clone',
    )
    async def htmx_admin_screen_set_clone(
        self,
        request: HTMXRequest,
        screen_id: FromPath[int],
        screen_set_id: FromPath[int],
        data: Annotated[
            dict[str, str | list[int]],
            Body(media_type=RequestEncodingType.URL_ENCODED),
        ],
    ) -> Template | Redirect:
        return self._admin_screen_sets_update(
            request,
            action='clone',
            screen_id=screen_id,
            screen_set_id=screen_set_id,
            data=data,
        )

    @patch(
        path='/screen-set-update/{event_uniq_id:str}/{screen_id:int}/{screen_set_id:int}',
        name='admin-screen-set-update',
    )
    async def htmx_admin_screen_set_update(
        self,
        request: HTMXRequest,
        screen_id: FromPath[int],
        screen_set_id: FromPath[int],
        data: Annotated[
            dict[str, str | list[int]],
            Body(media_type=RequestEncodingType.URL_ENCODED),
        ],
    ) -> Template | Redirect:
        return self._admin_screen_sets_update(
            request,
            action='update',
            screen_id=screen_id,
            screen_set_id=screen_set_id,
            data=data,
        )

    @delete(
        path='/screen-set-delete/{event_uniq_id:str}/{screen_id:int}/{screen_set_id:int}',
        name='admin-screen-set-delete',
        status_code=HTTP_200_OK,
    )
    async def htmx_admin_screen_set_delete(
        self,
        request: HTMXRequest,
        data: Annotated[
            dict[str, str | list[int]],
            Body(media_type=RequestEncodingType.URL_ENCODED),
        ],
        screen_id: FromPath[int],
        screen_set_id: FromPath[int],
    ) -> Template | Redirect:
        return self._admin_screen_sets_update(
            request,
            action='delete',
            screen_id=screen_id,
            screen_set_id=screen_set_id,
            data=data,
        )

    @patch(
        path='/screen-reorder-sets/{event_uniq_id:str}/{screen_id:int}',
        name='admin-screen-reorder-sets',
    )
    async def htmx_admin_screen_reorder_sets(
        self,
        request: HTMXRequest,
        screen_id: FromPath[int],
        data: Annotated[
            dict[str, str | list[int]],
            Body(media_type=RequestEncodingType.URL_ENCODED),
        ],
    ) -> Template | Redirect:
        return self._admin_screen_sets_update(
            request,
            action='reorder',
            screen_id=screen_id,
            screen_set_id=None,
            data=data,
        )
