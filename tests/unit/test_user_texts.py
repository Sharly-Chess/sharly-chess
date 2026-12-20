"""What the texts written by the users, such as those of the place cards, may
do."""

import pytest

from common.i18n.utils import parse_jinja_string
from data.print_documents.place_cards.data import PlaceCardPlayer


@pytest.mark.unit
def test_a_text_is_filled_in():
    player = PlaceCardPlayer()
    player.full_name = 'A & B'
    player.rank = '1'
    assert (
        parse_jinja_string(
            "{% if player.rank %}{{ player.full_name }} {{ _('Board') }}{% endif %}"
            "{{ '<b>' | safe }}{{ player.rank | ordinal }}",
            {'player': player, 'card_language': 'en'},
        )
        == 'A &amp; B Board<b>1<sup>st</sup>'
    )


@pytest.mark.unit
@pytest.mark.parametrize(
    'text',
    [
        '{{ player.__class__.__name__ }}',
        "{{ player['__class__'].__name__ }}",
        '{{ player.gendered.__globals__ }}',
        "{{ '{0.__class__}'.format(player) }}",
        "{% include 'base.html' %}",
    ],
)
def test_a_text_does_not_reach_the_internals_of_the_application(text: str):
    assert parse_jinja_string(
        text, {'player': PlaceCardPlayer()}, on_error='error'
    ) in ('', 'error')
