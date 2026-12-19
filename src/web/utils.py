import base64
import hashlib
import secrets
from data.screens.family import Family
from data.screens.fake_data import FAKE_DATA_PATHS, event_with_fake_data
from dataclasses import dataclass
from typing import Any, cast

from anyio import run
from markupsafe import Markup
from litestar.exceptions import (
    HTTPException,
    NotFoundException,
    ValidationException,
    ClientException,
)
from litestar.status_codes import HTTP_423_LOCKED
from litestar_htmx import HTMXRequest

from common.i18n import gettext as _
from common.i18n import ngettext
from common.exception import (
    SharlyChessException,
    DatabaseCorruptedException,
    DatabaseInaccessibleException,
)
from common.logger import get_logger
from data.access_levels.access_levels import AccessLevel
from data.access_levels.client import Client
from data.access_levels.manager import AccessLevelManager
from data.account import Account
from data.board import Board
from data.screens.display_controller import DisplayController
from data.event import Event
from data.loader import EventLoader
from data.player import TournamentPlayer, Player
from data.screens.rotator import Rotator
from data.screens.menu import Menu
from data.screens.screen import Screen
from data.teams.extra_game import ExtraGame
from data.teams.team import Team
from data.tournament import Tournament
from plugins.manager import plugin_manager
from utils.enum import Result

logger = get_logger()


