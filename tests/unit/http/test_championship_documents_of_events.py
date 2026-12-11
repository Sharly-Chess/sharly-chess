"""The documents of a championship, printed from one of its events."""

import html
import re

import pytest
from litestar.testing import TestClient

from data.access_levels.client import Client
from data.championship.championship_loader import ChampionshipLoader
from data.loader import EventLoader
from data.print_documents import PrintDocumentManager
from data.print_documents.documents import PrintDocument
from data.tournament import Tournament
from database.sqlite.championship.championship_database import ChampionshipDatabase
from tests.test_config import TestUtils
from tests.unit.http.test_championship_ranking_screens import (
    CHAMPIONSHIP_ID,
    CHAMPIONSHIP_NAME,
    EVENT_ID,
    LONE_EVENT_ID,
    RENAMED_ID,
    SOURCE_EVENT_ID,
    Championship,
    championship,  # noqa: F401
)
from web.controllers.admin.event_documents_controller import EventDocumentsController

DOCUMENT_IDS = [
    'championship-rankings',
    'championship-competitors',
    'championship-tournaments',
]


def offered_documents(http: TestClient, event_id: str) -> list[str]:
    modal = http.get(f'/documents-modal/{event_id}')
    assert modal.status_code == 200
    select = re.search(
        r'<select[^>]*name="document".*?</select>', modal.text, re.DOTALL
    )
    assert select is not None
    return re.findall(r'<option value="(championship[^"]*)"', select.group(0))


def view(http: TestClient, document_id: str, **options: str) -> str:
    values = {'championship': CHAMPIONSHIP_ID} | options
    response = http.get(
        f'/document-view/{EVENT_ID}/{document_id}',
        params={'options': '|'.join(f'{key}={value}' for key, value in values.items())},
    )
    assert response.status_code == 200
    return html.unescape(response.text)


def set_titles(page: str) -> list[str]:
    return re.findall(r'championship-set-title">([^<]+)<', page)


@pytest.mark.unit
def test_the_documents_are_offered_in_the_events_of_a_championship(
    http: TestClient,
    championship: Championship,  # noqa: F811
):
    TestUtils.create_event(LONE_EVENT_ID)
    try:
        TestUtils.create_tournament(LONE_EVENT_ID, 'Alone')
        assert offered_documents(http, EVENT_ID) == DOCUMENT_IDS
        assert offered_documents(http, SOURCE_EVENT_ID) == DOCUMENT_IDS
        assert offered_documents(http, LONE_EVENT_ID) == []
    finally:
        EventLoader.unload_event(LONE_EVENT_ID)
        TestUtils.delete_event(LONE_EVENT_ID)


@pytest.mark.unit
def test_the_documents_are_those_of_the_championship(
    http: TestClient,
    championship: Championship,  # noqa: F811
):
    def content(page: str) -> str:
        match = re.search(r'<header class="page-header">.*</body>', page, re.DOTALL)
        assert match is not None
        return match.group(0)

    for document_id in DOCUMENT_IDS:
        own = http.get(
            f'/championship-document-view/{CHAMPIONSHIP_ID}/'
            f'{document_id.removeprefix("championship-")}'
        )
        assert own.status_code == 200
        assert content(view(http, document_id)) == content(html.unescape(own.text))


@pytest.mark.unit
def test_the_rankings_chosen_are_printed(
    http: TestClient,
    championship: Championship,  # noqa: F811
):
    sets = 'championship-ranking-sets'
    document_id = 'championship-rankings'
    category = str(championship.category_id)
    assert set_titles(view(http, document_id)) == ['Overall', 'Veterans']
    assert set_titles(view(http, document_id, **{sets: category})) == ['Veterans']
    assert set_titles(view(http, document_id, **{sets: f'overall;{category}'})) == [
        'Overall',
        'Veterans',
    ]
    assert 'class="gp-stages"' not in view(http, document_id)
    assert 'class="gp-stages"' in view(
        http, document_id, **{'championship-stage-details': 'on'}
    )


@pytest.mark.unit
def test_the_tournaments_are_named_as_chosen(
    http: TestClient,
    championship: Championship,  # noqa: F811
):
    page = view(
        http,
        'championship-tournaments',
        **{'championship-tournament-name': 'tournament'},
    )
    assert re.findall(r'<td>(Stage)</td>', page) == ['Stage', 'Stage']


@pytest.mark.unit
def test_only_a_championship_of_the_event_can_be_printed(
    http: TestClient,
    championship: Championship,  # noqa: F811
):
    ChampionshipDatabase(RENAMED_ID).create()
    ChampionshipLoader().set_name(RENAMED_ID, 'Elsewhere')
    assert 'Elsewhere' not in http.get(f'/documents-modal/{EVENT_ID}').text

    def generate(championship_id: str) -> str:
        response = http.post(
            f'/event-generate-document/{EVENT_ID}',
            data={'document': DOCUMENT_IDS[0], 'championship': championship_id},
        )
        assert response.status_code == 200
        return html.unescape(response.text)

    assert f'Document [{CHAMPIONSHIP_NAME} — Rankings] has been generated' in generate(
        CHAMPIONSHIP_ID
    )
    assert 'Please choose the championship.' in generate(RENAMED_ID)
    view_response = http.get(
        f'/document-view/{EVENT_ID}/{DOCUMENT_IDS[0]}',
        params={'options': f'championship={RENAMED_ID}'},
        follow_redirects=False,
    )
    assert view_response.headers['location'].endswith('/error/404')


def ranked_points(document: PrintDocument) -> dict[str, float]:
    rows = document.template_context['ranking_sets'][0]['rows']
    return {row['name']: row['rule_cells'][0]['value'] for row in rows}


@pytest.mark.unit
def test_unpublished_results_are_for_those_who_manage_the_events(
    http: TestClient,
    championship: Championship,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(
        Tournament,
        'shown_on_screens',
        property(lambda tournament: tournament.event.uniq_id == SOURCE_EVENT_ID),
    )

    def build(public_view: bool) -> PrintDocument:
        event = EventLoader().load_event(EVENT_ID, public_view=public_view)
        assert DOCUMENT_IDS[0] in PrintDocumentManager(event).ids()
        return EventDocumentsController.build_print_document(
            Client.for_event_administrator(event),
            event,
            DOCUMENT_IDS[0],
            f'championship={CHAMPIONSHIP_ID}',
        )

    everything = build(public_view=False)
    assert ranked_points(everything)['ASH Sam'] == 2
    assert everything.header_meta is None

    published = build(public_view=True)
    assert ranked_points(published)['ASH Sam'] < 2
    assert published.header_meta is None

    monkeypatch.setattr(Client, 'can_manage_events', False)
    restricted = build(public_view=False)
    assert ranked_points(restricted) == ranked_points(published)
    assert restricted.header_meta == 'Published results only'
