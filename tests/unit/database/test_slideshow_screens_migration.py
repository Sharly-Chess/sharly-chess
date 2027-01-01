"""The migration bringing the slideshow screens, forwards and back."""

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

EVENT_ID = 'test-slideshow-screens-migration'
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


def test_the_slideshow_screens_are_removed_backwards(event: str) -> None:
    with EventDatabase(event, write=True) as database:
        slideshow_id, image_id = (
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
                    slideshow_id='sponsors',
                )
            ).id
            for type_ in ('slideshow', 'image')
        )
        menu_id = database.add_stored_menu(
            StoredMenu(id=None, name='Menu', submenu_mode='dropdown')
        )
        for screen_id in (slideshow_id, image_id):
            database.add_stored_menu_item(
                StoredMenuItem(id=None, menu_id=menu_id, screen_id=screen_id)
            )
        database.add_stored_display_controller(
            StoredDisplayController(id=None, name='Hall', screen_id=slideshow_id)
        )
    slideshow = 'SELECT `slideshow_id` FROM `screen` ORDER BY `id`'
    assert query(slideshow) == [('sponsors',), (None,)]

    (manager, *_) = EventDatabase(event).migration_managers
    manager.migrate(BEFORE)
    assert not [
        row[1]
        for row in query('PRAGMA table_info(`screen`)')
        if row[1].startswith('slideshow_')
    ]
    assert query('SELECT `uniq_id` FROM `screen`') == [('image',)]
    assert query('SELECT `screen_id` FROM `menu_item`') == [(image_id,)]
    assert query('SELECT `screen_id` FROM `display_controller`') == [(None,)]

    manager.migrate()
    assert query(slideshow) == [(None,)]
    with EventDatabase(event) as database:
        (stored,) = database.load_stored_screens()
    # An image screen has the sequence of the pages of the PDF documents.
    assert (stored.slideshow_delay, stored.slideshow_random) == (0, False)
    assert (stored.slideshow_background, stored.slideshow_transition) == (
        'blur',
        'slide',
    )
    assert stored.slideshow_columns_transition == 'shift'
    assert stored.slideshow_navigation
    assert query('PRAGMA foreign_key_check') == []
