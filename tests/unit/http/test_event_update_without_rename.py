"""The event form saved by someone who may update the event but not
rename it."""

from html.parser import HTMLParser
from urllib.parse import urlencode

import pytest
from litestar.testing import TestClient

from data.access_levels.access_levels import ChiefArbitrationAccessLevel
from database.sqlite.event.event_database import EventDatabase
from tests.unit.http.access_level_fixtures import PUBLIC_EVENT_ID
from tests.unit.http.test_access_levels import sign_in


class FormFields(HTMLParser):
    """The fields a browser would send with the form."""

    def __init__(self) -> None:
        super().__init__()
        self.fields: list[tuple[str, str]] = []
        self._select: str | None = None
        self._textarea: list[str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        name = attributes.get('name')
        if 'disabled' in attributes:
            return
        if tag == 'input' and name:
            input_type = attributes.get('type') or 'text'
            if input_type in ('submit', 'button', 'file'):
                return
            if input_type in ('checkbox', 'radio'):
                if 'checked' in attributes:
                    self.fields.append((name, attributes.get('value') or 'on'))
                return
            self.fields.append((name, attributes.get('value') or ''))
        elif tag == 'select' and name:
            self._select = name
        elif tag == 'option' and self._select and 'selected' in attributes:
            self.fields.append((self._select, attributes.get('value') or ''))
        elif tag == 'textarea' and name:
            self._textarea = [name, '']

    def handle_data(self, data: str) -> None:
        if self._textarea is not None:
            self._textarea[1] += data

    def handle_endtag(self, tag: str) -> None:
        if tag == 'select':
            self._select = None
        elif tag == 'textarea' and self._textarea is not None:
            self.fields.append((self._textarea[0], self._textarea[1]))
            self._textarea = None


@pytest.mark.unit
def test_a_chief_arbiter_saves_the_event_form(
    http: TestClient, lan: TestClient, events
):
    sign_in(http, lan, [ChiefArbitrationAccessLevel])
    modal = lan.get(f'/event-modal/update/{PUBLIC_EVENT_ID}')
    assert modal.status_code == 200
    parser = FormFields()
    parser.feed(modal.text)
    new_name = 'A name the event was never given'
    fields = [(name, value) for name, value in parser.fields if name != 'name']
    fields.append(('name', new_name))

    saved = lan.patch(
        f'/event-update/{PUBLIC_EVENT_ID}',
        content=urlencode(fields),
        headers={'Content-Type': 'application/x-www-form-urlencoded'},
    )

    assert saved.status_code == 200
    # The event keeps its address: the form does not rename it, and saving
    # it used to look for a file named after the new name.
    with EventDatabase(PUBLIC_EVENT_ID) as database:
        assert database.load_stored_event().name == new_name
