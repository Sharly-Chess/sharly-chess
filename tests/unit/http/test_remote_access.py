"""What the server says to a visitor who arrived through the tunnel.

The tunnel client runs on the machine it exposes, so its requests reach the
server from the loopback address exactly as the local browser's do. Everything
here turns on the one thing that tells them apart — the listener they landed on
— which is why it can be asserted without a browser, a socket or a relay.
"""

import re
from collections.abc import Iterator

import pytest
from litestar.testing import TestClient

from common.sharly_chess_config import SharlyChessConfig
from data.event import Event
from data.loader import EventLoader
from database.sqlite.event.event_database import EventDatabase
from tests.test_config import ScreenType, TestUtils
from tests.unit.http.client import ApiClient
from tests.unit.http.events import EventUnderTest
from web.tunnel import REMOTE_SESSION_MAX_AGE

PRIVATE_EVENT_ID = 'test-remote-access-private'
SCREENS_EVENT_ID = 'test-remote-access-screens'
SCREENS_TOURNAMENT_NAME = 'test-remote-access-screens-tournament'
LIVE_EVENT_ID = 'test-remote-access-live'
LIVE_EVENT = EventUnderTest(LIVE_EVENT_ID, 'test-remote-access-live-tournament')
#: The panel the controls of a screen's layout are shown in.
CONTROLS = 'screen-control-panel'


@pytest.fixture
def private_event() -> Iterator[str]:
    TestUtils.create_event(PRIVATE_EVENT_ID, overrides={'public': False})
    yield PRIVATE_EVENT_ID
    EventLoader.unload_event(PRIVATE_EVENT_ID)
    TestUtils.delete_event(PRIVATE_EVENT_ID)


@pytest.mark.unit
class TestWhoTheVisitorIs:
    def test_the_machine_itself_is_granted_the_administrator_account(
        self, http: TestClient, private_event: str
    ):
        response = http.get(f'/event/{private_event}', follow_redirects=False)

        assert response.status_code == 302
        assert private_event in response.headers['location']

    def test_the_same_request_through_the_tunnel_is_not(
        self, remote: TestClient, private_event: str
    ):
        """Granting the administrator's rights to whoever reaches the loopback
        address is right for the person sitting at the machine and wrong for
        everyone the tunnel carries."""
        response = remote.get(f'/event/{private_event}', follow_redirects=False)

        assert response.status_code == 302
        assert private_event not in response.headers['location']


@pytest.mark.unit
class TestSessionTerms:
    def test_a_session_opened_from_the_internet_is_secure_and_short_lived(
        self, remote: TestClient
    ):
        response = remote.get('/', follow_redirects=False)

        set_cookie = response.headers['set-cookie']

        assert 'Secure' in set_cookie
        assert f'Max-Age={REMOTE_SESSION_MAX_AGE}' in set_cookie

    def test_a_session_opened_on_the_local_network_keeps_its_own_terms(
        self, lan: TestClient
    ):
        response = lan.get('/', follow_redirects=False)

        set_cookie = response.headers['set-cookie']

        assert 'Secure' not in set_cookie
        assert f'Max-Age={REMOTE_SESSION_MAX_AGE}' not in set_cookie


@pytest.mark.unit
class TestInstanceIdentity:
    def test_a_hostname_nothing_is_live_on_says_so(self, remote: TestClient):
        """Answered rather than raised: the control plane reads this, not a
        person, so it must not be turned into a page."""
        response = remote.get(
            '/.well-known/sharly-chess-instance',
            headers={'Host': 'nobody.live.example.com'},
            follow_redirects=False,
        )

        assert response.status_code == 404


@pytest.mark.unit
class TestSignIn:
    """The sign-in is reached by ordinary navigation from the application
    window, so it has to answer with something a browser will follow."""

    def test_signing_in_sends_the_browser_somewhere(self, http: TestClient):
        response = http.get('/remote-access/sign-in', follow_redirects=False)

        assert response.status_code == 302
        assert response.headers['location']

    def test_signing_out_sends_the_browser_somewhere(self, http: TestClient):
        response = http.get('/remote-access/sign-out', follow_redirects=False)

        assert response.status_code == 302
        assert response.headers['location']

    def test_a_code_nobody_is_waiting_for_is_refused_rather_than_honoured(
        self, http: TestClient
    ):
        response = http.get(
            '/remote-access/callback',
            params={'code': 'invented', 'state': 'nobody-is-waiting'},
            follow_redirects=False,
        )

        assert response.status_code == 302


@pytest.mark.unit
class TestCrawlers:
    """What is said to whoever is reading the server rather than using it."""

    def test_crawlers_are_asked_to_leave_the_event_alone(self, http: TestClient):
        response = http.get('/robots.txt')

        assert response.status_code == 200
        assert 'Disallow: /' in response.text

    def test_every_page_says_it_too(self, http: TestClient):
        """A crawler arriving by a link elsewhere has not read the file."""
        response = http.get('/robots.txt')

        assert 'noindex' in response.headers.get('X-Robots-Tag', '')