class RequestUtils:
    """Class fetching objects from the requests path params
    and storing them into the request."""

    @staticmethod
    def _get_request_param(
        request: HTMXRequest, param: str, search_form: bool = False
    ) -> Any:
        if value := request.path_params.get(param, None):
            return value
        if value := request.query_params.get(param, None):
            if isinstance(value, str) and value.isdigit():
                return int(value)
            return value
        if search_form:
            form_data = run(request.form)
            if value := form_data.get(param, None):
                if isinstance(value, str) and value.isdigit():
                    return int(value)
                return value
        raise ValidationException(f'Parameter [{param}] not found.')

    REQUEST_EVENT_ATTR: str = 'sharly_chess_event'
    EVENT_UNIQ_ID_PARAM: str = 'event_uniq_id'

    @classmethod
    def get_event(cls, request: HTMXRequest, reload: bool = False) -> Event:
        if cls.REQUEST_EVENT_ATTR in request.state and not reload:
            return cast(Event, request.state[cls.REQUEST_EVENT_ATTR])
        event_uniq_id = cls._get_request_param(request, cls.EVENT_UNIQ_ID_PARAM)
        try:
            event = EventLoader.get(request).load_event(
                event_uniq_id, public_view=request.url.path.startswith('/view/')
            )
        except DatabaseInaccessibleException as sce:
            raise HTTPException(
                status_code=HTTP_423_LOCKED,
                detail=f'Event [{event_uniq_id}] could not be opened.',
            ) from sce
        except DatabaseCorruptedException as sce:
            # An event whose file is damaged is unusable in the same way as a
            # locked one, and is treated the same: the page context is built
            # without it, so the list can still offer its snapshots.
            raise HTTPException(
                status_code=HTTP_423_LOCKED,
                detail=f'Event [{event_uniq_id}] could not be read.',
            ) from sce
        except SharlyChessException as sce:
            raise NotFoundException(f'Event [{event_uniq_id}] not found.') from sce
        for plugin_id in event.stored_event.enabled_plugins:
            if not plugin_manager.plugins_by_id[plugin_id].is_enabled:
                raise ClientException(
                    f'Event [{event_uniq_id}] - '
                    f'Required plugin [{plugin_id}] not enabled.'
                )
        if (
            event.screens_fake_data
            and request.url.path.startswith(FAKE_DATA_PATHS)
            and request.method == 'GET'
        ):
            event = event_with_fake_data(event)
        request.state[cls.REQUEST_EVENT_ATTR] = event
        return event

    @classmethod
    def get_optional_event(
        cls, request: HTMXRequest, reload: bool = False
    ) -> Event | None:
        try:
            return cls.get_event(request, reload)
        except ValidationException:
            return None
        except HTTPException as e:
            # A locked/inaccessible event is treated as absent here so that
            # building a page context never fails: handlers that truly need the
            # event still call get_event, which surfaces the 423 error page.
            if e.status_code == HTTP_423_LOCKED:
                return None
            raise

    REQUEST_CLIENT_ATTR: str = 'sharly_chess_client'

    @classmethod
    def get_client(cls, request: HTMXRequest, reload: bool = False) -> Client:
        if reload or cls.REQUEST_CLIENT_ATTR not in request.state:
            request.state[cls.REQUEST_CLIENT_ATTR] = Client(
                request, cls.get_optional_event(request)
            )
        return cast(Client, request.state[cls.REQUEST_CLIENT_ATTR])

    @staticmethod
    def _raise_if_screen_converted(
        request: HTMXRequest, event: Event, screen_uniq_id: str
    ) -> None:
        """Raises a `MovedScreenException` when the address of a screen that
        is not found is that of a screen turned into a paged screen (it then
        leads to the paged screen), or that of a page of a paged screen turned
        into a screen (it then leads to the screen)."""
        if screen_uniq_id in event.families_by_uniq_id:
            raise MovedScreenException(
                'user-paged-screen',
                {'event_uniq_id': event.uniq_id, 'family_uniq_id': screen_uniq_id},
            )
        base_uniq_id, separator, _page = screen_uniq_id.partition(':')
        if separator and base_uniq_id in event.basic_screens_by_uniq_id:
            raise MovedScreenException(
                'user-screen',
                {'event_uniq_id': event.uniq_id, 'screen_uniq_id': base_uniq_id},
            )

    REQUEST_SCREEN_ATTR: str = 'sharly_chess_screen'
    SCREEN_UNIQ_ID_PARAM: str = 'screen_uniq_id'

    @classmethod
    def get_screen(cls, request: HTMXRequest) -> Screen:
        if cls.REQUEST_SCREEN_ATTR in request.state:
            return cast(Screen, request.state[cls.REQUEST_SCREEN_ATTR])
        screen_uniq_id = cls._get_request_param(request, cls.SCREEN_UNIQ_ID_PARAM)
        event = cls.get_event(request)
        try:
            screen = event.screens_by_uniq_id[screen_uniq_id]
        except KeyError:
            cls._raise_if_screen_converted(request, event, str(screen_uniq_id))
            raise NotFoundException(f'Screen [{screen_uniq_id}] not found.') from None
        request.state[cls.REQUEST_SCREEN_ATTR] = screen
        return screen

    @classmethod
    def get_optional_screen(cls, request: HTMXRequest) -> Screen | None:
        try:
            return cls.get_screen(request)
        except ValidationException:
            return None

    REQUEST_ROTATOR_ATTR: str = 'sharly_chess_rotator'
    ROTATOR_ID_PARAM: str = 'rotator_id'

    @classmethod
    def get_rotator(cls, request: HTMXRequest) -> Rotator:
        if cls.REQUEST_ROTATOR_ATTR in request.state:
            return cast(Rotator, request.state[cls.REQUEST_ROTATOR_ATTR])
        rotator_id = cls._get_request_param(request, cls.ROTATOR_ID_PARAM)
        try:
            rotator = cls.get_event(request).rotators_by_id[rotator_id]
        except KeyError:
            raise NotFoundException(f'Rotator [{rotator_id}] not found.') from None
        request.state[cls.REQUEST_ROTATOR_ATTR] = rotator
        return rotator

    @classmethod
    def get_optional_rotator(cls, request: HTMXRequest) -> Rotator | None:
        try:
            return cls.get_rotator(request)
        except ValidationException:
            return None

    FAMILY_UNIQ_ID_PARAM: str = 'family_uniq_id'

    @classmethod
    def get_family(cls, request: HTMXRequest) -> Family:
        family_uniq_id = cls._get_request_param(request, cls.FAMILY_UNIQ_ID_PARAM)
        event = cls.get_event(request)
        try:
            return event.families_by_uniq_id[family_uniq_id]
        except KeyError:
            if family_uniq_id in event.basic_screens_by_uniq_id:
                # A paged screen turned into a screen: its address leads to
                # the screen.
                raise MovedScreenException(
                    'user-screen',
                    {'event_uniq_id': event.uniq_id, 'screen_uniq_id': family_uniq_id},
                ) from None
            raise NotFoundException(
                f'Paged screen [{family_uniq_id}] not found.'
            ) from None

    @classmethod
    def get_optional_family(cls, request: HTMXRequest) -> Family | None:
        try:
            return cls.get_family(request)
        except ValidationException:
            return None

    REQUEST_MENU_ATTR: str = 'sharly_chess_menu'
    MENU_ID_PARAM: str = 'menu_id'

    @classmethod
    def get_menu(cls, request: HTMXRequest) -> Menu:
        if cls.REQUEST_MENU_ATTR in request.state:
            return cast(Menu, request.state[cls.REQUEST_MENU_ATTR])
        menu_id = cls._get_request_param(request, cls.MENU_ID_PARAM)
        try:
            menu = cls.get_event(request).menus_by_id[menu_id]
        except KeyError:
            raise NotFoundException(f'Menu [{menu_id}] not found.') from None
        request.state[cls.REQUEST_MENU_ATTR] = menu
        return menu

    @classmethod
    def get_optional_menu(cls, request: HTMXRequest) -> Menu | None:
        try:
            return cls.get_menu(request)
        except ValidationException:
            return None

    REQUEST_DISPLAY_CONTROLLER_ATTR: str = 'sharly_chess_display_controller'
    DISPLAY_CONTROLLER_ID_PARAM: str = 'display_controller_id'

    @classmethod
    def get_display_controller(cls, request: HTMXRequest) -> DisplayController:
        if cls.REQUEST_DISPLAY_CONTROLLER_ATTR in request.state:
            return cast(
                DisplayController, request.state[cls.REQUEST_DISPLAY_CONTROLLER_ATTR]
            )
        display_controller_id = cls._get_request_param(
            request, cls.DISPLAY_CONTROLLER_ID_PARAM
        )
        try:
            display_controller = cls.get_event(request).display_controllers_by_id[
                display_controller_id
            ]
        except KeyError:
            raise NotFoundException(
                f'Display controller [{display_controller_id}] not found.'
            ) from None
        request.state[cls.REQUEST_DISPLAY_CONTROLLER_ATTR] = display_controller
        return display_controller

    @classmethod
    def get_optional_display_controller(
        cls, request: HTMXRequest
    ) -> DisplayController | None:
        try:
            return cls.get_display_controller(request)
        except ValidationException:
            return None

    REQUEST_TEAM_ATTR: str = 'sharly_chess_team'
    TEAM_ID_PARAM: str = 'team_id'

    @classmethod
    def get_team(cls, request: HTMXRequest) -> Team:
        if cls.REQUEST_TEAM_ATTR in request.state:
            return cast(Team, request.state[cls.REQUEST_TEAM_ATTR])
        team_id = cls._get_request_param(request, cls.TEAM_ID_PARAM)
        try:
            team = cls.get_event(request).teams_by_id[team_id]
        except KeyError:
            raise NotFoundException(f'Team [{team_id}] not found.') from None
        request.state[cls.REQUEST_TEAM_ATTR] = team
        return team

    @classmethod
    def get_optional_team(cls, request: HTMXRequest) -> Team | None:
        try:
            return cls.get_team(request)
        except ValidationException:
            return None

    REQUEST_TOURNAMENT_ATTR: str = 'sharly_chess_tournament'
    TOURNAMENT_ID_PARAM: str = 'tournament_id'

    @classmethod
    def get_tournament(
        cls, request: HTMXRequest, search_form: bool = False
    ) -> Tournament:
        if cls.REQUEST_TOURNAMENT_ATTR in request.state:
            return cast(Tournament, request.state[cls.REQUEST_TOURNAMENT_ATTR])
        tournament_id = cls._get_request_param(
            request, cls.TOURNAMENT_ID_PARAM, search_form
        )
        try:
            tournament = cls.get_event(request).tournaments_by_id[tournament_id]
        except KeyError:
            raise NotFoundException(
                f'Tournament [{tournament_id}] not found.'
            ) from None
        request.state[cls.REQUEST_TOURNAMENT_ATTR] = tournament
        return tournament

    @classmethod
    def get_optional_tournament(
        cls, request: HTMXRequest, search_form: bool = False
    ) -> Tournament | None:
        try:
            return cls.get_tournament(request, search_form)
        except ValidationException:
            return None

    REQUEST_BOARD_ATTR: str = 'sharly_chess_board'
    BOARD_ID_PARAM: str = 'board_id'
    ROUND_PARAM: str = 'round'

    @classmethod
    def get_board(cls, request: HTMXRequest) -> Board:
        if cls.REQUEST_BOARD_ATTR in request.state:
            return cast(Board, request.state[cls.REQUEST_BOARD_ATTR])
        tournament: Tournament = cls.get_tournament(request)
        board_id_param = cls._get_request_param(request, cls.BOARD_ID_PARAM)
        round_ = request.path_params.get(cls.ROUND_PARAM, tournament.current_round)
        if not 0 <= round_ <= tournament.rounds:
            raise ValidationException(f'Invalid round number [{round_}].')
        round_boards = tournament.get_round_boards(round_)
        board = next(
            (board_ for board_ in round_boards if board_.id == board_id_param),
            None,
        )
        if not board:
            raise NotFoundException(f'Board [{board_id_param}] not found.')
        request.state[cls.REQUEST_BOARD_ATTR] = board
        return board

    REQUEST_EXTRA_GAME_ATTR: str = 'sharly_chess_extra_game'
    TEAM_BOARD_ID_PARAM: str = 'team_board_id'
    EXTRA_GAME_KEY_PARAM: str = 'extra_game_key'

    @classmethod
    def get_extra_game(cls, request: HTMXRequest) -> ExtraGame:
        if cls.REQUEST_EXTRA_GAME_ATTR in request.state:
            return cast(ExtraGame, request.state[cls.REQUEST_EXTRA_GAME_ATTR])
        tournament: Tournament = cls.get_tournament(request)
        team_board_id = cls._get_request_param(request, cls.TEAM_BOARD_ID_PARAM)
        key = cls._get_request_param(request, cls.EXTRA_GAME_KEY_PARAM)
        team_board = tournament.team_boards_by_id.get(team_board_id)
        extra_game = team_board.extra_game(str(key)) if team_board else None
        if extra_game is None:
            raise NotFoundException(
                f'Extra game [{key}] of team board [{team_board_id}] not found.'
            )
        request.state[cls.REQUEST_EXTRA_GAME_ATTR] = extra_game
        return extra_game

    REQUEST_RESULT_ATTR: str = 'sharly_chess_result'
    RESULT_PARAM: str = 'result'

    @classmethod
    def get_result(
        cls,
        request: HTMXRequest,
    ) -> Result:
        if cls.REQUEST_RESULT_ATTR in request.state:
            return cast(Result, request.state[cls.REQUEST_RESULT_ATTR])
        result_value = request.path_params.get(cls.RESULT_PARAM, None)
        if result_value is not None:
            try:
                result = Result(result_value)
            except ValueError:
                raise NotFoundException(f'Unknown result [{result_value}].') from None
        else:
            result = Result.NO_RESULT
        request.state[cls.REQUEST_RESULT_ATTR] = result
        return result

    @staticmethod
    def get_shown_value(request: HTMXRequest) -> int | None:
        """The value the screen showed when the user acted on it, sent with
        the request so that a request built from an outdated screen, or sent
        twice, does not apply again."""
        shown = request.query_params.get('shown')
        if shown is None:
            return None
        try:
            return int(shown)
        except ValueError:
            raise ClientException(f'Invalid shown value [{shown}].') from None

    REQUEST_PLAYER_ATTR: str = 'sharly_chess_player'
    REQUEST_TOURNAMENT_PLAYER_ATTR: str = 'sharly_chess_tournament_player'
    PLAYER_ID_PARAM: str = 'player_id'

    @classmethod
    def get_player(cls, request: HTMXRequest) -> Player:
        if cls.REQUEST_PLAYER_ATTR in request.state:
            return cast(Player, request.state[cls.REQUEST_PLAYER_ATTR])
        player_id = cls._get_request_param(request, cls.PLAYER_ID_PARAM)
        try:
            request.state[cls.REQUEST_PLAYER_ATTR] = cls.get_event(
                request
            ).players_by_id[player_id]
        except KeyError:
            raise NotFoundException(f'Player [{player_id}] not found.') from None
        return cast(Player, request.state[cls.REQUEST_PLAYER_ATTR])

    @classmethod
    def get_tournament_player(cls, request: HTMXRequest) -> TournamentPlayer:
        if cls.REQUEST_PLAYER_ATTR in request.state:
            return cast(TournamentPlayer, request.state[cls.REQUEST_PLAYER_ATTR])
        player_id = cls._get_request_param(request, cls.PLAYER_ID_PARAM)
        tournament = cls.get_tournament(request)
        try:
            request.state[cls.REQUEST_PLAYER_ATTR] = (
                tournament.tournament_players_by_id[player_id]
            )
        except KeyError:
            raise NotFoundException(
                f'Player [{player_id}] not found in tournament [{tournament.name}].'
            ) from None
        return cast(TournamentPlayer, request.state[cls.REQUEST_PLAYER_ATTR])

    REQUEST_ACCOUNT_ATTR: str = 'sharly_chess_account'
    ACCOUNT_ID_PARAM: str = 'account_id'

    @classmethod
    def get_account(cls, request: HTMXRequest) -> Account:
        if cls.REQUEST_ACCOUNT_ATTR in request.state:
            return cast(Account, request.state[cls.REQUEST_ACCOUNT_ATTR])
        account_id = cls._get_request_param(request, cls.ACCOUNT_ID_PARAM)
        try:
            account = cls.get_event(request).accounts_by_id[account_id]
        except KeyError:
            raise NotFoundException(f'Account [{account_id}] not found.') from None
        request.state[cls.REQUEST_ACCOUNT_ATTR] = account
        return account

    @classmethod
    def get_optional_account(cls, request: HTMXRequest) -> Account | None:
        try:
            return cls.get_account(request)
        except ValidationException:
            return None

    REQUEST_ACCESS_LEVEL_ATTR: str = 'sharly_chess_access_level'
    ACCESS_LEVEL_PARAM: str = 'access_level'

    @classmethod
    def get_access_level(cls, request: HTMXRequest) -> AccessLevel:
        if cls.REQUEST_ACCESS_LEVEL_ATTR in request.state:
            return cast(AccessLevel, request.state[cls.REQUEST_ACCESS_LEVEL_ATTR])
        access_level_id = cls._get_request_param(request, cls.ACCESS_LEVEL_PARAM)
        try:
            access_level = AccessLevelManager().get_object(access_level_id)
        except KeyError:
            raise NotFoundException(
                f'Unknown access level [{access_level_id}].'
            ) from None
        request.state[cls.REQUEST_ACCESS_LEVEL_ATTR] = access_level
        return access_level

    @classmethod
    def get_optional_access_level(cls, request: HTMXRequest) -> AccessLevel | None:
        try:
            return cls.get_access_level(request)
        except ValidationException:
            return None


