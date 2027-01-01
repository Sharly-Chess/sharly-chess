import urllib
from abc import ABC, abstractmethod
from typing import Protocol, cast

from litestar.connection.base import ASGIConnection
from litestar.exceptions import (
    PermissionDeniedException,
    ClientException,
    NotFoundException,
)
from litestar.handlers import BaseRouteHandler
from litestar_htmx import HTMXRequest

from data.access_levels.actions import AuthAction
from data.access_levels.client import Client
from data.screens.family import Family
from data.screens.display_controller import DisplayController
from data.screens.rotator import Rotator
from data.screens.screen import Screen
from data.tournament import Tournament
from utils.enum import Result
from web.utils import RequestUtils


class BaseGuard(ABC):
    """Base class of all the endpoint or controller guards.
    Usage:
        class Controller:
            guards = [ControllerGuard()]

        @get(
            path='/endpoint/example',
            name='endpoint-example',
            guards=[EndpointGuard()],
        )
        async def endpoint_example():...
    """

    def __call__(self, connection: ASGIConnection, _: BaseRouteHandler) -> None:
        request = cast(HTMXRequest, connection)
        client = RequestUtils.get_client(request)
        self.authorize_client(client, request)

    @abstractmethod
    def authorize_client(self, client: Client, request: HTMXRequest) -> None:
        """Validate that the client is authorized by the guard.
        Should fetch the necessary request data using RequestUtils,
        then raises a PermissionDeniedException if the client is not authorized.
        """

    @staticmethod
    def _authorize_action(action: AuthAction, client: Client) -> None:
        if action not in client.allowed_actions:
            raise PermissionDeniedException(
                f'Client [{client.account.full_name}] is not allowed '
                f'to perform the action [{action.localized_name("en")}].'
            )

    @staticmethod
    def _authorize_tournament_action(
        action: AuthAction,
        client: Client,
        request: HTMXRequest,
        search_form: bool = False,
        tournament: Tournament | None = None,
    ) -> None:
        if not tournament:
            tournament = RequestUtils.get_tournament(request, search_form)
        if not client.action_allowed_for_tournament(action, tournament.id):
            raise PermissionDeniedException(
                f'Client [{client.account.full_name}] is not allowed '
                f'to perform the action [{action.localized_name("en")}] '
                f'on tournament [{tournament.name}].'
            )


class ActionGuard(BaseGuard):
    """Guard validating if an action is allowed for the client."""

    def __init__(self, action: AuthAction):
        self.action = action

    def authorize_client(self, client: Client, request: HTMXRequest) -> None:
        self._authorize_action(self.action, client)


class TournamentActionGuard(ActionGuard):
    """Guard validating if an action is allowed for the client on a tournament.
    Falls back to an ActionGuard if no tournament is provided.
    optional: event_uniq_id, tournament_id."""

    def __init__(self, action: AuthAction, search_form: bool = False):
        super().__init__(action)
        self.search_form = search_form

    def authorize_client(self, client: Client, request: HTMXRequest) -> None:
        if RequestUtils.get_optional_tournament(request, self.search_form):
            self._authorize_tournament_action(self.action, client, request)
        else:
            self._authorize_action(self.action, client)


class PlayerTournamentActionGuard(ActionGuard):
    """Guard validating if an action is allowed for the client on
    one of the tournaments of the player.
    Required: event_uniq_id, player_id."""

    def authorize_client(self, client: Client, request: HTMXRequest) -> None:
        player = RequestUtils.get_player(request)
        if not client.action_allowed_for_player(self.action, player):
            raise PermissionDeniedException(
                f'Client [{client.account.full_name}] is not allowed '
                f'to perform the action [{self.action.localized_name("en")}] '
                f'on player [{player.full_name}].'
            )


class TeamTournamentActionGuard(ActionGuard):
    """Authorize an action against the team's tournament."""

    def authorize_client(self, client: Client, request: HTMXRequest) -> None:
        tournament = RequestUtils.get_team(request).tournament
        if tournament is None:
            raise NotFoundException('Team is not assigned to a tournament.')
        self._authorize_tournament_action(
            self.action, client, request, tournament=tournament
        )


class EventGuard(BaseGuard):
    """Guard validating if the client can access an event.
    requires: event_uniq_id"""

    def authorize_client(self, client: Client, request: HTMXRequest) -> None:
        event = RequestUtils.get_event(request)
        if not event.public:
            self._authorize_action(AuthAction.VIEW_PRIVATE_EVENTS, client)
        if event.passed:
            self._authorize_action(AuthAction.VIEW_PASSED_EVENTS, client)


