from typing import Annotated, Any

from litestar import post, get, patch, delete
from litestar.exceptions import ClientException, NotFoundException
from litestar.plugins.htmx import HTMXRequest
from litestar.enums import RequestEncodingType
from litestar.params import Body, FromPath
from litestar.response import Redirect, Template
from litestar.status_codes import HTTP_200_OK
from litestar_htmx import HTMXTemplate

from common.i18n import _
from common.sharly_chess_config import SharlyChessConfig
from data.access_levels.actions import AuthAction
from data.screens.live_layout import live_key, stop_live_layout
from data.screens.screen import Screen
from data.screens.family import Family
from utils import Utils
from utils.enum import BoardSelectionMode
from data.screens.manager import ScreenTypeManager
from data.screens.screen_types import ScreenType
from database.sqlite.event.event_database import EventDatabase
from database.sqlite.event.event_store import StoredFamily
from web.controllers.admin.base_event_admin_controller import (
    BaseEventAdminWebContext,
    BaseEventAdminController,
)
from web.controllers.admin.screen_admin_controller import (
    ScreenAdminController,
    ScreenAdminRenderer,
)
from web.controllers.base_controller import WebContext
from web.guards import EventGuard, ActionGuard
from web.messages import Message


class FamilyAdminWebContext(BaseEventAdminWebContext):
    def __init__(
        self,
        request: HTMXRequest,
        family_id: int | None = None,
        family_type_id: str | None = None,
        reload_event: bool = False,
        source_screen_id: int | None = None,
    ):
        super().__init__(request, reload_event)
        if self.admin_event is None:
            raise RuntimeError('admin_event not defined')
        self.admin_family: Family | None = None
        if family_id:
            try:
                self.admin_family = self.admin_event.families_by_id[family_id]
            except KeyError:
                raise NotFoundException(f'Family [{family_id}] not found.') from None
        # The screen turned into a paged screen (action 'convert').
        self.source_screen: Screen | None = None
        if source_screen_id:
            try:
                self.source_screen = self.admin_event.basic_screens_by_id[
                    source_screen_id
                ]
            except KeyError:
                raise NotFoundException(
                    f'Screen [{source_screen_id}] not found.'
                ) from None
            if not self.source_screen.can_be_paged:
                raise ClientException(
                    f'Screen [{self.source_screen.uniq_id}] cannot be paged.'
                )

        self.family_type_id: str | None = None
        if self.admin_family:
            self.family_type_id = self.admin_family.type
        elif self.source_screen:
            self.family_type_id = self.source_screen.type
        elif family_type_id:
            if family_type_id not in ScreenTypeManager(self.get_admin_event()).ids():
                raise NotFoundException(f'Unknown screen type [{family_type_id}].')
            self.family_type_id = family_type_id

    def get_admin_family(self) -> Family:
        assert self.admin_family is not None
        return self.admin_family

    def get_source_screen(self) -> Screen:
        assert self.source_screen is not None
        return self.source_screen

    @property
    def family_type(self) -> ScreenType | None:
        if self.family_type_id is None:
            return None
        return ScreenTypeManager(self.get_admin_event()).get_object(self.family_type_id)

    @property
    def template_context(self) -> dict[str, Any]:
        return super().template_context | {
            'admin_family': self.admin_family,
            'source_screen': self.source_screen,
            'family_type': self.family_type,
            'family_screen_types': [
                type_
                for type_ in ScreenTypeManager(self.get_admin_event()).objects()
                if type_.families_allowed
                and type_.supports_event_type(self.get_admin_event().event_type)
            ],
        }


