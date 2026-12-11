"""The migration letting the screens show a championship, forwards and back."""

import sqlite3
from collections.abc import Iterator

import pytest

from database.sqlite.event.event_database import EventDatabase
from database.sqlite.event.event_store import (
    StoredDisplayController,
    StoredFamily,
    StoredMenu,
    StoredMenuItem,
)
from tests.test_config import TestUtils

EVENT_ID = 'test-championship-screens-migration'
BEFORE = 'm126_team_fixed_table'


@pytest.fixture
def tournament_id() -> Iterator[int]:
    TestUtils.create_event(EVENT_ID)
    tournament = TestUtils.create_tournament(EVENT_ID, 'Open')
    assert tournament.id is not None
    yield tournament.id
    TestUtils.delete_event(EVENT_ID)


def add_family(
    database: EventDatabase, uniq_id: str, type_: str, **values: object
) -> int:
    stored = database.add_stored_family(
        StoredFamily(
            id=None,
            uniq_id=uniq_id,
            name=None,
            type=type_,
            columns=2,
            font_size=None,
            menu_text='',
            timer_id=None,
            **values,  # type: ignore[arg-type]
        )
    )
    assert stored.id is not None
    return stored.id


def query(statement: str) -> list[tuple]:
    connection = sqlite3.connect(EventDatabase(EVENT_ID).file)
    try:
        return connection.execute(statement).fetchall()
    finally:
        connection.close()


def test_only_the_screens_of_the_championships_are_lost_backwards(
    tournament_id: int,
) -> None:
    with EventDatabase(EVENT_ID, write=True) as database:
        kept = add_family(
            database, 'boards', 'boards', tournament_id=tournament_id, parts=3
        )
        lost = add_family(
            database,
            'circuit',
            'championship-ranking',
            tournament_id=None,
            championship_uniq_id='circuit',
        )
        menu_id = database.add_stored_menu(StoredMenu(id=None, name='Menu'))
        for family_id in (kept, lost):
            database.add_stored_menu_item(
                StoredMenuItem(id=None, menu_id=menu_id, family_id=family_id)
            )
        database.add_stored_display_controller(
            StoredDisplayController(id=None, name='Hall', family_id=lost)
        )

    (manager, *_) = EventDatabase(EVENT_ID).migration_managers
    manager.migrate(BEFORE)
    columns = {row[1]: row for row in query('PRAGMA table_info(`family`)')}
    assert 'championship_uniq_id' not in columns
    assert columns['tournament_id'][3] == 1
    assert query('SELECT `id`, `uniq_id`, `parts`, `columns` FROM `family`') == [
        (kept, 'boards', 3, 2)
    ]
    assert query('SELECT `family_id` FROM `menu_item`') == [(kept,)]
    assert query('SELECT `family_id` FROM `display_controller`') == [(None,)]

    manager.migrate()
    columns = {row[1]: row for row in query('PRAGMA table_info(`family`)')}
    assert 'championship_uniq_id' in columns
    assert columns['tournament_id'][3] == 0
    assert query('SELECT `id`, `tournament_id`, `parts` FROM `family`') == [
        (kept, tournament_id, 3)
    ]
    assert query('PRAGMA foreign_key_check') == []
