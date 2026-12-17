"""The "School competition" option of an event linked to Sharly-Chess.com.

The option belongs to the event on the site: the event takes the value chosen
there, and keeps its own while nothing has been chosen.
"""

import contextlib
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from unittest import TestCase
from unittest.mock import MagicMock, patch

import pytest

from data.event import Event
from data.loader import EventLoader
from database.sqlite.event.event_database import EventDatabase
from plugins.fra_schools import PLUGIN_NAME as FRA_SCHOOLS_PLUGIN_NAME
from plugins.fra_schools.fra_schools_database import FRASchoolsDatabase
from plugins.fra_schools.utils import FRASchool, FRASchoolsUtils
from plugins.manager import plugin_manager
from plugins.sce import PLUGIN_NAME
from plugins.sce.sce_admin_controller import SCEAdminController
from plugins.sce.sce_data import SCEEventPluginData, SCETokens
from plugins.sce.sce_session import SCESession
from plugins.sce.utils import SCEUtils
from plugins.utils import Plugin
from tests.test_config import TestUtils
from tests.unit.test_sce_sync_event import _canned_registration

EVENT_ID = 'test-sce-school-competition'

SITE_EVENT: dict[str, Any] = {
    'id': 'SCE-EVT',
    'slug': 'test-event',
    'organizer': {'slug': 'test-org', 'name': 'Test'},
    'status': 'published',
    'city': 'Perpignan',
    'age_categories': [],
    'age_category_base_date': None,
    'age_category_change_month': 9,
    'allow_multiple_tournament_registrations': False,
    'tournaments': [],
}

IMPORTED_EVENT_ID = 'test-sce-school-competition-import'

SITE_TOURNAMENT: dict[str, Any] = {
    'id': 'SCE-T1',
    'name': 'T1',
    'type': 'rapid',
    'number_of_rounds': 5,
    'start_date': '2026-12-20',
    'end_date': '2026-12-20',
    'time_control_trf26': None,
    'round_schedule': [],
    'criteria': None,
    'location': None,
    'check_in_open': False,
    'supplementary_fields': ['FRA_SCHOOL'],
}


