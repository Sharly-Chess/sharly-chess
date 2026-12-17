import re
from functools import partial, cached_property
from logging import Logger
from typing import Any, Annotated
from urllib.parse import urlencode

from litestar import get, post, patch
from litestar.enums import RequestEncodingType
from litestar.exceptions import NotFoundException
from litestar.params import Body, FromPath
from litestar.response import Redirect, Template
from litestar_htmx import HTMXRequest, HTMXTemplate

from common.exception import SharlyChessException
from common.i18n import _
from common.logger import get_logger
from data.access_levels.actions import AuthAction
from data.event import Event
from data.tournament import Tournament
from plugins.chess_results import PLUGIN_NAME
from plugins.chess_results.chess_results_account import (
    SCOPE,
    CRAccount,
    CRKeyRefusedError,
    CROwner,
    CRRecordedTournament,
)
from plugins.chess_results.chess_results_adoption import (
    AdoptionEvent,
    adopt,
    adoption_events,
    record_waiting,
)
from plugins.chess_results.chess_results_background_uploader import (
    CRBackgroundUploader,
)
from plugins.chess_results.chess_results_check import CRTournamentState, delete
from plugins.chess_results.chess_results_checks import CRChecks
from plugins.chess_results.chess_results_upload_status import (
    AccountRequiredFailureCRUploadStatus,
)
from plugins.chess_results.utils import (
    CHESS_RESULTS_UPLOAD_DELAY,
    ChessResultsConfigPluginData,
    CRUtils,
)
from plugins.manager import plugin_manager
from plugins.utils import PluginUtils
from web.controllers.admin.base_admin_controller import AdminWebContext
from web.controllers.admin.base_event_admin_controller import (
    BaseEventAdminController,
)
from web.controllers.admin.tournament_admin_controller import (
    TournamentAdminController,
    TournamentAdminWebContext,
)
from web.controllers.base_controller import WebContext
from web.guards import EventGuard, TournamentActionGuard, ActionGuard
from web.messages import Message
from web.urls import admin_event_url
from web.controllers.sharly_chess_account_controller import start_sign_in
from web.sharly_chess_account import (
    AccountRefusedError,
    AccountSiteUnreachableError,
    HeldSignIns,
)

logger: Logger = get_logger()

get_data = partial(PluginUtils.get_plugin_data, PLUGIN_NAME)


class CRWebContext(AdminWebContext):
    def __init__(
        self,
        request: HTMXRequest,
        tournament_id: int | None = None,
        reload_event: bool = False,
    ):
        super().__init__(request, reload_event=reload_event)
        event = self.get_admin_event()
        self.tournament: Tournament | None = None
        if tournament_id:
            try:
                self.tournament = event.tournaments_by_id[tournament_id]
            except KeyError:
                raise NotFoundException(
                    f'Tournament [{tournament_id}] not found.'
                ) from None

    def get_tournament(self) -> Tournament:
        assert self.tournament is not None
        return self.tournament

    @cached_property
    def allowed_tournaments(self) -> list[Tournament]:
        return self.client.allowed_tournaments_for_action(AuthAction.PUBLISH_RESULTS)

    @property
    def template_context(self) -> dict[str, Any]:
        return super().template_context | {
            'cr_utils': CRUtils,
            'cr_checks': CRChecks,
            'tournament': self.tournament,
            'allowed_tournaments': self.allowed_tournaments,
            'CHESS_RESULTS_UPLOAD_DELAY': CHESS_RESULTS_UPLOAD_DELAY,
        }