class FamilyAdminController(BaseEventAdminController):
    # Litestar declares `guards` on `Controller` as an instance variable, so
    # it cannot be narrowed to a class variable here.
    guards = [  # noqa: RUF012
        EventGuard(),
        ActionGuard(AuthAction.MANAGE_SCREENS),
    ]

    @staticmethod
    def _admin_validate_family_update_data(
        action: str,
        web_context: FamilyAdminWebContext,
        data: dict[str, str] | None = None,
    ) -> StoredFamily:
        errors: dict[str, str] = {}
        event = web_context.get_admin_event()
        if data is None:
            data = {}
        field: str
        type_: str
        match action:
            case 'create' | 'convert':
                family_type = web_context.family_type
                assert family_type is not None
                assert web_context.family_type_id is not None
                type_ = web_context.family_type_id
                if not family_type.supports_event_type(event.event_type):
                    raise ValueError(
                        f'Screen type [{type_}] is not available for '
                        f'[{event.event_type}] events.'
                    )
            case 'update' | 'clone' | 'delete':
                type_ = web_context.get_admin_family().stored_family.type
            case _:
                raise ValueError(f'action=[{action}]')
        menu_text: str | None = None
        columns: int | None = None
        font_size: int | None = None
        timer_id: int | None = None
        tournament_id: int | None = None
        first: int | None = None
        last: int | None = None
        parts: int | None = None
        number: int | None = None
        page_delay: int | None = None
        fixed_board_order: str | None = None
        message_default: bool = True
        message_text: str | None = None
        # Type-specific StoredFamily fields, extracted by the screen type.
        type_values: dict[str, Any] = {}
        name = WebContext.form_data_to_str(data, 'name')
        public = WebContext.form_data_to_bool(data, 'public')
        remote = WebContext.form_data_to_bool(data, 'remote')
        match action:
            case 'create' | 'clone' | 'update' | 'convert':
                family_type = web_context.family_type
                assert family_type is not None
                if family_type.has_screen_sets:
                    field = 'tournament_id'
                    try:
                        if len(event.tournaments_by_id) == 1:
                            tournament_id = next(iter(event.tournaments_by_id.keys()))
                            data[field] = WebContext.value_to_form_data(tournament_id)
                        else:
                            tournament_id = WebContext.form_data_to_int(data, field)
                            if not tournament_id:
                                errors[field] = _('Please choose the tournament.')
                            elif tournament_id not in event.tournaments_by_id:
                                errors[field] = _(
                                    'Tournament [{tournament_id}] not found.'
                                ).format(tournament_id=tournament_id)
                    except ValueError:
                        errors[field] = _('A positive integer is expected.')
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
                type_values = family_type.read_form_data(data, errors, event)
                field = 'parts'
                parts = WebContext.read_int_field(data, field, errors, minimum=1)
                field = 'number'
                number = WebContext.read_int_field(data, field, errors, minimum=1)
                page_delay = (
                    None
                    if type_values.get('accepts_input')
                    else WebContext.read_int_field(
                        data, 'page_delay', errors, minimum=1
                    )
                )
                if parts and number:
                    error = _(
                        'Specifying the number of parts and the number of items per part is not possible.'
                    )
                    errors['parts'] = error
                    errors['number'] = error
                if family_type.supports_fixed_boards:
                    fixed_board_order = (
                        WebContext.form_data_to_str(data, 'fixed_board_order') or None
                    )
                    # Families have no board-numbers field, so the "specific"
                    # mode is not offered.
                    allowed = {
                        BoardSelectionMode.PAIRING.value,
                        BoardSelectionMode.BOARD_NUMBER.value,
                    }
                    if fixed_board_order and fixed_board_order not in allowed:
                        errors['fixed_board_order'] = _('Invalid value.')
                field = 'message_text'
                message_default = WebContext.form_data_to_bool(
                    data, field + '_checkbox'
                )
                if message_default and web_context.admin_family:
                    # do not change the original value when the default message is used
                    # (needed since disabled fields are not submitted)
                    message_text = web_context.admin_family.stored_family.message_text
                elif (
                    message_default
                    and web_context.source_screen
                    and web_context.source_screen.stored_screen
                ):
                    # the message of the screen turned into a paged screen
                    message_text = web_context.source_screen.stored_screen.message_text
                else:
                    message_text = WebContext.form_data_to_str(data, field)
                if action == 'update':
                    uniq_id = web_context.get_admin_family().uniq_id
                elif action == 'convert':
                    # The paged screen keeps the address of the screen, unless
                    # another paged screen already has it.
                    uniq_id = event.get_unused_family_uniq_id(
                        base_uniq_id=web_context.get_source_screen().uniq_id
                    )
                else:
                    uniq_id = event.get_unused_family_uniq_id(
                        web_context.family_type,
                        Utils.name_to_uniq_id(name) if name else None,
                    )
            case 'delete':
                uniq_id = ''
                stored_family = web_context.get_admin_family().stored_family
                tournament_id = stored_family.tournament_id
                name = stored_family.name
            case _:
                raise ValueError(f'action=[{action}]')

        assert uniq_id is not None

        family_id: int | None = None
        if web_context.admin_family and action not in [
            'create',
            'clone',
        ]:
            family_id = web_context.admin_family.id

        return StoredFamily(
            id=family_id,
            uniq_id=uniq_id,
            type=type_,
            public=bool(public),
            remote=bool(remote),
            tournament_id=tournament_id,
            name=name,
            columns=columns,
            font_size=font_size,
            menu_text=menu_text or '',
            timer_id=timer_id,
            first=first,
            last=last,
            parts=parts,
            number=number,
            page_delay=page_delay,
            fixed_board_order=fixed_board_order,
            message_default=message_default,
            message_text=message_text,
            errors=errors,
            **type_values,
        )

    @staticmethod
    def family_form_values(family: Family) -> dict[str, Any]:
        """The stored values of *family*, as the values of its edit form."""
        stored_family = family.stored_family
        return {
            'public': stored_family.public,
            'remote': stored_family.remote,
            'name': stored_family.name,
            'tournament_id': stored_family.tournament_id,
            'columns': stored_family.columns,
            'font_size': stored_family.font_size,
            'menu_text': stored_family.menu_text,
            'timer_id': stored_family.timer_id,
            'first': stored_family.first,
            'last': stored_family.last,
            'parts': stored_family.parts,
            'number': stored_family.number,
            'page_delay': stored_family.page_delay,
            'fixed_board_order': stored_family.fixed_board_order,
            'message_text_checkbox': stored_family.message_default,
            'message_text': stored_family.message_text,
            'display_controller_ids': [
                display_controller.id
                for display_controller in family.display_controllers
            ],
        } | family.screen_type.default_family_form_data(family)

    @staticmethod
    def screen_to_family_form_values(screen: Screen) -> dict[str, Any]:
        """The values of the screen *screen*, as the values of the edit form
        of the paged screen it is turned into: the type-specific fields have
        the same names on both, and the range of the set of the screen
        becomes that of the paged screen."""
        event = screen.event
        form_values = ScreenAdminRenderer.with_live_overrides(
            ScreenAdminRenderer.screen_form_values(screen),
            event.uniq_id,
            'screen',
            screen.uniq_id,
        )
        screen_set = next(iter(screen.sorted_screen_sets), None)
        stored_screen_set = screen_set.stored_screen_set if screen_set else None
        form_values |= {
            'tournament_id': (
                stored_screen_set.tournament_id
                if stored_screen_set
                else next(iter(event.tournaments_by_id), None)
            ),
            'first': stored_screen_set.first if stored_screen_set else None,
            'last': stored_screen_set.last if stored_screen_set else None,
            'fixed_board_order': (
                stored_screen_set.fixed_board_order if stored_screen_set else None
            ),
        }
        return form_values

    @classmethod
    def _admin_event_families_render(
        cls,
        request: HTMXRequest,
        reload_event: bool = False,
        modal: str | None = None,
        action: str | None = None,
        family_id: int | None = None,
        family_type: str | None = None,
        data: dict[str, str] | None = None,
        errors: dict[str, str] | None = None,
        source_screen_id: int | None = None,
    ) -> Template | Redirect:
        if modal is None:
            return ScreenAdminRenderer._admin_event_screens_render(
                request, reload_event=reload_event
            )
        web_context = FamilyAdminWebContext(
            request,
            family_id=family_id,
            family_type_id=family_type,
            reload_event=reload_event,
            source_screen_id=source_screen_id,
        )
        event = web_context.get_admin_event()
        template_context = web_context.template_context | {
            'admin_event_tab': 'admin-event-screens-tab',
        }

        match modal:
            case 'family':
                if data is None:
                    form_values: dict[str, Any]
                    match action:
                        case 'update':
                            admin_family = web_context.get_admin_family()
                            form_values = ScreenAdminRenderer.with_live_overrides(
                                cls.family_form_values(admin_family),
                                event.uniq_id,
                                'family',
                                admin_family.uniq_id,
                            )
                        case 'clone':
                            family = web_context.get_admin_family()
                            form_values = cls.family_form_values(family)
                            form_values['name'] = (
                                event.get_unused_family_name(
                                    family_type=family.screen_type,
                                    base_name=form_values['name'],
                                )
                                if form_values['name']
                                else None
                            )
                        case 'create':
                            # No default name: an unnamed multi-screen is named
                            # automatically (as for single screens).
                            create_type = web_context.family_type
                            assert create_type is not None
                            type_values = create_type.create_form_data(event)
                            form_values = {
                                'public': True,
                                'remote': False,
                                'tournament_id': next(
                                    iter(event.tournaments_by_id), None
                                ),
                                'columns': type_values.pop('columns', None),
                                'message_text_checkbox': True,
                            } | type_values
                        case 'convert':
                            form_values = cls.screen_to_family_form_values(
                                web_context.get_source_screen()
                            )
                        case 'delete':
                            form_values = {}
                        case _:
                            raise ValueError(f'action=[{action}]')
                    data = WebContext.values_dict_to_form_data(form_values)
                    stored_family = cls._admin_validate_family_update_data(
                        action, web_context, data
                    )
                    errors = stored_family.errors
                if errors is None:
                    errors = {}

                template_context |= {
                    'tournament_options': web_context.get_tournament_options(),
                    'screen_type_options': cls._get_screen_type_options(
                        family_screens_only=True, event=event
                    ),
                    'timer_options': cls._get_timer_options(event),
                    'ranking_crosstable_options': cls._get_ranking_crosstable_options(),
                    'family_uniq_ids': list(event.families_by_uniq_id.keys()),
                    **(
                        ScreenAdminRenderer.live_update_context(
                            'family',
                            web_context.get_admin_family().uniq_id,
                            event.uniq_id,
                        )
                        if action == 'update'
                        else {}
                    ),
                    **cls._display_controller_destination_context(event),
                    'players_player_format_options': web_context.get_players_screen_player_format_options(),
                    'players_board_format_options': web_context.get_players_screen_board_format_options(),
                    'players_opponent_format_options': web_context.get_players_screen_opponent_format_options(),
                    'modal': modal,
                    'action': action,
                    'data': data,
                    'errors': errors,
                }
            case _:
                raise ValueError(f'modal=[{modal}]')
        return cls._admin_base_event_render(template_context)

    @get(
        path='/event/{event_uniq_id:str}/families',
        name='admin-event-families-tab',
    )
    async def htmx_admin_event_families_tab(
        self,
        request: HTMXRequest,
    ) -> Redirect:
        return Redirect(
            path=request.app.route_reverse(
                'admin-event-screens-tab',
                event_uniq_id=request.path_params['event_uniq_id'],
            )
        )

    @staticmethod
    def _family_modal_live_data(request: HTMXRequest) -> dict[str, str] | None:
        """When the modal reloads itself (e.g. on tournament change, to
        refresh the tournament-dependent labels) the current form values
        come along as query parameters — keep them instead of rebuilding
        the defaults. The ``live`` marker distinguishes a reload from a
        plain modal open."""
        if request.query_params.get('live'):
            return {
                key: ';'.join(value) if isinstance(value, list) else value
                for key, value in request.query_params.dict().items()
                if key != 'live'
            }
        return None

    @get(
        path='/family-modal/create/{event_uniq_id:str}/{family_type:str}',
        name='admin-family-create-modal',
    )
    async def htmx_admin_family_create_modal(
        self,
        request: HTMXRequest,
        family_type: FromPath[str],
    ) -> Template | Redirect:
        return self._admin_event_families_render(
            request,
            modal='family',
            action='create',
            family_id=None,
            family_type=family_type,
            data=self._family_modal_live_data(request),
        )

    @get(
        path='/family-modal/{action:str}/{event_uniq_id:str}/{family_id:int}',
        name='admin-family-modal',
    )
    async def htmx_admin_family_modal(
        self,
        request: HTMXRequest,
        action: FromPath[str],
        family_id: FromPath[int | None],
    ) -> Template | Redirect:
        return self._admin_event_families_render(
            request,
            modal='family',
            action=action,
            family_id=family_id,
            data=self._family_modal_live_data(request),
        )

    def _admin_family_update(
        self,
        request: HTMXRequest,
        action: str,
        family_id: int | None,
        family_type: str | None,
        data: Annotated[
            dict[str, str],
            Body(media_type=RequestEncodingType.URL_ENCODED),
        ],
        source_screen_id: int | None = None,
    ) -> Template | Redirect:
        web_context = FamilyAdminWebContext(
            request,
            family_id=family_id,
            family_type_id=family_type,
            source_screen_id=source_screen_id,
        )
        if web_context.admin_event is None:
            raise RuntimeError('admin_event not defined')
        stored_family: StoredFamily = self._admin_validate_family_update_data(
            action, web_context, data
        )
        display_controller_ids = self._read_display_controller_ids(
            data, stored_family.errors, web_context.admin_event
        )
        if stored_family.errors:
            return self._admin_event_families_render(
                request,
                modal='family',
                action=action,
                family_id=family_id,
                family_type=family_type,
                data=data,
                errors=stored_family.errors,
                source_screen_id=source_screen_id,
            )
        with EventDatabase(
            web_context.admin_event.uniq_id, write=True
        ) as event_database:
            match action:
                case 'create' | 'clone':
                    stored_family = event_database.add_stored_family(stored_family)
                    assert stored_family.id is not None
                    event_database.set_stored_family_display_controllers(
                        stored_family.id, display_controller_ids
                    )
                    Message.success(
                        request,
                        _('Paged Screen [{family_uniq_id}] has been created.').format(
                            family_uniq_id=stored_family.uniq_id
                        ),
                    )
                case 'update':
                    stored_family = event_database.update_stored_family(stored_family)
                    assert stored_family.id is not None
                    ScreenAdminController.end_live_layout_on_save(
                        event_database.uniq_id, 'family', stored_family
                    )
                    event_database.set_stored_family_display_controllers(
                        stored_family.id, display_controller_ids
                    )
                    Message.success(
                        request,
                        _('Paged Screen [{family_uniq_id}] has been updated.').format(
                            family_uniq_id=stored_family.uniq_id
                        ),
                    )
                case 'convert':
                    screen = web_context.get_source_screen()
                    stored_family = event_database.add_stored_family(stored_family)
                    assert stored_family.id is not None
                    event_database.set_stored_family_display_controllers(
                        stored_family.id, display_controller_ids
                    )
                    event_database.move_stored_screen_references_to_family(
                        screen.id, stored_family.id
                    )
                    # The live update of the screen goes with it.
                    stop_live_layout(
                        event_database.uniq_id, live_key('screen', screen.uniq_id)
                    )
                    event_database.delete_stored_screen(screen.id)
                    Message.success(
                        request,
                        (
                            _(
                                'Screen [{screen_uniq_id}] has been turned into a paged screen.'
                            )
                            if stored_family.uniq_id == screen.uniq_id
                            else _(
                                'Screen [{screen_uniq_id}] has been turned into paged screen [{family_uniq_id}].'
                            )
                        ).format(
                            screen_uniq_id=screen.uniq_id,
                            family_uniq_id=stored_family.uniq_id,
                        ),
                    )
                case 'delete':
                    assert web_context.admin_family is not None
                    event_database.delete_stored_family(web_context.admin_family.id)
                    Message.success(
                        request,
                        _('Paged Screen [{family_uniq_id}] has been deleted.').format(
                            family_uniq_id=web_context.admin_family.uniq_id
                        ),
                    )
                case _:
                    raise ValueError(f'action=[{action}]')

        return self._admin_event_families_render(request, reload_event=True)

    @post(
        path='/family-create/{event_uniq_id:str}/{family_type:str}',
        name='admin-family-create',
        guards=[ActionGuard(AuthAction.MANAGE_SCREENS)],
    )
    async def htmx_admin_family_create(
        self,
        request: HTMXRequest,
        family_type: FromPath[str],
        data: Annotated[
            dict[str, str | list[str]],
            Body(media_type=RequestEncodingType.URL_ENCODED),
        ],
    ) -> Template | Redirect:
        return self._admin_family_update(
            request,
            action='create',
            family_id=None,
            family_type=family_type,
            data=WebContext.flatten_list_data(data),
        )

    @get(
        path='/family-convert-modal/{event_uniq_id:str}/{screen_id:int}',
        name='admin-family-convert-modal',
    )
    async def htmx_admin_family_convert_modal(
        self,
        request: HTMXRequest,
        screen_id: FromPath[int],
    ) -> Template | Redirect:
        """The edit form of the paged screen the screen *screen_id* turns
        into, filled with the values of the screen."""
        return self._admin_event_families_render(
            request,
            modal='family',
            action='convert',
            source_screen_id=screen_id,
            data=self._family_modal_live_data(request),
        )

    @post(
        path='/family-convert/{event_uniq_id:str}/{screen_id:int}',
        name='admin-family-convert',
    )
    async def htmx_admin_family_convert(
        self,
        request: HTMXRequest,
        screen_id: FromPath[int],
        data: Annotated[
            dict[str, str | list[str]],
            Body(media_type=RequestEncodingType.URL_ENCODED),
        ],
    ) -> Template | Redirect:
        """Turns the screen *screen_id* into a paged screen."""
        return self._admin_family_update(
            request,
            action='convert',
            family_id=None,
            family_type=None,
            data=WebContext.flatten_list_data(data),
            source_screen_id=screen_id,
        )

    @post(
        path='/family-clone/{event_uniq_id:str}/{family_id:int}',
        name='admin-family-clone',
    )
    async def htmx_admin_family_clone(
        self,
        request: HTMXRequest,
        family_id: FromPath[int | None],
        data: Annotated[
            dict[str, str | list[str]],
            Body(media_type=RequestEncodingType.URL_ENCODED),
        ],
    ) -> Template | Redirect:
        return self._admin_family_update(
            request,
            action='clone',
            family_id=family_id,
            family_type=None,
            data=WebContext.flatten_list_data(data),
        )

    @patch(
        path='/family-update/{event_uniq_id:str}/{family_id:int}',
        name='admin-family-update',
    )
    async def htmx_admin_family_update(
        self,
        request: HTMXRequest,
        family_id: FromPath[int | None],
        data: Annotated[
            dict[str, str | list[str]],
            Body(media_type=RequestEncodingType.URL_ENCODED),
        ],
    ) -> Template | Redirect:
        return self._admin_family_update(
            request,
            action='update',
            family_id=family_id,
            family_type=None,
            data=WebContext.flatten_list_data(data),
        )

    @patch(
        path='/family-uniq-id-update/{event_uniq_id:str}/{family_id:int}',
        name='admin-family-uniq-id-update',
    )
    async def htmx_admin_family_uniq_id_update(
        self,
        request: HTMXRequest,
        data: Annotated[
            dict[str, str],
            Body(media_type=RequestEncodingType.URL_ENCODED),
        ],
        family_id: FromPath[int],
    ) -> HTMXTemplate:
        web_context = FamilyAdminWebContext(request, family_id)
        event = web_context.get_admin_event()
        family = web_context.get_admin_family()
        new_uniq_id = WebContext.form_data_to_str(data, 'uniq_id')
        if (
            not new_uniq_id
            or not SharlyChessConfig.uniq_id_regex.match(new_uniq_id)
            or (
                new_uniq_id != family.uniq_id
                and new_uniq_id in event.families_by_uniq_id
            )
        ):
            # No precise error (validated in JS)
            raise ClientException(f'Invalid uniq ID [{new_uniq_id}].')
        stored_family = family.stored_family
        assert stored_family is not None
        stored_family.uniq_id = new_uniq_id
        with EventDatabase(event.uniq_id, True) as database:
            database.update_stored_family(stored_family)

        web_context = FamilyAdminWebContext(request, family_id, reload_event=True)
        event = web_context.get_admin_event()
        return HTMXTemplate(
            template_name='/admin/families/family_update_modal_header.html',
            context=web_context.template_context
            | {'family_uniq_ids': list(event.families_by_uniq_id.keys())},
            re_swap='innerHTML',
            re_target='.sc-modal-subtitle',
        )

    @delete(
        path='/family-delete/{event_uniq_id:str}/{family_id:int}',
        name='admin-family-delete',
        status_code=HTTP_200_OK,
    )
    async def htmx_admin_family_delete(
        self,
        request: HTMXRequest,
        family_id: FromPath[int | None],
        data: Annotated[
            dict[str, str],
            Body(media_type=RequestEncodingType.URL_ENCODED),
        ],
    ) -> Template | Redirect:
        return self._admin_family_update(
            request,
            action='delete',
            family_id=family_id,
            family_type=None,
            data=data,
        )
