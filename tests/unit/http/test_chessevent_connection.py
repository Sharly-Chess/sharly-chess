"""Who the ChessEvent password of an event is shown to."""

import pytest
from litestar.testing import TestClient

from data.access_levels.access_levels import (
    ChiefArbitrationAccessLevel,
    DeputyChiefArbitrationAccessLevel,
)
from database.sqlite.event.event_database import EventDatabase
from tests.unit.http.access_level_fixtures import PUBLIC_EVENT_ID
from tests.unit.http.test_access_levels import sign_in


@pytest.mark.unit
@pytest.mark.parametrize(
    'access_level, shown',
    [
        (DeputyChiefArbitrationAccessLevel, False),
        (ChiefArbitrationAccessLevel, True),
    ],
)
def test_the_chessevent_password_is_shown_to_those_who_can_change_it(
    http: TestClient, lan: TestClient, events, access_level, shown: bool
):
    with EventDatabase(PUBLIC_EVENT_ID, write=True) as database:
        stored_event = database.load_stored_event()
        stored_event.federation = 'FRA'
        stored_event.enabled_plugins = [*{*stored_event.enabled_plugins, 'chessevent'}]
        stored_event.plugin_data['chessevent'] = {
            'user_id': 'Z00000',
            'password': 'the-chessevent-password',
        }
        database.update_stored_event(stored_event)
    sign_in(http, lan, [access_level])
    modal = lan.get(f'/event-modal/update/{PUBLIC_EVENT_ID}')
    assert 'chessevent_password' in modal.text
    assert ('the-chessevent-password' in modal.text) == shown
