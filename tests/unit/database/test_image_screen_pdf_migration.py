"""The migration bringing the PDF documents and the backgrounds of the image
screens, forwards and back."""

import sqlite3
from collections.abc import Iterator

import pytest

from database.sqlite.event.event_database import EventDatabase
from database.sqlite.event.event_store import StoredScreen
from tests.test_config import TestUtils

pytestmark = pytest.mark.unit
EVENT_ID = 'test-image-screen-pdf-migration'
BEFORE = 'm129_slideshow_screens'
IMAGE = 'data:image/png;base64,AAAA'
DOCUMENT = 'data:application/pdf;base64,AAAA'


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


def test_the_documents_and_the_backgrounds(event: str) -> None:
    with EventDatabase(event, write=True) as database:
        for uniq_id, type_, image, pages, background in (
            ('blurred', 'image', IMAGE, None, 'blur'),
            ('coloured', 'image', IMAGE, None, 'color'),
            ('document', 'image', DOCUMENT, '1-2', 'images'),
            ('slideshow', 'slideshow', None, None, 'images'),
        ):
            database.add_stored_screen(
                StoredScreen(
                    id=None,
                    uniq_id=uniq_id,
                    type=type_,
                    public=True,
                    name=None,
                    columns=None,
                    font_size=None,
                    menu_text=None,
                    timer_id=None,
                    background_image=image,
                    background_image_name='File',
                    pdf_pages=pages,
                    slideshow_background=background,
                )
            )
    stored = (
        'SELECT `background_image`, `pdf_pages`, `slideshow_background` '
        'FROM `screen` ORDER BY `id`'
    )
    assert query(stored)[2] == (DOCUMENT, '1-2', 'images')

    (manager, *_) = EventDatabase(event).migration_managers
    manager.migrate(BEFORE)
    columns = {row[1] for row in query('PRAGMA table_info(`screen`)')}
    assert not columns & {'pdf_pages', 'background_image_name'}
    assert query(
        'SELECT `background_image`, `background_blurred` FROM `screen` ORDER BY `id`'
    ) == [(IMAGE, 1), (IMAGE, 0), (None, 0), (None, 0)]

    manager.migrate()
    assert query(stored) == [
        (IMAGE, None, 'blur'),
        (IMAGE, None, 'color'),
        (None, None, 'color'),
        (None, None, 'images'),
    ]
    assert query('SELECT DISTINCT `background_image_name` FROM `screen`') == [(None,)]
    # The pages of the documents only change when asked to, by a column.
    assert query(
        'SELECT `slideshow_delay`, `slideshow_transition`, '
        '`slideshow_columns_transition` FROM `screen` ORDER BY `id`'
    ) == [(0, 'slide', 'shift')] * 3 + [(15, 'fade', 'replace')]
