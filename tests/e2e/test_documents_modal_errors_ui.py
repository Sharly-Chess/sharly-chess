import re
from collections.abc import Iterator

import pytest
from playwright.sync_api import Page, expect

from data.pairings.molter import StandardMolterVariation
from data.pairings.variations import StandardTeamSwissVariation
from database.sqlite.event.event_store import StoredTournament
from tests.test_config import TestUtils
from utils.enum import EventType

EVENT_ID = 'test-documents-modal-errors-e2e'
IS_INVALID = re.compile(r'\bis-invalid\b')


@pytest.fixture(scope='module')
def tournaments() -> Iterator[tuple[StoredTournament, StoredTournament]]:
    TestUtils.create_event(EVENT_ID, overrides={'event_type': EventType.TEAM})
    molter = TestUtils.create_tournament(
        EVENT_ID,
        'Molter',
        overrides={
            'pairing': StandardMolterVariation.static_id(),
            'team_player_count': 2,
        },
    )
    swiss = TestUtils.create_tournament(
        EVENT_ID,
        'Swiss teams',
        overrides={
            'pairing': StandardTeamSwissVariation.static_id(),
            'team_player_count': 2,
        },
    )

    yield molter, swiss

    TestUtils.delete_event(EVENT_ID)


@pytest.mark.e2e
class TestDocumentsModalErrors:
    @staticmethod
    def _open_team_pairings(page: Page, tournament: StoredTournament):
        page.goto(f'/event/{EVENT_ID}')
        TestUtils.wait_for_htmx_bound(page, '#print-button button')
        page.locator('#print-button button').click()
        expect(page.locator('.print-modal #document')).to_be_attached()
        TestUtils.wait_for_htmx_idle(page)
        TestUtils.select_and_confirm(page.locator('#document'), 'team-pairings')
        TestUtils.select_and_confirm(page.locator('#tournament'), str(tournament.id))

    @staticmethod
    def _generate(page: Page):
        page.locator('button[form="modal-form"][type="submit"]').click()

    @staticmethod
    def _expect_tournament_error(page: Page):
        expect(page.locator('#tournament-error')).to_have_text(
            'The teams of this tournament are not paired against each other.'
        )
        expect(page.locator('#tournament')).to_have_class(IS_INVALID)
        TestUtils.wait_for_htmx_idle(page)

    @staticmethod
    def _expect_no_tournament_error(page: Page):
        expect(page.locator('#tournament-error')).to_have_count(0)
        expect(page.locator('#tournament')).not_to_have_class(IS_INVALID)
        expect(page.locator('#modal-form .is-invalid')).to_have_count(0)

    def test_generating_a_document_clears_an_earlier_error(
        self, page: Page, tournaments: tuple[StoredTournament, StoredTournament]
    ):
        molter, swiss = tournaments
        self._open_team_pairings(page, molter)
        self._generate(page)
        self._expect_tournament_error(page)

        TestUtils.select_and_confirm(page.locator('#tournament'), str(swiss.id))
        with page.expect_popup() as popup:
            self._generate(page)
        popup.value.close()

        expect(page.locator('#document-success-message')).not_to_be_empty()
        self._expect_no_tournament_error(page)

    def test_changing_a_field_clears_its_error(
        self, page: Page, tournaments: tuple[StoredTournament, StoredTournament]
    ):
        molter, swiss = tournaments
        self._open_team_pairings(page, molter)
        self._generate(page)
        self._expect_tournament_error(page)

        TestUtils.select_and_confirm(page.locator('#tournament'), str(swiss.id))

        self._expect_no_tournament_error(page)