@pytest.mark.unit
class TestProbes:
    """What a stranger guessing at filenames is answered with.

    Anything reachable from the internet is guessed at continuously. A refusal
    is the right answer; a server error is an invitation to keep going, and it
    fills the log of a laptop that is running a tournament.
    """

    @pytest.mark.parametrize(
        'path',
        ['/config.json', '/.env', '/app.css', '/settings.json', '/static/nothing.json'],
    )
    def test_a_guess_at_a_filename_is_refused_rather_than_failing(
        self, http: TestClient, path: str
    ):
        response = http.get(path, follow_redirects=False)

        assert response.status_code < 500

    def test_a_method_the_server_does_not_answer_is_refused(self, http: TestClient):
        response = http.post('/graphql', follow_redirects=False)

        assert response.status_code < 500


@pytest.fixture
def screens_event() -> Iterator[str]:
    TestUtils.create_event(SCREENS_EVENT_ID)
    TestUtils.create_tournament(
        SCREENS_EVENT_ID, SCREENS_TOURNAMENT_NAME, json_file='test-screens'
    )
    yield SCREENS_EVENT_ID
    EventLoader.unload_event(SCREENS_EVENT_ID)
    TestUtils.delete_event(SCREENS_EVENT_ID)


@pytest.fixture
def experimental() -> Iterator[None]:
    stored_config = SharlyChessConfig().stored_config
    previous = stored_config.experimental
    stored_config.experimental = True
    yield
    stored_config.experimental = previous


@pytest.mark.unit
class TestTheSwitchOnAScreen:
    """Choosing which screens leave the venue, and saying whether they can yet.

    The switch is offered only while the experimental features are on, so both
    answers are worth asserting: the one who never asked for it should not meet
    a half-finished feature in the middle of a tournament.
    """

    def test_the_switch_is_offered_with_the_experimental_features_on(
        self, http: TestClient, screens_event: str, experimental: None
    ):
        response = http.get(f'/screen-modal/create/{screens_event}/boards')

        assert response.status_code == 200
        assert 'name="remote"' in response.text

    def test_a_server_not_on_the_internet_says_so_under_the_switch(
        self, http: TestClient, screens_event: str, experimental: None
    ):
        """The status is a note among the form's fields, the compact one."""
        response = http.get(f'/screen-modal/create/{screens_event}/boards')

        assert 'sc-note sc-note-compact' in response.text
        assert 'Not reachable yet' in response.text

    def test_nothing_is_offered_while_they_are_off(
        self, http: TestClient, screens_event: str
    ):
        response = http.get(f'/screen-modal/create/{screens_event}/boards')

        assert response.status_code == 200
        assert 'name="remote"' not in response.text


def _reload(event_uniq_id: str) -> Event:
    """The event read again, after a request wrote to it."""
    EventLoader.unload_event(event_uniq_id)
    return EventLoader().load_event(event_uniq_id)


@pytest.fixture
def two_screens_on_the_internet(api: ApiClient, screens_event: str) -> list[int]:
    tournament_id = next(iter(_reload(screens_event).tournaments_by_id))
    for name in ('bulk-one', 'bulk-two'):
        TestUtils.create_screen(
            api,
            screens_event,
            name,
            ScreenType.BOARDS,
            {
                'init_set_tournament_ids': [tournament_id],
                'public': True,
                'remote': True,
            },
        )
    event = _reload(screens_event)
    return [screen.id for screen in event.basic_screens_by_id.values() if screen.remote]


@pytest.mark.unit
class TestEditingSeveralScreensAtOnce:
    """The switch among the fields a multiple edit offers, and what becomes of
    it when the edit is about something else."""

    def test_the_switch_is_offered(
        self,
        http: TestClient,
        screens_event: str,
        two_screens_on_the_internet: list[int],
        experimental: None,
    ):
        response = http.get(
            f'/screens-bulk-modal/update/{screens_event}/boards',
            params={
                'item_ids': [
                    str(screen_id) for screen_id in two_screens_on_the_internet
                ]
            },
        )

        assert response.status_code == 200
        assert 'name="remote"' in response.text

    def test_changing_another_field_leaves_the_screens_where_they_were(
        self,
        http: TestClient,
        screens_event: str,
        two_screens_on_the_internet: list[int],
    ):
        """A multiple edit rewrites each screen whole, from that screen's own
        values with the changed fields laid over them, so a field missing from
        those values is written as unset: an edit of the font size would take
        every screen it touches off the internet."""
        screen_ids = two_screens_on_the_internet

        response = http.patch(
            f'/screens-bulk-update/{screens_event}/boards',
            data={
                'item_ids': [str(screen_id) for screen_id in screen_ids],
                'bulk_changed': ['font_size'],
                'font_size': '120',
            },
        )

        assert response.status_code == 200
        event = _reload(screens_event)
        screens = [event.basic_screens_by_id[screen_id] for screen_id in screen_ids]
        assert [screen.font_size for screen in screens] == [120, 120]
        assert [screen.remote for screen in screens] == [True, True]


