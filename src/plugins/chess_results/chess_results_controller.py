from functools import partial, cached_property
from logging import Logger
from typing import Any, Annotated
from urllib.parse import urlencode

from litestar import get, post, patch
from litestar.enums import RequestEncodingType
from litestar.exceptions import NotFoundException
from litestar.params import Body, FromPath, QueryParameter
from litestar.response import Template
from litestar_htmx import HTMXRequest, HTMXTemplate

from common.i18n import _
from common.logger import get_logger
from data.access_levels.actions import AuthAction
from data.event import Event
from data.tournament import Tournament
from plugins.chess_results import PLUGIN_NAME
from plugins.chess_results.chess_results_account import (
    CRAccount,
    CROwner,
    CRRecordedTournament,
)
from plugins.chess_results.chess_results_adoption import (
    AdoptionEvent,
    adopt,
    adoption_events,
)
from plugins.chess_results.chess_results_background_uploader import (
    CRBackgroundUploader,
)
from plugins.chess_results.chess_results_upload_status import (
    AccountRequiredFailureCRUploadStatus,
    OwnerRequiredFailureCRUploadStatus,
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
from web.sharly_chess_account import (
    AccountRefusedError,
    AccountSiteUnreachableError,
    is_signed_in,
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
    def _account_context(
        web_context: CRWebContext, choosing_owner: bool = False
    ) -> dict[str, Any]:
        """What the Chess-Results window says of the account and the owner.

        The owners and the tournaments the account may upload are read from
        the site each time the window opens, so that the owner and creator ID
        of each tournament can be shown beside it.
        """
        event = web_context.get_admin_event()
        event_plugin_data = CRUtils.get_event_plugin_data(event)
        owner = event_plugin_data.owner
        linked_slug = CRUtils.linked_organiser_slug(event)
        signed_in = is_signed_in()
        owners: list[CROwner] = []
        site_error: str | None = None
        adoption_offered: list[AdoptionEvent] = []
        if signed_in:
            config_plugin_data = plugin_manager.plugins_by_id[
                PLUGIN_NAME
            ].get_plugin_data()
            assert isinstance(config_plugin_data, ChessResultsConfigPluginData)
            if not config_plugin_data.adoption_dismissed:
                adoption_offered = adoption_events()
            try:
                owners = CRAccount.owners()
                CRAccount.tournaments(refresh=True)
            except AccountSiteUnreachableError:
                site_error = _('Sharly-Chess.com could not be reached.')
            except AccountRefusedError as e:
                logger.error('The owners could not be read: %s', e)
                signed_in = is_signed_in()
                site_error = _('Sharly-Chess.com refused the request.')

        linked_organiser: CROwner | None = None
        if linked_slug:
            linked_organiser = next(
                (o for o in owners if o.type == 'organizer' and o.slug == linked_slug),
                None,
            )
            if linked_organiser and (
                owner is None or owner.key != linked_organiser.key
            ):
                # The tournaments of an event on Sharly-Chess.com belong to its
                # organiser: the event keeps it, for those of its tournaments
                # that are not on the site.
                event_plugin_data.set_owner(linked_organiser)
                CRUtils.update_event_plugin_data(event, event_plugin_data)
                owner = linked_organiser
        elif owner:
            owner = next((o for o in owners if o.key == owner.key), owner)

        locked = CRUtils.owner_locked(event)
        return web_context.template_context | {
            'cr_signed_in': signed_in,
            'cr_owner': owner,
            'cr_owners': owners,
            'cr_linked_slug': linked_slug,
            'cr_linked_organiser': linked_organiser,
            'cr_owner_locked': locked,
            'cr_suggested_owner_key': ChessResultsController._suggested_owner_key(
                event, owners
            ),
            'cr_choosing_owner': not linked_slug
            and not locked
            and (choosing_owner or owner is None),
            'cr_site_error': site_error,
            'cr_adoption_offered': adoption_offered,
            # Back from Sharly-Chess.com, the Chess-Results window opens again.
            'cr_account_return_url': admin_event_url(web_context.request, event.uniq_id)
            + '?'
            + urlencode(
                {
                    'open_modal': web_context.request.app.route_reverse(
                        'chess-results-upload-modal', event_uniq_id=event.uniq_id
                    )
                }
            ),
        }

    @staticmethod
    def _suggested_owner_key(event: Event, owners: list[CROwner]) -> str | None:
        """The organiser of the event on Sharly-Chess.com when the person is a
        member of it, the last owner chosen otherwise."""
        if not owners:
            return None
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
        if last_key and any(owner.key == last_key for owner in owners):
            return last_key
        return None

    @classmethod
    def _render_account_panel(
        cls, web_context: CRWebContext, choosing_owner: bool = False
    ) -> Template:
        # The upload buttons of the window depend on the owner chosen, so
        # the tournaments are drawn again with the panel.
        return HTMXTemplate(
            template_name='/chess_results_account_panel.html',
            context=cls._account_context(web_context, choosing_owner),
            re_swap='outerHTML',
            re_target='#cr-account-panel',
            trigger_event='cr-account-changed',
            after='settle',
        )

    @get(
        path='/chess-results/account-panel/{event_uniq_id:str}',
        name='chess-results-account-panel',
    )
    async def htmx_chess_results_account_panel(
        self,
        request: HTMXRequest,
        choose: Annotated[bool, QueryParameter(name='choose')] = False,
    ) -> Template:
        return self._render_account_panel(CRWebContext(request), choose)

    @staticmethod
    def _owner_from_form(data: dict[str, str]) -> CROwner | None:
        owner_key = WebContext.form_data_to_str(data, 'owner')
        if not owner_key:
            return None
        for owner in CRAccount.owners():
            if owner.key == owner_key:
                return owner
        return None

    @post(
        path='/chess-results/owner/{event_uniq_id:str}',
        name='chess-results-set-owner',
    )
    async def htmx_chess_results_set_owner(
        self,
        request: HTMXRequest,
        data: Annotated[
            dict[str, str],
            Body(media_type=RequestEncodingType.URL_ENCODED),
        ],
    ) -> Template:
        web_context = CRWebContext(request)
        event = web_context.get_admin_event()
        if CRUtils.linked_organiser_slug(event) or CRUtils.owner_locked(event):
            return self._render_account_panel(web_context)
        try:
            owner = self._owner_from_form(data)
            if owner is None:
                Message.error(
                    request, _('Choose who the tournaments are uploaded for.')
                )
                return self._render_account_panel(web_context, True)
        except AccountSiteUnreachableError:
            Message.error(request, _('Sharly-Chess.com could not be reached.'))
            return self._render_account_panel(web_context, True)
        except AccountRefusedError as e:
            logger.error('The owner could not be set: %s', e)
            Message.error(request, _('Sharly-Chess.com refused the request.'))
            return self._render_account_panel(web_context, True)
        event_plugin_data = CRUtils.get_event_plugin_data(event)
        event_plugin_data.set_owner(owner)
        CRUtils.update_event_plugin_data(event, event_plugin_data)
        CRUtils.set_last_owner_key(owner.key)
        for tournament in web_context.allowed_tournaments:
            plugin_data = CRUtils.get_tournament_plugin_data(tournament)
            if not plugin_data.tnr and plugin_data.upload_failure_id in (
                AccountRequiredFailureCRUploadStatus.static_id(),
                OwnerRequiredFailureCRUploadStatus.static_id(),
            ):
                plugin_data.upload_failure_id = None
                CRUtils.update_tournament_plugin_data(tournament, plugin_data)
        return self._render_account_panel(CRWebContext(request, reload_event=True))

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
        try:
            owners_by_key = {owner.key: owner for owner in CRAccount.owners()}
            owner_by_event = {
                adoption_event.uniq_id: owners_by_key[key]
                for adoption_event in adoption_events()
                if (
                    key := WebContext.form_data_to_str(
                        data, f'owner_{adoption_event.uniq_id}'
                    )
                )
                in owners_by_key
            }
            added = adopt(owner_by_event)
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
        """The tournaments of the account's lists that no tournament of the
        event is attached to yet, each with the other event of this computer
        it is already attached to, if any; none when not signed in or offline.

        One attached elsewhere is still offered, since a restored copy of an
        event is attached to the same tournaments as the event it was copied
        from, but it says so, so that two events are not attached by mistake.
        """
        if not is_signed_in():
            return []
        try:
            recorded = CRAccount.tournaments(refresh=True)
        except (AccountSiteUnreachableError, AccountRefusedError) as e:
            logger.info('The tournaments could not be read: %s', e)
            return []
        event = web_context.get_admin_event()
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
        error: str | None = None
        if not tnr.isdigit() or int(tnr) <= 0:
            error = _(
                'The number of the tournament on Chess-Results.com is a whole number.'
            )
        else:
            try:
                CRUtils.attach_tournament(tournament, str(int(tnr)))
            except AccountRefusedError:
                error = _(
                    'This tournament belongs on Sharly-Chess.com to an owner your '
                    'account may not upload for.'
                )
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
