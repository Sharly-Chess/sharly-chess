from dataclasses import fields
import asyncio
import shutil
from collections import defaultdict
from datetime import date
from logging import Logger
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Annotated, Any, Literal

from litestar import delete, get, patch, post
from litestar.background_tasks import BackgroundTask
from litestar.enums import RequestEncodingType
from litestar.exceptions import ClientException, NotFoundException
from litestar.params import Body, FromPath, FromQuery
from litestar.plugins.htmx import ClientRedirect, HTMXRequest, HTMXTemplate, Reswap
from litestar.response import File, Redirect, Template
from litestar.status_codes import HTTP_200_OK

from common import (
    BASE_DIR,
    check_rgb_str,
    is_http_url,
    is_valid_email,
)
from common.exception import FormError, SharlyChessException
from common.i18n import _, locales
from common.i18n.utils import by
from common.logger import get_logger
from common.network import NetworkMonitor
from common.sharly_chess_config import SharlyChessConfig
from data import journal
from data.access_levels.actions import AuthAction
from data.journal import JournalAction
from data.rating_sequences import DEFAULT_UNRATED_RATING
from utils.enum import PlayerRatingType, RatingPreference
from data.event import Event
from data.input_output import DataSourceManager, OnlineDataSourceManager
from data.input_output.data_source import LocalDataSource, OnlineDataSource
from data.event_metadata import EventMetadata
from data.championship.championship import Championship
from data.championship.championship_loader import (
    ChampionshipArchiveLoader,
    ChampionshipLoader,
)
from data.loader import ArchiveLoader, EventLoader
from data.snapshot import (
    COMMENT_MAX_LENGTH,
    Snapshot,
    SnapshotException,
    SnapshotLoader,
    SnapshotReason,
    delete_archived_snapshots,
    read_stored_event,
)
from data.snapshot_worker import SnapshotScheduler
from data.player_categories import (
    SELECTABLE_JUNIOR_CATEGORIES,
    SELECTABLE_SENIOR_CATEGORIES,
    PlayerCategory,
)
from data.tag import DEFAULT_TAG_COLOR, default_tag_sets
from database.sqlite.config.config_database import ConfigDatabase
from database.sqlite.config.config_store import (
    StoredConfig,
    StoredPlayerCategorySet,
    StoredTag,
)
from database.sqlite.event.event_database import EventDatabase
from database.sqlite.event.event_store import StoredEvent
from database.sqlite.local_source_database import (
    LocalSourceDatabase,
    LocalSourceDatabaseManager,
    OutdatedActionManager,
    OutdatedDelayManager,
)
from database.sqlite.local_source_database.actions import (
    NotifOutdatedAction,
    OutdatedAction,
)
from database.sqlite.local_source_database.delays import (
    DisabledOutdatedDelay,
    OutdatedDelay,
)
from database.sqlite.sqlite_database import SQLiteDatabase
from plugins.manager import plugin_manager
from utils import Utils
from utils.date_time import (
    format_date,
    format_date_range,
    format_datetime,
)
from utils.enum import EventOrigin, EventType, Extension, FormAction
from web.controllers.admin.base_admin_controller import (
    AdminWebContext,
    BaseAdminController,
    nav_count,
)
from web.controllers.base_controller import WebContext
from web.guards import ActionGuard
from web.messages import Message
from web.uploads import discard_upload
from web.session import (
    SessionEventsShowDetails,
    SessionTagsAddOtherActive,
    SessionEventsTags,
    SessionUserAccountId,
    SessionUserAccountPasswordHash,
)
from web.urls import admin_event_url

logger: Logger = get_logger()


def _installed_by_online_version() -> dict[str, LocalDataSource]:
    """The installed copies of the lists that have an online version, by the
    online version's id: the user chooses which of the two the automatic
    lookups try first."""
    return {
        data_source.online_version_type.static_id(): data_source
        for data_source in DataSourceManager().listed_objects()
        if isinstance(data_source, LocalDataSource)
        and data_source.online_version_type is not None
    }