@pytest.fixture
def live_screen(api: ApiClient, http: TestClient) -> Iterator[str]:
    """A public screen that leaves the venue, with its live update on."""
    LIVE_EVENT.create(event={'public': True}, json_file='test-screens')
    tournament = LIVE_EVENT.tournament()
    screen = TestUtils.create_screen(
        api,
        LIVE_EVENT_ID,
        'Live screen',
        ScreenType.BOARDS,
        {
            'init_set_tournament_ids': [tournament.id],
            'public': True,
            'remote': True,
        },
    )
    response = http.post(
        f'/screen-live/{LIVE_EVENT_ID}/screen/{screen.uniq_id}/start',
        data={'columns': '3'},
    )
    assert response.status_code == 204
    yield screen.uniq_id
    LIVE_EVENT.delete()


def _stored_columns(uniq_id: str) -> int | None:
    with EventDatabase(LIVE_EVENT_ID) as database:
        return next(
            stored.columns
            for stored in database.load_stored_screens()
            if stored.uniq_id == uniq_id
        )


@pytest.mark.unit
class TestTheControlsOnAScreen:
    """Who may adjust the layout of a screen from the screen itself.

    While the live update of a screen is on, the device showing it is offered
    the controls of its layout, and whoever holds that device may change what
    every other device shows and store it, signed in or not. Standing in the
    room with the screen is what that rests on.
    """

    def test_a_device_of_the_venue_is_offered_the_controls(
        self, lan: TestClient, live_screen: str
    ):
        page = lan.get(f'/view/screen/{LIVE_EVENT_ID}/{live_screen}')

        assert page.status_code == 200
        assert CONTROLS in page.text

    def test_a_visitor_from_the_internet_is_not(
        self, remote: TestClient, live_screen: str
    ):
        page = remote.get(f'/view/screen/{LIVE_EVENT_ID}/{live_screen}')

        assert page.status_code == 200
        assert CONTROLS not in page.text

    def test_a_layout_cannot_be_changed_from_the_internet(
        self, remote: TestClient, live_screen: str
    ):
        """Hiding the controls is not enough: the address they post to is the
        one thing a caller needs to change what every screen of the venue is
        showing."""
        response = remote.post(
            f'/screen-live/{LIVE_EVENT_ID}/screen/{live_screen}/update',
            data={'columns': '1'},
            follow_redirects=False,
        )

        assert response.status_code == 302
        assert response.headers['location'].endswith('/error/403')

    def test_a_layout_cannot_be_stored_from_the_internet(
        self, remote: TestClient, live_screen: str
    ):
        response = remote.post(
            f'/screen-live/{LIVE_EVENT_ID}/screen/{live_screen}/save',
            data={'columns': '1'},
            follow_redirects=False,
        )

        assert response.status_code == 302
        assert response.headers['location'].endswith('/error/403')
        assert _stored_columns(live_screen) != 1


def _switch_is_on(markup: str, name: str) -> bool:
    """Whether the switch *name* of a form comes back turned on."""
    field = re.search(rf'<input[^>]*name="{name}"[^>]*>', markup)
    assert field is not None, f'The form offers no [{name}] switch.'
    return 'checked' in field.group()


@pytest.fixture
def paged_screen_on_the_internet(api: ApiClient, screens_event: str) -> int:
    with EventDatabase(screens_event) as event_database:
        tournament = next(iter(event_database.load_stored_tournaments()))
    stored_family = TestUtils.create_family(
        api,
        screens_event,
        tournament,
        'paged-on-the-internet',
        ScreenType.BOARDS,
        {'first': 1, 'last': 4, 'parts': 2, 'public': True, 'remote': True},
    )
    assert stored_family.id is not None
    return stored_family.id


@pytest.fixture
def screen_on_the_internet(api: ApiClient, screens_event: str) -> int:
    tournament_id = next(iter(_reload(screens_event).tournaments_by_id))
    TestUtils.create_screen(
        api,
        screens_event,
        'single-on-the-internet',
        ScreenType.BOARDS,
        {
            'init_set_tournament_ids': [tournament_id],
            'public': True,
            'remote': True,
        },
    )
    event = _reload(screens_event)
    screen = next(
        screen for screen in event.basic_screens_by_id.values() if screen.remote
    )
    return screen.id


@pytest.mark.unit
class TestTurningAScreenIntoAPagedScreenAndBack:
    """Both conversions offer the edit form of the kind the screen becomes,
    filled from the values of the one it was, and store it as it stands: a
    value missing from those values is stored as unset, so a screen that was
    reachable over the internet would come back off it.
    """

    def test_a_paged_screen_turned_into_a_screen_stays_reachable(
        self,
        http: TestClient,
        screens_event: str,
        paged_screen_on_the_internet: int,
        experimental: None,
    ):
        response = http.get(
            f'/screen-convert-modal/{screens_event}/{paged_screen_on_the_internet}'
        )

        assert response.status_code == 200
        assert _switch_is_on(response.text, 'remote')

    def test_a_screen_turned_into_a_paged_screen_stays_reachable(
        self,
        http: TestClient,
        screens_event: str,
        screen_on_the_internet: int,
        experimental: None,
    ):
        response = http.get(
            f'/family-convert-modal/{screens_event}/{screen_on_the_internet}'
        )

        assert response.status_code == 200
        assert _switch_is_on(response.text, 'remote')