@pytest.mark.unit
class SCESchoolCompetitionTestCase(TestCase):
    def setUp(self) -> None:
        TestUtils.create_event(EVENT_ID)
        with EventDatabase(EVENT_ID, write=True) as database:
            stored_event = database.load_stored_event()
            stored_event.plugin_data[PLUGIN_NAME] = SCEEventPluginData(
                id='SCE-EVT'
            ).to_stored_value()
            database.update_stored_event(stored_event)

    def tearDown(self) -> None:
        with contextlib.suppress(KeyError):
            EventLoader.unload_event(EVENT_ID)
        TestUtils.delete_event(EVENT_ID)

    @staticmethod
    def _load_event() -> Event:
        with contextlib.suppress(KeyError):
            EventLoader.unload_event(EVENT_ID)
        return EventLoader().load_event(EVENT_ID)

    def _refresh(self, local_value: bool, **site_values: bool | None) -> None:
        """Refresh the event from the site, then check what has been saved."""
        with EventDatabase(EVENT_ID, write=True) as database:
            stored_event = database.load_stored_event()
            stored_event.plugin_data[FRA_SCHOOLS_PLUGIN_NAME] = {
                'school_competition': local_value
            }
            database.update_stored_event(stored_event)
        event = self._load_event()
        FRASchoolsUtils.add_event_school(event, FRASchool(name='École'), save=False)
        session = SCESession(event)
        session._get_event_data = MagicMock(  # type: ignore[method-assign]
            return_value=SITE_EVENT | site_values
        )
        session.update_event_from_sce_event()
        self.event = self._load_event()

    def _assert_option(self, value: bool, from_site: bool) -> None:
        assert FRASchoolsUtils.is_school_competition(self.event) is value
        plugin_data = SCEUtils.get_event_plugin_data(self.event)
        assert plugin_data.school_competition_from_site is from_site

    def test_the_value_of_the_site_is_taken(self) -> None:
        self._refresh(local_value=True, school_competition=False)
        self._assert_option(False, from_site=True)
        self._refresh(local_value=False, school_competition=True)
        self._assert_option(True, from_site=True)

    def test_the_schools_of_the_event_are_kept(self) -> None:
        self._refresh(local_value=True, school_competition=False)
        schools = FRASchoolsUtils.get_event_plugin_data(self.event).fra_schools
        assert [school.name for school in schools] == ['École']

    def test_the_event_keeps_its_value_while_the_site_has_none(self) -> None:
        self._refresh(local_value=False, school_competition=None)
        self._assert_option(False, from_site=False)

    def test_the_event_keeps_its_value_when_the_site_does_not_send_one(self) -> None:
        self._refresh(local_value=False)
        self._assert_option(False, from_site=False)

    def _import_with_plugin_disabled(
        self, school_label: str = 'École, Perpignan (66000)'
    ) -> None:
        """Import a school event, which enables the French schools plugin."""
        site_event = SITE_EVENT | {
            'name': 'School event',
            'slug': IMPORTED_EVENT_ID,
            'country': 'FR',
            'currency': 'EUR',
            'school_competition': False,
            'tournaments': [
                SITE_TOURNAMENT
                | {
                    'registrations': [
                        _canned_registration('SCE-P1')
                        | {'fra_school': {'code': '0660001A', 'label': school_label}}
                    ]
                }
            ],
        }
        tokens = SCETokens(
            access_token='access',
            refresh_token='refresh',
            expires_at=datetime.now() + timedelta(hours=1),
        )
        plugin = plugin_manager.plugins_by_id[FRA_SCHOOLS_PLUGIN_NAME]

        def enable_missing_plugins(plugin_ids: list[str]) -> list[Plugin]:
            assert plugin.id in plugin_ids
            plugin_manager.register(plugin, plugin.id)
            return [plugin]

        plugin_manager.unregister(plugin, plugin.id)
        try:
            with (
                patch.object(SCESession, '_get_event_data', return_value=site_event),
                patch.object(
                    plugin_manager, 'enable_missing_plugins', enable_missing_plugins
                ),
            ):
                event, enabled_plugins = SCEAdminController._import_event(
                    IMPORTED_EVENT_ID, tokens
                )
        finally:
            if not plugin_manager.is_registered(plugin):
                plugin_manager.register(plugin, plugin.id)
        self.addCleanup(TestUtils.delete_event, event.uniq_id)
        assert enabled_plugins == [plugin]
        with contextlib.suppress(KeyError):
            EventLoader.unload_event(event.uniq_id)
        self.event = EventLoader().load_event(event.uniq_id)

    def test_an_import_enabling_the_plugin_brings_the_schools(self) -> None:
        """The schools database is downloaded once the plugin is enabled: the
        school is taken from the site until it is there."""
        with patch.object(
            FRASchoolsDatabase, 'file_path', return_value=Path('missing.db')
        ):
            self._import_with_plugin_disabled()
        self._assert_option(False, from_site=True)
        [player] = self.event.players
        school = FRASchoolsUtils.get_player_school(player)
        assert school is not None
        assert (school.code, school.name, school.city, school.postal_code) == (
            '0660001A',
            'École',
            'Perpignan',
            '66000',
        )

    def test_a_school_typed_by_the_organiser_is_imported(self) -> None:
        with patch.object(
            FRASchoolsDatabase, 'file_path', return_value=Path('missing.db')
        ):
            self._import_with_plugin_disabled(school_label='École du village')
        [player] = self.event.players
        school = FRASchoolsUtils.get_player_school(player)
        assert school is not None
        assert (school.code, school.name) == ('0660001A', 'École du village')

    def test_the_value_is_stored_while_the_plugin_is_disabled(self) -> None:
        """A linked event is refreshed whether the plugin is enabled or not."""
        plugin = plugin_manager.plugins_by_id[FRA_SCHOOLS_PLUGIN_NAME]
        plugin_manager.unregister(plugin, plugin.id)
        try:
            session = SCESession(self._load_event())
            with patch.object(
                SCESession,
                '_get_event_data',
                return_value=SITE_EVENT | {'school_competition': False},
            ):
                session.update_event_from_sce_event()
        finally:
            plugin_manager.register(plugin, plugin.id)
        self.event = self._load_event()
        self._assert_option(False, from_site=True)
