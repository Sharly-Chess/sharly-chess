"""The migration bringing the slider screens, forwards and back."""

import sqlite3
from collections.abc import Iterator

import pytest

from database.sqlite.event.event_database import EventDatabase
from database.sqlite.event.event_store import (
    StoredDisplayController,
    StoredMenu,
    StoredMenuItem,
    StoredScreen,
)
from tests.test_config import TestUtils

EVENT_ID = 'test-slider-screens-migration'
BEFORE = 'm128_menu_timer'


@pytest.fixture
def event() -> Iterator[str]:
    TestUtils.create_event(EVENT_ID)
    yield EVENT_ID
    TestUtils.delete_event(EVENT_ID)


def query(statement: str) -> list[tuple]:
    connection = sqlite3.connect(EventDatabase(EVENT_ID).file)
    try:
        return connection.execute(statement).fetchall()
    finally:
        connection.close()


def test_the_slider_screens_are_removed_backwards(event: str) -> None:
    with EventDatabase(event, write=True) as database:
        slider_id, image_id = (
            database.add_stored_screen(
                StoredScreen(
                    id=None,
                    uniq_id=type_,
                    type=type_,
                    public=True,
                    name=None,
                    columns=None,
                    font_size=None,
                    menu_text=None,
                    timer_id=None,
                    slider_id='sponsors',
                )
            ).id
            for type_ in ('slider', 'image')
        )
        menu_id = database.add_stored_menu(
            StoredMenu(id=None, name='Menu', submenu_mode='dropdown')
        )
        for screen_id in (slider_id, image_id):
            database.add_stored_menu_item(
                StoredMenuItem(id=None, menu_id=menu_id, screen_id=screen_id)
            )
        database.add_stored_display_controller(
            StoredDisplayController(id=None, name='Hall', screen_id=slider_id)
        )
    slider = 'SELECT `slider_id` FROM `screen` ORDER BY `id`'
    assert query(slider) == [('sponsors',), (None,)]

    (manager, *_) = EventDatabase(event).migration_managers
    manager.migrate(BEFORE)
    assert not [
        row[1]
        for row in query('PRAGMA table_info(`screen`)')
        if row[1].startswith('slider_')
    ]
    assert query('SELECT `uniq_id` FROM `screen`') == [('image',)]
    assert query('SELECT `screen_id` FROM `menu_item`') == [(image_id,)]
    assert query('SELECT `screen_id` FROM `display_controller`') == [(None,)]

    manager.migrate()
    assert query(slider) == [(None,)]
    with EventDatabase(event) as database:
        (stored,) = database.load_stored_screens()
    assert (stored.slider_delay, stored.slider_random) == (15, False)
    assert (stored.slider_background, stored.slider_transition) == ('color', 'fade')
    assert query('PRAGMA foreign_key_check') == []
