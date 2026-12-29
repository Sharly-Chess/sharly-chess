"""The migration bringing the PDF screens, forwards and back."""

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

EVENT_ID = 'test-pdf-screens-migration'
BEFORE = 'm129_slider_screens'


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


def test_the_pdf_screens_are_removed_backwards(event: str) -> None:
    with EventDatabase(event, write=True) as database:
        pdf_id, image_id = (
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
                    slider_delay=7,
                    pdf_data=b'%PDF',
                    pdf_name='rules.pdf',
                    pdf_pages='1-2',
                )
            ).id
            for type_ in ('pdf', 'image')
        )
        menu_id = database.add_stored_menu(
            StoredMenu(id=None, name='Menu', submenu_mode='dropdown')
        )
        for screen_id in (pdf_id, image_id):
            database.add_stored_menu_item(
                StoredMenuItem(id=None, menu_id=menu_id, screen_id=screen_id)
            )
        database.add_stored_display_controller(
            StoredDisplayController(id=None, name='Hall', screen_id=pdf_id)
        )
    document = 'SELECT `pdf_data`, `pdf_name`, `pdf_pages` FROM `screen` ORDER BY `id`'
    assert query(document) == [(b'%PDF', 'rules.pdf', '1-2'), (None, None, None)]

    (manager, *_) = EventDatabase(event).migration_managers
    manager.migrate(BEFORE)
    assert not [
        row[1]
        for row in query('PRAGMA table_info(`screen`)')
        if row[1].startswith('pdf_')
    ]
    assert query('SELECT `uniq_id` FROM `screen`') == [('image',)]
    assert query('SELECT `screen_id` FROM `menu_item`') == [(image_id,)]
    assert query('SELECT `screen_id` FROM `display_controller`') == [(None,)]

    manager.migrate()
    assert query(document) == [(None, None, None)]
    assert query('PRAGMA foreign_key_check') == []