class IndexAdminController(BaseAdminController):
    @classmethod
    def admin_shell_context(
        cls,
        web_context: AdminWebContext,
        template_context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Build the full admin-shell context (sidebar nav_tabs, logo, etc.).
        Reused by other controllers that render inside the admin shell."""
        sorted_archives = ArchiveLoader.get_sorted_archives()
        public_only: bool = not web_context.client.can_view_private_events
        events_metadata = EventLoader.get_events_metadata(public_only=public_only)
        if not public_only:
            # Events whose file exists but could not be opened (locked, file sync…)
            # are listed as not accessible rather than silently disappearing.
            events_metadata = (
                events_metadata + EventLoader.inaccessible_events_metadata()
            )
        passed_events = EventLoader.select_events_metadata(events_metadata, 'passed')
        current_events = EventLoader.select_events_metadata(events_metadata, 'current')
        coming_events = EventLoader.select_events_metadata(events_metadata, 'coming')
        lan_events = [
            event
            for event in current_events + coming_events
            if event.are_all_plugins_enabled
        ]
        # The tag filter narrows the event lists only: the home page is a
        # landing page and carries no filter control. Tags deleted since the
        # filter was set are dropped from it.
        all_tags = SharlyChessConfig().tags
        tag_filter = SessionEventsTags(web_context.request).get() & {
            tag.id for tag in all_tags
        }
        # Tabs stay enabled on their unfiltered content, otherwise filtering a
        # tab down to nothing would disable it and bounce the user elsewhere.
        has_passed_events = bool(passed_events)
        has_current_events = bool(current_events)
        has_coming_events = bool(coming_events)

        def _tagged(events: list[EventMetadata]) -> list[EventMetadata]:
            """The events carrying every selected tag."""
            return [event for event in events if tag_filter <= set(event.tag_ids)]

        def _tag_counts(events: list[EventMetadata]) -> dict[int, int]:
            """Per tag, how many events would remain were it added to the
            selection — the number shown on its filter badge, and 0 for the
            ones the badge disables."""
            return {
                tag.id: sum(
                    1 for event in events if tag_filter | {tag.id} <= set(event.tag_ids)
                )
                for tag in all_tags
            }

        passed_tag_counts = _tag_counts(passed_events)
        current_tag_counts = _tag_counts(current_events)
        coming_tag_counts = _tag_counts(coming_events)
        if tag_filter:
            passed_events = _tagged(passed_events)
            current_events = _tagged(current_events)
            coming_events = _tagged(coming_events)
        nav_tabs: dict[str, dict[str, Any]] = {
            'home': {
                'title': _('Home'),
                'template': 'index/home_tab.html',
                'icon_class': 'bi-house',
                'disabled': False,
                'events': sorted(lan_events, key=by('name')),
                'experimental_features_warning': True,
            },
        }
        if web_context.client.can_view_passed_events:
            event_submenu: dict[str, dict[str, Any]] = {
                'current_events': {
                    'title': _('Current'),
                    'count': nav_count(len(current_events)),
                    'template': 'index/events_tab.html',
                    'events': current_events,
                    'tag_counts': current_tag_counts,
                    'disabled': not has_current_events,
                    'empty_str': _('No current event carries the selected tags.')
                    if tag_filter
                    else _('No current events.'),
                    'icon_class': 'bi-calendar indented',
                    'page_title': _('Current events'),
                },
                'coming_events': {
                    'title': _('Upcoming'),
                    'count': nav_count(len(coming_events)),
                    'template': 'index/events_tab.html',
                    'events': coming_events,
                    'tag_counts': coming_tag_counts,
                    'disabled': not has_coming_events,
                    'empty_str': _('No upcoming event carries the selected tags.')
                    if tag_filter
                    else _('No upcoming events.'),
                    'icon_class': 'bi-calendar-check indented',
                    'page_title': _('Upcoming events'),
                },
                'passed_events': {
                    'title': _('Passed'),
                    'count': nav_count(len(passed_events)),
                    'template': 'index/events_tab.html',
                    'events': passed_events,
                    'tag_counts': passed_tag_counts,
                    'disabled': not has_passed_events,
                    'empty_str': _('No passed event carries the selected tags.')
                    if tag_filter
                    else _('No passed events.'),
                    'icon_class': 'bi-calendar-minus indented',
                    'page_title': _('Passed events'),
                },
                'archives': {
                    'title': _('Archived'),
                    'count': nav_count(len(sorted_archives)),
                    'template': 'index/archives_tab.html',
                    'archives': sorted_archives,
                    'disabled': not sorted_archives,
                    'empty_str': _('No archived events.'),
                    'icon_class': 'bi-archive indented',
                    'page_title': _('Archived events'),
                },
            }
            create_event_modal_url = (
                web_context.request.app.route_reverse(
                    'admin-event-modal', admin_tab='home', action='create'
                )
                if web_context.client.can_create_events
                else None
            )
            nav_tabs |= {
                'events-group': {
                    'title': _('Events'),
                    'icon_class': 'bi-calendar-event',
                    'disabled': not create_event_modal_url
                    and all(tab['disabled'] for tab in event_submenu.values()),
                    'divider': True,
                    'create_modal_url': create_event_modal_url,
                    'create_label': _('Create an event'),
                    'submenu': event_submenu,
                },
            }
        else:
            nav_tabs |= {
                'home': {
                    'title': _('Events'),
                    'count': nav_count(len(lan_events)),
                    'template': 'index/home_tab.html',
                    'events': lan_events,
                    'disabled': False,
                    'empty_str': _('No events.'),
                    'icon_class': 'bi-house',
                    'page_title': _('Events'),
                    'divider': True,
                },
            }
        if web_context.client.can_manage_events:
            championships = []
            championship_loader = ChampionshipLoader()
            championship_archives = ChampionshipArchiveLoader.get_sorted_archives()
            for championship_id in championship_loader.all_championship_ids():
                try:
                    championships.append(
                        championship_loader.load_championship(championship_id)
                    )
                except Exception as error:
                    logger.warning(
                        'Could not load championship [%s]: %s',
                        championship_id,
                        error,
                    )
            today = date.today()
            coming_championships = [
                item
                for item in championships
                if item.start_date is not None and today < item.start_date
            ]
            passed_championships = [
                item
                for item in championships
                if item.stop_date is not None and item.stop_date < today
            ]
            dated_championship_ids = {
                id(item) for item in coming_championships + passed_championships
            }
            current_championships = [
                item for item in championships if id(item) not in dated_championship_ids
            ]

            def championship_sort_key(item: Championship) -> tuple[date, date, str]:
                return (
                    item.stop_date or date.max,
                    item.start_date or date.min,
                    item.name.casefold(),
                )

            current_championships.sort(key=championship_sort_key)
            coming_championships.sort(key=championship_sort_key)
            passed_championships.sort(
                key=lambda item: (
                    -(item.stop_date or date.min).toordinal(),
                    -(item.start_date or date.min).toordinal(),
                    item.name.casefold(),
                )
            )
            championship_submenu: dict[str, dict[str, Any]] = {
                'championships': {
                    'title': _('Current'),
                    'count': nav_count(len(current_championships)),
                    'template': 'index/championships_tab.html',
                    'championships': current_championships,
                    'disabled': not current_championships,
                    'empty_str': _('No current championships.'),
                    'icon_class': 'bi-calendar indented',
                    'page_title': _('Current championships'),
                },
                'coming_championships': {
                    'title': _('Upcoming'),
                    'count': nav_count(len(coming_championships)),
                    'template': 'index/championships_tab.html',
                    'championships': coming_championships,
                    'disabled': not coming_championships,
                    'empty_str': _('No upcoming championships.'),
                    'icon_class': 'bi-calendar-check indented',
                    'page_title': _('Upcoming championships'),
                },
                'passed_championships': {
                    'title': _('Passed'),
                    'count': nav_count(len(passed_championships)),
                    'template': 'index/championships_tab.html',
                    'championships': passed_championships,
                    'disabled': not passed_championships,
                    'empty_str': _('No passed championships.'),
                    'icon_class': 'bi-calendar-minus indented',
                    'page_title': _('Passed championships'),
                },
                'championship_archives': {
                    'title': _('Archived'),
                    'count': nav_count(len(championship_archives)),
                    'template': 'index/championship_archives_tab.html',
                    'championship_archives': championship_archives,
                    'disabled': not championship_archives,
                    'empty_str': _('No archived championships.'),
                    'icon_class': 'bi-archive indented',
                    'page_title': _('Archived championships'),
                },
            }
            nav_tabs |= {
                'championships-group': {
                    'title': _('Championships'),
                    'icon_class': 'bi-trophy',
                    'disabled': False,
                    'divider': True,
                    'create_modal_url': web_context.request.app.route_reverse(
                        'admin-championship-create-modal'
                    ),
                    'create_label': _('Create a championship'),
                    'submenu': championship_submenu,
                },
            }
        # The grouped entries are navigation containers, not tabs, and a submenu
        # also holds modal entries: the panes and the selected tab are keyed on
        # the leaves that carry a template.
        nav_tab_panes: dict[str, dict[str, Any]] = {
            leaf_id: leaf
            for nav_id, nav_tab in nav_tabs.items()
            for leaf_id, leaf in (nav_tab.get('submenu') or {nav_id: nav_tab}).items()
            if 'template' in leaf
        }
        admin_tab = web_context.admin_tab
        if (not template_context or 'modal' not in template_context) and (
            admin_tab not in nav_tab_panes or nav_tab_panes[admin_tab]['disabled']
        ):
            nav_ids = list(nav_tab_panes)
            start_index = nav_ids.index(admin_tab) if admin_tab in nav_tab_panes else -1
            web_context.admin_tab = next(
                (
                    nav_ids[(start_index + offset) % len(nav_ids)]
                    for offset in range(1, len(nav_ids) + 1)
                    if not nav_tab_panes[
                        nav_ids[(start_index + offset) % len(nav_ids)]
                    ]['disabled']
                ),
                nav_ids[0],
            )

        svg_logo = (BASE_DIR / 'src/web/static/images/sharly-chess-logo.svg').read_text(
            encoding='utf-8'
        )
        request = web_context.request
        return (
            web_context.template_context
            | {
                'messages': Message.messages(request),
                'format_date_range': format_date_range,
                'format_date': format_date,
                'nav_tabs': nav_tabs,
                'nav_tab_panes': nav_tab_panes,
                'svg_logo': svg_logo,
                'all_tags': all_tags,
                'admin_events_tag_filter': tag_filter,
                'show_details': SessionEventsShowDetails(request).get(),
                'plugin_event_create_button_templates': (
                    plugin_manager.hook.create_event_button_template()
                ),
            }
            | (template_context or {})
        )

    @classmethod
    def _admin_render(
        cls,
        web_context: AdminWebContext,
        template_context: dict[str, Any] | None = None,
        keep_modal_open: bool | None = None,
    ) -> Template:
        context = cls.admin_shell_context(web_context, template_context)
        if 'modal' in context:
            return cls._render_modal(
                'admin/modals.html', context, bool(keep_modal_open)
            )
        return HTMXTemplate(template_name='admin/index.html', context=context)

    @get(
        path='/{admin_tab:str}',
        name='admin-tab',
    )
    async def htmx_admin_tab(
        self,
        request: HTMXRequest,
        admin_tab: FromPath[str],
        show_details: FromQuery[bool | None] = None,
        filter_tags: FromQuery[str | None] = None,
    ) -> Template:
        web_context = AdminWebContext(request, admin_tab=admin_tab)

        if show_details is not None:
            SessionEventsShowDetails(request).set(show_details)

        # A ';'-separated list of tag ids; empty clears the filter, absent
        # leaves it untouched.
        if filter_tags is not None:
            SessionEventsTags(request).set(
                {
                    int(value)
                    for value in filter_tags.split(';')
                    if value.strip().isdigit()
                }
            )

        return self._admin_render(web_context=web_context)

    @staticmethod
    def _age_category_sets_form_context(
        data: dict[str, str],
        errors: dict[str, str] | None = None,
        sets_container_state: Literal['hidden', 'list', 'form'] = 'hidden',
    ) -> dict[str, Any]:
        default_data = WebContext.values_dict_to_form_data(
            {
                'category_set_name': '',
                'category_set_categories': [],
                'age_categories': [],
            }
        )
        category_sets = SharlyChessConfig().player_category_sets
        category_options: dict[str, dict[str, str]] = {
            _('Category sets'): {
                category_set.form_key: category_set.name
                for category_set in category_sets
            },
            _('Junior categories'): {
                category.id: category.name for category in SELECTABLE_JUNIOR_CATEGORIES
            },
            _('Senior categories'): {
                category.id: category.name for category in SELECTABLE_SENIOR_CATEGORIES
            },
        }
        return {
            'age_category_sets_container_state': sets_container_state,
            'player_category_options': category_options,
            'player_category_sets': category_sets,
            'errors': errors or {},
            'data': default_data | data,
        }

    @staticmethod
    def _tags_form_context(
        data: dict[str, str],
        errors: dict[str, str] | None = None,
        container_state: Literal['hidden', 'list', 'form'] = 'hidden',
        edited_tag_id: int | None = None,
    ) -> dict[str, Any]:
        """The context of the tags form of the event modal. The tags
        themselves are global to the installation, the form only picks
        which ones the event carries."""
        tags = SharlyChessConfig().tags
        event_counts_by_tag_id: dict[int, int] = defaultdict(int)
        # Counting reopens every event database, so it is only done when the
        # manager panel — the only place showing the counts — is open.
        if container_state != 'hidden':
            for event_metadata in EventLoader.get_events_metadata():
                for tag_id in event_metadata.tag_ids:
                    event_counts_by_tag_id[tag_id] += 1
        default_data = WebContext.values_dict_to_form_data(
            {
                'tag_name': '',
                'tag_color': DEFAULT_TAG_COLOR,
                'tags': [],
            }
        )
        return {
            'tags_container_state': container_state,
            'tag_options': {str(tag.id): tag.name for tag in tags},
            'all_tags': tags,
            # Proposed while the registry is empty, which is the only state
            # the manager offers them in.
            'default_tag_sets': default_tag_sets() if not tags else [],
            'tag_event_counts': event_counts_by_tag_id,
            'edited_tag_id': edited_tag_id,
            'default_tag_color': DEFAULT_TAG_COLOR,
            'errors': errors or {},
            'data': default_data | data,
        }

    @classmethod
    def _prepare_event_modal_data(
        cls,
        action: str,
        request: HTMXRequest,
        admin_event: Event | None,
    ) -> dict[str, Any]:
        if action == 'create':
            name = EventLoader.get(request).get_unused_event_name(_('New event'))
            uniq_id = EventLoader.get(request).get_unused_event_uniq_id(_('event'))
            public = False
            config = SharlyChessConfig()
            allow_multi_tournament_players = True
            check_ratings = True
            federation = config.federation.name if config.federation else ''
            rating_preference = RatingPreference.FIDE.value
            unrated_rating: int | None = None
            event_type = EventType.INDIVIDUAL.value
            location: str | None = None
            age_category_base_date: date | None = None
            age_category_change_month: int = 1
            age_categories: list[str] | None = None
            organiser_name: str | None = None
            organiser_home_page: str | None = None
            organiser_email: str | None = None
            organiser_director: str | None = None
            tag_ids: list[int] = []
            stored_plugin_data: dict[str, dict[str, Any]] = {}
            event_enabled_plugins = [
                plugin
                for plugin in plugin_manager.enabled_plugins
                if plugin.event_is_enabled_by_default
            ]
        else:
            assert admin_event is not None
            stored_event = admin_event.stored_event
            if action == 'update':
                name = stored_event.name
                uniq_id = stored_event.uniq_id
            else:
                loader = EventLoader()
                name = loader.get_unused_event_name(stored_event.name)
                uniq_id = loader.get_unused_event_uniq_id(stored_event.uniq_id)
            public = stored_event.public
            allow_multi_tournament_players = admin_event.allow_multi_tournament_players
            check_ratings = admin_event.check_ratings
            federation = stored_event.federation
            location = stored_event.location
            age_category_base_date = stored_event.age_category_base_date
            age_category_change_month = stored_event.age_category_change_month
            age_categories = stored_event.age_categories
            organiser_name = stored_event.organiser_name
            organiser_home_page = stored_event.organiser_home_page
            organiser_email = stored_event.organiser_email
            organiser_director = stored_event.organiser_director
            tag_ids = stored_event.tag_ids
            rating_preference = admin_event.rating_preference.value
            unrated_rating = stored_event.unrated_rating
            event_type = stored_event.event_type.value
            stored_plugin_data = stored_event.plugin_data
            event_enabled_plugins = admin_event.enabled_plugins

        plugin_form_data: dict[str, str] = {}
        for (
            plugin_id,
            plugin_data_class,
        ) in Event.plugin_data_class_by_plugin_id().items():
            plugin_form_data |= plugin_data_class.from_stored_value(
                stored_plugin_data.get(plugin_id, {})
            ).to_form_data(action=action)
        plugin_form_data |= {
            plugin.form_key: WebContext.value_to_form_data(
                plugin in event_enabled_plugins
            )
            for plugin in plugin_manager.enabled_plugins
        }

        return (
            WebContext.values_dict_to_form_data(
                {
                    'uniq_id': uniq_id,
                    'name': name,
                    'public': public,
                    'allow_multi_tournament_players': allow_multi_tournament_players,
                    'check_ratings': check_ratings,
                    'federation': federation,
                    'event_type': event_type,
                    'rating_preference': rating_preference,
                    'unrated_rating': unrated_rating,
                    'location': location,
                    'organiser_name': organiser_name,
                    'organiser_home_page': organiser_home_page,
                    'organiser_email': organiser_email,
                    'organiser_director': organiser_director,
                    'age_category_base_date': age_category_base_date,
                    'age_category_change_month': age_category_change_month,
                    'age_categories': age_categories,
                    'tags': tag_ids,
                }
            )
            | plugin_form_data
        )

    @classmethod
    def _read_event_form_data(
        cls,
        action: FormAction,
        web_context: WebContext,
        admin_event: Event | None,
        data: dict[str, str] | None = None,
    ) -> tuple[StoredEvent | None, dict[str, str]]:
        if data is None:
            data = {}
        uniq_id: str
        errors: dict[str, str] = {}
        config = SharlyChessConfig()

        name = WebContext.form_data_to_str(data, field := 'name') or ''
        if not name:
            errors[field] = _('Please enter the name of the event.')
        if action == FormAction.UPDATE:
            # The form does not rename the event (that has a form of its
            # own), whoever saves it.
            assert admin_event is not None
            uniq_id = admin_event.uniq_id
        else:
            uniq_id = EventLoader().get_unused_event_uniq_id(
                Utils.name_to_uniq_id(name)
            )
        if action == FormAction.CLONE:
            try:
                WebContext.form_data_to_date(data, field := 'clone_start_date')
            except FormError as e:
                errors[field] = str(e)

        federation = WebContext.form_data_to_str(data, field := 'federation', '') or ''
        if federation not in SharlyChessConfig().federations:
            # should never happen, not translated.
            errors[field] = f'Invalid federation value [{data[field]}].'
            data[field] = ''

        if action == FormAction.CREATE:
            event_type_raw = (
                WebContext.form_data_to_str(
                    data, field := 'event_type', EventType.INDIVIDUAL.value
                )
                or EventType.INDIVIDUAL.value
            )
            try:
                event_type = EventType(event_type_raw)
            except ValueError:
                errors[field] = f'Invalid event type value [{event_type_raw}].'
                event_type = EventType.INDIVIDUAL
        else:
            assert admin_event is not None
            event_type = admin_event.event_type

        public = WebContext.form_data_to_bool(data, 'public')
        location = WebContext.form_data_to_str(data, 'location')
        organiser_name = WebContext.form_data_to_str(data, 'organiser_name')
        organiser_director = WebContext.form_data_to_str(data, 'organiser_director')

        organiser_home_page = WebContext.form_data_to_str(
            data, field := 'organiser_home_page'
        )
        if organiser_home_page and not is_http_url(organiser_home_page):
            errors[field] = _('Please supply a valid URL (e.g. https://my.domain.com).')

        organiser_email = WebContext.form_data_to_str(data, field := 'organiser_email')
        if organiser_email and not is_valid_email(organiser_email):
            errors[field] = _('Please supply a valid email address.')

        rating_preference = WebContext.form_data_to_int(data, 'rating_preference')
        # A field the federation sets is not submitted, and keeps its value
        unrated_rating = (
            admin_event.stored_event.unrated_rating
            if admin_event is not None and 'unrated_rating' not in data
            else WebContext.form_data_to_int(data, field := 'unrated_rating')
        )
        if unrated_rating is not None and not (
            0 <= unrated_rating <= PlayerRatingType.ESTIMATED.max_value
        ):
            errors['unrated_rating'] = _(
                'A rating from 0 to {max} is expected.'
            ).format(max=PlayerRatingType.ESTIMATED.max_value)

        age_categories = WebContext.form_data_to_list_str(data, 'age_categories')
        age_category_base_date: date | None = None
        try:
            age_category_base_date = WebContext.form_data_to_date(
                data, field := 'age_category_base_date'
            )
        except FormError as e:
            errors[field] = str(e)
        age_category_change_month = (
            WebContext.form_data_to_int(data, 'age_category_change_month') or 1
        )
        check_ratings = WebContext.form_data_to_bool(data, 'check_ratings')
        allow_multi_tournament_players = WebContext.form_data_to_bool(
            data, 'allow_multi_tournament_players'
        )

        # Only tags that still exist are kept: a tag deleted while the event
        # referenced it is silently dropped the next time the event is saved.
        known_tag_ids = config.tags_by_id
        tag_ids = [
            tag_id
            for tag_id in (
                int(value)
                for value in WebContext.form_data_to_list_str(data, 'tags')
                if value.isdigit()
            )
            if tag_id in known_tag_ids
        ]

        enabled_plugins = plugin_manager.get_plugins_with_dependencies(
            [
                plugin
                for plugin in plugin_manager.enabled_plugins
                if WebContext.form_data_to_bool(data, plugin.form_key)
                and plugin.supports_event_type(event_type)
            ]
        )

        plugin_manager.hook_for_plugins('validate_event_form_fields', enabled_plugins)(
            action=action, event=admin_event, data=data, errors=errors
        )

        plugin_data: dict[str, dict[str, Any]] = {}
        for (
            plugin_id,
            plugin_data_class,
        ) in Event.plugin_data_class_by_plugin_id().items():
            previous_object = None
            if admin_event is not None:
                previous_object = admin_event.plugin_data.get(plugin_id)

            plugin_data[plugin_id] = plugin_data_class.from_form_data(
                data, action=action, previous_object=previous_object
            ).to_stored_value()

        if errors:
            return None, errors

        stored_event = StoredEvent(
            uniq_id=uniq_id,
            name=name,
            federation=federation,
            event_type=event_type,
            public=bool(public),
            allow_multi_tournament_players=allow_multi_tournament_players,
            check_ratings=check_ratings,
            location=location,
            organiser_name=organiser_name,
            organiser_home_page=organiser_home_page,
            organiser_email=organiser_email,
            organiser_director=organiser_director,
            age_category_base_date=age_category_base_date,
            age_category_change_month=age_category_change_month,
            age_categories=age_categories,
            tag_ids=tag_ids,
            rating_preference=rating_preference,
            unrated_rating=unrated_rating,
            plugin_data=plugin_data,
            enabled_plugins=[plugin.id for plugin in enabled_plugins],
            # Defaults edited in other tabs
            timer_colors=config.timer_colors,  # type: ignore[arg-type]
            timer_delays=config.default_timer_delays,  # type: ignore[arg-type]
            background_color=config.default_background_color,
            message_background_color=config.message_background_color,
            message_color=config.message_color,
        )
        if admin_event:
            # Defaults edited in other tabs
            stored_event.timer_colors = admin_event.stored_event.timer_colors
            stored_event.timer_delays = admin_event.stored_event.timer_delays
            stored_event.background_color = admin_event.stored_event.background_color
            stored_event.message_background_color = admin_event.message_background_color
            stored_event.message_color = admin_event.message_color
            stored_event.message_text = admin_event.message_text
            stored_event.prize_currency = admin_event.stored_event.prize_currency

        return stored_event, errors

    def _event_modal_context(
        self,
        web_context: AdminWebContext,
        action: FormAction,
        data: dict[str, str],
        errors: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        event = web_context.admin_event
        federation_plugin_used = False
        if action == FormAction.UPDATE:
            assert event is not None
            for plugin in event.enabled_plugins:
                if not plugin.federation:
                    continue
                if plugin.used_by_tournaments_count(event):
                    federation_plugin_used = True
                    break
        errors = errors or {}
        event_type_locked = action != FormAction.CREATE
        template_context = {
            'federation_options': self._get_federation_options(),
            'months_options': self._months_options(),
            'modal': 'event',
            'event_uniq_ids': EventLoader.all_event_ids(),
            'plugins': plugin_manager.enabled_plugins,
            'federation_plugin_used': federation_plugin_used,
            'event_type_options': {
                event_type.value: str(event_type) for event_type in EventType
            },
            'event_type_locked': event_type_locked,
            'rating_preference_options': {
                str(preference.value): str(preference)
                for preference in RatingPreference
            },
            'rating_preference_locked': event is not None
            and event.forced_rating_preference is not None,
            'prescribed_rating_rule': event.prescribed_rating_rule if event else None,
            'default_unrated_rating': DEFAULT_UNRATED_RATING,
            'has_multi_tournament_players': event
            and event.has_multi_tournament_players,
            'force_organiser_open': any(
                field in errors
                for field in [
                    'organiser_name',
                    'organiser_home_page',
                    'organiser_email',
                ]
            ),
            'force_categories_open': any(
                field in errors
                for field in [
                    'age_categories',
                    'age_category_base_date',
                    'age_category_change_month',
                ]
            ),
            'action': action,
            'data': data,
            'errors': errors,
        }
        age_categories_context = self._age_category_sets_form_context(data, errors)
        # Chained on the data already completed above, so that neither form's
        # defaults are dropped.
        tags_context = self._tags_form_context(age_categories_context['data'], errors)
        return template_context | age_categories_context | tags_context

    @get(
        path=[
            '/{admin_tab:str}/event-modal/{action:str}',
            '/{admin_tab:str}/event-modal/{action:str}/{event_uniq_id:str}',
            '/event-modal/{action:str}/{event_uniq_id:str}',
        ],
        name='admin-event-modal',
        guards=[ActionGuard(AuthAction.VIEW_EVENT_CONFIG)],
    )
    async def htmx_admin_tab_event_create_modal(
        self,
        request: HTMXRequest,
        action: FromPath[FormAction],
        admin_tab: FromPath[str | None] = None,
    ) -> Template:
        web_context = AdminWebContext(request, admin_tab=admin_tab)
        data = self._prepare_event_modal_data(action, request, web_context.admin_event)
        template_context = self._event_modal_context(web_context, action, data)

        return self._admin_render(
            web_context=web_context,
            template_context=template_context,
        )

    @post(
        path='/{admin_tab:str}/create-event',
        name='admin-tab-create-event',
        guards=[ActionGuard(AuthAction.CREATE_EVENTS)],
    )
    async def htmx_admin_tab_event_create(
        self,
        request: HTMXRequest,
        data: Annotated[
            dict[str, str | list[str]],
            Body(media_type=RequestEncodingType.URL_ENCODED),
        ],
        admin_tab: FromQuery[str],
    ) -> Template | Redirect:
        web_context = AdminWebContext(request, admin_tab=admin_tab)
        flat_data = WebContext.flatten_list_data(data)
        stored_event, errors = self._read_event_form_data(
            FormAction.CREATE, web_context, None, flat_data
        )
        if not stored_event:
            template_context = self._event_modal_context(
                web_context, FormAction.CREATE, flat_data, errors=errors
            )
            return self._admin_render(
                web_context=web_context,
                template_context=template_context,
            )

        uniq_id: str = stored_event.uniq_id
        EventDatabase(uniq_id).create()
        with EventDatabase(uniq_id, write=True) as database:
            database.update_stored_event(stored_event)
            database.set_origin(EventOrigin.CREATED)
            journal.record(uniq_id, JournalAction.EVENT_CREATED)
        DataSourceManager().activate_for_federation(stored_event.federation)
        Message.success(
            request, _('Event [{uniq_id}] has been created.').format(uniq_id=uniq_id)
        )
        return Redirect(admin_event_url(request, event_uniq_id=uniq_id))

    @get(
        path='/{admin_tab:str}/event-modal/delete/{event_uniq_id:str}',
        name='admin-event-delete-modal',
        guards=[ActionGuard(AuthAction.MANAGE_EVENTS)],
    )
    async def htmx_admin_event_delete_modal(
        self, request: HTMXRequest, admin_tab: FromPath[str]
    ) -> Template:
        web_context = AdminWebContext(request, admin_tab=admin_tab)
        referencing_championships = [
            ChampionshipLoader().load_championship(championship_id)
            for championship_id in ChampionshipLoader.championship_ids_referencing(
                web_context.get_admin_event().uniq_id
            )
        ]
        return self._admin_render(
            web_context,
            {
                'modal': 'event-delete',
                'referencing_championships': referencing_championships,
            },
        )

    @delete(
        path='/{admin_tab:str}/event-delete/{event_uniq_id:str}',
        name='admin-event-delete',
        guards=[ActionGuard(AuthAction.MANAGE_EVENTS)],
        status_code=HTTP_200_OK,
    )
    async def htmx_admin_event_delete(
        self, request: HTMXRequest, admin_tab: FromPath[str]
    ) -> Template:
        web_context = AdminWebContext(request, admin_tab=admin_tab)
        event = web_context.get_admin_event()
        try:
            arch = EventDatabase(event.uniq_id).delete()
        except PermissionError as ex:
            raise ClientException(f'Archiving the database failed: {ex}') from ex

        Message.success(
            request,
            _(
                'Event [{uniq_id}] has been deleted, the database has been archived ({arch}).'
            ).format(uniq_id=event.uniq_id, arch=arch),
        )

        return self._admin_render(web_context)

    @post(
        path='/event-clone/{event_uniq_id:str}',
        name='admin-event-clone',
        guards=[ActionGuard(AuthAction.CREATE_EVENTS)],
    )
    async def htmx_admin_event_clone(
        self,
        request: HTMXRequest,
        data: Annotated[
            dict[str, str | list[str]],
            Body(media_type=RequestEncodingType.URL_ENCODED),
        ],
    ) -> Template | ClientRedirect:
        web_context = AdminWebContext(request)
        flat_data = WebContext.flatten_list_data(data)
        event = web_context.get_admin_event()
        stored_event, errors = self._read_event_form_data(
            FormAction.CLONE, web_context, event, flat_data
        )
        if not stored_event:
            template_context = self._event_modal_context(
                web_context, FormAction.CLONE, flat_data, errors=errors
            )
            return self._admin_render(
                web_context=web_context,
                template_context=template_context,
            )
        clone_players = WebContext.form_data_to_bool(flat_data, 'clone_players')
        clone_pairings = WebContext.form_data_to_bool(flat_data, 'clone_pairings')
        start_date = WebContext.form_data_to_date(flat_data, 'clone_start_date')
        uniq_id: str = stored_event.uniq_id
        EventDatabase(event.uniq_id).clone(new_uniq_id=uniq_id)
        with EventDatabase(uniq_id, write=True) as database:
            database.update_stored_event(stored_event)
            if not clone_players:
                database.delete_all_stored_players()
                database.delete_all_stored_teams()
                database.delete_all_stored_team_groups()
                database.delete_all_prohibited_pairing_groups()

            if not (clone_pairings and clone_players):
                database.delete_all_stored_pairings()
                database.delete_all_round_prohibited_pairing_snapshots()
                for tournament in event.tournaments:
                    database.set_tournament_pairing_settings(tournament.id, {})
                    database.set_tournament_published_round(tournament.id, 0)
            stored_event = database.load_stored_event()
            if start_date:
                day_diff = start_date - event.start_date
                for stored_timer in stored_event.stored_timers:
                    for stored_timer_hour in stored_timer.stored_timer_hours:
                        stored_timer_hour.triggered_at += day_diff
                        database.update_stored_timer_hour(stored_timer_hour)
                for stored_tournament in stored_event.stored_tournaments:
                    stored_tournament.start_date += day_diff
                    stored_tournament.stop_date += day_diff
                    stored_tournament.round_datetimes = {
                        round_: datetime_ + day_diff if datetime_ else None
                        for round_, datetime_ in stored_tournament.round_datetimes.items()
                    }
                    database.update_stored_tournament(stored_tournament)
            plugin_manager.hook.on_event_duplicated(event_database=database)
            database.set_origin(EventOrigin.CREATED)
            # The journal tells what was done to the event copied, not to
            # the copy.
            database.delete_all_stored_journal_entries()
            journal.record(
                uniq_id, JournalAction.EVENT_CREATED, data={'copy_of': event.name}
            )

        # Carry the current login into the duplicate: the clone copies the
        # accounts (same ids and password hashes), so a remote organiser stays
        # authenticated on the new event instead of landing there anonymously.
        account = web_context.client.account
        if (
            not account.administrator
            and not account.anonymous
            and account.password_hash
        ):
            new_event = Event(stored_event)
            SessionUserAccountId(request, new_event).set(account.id)
            SessionUserAccountPasswordHash(request, new_event).set(
                account.password_hash
            )

        Message.success(
            request,
            _('Event [{uniq_id}] has been created.').format(uniq_id=uniq_id),
        )
        return ClientRedirect(redirect_to=admin_event_url(request, uniq_id))

    @patch(
        path=[
            '/event-update/{event_uniq_id:str}',
            '/{admin_tab:str}/event-update/{event_uniq_id:str}',
        ],
        name='admin-event-update',
        guards=[ActionGuard(AuthAction.UPDATE_EVENT)],
    )
    async def htmx_admin_event_update(
        self,
        request: HTMXRequest,
        data: Annotated[
            dict[str, str | list[str]],
            Body(media_type=RequestEncodingType.URL_ENCODED),
        ],
        admin_tab: FromPath[str | None],
    ) -> Template:
        web_context = AdminWebContext(request, admin_tab=admin_tab)
        flat_data = WebContext.flatten_list_data(data)
        event = web_context.get_admin_event()
        stored_event, errors = self._read_event_form_data(
            FormAction.UPDATE, web_context, event, flat_data
        )
        if not stored_event:
            template_context = self._event_modal_context(
                web_context, FormAction.UPDATE, flat_data, errors=errors
            )
            return self._admin_render(
                web_context=web_context,
                template_context=template_context,
            )

        uniq_id = stored_event.uniq_id
        changed = any(
            getattr(stored_event, field.name) != getattr(event.stored_event, field.name)
            for field in fields(stored_event)
            if not field.name.startswith('stored_')
            and field.name not in ('plugin_data', 'tag_ids', 'origin', 'origin_date')
        )
        with EventDatabase(uniq_id, write=True) as database:
            database.update_stored_event(stored_event)
            if changed:
                journal.record(uniq_id, JournalAction.EVENT_SETTINGS_CHANGED)

        Message.success(
            request,
            _('Event [{uniq_id}] has been updated.').format(uniq_id=uniq_id),
        )
        return self._render_empty_modal_and_messages(request)

    @patch(
        path='/event-uniq-id-update/{event_uniq_id:str}',
        name='admin-event-uniq-id-update',
        guards=[ActionGuard(AuthAction.RENAME_EVENT)],
    )
    async def htmx_admin_event_uniq_id_update(
        self,
        request: HTMXRequest,
        data: Annotated[
            dict[str, str],
            Body(media_type=RequestEncodingType.URL_ENCODED),
        ],
    ) -> ClientRedirect:
        web_context = AdminWebContext(request)
        event = web_context.get_admin_event()
        new_uniq_id = WebContext.form_data_to_str(data, 'uniq_id')
        if (
            not new_uniq_id
            or not SharlyChessConfig.uniq_id_regex.match(new_uniq_id)
            or (
                new_uniq_id != event.uniq_id
                and new_uniq_id in EventLoader.all_event_ids()
            )
        ):
            # No precise error (validated in JS)
            raise ClientException(f'Invalid event uniq ID [{new_uniq_id}].')
        if new_uniq_id != event.uniq_id:
            try:
                EventDatabase(event.uniq_id).rename(new_uniq_id)
            except PermissionError as ex:
                raise ClientException(f'Renaming the database failed: {ex}.') from ex
            ChampionshipLoader.rename_event_references(event.uniq_id, new_uniq_id)
            Message.success(
                request,
                _(
                    'Event unique ID has been renamed from '
                    '[{old_uniq_id}] to [{new_uniq_id}].'
                ).format(
                    old_uniq_id=event.uniq_id,
                    new_uniq_id=new_uniq_id,
                ),
            )
        return ClientRedirect(redirect_to=admin_event_url(request, new_uniq_id))

    @classmethod
    def _render_age_category_sets_modal(
        cls,
        web_context: AdminWebContext,
        data: dict[str, str],
        errors: dict[str, str] | None = None,
        container_state: Literal['hidden', 'list', 'form'] = 'list',
    ) -> Template:
        """``data`` is the event modal's in-progress form, carried through so
        that Back can restore it."""
        return cls._admin_render(
            web_context=web_context,
            template_context=(
                cls._age_category_sets_form_context(
                    data, errors, sets_container_state=container_state
                )
                | {
                    'modal': 'event-age-category-sets',
                    'event_form_data': data,
                }
            ),
        )

    @post(
        path='/age-category-sets/manager',
        name='age-category-sets-manager',
        guards=[ActionGuard(AuthAction.MANAGE_EVENTS)],
    )
    async def htmx_admin_age_category_sets_manager(
        self,
        request: HTMXRequest,
        data: Annotated[
            dict[str, str | list[str]],
            Body(media_type=RequestEncodingType.URL_ENCODED),
        ],
    ) -> Template:
        """Open the category-set manager, carrying the event modal's form."""
        web_context = AdminWebContext(request)
        return self._render_age_category_sets_modal(
            web_context, WebContext.flatten_list_data(data)
        )

    @post(
        path='/age-category-sets/add-form',
        name='age-category-set-add-form',
        guards=[ActionGuard(AuthAction.MANAGE_EVENTS)],
    )
    async def htmx_admin_age_category_set_add_form(
        self,
        request: HTMXRequest,
        data: Annotated[
            dict[str, str | list[str]],
            Body(media_type=RequestEncodingType.URL_ENCODED),
        ],
    ) -> Template:
        web_context = AdminWebContext(request)
        flat_data = WebContext.flatten_list_data(data) | {
            'category_set_name': '',
            'category_set_categories': '',
        }
        return self._render_age_category_sets_modal(
            web_context, flat_data, container_state='form'
        )

    @post(
        path='/player-category-set/create',
        name='player-category-set-create',
        guards=[ActionGuard(AuthAction.MANAGE_EVENTS)],
    )
    async def htmx_admin_create_player_category_set(
        self,
        request: HTMXRequest,
        data: Annotated[
            dict[str, str | list[str]],
            Body(media_type=RequestEncodingType.URL_ENCODED),
        ],
    ) -> Template:
        web_context = AdminWebContext(request)
        flat_data = WebContext.flatten_list_data(data)
        errors: dict[str, str] = {}
        category_sets = SharlyChessConfig().player_category_sets
        name = (
            WebContext.form_data_to_str(flat_data, field := 'category_set_name') or ''
        )
        if not name:
            errors[field] = _('This field is required.')
        elif name in (category_set.name for category_set in category_sets):
            errors[field] = _('A set with this name already existe.')
        category_ids = WebContext.form_data_to_list_str(
            flat_data, field := 'category_set_categories'
        )
        if not category_ids:
            errors[field] = _('This field is required.')
        for category in category_ids:
            try:
                PlayerCategory.from_id(category)
            except ValueError:
                errors[field] = f'Unknown category [{category}].'
        if errors:
            return self._render_age_category_sets_modal(
                web_context, flat_data, errors, container_state='form'
            )
        with ConfigDatabase(True) as database:
            database.add_stored_player_category_set(
                StoredPlayerCategorySet(id=None, name=name, categories=category_ids)
            )
        SharlyChessConfig().load_and_set_env()
        flat_data |= {'category_set_name': '', 'category_set_categories': ''}
        return self._render_age_category_sets_modal(web_context, flat_data)

    @post(
        # A POST, not a DELETE: see tag-delete.
        path='/player-category-set/delete/{player_category_set_id:int}',
        name='player-category-set-delete',
        guards=[ActionGuard(AuthAction.MANAGE_EVENTS)],
    )
    async def htmx_admin_delete_player_category_set(
        self,
        request: HTMXRequest,
        player_category_set_id: FromPath[int],
        data: Annotated[
            dict[str, str | list[str]],
            Body(media_type=RequestEncodingType.URL_ENCODED),
        ],
    ) -> Template:
        web_context = AdminWebContext(request)
        with ConfigDatabase(True) as database:
            database.delete_stored_player_category_set(player_category_set_id)
        SharlyChessConfig().load_and_set_env()
        return self._render_age_category_sets_modal(
            web_context, WebContext.flatten_list_data(data)
        )

    @classmethod
    def _render_tags_modal(
        cls,
        web_context: AdminWebContext,
        data: dict[str, str],
        errors: dict[str, str] | None = None,
        container_state: Literal['hidden', 'list', 'form'] = 'list',
        edited_tag_id: int | None = None,
    ) -> Template:
        """``data`` is the event modal's in-progress form, carried through so
        that Back can restore it."""
        return cls._admin_render(
            web_context=web_context,
            template_context=(
                cls._tags_form_context(
                    data,
                    errors,
                    container_state=container_state,
                    edited_tag_id=edited_tag_id,
                )
                | {
                    'modal': 'event-tags',
                    'event_form_data': data,
                    'add_other_active': SessionTagsAddOtherActive(
                        web_context.request
                    ).get(),
                }
            ),
        )

    @staticmethod
    def _read_tag_form_data(
        data: dict[str, str], ignore_tag_id: int | None = None
    ) -> tuple[str, str, dict[str, str]]:
        """The name and colour of the tag being created or updated, together
        with the validation errors."""
        errors: dict[str, str] = {}
        name = WebContext.form_data_to_str(data, field := 'tag_name') or ''
        if not name:
            errors[field] = _('This field is required.')
        elif any(
            tag.name.lower() == name.lower() and tag.id != ignore_tag_id
            for tag in SharlyChessConfig().tags
        ):
            errors[field] = _('This name is already used.')
        color = DEFAULT_TAG_COLOR
        try:
            color = check_rgb_str(
                WebContext.form_data_to_str(data, field := 'tag_color')
                or DEFAULT_TAG_COLOR
            )
        except ValueError:
            errors[field] = _('Please choose a valid colour.')
        return name, color, errors

    @post(
        path='/tag/create',
        name='tag-create',
        guards=[ActionGuard(AuthAction.MANAGE_EVENTS)],
    )
    async def htmx_admin_create_tag(
        self,
        request: HTMXRequest,
        data: Annotated[
            dict[str, str | list[str]],
            Body(media_type=RequestEncodingType.URL_ENCODED),
        ],
    ) -> Template:
        web_context = AdminWebContext(request)
        flat_data = WebContext.flatten_list_data(data)
        add_other = WebContext.resolve_add_other(
            flat_data, SessionTagsAddOtherActive(request)
        )
        name, color, errors = self._read_tag_form_data(flat_data)
        if errors:
            return self._render_tags_modal(
                web_context, flat_data, errors, container_state='form'
            )
        with ConfigDatabase(True) as database:
            tag_id = database.add_stored_tag(StoredTag(id=None, name=name, color=color))
        SharlyChessConfig().load_and_set_env()
        # A tag created from an event is meant for that event: select it.
        selected_tag_ids = WebContext.form_data_to_list_str(flat_data, 'tags')
        selected_tag_ids.append(str(tag_id))
        flat_data['tags'] = ';'.join(selected_tag_ids)
        if add_other:
            flat_data |= {'tag_name': '', 'tag_color': DEFAULT_TAG_COLOR}
            return self._render_tags_modal(
                web_context, flat_data, container_state='form'
            )
        return self._render_tags_modal(web_context, flat_data)

    @post(
        path=[
            '/{admin_tab:str}/event-modal-restore/{action:str}',
            '/{admin_tab:str}/event-modal-restore/{action:str}/{event_uniq_id:str}',
            '/event-modal-restore/{action:str}/{event_uniq_id:str}',
        ],
        name='admin-event-modal-restore',
        guards=[ActionGuard(AuthAction.VIEW_EVENT_CONFIG)],
    )
    async def htmx_admin_event_modal_restore(
        self,
        request: HTMXRequest,
        action: FromPath[FormAction],
        data: Annotated[
            dict[str, str | list[str]],
            Body(media_type=RequestEncodingType.URL_ENCODED),
        ],
        admin_tab: FromPath[str | None] = None,
    ) -> Template:
        """Re-open the event modal on the form the tag manager was opened
        from, so leaving to manage tags doesn't discard unsaved edits."""
        web_context = AdminWebContext(request, admin_tab=admin_tab)
        flat_data = WebContext.flatten_list_data(data)
        template_context = self._event_modal_context(web_context, action, flat_data)
        return self._admin_render(
            web_context=web_context, template_context=template_context
        )

    @post(
        path='/tag/manager',
        name='tag-manager',
        guards=[ActionGuard(AuthAction.MANAGE_EVENTS)],
    )
    async def htmx_admin_tag_manager(
        self,
        request: HTMXRequest,
        data: Annotated[
            dict[str, str | list[str]],
            Body(media_type=RequestEncodingType.URL_ENCODED),
        ],
    ) -> Template:
        """Open the tag manager, carrying the event modal's in-progress form."""
        web_context = AdminWebContext(request)
        return self._render_tags_modal(web_context, WebContext.flatten_list_data(data))

    @post(
        path='/tag/add-form',
        name='tag-add-form',
        guards=[ActionGuard(AuthAction.MANAGE_EVENTS)],
    )
    async def htmx_admin_tag_add_form(
        self,
        request: HTMXRequest,
        data: Annotated[
            dict[str, str | list[str]],
            Body(media_type=RequestEncodingType.URL_ENCODED),
        ],
    ) -> Template:
        web_context = AdminWebContext(request)
        flat_data = WebContext.flatten_list_data(data) | {
            'tag_name': '',
            'tag_color': DEFAULT_TAG_COLOR,
        }
        return self._render_tags_modal(web_context, flat_data, container_state='form')

    @post(
        path='/tag/update-form/{tag_id:int}',
        name='tag-update-form',
        guards=[ActionGuard(AuthAction.MANAGE_EVENTS)],
    )
    async def htmx_admin_tag_update_form(
        self,
        request: HTMXRequest,
        tag_id: FromPath[int],
        data: Annotated[
            dict[str, str | list[str]],
            Body(media_type=RequestEncodingType.URL_ENCODED),
        ],
    ) -> Template:
        web_context = AdminWebContext(request)
        tag = SharlyChessConfig().tags_by_id.get(tag_id)
        if tag is None:
            raise NotFoundException(f'Unknown tag [{tag_id}].')
        flat_data = WebContext.flatten_list_data(data) | {
            'tag_name': tag.name,
            'tag_color': tag.color,
        }
        return self._render_tags_modal(
            web_context, flat_data, container_state='form', edited_tag_id=tag_id
        )

    @patch(
        path='/tag/update/{tag_id:int}',
        name='tag-update',
        guards=[ActionGuard(AuthAction.MANAGE_EVENTS)],
    )
    async def htmx_admin_update_tag(
        self,
        request: HTMXRequest,
        tag_id: FromPath[int],
        data: Annotated[
            dict[str, str | list[str]],
            Body(media_type=RequestEncodingType.URL_ENCODED),
        ],
    ) -> Template:
        web_context = AdminWebContext(request)
        if tag_id not in SharlyChessConfig().tags_by_id:
            raise NotFoundException(f'Unknown tag [{tag_id}].')
        flat_data = WebContext.flatten_list_data(data)
        name, color, errors = self._read_tag_form_data(flat_data, ignore_tag_id=tag_id)
        if errors:
            return self._render_tags_modal(
                web_context,
                flat_data,
                errors,
                container_state='form',
                edited_tag_id=tag_id,
            )
        with ConfigDatabase(True) as database:
            database.update_stored_tag(StoredTag(id=tag_id, name=name, color=color))
        SharlyChessConfig().load_and_set_env()
        return self._render_tags_modal(web_context, flat_data)

    @post(
        path='/tag/add-sets',
        name='tag-sets-add',
        guards=[ActionGuard(AuthAction.MANAGE_EVENTS)],
    )
    async def htmx_admin_add_tag_sets(
        self,
        request: HTMXRequest,
        data: Annotated[
            dict[str, str | list[str]],
            Body(media_type=RequestEncodingType.URL_ENCODED),
        ],
    ) -> Template:
        """Take the ready-made sets ticked in the manager. A set is only
        offered on an empty registry, but names are unique, so one already
        in use is left alone rather than refused."""
        web_context = AdminWebContext(request)
        flat_data = WebContext.flatten_list_data(data)
        picked = set(WebContext.form_data_to_list_str(flat_data, 'tag_sets'))
        flat_data.pop('tag_sets', None)
        names = {tag.name for tag in SharlyChessConfig().tags}
        with ConfigDatabase(True) as database:
            for tag_set in default_tag_sets():
                if tag_set.id not in picked:
                    continue
                for tag in tag_set.tags:
                    if tag.name in names:
                        continue
                    names.add(tag.name)
                    database.add_stored_tag(
                        StoredTag(id=None, name=tag.name, color=tag.color)
                    )
        SharlyChessConfig().load_and_set_env()
        return self._render_tags_modal(web_context, flat_data)

    @patch(
        path='/tag/reorder',
        name='tag-reorder',
        guards=[ActionGuard(AuthAction.MANAGE_EVENTS)],
    )
    async def htmx_admin_reorder_tags(
        self,
        request: HTMXRequest,
        data: Annotated[
            dict[str, str | list[str]],
            Body(media_type=RequestEncodingType.URL_ENCODED),
        ],
    ) -> Template:
        """Rank the tags in the dragged order. The rows of the tag manager
        are sent along with the event form they carry, so the ids are read
        out of it and the rest is handed back untouched."""
        web_context = AdminWebContext(request)
        flat_data = WebContext.flatten_list_data(data)
        tag_ids = [
            int(value)
            for value in WebContext.form_data_to_list_str(flat_data, 'tag_ids')
            if value.isdigit()
        ]
        flat_data.pop('tag_ids', None)
        with ConfigDatabase(True) as database:
            database.reorder_stored_tags(tag_ids)
        SharlyChessConfig().load_and_set_env()
        return self._render_tags_modal(web_context, flat_data)

    @post(
        # A POST, not a DELETE: htmx sends DELETE parameters in the URL, and
        # the event form carried by the modal belongs in the body.
        path='/tag/delete/{tag_id:int}',
        name='tag-delete',
        guards=[ActionGuard(AuthAction.MANAGE_EVENTS)],
    )
    async def htmx_admin_delete_tag(
        self,
        request: HTMXRequest,
        tag_id: FromPath[int],
        data: Annotated[
            dict[str, str | list[str]],
            Body(media_type=RequestEncodingType.URL_ENCODED),
        ],
    ) -> Template:
        web_context = AdminWebContext(request)
        with ConfigDatabase(True) as database:
            database.delete_stored_tag(tag_id)
        SharlyChessConfig().load_and_set_env()
        # The events that carried the tag keep the id, which no longer
        # resolves and is therefore ignored (and dropped when next saved).
        flat_data = WebContext.flatten_list_data(data)
        selected_tag_ids = [
            value
            for value in WebContext.form_data_to_list_str(flat_data, 'tags')
            if value != str(tag_id)
        ]
        flat_data['tags'] = ';'.join(selected_tag_ids)
        return self._render_tags_modal(web_context, flat_data)

    @classmethod
    def _enable_missing_plugins(cls, request: HTMXRequest, event_uniq_id: str) -> None:
        with EventDatabase(event_uniq_id) as database:
            stored_event = database.load_stored_event_metadata()
        for plugin in plugin_manager.enable_missing_plugins(
            stored_event.enabled_plugins
        ):
            Message.warning(
                request,
                _('Plugin [{plugin}] was enabled.').format(plugin=plugin.name),
            )

    @post(
        path='/event-import/{admin_tab:str}',
        name='event-import',
        guards=[ActionGuard(AuthAction.MANAGE_EVENTS)],
    )
    async def htmx_event_import(
        self,
        request: HTMXRequest,
        data: Annotated[
            dict[str, Any], Body(media_type=RequestEncodingType.MULTI_PART)
        ],
        admin_tab: FromPath[str],
    ) -> Template | ClientRedirect:
        web_context = AdminWebContext(request, admin_tab)
        normalized_data = await WebContext.normalize_multipart_data(data)
        file_path = WebContext.form_data_to_path(normalized_data, 'file')
        assert file_path is not None
        suffix = '.' + Extension.EVENT_DB
        if file_path.suffix != suffix:
            error_message = _(
                'Invalid file extension [{extension}] (expected: {expected}).'
            ).format(extension=file_path.suffix, expected=suffix)
        elif not SQLiteDatabase(file_path).is_sqlite_file():
            error_message = _(
                'This file is incorrectly formatted, '
                'the extension has most likely been changed.'
            )
        else:
            try:
                event_uniq_id = EventLoader().import_event(file_path)
                discard_upload(file_path)
                self._enable_missing_plugins(request, event_uniq_id)
                Message.success(
                    request,
                    _('Event [{event}] has been imported.').format(event=event_uniq_id),
                )
                return ClientRedirect(admin_event_url(request, event_uniq_id))
            except Exception as error:
                logger.exception(error)
                if isinstance(error, SharlyChessException):
                    message = _(
                        "This event can't be used by the current version of Sharly Chess."
                    )
                else:
                    message = _('An unexpected error occurred.')
                error_message = message + ' ' + _('Consult the logs for more details.')
        Message.error(request, error_message)
        discard_upload(file_path)
        return self._admin_render(web_context)

    @staticmethod
    def _event_is_accessible(event_uniq_id: str) -> bool:
        return (
            EventDatabase.event_database_path(event_uniq_id).is_file()
            and event_uniq_id not in EventLoader.damaged_event_ids()
        )

    def _event_snapshots_modal(
        self, request: HTMXRequest, event_uniq_id: str
    ) -> Template:
        """Renders the snapshots of an event.

        The uniq_id comes from the path rather than from a loaded event: an
        event whose file is damaged cannot be opened, and it is the very one
        whose snapshots are wanted.
        """
        web_context = AdminWebContext(request)
        return HTMXTemplate(
            template_name='admin/modals.html',
            context=(
                web_context.template_context
                | {
                    'modal': 'event-snapshots',
                    'snapshots_event_uniq_id': event_uniq_id,
                    'snapshots': SnapshotLoader.snapshots(event_uniq_id),
                    'snapshot_status': SnapshotScheduler.status(event_uniq_id),
                    'snapshots_enabled': SharlyChessConfig().snapshot_enabled,
                    'event_is_accessible': self._event_is_accessible(event_uniq_id),
                }
            ),
            re_target='#modal-wrapper',
        )

    @get(
        path='/event-snapshots-modal/{event_uniq_id:str}',
        name='event-snapshots-modal',
        guards=[ActionGuard(AuthAction.MANAGE_EVENTS)],
    )
    async def htmx_admin_event_snapshots_modal(
        self, request: HTMXRequest, event_uniq_id: FromPath[str]
    ) -> Template:
        return self._event_snapshots_modal(request, event_uniq_id)

    @get(
        path='/event-snapshot-now-modal/{event_uniq_id:str}',
        name='event-snapshot-now-modal',
        guards=[ActionGuard(AuthAction.MANAGE_EVENTS)],
    )
    async def htmx_admin_event_snapshot_now_modal(
        self, request: HTMXRequest, event_uniq_id: FromPath[str]
    ) -> Template:
        """Asks for the comment of a backup before taking it.

        The panel is reached from a damaged event as well, so the uniq_id
        comes from the path rather than from a loaded event. Rendered as the
        other modals holding a field are, which is what puts the cursor in it
        and makes Enter take the backup.
        """
        web_context = AdminWebContext(request)
        return self._render_modal(
            'admin/modals.html',
            web_context.template_context
            | {
                'modal': 'event-snapshot-now',
                'snapshots_event_uniq_id': event_uniq_id,
                'snapshot_comment_max_length': COMMENT_MAX_LENGTH,
            },
        )

    @post(
        path='/event-snapshot-now/{event_uniq_id:str}',
        name='event-snapshot-now',
        guards=[ActionGuard(AuthAction.MANAGE_EVENTS)],
    )
    async def htmx_admin_event_snapshot_now(
        self,
        request: HTMXRequest,
        data: Annotated[
            dict[str, str],
            Body(media_type=RequestEncodingType.URL_ENCODED),
        ],
        event_uniq_id: FromPath[str],
    ) -> Template:
        # The comment the user wrote in the modal that asked for it, which the
        # backup reads as in place of "Manual": the panel is used to mark the
        # states of a test or of an event being set up, where every manual
        # backup would read alike.
        comment = WebContext.form_data_to_str(data, 'snapshot_comment')
        try:
            snapshot = SnapshotScheduler.snapshot_now(
                event_uniq_id, SnapshotReason.MANUAL, comment=comment
            )
        except SnapshotException as e:
            Message.error(
                request,
                _('The backup of event [{uniq_id}] failed: {error}').format(
                    uniq_id=event_uniq_id, error=e
                ),
            )
        else:
            Message.success(
                request,
                _('Backup of event [{uniq_id}] taken at {time}.').format(
                    uniq_id=event_uniq_id, time=format_datetime(snapshot.taken_at)
                ),
            )
        return self._event_snapshots_modal(request, event_uniq_id)

    @get(
        path='/event-snapshot-restore-modal/{event_uniq_id:str}/{snapshot_name:str}',
        name='event-snapshot-restore-modal',
        guards=[ActionGuard(AuthAction.MANAGE_EVENTS)],
    )
    async def htmx_admin_event_snapshot_restore_modal(
        self,
        request: HTMXRequest,
        event_uniq_id: FromPath[str],
        snapshot_name: FromPath[str],
    ) -> Template:
        """Asks before replacing the event, showing what the snapshot holds."""
        snapshot = SnapshotLoader.snapshot(event_uniq_id, snapshot_name)
        if not snapshot:
            raise NotFoundException(f'Unknown snapshot [{snapshot_name}]')
        web_context = AdminWebContext(request)
        return HTMXTemplate(
            template_name='admin/modals.html',
            context=(
                web_context.template_context
                | {
                    'modal': 'event-snapshot-restore',
                    'snapshots_event_uniq_id': event_uniq_id,
                    'snapshot': snapshot,
                    'event_is_accessible': self._event_is_accessible(event_uniq_id),
                    'restore_warnings': self._restore_warnings(snapshot),
                }
            ),
            re_target='#modal-wrapper',
        )

    @staticmethod
    def _copy_warnings(snapshot: Snapshot) -> list[str]:
        """What the plugins connecting an event have to say about a copy of it,
        which is connected to nothing."""
        stored_event = read_stored_event(snapshot.uniq_id) or snapshot.stored_event
        if stored_event is None:
            return []
        return [
            warning
            for warning in plugin_manager.hook.get_event_copy_warning(
                stored_event=stored_event
            )
            if warning
        ]

    @staticmethod
    def _restore_warnings(snapshot: Snapshot) -> list[str]:
        """What the plugins keeping the event in step with somewhere else have
        to say before it is replaced.

        Asked of the event as it stands, and of the backup when it cannot be
        read: a damaged event is one of the reasons to restore, and what it is
        connected to is still worth a word.
        """
        stored_event = read_stored_event(snapshot.uniq_id) or snapshot.stored_event
        if stored_event is None:
            return []
        return [
            warning
            for warning in plugin_manager.hook.get_event_restore_warning(
                stored_event=stored_event
            )
            if warning
        ]

    @post(
        path='/event-snapshot-restore/{event_uniq_id:str}/{snapshot_name:str}',
        name='event-snapshot-restore',
        guards=[ActionGuard(AuthAction.MANAGE_EVENTS)],
    )
    async def htmx_admin_event_snapshot_restore(
        self,
        request: HTMXRequest,
        event_uniq_id: FromPath[str],
        snapshot_name: FromPath[str],
    ) -> Template | ClientRedirect:
        snapshot = SnapshotLoader.snapshot(event_uniq_id, snapshot_name)
        if not snapshot:
            raise NotFoundException(f'Unknown snapshot [{snapshot_name}]')
        try:
            replaced = snapshot.restore_in_place()
        except SharlyChessException as e:
            Message.error(request, f'{e}')
            return self._event_snapshots_modal(request, event_uniq_id)
        if replaced:
            Message.success(
                request,
                _(
                    'Event [{uniq_id}] has been restored. The state it was in '
                    'has been kept as a snapshot, so this can be undone.'
                ).format(uniq_id=event_uniq_id),
            )
        else:
            Message.success(
                request,
                _('Event [{uniq_id}] has been restored.').format(uniq_id=event_uniq_id),
            )
        return ClientRedirect(admin_event_url(request, event_uniq_id))

    @post(
        path='/event-snapshot-restore-copy/{event_uniq_id:str}/{snapshot_name:str}',
        name='event-snapshot-restore-copy',
        guards=[ActionGuard(AuthAction.CREATE_EVENTS)],
    )
    async def htmx_admin_event_snapshot_restore_copy(
        self,
        request: HTMXRequest,
        event_uniq_id: FromPath[str],
        snapshot_name: FromPath[str],
    ) -> Template | ClientRedirect:
        snapshot = SnapshotLoader.snapshot(event_uniq_id, snapshot_name)
        if not snapshot:
            raise NotFoundException(f'Unknown snapshot [{snapshot_name}]')
        try:
            copy_uniq_id = snapshot.restore_as_copy()
        except SharlyChessException as e:
            Message.error(request, f'{e}')
            return self._event_snapshots_modal(request, event_uniq_id)
        messages = [
            _('The snapshot has been restored as the new event [{uniq_id}].').format(
                uniq_id=copy_uniq_id
            ),
            *self._copy_warnings(snapshot),
        ]
        Message.success(request, messages)
        return ClientRedirect(admin_event_url(request, copy_uniq_id))

    @get(
        path='/{admin_tab:str}/event-damaged-delete-modal/{event_uniq_id:str}',
        name='admin-event-damaged-delete-modal',
        guards=[ActionGuard(AuthAction.MANAGE_EVENTS)],
    )
    async def htmx_admin_event_damaged_delete_modal(
        self,
        request: HTMXRequest,
        admin_tab: FromPath[str],
        event_uniq_id: FromPath[str],
    ) -> Template:
        """Asks before archiving an event whose file cannot be read.

        The event cannot be loaded, so neither this nor the deletion below goes
        through it: an event that will not open is one the user has to be able
        to get rid of.
        """
        web_context = AdminWebContext(request, admin_tab=admin_tab)
        return HTMXTemplate(
            template_name='admin/modals.html',
            context=(
                web_context.template_context
                | {
                    'modal': 'event-damaged-delete',
                    'damaged_event_uniq_id': event_uniq_id,
                    'admin_tab': admin_tab,
                }
            ),
            re_target='#modal-wrapper',
        )

    @delete(
        path='/{admin_tab:str}/event-damaged-delete/{event_uniq_id:str}',
        name='admin-event-damaged-delete',
        guards=[ActionGuard(AuthAction.MANAGE_EVENTS)],
        status_code=HTTP_200_OK,
    )
    async def htmx_admin_event_damaged_delete(
        self,
        request: HTMXRequest,
        admin_tab: FromPath[str],
        event_uniq_id: FromPath[str],
    ) -> Template:
        if not EventDatabase.event_database_path(event_uniq_id).is_file():
            raise NotFoundException(f'Unknown event [{event_uniq_id}]')
        # Built before the deletion: the context resolves the event from the
        # path of the request, which afterwards names a file that is gone.
        web_context = AdminWebContext(request, admin_tab=admin_tab)
        try:
            arch = EventDatabase(event_uniq_id).delete()
        except OSError as ex:
            raise ClientException(f'Archiving the database failed: {ex}') from ex
        Message.success(
            request,
            _(
                'Event [{uniq_id}] has been deleted, the database has been '
                'archived ({arch}).'
            ).format(uniq_id=event_uniq_id, arch=arch),
        )
        return self._admin_render(web_context)

    @get(
        path='/event-export-modal/{event_uniq_id:str}',
        name='event-export-modal',
        guards=[ActionGuard(AuthAction.MANAGE_EVENTS)],
    )
    async def htmx_admin_event_export_modal(self, request: HTMXRequest) -> Template:
        web_context = AdminWebContext(request)
        return HTMXTemplate(
            template_name='admin/modals.html',
            context=(
                web_context.template_context
                | {
                    'modal': 'event-export',
                    'data': WebContext.values_dict_to_form_data(
                        {
                            'include_players': True,
                            'include_private_player_data': False,
                            'include_connection_data': False,
                            'include_journal': True,
                        }
                    ),
                    'errors': {},
                }
            ),
            re_target='#modal-wrapper',
        )

    @get(
        path='/event-export/{event_uniq_id:str}',
        name='admin-event-export',
        guards=[ActionGuard(AuthAction.MANAGE_EVENTS)],
    )
    async def admin_event_export(
        self,
        request: HTMXRequest,
        include_players: FromQuery[str | None] = None,
        include_private_player_data: FromQuery[str | None] = None,
        include_connection_data: FromQuery[str | None] = None,
        include_journal: FromQuery[str | None] = None,
    ) -> File | Template:
        web_context = AdminWebContext(request)
        event = web_context.get_admin_event()
        temp_file = NamedTemporaryFile(
            delete=False,
            mode='wb',
            suffix='.sce',
        )

        with EventDatabase(event.uniq_id, True) as database:
            shutil.copy(database.file.resolve(), temp_file.name)

        with EventDatabase(
            file_path=Path(temp_file.name), write=True, check_dirty_tournaments=False
        ) as tmp_event_database:
            # Tag ids are local to this installation, they would be
            # meaningless (or worse, wrong) anywhere else.
            tmp_event_database.delete_all_tags()
            if include_players != 'on':
                tmp_event_database.delete_all_stored_players()
                tmp_event_database.delete_all_stored_teams()
                tmp_event_database.delete_all_stored_team_groups()
                tmp_event_database.delete_all_prohibited_pairing_groups()
                tmp_event_database.delete_all_stored_pairings()
                # The journal names the players.
                tmp_event_database.delete_all_stored_journal_entries()
            elif include_private_player_data != 'on':
                tmp_event_database.delete_players_personal_data()
            if include_journal != 'on':
                tmp_event_database.delete_all_stored_journal_entries()
            if include_connection_data != 'on':
                plugin_manager.hook.on_event_duplicated(
                    event_database=tmp_event_database
                )
                tmp_event_database.delete_account_passwords()
            # What was deleted is still readable in the file until then.
            tmp_event_database.vacuum_after_commit()

        try:
            return File(
                path=temp_file.name,
                filename=database.file.resolve().name,
                background=BackgroundTask(Path(temp_file.name).unlink, missing_ok=True),
            )
        except Exception as exception:
            logger.exception(
                'Error when exporting event [%s]:\n%s',
                event.name,
                exception,
            )
            Message.error(
                request, _('An error occurred. Consult the logs for more details.')
            )
            return self.render_messages(request)

    @post(
        path='/restore-archive/{archive_name:str}',
        name='admin-restore-archive',
        guards=[ActionGuard(AuthAction.MANAGE_ARCHIVES)],
    )
    async def htmx_admin_restore_archive(
        self,
        request: HTMXRequest,
        archive_name: FromPath[str],
    ) -> Template:
        web_context = AdminWebContext(request, admin_tab='archives')
        archive = ArchiveLoader.get_archive(archive_name)
        if not archive:
            raise NotFoundException(f'Unknown archive [{archive_name}]')
        uniq_id = archive.restore()
        if uniq_id:
            self._enable_missing_plugins(request, uniq_id)
            Message.success(
                request,
                _(
                    'Archive [{archive}] successfully restored (see event [{event}]).'
                ).format(archive=archive.name, event=uniq_id),
            )
        else:
            Message.error(
                request,
                _(
                    'Archive [{archive}] could not be restored, '
                    'consult the logs for more details.'
                ).format(archive=archive.name),
            )
        return self._admin_render(web_context=web_context)

    @delete(
        path='/delete-archive/{archive_name:str}',
        name='admin-delete-archive',
        guards=[ActionGuard(AuthAction.MANAGE_ARCHIVES)],
        status_code=HTTP_200_OK,
    )
    async def htmx_admin_delete_archive(
        self,
        request: HTMXRequest,
        archive_name: FromPath[str],
    ) -> Template:
        web_context = AdminWebContext(request, admin_tab='archives')
        archive = ArchiveLoader.get_archive(archive_name)
        if not archive:
            raise NotFoundException(f'Unknown archive [{archive_name}]')
        archive.file.unlink(missing_ok=True)
        delete_archived_snapshots(archive.name)
        Message.success(
            request,
            _('Archive [{archive}] successfully deleted.').format(archive=archive.name),
        )
        return self._admin_render(web_context=web_context)

    @patch(
        path='/locale-update/{locale:str}',
        name='admin-locale-update',
        guards=[ActionGuard(AuthAction.MANAGE_APPLICATION_SETTINGS)],
    )
    async def htmx_admin_locale_update(
        self, request: HTMXRequest, locale: FromPath[str]
    ) -> Template:
        web_context = AdminWebContext(request)
        sharly_chess_config: SharlyChessConfig = SharlyChessConfig()
        if locale in locales:
            stored_config: StoredConfig = sharly_chess_config.stored_config
            stored_config.locale = locale
            with ConfigDatabase(write=True) as config_database:
                config_database.update_stored_config(sharly_chess_config.stored_config)
            sharly_chess_config.load_and_set_env()
        return self._admin_render(web_context=web_context)

    @get(
        path='/event-backup-status/{event_uniq_id:str}',
        name='admin-event-backup-status',
        guards=[ActionGuard(AuthAction.MANAGE_EVENTS)],
    )
    async def htmx_admin_event_backup_status(
        self, request: HTMXRequest, event_uniq_id: FromPath[str]
    ) -> Template:
        """The warning shown when the backups of an event stop being written.

        Asked for on the `snapshot-failed` event: a failure happens on the
        worker thread, long after the request that caused it, so nothing would
        otherwise say so until the panel is opened to look.
        """
        status = SnapshotScheduler.status(event_uniq_id)
        if not status.is_failing:
            return HTMXTemplate(template_name='/common/empty.html')
        return HTMXTemplate(
            template_name='admin/event/event_backup_status.html',
            context={
                'snapshot_status': status,
                'snapshots_event_uniq_id': event_uniq_id,
            },
        )

    @get(
        path='/database-status-badge',
        name='admin-database-status-badge',
        guards=[ActionGuard(AuthAction.MANAGE_SOURCE_DATABASES)],
    )
    async def htmx_admin_status_badge(
        self,
        request: HTMXRequest,
    ) -> Template:
        source_databases: list[LocalSourceDatabase] = (
            LocalSourceDatabaseManager().active_objects()
        )
        for database in source_databases:
            database.check()
            if database.update_status is not None:
                if database.update_status:
                    Message.success(
                        request,
                        _('Database [{database}] successfully updated.').format(
                            database=database.name
                        ),
                    )
                else:
                    Message.error(
                        request,
                        _('Error when updating database [{database}].').format(
                            database=database.name
                        ),
                    )
                database.__class__.update_status = None

        if any(database.is_updating for database in source_databases):
            template_name = '/admin/common/database/updating_badge.html'
        elif any(database.outdated_warning for database in source_databases):
            template_name = '/admin/common/database/out_of_date_badge.html'
        else:
            template_name = '/admin/common/database/settings_badge.html'
        return HTMXTemplate(
            template_name='/admin/common/database/database_badge_and_messages.html',
            context={
                'badge': template_name,
                'messages': Message.messages(request),
            },
        )

    @staticmethod
    def _database_modal_context() -> dict[str, Any]:
        return {
            'databases': LocalSourceDatabaseManager().active_objects(),
            'inactive_databases': LocalSourceDatabaseManager().inactive_objects(),
            'online_data_sources': OnlineDataSourceManager().active_objects(),
            'inactive_online_data_sources': (
                OnlineDataSourceManager().inactive_objects()
            ),
            'network_connected': NetworkMonitor.connected(),
            'outdate_delay_options': OutdatedDelayManager().options(),
            'outdate_action_options': OutdatedActionManager().options(),
            'installed_by_online_version': _installed_by_online_version(),
            'modal': 'database',
        }

    @get(
        path='/database-modal',
        name='admin-database-modal',
        guards=[ActionGuard(AuthAction.MANAGE_SOURCE_DATABASES)],
    )
    async def htmx_admin_database_modal(self, request: HTMXRequest) -> Template:
        web_context = AdminWebContext(request)
        template_context = self._database_modal_context()
        return self._admin_render(
            web_context=web_context,
            template_context=template_context,
        )

    @patch(
        path='/database-options-update/{database_id:str}',
        name='admin-database-options-update',
        guards=[ActionGuard(AuthAction.MANAGE_SOURCE_DATABASES)],
    )
    async def _database_options_update(
        self,
        request: HTMXRequest,
        data: Annotated[
            dict[str, str],
            Body(media_type=RequestEncodingType.URL_ENCODED),
        ],
        database_id: FromPath[str],
    ) -> Template:
        database = LocalSourceDatabaseManager().get_object(database_id)
        stored_database = database.stored_source_database
        delay: OutdatedDelay = DisabledOutdatedDelay()
        if delay_id := WebContext.form_data_to_str(data, 'outdate_delay'):
            delay = OutdatedDelayManager().get_object(delay_id)
        action: OutdatedAction = NotifOutdatedAction()
        if action_id := WebContext.form_data_to_str(data, 'outdate_action'):
            action = OutdatedActionManager().get_object(action_id)
        stored_database.outdate_delay = delay.id
        stored_database.outdate_action = action.id
        database.update_stored_source_database(stored_database)
        database.check()
        return HTMXTemplate(
            template_name='admin/common/database/database_row.html',
            context=self._database_modal_context() | {'database': database},
        )

    @get(
        path='/database-status/{database_id:str}',
        name='admin-database-status',
        guards=[ActionGuard(AuthAction.MANAGE_SOURCE_DATABASES)],
    )
    async def _database_update_status(self, database_id: FromPath[str]) -> Template:
        database = LocalSourceDatabaseManager().get_object(database_id)
        return HTMXTemplate(
            template_name='/admin/common/database/database_update_buttons.html',
            context={'database': database},
        )

    @post(
        path='/database-update/{database_id:str}',
        name='admin-database-update',
        guards=[ActionGuard(AuthAction.MANAGE_SOURCE_DATABASES)],
    )
    async def _database_update(self, database_id: FromPath[str]) -> Reswap:
        database = LocalSourceDatabaseManager().get_object(database_id)
        database.update(force=True)
        return Reswap(content=None, method='none', status_code=HTTP_200_OK)

    @post(
        path='/databases-update',
        name='admin-databases-update',
        guards=[ActionGuard(AuthAction.MANAGE_SOURCE_DATABASES)],
    )
    async def _databases_update(
        self, database_ids: FromQuery[list[str] | None] = None
    ) -> Reswap:
        """Update every active list in one go (VCL Q136), or the ones
        named."""
        for database in LocalSourceDatabaseManager().objects():
            if database_ids is not None and database.id not in database_ids:
                continue
            if (
                database.is_active
                and not database.is_manual
                and not database.is_updating
            ):
                database.update()
        return Reswap(content=None, method='none', status_code=HTTP_200_OK)

    @post(
        path='/database-install-file/{database_id:str}',
        name='admin-database-install-file',
        guards=[ActionGuard(AuthAction.MANAGE_SOURCE_DATABASES)],
        request_max_body_size=None,
    )
    async def _database_install_file(
        self,
        request: HTMXRequest,
        data: Annotated[
            dict[str, Any], Body(media_type=RequestEncodingType.MULTI_PART)
        ],
        database_id: FromPath[str],
    ) -> Template:
        """Installs a database from a source file the user provides, for
        the lists the application cannot download itself."""
        try:
            database = LocalSourceDatabaseManager().get_object(database_id)
        except KeyError:
            raise NotFoundException(f'Unknown database [{database_id}].') from None
        if database.source_file_accept is None:
            raise NotFoundException(
                f'Database [{database_id}] cannot be installed from a file.'
            )
        normalized_data = await WebContext.normalize_multipart_data(data)
        source_file = WebContext.form_data_to_path(normalized_data, 'file')
        if source_file is None or not database.is_active:
            raise NotFoundException('No file provided.')
        database.update(source_file=source_file)
        return HTMXTemplate(
            template_name='/admin/common/database/database_update_buttons.html',
            context={'database': database},
        )

    @delete(
        path='/database-delete/{database_id:str}',
        name='admin-database-delete',
        guards=[ActionGuard(AuthAction.MANAGE_SOURCE_DATABASES)],
        status_code=HTTP_200_OK,
    )
    async def _database_delete(
        self, request: HTMXRequest, database_id: FromPath[str]
    ) -> Template:
        """Removes a database from the application: the file is deleted and
        the database is no longer offered. A database a plugin needs keeps
        its file deleted only."""
        web_context = AdminWebContext(request)
        try:
            database = LocalSourceDatabaseManager().get_object(database_id)
        except KeyError:
            raise NotFoundException(f'Unknown database [{database_id}].') from None
        if database.is_forced_active:
            database.delete()
        else:
            database.deactivate()
        return self._admin_render(
            web_context=web_context,
            template_context=self._database_modal_context(),
        )

    @post(
        path='/database-activate/{database_id:str}',
        name='admin-database-activate',
        guards=[ActionGuard(AuthAction.MANAGE_SOURCE_DATABASES)],
    )
    async def _database_activate(
        self, request: HTMXRequest, database_id: FromPath[str]
    ) -> Template:
        web_context = AdminWebContext(request)
        try:
            database = LocalSourceDatabaseManager().get_object(database_id)
        except KeyError:
            raise NotFoundException(f'Unknown database [{database_id}].') from None
        await asyncio.to_thread(database.activate)
        return self._admin_render(
            web_context=web_context,
            template_context=self._database_modal_context(),
        )

    @post(
        path='/online-data-source/activate/{data_source_id:str}',
        name='admin-online-data-source-activate',
        guards=[ActionGuard(AuthAction.MANAGE_SOURCE_DATABASES)],
    )
    async def _online_data_source_activate(
        self, request: HTMXRequest, data_source_id: FromPath[str]
    ) -> Template:
        web_context = AdminWebContext(request)
        try:
            data_source = OnlineDataSourceManager().get_object(data_source_id)
        except KeyError:
            raise NotFoundException(
                f'Unknown data source [{data_source_id}].'
            ) from None
        data_source.activate()
        await data_source.reload_connection_status()
        return self._admin_render(
            web_context=web_context,
            template_context=self._database_modal_context(),
        )

    @delete(
        path='/online-data-source/deactivate/{data_source_id:str}',
        name='admin-online-data-source-deactivate',
        guards=[ActionGuard(AuthAction.MANAGE_SOURCE_DATABASES)],
        status_code=HTTP_200_OK,
    )
    async def _online_data_source_deactivate(
        self, request: HTMXRequest, data_source_id: FromPath[str]
    ) -> Template:
        web_context = AdminWebContext(request)
        try:
            data_source = OnlineDataSourceManager().get_object(data_source_id)
        except KeyError:
            raise NotFoundException(
                f'Unknown data source [{data_source_id}].'
            ) from None
        data_source.deactivate()
        return self._admin_render(
            web_context=web_context,
            template_context=self._database_modal_context(),
        )

    @post(
        path='/online-data-source/try-first/{data_source_id:str}',
        name='admin-online-version-try-first',
        guards=[ActionGuard(AuthAction.MANAGE_SOURCE_DATABASES)],
    )
    async def htmx_admin_online_version_try_first(
        self,
        request: HTMXRequest,
        data: Annotated[
            dict[str, str],
            Body(media_type=RequestEncodingType.URL_ENCODED),
        ],
        data_source_id: FromPath[str],
    ) -> Template:
        """Set whether the automatic lookups read a list's online version
        before its installed copy."""
        installed = _installed_by_online_version().get(data_source_id)
        if installed is None:
            raise NotFoundException(f'Unknown data source [{data_source_id}].')
        stored_database = installed.database.stored_source_database
        stored_database.read_online = WebContext.form_data_to_bool(data, 'try_first')
        installed.database.update_stored_source_database(stored_database)
        return self._admin_render(
            web_context=AdminWebContext(request),
            template_context=self._database_modal_context(),
        )

    @post(
        path='/online-data-source/check/{data_source_id:str}',
        name='admin-online-data-source-check',
        guards=[ActionGuard(AuthAction.MANAGE_SOURCE_DATABASES)],
    )
    async def htmx_admin_data_source_check(
        self,
        request: HTMXRequest,
        data_source_id: FromPath[str],
    ) -> Template:
        web_context = AdminWebContext(request)
        try:
            data_source = DataSourceManager().get_object(data_source_id)
        except KeyError:
            data_source = None
        if not isinstance(data_source, OnlineDataSource):
            raise NotFoundException(f'Unknown data source [{data_source_id}].')
        await data_source.reload_connection_status()
        template_context = self._database_modal_context()
        return self._admin_render(
            web_context=web_context,
            template_context=template_context,
        )
