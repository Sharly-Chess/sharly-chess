"""What Chess-Results.com says of a tournament, read from its settings page.

Chess-Results.com has no interface to ask about a tournament or delete it, but
the settings page of a tournament, reached with its number and the creator ID
it was created under, tells apart a tournament still ours from one deleted or
whose number was given to someone else's tournament, and holds the button
that deletes it while the tournament can still be changed.
"""

import re
from enum import StrEnum
from html.parser import HTMLParser
from urllib.parse import urljoin

import requests

from common.logger import get_logger

logger = get_logger()

TIMEOUT = 20
DELETE_BUTTON = 'ctl00$P1$cb_delete_db'


class CRTournamentState(StrEnum):
    #: Online, and still open to changes: it can be deleted.
    DELETABLE = 'deletable'
    #: Online, but finished for more than about a week: it can no longer be
    #: changed nor deleted.
    FINISHED = 'finished'
    #: No longer on Chess-Results.com.
    DELETED = 'deleted'
    #: The number now belongs to someone else's tournament, given out again
    #: after ours was deleted.
    TAKEN = 'taken'
    #: Chess-Results.com did not answer, or answered something else.
    UNKNOWN = 'unknown'

    @property
    def gone(self) -> bool:
        return self in (CRTournamentState.DELETED, CRTournamentState.TAKEN)


def settings_url(tnr: str, creator_id: str) -> str:
    from plugins.chess_results.utils import CRUtils

    return (
        'https://chess-results.com/Stammdaten.aspx?art=1&lan=1&tabkey=26'
        f'&key1={tnr}&luser_sec={CRUtils.encrypt(creator_id)}'
        f'&tnr_sec={CRUtils.encrypt(tnr)}'
    )


_DELETE_BUTTON_TAG = re.compile(r'<input[^>]*name="ctl00\$P1\$cb_delete_db"[^>]*>')


def read_state(page: str) -> CRTournamentState:
    """The state of the tournament, from its settings page in English."""
    if 'Record not found' in page:
        return CRTournamentState.DELETED
    if 'do not have the required authorization' in page:
        return CRTournamentState.TAKEN
    button = _DELETE_BUTTON_TAG.search(page)
    if button and 'disabled' not in button.group(0):
        return CRTournamentState.DELETABLE
    if 'can be changed till about 1 week after the tournament end' in page:
        return CRTournamentState.FINISHED
    return CRTournamentState.UNKNOWN


def check(tnr: str, creator_id: str) -> CRTournamentState:
    try:
        response = requests.get(settings_url(tnr, creator_id), timeout=TIMEOUT)
    except requests.RequestException as e:
        logger.info('Tournament %s could not be checked: %s', tnr, e)
        return CRTournamentState.UNKNOWN
    if response.status_code != 200:
        logger.info(
            'Tournament %s could not be checked: HTTP %s', tnr, response.status_code
        )
        return CRTournamentState.UNKNOWN
    return read_state(response.text)


class _SettingsForm(HTMLParser):
    """The fields the settings form sends, the way a browser sends them."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.action = ''
        self.fields: list[tuple[str, str]] = []
        self._select: str | None = None
        self._select_value: str | None = None
        self._first_option: str | None = None
        self._in_option = False
        self._option_value: str | None = None
        self._option_text: list[str] = []
        self._option_selected = False
        self._textarea: str | None = None
        self._textarea_text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = {name: value or '' for name, value in attrs}
        disabled = 'disabled' in a
        match tag:
            case 'form':
                self.action = a.get('action', '')
            case 'input':
                kind = a.get('type', 'text').lower()
                if disabled or not a.get('name'):
                    return
                if kind in ('submit', 'button', 'image', 'file', 'reset'):
                    return
                if kind in ('checkbox', 'radio'):
                    if 'checked' in a:
                        self.fields.append((a['name'], a.get('value', 'on')))
                    return
                self.fields.append((a['name'], a.get('value', '')))
            case 'select':
                self._select = None if disabled else a.get('name')
                self._select_value = None
                self._first_option = None
            case 'option' if self._select is not None:
                self._in_option = True
                self._option_value = dict(attrs).get('value')
                self._option_text = []
                self._option_selected = 'selected' in a
            case 'textarea':
                self._textarea = None if disabled else a.get('name')
                self._textarea_text = []

    def handle_data(self, data: str) -> None:
        if self._in_option:
            self._option_text.append(data)
        if self._textarea is not None:
            self._textarea_text.append(data)

    def handle_endtag(self, tag: str) -> None:
        match tag:
            case 'option' if self._in_option:
                self._in_option = False
                value = (
                    self._option_value
                    if self._option_value is not None
                    else ''.join(self._option_text).strip()
                )
                if self._first_option is None:
                    self._first_option = value
                if self._option_selected:
                    self._select_value = value
            case 'select' if self._select is not None:
                chosen = (
                    self._select_value
                    if self._select_value is not None
                    else self._first_option
                )
                if chosen is not None:
                    self.fields.append((self._select, chosen))
                self._select = None
            case 'textarea' if self._textarea is not None:
                self.fields.append((self._textarea, ''.join(self._textarea_text)))
                self._textarea = None


def delete(tnr: str, creator_id: str) -> CRTournamentState:
    """Deletes the tournament with the button of its settings page, and
    returns what Chess-Results.com says of it afterwards: `DELETED` when the
    deletion went through, the state that prevented it otherwise."""
    url = settings_url(tnr, creator_id)
    try:
        with requests.Session() as session:
            response = session.get(url, timeout=TIMEOUT)
            if response.status_code != 200:
                return CRTournamentState.UNKNOWN
            state = read_state(response.text)
            if state != CRTournamentState.DELETABLE:
                return state
            form = _SettingsForm()
            form.feed(response.text)
            fields = [*form.fields, (DELETE_BUTTON, 'Delete tournament')]
            session.post(
                urljoin(url, form.action),
                files=[(name, (None, value)) for name, value in fields],
                timeout=TIMEOUT,
            )
    except requests.RequestException as e:
        logger.warning('Tournament %s could not be deleted: %s', tnr, e)
        return CRTournamentState.UNKNOWN
    state = check(tnr, creator_id)
    if state == CRTournamentState.DELETED:
        logger.info('Tournament %s deleted from Chess-Results.com.', tnr)
    else:
        logger.warning('Tournament %s still %s after deleting it.', tnr, state)
    return state
