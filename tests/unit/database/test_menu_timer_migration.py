"""The migration giving the menus a timer, forwards and back."""

import sqlite3
from collections.abc import Iterator

import pytest

from database.sqlite.event.event_database import EventDatabase
from database.sqlite.event.event_store import (
    StoredDisplayController,
    StoredMenu,
    StoredMenuItem,
    StoredTimer,
)
from tests.test_config import TestUtils

EVENT_ID = 'test-menu-timer-migration'
BEFORE = 'm127_championship_screens'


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


def test_the_menus_are_kept_without_their_timer_backwards(event: str) -> None:
    with EventDatabase(event, write=True) as database:
        timer_id = database.add_stored_timer(
            StoredTimer(id=None, name='Hall', colors={}, delays={})
        )
        menu_id = database.add_stored_menu(
            StoredMenu(id=None, name='Menu', submenu_mode='dropdown', timer_id=timer_id)
        )
        database.add_stored_menu_item(
            StoredMenuItem(id=None, menu_id=menu_id, screen_type='boards')
        )
        database.add_stored_display_controller(
            StoredDisplayController(id=None, name='Hall', menu_id=menu_id)
        )

    (manager, *_) = EventDatabase(event).migration_managers
    manager.migrate(BEFORE)
    assert 'timer_id' not in {row[1] for row in query('PRAGMA table_info(`menu`)')}
    menus = 'SELECT `id`, `name`, `submenu_mode` FROM `menu`'
    assert query(menus) == [(menu_id, 'Menu', 'dropdown')]

    manager.migrate()
    assert query(menus) == [(menu_id, 'Menu', 'dropdown')]
    assert query('SELECT `timer_id` FROM `menu`') == [(None,)]
    assert query('SELECT `menu_id` FROM `menu_item`') == [(menu_id,)]
    assert query('SELECT `menu_id` FROM `display_controller`') == [(menu_id,)]
    assert query('PRAGMA foreign_key_check') == []