class OptionalEventGuard(EventGuard):
    """Guard validating if the client can access the event of the request, if
    any.
    optional: event_uniq_id"""

    def authorize_client(self, client: Client, request: HTMXRequest) -> None:
        if 'event_uniq_id' in request.path_params:
            super().authorize_client(client, request)


class SetResultGuard(BaseGuard):
    """Guard validating if a client can set a result on a board.
    requires: event_uniq_id, tournament_id, board_id, result.

    `from_screen` is for the route of the screens, which sends the result the
    screen showed and records nothing when the board holds another one."""

    def __init__(self, from_screen: bool = False):
        self.from_screen = from_screen

    def authorize_client(self, client: Client, request: HTMXRequest) -> None:
        board = RequestUtils.get_board(request)
        result = RequestUtils.get_result(request)
        self._authorize_tournament_action(AuthAction.ENTER_RESULTS, client, request)
        # A result entered from a screen that showed another one is not
        # recorded but answered with what the board now holds, which a client
        # only allowed to enter results is entitled to be told.
        shown = RequestUtils.get_shown_value(request) if self.from_screen else None
        if not board.no_result and shown in (None, board.result.value):
            self._authorize_tournament_action(
                AuthAction.UPDATE_RESULTS, client, request
            )
        # Both result forms offer the forfeits behind this right, and a
        # request is not bound by what a form offered it.
        if result.is_special_result or result.is_forfeit or result.is_adjourned:
            self._authorize_tournament_action(
                AuthAction.SET_SPECIAL_RESULTS, client, request
            )


class SetByeGuard(BaseGuard):
    """Guard validating if a client can set a bye for a player.
    requires: event_uniq_id, result."""

    def authorize_client(self, client: Client, request: HTMXRequest) -> None:
        try:
            result = Result(int(request.query_params['result']))
        except KeyError, ValueError, TypeError:
            raise ClientException('Invalid or missing bye result.') from None
        if result == Result.HALF_POINT_BYE:
            action = AuthAction.SET_HPB
        elif result == Result.FULL_POINT_BYE:
            action = AuthAction.SET_FPB
        elif result in [Result.NO_RESULT, Result.ZERO_POINT_BYE]:
            action = AuthAction.SET_ZPB
        else:
            raise ClientException(f'Result [{result.value}] is not a bye')
        self.authorize_bye_action(action, client, request)

    def authorize_bye_action(
        self, action: AuthAction, client: Client, request: HTMXRequest
    ) -> None:
        self._authorize_action(action, client)


class PlayerSetByeGuard(SetByeGuard):
    """Check the bye permission on the player's tournament."""

    def authorize_bye_action(
        self, action: AuthAction, client: Client, request: HTMXRequest
    ) -> None:
        player = RequestUtils.get_player(request)
        self._authorize_tournament_action(
            action, client, request, tournament=player.single_tournament
        )


class TeamSetByeGuard(SetByeGuard):
    """Check the bye permission on the team's tournament."""

    def authorize_bye_action(
        self, action: AuthAction, client: Client, request: HTMXRequest
    ) -> None:
        tournament = RequestUtils.get_team(request).tournament
        if tournament is None:
            raise NotFoundException('Team is not assigned to a tournament.')
        self._authorize_tournament_action(
            action, client, request, tournament=tournament
        )


class SupportsPublic(Protocol):
    """What a screen entity has to expose for the guard below to read it."""

    @property
    def public(self) -> bool: ...


class ViewScreenEntityGuard[T: SupportsPublic](BaseGuard, ABC):
    @staticmethod
    @abstractmethod
    def get_entity(request: HTMXRequest) -> T | None:
        """Get the optional entity from the request."""

    @staticmethod
    def is_entity_public(entity: T) -> bool:
        return entity.public

    def authorize_client(self, client: Client, request: HTMXRequest) -> None:
        entity = self.get_entity(request)
        if not entity:
            return
        action = (
            AuthAction.VIEW_PUBLIC_SCREENS
            if self.is_entity_public(entity)
            else AuthAction.VIEW_PRIVATE_SCREENS
        )
        self._authorize_action(action, client)