class ChessResultsController(BaseEventAdminController):
    # Litestar declares `guards` on `Controller` as an instance variable, so
    # it cannot be narrowed to a class variable here.
    guards = [EventGuard(), TournamentActionGuard(AuthAction.PUBLISH_RESULTS)]  # noqa: RUF012

    @get(
        path='/chess-results/chess-results-upload-modal/{event_uniq_id:str}',
        name='chess-results-upload-modal',
    )
    async def htmx_admin_chess_results_upload_modal(
        self, request: HTMXRequest
    ) -> Template:
        web_context = CRWebContext(request)
        CRChecks.check_event_in_background(web_context.get_admin_event())

        return HTMXTemplate(
            template_name='/chess_results_upload_modal.html',
            re_target='#modal-wrapper',
            trigger_event='modal_opened',
            after='settle',
            context=web_context.template_context,
        )

    @classmethod
    def _render_upload_results(cls, web_context: CRWebContext) -> Template:
        return HTMXTemplate(
            template_name='/chess_results_upload_results.html',
            context=web_context.template_context,
            re_swap='outerHTML',
            re_target='#upload-results',
        )

    @get(
        path='/chess-results/chess-results-upload-results/{event_uniq_id:str}',
        name='chess-results-upload-results',
    )
    async def htmx_admin_chess_results_upload_results(
        self, request: HTMXRequest
    ) -> Template:
        web_context = CRWebContext(request)
        return self._render_upload_results(web_context)

    @post(
        path='/chess-results/chess-results-upload/{event_uniq_id:str}',
        name='chess-results-upload',
    )
    async def htmx_admin_chess_results_upload(self, request: HTMXRequest) -> Template:
        web_context = CRWebContext(request)
        CRBackgroundUploader.upload_event_tournaments(web_context.allowed_tournaments)
        return self._render_upload_results(web_context)

    @post(
        path='/chess-results/chess-results-upload-tournament/{event_uniq_id:str}/{tournament_id:int}',
        name='chess-results-upload-tournament',
    )
    async def htmx_admin_chess_results_upload_tournament(
        self,
        request: HTMXRequest,
        tournament_id: FromPath[int],
    ) -> Template:
        web_context = CRWebContext(request, tournament_id)
        tournament = web_context.get_tournament()

        if message := CRUtils.upload_unavailable_message(tournament):
            Message.error(request, message)
        else:
            CRBackgroundUploader.schedule_upload(tournament, True)

        return self._render_upload_results(web_context)

    @staticmethod
    def _set_tournament_auto_upload(tournament: Tournament, auto_upload: bool) -> None:
        plugin_data = CRUtils.get_tournament_plugin_data(tournament)
        plugin_data.auto_upload = auto_upload
        CRUtils.update_tournament_plugin_data(tournament, plugin_data)
        if not auto_upload:
            CRBackgroundUploader.remove_scheduled_upload(tournament)
        elif CRBackgroundUploader.chess_results_upload_needed(tournament):
            CRBackgroundUploader.schedule_upload(tournament)

    @patch(
        path='/chess_results/update-event-auto-upload/{event_uniq_id:str}',
        name='chess-results-update-event-auto-upload',
    )
    async def htmx_chess_results_update_event_auto_upload(
        self,
        request: HTMXRequest,
        data: Annotated[
            dict[str, str],
            Body(media_type=RequestEncodingType.URL_ENCODED),
        ],
    ) -> Template:
        web_context = CRWebContext(request)
        auto_upload = WebContext.form_data_to_bool(data, 'auto_upload')
        for tournament in web_context.allowed_tournaments:
            self._set_tournament_auto_upload(tournament, auto_upload)
        return self._render_upload_results(CRWebContext(request, reload_event=True))

    @patch(
        path='/chess_results/update-tournament-auto-upload/{event_uniq_id:str}/{tournament_id:int}',
        name='chess-results-update-tournament-auto-upload',
    )
    async def htmx_chess_results_update_tournament_auto_upload(
        self,
        request: HTMXRequest,
        tournament_id: FromPath[int],
        data: Annotated[
            dict[str, str],
            Body(media_type=RequestEncodingType.URL_ENCODED),
        ],
    ) -> Template:
        web_context = CRWebContext(request, tournament_id)
        tournament = web_context.get_tournament()
        self._set_tournament_auto_upload(
            tournament,
            WebContext.form_data_to_bool(
                data, f'tournament_auto_upload_{tournament.id}'
            ),
        )
        return self._render_upload_results(CRWebContext(request, reload_event=True))

    @post(
        path='/chess-results/upload-tournament-from-card/{event_uniq_id:str}/{tournament_id:int}',
        name='chess-results-upload-tournament-from-card',
        guards=[ActionGuard(AuthAction.VIEW_TOURNAMENTS_TAB)],
    )
    async def htmx_ffe_upload_tournament(
        self,
        request: HTMXRequest,
        tournament_id: FromPath[int],
    ) -> Template:
        web_context = CRWebContext(request, tournament_id)
        tournament = web_context.get_tournament()
        if message := CRUtils.upload_unavailable_message(tournament):
            Message.error(request, message)
            return TournamentAdminController._admin_event_tournaments_render(
                TournamentAdminWebContext(request)
            )
        CRBackgroundUploader.upload_tournament(tournament.event.uniq_id, tournament.id)
        # The upload stores its outcome in the event, read again to know it.
        tournament = CRWebContext(
            request, tournament_id, reload_event=True
        ).get_tournament()
        if CRUtils.get_tournament_plugin_data(tournament).upload_failure_id:
            Message.error(
                request,
                _(
                    'Tournament upload failed, consult Menu > Data '
                    'Transfer > Chess-Results.com for more details.'
                ),
            )
        else:
            Message.success(request, _('Tournament successfully uploaded.'))

        return TournamentAdminController._admin_event_tournaments_render(
            TournamentAdminWebContext(request)
        )

    # ---------------------------------------------------------------------------------
    # Sharly-Chess.com account
    # ---------------------------------------------------------------------------------

    @staticmethod
    def _return_url(web_context: CRWebContext) -> str:
        """The event's page, with the Chess-Results window opened again."""
        event = web_context.get_admin_event()
        return (
            admin_event_url(web_context.request, event.uniq_id)
            + '?'
            + urlencode(
                {
                    'open_modal': web_context.request.app.route_reverse(
                        'chess-results-upload-modal', event_uniq_id=event.uniq_id
                    )
                }
            )
        )

    @staticmethod
    def _clear_account_failures(web_context: CRWebContext) -> None:
        for tournament in web_context.allowed_tournaments:
            plugin_data = CRUtils.get_tournament_plugin_data(tournament)
            if (
                not plugin_data.tnr
                and plugin_data.upload_failure_id
                == AccountRequiredFailureCRUploadStatus.static_id()
            ):
                plugin_data.upload_failure_id = None
                CRUtils.update_tournament_plugin_data(tournament, plugin_data)

    @classmethod
    def _account_context(cls, web_context: CRWebContext) -> dict[str, Any]:
        """What the Chess-Results window says of the event's connection to
        Sharly-Chess.com.

        An event linked to Sharly-Chess.com is connected through its link as
        soon as the window opens. Any other is connected by someone signing in
        and choosing the owner; while that sign-in is held, the other events
        of the computer with tournaments in no owner's list are offered too.
        """
        event = web_context.get_admin_event()
        site_error: str | None = None
        if not CRUtils.get_event_plugin_data(event).upload_key and (
            CRUtils.can_connect_linked(event)
        ):
            try:
                CRUtils.connect_linked(event)
                record_waiting(event)
                cls._clear_account_failures(web_context)
            except SharlyChessException as e:
                logger.error('The event could not be connected: %s', e)
                site_error = _(
                    'Sharly-Chess.com could not be asked who this event uploads as.'
                )
        event_plugin_data = CRUtils.get_event_plugin_data(event)
        connected = bool(event_plugin_data.upload_key)

        owners: list[CROwner] = []
        adoption_offered: list[AdoptionEvent] = []
        token = HeldSignIns.token(CRUtils.sign_in_name(event))
        if token:
            try:
                owners = CRAccount.owners(token)
            except AccountSiteUnreachableError:
                site_error = _('Sharly-Chess.com could not be reached.')
            except AccountRefusedError as e:
                logger.error('The owners could not be read: %s', e)
                HeldSignIns.release(CRUtils.sign_in_name(event))
                token = None
                site_error = _('Sharly-Chess.com refused the request.')
            locked_owner = event_plugin_data.owner
            if (
                token
                and owners
                and not connected
                and locked_owner
                and CRUtils.owner_locked(event)
            ):
                # Its tournaments are on Chess-Results.com under this
                # creator ID: there is nothing to choose, only a key to get.
                owner = next((o for o in owners if o.key == locked_owner.key), None)
                if owner is None:
                    site_error = _(
                        'This event uploads as {name}: sign in with an account '
                        'that can upload as {name}.'
                    ).format(name=locked_owner.name)
                    HeldSignIns.release(CRUtils.sign_in_name(event))
                    token = None
                else:
                    try:
                        CRUtils.store_connection(
                            event, CRAccount.connect(token, owner, event.name)
                        )
                        record_waiting(event)
                        cls._clear_account_failures(web_context)
                        event_plugin_data = CRUtils.get_event_plugin_data(event)
                        connected = True
                    except AccountSiteUnreachableError:
                        site_error = _('Sharly-Chess.com could not be reached.')
                    except AccountRefusedError as e:
                        logger.error('The event could not be connected: %s', e)
                        site_error = _('Sharly-Chess.com refused the request.')
            config_plugin_data = plugin_manager.plugins_by_id[
                PLUGIN_NAME
            ].get_plugin_data()
            assert isinstance(config_plugin_data, ChessResultsConfigPluginData)
            if owners and not config_plugin_data.adoption_dismissed:
                adoption_offered = adoption_events(event.uniq_id)

        return web_context.template_context | {
            'cr_connected': connected,
            'cr_owner': event_plugin_data.owner,
            'cr_linked': CRUtils.can_connect_linked(event),
            'cr_owner_locked': CRUtils.owner_locked(event),
            'cr_signed_in': token is not None,
            'cr_owners': owners,
            'cr_suggested_owner_key': cls._suggested_owner_key(event, owners),
            'cr_site_error': site_error,
            'cr_adoption_offered': adoption_offered,
            'cr_changing': None,
            'cr_change_error': None,
        }

    @staticmethod
    def _suggested_owner_key(event: Event, owners: list[CROwner]) -> str | None:
        """The owner the event was connected for before, else the organiser of
        the event on Sharly-Chess.com when the person is a member of it, else
        the last owner chosen."""
        if not owners:
            return None
        keys = {owner.key for owner in owners}
        previous = CRUtils.get_event_plugin_data(event).owner
        if previous and previous.key in keys:
            return previous.key
        sce_event_data = event.plugin_data.get('sce')
        organiser_slug = getattr(sce_event_data, 'organiser_slug', None)
        for owner in owners:
            if (
                organiser_slug
                and owner.type == 'organizer'
                and owner.slug == organiser_slug
            ):
                return owner.key
        last_key = CRUtils.last_owner_key()
        return last_key if last_key in keys else None

    @classmethod
    def _render_account_panel(
        cls, web_context: CRWebContext, extra: dict[str, Any] | None = None
    ) -> Template:
        # The upload buttons of the window depend on the connection, so the
        # tournaments are drawn again with the panel.
        return HTMXTemplate(
            template_name='/chess_results_account_panel.html',
            context=cls._account_context(web_context) | (extra or {}),
            re_swap='outerHTML',
            re_target='#cr-account-panel',
            trigger_event='cr-account-changed',
            after='settle',
        )

    @get(
        path='/chess-results/account-panel/{event_uniq_id:str}',
        name='chess-results-account-panel',
    )
    async def htmx_chess_results_account_panel(self, request: HTMXRequest) -> Template:
        return self._render_account_panel(CRWebContext(request))

    @get(
        path='/chess-results/sign-in/{event_uniq_id:str}',
        name='chess-results-sign-in',
    )
    async def chess_results_sign_in(self, request: HTMXRequest) -> Redirect:
        web_context = CRWebContext(request)
        return start_sign_in(
            request,
            CRUtils.sign_in_name(web_context.get_admin_event()),
            SCOPE,
            self._return_url(web_context),
        )

    @post(
        path='/chess-results/connect/{event_uniq_id:str}',
        name='chess-results-connect',
    )
    async def htmx_chess_results_connect(
        self,
        request: HTMXRequest,
        data: Annotated[
            dict[str, str],
            Body(media_type=RequestEncodingType.URL_ENCODED),
        ],
    ) -> Template:
        web_context = CRWebContext(request)
        event = web_context.get_admin_event()
        token = HeldSignIns.token(CRUtils.sign_in_name(event))
        if token is None:
            Message.error(request, _('The sign-in has lapsed, please sign in again.'))
            return self._render_account_panel(web_context)
        owner_key = WebContext.form_data_to_str(data, 'owner')
        if CRUtils.owner_locked(event):
            # Its tournaments are on Chess-Results.com under the creator ID
            # of the owner it was connected for: it can only be connected for
            # that owner again.
            locked_owner = CRUtils.get_event_plugin_data(event).owner
            owner_key = locked_owner.key if locked_owner else owner_key
        try:
            owner = next(
                (o for o in CRAccount.owners(token) if o.key == owner_key), None
            )
            if owner is None:
                Message.error(request, _('Choose who this event uploads as.'))
                return self._render_account_panel(web_context)
            CRUtils.store_connection(event, CRAccount.connect(token, owner, event.name))
            CRUtils.set_last_owner_key(owner.key)
            record_waiting(event)
        except AccountSiteUnreachableError:
            Message.error(request, _('Sharly-Chess.com could not be reached.'))
            return self._render_account_panel(web_context)
        except AccountRefusedError as e:
            logger.error('The event could not be connected: %s', e)
            Message.error(request, _('Sharly-Chess.com refused the request.'))
            return self._render_account_panel(web_context)
        self._clear_account_failures(web_context)
        Message.success(
            request,
            _('The tournaments of this event are uploaded as {name}.').format(
                name=CRUtils.get_event_plugin_data(event).owner_name
            ),
        )
        return self._render_account_panel(CRWebContext(request, reload_event=True))

    @post(
        path='/chess-results/disconnect/{event_uniq_id:str}',
        name='chess-results-disconnect',
    )
    async def htmx_chess_results_disconnect(self, request: HTMXRequest) -> Template:
        web_context = CRWebContext(request)
        event = web_context.get_admin_event()
        if not CRUtils.can_connect_linked(event) and not CRUtils.owner_locked(event):
            CRUtils.disconnect(event)
        return self._render_account_panel(CRWebContext(request, reload_event=True))

    @staticmethod
    def _online_tournaments(
        event: Event,
    ) -> list[tuple[Tournament, CRTournamentState]]:
        """The tournaments of the event still on Chess-Results.com, as
        Chess-Results.com says of them now; those found gone are forgotten on
        the way."""
        found = []
        for tournament in event.tournaments:
            if not CRUtils.get_tournament_plugin_data(tournament).tnr:
                continue
            state = CRChecks.check(tournament)
            if CRUtils.get_tournament_plugin_data(tournament).tnr:
                found.append((tournament, state))
        return found

    def _render_change_owner(
        self,
        request: HTMXRequest,
        online: list[tuple[Tournament, CRTournamentState]],
        error: str | None = None,
    ) -> Template:
        web_context = CRWebContext(request, reload_event=True)
        if not online:
            # Nothing is left on Chess-Results.com under the creator ID: who
            # the event uploads as can be chosen again.
            CRUtils.disconnect(web_context.get_admin_event())
            return self._render_account_panel(CRWebContext(request, reload_event=True))
        return self._render_account_panel(
            web_context, {'cr_changing': online, 'cr_change_error': error}
        )

    @get(
        path='/chess-results/change-owner/{event_uniq_id:str}',
        name='chess-results-change-owner',
    )
    async def htmx_chess_results_change_owner(self, request: HTMXRequest) -> Template:
        """Asks Chess-Results.com about the tournaments of the event before
        changing who it uploads as, since they keep the creator ID they were
        created under."""
        event = CRWebContext(request).get_admin_event()
        if CRUtils.can_connect_linked(event):
            return self._render_account_panel(CRWebContext(request))
        return self._render_change_owner(request, self._online_tournaments(event))

    @post(
        path='/chess-results/change-owner/{event_uniq_id:str}',
        name='chess-results-change-owner-confirm',
    )
    async def htmx_chess_results_change_owner_confirm(
        self,
        request: HTMXRequest,
        data: Annotated[
            dict[str, str],
            Body(media_type=RequestEncodingType.URL_ENCODED),
        ],
    ) -> Template:
        """Deletes the tournaments of the event from Chess-Results.com, and
        forgets the finished ones when that was agreed to, before letting who
        the event uploads as be chosen again."""
        event = CRWebContext(request).get_admin_event()
        if CRUtils.can_connect_linked(event):
            return self._render_account_panel(CRWebContext(request))
        keep_finished = WebContext.form_data_to_bool(data, 'keep_finished')
        failed = False
        for tournament, state in self._online_tournaments(event):
            plugin_data = CRUtils.get_tournament_plugin_data(tournament)
            CRBackgroundUploader.remove_scheduled_upload(tournament)
            if state == CRTournamentState.DELETABLE:
                assert plugin_data.tnr and plugin_data.creator_id
                plugin_data.auto_upload = False
                CRUtils.update_tournament_plugin_data(tournament, plugin_data)
                state = delete(plugin_data.tnr, plugin_data.creator_id)
                if state.gone:
                    CRUtils.forget_tournament(tournament)
                    continue
            if state.gone or (state == CRTournamentState.FINISHED and keep_finished):
                CRUtils.forget_tournament(tournament)
                continue
            failed = True
        online = self._online_tournaments(event) if failed else []
        return self._render_change_owner(
            request,
            online,
            _(
                'Some tournaments are still on Chess-Results.com: who this event '
                'uploads as cannot be changed yet.'
            )
            if online
            else None,
        )

    @post(
        path='/chess-results/adopt/{event_uniq_id:str}',
        name='chess-results-adopt',
    )
    async def htmx_chess_results_adopt(
        self,
        request: HTMXRequest,
        data: Annotated[
            dict[str, str],
            Body(media_type=RequestEncodingType.URL_ENCODED),
        ],
    ) -> Template:
        web_context = CRWebContext(request)
        event = web_context.get_admin_event()
        token = HeldSignIns.token(CRUtils.sign_in_name(event))
        if token is None:
            Message.error(request, _('The sign-in has lapsed, please sign in again.'))
            return self._render_account_panel(web_context)
        try:
            owners_by_key = {owner.key: owner for owner in CRAccount.owners(token)}
            owner_by_event = {
                adoption_event.uniq_id: owners_by_key[key]
                for adoption_event in adoption_events(event.uniq_id)
                if (
                    key := WebContext.form_data_to_str(
                        data, f'owner_{adoption_event.uniq_id}'
                    )
                )
                in owners_by_key
            }
            added = adopt(token, owner_by_event, event.uniq_id)
            Message.success(
                request,
                _('{count} tournament(s) added to Sharly-Chess.com.').format(
                    count=added
                ),
            )
        except AccountSiteUnreachableError:
            Message.error(request, _('Sharly-Chess.com could not be reached.'))
        except AccountRefusedError as e:
            logger.error('The tournaments could not be added: %s', e)
            Message.error(request, _('Sharly-Chess.com refused the request.'))
        return self._render_account_panel(CRWebContext(request, reload_event=True))

    @post(
        path='/chess-results/dismiss-adoption/{event_uniq_id:str}',
        name='chess-results-dismiss-adoption',
    )
    async def htmx_chess_results_dismiss_adoption(
        self, request: HTMXRequest
    ) -> Template:
        plugin_data = plugin_manager.plugins_by_id[PLUGIN_NAME].get_plugin_data()
        assert isinstance(plugin_data, ChessResultsConfigPluginData)
        plugin_data.adoption_dismissed = True
        CRUtils.update_config_plugin_data(plugin_data)
        return self._render_account_panel(CRWebContext(request))

    # ---------------------------------------------------------------------------------
    # The tournament on Chess-Results.com
    # ---------------------------------------------------------------------------------

    @get(
        path='/chess-results/delete-tournament-modal/{event_uniq_id:str}/{tournament_id:int}',
        name='chess-results-delete-tournament-modal',
        guards=[ActionGuard(AuthAction.VIEW_TOURNAMENTS_TAB)],
    )
    async def htmx_chess_results_delete_tournament_modal(
        self,
        request: HTMXRequest,
        tournament_id: FromPath[int],
    ) -> Template:
        web_context = CRWebContext(request, tournament_id)
        tournament = web_context.get_tournament()
        tnr = CRUtils.get_tournament_plugin_data(tournament).tnr
        state = CRChecks.check(tournament)
        return HTMXTemplate(
            template_name='/chess_results_delete_tournament_modal.html',
            re_target='#modal-wrapper',
            trigger_event='modal_opened',
            after='settle',
            context=web_context.template_context
            | {
                'cr_tnr': tnr,
                'cr_state': state,
                'cr_forgotten': not CRUtils.get_tournament_plugin_data(tournament).tnr,
            },
        )

    @post(
        path='/chess-results/delete-tournament/{event_uniq_id:str}/{tournament_id:int}',
        name='chess-results-delete-tournament',
        guards=[ActionGuard(AuthAction.VIEW_TOURNAMENTS_TAB)],
    )
    async def htmx_chess_results_delete_tournament(
        self,
        request: HTMXRequest,
        tournament_id: FromPath[int],
    ) -> Template:
        web_context = CRWebContext(request, tournament_id)
        tournament = web_context.get_tournament()
        CRBackgroundUploader.remove_scheduled_upload(tournament)
        plugin_data = CRUtils.get_tournament_plugin_data(tournament)
        tnr = plugin_data.tnr
        if tnr and plugin_data.creator_id:
            plugin_data.auto_upload = False
            CRUtils.update_tournament_plugin_data(tournament, plugin_data)
            state = delete(tnr, plugin_data.creator_id)
            if state.gone:
                CRUtils.forget_tournament(tournament)
                Message.success(
                    request,
                    _(
                        'Tournament {tnr} was deleted from Chess-Results.com: the '
                        'next upload creates a new tournament.'
                    ).format(tnr=tnr),
                )
            elif state == CRTournamentState.FINISHED:
                Message.error(
                    request,
                    _(
                        'Tournament {tnr} is finished: Chess-Results.com no longer '
                        'lets it be deleted.'
                    ).format(tnr=tnr),
                )
            else:
                Message.error(
                    request,
                    _(
                        'Tournament {tnr} could not be deleted from Chess-Results.com: '
                        'try again later, or delete it from its settings page.'
                    ).format(tnr=tnr),
                )
        return TournamentAdminController._admin_event_tournaments_render(
            TournamentAdminWebContext(request)
        )

    @post(
        path='/chess-results/forget-tournament/{event_uniq_id:str}/{tournament_id:int}',
        name='chess-results-forget-tournament',
        guards=[ActionGuard(AuthAction.VIEW_TOURNAMENTS_TAB)],
    )
    async def htmx_chess_results_forget_tournament(
        self,
        request: HTMXRequest,
        tournament_id: FromPath[int],
    ) -> Template:
        web_context = CRWebContext(request, tournament_id)
        tournament = web_context.get_tournament()
        CRBackgroundUploader.remove_scheduled_upload(tournament)
        CRUtils.forget_tournament(tournament)
        Message.success(
            request,
            _(
                'The tournament will be uploaded to Chess-Results.com '
                'as a new tournament.'
            ),
        )
        return TournamentAdminController._admin_event_tournaments_render(
            TournamentAdminWebContext(request)
        )

    @staticmethod
    def _attachable(
        web_context: CRWebContext,
    ) -> list[tuple[CRRecordedTournament, str | None]]:
        """The tournaments of the event's owner that no tournament of the
        event is attached to yet, each with the other event of this computer
        it is already attached to, if any; none when the event is not
        connected or the site cannot be reached.

        One attached elsewhere is still offered, since a restored copy of an
        event is attached to the same tournaments as the event it was copied
        from, but it says so, so that two events are not attached by mistake.
        """
        event = web_context.get_admin_event()
        key = CRUtils.get_event_plugin_data(event).upload_key
        if not key:
            return []
        try:
            recorded = CRAccount.tournaments(key, refresh=True)
        except CRKeyRefusedError:
            CRUtils.key_refused(event)
            return []
        except (AccountSiteUnreachableError, AccountRefusedError) as e:
            logger.info('The tournaments could not be read: %s', e)
            return []
        attached = {
            CRUtils.get_tournament_plugin_data(tournament).tnr
            for tournament in event.tournaments
        }
        elsewhere = CRUtils.events_attached_by_tnr(event.uniq_id)
        return [
            (tournament, elsewhere.get(tournament.tnr))
            for tournament in recorded
            if tournament.tnr not in attached
        ]

    @get(
        path='/chess-results/attach-tournament-modal/{event_uniq_id:str}/{tournament_id:int}',
        name='chess-results-attach-tournament-modal',
        guards=[ActionGuard(AuthAction.VIEW_TOURNAMENTS_TAB)],
    )
    async def htmx_chess_results_attach_tournament_modal(
        self,
        request: HTMXRequest,
        tournament_id: FromPath[int],
    ) -> Template:
        web_context = CRWebContext(request, tournament_id)
        return HTMXTemplate(
            template_name='/chess_results_attach_tournament_modal.html',
            re_target='#modal-wrapper',
            trigger_event='modal_opened',
            after='settle',
            context=web_context.template_context
            | {
                'data': {},
                'errors': {},
                'cr_attachable': self._attachable(web_context),
            },
        )

    @post(
        path='/chess-results/attach-tournament/{event_uniq_id:str}/{tournament_id:int}',
        name='chess-results-attach-tournament',
        guards=[ActionGuard(AuthAction.VIEW_TOURNAMENTS_TAB)],
    )
    async def htmx_chess_results_attach_tournament(
        self,
        request: HTMXRequest,
        tournament_id: FromPath[int],
        data: Annotated[
            dict[str, str],
            Body(media_type=RequestEncodingType.URL_ENCODED),
        ],
    ) -> Template:
        web_context = CRWebContext(request, tournament_id)
        tournament = web_context.get_tournament()
        tnr = (
            WebContext.form_data_to_str(data, 'tnr')
            or WebContext.form_data_to_str(data, 'tnr_choice')
            or ''
        ).strip()
        # The address of the tournament may be pasted: its number is taken.
        if address := re.search(r'tnr(\d+)', tnr, re.IGNORECASE):
            tnr = address.group(1)
        error: str | None = None
        if not tnr.isdigit() or int(tnr) <= 0:
            error = _(
                'The number of the tournament on Chess-Results.com is a whole number.'
            )
        else:
            CRUtils.attach_tournament(tournament, str(int(tnr)))
        if error:
            return HTMXTemplate(
                template_name='/chess_results_attach_tournament_modal.html',
                re_target='#modal-wrapper',
                context=web_context.template_context
                | {
                    'data': data,
                    'errors': {'tnr': error},
                    'cr_attachable': self._attachable(web_context),
                },
            )
        Message.success(
            request,
            _(
                'The tournament is attached to tournament {tnr} on '
                'Chess-Results.com: the next upload updates it.'
            ).format(tnr=int(tnr)),
        )
        return TournamentAdminController._admin_event_tournaments_render(
            TournamentAdminWebContext(request)
        )