class MovedScreenException(NotFoundException):
    """The screen or the paged screen asked for is not found, but its address
    is now that of the paged screen or the screen it was turned into: a page
    that views it is sent there (see `IndexController.handle_exception`)."""

    def __init__(self, route_name: str, path_params: dict[str, Any]):
        super().__init__(f'Moved to [{route_name}] {path_params}.')
        self.route_name = route_name
        self.path_params = path_params


@dataclass
class SelectOption:
    name: str
    tooltip: str | None = None
    disabled: bool = False
    classes: str = ''
    search: str | None = None
    subtitle: str | None = None
    #: Markup shown in place of the name in the list and the selection.
    html: str | None = None


def display_item_option(
    item: Screen | Family | Rotator | Menu,
    count_text: str = '',
    disabled: bool = False,
    tooltip: str | None = None,
) -> SelectOption:
    """A screen, paged screen, rotator or menu offered in a list, with a badge
    for each channel it is designed for and, for a paged screen, one for its
    number of pages. The count text tells how many times it was already
    added."""
    name = item.display_name if isinstance(item, Family) else item.name
    badges = []
    if isinstance(item, Screen | Family):
        if item.accepts_input:
            badges.append(
                Markup(
                    '<span class="badge sc-badge sc-badge-primary">'
                    '<i class="bi-pencil-square" aria-hidden="true"></i>{label}</span>'
                ).format(label=item.screen_type.input_badge)
            )
        elif item.screen_type.input_option:
            badges.append(
                Markup(
                    '<span class="badge sc-badge sc-badge-neutral">'
                    '<i class="bi-eye" aria-hidden="true"></i>{label}</span>'
                ).format(label=_('View only'))
            )
    badges += [
        Markup('<span class="badge sc-badge sc-badge-neutral">{name}</span>').format(
            name=display_controller.name
        )
        for display_controller in item.display_controllers
    ]
    if isinstance(item, Family):
        pages = len(item.screens_by_uniq_id)
        badges.append(
            Markup(
                '<span class="badge sc-badge sc-badge-neutral">'
                '<i class="bi-window-split" aria-hidden="true"></i>{pages}</span>'
            ).format(
                pages=ngettext('%(num)d page', '%(num)d pages', pages) % {'num': pages}
            )
        )
    return SelectOption(
        name=name + count_text,
        disabled=disabled,
        tooltip=tooltip,
        html=Markup('{name}<span class="select-option-count">{count}</span> ').format(
            name=name, count=count_text
        )
        + Markup(' ').join(badges),
    )


class PKCEUtils:
    @staticmethod
    def generate_code_verifier() -> str:
        return (
            base64.urlsafe_b64encode(secrets.token_bytes(32))
            .rstrip(b'=')
            .decode('ascii')
        )

    @staticmethod
    def generate_code_challenge(verifier: str) -> str:
        sha256 = hashlib.sha256(verifier.encode('ascii')).digest()
        return base64.urlsafe_b64encode(sha256).rstrip(b'=').decode('ascii')

    @staticmethod
    def generate_state() -> str:
        return secrets.token_hex(16)