class ViewScreenGuard(ViewScreenEntityGuard[Screen]):
    """Guard validating if a client can view a screen.
    requires: event_uniq_id
    optional: screen_uniq_id."""

    @staticmethod
    def get_entity(request: HTMXRequest) -> Screen | None:
        return RequestUtils.get_optional_screen(request)


class ViewRotatorGuard(ViewScreenEntityGuard[Rotator]):
    """Guard validating if a client can view a rotator.
    requires: event_uniq_id
    optional: rotator_id."""

    @staticmethod
    def get_entity(request: HTMXRequest) -> Rotator | None:
        return RequestUtils.get_optional_rotator(request)


class ViewFamilyGuard(ViewScreenEntityGuard[Family]):
    """Guard validating if a client can view a paged screen.
    requires: event_uniq_id
    optional: family_uniq_id."""

    @staticmethod
    def get_entity(request: HTMXRequest) -> Family | None:
        return RequestUtils.get_optional_family(request)


class ViewDisplayControllerGuard(ViewScreenEntityGuard[DisplayController]):
    """Guard validating if a client can view a display controller.
    requires: event_uniq_id
    optional: display_controller_id."""

    @staticmethod
    def get_entity(request: HTMXRequest) -> DisplayController | None:
        return RequestUtils.get_optional_display_controller(request)


class ViewScreenImageGuard(ViewScreenGuard):
    """Guard validating if a client can view the images of a slideshow screen or
    the pages of the document of an image screen: on the screen itself, or on a
    channel or a rotator that shows it to them, private as the screen may be.
    requires: event_uniq_id, screen_uniq_id."""

    def authorize_client(self, client: Client, request: HTMXRequest) -> None:
        screen = RequestUtils.get_screen(request)
        include_private = AuthAction.VIEW_PRIVATE_SCREENS in client.allowed_actions
        if AuthAction.VIEW_PUBLIC_SCREENS in client.allowed_actions:
            event = RequestUtils.get_event(request)
            shown = [
                shown_screen
                for display_controller in event.display_controllers_by_id.values()
                if display_controller.public or include_private
                for shown_screen in display_controller.screens_for(include_private)
            ] + [
                shown_screen
                for rotator in event.rotators_by_id.values()
                if rotator.public or include_private
                for shown_screen in rotator.rotating_screens
            ]
            if any(shown_screen.uniq_id == screen.uniq_id for shown_screen in shown):
                return
        super().authorize_client(client, request)


class ManageScreenEntityGuard(BaseGuard):
    """Guard validating the management of a screen entity.
    optional: {path_param}."""

    def __init__(self, path_param: str):
        self.path_param = path_param

    def authorize_client(self, client: Client, request: HTMXRequest) -> None:
        if self.path_param in request.path_params:
            self._authorize_action(AuthAction.MANAGE_SCREENS, client)


class ManageAccountGuard(BaseGuard):
    """Guard validating if an account can be managed by the client.
    optional: account_id, access_level"""

    def authorize_client(self, client: Client, request: HTMXRequest) -> None:
        account = RequestUtils.get_optional_account(request)
        if not account:
            return
        if not client.can_manage_account(account.id):
            raise PermissionDeniedException(
                f'Client [{client.account.full_name}] can not '
                f'manage account [{account.full_name}].'
            )
        access_level = RequestUtils.get_optional_access_level(request)
        if access_level and access_level not in client.manageable_access_levels:
            raise PermissionDeniedException(
                f'Client [{client.account.full_name}] can not '
                f'manage access level [{access_level.id}].'
            )


class PrintGuard(BaseGuard):
    """Guard validating if the client is allowed to generate a print view."""

    def authorize_client(self, client: Client, request: HTMXRequest) -> None:
        options = request.query_params.get('options', None)
        if not options:
            return
        tournament_ids: list[int] = []
        for option in urllib.parse.unquote(options).split('|'):
            key, raw_value = option.split('=')
            if not raw_value:
                continue
            if key == 'tournament':
                tournament_ids.append(int(raw_value))
            if key == 'tournaments':
                tournament_ids.extend(int(item) for item in raw_value.split(';'))
        event = RequestUtils.get_event(request)
        for tournament_id in tournament_ids:
            if tournament_id not in event.tournaments_by_id:
                raise NotFoundException(f'Tournament [{tournament_id}] not found.')
            self._authorize_tournament_action(
                AuthAction.GENERATE_DOCUMENTS,
                client,
                request,
                tournament=event.tournaments_by_id[tournament_id],
            )
