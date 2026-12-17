"""The "School competition" option in the settings of a linked event."""

from collections.abc import Iterator

import pytest
from litestar.testing import TestClient

from database.sqlite.event.event_database import EventDatabase
from plugins.fra_schools import PLUGIN_NAME as FRA_SCHOOLS_PLUGIN_NAME
from plugins.sce import PLUGIN_NAME
from plugins.sce.sce_data import SCEEventPluginData
from tests.test_config import TestUtils

EVENT_ID = 'test-sce-school-competition-form'
LOCKED_FIELD = "getElementById('school-competition-input-container')"


@pytest.fixture
def event() -> Iterator[None]:
    TestUtils.create_event(EVENT_ID)
    yield
    TestUtils.delete_event(EVENT_ID)


def event_form(http: TestClient, school_competition_from_site: bool) -> str:
    with EventDatabase(EVENT_ID, write=True) as database:
        stored_event = database.load_stored_event()
        stored_event.federation = 'FRA'
        stored_event.enabled_plugins = [PLUGIN_NAME, 'ffe', FRA_SCHOOLS_PLUGIN_NAME]
        stored_event.plugin_data[PLUGIN_NAME] = SCEEventPluginData(
            id='SCE-EVT', school_competition_from_site=school_competition_from_site
        ).to_stored_value()
        database.update_stored_event(stored_event)
    response = http.get(
        f'/event-modal/update/{EVENT_ID}', headers={'HX-Request': 'true'}
    )
    assert response.status_code == 200, response.text
    assert 'id="school-competition-input-container"' in response.text
    assert 'id="school-competition-hidden"' in response.text
    return response.text


@pytest.mark.unit
def test_the_option_chosen_on_the_site_is_locked(http: TestClient, event: None):
    assert LOCKED_FIELD in event_form(http, school_competition_from_site=True)


@pytest.mark.unit
def test_the_option_stays_editable_while_the_site_has_none(
    http: TestClient, event: None
):
    assert LOCKED_FIELD not in event_form(http, school_competition_from_site=False)
